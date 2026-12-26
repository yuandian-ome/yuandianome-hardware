# 麦克风软件降噪测试（2026-12-26）

## 当前链路

- 麦克风：板载 ACODEC，`arecord -D hw:0,0 -f S16_LE -r 16000 -c 2 -t raw`
- 最终混流只取左声道，硬件 HPF 在每次采集开始时开启；`ALC AGC` 关闭。
- 原先没有软件降噪。新加 `finalize.audio_filter`（可选 FFmpeg 音频滤波链），
  在去掉首秒预热、统一成单声道之后、AAC 编码之前执行。

## 真实拾音样本

为了用真实环境而不是模拟噪声测试，我短暂停掉门控服务，通过 `arecord` 从板载麦克风
录了 36.86 s WAV；期间用户按要求敲击键盘（约 12–16 s 和 19–26 s 有明显瞬态），
其余为安静环境。录音保存在本地 `local-runtime/tmp/denoise_noise_test.wav`。

原始音频：

- 安静段 RMS 约 **421**（16-bit 计数，约 -37.8 dBFS）
- 键盘段 RMS 约 **764**，最大峰值达到 **32768**（有削顶）
- 19–26.5 s 的强声/人声段 RMS 约 **1359**

## 候选对比

在板端用 FFmpeg 4.4.4 的 `afftdn`（FFT 声学降噪）和 `highpass` 尝试了六组参数；
`nr` 越大、噪声底越低，安静段压得越狠，但人声可能发闷、机械感变强。
测试中较强参数（如 `nr=12`）后本机中文识别结果反而变差，因此没有直接选最强。

最终选用的保守方案：

```text
highpass=f=160,afftdn=nr=8:nf=-38:tn=1,volume=1.4
```

- 安静底噪：421 → **192**，约 **-6.8 dB**（降到约原来的 46% RMS）
- 键盘段：764 → **444**，约 **-4.7 dB**
- 强声/人声段：1359 → **1372**，约 **+0.1 dB**（用 `volume=1.4` 补回降噪损失）
- 峰值：32768 → **29030**，未削顶
- 本机中文语音识别仍能识别到原来的语音片段（较温和候选同样保留；强降噪候选变差）

36.86 s 的原始单声道与本方案对比文件位于 local-runtime/tmp：
`dn_base.wav`（原始单声道）、`dn_e2.wav`（降噪后）。

## 已集成并验证

- `MediaFinalizer(..., audio_filter=...)` 新增可选参数；`FinalizeSettings.audio_filter`
  默认空字符串，旧配置/旧行为不受影响。非空时插在 `asetpts` 后、`adelay` 前。
- 另有单测 `tests/test_mux.py`，全量测试 **87 项通过**。
- 板端 `/yuandianome/config.json` 的 `finalize` 已设置上述滤波链，并把
  `mux_timeout_s` 从 60 调到 **600 s**：降噪比普通混流更耗 CPU，36.86 s 样本完整
  finalize 约 **5.09 s**；30 分钟录音估算约 3 分钟，600 s 有足够余量。
- 用真实 `MediaFinalizer.finalize()` 对样本完整跑过：产出音频 MP4，AAC 16 kHz 单声道，
  时长 36.838 s，无错误；服务已重启并加载新配置，状态 closed，门基线 24 mm 正常。
- 音量和提示音不改：当前主音量仍为 `DAC LINEOUT 30/30 (100%, +6 dB)`。

设置要关闭降噪时把 `finalize.audio_filter` 改回空字符串并重启服务即可；文件
`/yuandianome/backup/config-before-audio-denoise.json` 是启用前备份，代码备份在
`/yuandianome/backup/code-before-audio-denoise/`。
