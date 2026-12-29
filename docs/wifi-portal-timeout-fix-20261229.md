# 配网页“读取设备扫描 WiFi 超时”排查（2026-12-29）

## 现象与根因

重烧录后，手机连接 `YuanDianOme-C226` 热点，但配网页调用
`GET http://192.168.4.1/api/scan` 超时。板端状态看起来是：

- `wifi_provision` 在跑，`hostapd` 和 `dnsmasq` 都在，扫描缓存有 10+ 个网络；
- 但 `ip -4 addr show wlan0` **没有 IPv4 地址**，所以手机拿不到合法
  `192.168.4.x` 网关，HTTP 请求超时；
- `dnsmasq` 日志出现 `DHCP packet received on wlan0 which has no address`。

不是 `/api/scan` 扫描慢：手工恢复地址后，`/api/scan` 响应约 **0.02 s**。

触发来自厂商 `rkipc`（重烧后相机恢复了，它也随之运行）。它和
`/etc/init.d/S99hciinit` 都会在 `wlan0` 上启动另一套 DHCP/WiFi 逻辑。
`rkipc` 的 netlink 监听会在配网 SoftAP 建立后执行：

```text
udhcpc -i wlan0 -T 1 -A 0 -b -q
killall -9 udhcpc
```

`udhcpc` 启动时的 deconfig 会把配网管理器刚设好的 `192.168.4.1/24` 清掉；
SoftAP 模式没有可给本机分配地址的上游 DHCP，于是网关地址一直丢失。
`S99hciinit` 自己也有 `ifconfig wlan0 up && udhcpc -i wlan0`。

## 已做的修复

1. 备份并注释 `/etc/init.d/S99hciinit` 里的：
   `ifconfig wlan0 up && udhcpc -i wlan0 > /dev/null 2>&1`
2. 为 **只给 `rkipc` 进程**额外加 `PATH`，指向
   `/yuandianome/bin/rkipc-shims/`；不给配网管理器改 PATH。
   修改 `/oem/usr/bin/RkLunch.sh` 的 rkipc 启动行为前缀：
   `PATH=/yuandianome/bin/rkipc-shims:$PATH`
3. shim 内容：
   - `udhcpc`：直接退出（rkipc 不需要、也不允许它自作主张抢 wlan0）
   - `killall`：忽略 `-9 udhcpc`，其它 killall 仍执行
   - `ifconfig` / `ip`：忽略涉及 `wlan0` 的调用
   - `route`：忽略涉及 `0.0.0.0` 的删除

备份：

- `/yuandianome/backup/S99hciinit.before-wifi-provision-fix`
- `/yuandianome/backup/RkLunch.before-rkipc-wifi-shim.sh`

## 验证

整板重启后超过 1 分钟继续检查：

- `wlan0` 保持 `192.168.4.1/24`
- 进程表里没有第二套 `udhcpc -i wlan0` / `wpa_supplicant`，只有 AP 所需的
  `hostapd`、`dnsmasq`
- `/api/status` HTTP 200，约 0.10 s
- `/api/scan` HTTP 200，约 0.02 s，返回 10 个网络
- 手机已重新获得 `192.168.4.x` 地址并能访问门户

注意：**重烧录会恢复厂商 RkLunch/S99hciinit 并通过相机服务恢复 rkipc 的 WiFi
副作用**；以后重烧后需要重新应用这两个修复，否则配网页会再次超时。

仓库现已包含可重复执行的修复脚本：
[deploy/fix-rkipc-wifi-conflict.sh](../deploy/fix-rkipc-wifi-conflict.sh)。
在板端以 root 执行后重启即可；脚本可重复运行。
