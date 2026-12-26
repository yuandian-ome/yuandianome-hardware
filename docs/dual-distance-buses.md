# 双 VL53L1X：两条独立 I²C 总线（2026-12-26）

新板 ADB 序列号 `2b6200cfa235c180`。两个传感器都是 VL53L1X，**不接 XSHUT、地址都为 `0x29`**，靠两条独立 I²C 控制器区分。

## 接线

| 信号 | 左侧第一只 | 右侧第二只 |
|---|---|---|
| VCC | P1-1 3V3 | 右侧排针 3V3 |
| GND | P1-6 | 右侧排针 GND |
| SCL | P1-3（I2C2_M0_SCL） | GPIO2_B0（I2C1_M1_SCL） |
| SDA | P1-5（I2C2_M0_SDA） | GPIO2_B1（I2C1_M1_SDA） |
| XSHUT | 不接 | 不接 |

右侧排针的 I2C1_M1 与 RGB 屏引脚复用。2026-12-26 已按用户确认 **禁用 RGB 屏** 释放引脚。

## 板端配置（已做）

- 持久化 `/etc/luckfox.cfg`：`I2C2_M0_STATUS=1`、`I2C2_M0_SPEED=100000`，新增
  `RGB_ENABLE=0`、`I2C1_M1_STATUS=1`、`I2C1_M1_SPEED=100000`
- 用 `luckfox-config` 的 `luckfox_rgb_app 0` / `luckfox_i2c_app 1 1 1 100000` 应用并同步 FDT
- 重启后 `i2cdetect -l` 中应有 i2c-1（ff320000.i2c）和 i2c-2（ff450000.i2c）
- 修改前配置备份：`/yuandianome/backup/luckfox.cfg.before-i2c1`、`fdt-before-i2c1.dtb`
- 当前若第二只尚未接好：`i2cdetect -y 1` 无 0x29；第一只是在 `i2cdetect -y 2` 的 0x29

## 程序配置

`/yuandianome/config.json` 中的 `distance_vl53l1x.settings`：

```json
{
  "devices": [
    {"name": "left", "bus_path": "/dev/i2c-2", "address": 41},
    {"name": "right", "bus_path": "/dev/i2c-1", "address": 41}
  ],
  "timeout_s": 0.25
}
```

`distance_vl53l1x` 保留旧单传感器 `bus_path`/`address` 的兼容性。

## 双传感器融合

- 启动校准给每只有效传感器分别求自己的关门基线 `b_i`；检测器使用的主基线是启动时
  `max(raw)` 的中位数 `B`。
- 每次读数把 `distance_mm` 合成为 `B + max_i(d_i - b_i)`（只用有效且参加过校准的传感器）。
  任一只传感器相对自己的关门基线增大量超过 `open_delta_mm=60` 即开门（OR）；两只都回到
  `close_delta_mm=30` 以内才关门。
- 少一只或某只接触不良时，该路显示 invalid，另一路仍能独立保留服务。**刚接上第二只后要重启
  `S99yuandianome`，让它重新参加双路关门基线校准；没有校准的传感器不会被误用。**
- `status.json` 新增 `distance_sensors`，逐只输出 `name/bus_path/address/valid/distance_mm/
  raw_status/error/baseline_mm`。
- 回归测试：`tests/test_dual_distance.py`（新旧配置、同地址两总线、OR、独立基线、缺一路）。

## 实时验证

接好第二只后：

```sh
/etc/init.d/S99yuandianome restart
cat /yuandianome/state/status.json   # distance_sensors 两路 valid=true
tail -n 40 /yuandianome/logs/service.log
```

当前（只接左侧）状态：left valid=true distance_mm 约 7–10 mm；right invalid（0x29 暂无应答），
baseline_mm=null。等第二只接线出现 `0x29` 后再重启取证。

## 双开门行为（2026-12-26 接线后复核）

- 两路实测都在线：`left` `/dev/i2c-2` 0x29（基线 9 mm）、`right` `/dev/i2c-1` 0x29（基线 23 mm）。
  `distance_mm` 是合成量：`23 + max(left-9, right-23)`。
- 任一扇门相对各自基线的原始读数越过 `baseline+60mm`（左侧约 69 mm、右侧约 83 mm）即
  后台预启动，经 5 点中位 + 0.6 秒确认后发**一次** `door.opened`；live_push 只启动一次 FFmpeg。
- 已开着一扇门时，另一扇再开不会改变 `detector.state=OPEN`，不会发第二次 `door.opened`，
  因此不会重启录制、不会中断 live_push。
- 先打开的门关闭、另一扇仍开：合成量仍高于阈值，保持同一个 session。
- 仅当两只传感器的合成量都回到关闭范围（`≤23+30=53mm`）并保持 1.2 秒，才发 `door.closed`，
  结束视频流和会话。`tests/test_dual_distance.py` 已覆盖这一序列（left开→right也开→left关→都关）。
- `runtime.max_record_s` 安全上限按用户确认保留，并从 180 秒调整为 **1800 秒（30 分钟）**。
  若任一门持续开超过 30 分钟，会强制收尾并进入 LATCHED；之后必须等两路回复到关闭范围
  才重新进入 CLOSED。重新进入 CLOSED 后，下次开门仍正常触发（预启动逻辑也会复位）。
