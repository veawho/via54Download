---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: 6d3ab7e27cafefc034d170a12e50a935_b27affb5f06b11f1aa8b525400dc9a98
    ReservedCode1: R8Avyj+fmabM0Mfl0DOMJBi+QDxLitHMWwBHQHwSXry5gWLDcLCbf19zg0nTkrO1kyQqkUhj14sCXXoF0Zzt6uyNkYzx3BmA2emZDBbTXX0dXJ2mEhbyuArbHQexsresl0zWg0oDjf3OASbqjvL7kMMeGctgHNLuz6+lx4DBdyRweffaIDzejw0zyT8=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: 6d3ab7e27cafefc034d170a12e50a935_b27affb5f06b11f1aa8b525400dc9a98
    ReservedCode2: R8Avyj+fmabM0Mfl0DOMJBi+QDxLitHMWwBHQHwSXry5gWLDcLCbf19zg0nTkrO1kyQqkUhj14sCXXoF0Zzt6uyNkYzx3BmA2emZDBbTXX0dXJ2mEhbyuArbHQexsresl0zWg0oDjf3OASbqjvL7kMMeGctgHNLuz6+lx4DBdyRweffaIDzejw0zyT8=
---

# via54Download

零第三方依赖的 Python 多连接下载引擎，**为 Agent 而生**：同一个下载核心同时暴露 CLI、HTTP REST 与 MCP stdio 三种控制面，任何 agent（含大模型工具链）都能直接驱动。

- 纯标准库实现（Python 3.9+），不需要 `requests` / `aiohttp` / `aria2` 等任何外部组件
- HTTP/HTTPS Range 多连接分段 + 分片位图 + 断点续传
- 自适应并发（AIMD）：按实测增益爬坡、遇到 429/503 乘性退避、按 host 记忆安全上限
- 多源/镜像聚合：同一文件多个 URL 并行取片，源级权重与失败冷却
- 代理（系统代理 / HTTP CONNECT / SOCKS5）、全局限速、SHA256 校验
- Metalink（`.meta4` / `.metalink`）多镜像聚合 + 官方校验和自动核对
- BitTorrent / Magnet：种子与磁力链接、DHT 之外的 tracker + 显式 peer、ut_metadata 元数据交换、piece SHA1 校验
- 进度推送：SSE（`text/event-stream`）全局流与单任务流，agent 无需轮询
- 浏览器接管：MV3 扩展把浏览器下载交给引擎，自动携带 Cookie / Referer / UA
- 可被任何 agent 控制：REST（带 Token 鉴权）+ MCP stdio 9 个工具

## 快速开始

```bash
# 直接下载
python -m via54dl download https://example.com/big.iso -o big.iso -c 16

# Metalink 多镜像下载（自动取首个源 + 其余镜像）
python -m via54dl download https://example.com/big.meta4 -o big.iso

# BitTorrent 种子 / 磁力链接
python -m via54dl download https://example.com/big.torrent -d ./downloads
python -m via54dl download "magnet:?xt=urn:btih:..." -d ./downloads

# 接管浏览器上报的下载（附带 Cookie/Referer/UA）
python -m via54dl handoff https://example.com/a.zip --cookie "S=xxx" --referer https://site/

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
| GET | `/v1/events` | SSE 全量进度流（含 `hello` 首帧与 stats） |
| GET | `/v1/downloads/{id}/events` | SSE 单任务进度流 |
| POST | `/v1/handoff` | 浏览器扩展接管入口（携带 Cookie/Referer/UA） |
| GET | `/v1/handoff` | 扩展接入自检（控制面地址、Token 头、事件地址） |

`POST /v1/downloads` 的 `url` 支持 http(s)、`.torrent`、`magnet:`、`.meta4/.metalink` 四类来源；BT 任务额外接受 `peers`（`ip:port` 列表）与 `verify_existing`。

SSE 事件帧格式：`event: progress|paused|resumed|canceled|removed` + `data: {task, stats}`，15 秒无事件发送注释心跳 `: ping`。

响应统一为 `{"ok": true, "data": ...}` / `{"ok": false, "error": "..."}`。

## MCP 工具

`download`、`handoff_download`、`probe_url`、`list_downloads`、`get_download`、`pause_download`、`resume_download`、`cancel_download`、`download_stats`。

`handoff_download` 面向浏览器扩展/内置浏览器场景，参数额外接受 `referer`、`cookie`、`user_agent`、`headers`，让受鉴权保护的直链也能交给引擎加速。

## 设计要点

1. **分片位图而非固定区间切分**：按 `PIECE_SIZE`（默认 64 KB）维护空闲/下载中/完成三态，worker 连续领取分片，慢连接可退回未完成分片，避免长尾尾块拖尾（aria2 的 bitfield + segment 回收思路）。
2. **自适应并发**：从 `ADAPTIVE_START` 起，每秒评估一次；增益 ≥ 阈值才继续 +1，增益不足回退并进入冷却；429/503 触发乘性退避并写入 per-host `safe_cap`。
3. **每 worker 独立 keep-alive 连接**：一个连接连续发多个 Range 请求，复制 IDM/aria2 的连接复用收益，同时避免并发共享会话的状态竞争。
4. **不支持 Range 即退化**：`Accept-Ranges: none` 或探测无 206 时自动切单连接流式下载，不做无效并发。
5. **断点续传靠控制文件**：`.via54ctl` 保存 URL、总长度、ETag/Last-Modified、已完成区间；跨进程也能续。
6. **来源类型即协议路由**：`TaskManager.submit()` 按来源判定 http / metalink / torrent / magnet，统一下发到同一份 `TaskSnapshot`，控制面与 MCP 无需区分协议。
7. **BT 只在 piece 级校验**：每 piece 收齐后 SHA1 校验再落盘，本地已有分片启动时先自检，天然支持断点续传；peer 侧 16 KB block 流水线请求，choke/unchoke 与 keep-alive 由单连接线程管理。
8. **SSE 走订阅总线**：任务进度回调统一广播到订阅队列，HTTP 侧只做帧编码，慢客户端按队列上限丢最旧事件，不阻塞下载线程。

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
| `BT_MAX_PEERS` | 32 | BT 最大 peer 连接数 |
| `BT_REQUEST_BLOCKS` | 16 | 每 peer 流水线块数（16 KB/块） |
| `BT_PEER_TIMEOUT` | 20 s | peer 读超时 |
| `BT_METADATA_TIMEOUT` | 45 s | 磁力 ut_metadata 取元数据超时 |
| `BT_STALL_TIMEOUT` | 30 s | BT 全局停滞判定 |

## 测试

```bash
python -m unittest discover -s tests -v
```

测试内置本地夹具：`tests/range_server.py`（可模拟服务端单连接限速）、`tests/bt_seeder.py`（本地 BT seeder，支持握手、bitfield、piece 应答与 ut_metadata）。覆盖多连接聚合、暂停续传、Range 退化、多源镜像、Metalink 聚合、SSE 进度流、浏览器接管 Cookie 透传、BT 种子与磁力端到端共 40 个用例。

## 浏览器扩展

`browser-extension/` 是 MV3 扩展（无构建步骤，直接“加载解压缩的扩展”）：

1. 引擎侧先起控制面：`python -m via54dl serve --port 8770 --token mytoken -d ./downloads`
2. 浏览器 `edge://extensions` 或 `chrome://extensions` 打开开发者模式，加载 `browser-extension/` 目录
3. 选项页填控制面地址与 Token，按需设置最小接管体积、不接管扩展名、是否删除浏览器原下载记录
4. 之后浏览器触发的下载会转交引擎；接管失败时不取消浏览器下载，避免丢文件

popup 面板展示最近任务的速度与进度；badge 显示活跃任务数。

## 许可

MIT
*（内容由AI生成，仅供参考）*
