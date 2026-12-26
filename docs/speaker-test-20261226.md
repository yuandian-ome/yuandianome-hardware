# 新板喇叭检测与音量受限播放测试（2026-12-26）

测试板 ADB 序列号 `2b6200cfa235c180`。用户接上喇叭后做了一次短促、低音量测试。

## 硬件识别

- `aplay -l`：ALSA card 0 `rv1106-acodec`，Playback device 0；设备节点 `pcmC0D0p`
- 播放路径的 mixer：
  - `DAC LINEOUT Volume`：raw 0–30，官方 dB 标尺最小 -39 dB、步进 1.5 dB、
    raw 26 = 0 dB、raw 30 = +6 dB；测试前为 26
  - `DAC HPMIX Volume`：有效 1/2，1=0 dB、2=+6 dB；测试前/测试中为 1
- 没有喇叭插入检测电路；“是否响”要实际播放并用麦克风/人耳确认

## 音量限制（先于播放执行）

- 将 `DAC LINEOUT` 从 raw 26 降到 **raw 6 = 20%（-30 dB）**
- `DAC HPMIX` 保持 **1 = 0 dB** 前级，不使用 +6 dB 的 2
- 原 mixer 全量备份：`/yuandianome/backup/mixer-before-speaker-test.txt`
- 已把安全音量写入 `deploy/S99yuandianome` 的 `apply_safe_speaker_volume()`，
  每次 `start`（含开机）都设回上述值；重启后实测仍为 `6 [20%] [-30.00dB]` / `1 [0.00dB]`
- 发现原厂 `RkLunch.sh` 每次开机若存在 `/oem/usr/share/speaker_test.wav` 会以
  `--set_volume 50` 播放测试音。为避免下次重启突然发声，已把该文件改名为
  `/oem/usr/share/speaker_test.wav.disabled-low-volume`，并备份到
  `/yuandianome/backup/speaker_test.vendor-original.wav`

## 播放与回采验证

- 测试 WAV：0.76 s，16 kHz 双声道 S16_LE，523.25 Hz 0.28 s + 静音 0.10 s +
  783.99 Hz 0.28 s + 静音 0.10 s，带 15 ms 渐变，峰值 0.8 FS（`/tmp` 临时文件）
- `aplay -q -D hw:0,0 <wav>` 返回 **0**，实际耗时约 0.88 s，无报错
- 为验证确实出声，临时停 `S99yuandianome` 释放板载麦克风，用
  `arecord -D hw:0,0 -f S16_LE -r 16000 -c 2 -d 4` 同步录音，然后重启服务
- 录音通道 0 的频谱在预期时段出现明显信号：
  - 523 Hz 窗口相对邻域噪声约 **+8~12 dB**
  - 784 Hz 窗口相对邻域噪声约 **+20~23 dB**
  - 可确认喇叭实际输出测试提示音（只做相对比较，不是绝对声压校准）
- 测试结束后服务已恢复并重新校准：left 基线 10 mm、right 基线 23 mm，两路 valid，
状态 closed；本次硬件测试时 `speaker_alsa` 仍 disabled。之后同日已完成开门/关门提示音
配置与启用，见 [speaker-prompts.md](speaker-prompts.md)。

注意：以上只证明当前板、当前喇叭、当前 20% 设置的低音量提示音正常；不替代扬声器长期
连续工作、固定安装或更大音量的验收。
