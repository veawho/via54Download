# via54Download

零第三方依赖的 Python 多连接下载引擎，**为 Agent 而生**：同一个下载核心同时暴露 CLI、HTTP REST 与 MCP stdio 三种控制面，任何 agent（含大模型工具链）都能直接驱动。

- 纯标准库实现（Python 3.9+），不需要 `requests` / `aiohttp` / `aria2` 等任何外部组件
- HTTP/HTTPS Range 多连接分段 + 分片位图 + 断点续传
- 自适应并发（AIMD）：按实测增益爬坡、遇到 429/503 乘性退避、按 host 记忆安全上限
- 多源/镜像聚合：同一文件多个 URL 并行取片，源级权重与失败冷却
- 代理（系统代理 / HTTP CONNECT / SOCKS5）、全局限速、SHA256 校验
- 可被任何 agent 控制：REST（带 Token 鉴权）+ MCP stdio 8 个工具

## 快速开始

```bash
# 直接下载
python -m via54dl download https://example.com/big.iso -o big.iso -c 16

# 探测服务端是否支持 Range、可建议连接数
python -m via54dl probe https://example.com/big.iso

# 起 HTTP 控制面（任何 agent 通过 REST 驱动）
python -m via54dl serve --port 8770 --token mytoken -d ./downloads

# 起 MCP stdio 服务端（接入 MCP 客户端）
python -m via54dl mcp -d ./downloads
```

作为库使用：

```python
from via54dl import TaskManager

mgr = TaskManager("./downloads", max_concurrent=3, default_connections=16)
snap = mgr.submit("https://example.com/big.iso", wait=True, timeout=600)
print(snap.status, snap.downloaded, snap.total_size, snap.speed)
```

## HTTP 控制面

鉴权：`X-API-Token: <token>` 或 `?token=<token>`；`/health` 与 `/openapi.json` 免鉴权。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 存活与能力清单 |
| GET | `/openapi.json` | 机器可读接口描述 |
| GET | `/v1/stats` | 全局统计（任务数、活跃数、总速度、活跃连接） |
| POST | `/v1/probe` | 探测 URL：总长度、Range 支持、建议并发 |
| POST | `/v1/downloads` | 创建任务，`wait=true` 时阻塞到终态 |
| GET | `/v1/downloads` | 任务列表 |
| GET | `/v1/downloads/{id}` | 单任务详情 |
| POST | `/v1/downloads/{id}/pause` | 暂停（保留控制文件） |
| POST | `/v1/downloads/{id}/resume` | 续传 |
| POST | `/v1/downloads/{id}/cancel` | 取消 |
| DELETE | `/v1/downloads/{id}` | 删除任务记录 |

响应统一为 `{"ok": true, "data": ...}` / `{"ok": false, "error": "..."}`。

## MCP 工具

`download`、`probe_url`、`list_downloads`、`get_download`、`pause_download`、`resume_download`、`cancel_download`、`download_stats`。

## 设计要点

1. **分片位图而非固定区间切分**：按 `PIECE_SIZE`（默认 64 KB）维护空闲/下载中/完成三态，worker 连续领取分片，慢连接可退回未完成分片，避免长尾尾块拖尾（aria2 的 bitfield + segment 回收思路）。
2. **自适应并发**：从 `ADAPTIVE_START` 起，每秒评估一次；增益 ≥ 阈值才继续 +1，增益不足回退并进入冷却；429/503 触发乘性退避并写入 per-host `safe_cap`。
3. **每 worker 独立 keep-alive 连接**：一个连接连续发多个 Range 请求，复制 IDM/aria2 的连接复用收益，同时避免并发共享会话的状态竞争。
4. **不支持 Range 即退化**：`Accept-Ranges: none` 或探测无 206 时自动切单连接流式下载，不做无效并发。
5. **断点续传靠控制文件**：`.via54ctl` 保存 URL、总长度、ETag/Last-Modified、已完成区间；跨进程也能续。

更多对照研究与实测数据见 [docs/RESEARCH.md](docs/RESEARCH.md)。

## 参数速查（`via54dl/config.py`）

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `DEFAULT_CONNECTIONS` | 16 | 默认并发连接数 |
| `MAX_CONNECTIONS` | 32 | 硬上限 |
| `ADAPTIVE_START` | 16 | 自适应起始并发 |
| `ADAPT_EVERY` | 1.0 s | 评估周期 |
| `ADAPT_GAIN_THRESHOLD` | 0.05 | 继续加连接的增益门槛 |
| `PIECE_SIZE` | 64 KB | 分片粒度 |
| `API_PORT` | 8770 | 控制面默认端口 |
| `MAX_CONCURRENT_TASKS` | 3 | 同时执行的任务数 |

## 测试

```bash
python -m unittest discover -s tests -v
```

测试内置本地 Range 服务器（`tests/range_server.py`），可模拟“服务端限制单连接带宽”，用来验证多连接聚合、暂停续传、Range 退化与多源镜像。

## 许可

MIT
