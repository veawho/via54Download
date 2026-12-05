"""via54Download 全局默认参数。

参数取值依据见 docs/RESEARCH.md：
- 连接数、分片粒度对齐 aria2 官方实测（-x/-s/min-split-size）；
- 自适应并发对齐 aria2 adaptive per-server connection count 与社区实测（AIMD + 增益验证）；
- 限速/退避对齐 RFC 6585 / RFC 9110（429 + Retry-After 语义）。
"""
from __future__ import annotations

# ---------------- 网络 ----------------
CONNECT_TIMEOUT = 15.0            # 建连超时
READ_TIMEOUT = 30.0               # 单次读超时
READ_BUF = 256 * 1024             # 单次 socket 读取上限
SOCKET_RCVBUF = 4 * 1024 * 1024   # 加大内核接收缓冲，提升高 BDP 链路吞吐
MAX_REDIRECTS = 8

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ---------------- 并发 ----------------
DEFAULT_CONNECTIONS = 16          # 用户上限默认值（IDM 默认 8，aria2 -x 建议 8~16）
MIN_CONNECTIONS = 1
MAX_CONNECTIONS = 32              # 超过 32 极少有益且更易被 429 拒绝

# ---------------- 分段与分片 ----------------
PIECE_SIZE = 64 * 1024            # 分片位图粒度：64KB（aria2 为 16KB，此处折中降管理开销）
MIN_CHUNK = 1 * 1024 * 1024       # 单次 Range 请求下限 1MB（= aria2 min-split-size 默认）
MAX_CHUNK = 16 * 1024 * 1024      # 单次 Range 请求上限 16MB
CHUNKS_PER_CONNECTION = 8         # 单任务目标分块数 ≈ 有效连接数 × 该系数
MIN_SPLIT_SIZE = 1 * 1024 * 1024  # 小于 1MB 不分段，单连接直下
STALL_TIMEOUT = 15.0              # 单块无字节进展超过该时长视为僵死，回收给其他连接

# ---------------- 断点与控制 ----------------
CTL_VERSION = 2
CTL_SAVE_INTERVAL = 1.0           # 控制文件落盘间隔（秒）
MAX_RETRIES = 8                   # 单块最大重试次数
RETRY_BACKOFF_BASE = 0.6
RETRY_BACKOFF_CAP = 30.0
SPEED_WINDOW = 3.0                # 速度统计滑动窗口（秒）
PROGRESS_INTERVAL = 0.5           # 进度回调间隔

# ---------------- 自适应并发（AIMD + 增益验证） ----------------
ADAPTIVE_ENABLED = True
ADAPTIVE_START = 16               # 起始连接数：对齐 aria2/IDM/社区经验（16 已覆盖绝大多数限速源，且不撞 CDN 窗口争用）
ADAPTIVE_STEP = 1                 # 每次探测 +1
ADAPT_EVERY = 1.0                 # 评估周期（秒）
ADAPT_GAIN_THRESHOLD = 0.05       # 加连接后吞吐提升低于 5% 视为已饱和并回退
ADAPT_MIN_PROBE_BYTES = 2 * 1024 * 1024  # 窗口内样本太少不做判断
ADAPT_BACKOFF = 0.75              # 触发 429/503 时的乘性退避系数
ADAPT_COOLDOWN = 20.0             # 饱和/退避后暂停探测时长（秒）
ADAPT_REPROBE_DROP = 0.30         # 吞吐较上次评估下跌 30% 以上视为链路变化，重新探测

# ---------------- 限速与退避 ----------------
THROTTLE_STATUS = (408, 429, 500, 502, 503, 504)

# ---------------- 主机连接数学习 ----------------
HOST_LIMIT_ENABLED = True
HOST_STORE_NAME = "host_limits.json"

# ---------------- IO ----------------
ALLOC_MODE = "auto"               # auto | falloc | none

# ---------------- 服务 ----------------
API_HOST = "127.0.0.1"
API_PORT = 8770
MAX_CONCURRENT_TASKS = 3

# ---------------- BitTorrent ----------------
BT_MAX_PEERS=32                 # 同时连接的 peer 上限
BT_PEER_TIMEOUT=20.0             # 单 peer 连接/读取超时
BT_MAX_PEER_RETRIES=3            # 单 peer 重连次数
BT_REQUEST_BLOCKS=16             # 单 peer 在飞块数（16 块 = 256KB）
BT_STALL_TIMEOUT=30.0            # 单 peer 无数据判定停滞
BT_METADATA_TIMEOUT=45.0         # 磁力元数据拉取总超时
BT_LISTEN_PORT=6881              # 上报给 tracker 的监听端口（上传/做种模式会真实监听）

# ---------------- BitTorrent v2.2：上传、做种、DHT、PEX ----------------
BT_UPLOAD_ENABLED = True         # 是否应答对端 REQUEST（下载中即可反哺其他 peer）
BT_UPLOAD_RATE = 0.0             # 上传限速（字节/秒），0 = 不限
BT_SEED_TIME = 0.0               # 下载完成后继续做种秒数，0 = 完成后立即退出（与 aria2 --seed-time 对齐）
BT_SPARSE_FILES = True           # BEP 6 稀疏文件：先 truncate 占位，避免预分配写零开销
BT_PEX_ENABLED = True            # BEP 11 Peer Exchange：从对端交换 peer 列表
BT_PEX_INTERVAL = 60.0           # PEX 主动推送间隔（秒）
BT_MAX_PEX_PEERS = 256           # 单任务经 PEX 累积的 peer 上限
BT_DHT_ENABLED = True            # BEP 5 主网 DHT：无 tracker 的磁力也可取 peer
BT_DHT_TIMEOUT = 12.0            # DHT 查询总超时
BT_DHT_QUERY_TIMEOUT = 4.0       # 单次 KRPC 请求超时
BT_DHT_BOOTSTRAP = (
    "router.bittorrent.com:6881",
    "dht.transmissionbt.com:6881",
    "dht.libtorrent.org:25401",
    "router.utorrent.com:6881",
)
SOCKET_RCVBUF=1 << 20            # 单连接接收缓冲

# ---------------- ed2k (eDonkey2000 / eMule) ----------------
ED2K_MAX_PEERS = 16              # 同时连接的 ed2k 客户端上限
ED2K_PEER_TIMEOUT = 20.0         # 单 peer 连接/读取超时
ED2K_SERVER_TIMEOUT = 10.0       # 服务器登录与取源超时
ED2K_STALL_TIMEOUT = 45.0        # 全局无进展判定停滞
ED2K_SOURCE_ROUNDS = 3           # peer 全部断开后重新取源的轮数
ED2K_MAX_SOURCES = 200           # 单任务累积源上限
ED2K_STATE_INTERVAL = 2.0        # 断点状态落盘间隔（秒）
ED2K_LISTEN_PORT = 4662          # 上报给服务器/对端的 ed2k 监听端口
# 取源用的 eDonkey/eMule 服务器列表。默认留空（公网服务器地址变动频繁，
# 硬编码反而误导），可通过 --ed2k-server、REST/MCP 的 servers 参数，
# 或链接内置的 |server| 段提供。格式："host:port"
ED2K_SERVERS = ()

