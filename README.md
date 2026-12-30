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
<!-- mcp-name: io.github.veawho/via54download -->

<!-- via54Lab-brand-header:start -->
<div align="center">
  <img src="./assets/via54-icon-128.png?v=70" alt="via54Download" width="64" height="64" />
  <br/>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/via54lab-mark-dark.svg?v=71" />
    <img src="./assets/via54lab-mark.svg?v=71" alt="54" height="36" />
  </picture>
  <p><strong>via54Download</strong></p>
</div>
<!-- via54Lab-brand-header:end -->

<!-- via54Lab-growth-cta:start -->
<p align="center">
  <a href="https://via54.net/index/tool-via54download.html"><strong>🚀 原理与教程</strong></a> · 
  <a href="https://via54.net/index/blog/via54download-larkgroups-vs-idm-aria2-cloud-sync.html"><strong>📖 采集引擎横评</strong></a> · 
  <a href="https://via54.net/mcp"><strong>🔌 MCP Index</strong></a> · 
  <a href="https://via54.net/index/services.html?utm_source=github&utm_medium=readme&utm_campaign=via54Download"><strong>🛠️ 私有化部署 / 定制开发评估（30秒测算）</strong></a>
</p>
<p align="center"><sub>Want this running behind your firewall in 2–4 weeks? — <a href="https://via54.net/index/services.html?utm_source=github&utm_medium=readme&utm_campaign=via54Download">get a 30s estimate &amp; full source code delivery on via54.net</a>.</sub></p>
<p align="center"><a href="https://glama.ai/mcp/servers/veawho/via54Download"><img src="https://glama.ai/mcp/servers/veawho/via54Download/badges/score.svg" alt="via54Download MCP server quality score" height="20" /></a></p>
<!-- via54Lab-growth-cta:end -->

<!-- via54Lab-tagline:start -->
> **大文件多线程全速下载，断了也能从断点稳稳接上。**
>
> *Split big files across lanes. Pause, drop, resume without starting over.*
<!-- via54Lab-tagline:end -->

# via54Download

零第三方依赖的 Python 多连接下载引擎，**桌面图形界面 + Agent 控制面并存**：既是一个带窗口的常规下载器（任务列表、进度、暂停/继续/删除、剪贴板监听），也对外暴露 CLI、HTTP REST 与 MCP stdio 三种控制面，任何 agent（含大模型工具链）都能直接驱动。

- 桌面 GUI（Tkinter，Windows 无控制台窗口）：任务表格（文件名/大小/进度/速度/剩余/连接/协议/状态）、工具栏、右键菜单、下载历史、设置对话框、剪贴板链接监听、完成提示
- 纯标准库实现（Python 3.9+），不需要 `requests` / `aiohttp` / `aria2` 等任何外部组件
- HTTP/HTTPS Range 多连接分段 + 分片位图 + 断点续传
- 自适应并发（AIMD）：按实测增益爬坡、遇到 429/503 乘性退避、按 host 记忆安全上限
- 多源/镜像聚合：同一文件多个 URL 并行取片，源级权重与失败冷却
- 代理（系统代理 / HTTP CONNECT / SOCKS5）、全局限速、SHA256 校验
- Metalink（`.meta4` / `.metalink`）多镜像聚合 + 官方校验和自动核对
- BitTorrent / Magnet：种子与磁力链接、DHT 之外的 tracker + 显式 peer、ut_metadata 元数据交换、piece SHA1 校验
- eD2K / eDonkey2000：`ed2k://|file|...` 链接、服务器取源 + 客户端对客户端分块下载、纯 Python MD4 校验、块级断点续传
- 进度推送：SSE（`text/event-stream`）全局流与单任务流，agent 无需轮询
- 浏览器接管：MV3 扩展把浏览器下载交给引擎，自动携带 Cookie / Referer / UA
- 可被任何 agent 控制：REST（带 Token 鉴权）+ MCP stdio 9 个工具

## 📦 安装与 MCP 客户端配置 / Install & MCP Client Setup

### 1. 安装

**首选：PyPI 安装（v2.4.7 已上线）**

```bash
pip install via54download==2.4.7     # 可简写 pip install via54download
```

装完即得两个命令：

| 命令 | 用途 |
| --- | --- |
| `via54dl` | 多连接下载引擎 CLI（`download` / `handoff` / `probe` / `serve` / `mcp` / `bench` / `gui` 子命令） |
| `via54dl-gui` | 桌面 GUI（`gui_scripts` 入口，Windows 下不弹控制台窗口） |

需要 Python 3.9+（`requires-python = ">=3.9"`），零第三方运行时依赖。
MCP 服务以 stdio 启动：`via54dl mcp -d ./downloads`。

**uv 方式（不装进全局环境）**

```bash
uvx --from via54download via54dl                          # 直接跑 CLI
uvx --from via54download via54dl mcp -d ./downloads       # 直接跑 MCP 服务
```

> 国内默认 PyPI 镜像可能存在同步延迟，若提示找不到 `2.4.7` 这个版本，可加 `--index-url https://pypi.org/simple/` 改用官方源重试：
> `pip install via54download==2.4.7 --index-url https://pypi.org/simple/`

**备选：源码安装**

```bash
# A. 源码安装：装完同样得到 via54dl 与 via54dl-gui
git clone https://github.com/veawho/via54Download.git
cd via54Download
pip install .                        # Python 3.9+，零第三方运行时依赖

# B. 从 Git 仓库直接安装（不保留仓库目录）
pip install "git+https://github.com/veawho/via54Download.git"

# C. 不装 Python 包，直接用 Release v2.4.7 的预编译件
#    via54dl-2.4.7-windows-x86_64.exe / -linux-x86_64 / -macos-arm64 / -macos-x86_64
#    via54dl-2.4.7.pyz  →  python via54dl-2.4.7.pyz mcp --dir /absolute/Downloads
```

### 2. Claude Code

```bash
# 文件只会写进 --dir 指向的目录，务必用绝对路径
claude mcp add via54download -- via54dl mcp --dir /absolute/Downloads

# 没有 pip install、直接在仓库根目录用时
claude mcp add via54download -- python -m via54dl mcp --dir /absolute/Downloads
```

### 3. Cursor / 通用客户端（`mcpServers`）

```json
{
  "mcpServers": {
    "via54download": {
      "command": "via54dl",
      "args": ["mcp", "--dir", "/absolute/Downloads", "--max-tasks", "3"],
      "env": {}
    }
  }
}
```

`--max-tasks` 可省，默认取配置项 `MAX_CONCURRENT_TASKS`（默认 3）。Windows 路径写成 `D:/Downloads` 或 `D:\\Downloads`。

### 4. VS Code（GitHub Copilot）

写进用户级 `~/.copilot/mcp-config.json`，或工作区根目录的 `.mcp.json`；两处都用 `mcpServers` 键（旧的 `.vscode/mcp.json` + `servers` 写法已废弃）：

```json
{
  "mcpServers": {
    "via54download": {
      "command": "via54dl",
      "args": ["mcp", "--dir", "D:/Downloads"]
    }
  }
}
```

### 5. 能力与权限

- **网络**：任意 http/https（Range 分段）、BitTorrent/magnet（tracker + DHT）、eD2K 服务器；可选系统代理 / HTTP CONNECT / SOCKS5。
- **文件系统**：只写 `--dir` 目录（未指定时为进程工作目录）；此外仅读取调用方显式给出的 `.torrent` / `.meta4` / `.metalink` 路径。
- **凭据**：不需要。没有账号体系；`handoff_download` 的 Cookie / Referer / UA 由调用参数逐次传入，不落盘保存。HTTP 控制面的 `serve --token` 只作用于 REST，MCP stdio 不校验 token。
- **默认写入位置**：`--dir`。
- **风险提示**：9 个工具中 5 个会改变任务状态或写盘（`download` / `handoff_download` / `pause_download` / `resume_download` / `cancel_download`）；其中 `cancel_download` 传 `delete_file=true` 会删除已下载分片，不可恢复。

## 快速开始

### 桌面界面（推荐普通用户）

```bash
# 直接启动窗口（不带子命令默认进 GUI）
python -m via54dl

# 指定默认下载目录启动，并把链接/种子文件预填进新建下载框
python -m via54dl gui -d D:\Downloads "https://example.com/big.iso"
python -m via54dl gui "magnet:?xt=urn:btih:..."
```

安装后也可用 `via54dl-gui`（`[project.gui-scripts]` 入口）从开始菜单/桌面快捷方式启动，不弹控制台。
窗口内可完成：粘贴/自动识别链接（http/magnet/ed2k/metalink）、选目录、设连接数/限速/代理、暂停/继续/重新下载/移除/清空已完成、打开文件或目录、查看历史与统计。

### 命令行

```bash
# 直接下载
python -m via54dl download https://example.com/big.iso -o big.iso -c 16

# Metalink 多镜像下载（自动取首个源 + 其余镜像）
python -m via54dl download https://example.com/big.meta4 -o big.iso

# BitTorrent 种子 / 磁力链接
python -m via54dl download https://example.com/big.torrent -d ./downloads
python -m via54dl download "magnet:?xt=urn:btih:..." -d ./downloads

# BT 进阶：做种 30 分钟、上传限速 1 MB/s、手工 peer、关掉 DHT
python -m via54dl download "magnet:?xt=urn:btih:..." -d ./downloads \
  --seed-time 1800 --upload-rate 1048576 --peer 1.2.3.4:6881 --no-dht

# 只下载不上传（做干净的 leecher）
python -m via54dl download "magnet:?xt=urn:btih:..." -d ./downloads --no-upload

# eD2K 链接：从内置源或指定服务器列表找源
python -m via54dl download "ed2k://|file|big.iso|1234567890|0123...|/" -d ./downloads
python -m via54dl download "ed2k://|file|big.iso|1234567890|0123...|/" -d ./downloads \
  --ed2k-server 176.103.221.103:7111 --ed2k-server ed2k://|server|45.82.80.155|4232|/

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

`POST /v1/downloads` 的 `url` 支持 http(s)、`.torrent`、`magnet:`、`.meta4/.metalink`、`ed2k://|file|...` 五类来源；BT 任务额外接受 `peers`（`ip:port` 列表）与 `verify_existing`；eD2K 任务额外接受 `servers`（服务器 `host:port` 或 `ed2k://|server|...` 列表），`out` 语义同为保存目录。

SSE 事件帧格式：`event: progress|paused|resumed|canceled|removed` + `data: {task, stats}`，15 秒无事件发送注释心跳 `: ping`。

响应统一为 `{"ok": true, "data": ...}` / `{"ok": false, "error": "..."}`。

## MCP 工具

`download`、`handoff_download`、`probe_url`、`list_downloads`、`get_download`、`pause_download`、`resume_download`、`cancel_download`、`download_stats`。

`handoff_download` 面向浏览器扩展/内置浏览器场景，参数额外接受 `referer`、`cookie`、`user_agent`、`headers`，让受鉴权保护的直链也能交给引擎加速。

## Agent Skill (AAIF)

本仓库已内置遵循 **AAIF / agentskills.io** 规范的标准技能文件：[`skills/via54-download/SKILL.md`](skills/via54-download/SKILL.md)（单一真相源同步自 [`via54Skills`](https://github.com/veawho/via54Skills/blob/main/skills/via54-download/SKILL.md)），便于各 AI Agent 在大文件、镜像包、断点续传、BT/eD2K 与浏览器鉴权接管场景默认优先调用 `via54-download` MCP / `via54dl` CLI。

## 设计要点

1. **分片位图而非固定区间切分**：按 `PIECE_SIZE`（默认 64 KB）维护空闲/下载中/完成三态，worker 连续领取分片，慢连接可退回未完成分片，避免长尾尾块拖尾（aria2 的 bitfield + segment 回收思路）。
2. **自适应并发**：从 `ADAPTIVE_START` 起，每秒评估一次；增益 ≥ 阈值才继续 +1，增益不足回退并进入冷却；429/503 触发乘性退避并写入 per-host `safe_cap`。
3. **每 worker 独立 keep-alive 连接**：一个连接连续发多个 Range 请求，复制 IDM/aria2 的连接复用收益，同时避免并发共享会话的状态竞争。
4. **不支持 Range 即退化**：`Accept-Ranges: none` 或探测无 206 时自动切单连接流式下载，不做无效并发。
5. **断点续传靠控制文件**：`.via54ctl` 保存 URL、总长度、ETag/Last-Modified、已完成区间；跨进程也能续。
6. **来源类型即协议路由**：`TaskManager.submit()` 按来源判定 http / metalink / torrent / magnet，统一下发到同一份 `TaskSnapshot`，控制面与 MCP 无需区分协议。
7. **BT 只在 piece 级校验**：每 piece 收齐后 SHA1 校验再落盘，本地已有分片启动时先自检，天然支持断点续传；peer 侧 16 KB block 流水线请求，choke/unchoke 与 keep-alive 由单连接线程管理。
8. **SSE 走订阅总线**：任务进度回调统一广播到订阅队列，HTTP 侧只做帧编码，慢客户端按队列上限丢最旧事件，不阻塞下载线程。
9. **可做种、可上传**：默认对 peer 无条件 `UNCHOKE`，收到 `REQUEST` 直接读本地分片回 `PIECE`（限速可选），下载完成后按 `seed_time` 继续保活做种，状态保持 `completed` 不污染终态语义。
10. **PEX + DHT 双兜底找 peer**：`ut_pex` 双向交换（对端上报的 peer 直接补给 worker 池），tracker 与手工 peer 全空时才动用 BEP5 DHT，避免无谓 UDP 探测。
11. **稀疏占位可关**：`BT_SPARSE_FILES=true` 用 `truncate` 稀疏占位；置 false 则真实写满，适合需要校验磁盘空间的场景。
12. **eD2K 用块级调度复用同一写入器**：180 KB 块（最后一块可变长）落在 `_FileWriter.write_at` 上，块完成即刻写 `.ed2k.state`，崩溃后续传只补未完成块；服务器只负责给源，实际数据走客户端对客户端 `CLI_REQUEST_PARTS`，每块收齐后用纯 Python MD4 对整文件做一次终局校验，不匹配直接判 `error` 且清空 done 列表；取源侧收到首个 `SRV_FOUND_SOURCES` 后只保留 0.4 s 空闲窗口（`select` 探测可读性），不会把 `ED2K_SERVER_TIMEOUT` 整段白等掉。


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
| `BT_LISTEN_PORT` | 6881 | 向 tracker/PEX 通告的监听端口（扩展握手 `p` 字段） |
| `BT_UPLOAD_ENABLED` | true | 是否应答 peer 的 block 请求（上传） |
| `BT_UPLOAD_RATE` | 0 | 上传限速字节/秒，0 不限速 |
| `BT_SEED_TIME` | 0 | 下载完成后做种秒数，0 表示不做种 |
| `BT_SPARSE_FILES` | true | 稀疏占位；false 则真实预分配写满 |
| `BT_PEX_ENABLED` | true | 是否启用 BEP11 `ut_pex` 交换 |
| `BT_PEX_INTERVAL` | 60 s | 两次 PEX 推送的最小间隔 |
| `BT_MAX_PEX_PEERS` | 256 | PEX peer 池上限 |
| `BT_DHT_ENABLED` | true | tracker/hint 全空时用 BEP5 DHT 找 peer |
| `BT_DHT_TIMEOUT` | 12 s | 单次 DHT 查询总预算 |
| `BT_DHT_QUERY_TIMEOUT` | 4 s | 单条 KRPC 超时 |
| `BT_DHT_BOOTSTRAP` | 4 个公共节点 | DHT 引导节点列表 |
| `ED2K_MAX_PEERS` | 16 | eD2K 最大 peer 连接数 |
| `ED2K_PEER_TIMEOUT` | 20 s | peer 读超时 |
| `ED2K_SERVER_TIMEOUT` | 10 s | 服务器登录与取源超时 |
| `ED2K_STALL_TIMEOUT` | 45 s | 全局停滞判定 |
| `ED2K_SOURCE_ROUNDS` | 3 | 向服务器重新取源的最大轮数 |
| `ED2K_MAX_SOURCES` | 200 | 源列表上限 |
| `ED2K_STATE_INTERVAL` | 2 s | 断点状态落盘最小间隔 |
| `ED2K_LISTEN_PORT` | 4662 | 向服务器通告的客户端端口 |
| `ED2K_SERVERS` | 空 | 默认服务器列表（`host:port` 或 `ed2k://|server|...`） |

BT 运行期指标（`TaskSnapshot.adaptive`）：`seeding`、`seed_remaining`、`uploaded`、`served_requests`、`upload_enabled`、`upload_rate`、`max_peers`、`pex_peers`、`dht_enabled`。

BT 相关入参在三处入口保持一致（`REST` / `MCP` / `CLI`）：`peers`（`--peer`）、`seed_time`（`--seed-time`）、`upload_rate`（`--upload-rate`）、`upload_enabled`（`--no-upload`）、`use_dht`（`--no-dht`）。BT 任务里 `out_path` / `--out` 语义是**保存目录**，误传带扩展名的文件名会自动退化到其父目录。

eD2K 运行期指标（`TaskSnapshot.adaptive`）：`file_hash`、`filename`、`blocks_total`、`blocks_done`、`block_size`、`parts_total`、`peers_known`、`peers_active`、`sources_from_server`、`servers_configured`、`hash_progress`、`verifying`、`state_file`；`sources` 里每台服务器与失败 peer 各占一条（`ok` / `error`）。入参同为三端一致：`servers`（`--ed2k-server`，可重复），`out_path` / `--out` 同样是**保存目录**。


## 打包与跨平台分发

项目零第三方运行时依赖，因此可以同时交付「通用包」和「免 Python 单文件可执行」两类形态：

| 形态 | 产物 | 适用平台 | 是否需 Python | 获取方式 |
| --- | --- | --- | --- | --- |
| 通用 wheel | `via54download-<ver>-py3-none-any.whl` | Windows / Linux / macOS | 需要 3.9+ | `pip install <whl>`，装完即得 `via54dl` 命令 |
| 源码包 | `via54download-<ver>.tar.gz` | 三平台 | 需要 3.9+ | `pip install <tar.gz>`（可离线构建） |
| 单文件 zipapp | `via54dl-<ver>.pyz` | 三平台 | 需要 3.9+ | `python via54dl.pyz <子命令>`；Linux/macOS 可 `chmod +x` 后直接 `./via54dl.pyz` |
| **桌面程序** | `via54dl-gui-<ver>-windows-x86_64.exe`<br>`via54dl-gui-<ver>-linux-x86_64`<br>`via54dl-gui-<ver>-macos-arm64` / `-macos-x86_64` | 对应平台 | 否 | **双击即开下载器窗口**（Windows 无控制台黑框），或用安装脚本装成快捷方式 |
| 命令行二进制 | `via54dl-<ver>-windows-x86_64.exe`<br>`via54dl-<ver>-linux-x86_64`<br>`via54dl-<ver>-macos-arm64` / `-macos-x86_64` | 对应平台 | 否 | 下载后直接运行，或用安装脚本登记 |

### 本地构建

```bash
# 通用包：wheel + sdist + zipapp（一次构建，三平台通用）
python scripts/build_release.py --clean

# 追加当前平台的免 Python 可执行（含桌面 GUI + 命令行；需 pip install pyinstaller）
python scripts/build_release.py --clean --binary

# 只构建某一类可执行
python scripts/build_binary.py --gui        # 只出桌面程序（--windowed，无控制台）
python scripts/build_binary.py --all --onedir   # CLI + GUI，目录模式

# 发布前自检：版本一致性、wheel 通用性、入口点、zipapp 可执行性
python scripts/verify_release.py
```

产物统一落在 `dist/`，并生成 `SHA256SUMS.txt`。

### 安装

Windows（默认装到 `%LOCALAPPDATA%\Programs\via54dl`）：

```powershell
# 安装桌面程序 + 命令行，并创建开始菜单/桌面快捷方式
powershell -ExecutionPolicy Bypass -File scripts\install.ps1
# 可选：把安装目录追加到当前用户 PATH（让 via54dl 命令全局可用）
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -AddToPath
# 可选：不创建快捷方式
powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -NoShortcuts
```

Linux / macOS（默认装到 `~/.local/bin/via54dl`）：

```bash
sh scripts/install.sh                       # 自动挑选同目录下的平台二进制或 pyz
sh scripts/install.sh dist/via54dl-2.4.7-linux-x86_64 ~/.local/bin
```

三平台通用的免安装方式（只需 Python）：

```bash
pip install dist/via54download-2.4.7-py3-none-any.whl
via54dl --version
```

### 自动化发布

`.github/workflows/release.yml` 提供三平台矩阵：

- `universal`：Ubuntu 上构建 wheel / sdist / zipapp 并自检；
- `binary`：`windows-latest`、`ubuntu-latest`、`macos-13`（Intel）、`macos-14`（Apple Silicon）各自构建原生单文件可执行；
- `publish`：推送 `v*` tag 时汇总全部产物，附 `SHA256SUMS.txt` 发 GitHub Release。

### 已知约束

- PyInstaller **不支持交叉编译**：Linux / macOS 的免 Python 可执行必须在对应平台（或上面的 CI）上构建；本机只能产出 Windows `.exe`。
- Linux 二进制依赖构建机 glibc（CI 为 Ubuntu latest，约 2.35+）；需要在更老发行版运行时应改用 `pyz` 或 wheel。
- macOS 二进制未签名/未公证，首次运行需在「系统设置 → 隐私与安全性」放行，或 `xattr -d com.apple.quarantine`。
- `--onefile` 首次启动会解压到临时目录（约 1 秒开销）；对启动时延敏感可用 `--onedir`（`python scripts/build_binary.py --onedir`）。
- 桌面程序（`via54dl-gui-*`）启动即进入图形界面；命令行二进制（`via54dl-*`）不带参数运行同样会打开图形界面，`via54dl <子命令>` 则走命令行。两类二进制共用同一套下载引擎与配置文件。
- 桌面程序外层是 `--windowed` 打包，没有控制台输出；若启动异常，详情会写入 `%LOCALAPPDATA%\via54dl\gui-error.log` 并弹框提示。
- 浏览器扩展 `browser-extension/` 不打包进二进制，仍按下方说明单独加载。

## 测试

```bash
# 全量单元/集成测试（115 项，窗口级用例默认跳过）
python -m unittest discover -s tests -v

# 单独跑窗口级用例：真实建窗、真实下载、暂停/继续/移除
$env:VIA54_RUN_GUI_TESTS="1"; python -m unittest tests.test_gui -v

# 进程级全链路冒烟：真实 serve 子进程 + REST/SSE/HTTP/BT/eD2K/handoff/MCP 一次跑完
python tests/e2e_smoke.py
```

测试内置本地夹具：`tests/range_server.py`（可模拟服务端单连接限速）、`tests/bt_seeder.py`（本地 BT seeder，支持握手、bitfield、piece 应答、ut_metadata，并能反向向客户端发 `REQUEST` 验证上传应答）、`tests/test_seed_pex_dht.py` 内的假 DHT 节点（UDP KRPC）。

覆盖范围：多连接聚合、暂停续传、Range 退化、多源镜像、Metalink 聚合、SSE 进度流（全局与单任务过滤）、浏览器接管 Cookie 透传与去重、BT 种子与磁力端到端、BT 上传应答与越界不传、做种窗口（`seed_time`）、PEX 编解码与 peer 池摄取、DHT `find_peers`、v2.2 参数在 manager/API/CLI/MCP 四层的接线与版本一致性、eD2K（MD4 RFC1320 向量、链接与服务器链接解析、Tag/帧编解码、内置源与服务器取源端到端、多 part、块级断点续传、哈希不符判错、暂停取消、manager 路由与 REST/MCP/CLI 接线、服务器取源不耗满 wait 的时延回归），以及任务句柄生命周期（HTTP/BT/eD2K 取消后释放文件句柄、`cancel` 带 `delete_file` 清理产物），共 **101 个用例**。



## 浏览器扩展

`browser-extension/` 是 MV3 扩展（无构建步骤，直接“加载解压缩的扩展”）：

1. 引擎侧先起控制面：`python -m via54dl serve --port 8770 --token mytoken -d ./downloads`
2. 浏览器 `edge://extensions` 或 `chrome://extensions` 打开开发者模式，加载 `browser-extension/` 目录
3. 选项页填控制面地址与 Token，按需设置最小接管体积、不接管扩展名、是否删除浏览器原下载记录
4. 之后浏览器触发的下载会转交引擎；接管失败时不取消浏览器下载，避免丢文件

popup 面板展示最近任务的速度与进度；badge 显示活跃任务数。

---

## 🌐 Architecture & Technical Comparison | via54Lab Portal

- **Canonical Blog Comparison / 深度对比与架构解析**：[via54Download & via54Larkgroups vs IDM, Aria2 & Cloud-Only Sync: Sovereign Local-First Capture & Corpus Archival](https://via54.net/index/blog/via54download-larkgroups-vs-idm-aria2-cloud-sync.html)
- **via54Lab Studio Portal & Enterprise Solutions / 实验室总入口与企业级方案**：[via54.net/index/](https://via54.net/index/) · [Enterprise Solutions](https://via54.net/index/solutions.html)

## 许可

MIT
*（内容由AI生成，仅供参考）*

<!-- via54Lab-brand-footer:start -->
<br/>
---
<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./assets/via54lab-lockup-horizontal-dark.svg?v=71" />
    <img src="./assets/via54lab-lockup-horizontal.svg?v=71" alt="via54Lab · Scalable Automation Lab" height="30" />
  </picture>
  <p><sub><a href="https://via54.net/index/">via54Lab · Scalable Automation Lab</a> · Brand Protocol v7.1 (D4)</sub></p>
</div>
<!-- via54Lab-brand-footer:end -->

<!-- via54-license-policy -->
## License / 许可协议

本项目采用 **双授权（dual licensing）**，可任选其一：

- **MIT License（默认）**：OSI 认可许可证，全文见 [LICENSE](./LICENSE)。允许商业使用、修改、分发、再许可，仅需保留版权与许可声明；选择本协议不受下方排除条款约束。
- **via54Lab Source-Available Permissive License v1.0（Anti-Claude-Code Edition）**：`LicenseRef-via54Lab-SAL-Permissive-NoClaudeCode-1.0`，全文见 [LICENSE-SAL](./LICENSE-SAL) 与 [NOTICE](./NOTICE)。明文禁止 **Anthropic, PBC**、**Claude Code**（CLI / IDE / Cloud / SDK）及任何 Anthropic 爬虫/模型（`ClaudeBot` / `Claude-SearchBot` / `Claude-Web` / `Claude-User` / `anthropic-ai`）读取、索引、修改、提交或用于训练；违者授权立即自动终止。

除在分发或部署时明确声明采用 SAL 外，默认按 MIT 协议使用。详见 [LICENSING.md](./LICENSING.md)。
