# 开门实时流推送与云端录制（2026-12-25）

本功能是对原有 **`upload_http`（关门后上传最终 MP4）** 的补充，不替代它。适用条件：

- **仅开门时推流**：`door.opened` 开始，`door.closed` 停止，不常驻推流。
- **不做实时观看**：没有接小程序 `<live-player>` 或管理后台播放页，只把流持续写到云端文件。
- 视频为 **H.265 原码流 MPEG-TS**（2592×1944，仅视频、无音频），板端只是 `-c:v copy`，不转码。
- 保留 **30 天**，到期自动清理。

## 链路

```text
板端 rkipc RTSP rtsp://127.0.0.1/live/0
  └─ 开门时 FFmpeg（第二条只读 RTSP 连接，copy）→ MPEG-TS stdout
       → HTTPS PUT，Transfer-Encoding: chunked
       → https://yuandianome.top/video/ 反代到云上 Node 127.0.0.1:3000
       → /opt/yuandianome/live/<deviceSn>/<YYYY-MM-DD>/<sessionId>.ts
```

走的是已有的 443 HTTPS/Nginx 入口，没有新开 RTMP/RTSP 公网端口。云端防火墙实测只放行常用
管理端口，而 `:3000` 等仅本机监听/由 Nginx 反代。因此板端使用 **HTTP/1.1 chunked 实时上传**
把流式 TS 持续交给现有回看服务，而不是 RTSP/RTMP 推流。

## 切片规则与文件

- **切片 = 一次开门会话**：每次 `door.opened → door.closed` 生成一个独立 `.ts`，门关即封口。
  门传感器主流程默认最长 180 秒（超时强制收尾），所以单文件有上限，不会无限增长。
- 路径：`/opt/yuandianome/live/<deviceSn>/<YYYY-MM-DD>/<sessionId>.ts`。
  日期按云端本地时间（Asia/Shanghai）分目录。
- 同目录同名 `.json` 保存元数据：`deviceSn`、`sessionId`、`file`、`bytes`、
  `contentType`、`startedAt`、`endedAt`、`durationMs`、`completed: true`。
- 写入先写 `<sessionId>.ts.part`，HTTP 请求体正常结束后才原子改名为 `.ts` 并写 `.json`。
  上传中途断线会清理临时文件，不会留下“看起来完整”的最终文件。同一 `sessionId` 已保存时
  重试返回同一元数据，不覆盖已有录像。
- **保留 30 天**：Node 服务启动时及之后每 6 小时扫描一次，按文件 mtime 删除超过
  `LIVE_RETENTION_DAYS=30` 的文件（`.ts` 和 `.json` 都删），并移除空的日期/设备目录。
- 目录权限：`/opt/yuandianome/live` 为 `root:root 0750`，没有公开静态目录映射或下载路由。

## 云端接口

```text
PUT https://yuandianome.top/video/api/live/stream?deviceSn=<SN>&sessionId=<ID>
Headers:
  Content-Type: video/mp2t
  X-Ome-Device-Secret: <与设备心跳相同的 ingest secret>
  Transfer-Encoding: chunked
Body: 持续到达的 MPEG-TS 字节流
```

- 成功：HTTP `201`，JSON 中 `data.file` 为相对 `/opt/yuandianome/live` 的路径。
- 失败：`401` 密钥错误；`400` SN/sessionId 非法；`415` Content-Type 非 MPEG-TS；
  `409` 同一会话正在接收；`503` 未配置 `LIVE_INGEST_SECRET`。
- 代码位置：`yuandianome-client/server/routes/live.js`、`server/index.js`；
  云上部署在 `/opt/yuandianome/replay/routes/live.js`、`/opt/yuandianome/replay/index.js`。
- 云上密钥/配置放 `/opt/yuandianome/live.env`（`root` 600，**不入库**），通过 systemd
  drop-in `/etc/systemd/system/yuandianome-replay.service.d/live.conf` 的
  `EnvironmentFile` 注入。环境文件包含：
  `LIVE_INGEST_SECRET`（与 `/opt/yuandianome/backend.env` 的
  `OME_DEVICE_INGEST_SECRET` 一致）、`LIVE_ROOT=/opt/yuandianome/live`、
  `LIVE_RETENTION_DAYS=30`。
- 部署前备份：`/opt/yuandianome/backup/replay-index-before-live-20261225.js`。
- 2026-12-25 23:15 左右已 `node --check` 检查并重启 `yuandianome-replay.service`，
  `/health` 与线上 `/video/health` 正常，未授权 PUT 返回 401。

## 板端插件

新增 `yuandianome/plugins/live_push_http.py`，`plugin_id=live_push_http`；在
`config.py`/`config.example.json` 中默认关闭。当前板端 `/yuandianome/config.json` 已启用。

- 事件：`door.opened` 时启动一个 daemon 线程（不阻塞距离采样）；`door.closed` 或
  `session.failed` 时通知停止。线程在本地 `rkipc` 拉流（第二条只读 RTSP 连接，和常驻
  预录互不影响）→ 分块 HTTPS PUT → 结束后读取 201。**FFmpeg 在事件线程里先启动，不等 TLS
  连接完成**；读取线程把连接建立期间产生的 MPEG-TS 放进最多 8 MiB 的有界内存队列，
  连接好后先补发队列内容。这样即使一次开门只有一两秒、TLS 握手稍慢，已抓到的开头也不会丢。
- 请求地址是 `https://yuandianome.top/video/api/live/stream`；`deviceSn` 默认从板载
  SN 自动读取（`read_board_serial()`），`sessionId` 用主会话 `session_id`。
- 认证头 `X-Ome-Device-Secret` 与 `heartbeat_http.settings.secret` 相同；不要写进仓库。
- 停止时给 FFmpeg 发 `SIGINT` 让其正常收尾 MPEG-TS，再发送 chunked 结束块等待云端 201；
  如果进程在关门事件前异常退出则按失败记录。
- 状态文件 `/yuandianome/state/live-push-status.json`：`last_result` 为
  `idle / streaming / ok / failed / cancelled`，含 `last_bytes`、`last_http_status`、
  `last_cloud_path`、`last_error`、`last_duration_s`、`last_started_epoch`、
  `last_ended_epoch`。
- 日志在 `/yuandianome/logs/service.log`，关键字 `live_push_http`。
- 失败不回放旧流（实时流无法补传）；原来关门后的最终 MP4 仍由 `upload_http` 独立处理。
  只有一次实时流失败不影响本地 MP4 保存。

板端配置示例（secret 留空，实际由部署注入）：

```json
{
  "id": "live_push_http",
  "enabled": true,
  "settings": {
    "url": "https://yuandianome.top/video/api/live/stream",
    "secret": "<same device ingest secret>",
    "rtsp_url": "rtsp://127.0.0.1/live/0",
    "ffmpeg": "ffmpeg",
    "transport": "tcp",
    "timeout_s": 15.0,
    "stop_grace_s": 5.0,
    "verify_tls": true,
    "chunk_bytes": 16384,
    "max_buffered_bytes": 8388608,
    "status_path": "/yuandianome/state/live-push-status.json"
  }
}
```

改配置后需重启：`/etc/init.d/S99yuandianome restart`。部署前配置备份：
`/yuandianome/backup/config-before-live-push-20261225.json`（板上 root 600）。

## 验证（2026-12-25）

- 新增 Python 单测 `tests/test_live_push_http.py`：插件自动发现且默认关闭、开门事件建立
  分块上传、关门事件结尾 HTTP 201、状态字段、`session.failed` 停止、未配置不发流，
  以及“连接握手 0.4 s、开门 0.15 s 就关闭仍成功上传”的短会话回归。
- 新增 Node 单测 `tests/test_live_ingest.js`：HTTP 201、文件字节落盘、同名重试幂等、
  401/415/400、断线清理 `.part` 后可重试、31 天文件的清理。
- 板端真实编码流通路：在板端用同一插件配置单独发起一个 **模拟会话**
  `livetest-20261225-2316-001`（`DOOR_OPENED` → 真实 `rkipc` 第二条 RTSP 流 → 6 秒后
  `DOOR_CLOSED`），实际 HTTPS 到云端；返回 HTTP 201、`last_bytes=2633316`、
  `last_result=ok`、`last_cloud_path=be9045c51a6fdca2/2026-12-25/livetest-20261225-2316-001.ts`。
  将云端录像用 `ffprobe` 验证为 `mpegts / hevc / 2592x1944`，时长 5.12 s。之后按 30 天
  规则把该测试文件 mtime 改到 31 天前，调用云端清理函数确实删除了 `.ts`+`.json`（2 个）。
  测试文件没有留在云端。
- 主服务 `S99yuandianome` 已用新代码重启，日志出现
  `live_push_http: ready device_sn=be9045c51a6fdca2 ...`，状态文件为 `idle`。
- **真实开门第一次失败及修复**：2026-12-25 23:22:59 首次真实门事件
  `20261225-232259-924`（开门约 1.80 秒）时，实时流报
  `door closed before stream started`，云端 `/opt/yuandianome/live/` 没有生成文件。
  原因是旧实现先等 `HTTPSConnection.connect()` 完成才启动 FFmpeg，WiFi 上 TLS 握手/连接
  慢于约 1.8 秒的开门窗口。已改成 **先启动 FFmpeg、用 8 MiB 有界队列缓存连接期间的
  MPEG-TS、连接后补发（即使门已经关）**，并部署到板端/重启服务。之后在板端用同一插件
  重新模拟一次 1.0 秒短开门，返回 HTTP 201、138,180 字节，`last_result=ok`；该测试文件
  已删除。**修正后的下一次真实物理开门仍需再确认一次。**
- 同一个真实门事件里，原有的 `upload_http` 已成功上传关门最终 MP4：`3,507,253` 字节，
  云端 `/video/api/videos` 中已有 `yuandianome_20261225-232259-924.mp4`（23:23:07）。
  该 MP4 在独立回看服务里；`ome_media_asset` 仍为 0，所以小程序后端回看列表的关联仍是
  另一项待验证工作（见 `docs/upload.md`）。
- **未做/待确认**：没有在小程序实时观看，也没有改小程序实时播放；实时流修正后的物理
  开门还需下一次确认。云端用 `ls -lh /opt/yuandianome/live/<SN>/<日期>/` 与板端
  `/yuandianome/state/live-push-status.json` 可确认。
