# 元点ome · 硬件插件架构

更新时间：2026-12-24

## 1. 从硬编码装配改成微内核

重构前已经有 `DistanceSource` / `CameraRecorder` / `MicrophoneRecorder` 三个 Protocol，但 `main.py` 仍然直接 import 并 `new` 三个具体类，`YuandianomeController` 也只写了固定的录像流程。那时加一个喇叭（或上传器、关键词唤醒）必然要改 `main.py`、`session.py`、`config.py`，还不是可插拔框架。

现在采用 **微内核 + 插件注册表 + 能力槽 + 事件**：

```text
config.json 的 plugins[]
          │
          ▼
yuandianome.main
  ├─ PluginRegistry.discover()   自动发现 yuandianome/plugins/*.py 的 PLUGIN
  ├─ PluginManager.load()       按配置实例化、启用/禁用、登记能力槽
  ├─ PluginManager.startup()    依次 startup()
  │
  ├─ require("distance") ─→ DistanceReading ─→ DoorStateMachine
  ├─ require("camera")   ─┐
  ├─ require("microphone")┴→ YuandianomeController（会话编排/封装/存储）
  │                              │ 发布 Event
  │                              ▼
  └─ PluginManager.emit() ─→ 所有插件的 on_event()
```

核心代码只面向稳定契约：标准采集角色是 `distance` / `camera` / `microphone` 三个**唯一能力槽**；其他扩展（喇叭、上传器、关键词检测等）是事件插件（`capability=None`，可同时存在多个）。`main.py` 不再 import 任何具体驱动、ffmpeg/arecord 参数或喇叭实现。

## 2. 目录与职责

| 文件 | 职责 |
|---|---|
| [`yuandianome/events.py`](../yuandianome/events.py) | `Event(name, at, data)` 数据类和事件名常量 |
| [`yuandianome/plugins/base.py`](../yuandianome/plugins/base.py) | `Plugin` 基类：`startup()` / `shutdown()` / `on_event()` / `publish()` |
| [`yuandianome/plugins/registry.py`](../yuandianome/plugins/registry.py) | `PluginRegistry` 自动发现、`PluginManager` 加载/能力槽/生命周期/事件分发/错误隔离 |
| [`yuandianome/plugins/distance_vl53l1x.py`](../yuandianome/plugins/distance_vl53l1x.py) | VL53L1X 测距插件，提供 `distance` 槽 |
| [`yuandianome/plugins/camera_rtsp.py`](../yuandianome/plugins/camera_rtsp.py) | RTSP 摄像头插件，提供 `camera` 槽 |
| [`yuandianome/plugins/microphone_alsa.py`](../yuandianome/plugins/microphone_alsa.py) | ALSA 麦克风插件，提供 `microphone` 槽 |
| [`yuandianome/plugins/speaker_alsa.py`](../yuandianome/plugins/speaker_alsa.py) | 事件驱动的喇叭示例插件（默认 disabled） |
| [`yuandianome/main.py`](../yuandianome/main.py) | 只做插件装配、能力槽查询、标定、主循环、信号收尾 |
| [`yuandianome/session.py`](../yuandianome/session.py) | 不认识任何插件类型，只调用注入的相机/麦克风/测距契约并发布事件 |

原始的低层模块（`distance.py`/`sensors/`、`camera.py`、`microphone.py`）继续保留，仍是**只管一种硬件**的适配器；插件文件只是给它们加上统一的配置入口和生命周期，没有把硬件逻辑混进编排器。

## 3. 插件契约

插件放在 `yuandianome/plugins/`，文件名随意（不能以下划线开头或叫 `base`/`registry`），模块里暴露一个类，例如 `PLUGIN = MyHardwarePlugin`：

```python
from yuandianome.plugins.base import Plugin
from yuandianome.events import Event

class MySpeaker(Plugin):
    plugin_id = "my_speaker"      # 与 config 里 plugins[].id 对应；必须唯一
    capability = None             # 核心采集角色填 distance/camera/microphone

    def __init__(self, settings): # settings 来自该插件自己的配置字典
        super().__init__(settings)

    def startup(self):            # 打开长生命周期资源（可选）
        ...

    def on_event(self, event: Event):
        if event.name == "session.saved":
            path = event.data["path"]   # 必须快速返回，耗时工作放自己的线程
            ...

    def shutdown(self):           # 释放资源；逆序调用（可选）
        ...

PLUGIN = MySpeaker
```

核心约束：

- `capability` 有值时必须提供对应接口：`distance` → `read(timeout_s)/close()`；`camera` → `start(work_dir)/stop()/abort()`；`microphone` 同 camera。同一种采集能力只能启用一个插件（重复会在 `failures` 里报错）。
- 事件插件设置 `capability=None`，可以启用多个。
- `on_event()` 在事件发布线程中**同步**调用；必须快速返回，耗时工作请放到插件自己的线程（`speaker_alsa` 用异步 `subprocess.Popen`）。
- 插件的 `on_event` 抛异常会被 `PluginManager` 记录，不会影响其它插件或服务主循环。
- `startup()` 失败会记入 `PluginManager.failures`，不会被放进 `active_ids`；核心能力缺失时 `require()` 抛 `PluginError`，由 `main.cmd_run` 记录并退出。
- 插件可调用 `self.publish("my.event", **data)` 发布自定义事件；例如以后关键词检测插件检测到“原点”后发布 `keyword.detected`，另一个喇叭插件可把它映射到提示音，上传插件也可监听。
- 新增插件必须重启 `S99yuandianome` 才生效（没有热加载）；插件运行在主进程，不是进程级隔离。

## 4. 配置格式

`config.example.json` 已改为插件配置（旧 `distance`/`camera`/`microphone` 顶层格式仍可 `AppConfig.load` 自动迁移，运行日志不需要改配置）：

```json
{
  "plugins": [
    {"id": "distance_vl53l1x", "enabled": true,
     "settings": {"bus_path": "/dev/i2c-2", "address": 41, "timeout_s": 0.25}},
    {"id": "camera_rtsp", "enabled": true,
     "settings": {"rtsp_url": "rtsp://127.0.0.1/live/0", "ffmpeg": "ffmpeg", "transport": "tcp",
                  "ready_timeout_s": 8.0, "ready_min_bytes": 32768, "stop_timeout_s": 10.0}},
    {"id": "microphone_alsa", "enabled": true,
     "settings": {"device": "hw:0,0", "card": 0, "sample_rate": 16000, "channels": 2,
                  "hpf_numid": 8, "adc_gain": 2, "digital_volume": 211}},
    {"id": "speaker_alsa", "enabled": false,
     "settings": {"aplay": "aplay", "device": "hw:0,0",
                  "sounds": {"door.opened": "/yuandianome/sounds/door_open.wav",
                             "session.saved": "/yuandianome/sounds/saved.wav"}}}
  ],
  "door": { "...": "与原配置相同" },
  "finalize": { "...": "与原配置相同" },
  "storage": { "...": "与原配置相同" },
  "runtime": { "...": "与原配置相同" }
}
```

完整字段以 [config.example.json](../config.example.json) 为准。配置里的数字/布尔值由各插件自行解释；不再需要为每个新硬件修改 `yuandianome/config.py`。

查看自动发现的插件及当前启用状态（不打开硬件）：

```sh
cd /yuandianome/app
PYTHONPATH=/yuandianome/app python3 -m yuandianome --config /yuandianome/config.json plugins
```

## 5. 事件表

`Event.at` 用单调时钟秒；`Event.data` 是下面字段的字典。事件不是业务状态机；门状态仍由 `door.py` 全权决定。

| 事件名 | 何时发出 | 主要 data 字段 | 典型用途 |
|---|---|---|---|
| `service.started` | 控制器装配好、进入主循环前 | `plugins` | 插件标记服务就绪 |
| `door.opened` | 判定开门、会话对象创建后，**摄像头开始阻塞前** | `session_id`, `median_mm`, `baseline_mm` | 喇叭即时提示音、外部灯/屏、统计 |
| `session.started` | 摄像头/麦克风都尝试启动后（至少一个成功） | `session_id`, `work_dir`, `camera_started`, `microphone_started`, `errors` | 上传器/监控知道工作目录已建 |
| `door.closed` | 已先停麦克风再停摄像头后、封装前 | `session_id`, `reason`, `median_mm` | 关门后的非侵入提示、其它后处理 |
| `session.saved` | 封装、校验并原子发布完成后 | `session_id`, `path`, `size_bytes`, `media_duration_s`, `door_open_duration_s`, `end_reason` | 上传云、本地索引、清理等 |
| `session.failed` | 工作目录/采集启动/封装/发布失败 | `session_id`, `reason`, `error` | 告警、重试/补偿 |
| `service.stopped` | 会话收尾完成、关闭插件之前 | `{}` | 标记正常停机 |

插件可通过 `self.publish("自定义事件名", ...)` 发布额外事件。`PluginManager.emit` 会按插件加载顺序广播给所有已启动插件；单个处理器异常不会中断其它处理器或主循环。

## 6. 插入喇叭：完整例子

1. 硬件：板子有 MX1.25 2P 喇叭座（支持 8Ω 1W 喇叭），没有内置喇叭，需要接外接喇叭。
2. 把提示音 WAV 放到板子，例如 `/yuandianome/sounds/door_open.wav`、`/yuandianome/sounds/saved.wav`（目录可自建）。
3. 编辑 `/yuandianome/config.json`，把 `speaker_alsa` 的 `enabled` 改成 `true`；`sounds` 是 `事件名 → WAV 路径` 的映射（可以添加 `door.closed`、`session.saved` 或自定义事件）。
4. 重启 `/etc/init.d/S99yuandianome restart`。无需改 `main.py`、`session.py`、`interfaces.py`、`yuandianome/config.py`、`yuandianome/plugins/registry.py`。
5. 看 `/yuandianome/logs/service.log` 确认 plugin 启动和 `aplay` 行为；当前板子无喇叭，插件默认关闭，真机出声还未验证（代码路径只做了单元测试/模拟 `Popen`）。

`speaker_alsa` 内部是 `subprocess.Popen([aplay, "-q", "-D", device, wav])`：异步、不阻塞距离循环；上一次声音还在播放时跳过新声音；`shutdown` 会结束未结束的播放。插入式不等于“无需写插件”：新硬件仍需按契约写一个文件（喇叭示例已提供）。

## 7. 和后续 TODO 的关系

- **视频流式上传**：可写一个上传插件监听 `session.saved`，从 `event.data["path"]` 异步上传；若要做真正的低时延逐帧流式上传，则需要新增“原始帧/视频流能力槽”或新采集插件，当前 mux 后的会话事件只提供 MP4 路径。
- **时延处理**：由采集/封装/上传插件各自控制，事件时间用于串联，不影响门状态机的 10 Hz 主循环。
- **喇叭**：已提供 `speaker_alsa` 扩展示例，当前 default disabled。
- **“原点”关键词触发本地语音采集上传**：可作为一个事件插件（自己管理关键词检测线程/音频源）或新增 `voice_input` 能力槽；检测到后 `self.publish("keyword.detected", ...)`，上传插件和喇叭插件都可独立响应。
- 这些后续功能不需要继续往 `YuandianomeController` 里堆硬件分支；只需要新插件和配置项。

## 8. 验证

- 单元测试覆盖：自动发现四个内置插件；配置启用/禁用；未知插件和重复能力槽的报错隔离；`startup→emit→publish→shutdown` 生命周期；坏事件处理器不影响其它插件；旧 v1 配置迁移到 plugin 配置；`door.opened → session.started → door.closed → session.saved` 事件序列与 `session.saved.path`；`speaker_alsa` 的事件→`aplay` 映射与缺少音频文件时不启动。
- 综合测试从 24 项增至 **38 项**，全部通过。
- 2026-12-24 已部署：板端 `plugins` CLI 列出四个内置插件，前三个启用；启动日志为 `plugin disabled: speaker_alsa`、`BASELINE LEARNED median=3.0mm`、`plugins=distance_vl53l1x,camera_rtsp,microphone_alsa`，状态 `closed`、`recording=false`；服务重启前已有的 8 段录像（8 个 MP4 和 8 个同名 JSON，共 16 个文件）保留。新框架部署轮未人工触发一次开关门录制，事件流程由上文的单元测试覆盖。
