# WiFi 配网与联网（wifi_provision）

板端在无可用 WiFi 时自行启动 SoftAP，手机连上后通过网页或配套小程序完成配网；
连上家庭 2.4 GHz WiFi 后持久化凭据，下次上电自动回连；连接失败会自动回退 AP。

## 配网流程

1. 板子通电，等待约 30–45 秒（首次没有保存凭据时约 10 秒）。手机 WiFi 列表出现
   **`yuandian-ome-0001`**，默认密码 **`00000000`**。
2. 手机连接该热点。**Captive Portal 自动跳转已关闭**：连接后不会自动弹系统登录页，
   手机若提示“此网络无法上网”请选择“保持连接”。
   - 手动方式：手机浏览器打开 **`http://192.168.4.1/`**
   - 小程序方式：使用配套小程序的“新设备配网”
3. 页面/接口扫描附近 2.4 GHz WiFi。选择网络（或手工输入 SSID）、填 WiFi 密码并提交。
4. 板子关闭 AP，切换到 STA 模式连接家庭路由器。只有 **WPA 关联成功且 DHCP 拿到 IP**
   后才会持久保存凭据。
5. 连接成功后热点消失，手机回到原 WiFi。可在路由器 DHCP 客户端中查找板子 IP。
6. 连接失败约 22 秒后热点重新出现；手机重新连到 `yuandian-ome-0001` 刷新页面可看到
   `last_error` 并重试。

其它行为：

- 有已保存凭据：开机自动连接；若连续约 22 秒连不上，自动回退 AP。
- 运行中掉线：先由 `wpa_supplicant` 自动重连；约 90 秒仍连不上也会回退 AP。
- 热点名称固定为 `yuandian-ome-0001`，不按 MAC 后缀变化。
- 板子只扫描/连接 **2.4 GHz**。
- 改过配网热点密码后，手机需“忘记网络”再重新输入；否则可能仍用缓存的旧密码。
- `wifi_provision reset` 删除已保存 WiFi 凭据并重启 WiFi 管理器；需重新进入配网 AP。

## HTTP 接口

具体实现与字段以 `/yuandianome/app/yuandianome/wifi_provision.py` 为准。

| 接口 | 说明 |
|---|---|
| `GET /api/status` | 当前 `mode`（ap/sta）、`state`、`serial`、`last_error`、网络列表等 |
| `GET /api/scan` | 扫描附近的 2.4G 网络：`{networks:[{ssid,signal_dbm,channel}]}` |
| `POST /api/connect` | body：`{ssid,password,hidden}`；提交后板端尝试 STA 连接 |
| `GET /` 或 `/index.html` | 手动配网页面（仅 Host 为 `192.168.4.1` 时返回该页面） |

系统连通性探测（如 Android `/generate_204`、iOS captive 检测等）返回成功/空内容，
不返回重定向，因此不会自动弹出门户。需要用户手动打开 `http://192.168.4.1/`
或使用小程序。

## 文件与状态

- 入口脚本：`/etc/init.d/S99zwifimgr`（在 S99yuandianome 之后启动）
- 配网逻辑：`/yuandianome/app/yuandianome/wifi_provision.py`
- 已保存 STA 配置：`/yuandianome/wifi/saved.conf`（SSID + PBKDF2 派生 PSK，不存明文密码），
  同时同步到 `/etc/wpa_supplicant.conf`
- 临时配置：`/yuandianome/wifi/hostapd.conf`、`dnsmasq.conf`、`candidate.conf`、`scan.json`
- 状态：`/yuandianome/state/wifi_status.json`（`mode=ap|sta`、`state=waiting|connecting|connected`、
  `last_error`、`serial` 等）
- PID：`/yuandianome/state/wifi_manager.pid`；日志：`/yuandianome/logs/wifi.log`

手工切换 WiFi（旧 WiFi 仍可用时）：

```sh
cd /yuandianome/app
PYTHONPATH=/yuandianome/app python3 -m yuandianome.wifi_provision reset
/etc/init.d/S99zwifimgr restart
```

有已保存 WiFi 时不要直接改 `/etc/wpa_supplicant.conf`，配网管理器开机会从
`/yuandianome/wifi/saved.conf` 恢复。没有物理“重新配网”按键；量产建议在结构/固件层
增加长按恢复出厂或按键重配网。

## 解绑自动回 AP

设备被明确释放后，服务端心跳接口返回 `1020001005`；心跳插件在确认 `was_bound=true` 时
自动执行上述 reset + `S99zwifimgr restart`，回到 `yuandian-ome-0001` AP 供再次绑定。
清库/回滚/租户不一致返回通用 `1020001000`，不会清 WiFi。协议细节见
[心跳文档](backend-heartbeat.md)。

## 安全边界

默认热点名/密码、`http://192.168.4.1` 和简单门户只适合开发/原型。量产应使用每台独立
配网密码、限制门户 API、验证输入长度/格式，并考虑配网阶段的物理在场证明。
