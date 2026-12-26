# 开门 / 关门提示音（2026-12-26）

## 当前配置

`/yuandianome/config.json` 的 `speaker_alsa` 已启用：

```json
{
  "id": "speaker_alsa",
  "enabled": true,
  "settings": {
    "aplay": "aplay",
    "device": "hw:0,0",
    "sounds": {
      "door.opened": "/yuandianome/sounds/door_open.wav",
      "door.closed": "/yuandianome/sounds/door_closed.wav"
    },
    "when": {"door.closed": {"reason": "distance_returned"}}
  }
}
```

对应 WAV 同时保存在仓库 `deploy/sounds/`（部署副本在 `/yuandianome/sounds/`）。

- `door_open.wav`：0.63 s，523.25 Hz → 783.99 Hz，上升两声“叮咚”
- `door_closed.wav`：0.63 s，783.99 Hz → 523.25 Hz，下降两声“叮咚”
- 16 kHz / 双声道 / S16_LE，15 ms 渐变，峰值 0.8 FS

## 事件行为

- `door.opened`：一扇门打开并正式被状态机确认 → 播一次开门音；双开门期间第二扇再开不会重复
  `door.opened`，因此不重复播放，也不重启录像/实时流。
- `door.closed`：两扇门都关闭、会话收尾并先停麦克风/摄像头后发出；只有
  `data.reason == "distance_returned"` 才播关门音。
- 30 分钟 `max_record_s` 强制收尾、服务停止等也会发 `door.closed`，但 `when` 过滤使其不播
  关门音（不是真的两门关闭）。之后两门回到关闭范围只回到 CLOSED，不再发新事件。
- 检测到开门后立即后台预启动；提示音由 `speaker_alsa` 在事件回调里用
  `aplay -q -D hw:0,0 <wav>` 异步播放，不阻塞距离循环或会话流程。

## 音量保护

- `deploy/S99yuandianome` 的 `apply_safe_speaker_volume()` 在每次服务启动时设置：
`DAC LINEOUT Volume=12/30 (40%, -21 dB)`、`DAC HPMIX Volume=1 (0 dB)`。
（最初为 20%，用户试听后要求调到 40%；`DAC HPMIX` 不升到 +6 dB 的档。）
- 重启整板后已复核这两个值；`amixer sget` 显示 `[40%] [-21.00dB]`。
- 原厂开机试音 WAV 已改名禁用并备份；不会以原 volume 50 自动响。
- 已用该配置实际调用插件：`door.opened` → `door_open.wav` 返回 0；
  `door.closed reason=max_record_s` 不启动新 aplay；`door.closed reason=distance_returned`
  → `door_closed.wav` 返回 0。

## 若要改音色

直接替换 `/yuandianome/sounds/` 下两个同名 WAV 并保持文件可读即可；不需要改代码或重启服务
（插件每次事件会重新检查文件）。如果希望改事件映射/过滤，修改 `config.json` 后重启
`S99yuandianome`。不要把 `DAC LINEOUT`/`DAC HPMIX` 调高，否则会越过当前 40% 音量上限。

## 2026-12-26 用户试听反馈与 40% 复核

- 用户反馈在 20% 时听到像一声“嘟”，要听清开门声，要求调到 40% 再试。
- 已把 `apply_safe_speaker_volume()` 的 `DAC LINEOUT Volume` 从 6 改为 **12/30**
  （40%，-21 dB），`DAC HPMIX` 保持 1（0 dB）。重启服务后 `amixer sget` 已确认
  `Mono: 12 [40%] [-21.00dB]`。
- 已通过实际插件再次分别触发 `door.opened` → `door_open.wav`、`door.closed
  reason=distance_returned` → `door_closed.wav`，两次 aplay 退出码均为 0。
- 提示音仍是两短音设计：开门 523.25 Hz→783.99 Hz，关门 783.99 Hz→523.25 Hz，
  各两个音之间隔 60 ms。若 40% 仍听成单声，需先排查是否有别的单频提示源，或把音色
  改成更容易分辨的长音/语音包。
