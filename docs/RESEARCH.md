---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: 6d3ab7e27cafefc034d170a12e50a935_b32f3c22f06b11f1aa8b525400dc9a98
    ReservedCode1: Cs3JqXIY1wo7183gfEkHIz4YhDY9Oa7y22iNB+kKB2LPfhFi/c8CAEIuCwyBwiKnFDADsmcMcf4CC90+r4DRobBushZE9mBId3ak2Yl45+44eJQN1zXGYSAGxT6ZMqGF8pT89i6rK/A0z4/K7ARBlhictLKPSH1mgD4ELFx1lH89KBLgF9bhY17i584=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: 6d3ab7e27cafefc034d170a12e50a935_b32f3c22f06b11f1aa8b525400dc9a98
    ReservedCode2: Cs3JqXIY1wo7183gfEkHIz4YhDY9Oa7y22iNB+kKB2LPfhFi/c8CAEIuCwyBwiKnFDADsmcMcf4CC90+r4DRobBushZE9mBId3ak2Yl45+44eJQN1zXGYSAGxT6ZMqGF8pT89i6rK/A0z4/K7ARBlhictLKPSH1mgD4ELFx1lH89KBLgF9bhY17i584=
---

# 下载器方案对照研究（GitHub / 官方文档 / Reddit / HuggingFace）

研究目的：确定 via54Download 的技术路线与默认参数，避免重复造轮子造错方向。
研究通路：GitHub 项目与源码级实现、各项目官方文档与实测数据、HuggingFace 传输栈（hf_transfer / Xet）、Reddit 与 issue 社区经验、本地可复现实验。

---

## 1. 主流方案横向对照

| 方案 | 语言/架构 | 多连接分段 | 断点续传 | 自适应并发 | 多源/多协议 | 控制面 | 定位与取舍 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **aria2** | C++，CLI 守护进程 | 是（bitfield + segment 管理，16 KB block） | 是 | 有限（per-server 连接上限、慢连接回收、未知长度先 1 条引导连接） | 是（HTTP/FTP/SFTP/BT/Metalink，多 URL 同文件） | JSON-RPC / XML-RPC | 最成熟的行为基准；无 GUI，配置门槛高 |
| **Gopeed** | Go 后端 + Flutter 前端 | 是 | 是 | 部分 | 是（HTTP/BT/ed2k + 插件） | REST API + 扩展机制 | 架构现代化、跨端强；生态与长期维护弱于 aria2 |
| **Motrix** | Electron UI + aria2 内核 | 继承 aria2 | 继承 aria2 | 继承 aria2 | 继承 aria2 | aria2 RPC | 开箱即用；体积大，实质是 aria2 的壳 |
| **Persepolis** | Python + aria2 | 继承 aria2 | 继承 aria2 | 继承 aria2 | 继承 aria2 | aria2 RPC | 桌面友好；仍依赖外部 aria2 二进制 |
| **wget2** | C，libwget | 是（`--chunk-size` 分块并行） | 是 | 否 | HTTP/2、多流 | CLI/lib | 现代 wget；并发策略偏静态 |
| **pget** | Go，CLI | 是（HTTP Range，`-c` 指定 chunk） | 部分 | 否 | 单一 HTTP | CLI | 极简参考实现，代码可读性最好 |
| **hf_transfer** | Rust + Python 绑定 | 是（块级并行、无进度条） | 是 | 否 | 面向 HF Hub Xet | Python API | 追求极限吞吐（500 MB/s+），刻意牺牲易用性 |
| **HF Xet** | CDC 分块 + CAS + Merkle | 是 | 是 | — | 面向 HF Hub | 服务端协议 | 内容定义分块 + 去重，重复内容场景显著加速 |
| **IDM** | Windows 客户端 | 是（动态分段 + 连接复用 + 小段保护） | 是 | 部分（按服务器响应调整） | 有限 | 无公开 API（需私有接口/浏览器扩展） | 浏览器接管体验最好；闭源、付费、无 agent 控制面 |

### 关键对照结论

1. **加速的本体是“并发 Range 请求”，不是魔法**。服务端支持 `206 Partial Content` 才有加速空间；`Accept-Ranges: none` 或返回 200 时只能单连接。
2. **成熟实现的差异主要在三处**：分片管理粒度、并发是否自适应、连接是否复用。aria2 用 bitfield + 慢连接回收解决长尾；IDM 用连接复用 + 小段保护解决尾块；hf_transfer/Xet 用 CDC 分块解决去重与并行。
3. **控制面是 agent 场景的分水岭**：aria2 有 RPC 但没有 MCP；Gopeed 有 REST + 插件；IDM 无公开可编程接口。via54Download 直接内建 REST + MCP，是本项目最关键的差异化。

---

## 2. 参数与并发策略证据

### aria2 官方实测（1.37.0，50 MB 文件）

| 连接数 | 吞吐 |
| --- | --- |
| 1 | 2.0 MiB/s |
| 2 | 3.9 MiB/s |
| 4 | 7.7 MiB/s |
| 8 | 14.8 MiB/s |
| 12 | 21.0 MiB/s |
| 16 | 20.8 MiB/s |

- `min-split-size` 对 50 MB 文件：1 M 最快（约 2.3 s），20 M 最慢（约 12.2 s）。→ **分片要小**，否则末尾大块成瓶颈。
- 服务端只允许 4 连接时，`-x 4` 约 6.2 s，`-x 16` 约 6.7 s。→ **超过服务端上限无收益，反而变慢**。
- `file-allocation=falloc` 在 ext4/btrfs/xfs/NTFS 表现好；`disk-cache=64M` 对机械盘有帮助。

### 自适应并发的社区证据（GitHub issue #1240 讨论）

- 高带宽 CDN / GitHub Releases 场景，16 并行连接因 TCP 窗口争用，吞吐从约 50 MB/s 降至 41.3 MB/s（**-17.4%**）。
- 梯度控制器每次只 +1 连接，要求增益 ≥ 5% 才保留，最终收敛到 2 连接；250 MB 下载 6.05 s → 5.00 s。
- 慢速镜像（每流限速 2.5 MB/s）下可平滑升到 16。
- 429 出现在 > 4 流时，采用 `N ← ⌊N × 0.75⌋` 乘性退避并锁定 `Safe Cap`。

### Reddit / 社区共识

- 每文件 4–8 连接覆盖多数场景，16 只用于被限速的慢源，32 以上极少有益。
- 下载管理器只在“服务端或单连接限速”成为瓶颈时才明显提速，**不能突破用户自身带宽**。
- 长期价值更多来自断点续传、队列、掉线恢复，而非峰值数字。

---

## 3. 本项目实测（可复现）

### 本地限速源（服务端每连接限速，验证并发聚合能力）

测试服务器：`tests/range_server.py`，64 MB 文件，每连接 2 MB/s。

| 场景 | 耗时 | 吞吐 | SHA256 |
| --- | --- | --- | --- |
| 1 连接 | 32.30 s | 2.0 MB/s | 一致 |
| 4 连接 | 9.10 s | 7.03 MB/s | 一致 |
| 8 连接 | 5.08 s | 12.6 MB/s | 一致 |
| 16 连接 | 3.09 s | 20.72 MB/s | 一致 |
| 32 连接 | 2.09 s | 30.62 MB/s | 一致 |

结论：服务端按连接限速时，固定并发几乎线性聚合吞吐，符合 aria2 实测曲线的形状。

### 国内 CDN（外网真实链路，约 420 Mbps 接入）

`https://cdn.npmmirror.com/binaries/electron/v33.0.0/electron-v33.0.0-win32-x64.zip`（110 MB）

| 连接数 | 中位吞吐 |
| --- | --- |
| 1 | 20.6 MB/s |
| 4 | 47.5 MB/s |
| 8 | 47.5 MB/s |
| 16 | 52.1 MB/s（达峰） |
| 32 | 52.0 MB/s（无增益） |

结论：**16 连接已触及链路天花板，32 连接零收益**，与社区“超过上限无意义”的判断一致；四路径产物 SHA256 一致。

### 现实边界（反例）

- Huawei Cloud Ubuntu ISO：支持 Range，但高并发返回 418，随后观察到 429 → 必须有多级退避。
- Cloudflare speed 测试：返回 200 忽略 Range → 自动退化单连接，验证退化路径必要。
- kernel.org：单连接严重限速（16.5 KB/s），16 连接仍仅 260.2 KB/s → 服务端总带宽受限时并发无效，但不会劣化。
- 跨进程断点续传：暂停于 9 MB 后新进程续传完成，SHA256 与源一致。

---

## 4. 由此确定的 via54Download 设计决策

| 决策 | 依据 |
| --- | --- |
| 分片粒度 64 KB，位图 + 连续领取 + 慢连接回收 | aria2 bitfield/segment 管理 + `min-split-size` 小分片实测优势 |
| 并发默认 16，硬上限 32 | aria2 实测曲线 + 本地 CDN 达峰点；32 上限对齐社区上限 |
| 自适应从 16 起，每秒评估，增益 < 5% 回退 | 社区梯度控制器证据（-17.4% 反例 + 收敛策略） |
| 429/503 → 乘性退避 + per-host `safe_cap` 持久化 | 429 退避策略 + Huawei Cloud 418/429 实测 |
| 每 worker 独立 keep-alive 连接复用 | IDM 连接复用收益；并发共享会话会造成状态竞争（本项目已踩坑） |
| 探测阶段用 `Range: bytes=0-0` 判 206 | 低开销、与 aria2 引导连接同思路 |
| 不支持 Range 自动单连接流式 | Cloudflare 200 反例，避免无效并发与错误率 |
| 多源/镜像并行取片 | aria2 多源同文件可聚合带宽 |
| 内建 REST + MCP 双控制面 | 现有方案（aria2/Gopeed/IDM）在 agent 场景均需额外适配 |
| 零第三方依赖 | 部署到任意机器即用，不被 venv/二进制分发拖累 |

---

## 5. 已知差距与后续方向

1. **BT / ed2k / Metalink 未实现**：当前聚焦 HTTP(S) Range 主路径，协议广度不及 aria2/Gopeed。
   > 状态更新（v2.1/v2.2）：BT、磁力、Metalink、SSE、浏览器接管、BT 上传/做种/PEX/DHT 均已落地，详见第 6、7 节。
   > 状态更新（v2.3）：ed2k 已落地（用户要求纳入“全做、全测”范围，推翻第 7 节的放弃结论），详见第 9 节。
2. **浏览器接管**：IDM 的核心体验优势来自浏览器扩展；本项目走 agent 控制面路线，暂不做扩展。
   > 状态更新（v2.1）：已提供 `browser-extension/` MV3 扩展 + `browser-handoff/1` 协议，见第 6 节。
3. **磁盘策略**：尚未实现 falloc / 稀疏预分配策略选择，写放大在机械盘上可能偏高。
   > 状态更新（v2.2）：BT 侧已支持 `BT_SPARSE_FILES` 稀疏/真实预分配切换；HTTP 侧仍为顺序写入。
4. **Xet 式去重**：内容定义分块 + CAS 对重复资源（同一模型多版本）收益大，属长期方向。
5. **进度事件回调**：已有 `on_progress` 钩子，尚缺 SSE / WebSocket 推送。
   > 状态更新（v2.1）：SSE 已落地，WebSocket 仍不做（SSE 足够且零依赖）。
## 9. v2.3 实现记录：补齐 eD2K

第 7 节的“ed2k 不做”结论在本轮被推翻（用户要求“全做、全测”闭环），按最小可用子集补齐，仍为零第三方依赖：

| 模块 | 内容 | 关键取舍 |
| --- | --- | --- |
| `via54dl/md4.py` | RFC1320 MD4 纯 Python 实现（`MD4` / `md4` / `md4_hex` / `md4_digest`） | `hashlib` 在多数平台不提供 MD4（OpenSSL 3 默认落到 legacy provider），自研避免外部依赖与平台差异；100000 随机字节增量哈希与一次性哈希结果一致 |
| `via54dl/ed2klink.py` | `ed2k://|file|name|size|hash|/` 与 `ed2k://|server|ip|port|/` 解析、文件哈希、part/block 几何、链接构建 | part = 9,728,000 B，block = 180 KiB（最后一块变长）；文件名做百分号解码；兼容 `|sources,...|`、`|h=|` 与内嵌 server 段 |
| `via54dl/ed2kproto.py` | 线协议最小子集：Packet 收发、Tag 编解码、IP/source 序列化、`ServerClient`（登录 → `GET_SOURCES` → `FOUND_SOURCES`）、`PeerConnection`（`HELLO` / `HELLOANSWER` / `FILE_REQUEST` / `FILE_REQUEST_ANSWER` / `REQUEST_PARTS` / `SENDING_PART`） | 只做“取源 + 取块”必要 opcode，不实现服务器列表同步、`CALLBACK_REQUEST`、Kad；`MAX_PACKET` 16 MB 上限防恶意长度 |
| `via54dl/ed2kengine.py` | `Ed2kTask`：与 `BittorrentTask` 同构的生命周期（`start/wait/pause/resume/cancel/close/snapshot`）、180 KiB 块级调度、`.ed2k.state` 断点、多服务器取源、peer worker 池、限速、终局 MD4 校验 | 写盘复用 `_FileWriter.write_at`，不做内存整文件缓冲；哈希失败判 `error` 并清空 done 列表，避免把坏数据当已完成块续传 |
| `via54dl/manager.py` | `submit()` 新增 ed2k 分支（Metalink 之后、BT 之前），`ed2k_servers` 透传 | ed2k 与 BT 一样把 `out_path` 当目录，避免链接内文件名与用户路径冲突 |
| 控制面 | `/health` 增加 `ed2k`、`edonkey2000`、`ed2k-resume`、`ed2k-multi-source`；`POST /v1/downloads` 接受 `servers`；MCP `download` schema 增加 `servers`；CLI 增加 `--ed2k-server`（可重复） | 三端参数同名同义，路由判定统一用 `is_ed2k_source()`，控制面无需感知协议细节 |

调试过程踩到的几个具体问题：

1. `ed2k://|file|...` 前导竖线使朴素 `split("|")` 的第一段为空，段位整体错位 → 解析前先 `lstrip("|")`。
2. 链接里的文件名是 URL 编码（`%20` 等），未 `unquote` 会写到错的文件名。
3. `md4()` 初版直接返回 bytes，与 `hashlib` 风格调用方（`.digest()` / `.hexdigest()`）不兼容 → 返回 `MD4` 对象，另留 `md4_digest()` 保 bytes 语义。
4. `REQUEST_PARTS` 的 payload 初版多带了一个 `parts` 数量字段（照抄了 `FILE_REQUEST` 的布局），对端按 `file_hash + part_index(2) + start(3) + end(3)` 解析，导致每块都被判越界后断连；对齐后端到端一次跑通。
5. 测试夹具里假 peer 收到的 file_hash 有时是十六进制字符串，与线协议 bytes 混用会 `TypeError`，在夹具入口统一 `bytes.fromhex` 归一。

最终基线与调试：`Ran 101 tests`，`OK`（v2.2 的 76 项 + ed2k 25 项，无 `ResourceWarning`）；第 6 个问题是取源时延——`ServerClient.get_sources` 原先以 `while now() < deadline` 抢收包，假服务器只回一个 `SRV_FOUND_SOURCES` 时，循环继续阻塞在第二个 `recv` 直到 socket 超时，整段 `wait`（实测 10s）被白等，表现为「任务 11.4s 才从 downloading 跳 completed」；改为收到首包后只保留 0.4s 空闲窗口（用 `select` 探测可读性），同一 700KB 任务耗时降到 1.45s，并补一条时延回归用例（wait=5s 时断言 2s 内返回），防止以后又退化成耗满超时；`tests/e2e_smoke.py` 增加 eD2K 段（假服务器给源 + 假 peer 供块 + REST `servers` 透传 + SHA256 比对），11 项检查 `ALL PASS`；版本号统一升至 2.3.0（`__init__` / `pyproject` / 扩展 manifest / `API_VERSION`），版本一致性测试改为不再硬编码具体版本号，避免下次加协议时被测试自身阻塞。

*（内容由AI生成，仅供参考）*

## 6. v2.1 实现记录：补齐协议面与推送面

第 5 节列出的三项长期差距已在本版本落地，均为纯标准库实现：

| 差距项 | 处理方式 | 关键取舍 |
| --- | --- | --- |
| BT / Metalink | 新增 `bencode` / `metainfo` / `tracker` / `btpeer` / `btengine` / `metalink` 六个模块，按来源类型路由到 `BittorrentTask` 或 `DownloadTask` | 不做 DHT 与 PEX，peer 来源依赖 tracker + 显式 `peers`；BT 只在 piece 级 SHA1 校验，块级不重传校验，避免小文件场景的开销 |
| SSE 进度推送 | `TaskManager` 内置订阅队列，`/v1/events` 与 `/v1/downloads/{id}/events` 输出 `text/event-stream` | 慢客户端按队列上限丢最旧事件，绝不阻塞下载线程；15 秒心跳注释保活 |
| 浏览器接管 | `handoff.py` 定义 `browser-handoff/1` 接管协议 + `browser-extension/` MV3 扩展 | 只接管 http/https 直链，blob/data 等浏览器内部协议直接放行；接管失败不取消浏览器下载，失败可回退 |

仍然存在的差距：ed2k 未实现（协议生态已边缘化，优先级低于 BT 打磨）；Xet 式内容去重仍是长期方向；BT 上传侧仅做基本应答，未实现完整 choke 算法与限速。

扩展执笔过程中的两个协议细节值得留档：peer_id 必须严格 20 字节（Azureus 风格前缀 8 字节 + 12 字节随机），长度错误会让 seeder 直接静默丢弃连接；BEP 9 的元数据消息头是 bencode 字典，必须用游标解析出字典闭合位置，手写 `e` 扫描会把整数终止符误判为字典结束。

## 7. v2.2 实现记录：补齐 BT 上传/做种/PEX/DHT

v2.1 遗留的“上传侧只做基本应答、无 PEX/DHT、无磁盘策略选择”三项在本版本收口，仍为纯标准库：

| 差距项 | 处理方式 | 关键取舍 |
| --- | --- | --- |
| BT 上传与做种 | `_drive_peer` 连接后无条件 `UNCHOKE`；`REQUEST` 由 `_serve_request` 读本地分片回 `PIECE`；完成后进入 `_seed_loop` 按 `seed_time` 保活 | 一次请求最多回 4 个 block（`BLOCK_SIZE*4`），超界/未完成 piece 直接丢弃，不给恶意 peer 放大空间；做种期 `status` 保持 `completed`，避免污染 manager/API 的终态判定，做种进度只放 `adaptive.seeding` |
| PEX（BEP 11） | `ut_pex` 双向：`handle_extended` 解析 `added/added6` 入池，`send_pex` 按 `BT_PEX_INTERVAL` 节流推送 | 单帧最多 50 个 IPv4 peer；对端未声明 `ut_pex` 直接 no-op；池上限 `BT_MAX_PEX_PEERS`，超限保留最新 |
| DHT（BEP 5） | 新增 `dht.py`：UDP KRPC，bootstrap → `find_node` → `get_peers` → `announce_peer`，K=8、ALPHA=3 | **只在 tracker 与手工 peer 全空时才启用**，本地/内网测试不会触发无谓 UDP 探测；DHT 任何失败都降级为空列表，绝不阻断主流程 |
| 磁盘策略 | `BT_SPARSE_FILES` 切换 `truncate` 稀疏占位 / 真实写满 | 稀疏默认开启（下载器常规语义），需校验磁盘余量时置 false |

过程中踩到并修掉的三个问题：

1. `bencode.decode(data, pos)` 返回 `(value, next_pos)` 而 `bdecode(data)` 返回原值——DHT 与假 DHT 节点初版误用单返回值，`find_peers` 恒为空。
2. 做种快照竞态：`start(wait=True)` 原来 `join` 整个线程，会把 `seed_time` 算进等待时长。改为 `wait()` 只等 `_finished`（下载终态），并在 `_complete` 内即刻设置 `_seed_deadline`，做完种窗口从完成瞬间起算。
3. BT 的 `out_path` 语义是目录，MCP/API/CLI 三处入口可能传入带扩展名的文件名；统一在 `TaskManager` 内退化为父目录，避免产生名为 `xxx.torrent` 的文件夹。

**ed2k 曾评估为不做（v2.3 推翻）**：eDonkey2000 依赖中心 server 列表或 Kad 网络，公网生态已基本消失，实现成本高而实际可用性近零；aria2 虽支持，但官方也已停止推进。v2.3 按“功能闭环”要求补齐为最小可用子集，取舍见第 9 节。

**Xet 式 CDC 去重仍不做**：其收益依赖 HuggingFace 侧的服务端 chunk 索引，纯客户端无法单方面获得去重收益，属协议侧封闭能力。

## 8. v2.2 收尾：全量测试与句柄生命周期加固

“全做，全测”这一轮的重心不是加协议，而是把已有能力跑干净、把长期运行的资源泄漏点堵上：

| 问题 | 根因 | 处理 |
| --- | --- | --- |
| `POST /v1/downloads/{id}/cancel` 带 `delete_file` 返回 500 | `DownloadTask.cancel()` 老签名不带参数，而 `manager.cancel(tid, delete_file)` 会透传 | `cancel(self, delete_file: bool = False)`；取消后 join 下载线程（≤3s）、关 writer、删 `.via54ctl`，`delete_file=True` 时删目标文件 |
| 取消后状态被回写成 `paused` | cancel 置位顺序晚于下载线程收尾 | 先设 `CANCELED` + `_finished`，再收线程 |
| `ResourceWarning: unclosed file`（并发/时序下偶发） | 暂停→续传重建 writer 时旧句柄窗口、取消路径 join 未竟 | 新增 `DownloadTask.close()` / `BittorrentTask.close()`；续传前先关旧 writer；`_run_guarded.finally` 按非下载态收尾；`_FileWriter` 加 `__del__` 兜底 |
| BT 取消删不掉产物 | 先删文件后关 storage，Windows 上句柄占用 | 改顺序：停线程 → 关 storage → 再按 `delete_file` 删 |

测试基建同轮升级：

1. REST 层改为 `{"ok": true, "data": ...}` 信封解析，新增 `cancel(delete_file)` 与句柄释放回归（`tests/test_integration.py` 的 `HandleReleaseTest`）。
2. 进程级冒烟脚本从临时脚本转正为 `tests/e2e_smoke.py`：真实拉起 `python -m via54dl serve` 子进程，依次验证 `/health`、`/openapi.json`（OpenAPI 3.0.3）、全局 SSE 与任务 SSE 首帧、HTTP 下载 SHA256、BT 下载 SHA256、handoff 自检与接管、`/v1/stats`、MCP stdio `initialize/tools/list/tools/call`、以及 `cancel(delete_file)` 的产物清理。
3. 最终基线：`Ran 76 tests` + `ALL PASS`（e2e），`ResourceWarning` 归零；CLI 侧 `via54dl download` 的 HTTP 与 BT 路径各自端到端校验 SHA256 一致。

## 10. v2.4 实现记录：跨平台打包与分发

### 目标形态与依据

| 候选 | 结论 | 依据 |
| --- | --- | --- |
| wheel（PEP 427） | 采用，主发布形态 | 纯标准库实现 → 可打 `py3-none-any` 通用包，Windows/Linux/macOS 共用一份产物；`console_scripts` 直接生成 `via54dl` 命令 |
| sdist | 采用 | 便于离线/审计环境自行构建，`pip install <tar.gz>` 即可 |
| zipapp（PEP 441） | 采用 | 单文件、零构建依赖、约 100 KB；只需目标机有 Python 3.9+，不受 glibc/CPU 架构限制；带 shebang 后 `./via54dl.pyz` 可直接执行 |
| PyInstaller onefile | 采用，按平台各构建一份 | 免 Python 交付；但 PyInstaller 把 bootloader 与解释器绑定到**构建机**，不支持交叉编译，故只能「每平台各自构建」 |
| Nuitka / cx_Freeze | 不用 | 同样需要目标平台工具链（Linux 需交叉 gcc + 目标 glibc，macOS 需 SDK 与签名） |
| Docker 容器镜像 | 暂不做 | 本项目是单进程 CLI/服务，容器收益低；用户要求的是桌面三平台可用 |

### 关键工程决策

1. **通用包 + 平台二进制双轨**：`scripts/build_release.py` 产出 wheel / sdist / zipapp 三个跨平台通用产物，`--binary` 追加当前平台免 Python 可执行；`scripts/verify_release.py` 做发布前自检（版本一致性、`py3-none-any`、entry_points、模块完整性、zipapp 可执行性）。
2. **交叉编译交给 CI**：`.github/workflows/release.yml` 用 `windows-latest` / `ubuntu-latest` / `macos-13` / `macos-14` 四个 runner 各自构建原生可执行，tag `v*` 时汇总发布；这是在不具备多台物理机的前提下唯一可靠的「三平台真产物」路径。
3. **CLI 兼容打包环境**：新增 `-V/--version`，并在 `main()` 前把 stdout/stderr 统一 `reconfigure(encoding="utf-8", errors="replace")`，避免 Windows 控制台 cp936 下中文进度条抛 `UnicodeEncodeError`。
4. **安装脚本分离关注点**：`scripts/install.sh` 装到 `~/.local/bin`，`scripts/install.ps1` 装到 `%LOCALAPPDATA%\Programs\via54dl` 且**默认不改 PATH**（需显式 `-AddToPath`），符合「配置变更需显式授权」的约束。

### 本机实测（Windows 11 / Python 3.11.8 / PyInstaller 6.22.3）

| 产物 | 体积 | 冷启动 `--version` 耗时 |
| --- | --- | --- |
| `via54dl-2.4.0-windows-x86_64.exe`（onefile） | 约 8.0 MB | 1.2–2.0 s（首次含解压临时目录） |
| `via54dl-2.4.0.pyz` | 约 97 KB | 0.27 s |
| `via54download-2.4.0-py3-none-any.whl` | 约 107 KB | 取决于解释器启动 |

功能验证（打包后二进制）：`download` 真实 HTTP 下载 SHA256 一致；`serve` 的 `/health` 返回全部 20 项能力；`mcp` 的 `initialize` / `tools/list` 返回 9 个工具；`--version` 正确输出。启动时延敏感场景建议 `--onedir`（`python scripts/build_binary.py --onedir`）。
