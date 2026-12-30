# 元点 Ome · 硬件端

Luckfox Pico Ultra W（RV1106）上的冰箱门事件录制设备端代码：**VL53L1X 测距判断开门 → 视频/音频滚动预录 → 关门保存 MP4 → 上传视频 → 在线心跳**。

本仓库只包含**板端硬件代码、部署脚本与硬件文档**；微信小程序和服务端（后台）不在本仓库。

当前硬件端版本：`0.1.0`（2026-12-25）。

## 功能

- VL53L1X ToF 10 Hz 测距 + 自动基线校准 + 门状态机（回差、持续时间防抖）
- 开门自动录制，关门后合成 MP4（H.265 视频 + AAC 音频）
- 摄像头/麦克风**常驻 4 秒滚动预录**，覆盖开门瞬间的第一件物品
- 本地录像保存、按 4 GiB 配额清理最旧录像
- 开门会话完成后通过 `upload_http` 插件以 HTTP chunked 流式上传 MP4，失败队列化重试
- 开门期间由 `live_push_http` 持续推 H.265 MPEG-TS 到云端，关门停止并按时长 30 天清理
- WiFi SoftAP 配网、STA 自动回连、失败自动回退 AP
- 基于**板载硬件序列号**的设备身份心跳、WiFi 信号 RSSI 上报
- 设备解绑后自动清 WiFi 回到配网热点（仅在明确释放信号下）
- 可插拔硬件/扩展插件框架（测距、摄像头、麦克风、喇叭、上传、心跳）

## 硬件

| 部分 | 型号 / 接口 | 说明 |
|---|---|---|
| 开发板 | Luckfox Pico Ultra W（RV1106） | 板端系统与 Python 3.11 运行环境 |
| 测距 | VL53L1X，I²C 地址 `0x29` | I²C2_M0（100 kHz）：`P1-1` 3V3、`P1-3` SCL、`P1-5` SDA、`P1-6` GND；`SHUT/INT` 不接 |
| 摄像头 | MIPI MIS5001 500 万像素 | 由 `rkipc` 提供 RTSP `rtsp://127.0.0.1/live/0`（H.265 主码流） |
| 麦克风 | RV1106 内置 ACODEC（ALSA `hw:0,0`） | 16 kHz、双声道 S16_LE；实际录音使用左声道并做 HPF/预热裁剪 |

注意：**不要把 VL53L1X 接到官方引脚图的 I²C3_M0（P1-16/18）**，该组脚被 RGB 屏幕占用；本项目使用空闲的 I²C2_M0。测量用 3.3 V，不能接 5 V。完整识别/接线依据见 [硬件识别与接线](docs/hardware-plan.md)。

![VL53L1X 到 Luckfox P1 接线图](docs/wiring-vl53l1x-luckfox-p1.png)

## 工作原理

1. **上电标定**：服务以 10 Hz 采 20 个有效距离样本，取中位数作为关门基准 `baseline_mm`（上电时需关门）。
2. **门状态机**：当前 5 个有效样本中位数 > `baseline + 60 mm` 持续 0.6 s → 开门；回升到 `baseline + 30 mm` 以内持续 1.2 s → 关门。
3. **滚动预录**：服务运行时摄像头通过 FFmpeg 将最近约 4 秒视频写入 `/dev/shm/yuandianome-video-ring`，麦克风同步保留最近约 4 秒 PCM。
4. **录制与保存**：触发开门后继续写 `video.ts` / `audio.pcm`；关门后停止麦克风与摄像头，裁掉音频预热段，转 AAC 并封装 MP4，`ffprobe` 校验后原子保存到 `/yuandianome/records/YYYY-MM-DD/`，同名 JSON 记录会话元数据。超过 `max_record_s`（默认 1800 秒 = 30 分钟）的异常长开门会自动收尾。
5. **事件插件**：会话保存后发出 `session.saved`；启用的 `upload_http` 把 MP4 放入持久化队列并后台上传。启用的 `live_push_http` 则在 `door.opened` 到 `door.closed` 之间另起一条 FFmpeg（stream copy）把 MPEG-TS 实时传到云端。`heartbeat_http` 独立每 30 秒上报设备心跳与 WiFi 信号。
6. **存储配额**：默认 4 GiB，超限删除最旧录像。

事件流：`door.opened` → `session.started` → `door.closed` → `session.saved` / `session.failed`，另有 `service.started` / `service.stopped`。详见 [插件架构](docs/plugin-architecture.md)。

## 目录结构

```text
yuandianome-hardware/
├─ README.md
├─ config.example.json       参考配置（无真实 URL/密钥；部署时复制为 config.json）
├─ yuandianome/              板端 Python 包
│  ├─ main.py                入口：插件装配、标定、10 Hz 主循环
│  ├─ config.py              配置模型与默认值
│  ├─ calibration.py         启动基线标定
│  ├─ distance.py            VL53L1X 测距适配
│  ├─ sensors/               I²C 与 VL53L1X 驱动
│  ├─ door.py                门状态机
│  ├─ camera.py              RTSP 摄像头录制
│  ├─ microphone.py          ALSA 麦克风采集
│  ├─ mux.py                 音频裁剪/转码与 MP4 封装
│  ├─ storage.py             录像命名、原子保存、配额清理
│  ├─ session.py             会话编排与状态机
│  ├─ prerecord.py           常驻滚动预录（video-ring + audio ring）
│  ├─ events.py              事件契约
│  ├─ identity.py            硬件序列号读取
│  ├─ wifi_provision.py      SoftAP 配网 + STA 连接 + 回退
│  ├─ upload.py              HTTP/1.1 chunked 视频上传器
│  ├─ interfaces.py          采集模块接口
│  ├─ vision_gate.py         视觉检测用的实验性活动窗口状态机
│  └─ plugins/
│     ├─ base.py / registry.py
│     ├─ distance_vl53l1x.py / camera_rtsp.py / microphone_alsa.py
│     ├─ speaker_alsa.py     可选喇叭事件插件（默认关闭）
│     ├─ upload_http.py      会话保存后的 MP4 上传
│     ├─ heartbeat_http.py   在线心跳 + RSSI + 在线状态/解绑联动
│     ├─ call_http.py        畅连通话：实时 JPEG 画面上传 + 手机语音喇叭播放
│     └─ live_push_http.py   开门期间实时 MPEG-TS 推流（每条开门会话一个切片）
├─ deploy/
│  ├─ S99yuandianome        录像服务 init 脚本
│  └─ S99zwifimgr           WiFi 配网服务 init 脚本
├─ tests/                    硬件 Python 单元/集成测试
├─ tools/
│  └─ measure_latency.py     板端时延测量脚本
└─ docs/
   ├─ hardware-plan.md       硬件识别、接线、I²C/音频/相机依据
   ├─ plugin-architecture.md 插件契约、能力槽、事件
   ├─ wifi-setup.md          配网/联网说明
   ├─ upload.md              视频上传协议
   ├─ live-streaming.md      开门实时流推送、云端目录与 30 天保留
   ├─ backend-heartbeat.md   心跳协议、身份与解绑处理
   ├─ latency-analysis.md    时延优化与实测
   ├─ rkipc-gop-tuning.md    rkipc GOP 设置与实测
   ├─ rkipc-gop-results.json
   ├─ hardware/              数据手册和用户硬件照片
   └─ wiring-*.png / p1-*.png / wifi-*.png
```

## 板端部署

目标路径约定：

```text
/yuandianome/
├─ app/yuandianome/     本仓库的 yuandianome/（PYTHONPATH 根）
├─ config.json       本仓库 config.example.json 的部署副本
├─ records/          录像 MP4 + JSON
├─ state/            状态、心跳、上传队列、WiFi 状态/pid
├─ logs/             运行日志
└─ wifi/             配网生成的 hostapd/dnsmasq/wpa 缓存
```

板端依赖：Python 3.11（仅标准库，不需要 pip 安装）、FFmpeg/ffprobe、ALSA `arecord` / `amixer`、`iw`、`hostapd`、`dnsmasq`、`wpa_supplicant` 等（随 Luckfox 系统/此前配网环境提供）。

```sh
# 在板端（示例）
mkdir -p /yuandianome/app /yuandianome/{state,logs,records,work,wifi}
cp -r yuandianome /yuandianome/app/
cp config.example.json /yuandianome/config.json
install -m 0755 deploy/S99yuandianome deploy/S99zwifimgr /etc/init.d/

# 检查
cd /yuandianome/app
PYTHONPATH=. python3 -m yuandianome --config /yuandianome/config.json plugins

# 启动
/etc/init.d/S99zwifimgr start
/etc/init.d/S99yuandianome start
```

两个 init 脚本均按 SysV 方式提供 `start|stop|restart|status`，开机顺序为 S99yuandianome 先、S99zwifimgr 后。默认 `S99yuandianome` 使用 `/yuandianome/app` 和 `/yuandianome/config.json`。

常用命令：

```sh
cd /yuandianome/app
PYTHONPATH=. python3 -m yuandianome --config /yuandianome/config.json run
PYTHONPATH=. python3 -m yuandianome --config /yuandianome/config.json distance --seconds 10
PYTHONPATH=. python3 -m yuandianome --config /yuandianome/config.json write-default-config
PYTHONPATH=. python3 -m yuandianome.wifi_provision run
PYTHONPATH=. python3 -m yuandianome.wifi_provision reset
```

## 配置

- 完整字段见 [config.example.json](config.example.json)：`plugins`、`door`、`finalize`、`storage`、`runtime`。
- 默认 `distance_vl53l1x` / `camera_rtsp` / `microphone_alsa` 启用；`upload_http` / `heartbeat_http` / `live_push_http` / `cloud_vision` / `call_http` / `speaker_alsa` 默认关闭，需要填写部署地址/密钥后启用。
- 所有 `/yuandianome/...` 默认路径、I²C 地址、音视频参数、阈值都有默认并可在 `config.json` 覆盖；没有把设备 ID、服务器 IP、secret 写死在代码里。
- `upload_http.settings.url` 填视频服务上传地址（示例：`http://<video-host>:3000/api/videos/stream`，`method: "PUT"`，`Content-Type: video/mp4`）。config 示例按该流式接口填 `PUT`；插件代码默认 `POST`。
- `heartbeat_http.settings.url` 填后端设备事件接口（示例：`http://<backend-host>:48080/app-api/ome/device/events`），`secret` 为部署注入的 `X-Ome-Device-Secret`，`tenant_id` 按后端配置。`device_sn` **留空**即可，插件自动读取硬件序列号；如需临时覆盖可填，但不要写 device ID。`firmware` 留空时自动用 `yuandianome.__version__`。
- `live_push_http.settings.url` 填云端实时流入口（生产为 `https://yuandianome.top/video/api/live/stream`），`secret` 与 `heartbeat_http` 的设备 ingest secret 相同；`device_sn` 留空自动读 SN。`timeout_s`、`stop_grace_s`、`verify_tls`、`max_buffered_bytes`、`status_path` 可选，默认值见 `config.example.json`。
- `cloud_vision` 在 `session.started` 时连云端视觉会话：板端用 `-c:v copy` 截 2 秒 H.265 短视频 → 服务端 FFmpeg 抽 5 帧 → 主动提问 → 播报/录音回答 → `door.closed` 后 end 结算。配置与依赖见 [cloud-vision.md](docs/cloud-vision.md)。
- `call_http` 是畅连通话设备端插件：长轮询 `/app-api/ome/call/device/incoming` 接听小程序来电；通话期间从 `rtsp://127.0.0.1/live/0` 持续抽 JPEG（默认 4fps、640 宽，FFmpeg 带 `-fflags nobuffer -flags low_delay`）上传 `/app-api/ome/call/device/frame`，同时长轮询 `/app-api/ome/call/device/audio/next` 把手机 16 kHz 单声道 PCM 直接写入 `aplay -D hw:0,0`。画面上传与读取解耦，只保留最新一帧，网络慢时自动丢弃旧帧避免延迟堆积；`aplay` 默认带 `--buffer-time=240000 --period-time=20000` 低延迟参数（板端不支持时自动回退默认参数）。`base_url` / `secret` 留空时自动复用已启用 `heartbeat_http` 的配置，`device_sn` 留空自动读板载 SN；板端把 `plugins` 中 `call_http.enabled` 改为 `true` 并重启服务即可生效。状态文件 `/yuandianome/state/call-status.json`，日志搜索 `call_http`。
- 真实配置请只在板端 `/yuandianome/config.json` 保存；不要提交到本仓库。

## WiFi 配网

- 无已保存 WiFi（或连接失败）时，`wifi_provision` 启动**开放配网热点**：SSID **`YuanDianOme-<wlan0 MAC 后4位大写>`**（如 `YuanDianOme-BFB0`），**无密码**；同时保留门户 `http://192.168.4.1/`。不同设备后缀不同，小程序按 `YuanDianOme-` 前缀识别（兼容旧 `Ome-` 热点）。
- 新版小程序按 `YuanDianOme-` 前缀识别 AP（兼容旧 `Ome-` 热点）。Android 可在小程序内直接扫描并连接；iPhone 因系统限制首次需在“设置 → 无线局域网”点一次设备热点（无密码），返回后小程序检测已连接热点。配网页通过 `GET /api/scan` 列出板端扫描到的 2.4G 家庭 WiFi，用户点选并输入密码后调用 `POST /api/wifi`（`{ssid,password,sn}`）；设备返回 `{"code":0,"data":{"sn":"<硬件序列号>"}}`，随后手机切回家庭 WiFi。兼容旧浏览器门户的 `GET /api/status`、`GET /api/scan`、`POST /api/connect`（`{ssid,password,hidden}`）。
- **Captive Portal 自动重定向已关闭**：iOS/Android 的系统联网探测会得到成功响应，手机连上板载热点后不会自动弹系统登录页。用手机浏览器手动打开 `http://192.168.4.1/`，或用配套小程序“新设备配网”。
- 连接成功只在 WPA 关联并拿到 DHCP 后才持久化凭据到 `/yuandianome/wifi/saved.conf`；失败约 22 秒后回退 AP；运行中断线约 90 秒后回退 AP。
- `wifi_provision reset` 删除已保存 WiFi 凭据并重启 WiFi 管理器即可回到 AP。
- 设备**已明确解绑/释放**后，心跳插件会自动执行上述 reset + 重启 WiFi 管理器回到 AP，供下一次“新设备配网”。
- 以 `<板端串口/ADB>` 的 `iw` 扫描结果只支持 2.4 GHz。

详见 [配网文档](docs/wifi-setup.md)。

## 设备身份与心跳

- 身份采用板载硬件序列号：优先读 `/proc/device-tree/serial-number`，回退 `/sys/firmware/devicetree/base/serial-number`，再回退 `wlan0` MAC（去冒号）。**不存在写死的 deviceId**。
- 心跳 payload（POST JSON）示例：

```json
{
  "eventId": "heartbeat-<serial>-<epoch-ms>-<n>",
  "deviceSn": "<hardware-serial>",
  "type": "heartbeat",
  "zone": "cold_front",
  "deviceTime": "2026-12-25T04:00:00.000Z",
  "power": "wall_usb",
  "firmware": "yuandianome 0.1.0",
  "signal": -43
}
```

- 请求头：`tenant-id`、`X-Ome-Device-Secret`、`Content-Type: application/json`。
- `signal` 来自 `iw dev wlan0 link` 的 `signal: -NN dBm`；读不到时省略。
- 心跳每 `interval_s`（默认 30 秒）一次；失败指数退避（2–60 秒），不阻塞门采样/录像。
- 服务端按 `deviceSn` 找当前绑定设备；成功心跳刷新在线状态。
- 新增设备带 SN 时由服务端在创建时直接置在线并写入首次心跳；服务端通常还应有超过 120 秒无心跳自动置离线（后台侧实现，不在本仓库）。
- 回包错误码约定：
  - `1020001000`（设备不存在）— 一般数据异常/清库等，**不自动重置 WiFi**
  - `1020001005`（设备已解绑，请重新配网）— 板端确认此前绑定过（`was_bound`）才执行 `wifi_provision reset` + `/etc/init.d/S99zwifimgr restart` 回 AP。数据清空/回滚/租户配置错误不会误触发。详细协议见 [心跳文档](docs/backend-heartbeat.md)。

## 视频上传

- 触发：`session.saved` 事件；文件是最终 MP4（`records/YYYY-MM-DD/yuandianome_*.mp4`）。
- 方式：HTTP/1.1 `Transfer-Encoding: chunked` 流式 `PUT`/`POST` 到 `upload_http.settings.url`。
- 自动附加 `Idempotency-Key`（会话编号）、`X-Session-Id`、`X-Filename`、`Content-Disposition` 头。
- 回看服务启用 `REPLAY_SERVICE_SECRET` 鉴权后，板端需提供同值密钥：在 `config.json` 的 `upload_http.settings.service_secret` 填写，或由启动环境注入同名环境变量 `REPLAY_SERVICE_SECRET`（插件自动附带 `X-Ome-Replay-Secret` 请求头，配置项优先于环境变量）。该密钥需与回看服务、后端 `OME_REPLAY_SERVICE_SECRET` 保持一致。
- 队列持久化于 `/yuandianome/state/upload-queue.json`，失败按指数退避重试；最多尝试次数可配置。
- 本仓库只负责上传；服务端的存储、回放或 `ome_media_asset` 入库由对应后台/视频服务实现。详见 [上传文档](docs/upload.md)。

## 开门实时流

- 仅在 `door.opened → door.closed` 的开门会话中由 `live_push_http` 推流；`session.failed` 也收尾。开门时启动第二条 FFmpeg 读取 `rtsp://127.0.0.1/live/0`，`-c:v copy` 输出 MPEG-TS（H.265、仅视频）走 HTTPS chunked PUT；不阻塞距离采样，也不影响原 MP4 与预录。
- **先启动 FFmpeg，再建立 TLS 连接**：连接期间的早期 MPEG-TS 放在默认 8 MiB 的有界内存队列里，连接好后补发（即使门已经关），避免 1–2 秒短开门因握手慢而丢流；`max_buffered_bytes` 可调。超过队列或握手失败时按失败记录，原 MP4 上传不受影响。
- 一次开门会话对应一个云端 `.ts` 切片（默认最长 1800 秒 = 30 分钟），云端目录 `/opt/yuandianome/live/<SN>/<YYYY-MM-DD>/<sessionId>.ts`，保留 30 天；不做小程序实时播放。
- 板端状态 `/yuandianome/state/live-push-status.json`（`idle/streaming/ok/failed/cancelled`）；日志搜索 `live_push_http`。实时流失败不回放，原有 `upload_http` 最终 MP4 上传独立保留。完整接口/验证见 [实时流文档](docs/live-streaming.md)。

## 状态与日志

- `/yuandianome/state/status.json` — 当前门/录制/会话状态
- `/yuandianome/state/wifi_status.json` — `mode=ap|sta`, `state`, `serial`, `last_error`, 扫描列表
- `/yuandianome/state/heartbeat-status.json` — 心跳状态、设备 SN、`was_bound`
- `/yuandianome/state/heartbeat-bound.json` — 是否曾经绑定成功（解绑自动回 AP 的防误触发）
- `/yuandianome/state/upload-queue.json` / `upload-status.json`
- `/yuandianome/state/live-push-status.json` — 最近一次开门实时流状态
- `/yuandianome/logs/service.log` — 录制/心跳/上传日志；`/yuandianome/logs/wifi.log` — 配网日志

## 测试

```sh
cd yuandianome-hardware
python3 -m unittest discover -s tests
```

覆盖门状态机、标定、插件加载、会话、预录、上传 HTTP、开门实时推流、心跳（含未绑定 SN 不误 reset）、SN 身份与 WiFi 配网状态机。

板端调试/时延复现可用 `tools/measure_latency.py`（运行前先停止 `S99yuandianome`）。

## 文档

- [硬件识别、接线与引脚依据](docs/hardware-plan.md)
- [硬件插件架构与事件](docs/plugin-architecture.md)
- [WiFi 配网与联网](docs/wifi-setup.md)
- [门事件 MP4 上传](docs/upload.md)
- [开门实时流推送与云端录制](docs/live-streaming.md)
- [在线心跳与设备身份](docs/backend-heartbeat.md)
- [开门录像启动时延分析](docs/latency-analysis.md)
- [rkipc GOP 设置与实测](docs/rkipc-gop-tuning.md)

## 原型注意事项

- 配网热点是开放热点（无密码，但 AP 客户端仅允许 DHCP/DNS/门户），共享 `X-Ome-Device-Secret` 仅作为旧样机/本地调试回退。后端已支持每设备独立密钥（`ome_device.device_secret_hash`）：通过 `POST /app-api/ome/device/secret/reset` 或运营后台重置接口获取设备密钥并写入 `settings.secret` 后，共享密钥对该设备失效；量产仍需补齐配网阶段安全边界。
- 板端无 RTC 电池；掉电后时间可能回到 2021 年，长期部署建议 RTC 电池或 NTP。
- 上电时门需处于关闭状态；若上电时开着门，关门后需要重启重新标定。
- `rkipc` 常驻占用摄像头；当前录像是从它的 RTSP 抓流，摄像头硬件保持供电。
- `vision_gate.py` 是实验性活动窗口状态机，默认不参与主流程。
- 仓库未附 License；对外开源的授权方式请与项目维护者确认。
