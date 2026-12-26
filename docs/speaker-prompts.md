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

- `door_open.wav`：普通话女声 **“门已开”**，约 1.57 s
- `door_closed.wav`：普通话女声 **“门已关”**，约 1.54 s
- Windows SAPI `Microsoft Huihui Desktop`（zh-CN）通过 SSML 生成：在“门”和“已开/已关”
  之间加 120 ms 停顿、语速 slow，让短句更清楚；裁掉首尾多余静音后转成
  16 kHz / 双声道 / S16_LE。原始合成音频用本机中文语音识别验证，识别为“门一开”
  （同音）/“门已关”。
- 上一版“开门”/“关门”语音包保留在板端
  `/yuandianome/backup/sounds-voice-kaimen-guanmen/`；最初的两声音调在
  `/yuandianome/backup/sounds-tone-original/`。
- 原先的两声上升/下降音调 WAV 已保留在板端
  `/yuandianome/backup/sounds-tone-original/`，可随时换回。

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
  `DAC LINEOUT Volume=18/30 (60%, -12 dB)`、`DAC HPMIX Volume=1 (0 dB)`。
  （依次按用户要求 20% → 40% → 60% 调整；`DAC HPMIX` 不升到 +6 dB 的档。）
- 服务重启后 `amixer sget` 显示 `[60%] [-12.00dB]`。
- 原厂开机试音 WAV 已改名禁用并备份；不会以原 volume 50 自动响。
- 已用该配置实际调用插件：`door.opened` → `door_open.wav` 返回 0；
  `door.closed reason=max_record_s` 不启动新 aplay；`door.closed reason=distance_returned`
  → `door_closed.wav` 返回 0。

## 若要改音色

直接替换 `/yuandianome/sounds/` 下两个同名 WAV 并保持文件可读即可；不需要改代码或重启服务
（插件每次事件会重新检查文件）。如果希望改事件映射/过滤，修改 `config.json` 后重启
`S99yuandianome`。不要把 `DAC LINEOUT`/`DAC HPMIX` 调高，否则会越过当前 60% 音量上限。

## 2026-12-26 用户试听反馈、40% 音量与语音包

- 用户反馈 20% 的双短音只像“嘟”的一声，要求调到 40%。已把
  `apply_safe_speaker_volume()` 的 `DAC LINEOUT Volume` 从 6 改为 **12/30**
  （40%，-21 dB），`DAC HPMIX` 保持 1（0 dB）。重启服务后确认显示
  `Mono: 12 [40%] [-21.00dB]`。
- 用户随后明确想听人声“开门”“关门”，已将两个 WAV 替换为普通话语音包。
- 新语音包已在 40% 下经 `speaker_alsa` 实际触发：`door.opened` → `door_open.wav`、
  `door.closed reason=distance_returned` → `door_closed.wav`，两次 aplay 返回 0。

## 2026-12-26 最新：门已开 / 门已关，音量 60%

- 按用户最新要求，把措辞改为 **“门已开” / “门已关”**；输出 WAV 仍为
  `door_open.wav` / `door_closed.wav`，事件映射与 `door.closed` 的 reason 过滤不变。
- 音量改到 `DAC LINEOUT Volume=18/30 (60%, -12 dB)`，`DAC HPMIX=1 (0 dB)`；
  已重启服务并确认显示 `[60%] [-12.00dB]`。
- 已通过实际插件再次播放两条新语音，`aplay` 均返回 0；语音时长约 1.57 s / 1.54 s，
  短于最短约 1.7 s 的开→关事件间隔（开门事件后 5 点窗口 + 1.2 s 保持），不会因
  上一句还在播放而使正常的首次关门提示被跳过。
