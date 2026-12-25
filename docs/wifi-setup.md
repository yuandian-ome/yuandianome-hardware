# WiFi 配网与联网（wifi_provision）

板端无可用 WiFi 时自行启动 SoftAP，手机连接后通过**新版小程序的 AP 配网流程**或
浏览器门户完成配网；连上家庭 2.4 GHz WiFi 并拿到 DHCP 后持久化凭据，下次上电自动回连；
连接失败或断线会回退 AP。

## 热点与配网流程

1. 板子通电，等待约 30–45 秒（首次没有保存凭据时约 10 秒）。手机 WiFi 列表出现
   **`YuanDianOme-`** 前缀的开放热点，名称为 `YuanDianOme-<wlan0 MAC 后4位大写>`，例如 `YuanDianOme-BFB0`；
   **无密码**。
2. 在新版小程序里进入 `+ → 添加设备`，按 `YuanDianOme-` 前缀匹配设备热点（兼容旧 `Ome-` 热点）：
   - **Android**：小程序可直接扫描并列出附近符合前缀的设备。点卡片后，小程序会自动
     `wx.connectWifi` 连接该热点（需开启系统定位并授权微信位置权限）。
   - **iPhone**：iOS 不允许小程序枚举附近 WiFi；`wx.getWifiList` 在当前 iOS 只会跳到
     “设置 → 微信”的权限页，拿不到热点列表。首次需在手机“设置 → 无线局域网”里点击
     `YuanDianOme-<4位后缀>`（无密码，提示无互联网时选继续使用），回到添加设备页点
     “检测设备热点”。之后读取板端列表、提交密码、切回家庭 WiFi 都自动完成。
3. 手机连上设备热点后，配网页调用 `GET http://192.168.4.1/api/scan`，直接列出板端
   扫描到的 2.4GHz 家庭 WiFi 供用户点选（不要求手动输入 SSID；点“重新获取”可再拉一次）。
   选中后只输入密码并提交。新版小程序调用：

   ```http
   POST http://192.168.4.1/api/wifi
   Content-Type: application/json

   {"ssid":"Home-2.4G","password":"********","sn":"YuanDianOme-BFB0"}
   ```

   设备成功收到后立即返回：

   ```json
   {"code":0,"msg":"已收到配网信息","data":{"sn":"<硬件序列号>"}}
   ```

   `sn` 返回真实硬件序列号，不信任客户端传的 `sn` 字段（小程序实际把设备热点 SSID 填在这里）。
4. 板端关闭 AP，切到 STA 模式连接家里 WiFi；**WPA 关联成功且 DHCP 拿到 IP** 后才持久化
   凭据到 `/yuandianome/wifi/saved.conf`。
5. 手机切回家庭 WiFi（小程序等 `settleDelay`，默认 1200 ms）后，继续用返回的 `sn`、
   `wifiSsid`、`provisioned=true` 调 `createDevice`。
6. 失败时约 22 秒后回到 AP waiting；重试。整个过程 Captive Portal 自动跳转是关闭的
   （系统连通性探测返回成功），不会自动弹登录页。

其它行为：

- 有已保存凭据：开机自动连接；连续约 22 秒连不上会回退 AP。
- 运行中掉线：`wpa_supplicant` 自动重连；约 90 秒仍连不上也回退 AP。
- 只扫描/连接 **2.4 GHz**；支持隐藏 WiFi（门户 `/api/connect` 的 `hidden`）。
- `wifi_provision reset` 删除已保存 WiFi 凭据并重启 WiFi 管理器；需重新进入配网 AP。
- 设备心跳收到 `1020001005`（明确解绑）时会自动 reset + 重启 WiFi 管理器回 AP。

## HTTP 接口

具体实现以 `/yuandianome/app/yuandianome/wifi_provision.py` 为准。

| 接口 | 说明 |
|---|---|
| `POST /api/wifi` | **新版小程序配网接口**：`{ssid,password,sn}` → `{code:0,data:{sn}}`；成功后异步切 STA |
| `GET /api/status` | 当前 `mode`（ap/sta）、`state`、`serial`、`last_error`、网络列表等 |
| `GET /api/scan` | 返回板端扫描到的 2.4G 网络：`{networks:[{ssid,signal_dbm,channel}]}`；配网页用它列出可选家庭 WiFi |
| `POST /api/connect` | 旧浏览器门户用：`{ssid,password,hidden}` → `202 {ok:true}`，同样启动 STA 连接 |
| `GET /` 或 `/index.html` | 手动配网页面（仅 Host 为 `192.168.4.1` 时返回该页面） |

`/api/wifi` 的 `code` 为 `0`/`200` 才表示成功；校验错误返回 HTTP 400 + `{code:400,msg,error}`，
已有配网请求处理中返回 HTTP 409。旧 `/api/connect` 的错误响应同时保留 `error` 字段兼容。


## 文件与状态

- 入口脚本：`/etc/init.d/S99zwifimgr`（在 S99yuandianome 之后启动）
- 配网逻辑：`/yuandianome/app/yuandianome/wifi_provision.py`
- 已保存 STA 配置：`/yuandianome/wifi/saved.conf`（SSID + PBKDF2 派生 PSK，不存明文密码），
  同时同步到 `/etc/wpa_supplicant.conf`
- 临时配置：`/yuandianome/wifi/hostapd.conf`、`dnsmasq.conf`、`candidate.conf`、`scan.json`
- 状态：`/yuandianome/state/wifi_status.json`（`mode=ap|sta`、`state=waiting|connecting|connected`、
  `last_error`、`ap_ssid`、`serial` 等）
- PID：`/yuandianome/state/wifi_manager.pid`；日志：`/yuandianome/logs/wifi.log`

手工切换 WiFi（旧 WiFi 仍可用时）：

```sh
cd /yuandianome/app
PYTHONPATH=/yuandianome/app python3 -m yuandianome.wifi_provision reset
/etc/init.d/S99zwifimgr restart
```

有已保存 WiFi 时不要直接改 `/etc/wpa_supplicant.conf`，配网管理器开机会从
`/yuandianome/wifi/saved.conf` 恢复。

## 解绑自动回 AP

设备被明确释放后，服务端心跳接口返回 `1020001005`；心跳插件在确认 `was_bound=true` 时
自动执行上述 reset + `S99zwifimgr restart`，回到新的 `YuanDianOme-<MAC后4位>` 开放 AP 供再次绑定。
清库/回滚/租户不一致返回通用 `1020001000`，不会清 WiFi。协议细节见
[心跳文档](backend-heartbeat.md)。

## 安全边界

- AP 为**开放热点（无 WPA 密码）**；AP 客户端防火墙只允许 DHCP、DNS、HTTP 配网门户，
  其它流量 DROP。这适合开发/原型；量产应增加物理在场证明、限时配网窗口等控制。
- Captive Portal 自动跳转关闭，配网页仍需手动打开或由小程序调用。
- `/api/wifi` 返回真实硬件序列号；不接受客户端传入的 SN 作为身份。
- 无物理“重新配网”按键；量产建议增加长按恢复出厂/重配网。
