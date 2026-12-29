# 门事件 MP4 流式上传（upload_http）

2026-12-24 已实现并集成。**2026-12-25 当前部署**已启用 `upload_http`，指向云端
`https://yuandianome.top/video/api/videos/stream`（`PUT`，`video/mp4`，`verify_tls=true`）。
Cloud Nginx 将该路径反代到云上回看服务 `127.0.0.1:3000` 的 `PUT /api/videos/stream`。

> 开门期间的实时流是独立通道，见[开门实时流推送与云端录制](live-streaming.md)；
> 本文的 `upload_http` 仍负责关门后上传最终 MP4，两者互不替代。

> **2026-12-25 23:23 真实门事件已端到端上传成功**：门事件
> `20261225-232259-924` 的最终 MP4 为 **3,507,253 字节 → HTTP 201**，云上独立回看服务的
> `/video/api/videos` 已出现 `yuandianome_20261225-232259-924.mp4`（`createdAt`
> 2026-12-25T15:23:07.643Z），`/opt/yuandianome/replay/uploads/` 已有对应文件。
> 目前该文件还不在后端 `ome_media_asset`（0 条）里，**小程序回看页所用的后端列表尚未关联**。

## 当前实现的范围

- 事件源：内核的 **`session.saved`** 事件（一次门开到关的正式会话保存完成后）。
  上传的是该会话已经封装的最终 MP4（含音频），不是边录边传的原始 TS，也没有接视觉
  “第一件/最后一件物品”门控；后者仍是离线原型。
- 插件以 `session.saved` 事件的 `path`、`session_id` 建上传任务，入内存队列并持久化到
  `/yuandianome/state/upload-queue.json`。事件处理只读小文件/写小 JSON，立即返回；
  **不阻塞门状态与录像主循环**。
- 后台 `upload-http` 线程读取 MP4 并分块发送，默认每块 64 KiB，HTTP/1.1
  `Transfer-Encoding: chunked`；边读边发，不会把整段视频读进内存。
- 请求头包含 `Content-Type`、`X-Session-Id`、`Idempotency-Key`、`Content-Disposition` 等，
  另可配置 `headers`。
- 任一 HTTP 2xx 算成功。非 2xx、连接失败或超时进入重试：默认最多 5 次，
  `retry_base_s=2` 秒，指数退避上限 `retry_max_s=60` 秒。达到上限后任务从队列移除并
  发布 `upload.failed`，本地录像保留；成功后发布 `upload.completed`。
- 待传任务跨服务重启保留（重启后重试次数归零）。若原录像在长期离线期间被存储配额清理，
  任务会以 `file_missing` 丢弃（队列只存路径，不复制 MP4）。
- 状态写到 `/yuandianome/state/upload-status.json`；每次成功/失败/排队/重试也会写入
  `/yuandianome/logs/service.log`（`UPLOAD QUEUED` / `UPLOAD OK` / `UPLOAD ERROR`）。

## 当前生产配置（板端 `/yuandianome/config.json`）

```json
{
  "id": "upload_http",
  "enabled": true,
  "settings": {
    "url": "https://yuandianome.top/video/api/videos/stream",
    "headers": {},
    "timeout_s": 30.0,
    "chunk_bytes": 65536,
    "max_attempts": 5,
    "retry_base_s": 2.0,
    "retry_max_s": 60.0,
    "method": "PUT",
    "content_type": "video/mp4",
    "verify_tls": true,
    "queue_path": "/yuandianome/state/upload-queue.json",
    "status_path": "/yuandianome/state/upload-status.json"
  }
}
```

- 真实 URL、密钥只在板端 `/yuandianome/config.json`，不写进仓库。
- 改配置后要 `/etc/init.d/S99yuandianome restart` 才生效（配置在启动时读取）。
- 云上视频服务的回看地址前缀是 `https://yuandianome.top/video`，前端 `videoBaseUrl`
  与之一致。上传记录的 `originalName` 未指定 `X-Filename` 时会是 `stream-<timestamp>.mp4`。
- 现有后端媒体回看与独立的视频上传服务之间是否自动关联属于待验证项；本轮未产生新录像。

## 服务器端约定

- 接收 `PUT https://yuandianome.top/video/api/videos/stream`，`Content-Type: video/mp4`，
  能解析 HTTP/1.1 chunked 请求体；云上 Node 回看服务写入 `uploads/` 后返回 HTTP 201。
- 请求头：`X-Session-Id`、`Idempotency-Key`、`Content-Disposition`、`Content-Type`。
  重试可能使同一 `Idempotency-Key` 重复到达；当前 Node 流式接口不保证去重，需后续确认。
- 不跟随 3xx 重定向；`https://yuandianome.top` 使用 Let's Encrypt 证书，板端需正确系统时间
  （板子无电池 RTC，2026-12-25 已手工校时）。

## 已在本机/板端验证的历史结果

- 上传单测（HTTP 非 2xx、事件后台上传、500→成功重试、空 URL 不排队、重启队列恢复等）通过。
- 板端真实摄像头/麦克风会话 + 临时本地 HTTP 接收端：事件顺序
  `door.opened → session.started → door.closed → session.saved → upload.completed`；
  落盘 MP4 **1,065,318 字节**，HTTP 201、两端 SHA-256 一致，状态 `last_result=ok`。
- 2026-12-24 通过 USB SSH 隧道到本机 3000 端口也完成过一次上传（1,062,754 字节，SHA-256 一致）。
- 2026-12-25 23:23 真实门事件 `20261225-232259-924`：板端 `upload_http` 上传最终 MP4
  3,507,253 字节，日志 `UPLOAD OK ... status=201`；云端独立视频服务列表已出现该条记录。
  注意这是独立回看服务的 `/video/api/videos`，不是后端鉴权的 `/app-api/ome/media/list`。

## 尚未完成 / 待验证

- 云端独立回看列表已出现真实门事件 MP4，但后端 `ome_fridge_session` / `ome_media_asset`
  仍为 0；该次真实门事件发生时设备尚未在后端绑定，未生成开门会话。
- 2026-12-29 已接通：回看服务 `PUT /api/videos/stream` 会保存 `X-Session-Id`（并从
  `yuandianome_<sessionId>.mp4` 解析会话号），同一会话重复上传幂等；后端
  `/app-api/ome/media/list` 读取回看服务列表，按 `sessionId` 匹配 `ome_fridge_session`
  过滤到当前用户家庭/设备，并新增 `/app-api/ome/media/replay/{videoId}/stream` 播放代理。
- 触发仍是**门开会话成片**，不是“第一件到最后一件物品”视觉事件；视觉门控只做了离线原型。
- 长时间离线恢复、配额清理与待传任务冲突、云端对重复 `Idempotency-Key` 的处理未验证。
- 上传文件命名没有设备/家庭元数据，多设备回看归属可能需后续补字段。
