# 门事件 MP4 上传（upload_http）

`upload_http` 在 `session.saved` 事件到来后，把已经保存完成的 MP4 加入持久化队列，
由后台线程通过 HTTP/1.1 chunked 请求流式上传，失败按指数退避重试。网络 I/O 不阻塞
门传感器采样和下一次录像。

## 配置

在 `/yuandianome/config.json` 的 `plugins` 列表中设置：

```json
{
  "id": "upload_http",
  "enabled": true,
  "settings": {
    "url": "http://<video-host>:3000/api/videos/stream",
    "method": "PUT",
    "content_type": "video/mp4",
    "headers": {},
    "timeout_s": 30.0,
    "chunk_bytes": 65536,
    "max_attempts": 5,
    "retry_base_s": 2.0,
    "retry_max_s": 60.0,
    "verify_tls": true,
    "queue_path": "/yuandianome/state/upload-queue.json",
    "status_path": "/yuandianome/state/upload-status.json"
  }
}
```

- `config.example.json` 中 `upload_http` 默认关闭、URL 为空；`method` 的代码默认是 `POST`。
  若对接的流式接口是 `PUT /api/videos/stream`，请显式改为 `PUT`。
- `max_attempts=5`：达到上限后把该任务从队列移除并发布 `upload.failed`（`attempts` 为尝试次数）；
  `0` 表示无限重试。
- `verify_tls=true` 时会校验证书；自签名 HTTPS 需自行配置信任，不建议直接关闭。
- 可通过 `headers` 添加部署方的认证头（不要写进仓库）。

## 请求约定

- 仅发送**最终保存好的完整 MP4**（`records/YYYY-MM-DD/yuandianome_*.mp4`），不会上传半成品。
- 请求体：`Transfer-Encoding: chunked` 的完整文件；不预带 `Content-Length`。
  读取分块大小由 `chunk_bytes` 控制（默认 64 KiB）。
- 自动附加请求头：
  - `Idempotency-Key: <session_id>`
  - `X-Session-Id: <session_id>`
  - `X-Filename: <filename>`
  - `Content-Disposition: attachment; filename="<filename>"`
  - `Content-Type`：`settings.content_type`，默认 `video/mp4`
- 任何 2xx 响应视为成功；非 2xx 或网络错误按 `retry_base_s * 2^(attempt-1)` 退避，上限
  `retry_max_s`。重复上传使用相同 `Idempotency-Key`，服务端应做幂等处理。
- 如果文件在排队后丢失，会丢弃该任务并发布 `upload.failed`（原因 `file_missing`）。

## 状态与重试

- `/yuandianome/state/upload-queue.json`：待传/重试中的队列，服务重启后恢复。
- `/yuandianome/state/upload-status.json`：`last_result`、`last_session_id`、`last_error`、
  `last_attempts`、`last_status`、`last_bytes`、`last_chunks`、`last_elapsed_s` 等最近一次状态。
- 日志：`/yuandianome/logs/service.log` 中搜索 `UPLOAD`。
- 成功会发布 `upload.completed`；重试耗尽/文件丢失发布 `upload.failed`。

## 服务端需要做什么

本仓库只负责把 MP4 流式送到 `url`。目标服务端需：

1. 接受 `PUT`/`POST` + `Transfer-Encoding: chunked` 的请求体（或使用支持的 HTTP 框架读取流）；
2. 按 2xx 返回成功，非 2xx 返回错误；可记录 `Idempotency-Key` 做幂等；
3. 保存/回放/将视频写入业务媒体库（例如 `ome_media_asset`）由服务端或配套视频服务实现。
   仅上传成功不会自动出现在业务媒体列表。

参考的视频服务实现不在本仓库。板端通过发送 `upload.completed` 事件和状态文件反映上传结果。
