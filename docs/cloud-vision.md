# Cloud vision session (设备端)

`cloud_vision` 插件把一次开门会话接到 Ome 后端：

```
session.started
  → POST /app-api/ome/vision/start (deviceSn + requestId，服务端返回 sessionNo)
  → WSS /app-api/ome/vision/voice?sessionNo=...
  → hello / ready
  → ffmpeg 从 RTSP 抓 5 帧 → observe
  → question + speak_start + 二进制 PCM（24000Hz） + speak_done
  → aplay 播放问题
  → 从 audio.pcm 的当前位置录 5 秒 → 左声道 16k PCM → 二进制帧 → audio_end
  → answer_ack / answer_done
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
    "answer_record_s": 5.0
  }
}
```

- `device_sn` 留空时自动读板载序列号。`base_url` / `secret` 留空时如果启用了 `heartbeat_http`，会复用它的配置。
- `tenant_id` 改后会同时用于 REST 和 WS 握手。
- `secret` 不要提交到仓库，只放 `/yuandianome/config.json`。
- 默认 `enabled: false`，未填 `base_url` / `secret` / `device_sn` 时插件保持 idle，不会开始请求。

## 可选参数

| 参数 | 默认 | 说明 |
|---|---:|---|
| `observe_delay_s` | `0.0` | 门开事件后延迟多久开始抓 5 帧 |
| `frame_fps` | `4` | 抓帧帧率（约 1.2 秒拿到 5 帧） |
| `frame_width` | `640` | 帧宽度；高度按原比例 |
| `frame_timeout_s` | `25` | ffmpeg 抓 5 帧超时 |
| `answer_record_s` | `5.0` | 播完问题后录多少秒回答 |
| `turn_timeout_s` | `150` | 等待服务端一轮消息的超时 |
| `verify_tls` | `true` | WSS 是否校验 HTTPS 证书 |
| `status_path` | `/yuandianome/state/cloud-vision-status.json` | 当前 phase / sessionNo / 最近问题等状态 |

## 板端依赖

- 现有 `camera_rtsp` 与 RTSP 流（`rtsp_url`）
- `ffmpeg`（RTSP → 5 张 JPEG，只用命令行，不装 OpenCV）
- `aplay` 和已接好的扬声器（`speaker_device`）
- 现有 `microphone_alsa` 正在写的 `work_dir/audio.pcm`（16k 双声道，取左声道）
- 服务端已有 `/app-api/ome/vision/voice` 与 `/ome/vision/end`

## 测试

```sh
python3 -m unittest tests.test_cloud_vision tests.test_ws_client -v
python3 -m unittest discover -s tests
```

真机还需要验证：RTSP 二次连接能不能抓到 5 帧、aplay 是否出声、`audio.pcm` 的实时读取时序、板端 TLS 证书库。
