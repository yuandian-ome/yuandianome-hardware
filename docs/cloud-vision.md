# Cloud vision session (设备端)

`cloud_vision` 插件把一次开门会话接到 Ome 后端：

```
session.started
  → POST /app-api/ome/vision/start (deviceSn + requestId，服务端返回 sessionNo)
  → WSS /app-api/ome/vision/voice?sessionNo=...
  → hello / ready
  → 优先从云视觉专用子码流 ring buffer（/dev/shm/yuandianome-vision-ring）连续拼 3 秒
    H.265 MPEG-TS（无 ffmpeg 启动延迟、连续无空档、上传码率低），不可用时回退 ffmpeg 从 RTSP 截 3 秒
    → observe {video: base64}
  → 服务器 FFmpeg 抽 5 帧（板端不解码）
  → 若方向不清/没看到物品：服务端返回 observe_retry（软结果，不算失败），
    门仍开着时板端自动重拍并重发 observe，最多 observe_max_attempts 次；
    用尽后仍保持监控，等待 observe_idle_cooldown_s 后再开始下一轮观察
  → question + speak_start + 二进制 PCM（24000Hz） + speak_done
  → aplay 播放问题
  → 从 audio.pcm 的当前位置录 5 秒 → 左声道 16k PCM → 二进制帧 → audio_end
  → answer_ack / answer_done
  → 本轮处理完成后（committed / answer_done / aborted（取消）），只要门还开着，
    等待 observe_cooldown_s 后继续截下一段视频并 observe（一轮会话可处理多个物品）
door.closed
  → WS end (reason door_closed / timeout)
  → ended（服务端此时才写 observation / inventory belief）
```

插件运行在独立 daemon 线程，不阻塞 10 Hz 门距离循环。它不依赖 OpenCV 或第三方 Python 包；WebSocket 客户端是 `yuandianome/ws_client.py`（纯标准库）。

## 启用

在板端 `/yuandianome/config.json` 的 `plugins` 里加一项（或在已有 `cloud_vision` 条目上改）：

```json
{
  "id": "cloud_vision",
  "enabled": true,
  "settings": {
    "base_url": "https://yuandianome.top/app-api",
    "device_sn": "",
    "secret": "<与 heartbeat_http 相同的 X-Ome-Device-Secret>",
    "tenant_id": "1",
    "zone": "cold_front",
    "rtsp_url": "rtsp://127.0.0.1/live/0",
    "aplay": "aplay",
    "speaker_device": "hw:0,0",
    "observe_mode": "video",
    "video_clip_s": 3.0,
    "answer_record_s": 5.0
  }
}
```

- `device_sn` 留空时自动读板载序列号。`base_url` / `secret` 留空时如果启用了 `heartbeat_http`，会复用它的配置。
- 设备功能设置（`imageConsent` / `voiceConsent` / `broadcast` / `nightMute`）统一由 `heartbeat_http` 在心跳回包中更新并持有；`cloud_vision` 只读该快照，不单独缓存、不写 `device-settings.json`，也不再额外调用设置拉取接口。未启用 `heartbeat_http` 时仅回退只读本地缓存文件。
- `tenant_id` 改后会同时用于 REST 和 WS 握手。
- `secret` 不要提交到仓库，只放 `/yuandianome/config.json`。
- 默认 `enabled: false`，未填 `base_url` / `secret` / `device_sn` 时插件保持 idle，不会开始请求。

## 可选参数

| 参数 | 默认 | 说明 |
|---|---:|---|
| `observe_mode` | `video` | `video`：传短 clip；`frames`：兼容旧板端 5 帧上传 |
| `video_clip_s` | `3.0` | 板端 stream-copy 多长的 H.265 视频（不重编码） |
| `vision_ring_dir` | `/dev/shm/yuandianome-vision-ring` | 云视觉子码流预录分段目录（ring buffer） |
| `video_timeout_s` | `25` | 截短 clip 的超时 |
| `observe_max_attempts` | `4` | 每一轮观察最多发送几次 observe（含首次；重试耗尽后继续下一轮监控） |
| `observe_retry_interval_s` | `0.5` | 收到 observe_retry 后重拍前的等待秒数（门关会立即中断） |
| `observe_cooldown_s` | `1.5` | 一轮识别/问答完成后，开始下一轮观察前的等待秒数 |
| `observe_idle_cooldown_s` | `1.0` | 重试次数用尽后，开始下一轮观察前的等待秒数 |
| `observe_delay_s` | `0.0` | 门开事件后延迟多久开始截视频 |
| `frame_fps` | `4` | 仅 `observe_mode=frames` 时使用 |
| `frame_width` | `640` | 仅 `frames` 模式帧宽度 |
| `frame_timeout_s` | `25` | 仅 `frames` 模式抽帧超时 |
| `answer_record_s` | `5.0` | 播完问题后录多少秒回答 |
| `turn_timeout_s` | `150` | 等待服务端一轮消息的超时 |
| `verify_tls` | `true` | WSS 是否校验 HTTPS 证书 |
| `status_path` | `/yuandianome/state/cloud-vision-status.json` | 当前 phase / sessionNo / 最近问题等状态 |

## 板端依赖

- 现有 `camera_rtsp` 与 RTSP 流（`rtsp_url`）
- `ffmpeg`（只做 RTSP H.265 stream-copy → 短 MPEG-TS，不在板端解码/转码）
- `aplay` 和已接好的扬声器（`speaker_device`）
- 现有 `microphone_alsa` 正在写的 `work_dir/audio.pcm`（16k 双声道，取左声道）
- 服务端已有 `/app-api/ome/vision/voice`（`observe.video`）与 `/ome/vision/end`；服务端 FFmpeg 抽 5 帧

## 测试

```sh
python3 -m unittest tests.test_cloud_vision tests.test_ws_client -v
python3 -m unittest discover -s tests
```

真机还需要验证：RTSP 第三路连接能否稳定 stream-copy 2 秒、aplay 是否出声、`audio.pcm` 的实时读取时序、板端 TLS 证书库。
