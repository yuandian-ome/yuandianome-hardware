# rkipc GOP 设置说明与实测记录

更新时间：2026-12-24。**当前选定并部署：主码流 `[video.0]` 的 `gop = 10`（25 fps → 0.4 秒关键帧间隔）。**
完整时延分析见 [latency-analysis.md](latency-analysis.md)，原始测量数组见
[rkipc-gop-results.json](rkipc-gop-results.json)。

## 1. 当前设置

| 项目 | 值 |
|---|---|
| 主码流 `[video.0]` | `gop = 10`，25 fps → 实际关键帧间隔约 **0.4 秒** |
| 子码流 `[video.1]` | 保持原值 `gop = 50`，本次不用于录像 |
| 其他编码参数 | 保持原厂值（H.265、CBR、2592×1944 @25fps，max_rate 4096 kbps） |
| 运行配置 | `/userdata/rkipc.ini` |
| 开机持久配置 | `/oem/usr/share/rkipc-mis5001-500w.ini`（`RkLunch.sh` 启动时复制到 `/userdata/rkipc.ini`） |
| 原始 gop=50 备份 | `/yuandianome/backup/rkipc-original-20261224/` |

当前线上状态已重启验证：两份配置的 `[video.0]` 都是 `gop=10`，用实拍 MP4 的 packet flags 复测
关键帧间隔为 **0.400 秒**。修改日期 2026-12-24；如需回滚，见第 4 节。

## 2. 实测结果

环境：元点ome 板端（Luckfox Pico Ultra W，RV1106G3）。测的是 **A+B 优化已部署**后的完整链路：
FFmpeg `-flush_packets 1`、`ready_min_bytes=8192`、摄像头/麦克风并行启动、原始越阈即后台预启动。
测距输入为 100 ms 节拍的合成阶跃（14 mm → 120 mm 保持 3 秒 → 14 mm）；
摄像头、麦克风、MP4 封装、ffprobe 校验均为真实链路流程，数据写入 `/tmp` 后清理。
时间 t=0 取原始测距第一次超过开门阈值。

每一档先改两份 rkipc 配置、重启板卡，再连续测 5 次；括号内为 5 次越阈→摄像头就绪的中位。

| 主码流 GOP | 关键帧间隔 | 越阈 → 摄像头就绪（5 次） | 中位 | 约 3.6 秒成片大小 |
|---:|---:|---:|---:|---:|
| 50（原厂） | 2.0 秒 | 1.142–2.714 秒 | 2.050 秒 | — |
| 25 | 1.0 秒 | 1.027–1.689 秒 | 1.282 秒 | — |
| **10（选定）** | **0.4 秒** | **0.975–1.387 秒** | **1.086 秒** | **0.38–0.44 MB** |
| 5 | 0.2 秒 | 0.834–1.079 秒 | 0.970 秒 | 0.70–0.73 MB |
| 1（极限测试） | 0.04 秒 | 0.817–1.024 秒 | 0.833 秒 | 1.88–1.99 MB |

GOP=10 选型定下并切回后，又用同一方法独立复核 5 次：摄像头就绪 **0.820–1.446 秒（中位 1.077 秒）**，
成片 **0.37–0.47 MB**，实际关键帧间隔仍为 0.400 秒。合并两次共 10 次：范围 **0.820–1.446 秒**，
中位 **1.0815 秒**，平均约 1.109 秒。所有测试 `errors=[]`，摄像头/麦克风启动和 `ffprobe` 校验通过。

### 为什么选 GOP=10 而不是 1

- 相比原厂 GOP=50（中位 2.05 秒），GOP=10 的中位约 1.08 秒，降到约一半。
- GOP=1 的中位 0.833 秒只比 GOP=10 快约 **0.25 秒**，但文件从 0.37–0.47 MB 增到
  1.88–1.99 MB，约 **4–5 倍**，编码器每帧都做 I 帧，CPU/发热/写入压力都更大。
- GOP=5 的中位 0.970 秒、文件 0.70–0.73 MB，是更快但更大的一档；GOP=10 是当前时延、存储、
  写入量综合最均衡的选择。

### 补充：优化前的时延

A+B 之前在 GOP=50 且没有 `-flush_packets 1` 时，静止低码率场景单次 `camera.start()` 为
3.826–6.377 秒；再加约 0.8–0.9 秒的测距去抖。A+B 解决了 FFmpeg 256 KiB 输出缓冲；GOP 调整
再消除了等待 2 秒关键帧的尾部。GOP=10 下剩余约 0.4 秒关键帧相位和约 0.7–0.8 秒 RTSP 建链是主要成分。
随后上线的方案 C 常驻滚动预录让每段会话直接从阈值前约 4 秒开始，不再等待这次建链/关键帧；
GOP=10 作为码率/存储的平衡设置保持不变（段边界仍约 0.4 秒，见[时延分析第 7 节](latency-analysis.md#7-方案-c常驻滚动预录已试运行)）。

## 3. 后续如何修改与验证

1. 先备份这两个文件（保持其它参数原样）：
   - `/userdata/rkipc.ini`
   - `/oem/usr/share/rkipc-mis5001-500w.ini`
2. 只改 **`[video.0]` 段的第一个 `gop`**。本板配置文件里 `gop` 出现两次：第一个属于主码流
   `[video.0]`，第二个属于 `[video.1]` 子码流；不要随手全局替换把子码流也改掉。
3. 两份文件都要写入相同的值。`RkLunch.sh` 开机时用 `/oem/usr/share/rkipc-mis5001-500w.ini`
   覆盖 `/userdata/rkipc.ini`；只改 userdata 在重启后会丢失。
4. 通过 `adb reboot` 重启板卡生效。不要依赖 `kill rkipc` 后手工拉起（之前实测 vendor 冷启不稳定，
   且可能十几秒内 RTSP 不就绪）；重启后等 `S99yuandianome` 恢复 `running` 与 `closed` 即可。
5. 检查两份配置：

   ```sh
   grep '^gop' /userdata/rkipc.ini
   grep '^gop' /oem/usr/share/rkipc-mis5001-500w.ini
   ```

   期望各有两行：`gop = 10`（主码流）和 `gop = 50`（子码流）。

6. 生效验证不要只看 ini：录一段新 MP4 后看 packet 的 key flag，关键帧时间差应约 0.4 秒。
   每档建议连续测 5–10 次越阈→摄像头就绪；只做一次很容易被关键帧相位误导。
   采集数据用 [measure_latency.py](../tools/measure_latency.py) 或看 `service.log` 中
   `PREARM start`、`DOOR EVENT opened`、`camera ready`、`microphone ready` 的时间戳。

## 4. 回滚到原厂 gop=50

- 原始备份在 `/yuandianome/backup/rkipc-original-20261224/`：
  `rkipc-userdata.ini` 和 `rkipc-oem.ini`（都是 gop=50）。
- 把 `rkipc-userdata.ini` 写回 `/userdata/rkipc.ini`，把 `rkipc-oem.ini` 写回
  `/oem/usr/share/rkipc-mis5001-500w.ini`，然后 `adb reboot`。
- 恢复后子码流仍是 50，关键帧间隔应回到约 2 秒；若要临时改用 GOP=5（0.2 秒），按第 3 节把
  `[video.0]` 的 gop 改为 5 即可，代价是成片约 0.70–0.73 MB（约 3.6 秒测试）。

## 5. 注意事项

- 本轮是**合成测距阶跃**加真实摄像头/麦克风/封装；没有让门实际物理开合。后续若换机/换模组，
  应重新做关键帧校验和 5–10 次真实开门统计。
- GOP=10 的实测以本次 3.6 秒测试为参考；不同场景码率/成片大小会波动。长期 eMMC 写入寿命、
  rkipc CPU 与发热建议在长期运行中观察。
- 方案 C 常驻滚动预录已试运行上线，详见[时延分析第 7 节](latency-analysis.md#7-方案-c常驻滚动预录已试运行)；
  它用常驻内存缓存覆盖阈值前约 4 秒，代价是常驻 ffmpeg-copy/arecord 和几 MB 内存。
