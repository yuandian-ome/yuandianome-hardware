# 在线心跳与设备身份（heartbeat_http）

`yuandianome/plugins/heartbeat_http.py` 是一个 event-only 插件：后台线程启动后立即上报一次
心跳，此后每 `interval_s`（默认 30 秒）上报一次；失败按指数退避（从 `retry_base_s` 2 秒到
`retry_max_s` 60 秒）重试，不阻塞门传感器采样和录像。

## 身份：硬件序列号，不是 deviceId

- `identity.read_board_serial()` 的读取顺序：
  1. `/proc/device-tree/serial-number`
  2. `/sys/firmware/devicetree/base/serial-number`
  3. 回退 `/sys/class/net/wlan0/address`（去掉冒号）
- 心跳请求发 `deviceSn`，**不发 `deviceId`**。板子/账号/家庭关系变化后 SN 不变，重新添加设备无需改配置。
- 配置 `heartbeat_http.settings.device_sn` 留空即可自动读取硬件序列号；仅调试时可显式覆盖。
- 服务端按 `deviceSn` 查当前绑定的设备（只认 `bound` 状态）；同一 SN 被解绑后可以重新绑定到新记录。

## 请求

- URL：`heartbeat_http.settings.url`，部署时填写（形如 `http://<backend-host>:48080/app-api/ome/device/events`）
- 方法：JSON `POST`
- 请求头：
  - `tenant-id`：`settings.tenant_id`，默认 `1`
  - `X-Ome-Device-Secret`：`settings.secret`（部署级密钥，不写入源码）
  - `Content-Type: application/json; charset=utf-8`
  - `Accept: application/json`

心跳 payload 主要字段：

```json
{
  "eventId": "heartbeat-<deviceSn>-<epoch-ms>-<sequence>",
  "deviceSn": "<hardware-serial>",
  "type": "heartbeat",
  "zone": "cold_front",
  "deviceTime": "2026-12-25T04:00:00.000Z",
  "power": "wall_usb",
  "firmware": "yuandianome 0.1.0",
  "signal": -43,
  "tofCm": 3,
  "storagePct": 73,
  "cameraStatus": "normal",
  "micStatus": "normal",
  "speakerStatus": "unknown"
}
```

- `signal` 由 `iw dev <interface> link` 的 `signal: -NN dBm` 解析；读不到时不带该字段。
- `battery` 仅在配置了数值时发送。
- `firmware` 默认取包版本（`yuandianome <version>`）。
- `tofCm` 取距离插件最近 5 秒内的有效融合读数（mm 转 cm 取整）；传感器无有效读数时不带该字段，用于服务端智能检测的关门 1–4cm 校验。
- `storagePct` 取录制分区（`settings.storage_path`，默认 `/yuandianome/records`）的剩余空间百分比 0–100。
- `cameraStatus` / `micStatus` 由对应能力插件进程状态派生：连续 pre-roll 进程存活为 `normal`，插件缺失或进程退出为 `abnormal`；非 pre-roll 配置且空闲为 `normal`。
- `speakerStatus` 仅在启用 `speaker_alsa` 插件时上报：`aplay` 可用为 `normal`，否则 `abnormal`；未启用为 `unknown`（设备页显示未上报）。
- 上述字段写入 `ome_device_shadow`（`wifi_rssi` / `tof_cm` / `storage_pct` / `camera_status` / `mic_status` / `speaker_status`），小程序“智能检测”与“网络状态”直接读取。

## 提醒事件上报（与设备设置开关联动）

`heartbeat_http` 同时监听内核事件总线，用独立后台线程向同一个 `/app-api/ome/device/events`
上报非心跳事件，不阻塞距离采样与录像状态机；`settings.report_events` 默认 `true`。

| 事件 `type` | 触发条件 | 板端开关门控（读取 `device-settings.json`） |
|---|---|---|
| `door_opened` | 收到 `door.opened` 内核事件 | 仅 `alertDoor` |
| `door_closed` | 收到 `door.closed` 内核事件 | 仅 `alertDoor`（用于云端结束会话） |
| `power` | 首次心跳成功后上报供电状态（`power` 字段，如 `wall_usb`） | 仅 `alertPower` |
| `last_gasp` | 调用 `report_last_gasp()` 或收到 `power.last_gasp` 事件（预留掉电检测接口） | 仅 `alertPower` |

说明：
- 设置下发只有 `/app-api/ome/device/events` 回包 `data.settings` 一条通道，由 `heartbeat_http`
  统一写入内存快照并持久化到 `settings_path`（默认同级 `device-settings.json`）；
  `cloud_vision`、`speaker_alsa` 只读取 `heartbeat_http` 的快照（未启用时回退只读缓存文件），
  不再各自缓存、写文件或额外拉取。
- 开关关闭时板端不上报对应事件，云端 `OmeAlertService` 仍保留同一套开关校验兜底。
- 事件 payload 包含 `eventId` / `deviceSn` / `type` / `zone` / `deviceTime` / `power` / `firmware`，
  开门/关门事件携带内核会话号 `sessionNo`。
- 当前硬件没有独立掉电检测电路，`last_gasp` 仅提供上报通道，待接入掉电信号源后触发；
  `power` 仅在插件启动后首次心跳成功且 `alertPower` 开启时上报一次。
- 事件发送失败最多重试 `event_max_attempts`（默认 3）次；业务错误码直接丢弃并记录日志。

## 回包约定

服务端业务回包为 `{"code": <int>, "msg": "...", "data": ...}`；`code=0` 为成功。
非 0 时插件记录错误并退避重试；只有特定错误码才会触发板端动作：

| code | 含义 | 板端行为 |
|---|---|---|
| `0` | 成功 | 标记 `was_bound=true`，清除退避；周期继续 |
| `1020001000` | 设备不存在 | 只记失败/退避，**不**重置 WiFi（清库/回滚/租户不一致等可能返回此码） |
| `1020001005` | 设备已解绑，请重新配网 | `was_bound=true` 或收到新的 `releaseId` 时，执行一次 WiFi 重置回 AP |

### 解绑后自动回配网 AP

触发链路：

1. 用户主动解绑、管理员删除设备/用户（级联）、管理员修改或清空 SN、把状态置为 `unbound`/`revoked`
   → 服务端写入 `ome_device_release` 释放记录（服务端实现）。
2. 心跳查不到 bound 设备时，若命中该 SN 的释放记录，回 `1020001005`；否则回通用的 `1020001000`。
   错误回包带 `data.releaseId`（对应 `ome_device_release.id` 最新一条），用于区分多次解绑。
3. 板端收到 `1020001005` 且 `was_bound=true`，或者 `releaseId` 是本地从未处理过的新值时：
   - `python3 -m yuandianome.wifi_provision reset`（清 saved.conf 等 WiFi 凭据）
   - `/etc/init.d/S99zwifimgr restart`（重启 WiFi 管理器，进入 `YuanDianOme-<MAC后4位>` 开放配网 AP）
4. 同一 SN 重新添加设备后清除释放记录；重新绑定成功并有一次心跳，`was_bound` 恢复 true。
5. 板端在 `heartbeat-bound.json` 持久化最后处理过的 `handled_release_id`。同一条 release 在重置
   并重新配网后再次遇到时不重复清 WiFi，避免配网循环；下一次用户解绑会生成新的
   `releaseId`，即使上一次重置后还没有心跳成功，也能立即再次回 AP。

防误触发：`heartbeat-bound.json` 持久化 `was_bound`（曾成功绑定）与 `handled_release_id`。
首次配网完成但还没在 App “添加设备”时收到旧 release 的 `1020001005` 不会重复清掉刚配好的
WiFi。**2026-12-26 修复的边界**：用户在 App 添加设备后、首次成功心跳到达前又主动解绑时，
`was_bound` 仍为 false；旧逻辑因此不重置。现在改成识别新的 `releaseId` 即使未成功心跳也
重置，并记住已处理的 id。`online` 的首次置位/120 秒无心跳自动离线属于服务端逻辑，不在本仓库。

## 配置与状态文件

```json
{
  "id": "heartbeat_http",
  "enabled": true,
  "settings": {
    "url": "http://<backend-host>:48080/app-api/ome/device/events",
    "secret": "<deployment-secret>",
    "tenant_id": "1",
    "interval_s": 30.0,
    "timeout_s": 5.0,
    "retry_base_s": 2.0,
    "retry_max_s": 60.0,
    "interface": "wlan0",
    "power": "wall_usb",
    "zone": "cold_front",
    "report_events": true,
    "event_max_attempts": 3,
    "status_path": "/yuandianome/state/heartbeat-status.json",
    "bound_state_path": "/yuandianome/state/heartbeat-bound.json",
    "storage_path": "/yuandianome/records"
  }
}
```

`bound_state_path` 可省略，默认如上。`/yuandianome/state/heartbeat-status.json` 记录
`last_result`、`last_error`、`last_ok_epoch`、`consecutive_failures`、`interval_s`、`was_bound` 等；
诊断时优先看这里。
