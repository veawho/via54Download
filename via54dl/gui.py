"""via54Download 桌面图形界面（Tkinter，零第三方依赖）。

设计取舍
--------
1. 只用标准库 ``tkinter`` / ``ttk``：项目对「零第三方依赖」是硬约束，引入
   Qt/WebView 会让 wheel 变成重依赖，也会让 PyInstaller 产物膨胀十倍以上；
   Tkinter 在 Windows / macOS / Linux 上随 CPython 一起提供，双击即可运行。
2. 界面只负责展示与操作，下载全部交给 ``TaskManager``：GUI 与 CLI / REST / MCP
   共用同一套引擎，不存在「两套下载逻辑」。
3. 所有可能阻塞的调用（``submit`` 内含 URL 探测、Metalink 解析）都放到工作线程，
   UI 线程只做 400ms 轮询刷新，保证窗口不卡死。
4. 设置与任务历史落在用户配置目录（Windows 为 ``%APPDATA%\\via54dl``），
   关闭再打开仍能看到上次的任务记录，已完成/中断的任务可右键重新下载（走断点续传）。
"""
from __future__ import annotations
import logging as _dl_logging
_dl_logger = _dl_logging.getLogger(__name__)

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time

try:  # 少数 Linux 发行版把 tkinter 拆成独立的系统包，缺失时给出明确提示而不是 ImportError
    import tkinter as tk
    from tkinter import filedialog, font as tkfont, messagebox, ttk

    TK_IMPORT_ERROR: Optional[BaseException] = None
except Exception as exc:  # pragma: no cover - 取决于运行环境
    tk = None  # type: ignore[assignment]
    filedialog = tkfont = messagebox = ttk = None  # type: ignore[assignment]
    TK_IMPORT_ERROR = exc

from typing import Any, Dict, List, Optional, Set, Tuple

from . import __version__, config
from .api_server import DownloadHTTPServer
from .btengine import is_torrent_source
from .ed2klink import is_ed2k_source
from .engine import (CANCELED, COMPLETED, DOWNLOADING, ERROR, PAUSED, PENDING,
                     human_size, human_speed, suggest_filename)
from .manager import TaskManager
from .metalink import is_metalink_source
from .tray import WindowsTrayIcon, is_autostart_enabled, set_autostart

# tkinter 不可用时用 object 占位，保证模块可以被导入、CLI 能给出可读提示
_TkRoot = tk.Tk if tk is not None else object
_TkToplevel = tk.Toplevel if tk is not None else object

APP_NAME = "via54Download"
REFRESH_MS = 400          # UI 轮询间隔（毫秒）
UI_QUEUE_MS = 200         # 工作线程消息回收间隔（毫秒）
HISTORY_LIMIT = 300       # 历史任务保留条数

# via54Lab OS (Marvis x macOS x iOS Liquid Glass HIG) Light / Dark 调色板
PALETTES: Dict[str, Dict[str, Any]] = {
    "light": {
        "bg": "#F5F6F8",
        "card": "#FFFFFF",
        "subtle": "#EEF0F4",
        "border": "#E2E5EB",
        "border_strong": "#D5D9E0",
        "text": "#111318",
        "text_secondary": "#4B5565",
        "text_muted": "#7A8496",
        "accent": "#0866FF",
        "accent_hover": "#0052D9",
        "accent_soft": "#E6F0FF",
        "input_bg": "#FFFFFF",
        "status": {
            PENDING: "#7A8496",
            DOWNLOADING: "#0866FF",
            PAUSED: "#9A5500",
            COMPLETED: "#167934",
            CANCELED: "#7A8496",
            ERROR: "#B42318",
            "stopped": "#4B5565",
        },
    },
    "dark": {
        "bg": "#111215",
        "card": "#1D1E22",
        "subtle": "#25272D",
        "border": "#2C2E35",
        "border_strong": "#383B44",
        "text": "#F5F7FA",
        "text_secondary": "#A8B0BE",
        "text_muted": "#768092",
        "accent": "#0A84FF",
        "accent_hover": "#409CFF",
        "accent_soft": "#19304D",
        "input_bg": "#15161A",
        "status": {
            PENDING: "#768092",
            DOWNLOADING: "#0A84FF",
            PAUSED: "#FFC057",
            COMPLETED: "#6CE48A",
            CANCELED: "#768092",
            ERROR: "#FF827A",
            "stopped": "#A8B0BE",
        },
    },
}

# 任务状态 → 中文文案 / 行前景色
STATUS_TEXT = {
    PENDING: "排队中",
    DOWNLOADING: "下载中",
    PAUSED: "已暂停",
    COMPLETED: "已完成",
    CANCELED: "已取消",
    ERROR: "出错",
    "stopped": "已停止",
}
STATUS_STYLE = dict(PALETTES["light"]["status"])


def _detect_os_dark_mode() -> bool:
    """检测操作系统浅色/深色偏好，失败时安全回退为浅色。"""
    if sys.platform.startswith("win"):
        try:
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return int(val) == 0
        except Exception:
            return False
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(
                ["defaults", "read", "-g", "AppleInterfaceStyle"],
                stderr=subprocess.DEVNULL,
                timeout=0.5,
            )
            return b"Dark" in out
        except Exception:
            return False
    return False


def resolve_theme_name(theme: Optional[str] = None) -> str:
    """将 'auto' / 'light' / 'dark' 解析为实际调色板名称。"""
    val = str(theme or "auto").strip().lower()
    if val in ("light", "dark"):
        return val
    return "dark" if _detect_os_dark_mode() else "light"


def resolve_palette(theme: Optional[str] = None) -> Dict[str, Any]:
    """返回指定主题或系统主题对应的 via54Lab OS 调色板。"""
    return PALETTES[resolve_theme_name(theme)]
PROTOCOL_TEXT = {"http": "HTTP", "hls": "HLS", "torrent": "BT", "bt": "BT", "ed2k": "eD2K"}

# 可识别的下载链接：HTTP/FTP、磁力、eD2K
LINK_RE = re.compile(
    r"(?:https?|ftp)://[^\s\"'<>，。；、）】」]+"
    r"|magnet:\?[^\s\"'<>]+"
    r"|ed2k://[^\s\"'<>]+",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------
# 路径与配置
# --------------------------------------------------------------------------
def config_dir() -> str:
    """返回跨平台的用户配置目录，必要时创建。"""
    if sys.platform.startswith("win"):
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    path = os.path.join(base, "via54dl")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        _dl_logger.debug("ignored: %s", exc)
    return path


def default_download_dir() -> str:
    home = os.path.expanduser("~")
    for name in ("Downloads", "下载", "Documents"):
        cand = os.path.join(home, name)
        if os.path.isdir(cand):
            return cand
    return home


def _clamp_int(value: Any, low: int, high: int, fallback: int) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, num))


def _clamp_float(value: Any, low: float, high: float, fallback: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return fallback
    if num != num:  # NaN
        return fallback
    return max(low, min(high, num))


class GuiSettings:
    """GUI 偏好设置，JSON 持久化。"""

    DEFAULTS: Dict[str, Any] = {
        "download_dir": "",
        "connections": config.DEFAULT_CONNECTIONS,
        "rate_limit_kb": 0,
        "max_concurrent": config.MAX_CONCURRENT_TASKS,
        "proxy": "",
        "use_system_proxy": True,
        "watch_clipboard": True,
        "notify_on_done": True,
        "window_geometry": "1180x720",
        "api_enabled": True,
        "api_host": config.API_HOST,
        "api_port": config.API_PORT,
        "api_token": "",
        "close_to_tray": True,
        "start_minimized": False,
        "auto_start": False,
        "theme": "auto",
    }

    def __init__(self, path: Optional[str] = None):
        self.path = path or os.path.join(config_dir(), "gui.json")
        self.data: Dict[str, Any] = dict(self.DEFAULTS)

    # ---- 读写 ----
    def load(self) -> "GuiSettings":
        raw: Any = {}
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        data = dict(self.DEFAULTS)
        for key in self.DEFAULTS:
            if key in raw:
                data[key] = raw[key]
        self.data = data
        self._normalize()
        return self

    def save(self) -> None:
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.data, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _normalize(self) -> None:
        d = self.data
        directory = str(d.get("download_dir") or "")
        if not directory or not os.path.isdir(directory):
            directory = default_download_dir()
        d["download_dir"] = os.path.abspath(directory)
        d["connections"] = _clamp_int(d.get("connections"), config.MIN_CONNECTIONS,
                                      config.MAX_CONNECTIONS, config.DEFAULT_CONNECTIONS)
        d["max_concurrent"] = _clamp_int(d.get("max_concurrent"), 1, 32,
                                         config.MAX_CONCURRENT_TASKS)
        d["rate_limit_kb"] = _clamp_float(d.get("rate_limit_kb"), 0.0, 1048576.0, 0.0)
        d["proxy"] = str(d.get("proxy") or "").strip()
        d["use_system_proxy"] = bool(d.get("use_system_proxy", True))
        d["watch_clipboard"] = bool(d.get("watch_clipboard", True))
        d["notify_on_done"] = bool(d.get("notify_on_done", True))
        geometry = str(d.get("window_geometry") or "1180x720")
        if not re.fullmatch(r"\d+x\d+(\+-?\d+\+-?\d+)?", geometry):
            geometry = "1180x720"
        d["window_geometry"] = geometry
        d["api_enabled"] = bool(d.get("api_enabled", True))
        d["api_host"] = str(d.get("api_host") or config.API_HOST).strip() or config.API_HOST
        d["api_port"] = _clamp_int(d.get("api_port"), 1024, 65535, config.API_PORT)
        d["api_token"] = str(d.get("api_token") or "").strip()
        d["close_to_tray"] = bool(d.get("close_to_tray", True))
        d["start_minimized"] = bool(d.get("start_minimized", False))
        d["auto_start"] = bool(d.get("auto_start", False))
        theme = str(d.get("theme") or "auto").strip().lower()
        d["theme"] = theme if theme in ("auto", "light", "dark") else "auto"

    # ---- 便捷属性 ----
    @property
    def download_dir(self) -> str:
        return str(self.data.get("download_dir") or default_download_dir())

    @property
    def connections(self) -> int:
        return int(self.data.get("connections") or config.DEFAULT_CONNECTIONS)

    @property
    def max_concurrent(self) -> int:
        return int(self.data.get("max_concurrent") or config.MAX_CONCURRENT_TASKS)

    @property
    def rate_limit(self) -> Optional[float]:
        kb = float(self.data.get("rate_limit_kb") or 0)
        return kb * 1024 if kb > 0 else None

    @property
    def proxy(self) -> Optional[str]:
        value = str(self.data.get("proxy") or "").strip()
        return value or None

    @property
    def use_system_proxy(self) -> bool:
        return bool(self.data.get("use_system_proxy", True))


class HistoryStore:
    """任务历史，用于重启后仍在列表里看到上次的下载记录。"""

    def __init__(self, path: Optional[str] = None, limit: int = HISTORY_LIMIT):
        self.path = path or os.path.join(config_dir(), "history.json")
        self.limit = max(1, int(limit))
        self.records: List[Dict[str, Any]] = []
        self.load()

    def load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data: Any = json.load(fh)
        except (OSError, ValueError):
            data = []
        if isinstance(data, dict):
            data = data.get("tasks") or []
        if not isinstance(data, list):
            data = []
        self.records = [r for r in data if isinstance(r, dict) and r.get("id")]

    def save(self) -> None:
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"tasks": self.records}, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except OSError as exc:
            _dl_logger.debug("ignored: %s", exc)

    def upsert(self, record: Dict[str, Any]) -> None:
        task_id = record.get("id")
        if not task_id:
            return
        for index, item in enumerate(self.records):
            if item.get("id") == task_id:
                self.records[index] = dict(item, **record)
                break
        else:
            self.records.append(dict(record))
        if len(self.records) > self.limit:
            self.records = self.records[-self.limit:]
        self.save()

    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        for item in self.records:
            if item.get("id") == task_id:
                return item
        return None

    def remove(self, task_id: str) -> None:
        before = len(self.records)
        self.records = [r for r in self.records if r.get("id") != task_id]
        if len(self.records) != before:
            self.save()

    def clear(self, keep: Optional[Set[str]] = None) -> None:
        keep = keep or set()
        self.records = [r for r in self.records if r.get("id") in keep]
        self.save()


# --------------------------------------------------------------------------
# 格式化helper
# --------------------------------------------------------------------------
def extract_links(text: str) -> List[str]:
    """从任意文本中提取下载链接，去重保序。"""
    if not text:
        return []
    links: List[str] = []
    seen: Set[str] = set()
    for match in LINK_RE.finditer(text):
        link = match.group(0).strip().rstrip(".,;)]}")
        if not link or link in seen:
            continue
        seen.add(link)
        links.append(link)
    return links


def looks_like_link(text: str) -> bool:
    text = (text or "").strip()
    if not text or len(text) > 4096:
        return False
    if not LINK_RE.search(text):
        return False
    if text.lower().endswith((".torrent", ".metalink", ".meta4")) and len(text.split()) == 1:
        return True
    return bool(extract_links(text))


def fmt_size(value: Any) -> str:
    try:
        num = int(value or 0)
    except (TypeError, ValueError):
        num = 0
    return human_size(num) if num > 0 else "—"


def fmt_speed(value: Any) -> str:
    try:
        num = float(value or 0)
    except (TypeError, ValueError):
        num = 0.0
    if num != num or num <= 512:
        return "—"
    try:
        return human_speed(num)
    except Exception:
        return "—"


def fmt_eta(seconds: Any) -> str:
    try:
        sec = float(seconds or 0)
    except (TypeError, ValueError):
        return "—"
    if sec != sec or sec <= 0:
        return "—"
    sec = int(sec)
    if sec < 60:
        return "%d 秒" % sec
    minutes, sec = divmod(sec, 60)
    if minutes < 60:
        return "%d 分 %02d 秒" % (minutes, sec)
    hours, minutes = divmod(minutes, 60)
    return "%d 时 %02d 分" % (hours, minutes)


def progress_bar(ratio: Any, width: int = 10) -> str:
    try:
        value = float(ratio or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value != value:
        value = 0.0
    value = max(0.0, min(1.0, value))
    filled = int(round(value * width))
    return "█" * filled + "░" * (width - filled)


def shorten(text: str, width: int = 48) -> str:
    text = str(text or "")
    if len(text) <= width:
        return text
    return text[: max(1, width - 1)] + "…"


def _open_path(path: str) -> None:
    """用系统默认程序打开文件或目录。"""
    path = os.path.abspath(path)
    if not os.path.exists(path):
        return
    try:
        if sys.platform.startswith("win"):
            os.startfile(path)  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception as exc:
        _dl_logger.debug("ignored: %s", exc)


def _reveal_path(path: str) -> None:
    """在文件管理器中定位文件（Windows 高亮选中）。"""
    path = os.path.abspath(path)
    try:
        if sys.platform.startswith("win"):
            if os.path.isfile(path):
                subprocess.Popen('explorer /select,"%s"' % path)
            else:
                os.startfile(path if os.path.isdir(path) else os.path.dirname(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", path] if os.path.isfile(path) else ["open", os.path.dirname(path)])
        else:
            target = path if os.path.isdir(path) else os.path.dirname(path)
            subprocess.Popen(["xdg-open", target])
    except Exception as exc:
        _dl_logger.debug("ignored: %s", exc)


# --------------------------------------------------------------------------
# 新建下载对话框
# --------------------------------------------------------------------------
class AddDownloadDialog(_TkToplevel):
    """收集 URL / 目录 / 线程 / 限速，返回规范化后的提交描述。"""

    def __init__(self, master: "DownloadApp", settings: GuiSettings,
                 links: Optional[List[str]] = None):
        super().__init__(master)
        self.settings = settings
        self.result: Optional[Dict[str, Any]] = None
        self.title("新建下载")
        self.transient(master)
        self.resizable(True, False)
        self.configure(padx=0, pady=0, background=master.palette["bg"])

        body = ttk.Frame(self, padding=(14, 12))
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)

        ttk.Label(body, text="下载链接（一行一个，支持 HTTP / FTP / 磁力 / eD2K / Metalink）",
                  font=master.font_bold).grid(row=0, column=0, columnspan=3, sticky="w")
        text_frame = ttk.Frame(body)
        text_frame.grid(row=1, column=0, columnspan=3, sticky="nsew", pady=(6, 10))
        text_frame.columnconfigure(0, weight=1)
        p = master.palette
        self.text = tk.Text(
            text_frame, height=5, wrap="none", font=master.font_mono,
            relief="flat", borderwidth=1, highlightthickness=1,
            highlightbackground=p["border_strong"], highlightcolor=p["accent"],
            background=p["input_bg"], foreground=p["text"],
            insertbackground=p["text"], selectbackground=p["accent_soft"],
            selectforeground=p["text"], undo=True,
        )
        self.text.grid(row=0, column=0, sticky="nsew")
        tscroll = ttk.Scrollbar(text_frame, orient="vertical", command=self.text.yview)
        tscroll.grid(row=0, column=1, sticky="ns")
        self.text.configure(yscrollcommand=tscroll.set)
        if links:
            self.text.insert("1.0", "\n".join(links))

        ttk.Label(body, text="保存到").grid(row=2, column=0, sticky="w")
        self.dir_var = tk.StringVar(value=settings.download_dir)
        dir_entry = ttk.Entry(body, textvariable=self.dir_var)
        dir_entry.grid(row=2, column=1, sticky="ew", padx=(8, 6), pady=3)
        ttk.Button(body, text="浏览…", command=self._browse_dir).grid(row=2, column=2, sticky="e")

        ttk.Label(body, text="文件名").grid(row=3, column=0, sticky="w")
        self.name_var = tk.StringVar(value="")
        ttk.Entry(body, textvariable=self.name_var).grid(row=3, column=1, columnspan=2,
                                                         sticky="ew", padx=(8, 0), pady=3)
        ttk.Label(body, text="（可选，仅单个链接生效；留空按服务器建议命名）",
                  font=master.font_small, foreground=p["text_muted"]).grid(row=4, column=1, columnspan=2,
                                                                           sticky="w", padx=(8, 0))

        opts = ttk.Frame(body)
        opts.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(10, 0))
        ttk.Label(opts, text="连接数").pack(side="left")
        self.conn_var = tk.StringVar(value=str(settings.connections))
        ttk.Spinbox(opts, from_=config.MIN_CONNECTIONS, to=config.MAX_CONNECTIONS,
                    textvariable=self.conn_var, width=5).pack(side="left", padx=(6, 16))
        ttk.Label(opts, text="限速 (KB/s)").pack(side="left")
        self.rate_var = tk.StringVar(value=str(int(settings.data.get("rate_limit_kb") or 0)))
        ttk.Entry(opts, textvariable=self.rate_var, width=8).pack(side="left", padx=(6, 16))
        ttk.Label(opts, text="0 = 不限", font=master.font_small,
                  foreground=p["text_muted"]).pack(side="left")

        proxy_row = ttk.Frame(body)
        proxy_row.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        ttk.Label(proxy_row, text="代理").pack(side="left")
        self.proxy_var = tk.StringVar(value=settings.proxy or "")
        ttk.Entry(proxy_row, textvariable=self.proxy_var).pack(side="left", fill="x",
                                                              expand=True, padx=(8, 10))
        self.sysproxy_var = tk.BooleanVar(value=settings.use_system_proxy)
        ttk.Checkbutton(proxy_row, text="使用系统代理", variable=self.sysproxy_var).pack(side="left")

        buttons = ttk.Frame(body)
        buttons.grid(row=7, column=0, columnspan=3, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text="取消", command=self.destroy, style="Tool.TButton").pack(side="right")
        ttk.Button(buttons, text="开始下载", command=self._on_ok, style="Primary.TButton").pack(side="right", padx=(0, 8))

        self.text.focus_set()
        self.bind("<Escape>", lambda _e: self.destroy())
        self.bind("<Control-Return>", lambda _e: self._on_ok())
        self.update_idletasks()
        self._center(master)

    def _center(self, master: tk.Misc) -> None:
        try:
            width = max(660, self.winfo_reqwidth())
            height = self.winfo_reqheight()
            x = master.winfo_rootx() + max(0, (master.winfo_width() - width) // 2)
            y = master.winfo_rooty() + max(0, (master.winfo_height() - height) // 3)
            self.geometry("%dx%d+%d+%d" % (width, height, x, y))
        except tk.TclError as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _browse_dir(self) -> None:
        initial = self.dir_var.get().strip() or self.settings.download_dir
        chosen = filedialog.askdirectory(title="选择保存目录", initialdir=initial, parent=self)
        if chosen:
            self.dir_var.set(os.path.abspath(chosen))

    def _on_ok(self) -> None:
        links = extract_links(self.text.get("1.0", "end"))
        if not links:
            messagebox.showwarning("提示", "没有识别到有效的下载链接。\n支持 http / https / ftp / magnet / ed2k 链接。",
                                   parent=self)
            return
        directory = self.dir_var.get().strip()
        if not directory:
            messagebox.showwarning("提示", "请指定保存目录。", parent=self)
            return
        directory = os.path.abspath(os.path.expanduser(directory))
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("目录不可用", "无法创建或访问目录：\n%s\n\n%s" % (directory, exc),
                                 parent=self)
            return
        connections = _clamp_int(self.conn_var.get(), config.MIN_CONNECTIONS,
                                 config.MAX_CONNECTIONS, self.settings.connections)
        rate_kb = _clamp_float(self.rate_var.get(), 0.0, 1048576.0,
                               float(self.settings.data.get("rate_limit_kb") or 0))
        self.result = {
            "links": links,
            "dir": directory,
            "filename": self.name_var.get().strip() or None,
            "connections": connections,
            "rate": rate_kb * 1024 if rate_kb > 0 else None,
            "rate_kb": rate_kb,
            "proxy": self.proxy_var.get().strip() or None,
            "use_system_proxy": bool(self.sysproxy_var.get()),
        }
        self.destroy()


# --------------------------------------------------------------------------
# 设置对话框
# --------------------------------------------------------------------------
class SettingsDialog(_TkToplevel):
    def __init__(self, master: "DownloadApp", settings: GuiSettings):
        super().__init__(master)
        self.settings = settings
        self.saved = False
        self.title("设置")
        self.transient(master)
        self.resizable(False, False)
        self.configure(background=master.palette["bg"])

        body = ttk.Frame(self, padding=(14, 12))
        body.pack(fill="both", expand=True)
        body.columnconfigure(1, weight=1)

        ttk.Label(body, text="默认下载目录").grid(row=0, column=0, sticky="w")
        self.dir_var = tk.StringVar(value=settings.download_dir)
        ttk.Entry(body, textvariable=self.dir_var, width=46).grid(row=0, column=1,
                                                                  sticky="ew", padx=(8, 6), pady=3)
        ttk.Button(body, text="浏览…", command=self._browse_dir).grid(row=0, column=2, pady=3)

        ttk.Label(body, text="默认连接数").grid(row=1, column=0, sticky="w")
        self.conn_var = tk.StringVar(value=str(settings.connections))
        ttk.Spinbox(body, from_=config.MIN_CONNECTIONS, to=config.MAX_CONNECTIONS,
                    textvariable=self.conn_var, width=6).grid(row=1, column=1, sticky="w",
                                                              padx=(8, 0), pady=3)

        ttk.Label(body, text="默认限速 (KB/s)").grid(row=2, column=0, sticky="w")
        self.rate_var = tk.StringVar(value=str(int(settings.data.get("rate_limit_kb") or 0)))
        ttk.Entry(body, textvariable=self.rate_var, width=10).grid(row=2, column=1, sticky="w",
                                                                   padx=(8, 0), pady=3)

        ttk.Label(body, text="同时下载任务数").grid(row=3, column=0, sticky="w")
        self.concurrent_var = tk.StringVar(value=str(settings.max_concurrent))
        ttk.Spinbox(body, from_=1, to=32, textvariable=self.concurrent_var,
                    width=6).grid(row=3, column=1, sticky="w", padx=(8, 0), pady=3)

        ttk.Label(body, text="代理").grid(row=4, column=0, sticky="w")
        self.proxy_var = tk.StringVar(value=settings.proxy or "")
        ttk.Entry(body, textvariable=self.proxy_var, width=36).grid(row=4, column=1, sticky="ew",
                                                                    padx=(8, 6), pady=3)

        self.clip_var = tk.BooleanVar(value=settings.data.get("watch_clipboard", True))
        ttk.Checkbutton(body, text="监视剪贴板中的下载链接", variable=self.clip_var).grid(
            row=5, column=1, sticky="w", padx=(8, 0), pady=(8, 0))
        self.notify_var = tk.BooleanVar(value=settings.data.get("notify_on_done", True))
        ttk.Checkbutton(body, text="任务完成时提示", variable=self.notify_var).grid(
            row=6, column=1, sticky="w", padx=(8, 0))
        self.tray_var = tk.BooleanVar(value=settings.data.get("close_to_tray", True))
        ttk.Checkbutton(body, text="关闭窗口时最小化到系统托盘（后台运行）",
                        variable=self.tray_var).grid(row=7, column=1, sticky="w", padx=(8, 0))
        auto_default = bool(settings.data.get("auto_start", False))
        if os.name == "nt" and os.environ.get("VIA54_DISABLE_TRAY") != "1":
            auto_default = auto_default or is_autostart_enabled()
        self.autostart_var = tk.BooleanVar(value=auto_default)
        ttk.Checkbutton(body, text="开机自启动并最小化到托盘",
                        variable=self.autostart_var).grid(row=8, column=1, sticky="w", padx=(8, 0))
        self.api_enabled_var = tk.BooleanVar(value=settings.data.get("api_enabled", True))
        ttk.Checkbutton(body, text="启用浏览器扩展与本机控制接口 (HTTP)",
                        variable=self.api_enabled_var).grid(row=9, column=1, sticky="w", padx=(8, 0))
        ttk.Label(body, text="控制接口端口").grid(row=10, column=0, sticky="w", pady=(4, 0))
        self.api_port_var = tk.StringVar(value=str(settings.data.get("api_port") or config.API_PORT))
        ttk.Entry(body, textvariable=self.api_port_var, width=10).grid(
            row=10, column=1, sticky="w", padx=(8, 0), pady=(4, 0))

        buttons = ttk.Frame(body)
        buttons.grid(row=11, column=0, columnspan=3, sticky="e", pady=(14, 0))
        ttk.Button(buttons, text="取消", command=self.destroy, style="Tool.TButton").pack(side="right")
        ttk.Button(buttons, text="保存", command=self._on_ok, style="Primary.TButton").pack(side="right", padx=(0, 8))

        self.bind("<Escape>", lambda _e: self.destroy())
        self.update_idletasks()
        try:
            width = max(560, self.winfo_reqwidth())
            x = master.winfo_rootx() + max(0, (master.winfo_width() - width) // 2)
            y = master.winfo_rooty() + 120
            self.geometry("%dx%d+%d+%d" % (width, self.winfo_reqheight(), x, y))
        except tk.TclError as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _browse_dir(self) -> None:
        chosen = filedialog.askdirectory(title="选择默认下载目录",
                                         initialdir=self.dir_var.get().strip() or self.settings.download_dir,
                                         parent=self)
        if chosen:
            self.dir_var.set(os.path.abspath(chosen))

    def _on_ok(self) -> None:
        directory = os.path.abspath(os.path.expanduser(self.dir_var.get().strip()))
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("目录不可用", "无法创建或访问目录：\n%s\n\n%s" % (directory, exc),
                                 parent=self)
            return
        self.settings.data["download_dir"] = directory
        self.settings.data["connections"] = _clamp_int(self.conn_var.get(), config.MIN_CONNECTIONS,
                                                       config.MAX_CONNECTIONS,
                                                       config.DEFAULT_CONNECTIONS)
        self.settings.data["rate_limit_kb"] = _clamp_float(self.rate_var.get(), 0.0, 1048576.0, 0.0)
        self.settings.data["max_concurrent"] = _clamp_int(self.concurrent_var.get(), 1, 32,
                                                          config.MAX_CONCURRENT_TASKS)
        self.settings.data["proxy"] = self.proxy_var.get().strip()
        self.settings.data["watch_clipboard"] = bool(self.clip_var.get())
        self.settings.data["notify_on_done"] = bool(self.notify_var.get())
        self.settings.data["close_to_tray"] = bool(self.tray_var.get())
        self.settings.data["auto_start"] = bool(self.autostart_var.get())
        self.settings.data["api_enabled"] = bool(self.api_enabled_var.get())
        self.settings.data["api_port"] = _clamp_int(self.api_port_var.get(), 1024, 65535, config.API_PORT)
        self.settings.save()
        self.saved = True
        self.destroy()


# --------------------------------------------------------------------------
# 主窗口
# --------------------------------------------------------------------------
class DownloadApp(_TkRoot):
    """via54Download 主窗口：任务列表 + 工具栏 + 详情 + 状态栏。"""

    COLUMNS: Tuple[Tuple[str, str, int, str], ...] = (
        ("name", "文件名", 420, "w"),
        ("size", "大小", 100, "e"),
        ("progress", "进度", 160, "w"),
        ("speed", "速度", 110, "e"),
        ("eta", "剩余", 100, "e"),
        ("conns", "连接", 70, "center"),
        ("proto", "协议", 70, "center"),
        ("status", "状态", 90, "center"),
    )

    def __init__(self, settings: Optional[GuiSettings] = None,
                 initial_links: Optional[List[str]] = None,
                 start_hidden: bool = False):
        super().__init__()
        if settings is None:
            settings = GuiSettings().load()
        self.settings = settings
        self.manager = TaskManager(default_dir=self.settings.download_dir,
                                   max_concurrent=self.settings.max_concurrent,
                                   default_connections=self.settings.connections)
        self.history = HistoryStore()
        self._ui_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._rows: List[Dict[str, Any]] = []
        self._rendered: Set[str] = set()
        self._status_cache: Dict[str, str] = {}
        self._clip_seen = ""
        self._refresh_job: Optional[str] = None
        self._queue_job: Optional[str] = None
        self._shutdown_done = threading.Event()
        self._closing = False
        self._start_hidden = bool(start_hidden)
        self._api_server: Optional[DownloadHTTPServer] = None
        self._tray: Optional[WindowsTrayIcon] = None
        self.theme_name = resolve_theme_name(self.settings.data.get("theme"))
        self.palette = PALETTES[self.theme_name]
        self._toolbar: Optional[tk.Frame] = None
        self._toolbar_divider: Optional[tk.Frame] = None
        self._statusbar: Optional[tk.Frame] = None
        self._summary_label: Optional[tk.Label] = None
        self._status_label: Optional[tk.Label] = None
        self._detail_info_lbl: Optional[ttk.Label] = None
        self._theme_btn: Optional[ttk.Button] = None

        self.title("%s %s" % (APP_NAME, __version__))
        try:
            ico_cands = [
                os.path.join(getattr(sys, "_MEIPASS", ""), "via54dl", "assets", "via54Download.ico") if getattr(sys, "_MEIPASS", None) else "",
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "via54Download.ico"),
            ]
            for _ic in ico_cands:
                if _ic and os.path.isfile(_ic):
                    self.iconbitmap(default=_ic)
                    break
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
        self.geometry(self.settings.data.get("window_geometry") or "1180x720")
        self.minsize(900, 520)
        if self._start_hidden:
            try:
                self.withdraw()
            except tk.TclError as exc:
                _dl_logger.debug("ignored: %s", exc)

        self._setup_fonts()
        self._build_menu()
        self._build_toolbar()
        self._build_statusbar()
        self._build_body()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self._start_api_server()
        tray_ok = self._start_tray()
        if self._start_hidden and not tray_ok:
            try:
                self.deiconify()
            except tk.TclError as exc:
                _dl_logger.debug("ignored: %s", exc)

        self._refresh_job = self.after(REFRESH_MS, self._refresh)
        self._queue_job = self.after(UI_QUEUE_MS, self._drain_ui_queue)
        api_hint = ""
        if self._api_server is not None:
            api_hint = " · 扩展接口 :%d" % self._api_server.port
        self.status_var.set("就绪 · 默认保存到 %s%s" % (shorten(self.settings.download_dir, 50), api_hint))
        if initial_links:
            self.after(200, lambda: self._open_add_dialog(initial_links))

    # ---------------- 外观 ----------------
    def _setup_fonts(self) -> None:
        families = set(tkfont.families(self))
        family = "TkDefaultFont"
        for cand in ("Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC",
                     "Noto Sans CJK SC", "Segoe UI", "DejaVu Sans"):
            if cand in families:
                family = cand
                break
        mono = "TkFixedFont"
        for cand in ("Consolas", "Cascadia Mono", "Menlo", "DejaVu Sans Mono"):
            if cand in families:
                mono = cand
                break
        self.font_family = family
        self.font_normal = (family, 9)
        self.font_bold = (family, 9, "bold")
        self.font_small = (family, 8)
        self.font_mono = (mono, 9)
        try:
            self.option_add("*Font", self.font_normal)
        except tk.TclError as exc:
            _dl_logger.debug("ignored: %s", exc)

        style = ttk.Style(self)
        for theme in ("clam", "vista", "winnative", "default"):
            if theme in style.theme_names():
                try:
                    style.theme_use(theme)
                    break
                except tk.TclError:
                    continue
        self.style = style
        self._apply_theme(self.theme_name)

    def _apply_theme(self, theme_name: str) -> None:
        """应用 via54Lab OS Light / Dark HIG 调色板到所有 Tk/ttk 控件。"""
        self.theme_name = "dark" if theme_name == "dark" else "light"
        self.palette = PALETTES[self.theme_name]
        p = self.palette
        try:
            self.configure(background=p["bg"])
        except tk.TclError as exc:
            _dl_logger.debug("ignored: %s", exc)

        style = self.style
        style.configure(
            ".",
            background=p["bg"],
            foreground=p["text"],
            troughcolor=p["subtle"],
            bordercolor=p["border"],
            focuscolor=p["accent"],
            selectbackground=p["accent_soft"],
            selectforeground=p["text"],
            font=self.font_normal,
        )
        style.configure("TFrame", background=p["bg"])
        style.configure("TLabel", background=p["bg"], foreground=p["text"])
        style.configure("TLabelframe", background=p["card"], bordercolor=p["border"], relief="solid", borderwidth=1)
        style.configure("TLabelframe.Label", background=p["bg"], foreground=p["text_secondary"], font=self.font_bold)
        style.configure("TCheckbutton", background=p["bg"], foreground=p["text"])
        style.map("TCheckbutton", background=[("active", p["bg"])])
        style.configure(
            "TEntry",
            fieldbackground=p["input_bg"],
            foreground=p["text"],
            insertcolor=p["text"],
            bordercolor=p["border_strong"],
        )
        style.configure(
            "TSpinbox",
            fieldbackground=p["input_bg"],
            foreground=p["text"],
            background=p["subtle"],
            bordercolor=p["border_strong"],
            arrowcolor=p["text_secondary"],
        )
        style.configure(
            "TScrollbar",
            background=p["subtle"],
            troughcolor=p["bg"],
            bordercolor=p["border"],
            arrowcolor=p["text_secondary"],
        )
        style.configure(
            "Treeview",
            rowheight=28,
            font=self.font_normal,
            background=p["card"],
            fieldbackground=p["card"],
            foreground=p["text"],
            bordercolor=p["border"],
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            font=self.font_bold,
            background=p["subtle"],
            foreground=p["text_secondary"],
            bordercolor=p["border"],
            relief="flat",
        )
        style.map("Treeview.Heading", background=[("active", p["border"])])
        style.map(
            "Treeview",
            background=[("selected", p["accent_soft"])],
            foreground=[("selected", p["text"])],
        )
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=p["subtle"],
            background=p["accent"],
            bordercolor=p["border"],
            lightcolor=p["accent"],
            darkcolor=p["accent"],
            thickness=8,
        )
        style.configure(
            "Tool.TButton",
            padding=(10, 5),
            background=p["subtle"],
            foreground=p["text"],
            bordercolor=p["border"],
            relief="flat",
        )
        style.map(
            "Tool.TButton",
            background=[("active", p["border"]), ("pressed", p["border_strong"])],
            foreground=[("disabled", p["text_muted"])],
        )
        style.configure(
            "Primary.TButton",
            padding=(12, 5),
            background=p["accent"],
            foreground="#FFFFFF",
            bordercolor=p["accent"],
            relief="flat",
            font=self.font_bold,
        )
        style.map(
            "Primary.TButton",
            background=[("active", p["accent_hover"]), ("pressed", p["accent_hover"])],
            foreground=[("disabled", p["text_muted"])],
        )

        if self._toolbar is not None:
            self._toolbar.configure(background=p["card"])
        if self._toolbar_divider is not None:
            self._toolbar_divider.configure(background=p["border"])
        if self._statusbar is not None:
            self._statusbar.configure(background=p["subtle"])
        if self._summary_label is not None:
            self._summary_label.configure(background=p["subtle"], foreground=p["text_secondary"])
        if self._status_label is not None:
            self._status_label.configure(background=p["subtle"], foreground=p["text_muted"])
        if self._detail_info_lbl is not None:
            self._detail_info_lbl.configure(foreground=p["text_secondary"])
        if self._theme_btn is not None:
            self._theme_btn.configure(text="浅色模式" if self.theme_name == "dark" else "深色模式")
        if hasattr(self, "tree"):
            for state, color in p["status"].items():
                try:
                    self.tree.tag_configure(state, foreground=color)
                except tk.TclError as exc:
                    _dl_logger.debug("ignored: %s", exc)

    def toggle_theme(self) -> None:
        """在 via54Lab OS 浅色 / 深色主题之间切换并持久化。"""
        next_theme = "light" if self.theme_name == "dark" else "dark"
        self.settings.data["theme"] = next_theme
        self.settings.save()
        self._apply_theme(next_theme)

    def _build_menu(self) -> None:
        menubar = tk.Menu(self)
        file_menu = tk.Menu(menubar, tearoff=False)
        file_menu.add_command(label="新建下载…", accelerator="Ctrl+N", command=self.new_download)
        file_menu.add_command(label="从剪贴板添加", accelerator="Ctrl+V", command=self.add_from_clipboard)
        file_menu.add_separator()
        file_menu.add_command(label="清空已完成任务", command=self.clear_completed)
        file_menu.add_command(label="最小化到托盘", command=self._hide_to_tray)
        file_menu.add_command(label="完全退出", command=self._quit_app)
        menubar.add_cascade(label="文件", menu=file_menu)

        task_menu = tk.Menu(menubar, tearoff=False)
        task_menu.add_command(label="暂停", command=self.pause_selected)
        task_menu.add_command(label="继续", command=self.resume_selected)
        task_menu.add_command(label="重新下载", command=self.redownload_selected)
        task_menu.add_separator()
        task_menu.add_command(label="全部暂停", command=self.pause_all)
        task_menu.add_command(label="全部继续", command=self.resume_all)
        task_menu.add_separator()
        task_menu.add_command(label="打开文件", command=self.open_selected)
        task_menu.add_command(label="打开所在文件夹", command=self.open_folder_selected)
        task_menu.add_command(label="复制下载链接", command=self.copy_link_selected)
        task_menu.add_separator()
        task_menu.add_command(label="移除", accelerator="Delete", command=self.remove_selected)
        menubar.add_cascade(label="任务", menu=task_menu)

        tool_menu = tk.Menu(menubar, tearoff=False)
        tool_menu.add_command(label="设置…", command=self.open_settings)
        tool_menu.add_command(label="切换浅色/深色主题", command=self.toggle_theme)
        tool_menu.add_command(label="打开下载目录", command=self.open_download_dir)
        tool_menu.add_command(label="打开配置目录", command=lambda: _open_path(config_dir()))
        menubar.add_cascade(label="工具", menu=tool_menu)

        help_menu = tk.Menu(menubar, tearoff=False)
        help_menu.add_command(label="关于", command=self._show_about)
        menubar.add_cascade(label="帮助", menu=help_menu)

        try:
            self.config(menu=menubar)
        except tk.TclError as exc:
            _dl_logger.debug("ignored: %s", exc)
        self.bind_all("<Control-n>", lambda _e: self.new_download())
        self.bind_all("<Control-v>", lambda _e: self.add_from_clipboard())
        self.bind("<Delete>", lambda _e: self.remove_selected())

    def _build_toolbar(self) -> None:
        p = self.palette
        bar = tk.Frame(self, background=p["card"], height=48)
        bar.pack(side="top", fill="x")
        self._toolbar = bar
        self._buttons: Dict[str, ttk.Button] = {}
        specs = (
            ("新建下载", self.new_download),
            ("粘贴链接", self.add_from_clipboard),
            ("暂停", self.pause_selected),
            ("继续", self.resume_selected),
            ("重新下载", self.redownload_selected),
            ("移除", self.remove_selected),
            ("打开文件", self.open_selected),
            ("打开文件夹", self.open_folder_selected),
            ("清空已完成", self.clear_completed),
        )
        for text, command in specs:
            btn_style = "Primary.TButton" if text == "新建下载" else "Tool.TButton"
            button = ttk.Button(bar, text=text, command=command, style=btn_style)
            button.pack(side="left", padx=(8, 0), pady=9)
            self._buttons[text] = button
        ttk.Button(bar, text="设置", command=self.open_settings,
                   style="Tool.TButton").pack(side="right", padx=(6, 8), pady=9)
        theme_label = "浅色模式" if self.theme_name == "dark" else "深色模式"
        self._theme_btn = ttk.Button(bar, text=theme_label, command=self.toggle_theme,
                                     style="Tool.TButton")
        self._theme_btn.pack(side="right", padx=(8, 0), pady=9)
        self._toolbar_divider = tk.Frame(self, background=p["border"], height=1)
        self._toolbar_divider.pack(side="top", fill="x")

    def _build_statusbar(self) -> None:
        p = self.palette
        bar = tk.Frame(self, background=p["subtle"])
        bar.pack(side="bottom", fill="x")
        self._statusbar = bar
        self.summary_var = tk.StringVar(value="")
        self._summary_label = tk.Label(bar, textvariable=self.summary_var, background=p["subtle"],
                                       anchor="w", font=self.font_small, fg=p["text_secondary"])
        self._summary_label.pack(side="left", padx=10, pady=4)
        self.status_var = tk.StringVar(value="")
        self._status_label = tk.Label(bar, textvariable=self.status_var, background=p["subtle"],
                                      anchor="e", font=self.font_small, fg=p["text_muted"])
        self._status_label.pack(side="right", padx=10, pady=4)

    def _build_body(self) -> None:
        body = ttk.Frame(self, padding=(10, 8, 10, 6))
        body.pack(side="top", fill="both", expand=True)

        tree_frame = ttk.Frame(body)
        tree_frame.pack(side="top", fill="both", expand=True)
        columns = tuple(col for col, _t, _w, _a in self.COLUMNS)
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="headings",
                                 selectmode="extended")
        for col, title, width, anchor in self.COLUMNS:
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor=anchor, minwidth=60,
                             stretch=(col == "name"))
        yscroll = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=yscroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        yscroll.pack(side="right", fill="y")
        for state, color in self.palette["status"].items():
            self.tree.tag_configure(state, foreground=color)
        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<<TreeviewSelect>>", lambda _e: self._on_select())
        self.tree.bind("<Button-3>", self._on_right_click)

        detail = ttk.LabelFrame(body, text="任务详情", padding=(10, 6))
        detail.pack(side="bottom", fill="x", pady=(8, 0))
        self.detail_title = tk.StringVar(value="未选择任务")
        ttk.Label(detail, textvariable=self.detail_title, font=self.font_bold,
                  anchor="w").pack(fill="x")
        self.detail_progress = ttk.Progressbar(detail, orient="horizontal",
                                               mode="determinate", maximum=1000)
        self.detail_progress.pack(fill="x", pady=(6, 6))
        self.detail_info = tk.StringVar(value="选择一行查看保存路径、链接与校验信息。")
        self._detail_info_lbl = ttk.Label(detail, textvariable=self.detail_info, font=self.font_small,
                                          foreground=self.palette["text_secondary"], anchor="w", justify="left")
        self._detail_info_lbl.pack(fill="x")

    # ---------------- 数据收集 ----------------
    def _target_for(self, url: str, directory: str, filename: Optional[str]) -> str:
        """HTTP 类任务给完整文件路径，BT / eD2K / Metalink 给目录。"""
        if is_torrent_source(url) or is_ed2k_source(url) or is_metalink_source(url):
            return directory
        name = filename or suggest_filename(url)
        return os.path.join(directory, name)

    def _live_row(self, task: Dict[str, Any]) -> Dict[str, Any]:
        path = str(task.get("out_path") or "")
        url = str(task.get("url") or "")
        status = str(task.get("status") or PENDING)
        try:
            ratio = float(task.get("progress") or 0.0)
        except (TypeError, ValueError):
            ratio = 0.0
        name = os.path.basename(path) or suggest_filename(url)
        protocol = str(task.get("protocol") or "http")
        return {
            "iid": "t-" + str(task.get("id")),
            "task_id": str(task.get("id")),
            "live": True,
            "path": path,
            "url": url,
            "raw": task,
            "values": (
                shorten(name, 64),
                fmt_size(task.get("total_size")),
                "%s %5.1f%%" % (progress_bar(ratio), ratio * 100),
                fmt_speed(task.get("speed")),
                fmt_eta(task.get("eta")),
                "%s/%s" % (task.get("active_connections", 0), task.get("connections", 0)),
                PROTOCOL_TEXT.get(protocol, protocol.upper()),
                STATUS_TEXT.get(status, status),
            ),
            "tag": status if status in STATUS_STYLE else PENDING,
        }

    def _history_row(self, record: Dict[str, Any]) -> Dict[str, Any]:
        path = str(record.get("path") or "")
        url = str(record.get("url") or "")
        total = record.get("total_size") or 0
        done = record.get("downloaded") or 0
        try:
            ratio = (float(done) / float(total)) if float(total) > 0 else 0.0
        except (TypeError, ValueError):
            ratio = 0.0
        status = str(record.get("status") or "stopped")
        protocol = str(record.get("protocol") or "http")
        name = os.path.basename(path) or suggest_filename(url)
        return {
            "iid": "h-" + str(record.get("id")),
            "task_id": str(record.get("id")),
            "live": False,
            "path": path,
            "url": url,
            "raw": record,
            "values": (
                shorten(name, 64),
                fmt_size(total),
                "%s %5.1f%%" % (progress_bar(ratio), ratio * 100),
                "—",
                "—",
                "—",
                PROTOCOL_TEXT.get(protocol, protocol.upper()),
                STATUS_TEXT.get(status, status),
            ),
            "tag": status if status in STATUS_STYLE else "stopped",
        }

    def _collect_rows(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        live = self.manager.list_dicts()
        live_ids: Set[str] = set()
        live_paths: Set[str] = set()
        for task in live:
            task_id = str(task.get("id"))
            live_ids.add(task_id)
            path = str(task.get("out_path") or "")
            if path:
                live_paths.add(os.path.normcase(os.path.abspath(path)))
            rows.append(self._live_row(task))
        for record in reversed(self.history.records):
            record_id = str(record.get("id"))
            if record_id in live_ids:
                continue
            path = str(record.get("path") or "")
            if path and os.path.normcase(os.path.abspath(path)) in live_paths:
                continue
            rows.append(self._history_row(record))
        return rows

    # ---------------- 渲染 ----------------
    def _render(self, rows: List[Dict[str, Any]]) -> None:
        selection = set(self.tree.selection())
        incoming = set()
        for row in rows:
            iid = row["iid"]
            incoming.add(iid)
            values = row["values"]
            tags = (row["tag"],)
            if iid in self._rendered:
                try:
                    self.tree.item(iid, values=values, tags=tags)
                except tk.TclError:
                    self._rendered.discard(iid)
                    self.tree.insert("", "end", iid=iid, values=values, tags=tags)
                    self._rendered.add(iid)
            else:
                self.tree.insert("", "end", iid=iid, values=values, tags=tags)
                self._rendered.add(iid)
        for iid in list(self._rendered):
            if iid not in incoming:
                try:
                    self.tree.delete(iid)
                except tk.TclError as exc:
                    _dl_logger.debug("ignored: %s", exc)
                self._rendered.discard(iid)
        keep = [iid for iid in selection if iid in incoming]
        if keep and set(self.tree.selection()) != set(keep):
            try:
                self.tree.selection_set(keep)
            except tk.TclError as exc:
                _dl_logger.debug("ignored: %s", exc)

    def _update_summary(self) -> None:
        stats: Dict[str, Any] = {}
        try:
            stats = self.manager.stats()
        except Exception:
            stats = {}
        tasks = stats.get("tasks", 0)
        active = stats.get("active", 0)
        speed = stats.get("total_speed_human") or "0 B/s"
        conns = stats.get("active_connections", 0)
        self.summary_var.set("任务 %s · 下载中 %s · 总速度 %s · 活动连接 %s · 并发上限 %s"
                             % (tasks, active, speed, conns, stats.get("max_concurrent", "—")))

    def _update_detail(self) -> None:
        rows = self._selected_rows()
        if not rows:
            self.detail_title.set("未选择任务")
            self.detail_info.set("选择一行查看保存路径、链接与校验信息。")
            self.detail_progress["value"] = 0
            return
        row = rows[0]
        raw = row["raw"]
        name = os.path.basename(row["path"]) or suggest_filename(row["url"])
        self.detail_title.set(shorten(name, 110))
        if row["live"]:
            total = raw.get("total_size") or 0
            done = raw.get("downloaded") or 0
            ratio = float(raw.get("progress") or 0.0)
            parts = [
                "状态：%s" % STATUS_TEXT.get(str(raw.get("status")), raw.get("status")),
                "已下载：%s / %s" % (fmt_size(done), fmt_size(total)),
                "速度：%s" % fmt_speed(raw.get("speed")),
                "剩余：%s" % fmt_eta(raw.get("eta")),
                "连接：%s/%s" % (raw.get("active_connections", 0), raw.get("connections", 0)),
                "协议：%s" % PROTOCOL_TEXT.get(str(raw.get("protocol") or "http"),
                                              str(raw.get("protocol") or "http").upper()),
            ]
            if raw.get("sha256"):
                parts.append("SHA256：%s%s" % (str(raw.get("sha256"))[:16],
                                               "（校验通过）" if raw.get("sha256_match") else ""))
            if raw.get("error"):
                parts.append("错误：%s" % shorten(str(raw.get("error")), 160))
            self.detail_info.set("   ".join(parts) + "\n保存到：%s" % row["path"])
        else:
            ratio = 0.0
            total = raw.get("total_size") or 0
            done = raw.get("downloaded") or 0
            if total:
                ratio = float(done) / float(total)
            self.detail_info.set("状态：%s（历史记录，可右键重新下载续传）   已下载：%s / %s\n保存到：%s\n链接：%s"
                                 % (STATUS_TEXT.get(str(raw.get("status")), raw.get("status")),
                                    fmt_size(done), fmt_size(total), row["path"],
                                    shorten(row["url"], 100)))
        self.detail_progress["value"] = int(max(0.0, min(1.0, ratio)) * 1000)

    def _update_actions(self) -> None:
        rows = self._selected_rows()
        any_row = bool(rows)
        can_pause = any(r["live"] and r["raw"].get("status") == DOWNLOADING for r in rows)
        can_resume = any(r["live"] and r["raw"].get("status") in (PAUSED, ERROR) for r in rows)
        can_redownload = any(r["live"] and r["raw"].get("status") in (PAUSED, ERROR, CANCELED)
                             or (not r["live"]) for r in rows)
        has_file = any(r["path"] and os.path.isfile(r["path"]) for r in rows)
        self._set_button("暂停", can_pause)
        self._set_button("继续", can_resume)
        self._set_button("重新下载", can_redownload)
        self._set_button("移除", any_row)
        self._set_button("打开文件", has_file)
        self._set_button("打开文件夹", any(bool(r["path"]) for r in rows))

    def _set_button(self, name: str, enabled: bool) -> None:
        button = self._buttons.get(name)
        if button is None:
            return
        try:
            button.state(["!disabled"] if enabled else ["disabled"])
        except tk.TclError as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _selected_rows(self) -> List[Dict[str, Any]]:
        if not self._rows:
            return []
        selection = set(self.tree.selection())
        return [row for row in self._rows if row["iid"] in selection]

    # ---------------- 刷新循环 ----------------
    def _refresh(self) -> None:
        if self._closing:
            return
        try:
            rows = self._collect_rows()
            self._rows = rows
            self._render(rows)
            self._update_summary()
            self._track_history(rows)
            self._update_detail()
            self._update_actions()
            self._check_clipboard()
        except Exception as exc:  # 刷新失败不能弄死界面
            self.status_var.set("刷新异常：%s" % exc)
        finally:
            if not self._closing:
                self._refresh_job = self.after(REFRESH_MS, self._refresh)

    def _track_history(self, rows: List[Dict[str, Any]]) -> None:
        for row in rows:
            if not row["live"]:
                continue
            task = row["raw"]
            task_id = row["task_id"]
            status = str(task.get("status") or "")
            previous = self._status_cache.get(task_id)
            if previous == status:
                continue
            self._status_cache[task_id] = status
            if status in (COMPLETED, CANCELED, ERROR):
                self.history.upsert({
                    "id": task_id,
                    "url": task.get("url") or "",
                    "path": task.get("out_path") or "",
                    "status": status,
                    "total_size": task.get("total_size") or 0,
                    "downloaded": task.get("downloaded") or 0,
                    "protocol": task.get("protocol") or "http",
                    "updated_at": time.time(),
                })
                if status == COMPLETED and previous is not None:
                    self._notify_done(row)

    def _notify_done(self, row: Dict[str, Any]) -> None:
        name = os.path.basename(row["path"]) or "任务"
        self.status_var.set("已完成：%s" % shorten(name, 60))
        if not self.settings.data.get("notify_on_done", True):
            return
        try:
            if self._tray is not None and self.settings.data.get("notify_on_done", True):
                self._tray.notify("下载完成", name)
            elif sys.platform.startswith("win"):
                import winsound
                winsound.MessageBeep()
            else:
                self.bell()
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _check_clipboard(self) -> None:
        if not self.settings.data.get("watch_clipboard", True):
            return
        try:
            text = (self.clipboard_get() or "").strip()
        except tk.TclError:
            return
        if not text or text == self._clip_seen or len(text) > 4096:
            return
        links = extract_links(text)
        if not links:
            return
        self._clip_seen = text
        self.status_var.set("剪贴板检测到链接：%s —— 按 Ctrl+V 添加" % shorten(links[0], 60))

    def _drain_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self._ui_queue.get_nowait()
                if kind == "error":
                    self.status_var.set(str(payload))
                elif kind == "submitted":
                    self.status_var.set("已加入下载队列：%s" % shorten(str(payload), 70))
                elif kind == "handoff":
                    name = (payload or {}).get("filename") or (payload or {}).get("out_path") or ""
                    self.status_var.set("已接管浏览器下载：%s" % shorten(os.path.basename(str(name)), 60))
                    self._refresh_now()
                elif kind == "show_ui":
                    self._restore_from_tray()
                    if payload == "new":
                        self.after(50, self.new_download)
                elif kind == "quit_app":
                    self._quit_app()
        except queue.Empty as exc:
            _dl_logger.debug("ignored: %s", exc)
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
        if not self._closing:
            self._queue_job = self.after(UI_QUEUE_MS, self._drain_ui_queue)

    def _refresh_now(self) -> None:
        try:
            rows = self._collect_rows()
            self._rows = rows
            self._render(rows)
            self._update_summary()
            self._update_detail()
            self._update_actions()
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)

    # ---------------- 交互动作 ----------------
    def new_download(self) -> None:
        self._open_add_dialog([])

    def add_from_clipboard(self) -> None:
        try:
            text = self.clipboard_get()
        except tk.TclError:
            messagebox.showinfo("剪贴板", "剪贴板里没有文本内容。", parent=self)
            return
        links = extract_links(text)
        if not links:
            messagebox.showinfo("剪贴板", "剪贴板里没有识别到下载链接。\n支持 http / https / ftp / magnet / ed2k。",
                                parent=self)
            return
        self._open_add_dialog(links)

    def _open_add_dialog(self, links: Optional[List[str]]) -> None:
        dialog = AddDownloadDialog(self, self.settings, links or [])
        self.wait_window(dialog)
        if dialog.result:
            self._submit(dialog.result)

    def _submit(self, spec: Dict[str, Any]) -> None:
        directory = spec["dir"]
        self.settings.data["download_dir"] = directory
        self.settings.data["connections"] = spec["connections"]
        self.settings.data["rate_limit_kb"] = spec.get("rate_kb") or 0
        self.settings.save()
        try:
            self.manager.default_dir = directory
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
        self.status_var.set("正在添加 %d 个任务…" % len(spec["links"]))
        threading.Thread(target=self._submit_worker, args=(spec,), daemon=True).start()

    def _submit_worker(self, spec: Dict[str, Any]) -> None:
        links = spec["links"]
        single = len(links) == 1
        for url in links:
            try:
                target = self._target_for(url, spec["dir"],
                                          spec.get("filename") if single else None)
                snapshot = self.manager.submit(
                    url,
                    out_path=target,
                    connections=spec["connections"],
                    rate_limit=spec.get("rate"),
                    proxy=spec.get("proxy"),
                    use_system_proxy=spec.get("use_system_proxy", True),
                )
                self._ui_queue.put(("submitted", url))
                self._status_cache[snapshot.id] = snapshot.status
            except Exception as exc:
                self._ui_queue.put(("error", "添加失败（%s）：%s" % (shorten(url, 40), exc)))

    def pause_all(self) -> None:
        """暂停全部进行中/排队任务（常规下载器的批量控制）。"""
        done = 0
        for task in list(self.manager.list()):
            if task.status not in (DOWNLOADING, PENDING):
                continue
            try:
                if self.manager.pause(task.id):
                    done += 1
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)
        self.status_var.set("已暂停 %d 个任务" % done if done else "没有正在进行的任务")
        self._refresh_now()

    def resume_all(self) -> None:
        """继续全部已暂停/出错任务。"""
        done = 0
        for task in list(self.manager.list()):
            if task.status not in (PAUSED, ERROR):
                continue
            try:
                if self.manager.resume(task.id):
                    done += 1
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)
        self.status_var.set("已继续 %d 个任务" % done if done else "没有可继续的任务")
        self._refresh_now()

    def pause_selected(self) -> None:
        rows = [r for r in self._selected_rows() if r["live"]]
        if not rows:
            self.status_var.set("请先选择正在下载的任务")
            return
        done = 0
        for row in rows:
            try:
                if self.manager.pause(row["task_id"]):
                    done += 1
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)
        self.status_var.set("已暂停 %d 个任务" % done if done else "所选任务当前不可暂停（排队中的任务会自动等待）")
        self._refresh_now()

    def resume_selected(self) -> None:
        rows = [r for r in self._selected_rows() if r["live"]]
        if not rows:
            self.status_var.set("请先选择已暂停或出错的任务")
            return
        done = 0
        for row in rows:
            try:
                if self.manager.resume(row["task_id"]):
                    done += 1
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)
        self.status_var.set("已继续 %d 个任务" % done if done else "所选任务当前不可继续")
        self._refresh_now()

    def redownload_selected(self) -> None:
        """对已暂停/出错/已取消/历史任务重新发起下载（走引擎断点续传）。"""
        rows = self._selected_rows()
        if not rows:
            return
        specs: List[Dict[str, Any]] = []
        for row in rows:
            url = row["url"]
            if not url:
                continue
            path = row["path"]
            directory = os.path.dirname(path) if path and os.path.isfile(path) else (
                os.path.dirname(path) if path and not os.path.isdir(path) else self.settings.download_dir)
            if not directory or not os.path.isdir(directory):
                directory = self.settings.download_dir
            specs.append({
                "links": [url],
                "dir": directory,
                "filename": os.path.basename(path) if path and not is_torrent_source(url)
                and not is_ed2k_source(url) and not is_metalink_source(url) else None,
                "connections": self.settings.connections,
                "rate": self.settings.rate_limit,
                "rate_kb": self.settings.data.get("rate_limit_kb") or 0,
                "proxy": self.settings.proxy,
                "use_system_proxy": self.settings.use_system_proxy,
            })
        for spec in specs:
            self._submit(spec)
        if specs:
            self.status_var.set("正在重新下载 %d 个任务…" % len(specs))

    def remove_selected(self) -> None:
        rows = self._selected_rows()
        if not rows:
            return
        answer = messagebox.askyesnocancel(
            "移除任务",
            "移除选中的 %d 个任务？\n\n选「是」：连同已下载的本地文件一起删除\n选「否」：只移除任务记录，保留文件" % len(rows),
            parent=self)
        if answer is None:
            return
        delete_file = bool(answer)
        targets = [(row["task_id"], row["live"]) for row in rows]
        self.status_var.set("正在移除任务…")

        def work() -> None:
            for task_id, live in targets:
                try:
                    if live:
                        self.manager.cancel(task_id, delete_file=delete_file)
                        self.manager.remove(task_id)
                    else:
                        self.history.remove(task_id)
                except Exception as exc:
                    _dl_logger.debug("ignored: %s", exc)
                self._status_cache.pop(task_id, None)
            self._ui_queue.put(("submitted", "已移除 %d 个任务" % len(targets)))

        threading.Thread(target=work, daemon=True).start()

    def clear_completed(self) -> None:
        rows = self._rows
        finished = [r for r in rows if r["live"] and r["raw"].get("status") in
                    (COMPLETED, CANCELED, ERROR)]
        keep = {r["task_id"] for r in rows if r["live"] and r not in finished}
        for row in finished:
            try:
                self.manager.remove(row["task_id"])
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)
            self._status_cache.pop(row["task_id"], None)
        self.history.clear(keep=keep)
        self._refresh_now()
        self.status_var.set("已清空 %d 条已完成任务" % len(finished))

    def open_selected(self) -> None:
        rows = self._selected_rows()
        if not rows:
            return
        for row in rows:
            path = row["path"]
            if path and os.path.isfile(path):
                _open_path(path)
                return
        self.open_folder_selected()

    def open_folder_selected(self) -> None:
        rows = self._selected_rows()
        if not rows:
            self.open_download_dir()
            return
        path = rows[0]["path"]
        if not path:
            self.open_download_dir()
            return
        if os.path.exists(path):
            _reveal_path(path)
        else:
            _open_path(os.path.dirname(path) or self.settings.download_dir)

    def copy_link_selected(self) -> None:
        rows = self._selected_rows()
        if not rows:
            return
        text = "\n".join(r["url"] for r in rows if r["url"])
        if not text:
            return
        self.clipboard_clear()
        self.clipboard_append(text)
        self._clip_seen = text
        self.status_var.set("已复制 %d 条链接到剪贴板" % len(rows))

    def open_download_dir(self) -> None:
        directory = self.settings.download_dir
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            _dl_logger.debug("ignored: %s", exc)
        _open_path(directory)

    def open_settings(self) -> None:
        dialog = SettingsDialog(self, self.settings)
        self.wait_window(dialog)
        if not dialog.saved:
            return
        self.settings = self.settings.load()
        self.settings.save()
        try:
            self.manager.default_dir = self.settings.download_dir
            self.manager.default_connections = self.settings.connections
            setter = getattr(self.manager, "set_max_concurrent", None)
            if callable(setter):
                setter(self.settings.max_concurrent)
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
        if os.name == "nt" and os.environ.get("VIA54_DISABLE_TRAY") != "1":
            try:
                set_autostart(bool(self.settings.data.get("auto_start", False)))
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)
        self._stop_api_server()
        self._start_api_server()
        self.status_var.set("设置已保存 · 默认保存到 %s" % shorten(self.settings.download_dir, 60))
        self._refresh_now()

    def _api_settings(self) -> Dict[str, Any]:
        return dict(self.settings.data)

    def _start_api_server(self) -> None:
        if not self.settings.data.get("api_enabled", True):
            return
        if self._api_server is not None:
            return
        host = str(self.settings.data.get("api_host") or config.API_HOST)
        port = int(self.settings.data.get("api_port") or config.API_PORT)
        token = str(self.settings.data.get("api_token") or "").strip() or None
        srv = DownloadHTTPServer(
            self.manager,
            host=host,
            port=port,
            token=token,
            settings_provider=self._api_settings,
            on_handoff=lambda data: self._ui_queue.put(("handoff", data)),
            on_show_ui=lambda action: self._ui_queue.put(("show_ui", action)),
        )
        try:
            srv.start(background=True)
            self._api_server = srv
        except OSError as exc:
            self._api_server = None
            try:
                self.status_var.set("HTTP 接口启动失败(:%d)：%s" % (port, exc))
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)

    def _stop_api_server(self) -> None:
        srv = self._api_server
        self._api_server = None
        if srv is not None:
            try:
                srv.stop()
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)

    def _start_tray(self) -> bool:
        if self._tray is not None:
            return True
        if os.name != "nt" or os.environ.get("VIA54_DISABLE_TRAY") == "1":
            return False
        tray = WindowsTrayIcon(
            tooltip=f"{APP_NAME} {__version__}",
            on_show=lambda: self._ui_queue.put(("show_ui", "show")),
            on_new=lambda: self._ui_queue.put(("show_ui", "new")),
            on_quit=lambda: self._ui_queue.put(("quit_app", None)),
        )
        if tray.start():
            self._tray = tray
            return True
        return False

    def _tray_active(self) -> bool:
        return self._tray is not None

    def _hide_to_tray(self) -> None:
        if not self._tray_active() and not self._start_tray():
            try:
                self.iconify()
            except tk.TclError as exc:
                _dl_logger.debug("ignored: %s", exc)
            return
        try:
            self.settings.data["window_geometry"] = self.geometry()
            self.settings.save()
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
        try:
            self.withdraw()
        except tk.TclError as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _restore_from_tray(self) -> None:
        try:
            self.deiconify()
            self.state("normal")
            self.lift()
            self.focus_force()
            self.attributes("-topmost", True)
            self.after(120, lambda: self.attributes("-topmost", False))
        except tk.TclError as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _quit_app(self) -> None:
        self._on_close(force=True)

    def _on_select(self) -> None:
        self._update_detail()
        self._update_actions()

    def _on_double_click(self, event: tk.Event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        self.open_selected()

    def _on_right_click(self, event: tk.Event) -> None:
        iid = self.tree.identify_row(event.y)
        if iid:
            if iid not in self.tree.selection():
                self.tree.selection_set(iid)
        else:
            self.tree.selection_remove(*self.tree.selection())
        self._update_actions()
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="暂停", command=self.pause_selected)
        menu.add_command(label="继续", command=self.resume_selected)
        menu.add_command(label="重新下载", command=self.redownload_selected)
        menu.add_separator()
        menu.add_command(label="打开文件", command=self.open_selected)
        menu.add_command(label="打开所在文件夹", command=self.open_folder_selected)
        menu.add_command(label="复制下载链接", command=self.copy_link_selected)
        menu.add_separator()
        menu.add_command(label="移除", command=self.remove_selected)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()

    def _show_about(self) -> None:
        messagebox.showinfo(
            "关于 %s" % APP_NAME,
            "%s %s\n\n零第三方依赖的多协议下载器。\n"
            "支持 HTTP/HTTPS 多连接分片、断点续传、BitTorrent/磁力、eD2K、Metalink 镜像。\n\n"
            "同一个引擎还可通过 CLI、HTTP REST 与 MCP 控制。\n"
            "项目主页：https://github.com/veawho/via54Download"
            % (APP_NAME, __version__),
            parent=self)

    # ---------------- 退出 ----------------
    def destroy(self) -> None:
        """销毁窗口前先撤销定时回调。

        直接调用 ``destroy()``（测试、被其它程序嵌入）时也要停掉刷新定时器，
        否则 Tk 解释器已经销毁、回调却还在排队，会抛
        ``invalid command name "..._refresh"``。
        """
        self._closing = True
        for attr in ("_refresh_job", "_queue_job"):
            job = getattr(self, attr, None)
            setattr(self, attr, None)
            if job:
                try:
                    self.after_cancel(job)
                except Exception as exc:
                    _dl_logger.debug("ignored: %s", exc)
        try:
            self.settings.data["window_geometry"] = self.geometry()
            self.settings.save()
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception as exc:
                _dl_logger.debug("ignored: %s", exc)
            self._tray = None
        self._stop_api_server()
        try:
            super().destroy()
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)

    def _on_close(self, force: bool = False) -> None:
        if self._closing:
            return
        if not force and self.settings.data.get("close_to_tray", True) and self._tray_active():
            self._hide_to_tray()
            return
        active = [t for t in self.manager.list_dicts()
                  if t.get("status") in (PENDING, DOWNLOADING)]
        if active:
            ok = messagebox.askyesno(
                "退出",
                "还有 %d 个任务正在下载。\n退出会中止这些任务，控制文件已保存，下次可重新下载续传。\n\n确定退出？"
                % len(active), parent=self)
            if not ok:
                return
        self._closing = True
        try:
            self.settings.data["window_geometry"] = self.geometry()
            self.settings.save()
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
        for job in (self._refresh_job, self._queue_job):
            if job:
                try:
                    self.after_cancel(job)
                except Exception as exc:
                    _dl_logger.debug("ignored: %s", exc)
        self.status_var.set("正在停止下载任务…")
        self._shutdown_done.clear()
        threading.Thread(target=self._shutdown_worker, daemon=True).start()
        self.after(60, self._poll_shutdown)

    def _shutdown_worker(self) -> None:
        try:
            for task in self.manager.list_dicts():
                if task.get("status") in (PENDING, DOWNLOADING, PAUSED):
                    try:
                        self.manager.cancel(str(task["id"]))
                    except Exception as exc:
                        _dl_logger.debug("ignored: %s", exc)
        finally:
            self._shutdown_done.set()

    def _poll_shutdown(self) -> None:
        if self._shutdown_done.is_set():
            try:
                self.destroy()
            except tk.TclError as exc:
                _dl_logger.debug("ignored: %s", exc)
            return
        self.after(80, self._poll_shutdown)


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def _enable_dpi_awareness(root: Optional[tk.Tk] = None) -> None:
    """Windows 高分屏下避免界面发虚；同时按真实 DPI 校正 tk scaling。"""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
        if root is not None:
            try:
                dpi = ctypes.windll.user32.GetDpiForSystem()
            except Exception:
                dpi = 96
            if dpi and dpi > 0:
                root.tk.call("tk", "scaling", dpi / 72.0)
    except Exception as exc:
        _dl_logger.debug("ignored: %s", exc)


def _notify_running_instance(host: str, port: int, token: str,
                             links: List[str], show_ui: bool) -> bool:
    """检查已有实例的 HTTP 控制面；若存活则转交任务并按需唤起窗口。"""
    import urllib.request
    base = f"http://{host}:{port}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    headers: Dict[str, str] = {}
    if token:
        headers["X-API-Token"] = token
    try:
        req = urllib.request.Request(base + "/health", headers=headers, method="GET")
        with opener.open(req, timeout=0.6) as resp:
            info = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(info, dict) or info.get("engine") != "via54dl":
            return False
    except Exception:
        return False

    for link in links:
        try:
            body = json.dumps({"url": link}).encode("utf-8")
            post_headers = dict(headers)
            post_headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + "/v1/downloads", data=body,
                                         headers=post_headers, method="POST")
            with opener.open(req, timeout=1.5):
                pass
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)

    if show_ui:
        try:
            body = json.dumps({"action": "show"}).encode("utf-8")
            post_headers = dict(headers)
            post_headers["Content-Type"] = "application/json"
            req = urllib.request.Request(base + "/v1/ui/show", data=body,
                                         headers=post_headers, method="POST")
            with opener.open(req, timeout=1.5):
                pass
        except Exception as exc:
            _dl_logger.debug("ignored: %s", exc)
    return True


def main(argv: Optional[List[str]] = None, default_dir: Optional[str] = None) -> int:
    """启动桌面窗口；``argv`` 中的链接会预填到新建下载对话框。"""
    if tk is None:
        print("未找到 tkinter，无法启动桌面界面（%s）。\n"
              "Debian/Ubuntu 可执行 sudo apt install python3-tk 后重试；\n"
              "也可以直接用命令行：via54dl download <链接>" % (TK_IMPORT_ERROR,),
              file=sys.stderr)
        return 2
    argv = list(argv or [])
    flags: Set[str] = set()
    links: List[str] = []
    for item in argv:
        if item.startswith("-"):
            flags.add(item.lower())
            continue
        if os.path.isfile(item):
            links.append(os.path.abspath(item))
        else:
            links.extend(extract_links(item))
    settings = GuiSettings().load()
    if default_dir:
        directory = os.path.abspath(os.path.expanduser(str(default_dir)))
        try:
            os.makedirs(directory, exist_ok=True)
            settings.data["download_dir"] = directory
            settings.save()
        except OSError as exc:
            _dl_logger.debug("ignored: %s", exc)
    start_hidden = (
        "--background" in flags
        or "--minimized" in flags
        or (bool(settings.data.get("start_minimized", False)) and not links and "--show" not in flags)
    )
    if settings.data.get("api_enabled", True) and os.environ.get("VIA54_DISABLE_TRAY") != "1":
        already = _notify_running_instance(
            str(settings.data.get("api_host") or config.API_HOST),
            int(settings.data.get("api_port") or config.API_PORT),
            str(settings.data.get("api_token") or ""),
            links,
            show_ui=not start_hidden,
        )
        if already:
            return 0
    app = DownloadApp(settings, initial_links=links or None, start_hidden=start_hidden)
    _enable_dpi_awareness(app)
    try:
        app.mainloop()
    except KeyboardInterrupt as exc:
        _dl_logger.debug("ignored: %s", exc)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
