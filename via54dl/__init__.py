"""via54Download —— 桌面下载器 + 面向 Agent 控制的多连接下载引擎。

定位：一个零第三方依赖的 HTTP/HTTPS 下载核心，同时提供 Tkinter 桌面图形
界面（任务列表/暂停/继续/删除/历史/设置）与 CLI、HTTP REST、MCP
（stdio JSON-RPC）三种控制面，任意 Agent 可直接调用；默认开启自适应多连接，
在“服务器按连接限速”的场景下用多连接吃满链路，在普通 CDN 上自动收敛
到低并发，避免 TCP 窗口争用导致的吞吐下降。
"""

__version__ = "2.4.2"

from .engine import (CANCELED, COMPLETED, DOWNLOADING, ERROR, PAUSED, PENDING,
                     DownloadTask, Fetcher, TaskSnapshot, human_size,
                     human_speed, suggest_filename)
from .btengine import BittorrentTask, is_torrent_source
from .handoff import HandoffRequest, parse_handoff
from .manager import TaskManager
from .metalink import load_metalink, parse_metalink
from .dht import DhtClient, find_peers_via_dht

__all__ = [
    "__version__",
    "TaskManager",
    "DownloadTask",
    "TaskSnapshot",
    "Fetcher",
    "human_size",
    "human_speed",
    "suggest_filename",
    "PENDING",
    "DOWNLOADING",
    "PAUSED",
    "COMPLETED",
    "ERROR",
    "CANCELED",
    "BittorrentTask",
    "is_torrent_source",
    "HandoffRequest",
    "parse_handoff",
    "load_metalink",
    "parse_metalink",
    "DhtClient",
    "find_peers_via_dht",
]
