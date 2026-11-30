# 请求清单

```json
{
  "version": 1,
  "concurrency": 4,
  "requests": [
    {
      "id": "cover-a",
      "operation": "generate",
      "params": {"model": "你的模型名", "prompt": "蓝色抽象封面", "n": 2}
    },
    {
      "id": "edit-a",
      "operation": "edit",
      "params": {"model": "你的模型名", "prompt": "把背景改为浅蓝色"},
      "files": [{"field": "image[]", "path": "reference.png"}]
    }
  ]
}
```

- `id` 在批次内唯一（忽略大小写），仅用 ASCII 字母、数字、下划线和连字符，以字母或数字开头，最多 64 字符。它决定结果子目录。
- `concurrency` 默认 4，范围 1–24，指同时执行 HTTP 提交的上限。较高并发应使用已验证支持的网关。未显式提供 `n` 时按 1 张预计，执行器仍原样提交，不补写参数。显式 `n` 的本地范围为 1–10，最终以网关能力为准。
- `generate` 使用 `/images/generations`；`edit` 使用 `/images/edits`，参数为字符串、数字或布尔值。改图用一个 `image` 或多个 `image[]`，可选一个 `mask`。源文件相对清单解析；每个请求的输入文件总大小最多 50 MiB。
- 首版接收同步 JSON 的 `data[].b64_json`，保存原始 PNG、JPEG 或 WebP 字节。清单里不填写服务凭据；执行器不主动下载图片链接，也不接入异步任务查询。
