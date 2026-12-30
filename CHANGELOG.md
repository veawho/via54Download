# 变更日志

本项目遵循语义化版本。日期为发布日。

## 2.4.7 — 2026-12-31

### 修复（打包元数据）

- 2.4.6 上传时 `long_description` 未写入 PyPI 元数据，PyPI 项目描述为空。MCP Registry 发布
  `io.github.veawho/via54download@2.4.6` 时依赖包描述中的 `mcp-name` 声明做 PyPI 所有权校验，
  因描述为空而校验失败（`registry validation failed for package 0`）。2.4.7 改用标准构建与
  上传链路，README 随包进入 `description`，声明可见。
- 浏览器扩展 `browser-extension/manifest.json` 版本随主包同步至 2.4.7。

## 2.4.6 — 2026-12-30

### 修复（任务状态机与浏览器接管）

- `pause_download` 对已结束任务回假成功：引擎的 `pause()` 返回的是「当前状态字符串」而非
  布尔值，`TaskManager.pause()` 把 `"completed"` / `"error"` / `"canceled"` 这类非空串当成了
  `True`，于是早已完成的任务也会收到「已暂停。」并广播一条假的 `paused` 事件。改为只有真正
  进入 `PAUSED` 才返回成功，其余情况如实回失败并带上当前状态。

- `resume_download` 在失败任务上假成功：`TaskManager.resume()` 放行 `ERROR` 后直接 `_launch()`，
  而 `DownloadTask.start()` 与 `BittorrentTask.start()` 只接受 `PENDING` / `PAUSED`，`ERROR` 态
  静默 `return`，任务一动不动却回「已恢复。」。现在：

  - 新增 `STARTABLE_STATES`（`PENDING`/`PAUSED`/`ERROR`），HTTP 与 BT 引擎的 `start()` 接受
    `ERROR`，与 HLS、eD2K 原本的行为对齐；
  - 从失败态重启时清掉上一轮的 `error`、`_fatal`、`_need_single`、`_abort`，BT/eD2K 另外
    清 `_finished`，否则 `wait()` 会立刻返回旧终态、快照里还挂着过期报错；
  - `TaskManager.resume()` 按 `STARTABLE_STATES` 判定，并在重启前等旧工作线程收尾（最多 3 秒），
    避免同一任务两条线程并发写同一个文件。

- `handoff_download` 把登录页当成品：服务端 302 到登录页后最终响应是 `200 + text/html`，引擎
  照常下载，最后把几 KB 网页写进 `.mp4` 并标记 `completed`。新增 `reject_html` 校验，落在探测
  之后、写盘之前：调用方声明要二进制资源（mime 与文件名都不指向网页）时，收到 HTML 响应直接
  判失败并说明原因，不留假成品；真的在存网页（mime 为 HTML 或 `.html`/`.htm`/`.mht`）时不拦。

### 变更（MCP 工具描述）

- `pause_download`、`resume_download`、`handoff_download` 的中英双语描述同步到新行为：去掉
  「成功文案不可信、请自行复核」这类免责表述，改为准确的状态契约与失败原因说明。

## 2.4.4 — 2026-12-17

### 修复（发布流水线）

- Windows 运行器（cp1252 代码页）下中文 `print` 触发 `UnicodeEncodeError`，免 Python 可执行
  构建步骤直接失败：新增 `scripts/_console.py` 统一把 stdout/stderr 切到 UTF-8，并在工作流
  注入 `PYTHONUTF8=1` / `PYTHONIOENCODING=utf-8`。
- `publish` 原先依赖 `binary` 矩阵全绿，任一平台失败就完全不发布：改为通用包成功即发布，
  平台二进制缺失只在日志给出 `::warning`，不再阻断 Release 生成。
- macOS 运行器 `macos-13` 已退役（报 `configuration 'macos-14-arm64-us-default' is not supported`）：
  Intel 改用 `macos-15-intel`，Apple Silicon 使用 `macos-latest`，并对平台构建加
  `continue-on-error`，单平台异常不影响整体发布。
- PyInstaller 固定为 `6.22.3`（本机验证版本），不再升级到最新，避免版本漂移导致构建行为变化。
- Linux 运行器固定 `ubuntu-22.04`（glibc 2.35），避免 `ubuntu-latest` 升版后产出的二进制造就过高的
  glibc 下限。
- `build_binary.py` 新增 `--strict`：缺 PyInstaller 或产物缺失时以非零码退出，CI 不再出现
  "步骤绿色但没有产物"。
- macOS 图标格式错误导致两个 Apple 平台构建失败（`only ('icns',) images may be used as icons`）：
  新增 `scripts/make_icns.py`（纯标准库，从 .ico 提取 PNG 封装为 .icns），仓库内置
  `via54dl/assets/via54Download.icns`，`build_binary.py` 按平台选图标（Windows .ico /
  macOS .icns / Linux .png）；同时把 assets 纳入 wheel 与 sdist，pip 安装版也带图标。
- `verify_release.py` 对单文件可执行的 `--version` 自检超时从 15s 放宽到 180s
  （可用 `VIA54DL_EXE_TIMEOUT` 覆盖）：冷启动需先解包，实测 20s 以上，原阈值会误报失败。

#### 已修

- Windows / Linux / macOS（Intel、Apple Silicon）四平台构建全部通过，GitHub Actions 自动发布链路
  恢复可用；此前的 `v2.4.3` 资产是本地构建后手工上传的。

## 2.4.3 — 2026-12-17

### 变更

- 浏览器扩展品牌命名统一：`manifest.json`、`options.html` 中的旧标识 `via54dl` 全部改为
  `via54Download`，扩展名称、说明与选项页标题、H1 保持一致，不再出现两套叫法。
- 版本号在 `manifest.json`、`pyproject.toml`、`via54dl/__init__.py`、`API_VERSION` 四处同步递增。

### 注意

- 已安装扩展的用户需要在 `edge://extensions` 对该扩展点一次「重新加载」，
  Edge 的 `Preferences` 会缓存旧 manifest 名称，重载后才显示新品牌名。

## 2.4.2 — 2026-12-05

### 新增

- 任务菜单新增「全部暂停」「全部继续」，支持批量控制正在下载与排队中的任务。
- 探测阶段加入退避重试：主源瞬时拒绝连接/返回可重试错误时不再直接把任务判为失败，
  而是按指数退避重试（最多 `max(4, MAX_RETRIES)` 次），期间的失败原因写进任务信息。

### 修复

- 取消并删除文件时，若下载线程尚未退出（Windows 句柄未释放），`cancel()` 会继续等待线程收尾
  后再重试删除，直到产物真正消失，避免「取消后文件残留」。
- `remove_with_retry` 的默认重试窗口从 25×80ms 放宽到 40×100ms，高负载下更不容易误判失败。
- BT 上传统计在数据发出后立即累加，限速等待不再阻塞计数，避免快照出现
  「对端已收到 PIECE 但 served_requests 仍为 0」的短暂不一致。
- `_remove_output()` 现在返回是否清理干净，供取消流程判断是否需要二次清理。

### 测试

- 全量测试 115 项通过（`OK (skipped=7)`）；桌面窗口级测试 14 项通过
  （`$env:VIA54_RUN_GUI_TESTS="1"; python -m unittest tests.test_gui`）。

## 2.4.1 — 2026-12-05

### 新增：真正的桌面程序

- 新增 `via54dl/gui.py`：基于标准库 Tkinter 的桌面下载器窗口，零第三方依赖。
  - 任务表格：文件名、大小、进度条、速度、剩余时间、连接数、协议、状态；行内实时刷新。
  - 工具栏：新建下载、粘贴链接、暂停、继续、移除、重新下载、删除文件、打开文件、打开目录、清空已完成、设置。
  - 右键菜单与快捷键，可复制链接、定位文件、重试失败任务。
  - 新建下载对话框：多链接批量粘贴（自动识别 http/https/ftp/magnet/ed2k/.torrent/.metalink）、保存目录、自定义文件名、连接数、限速、代理。
  - 设置对话框：默认下载目录、连接数、并发任务上限、全局限速、代理、剪贴板链接监听、完成提示、窗口尺寸记忆。
  - 下载历史（`history.json`）与配置（`gui.json`）持久化到用户配置目录。
  - 状态栏显示任务总数、活跃数、总速度、连接数。
- 不带子命令启动即进入图形界面：`via54dl`、`python -m via54dl`；
  也可显式 `via54dl gui -d D:\Downloads "链接"` 启动并把链接预填进新建下载框。
- 新增 `via54dl-gui` 命令行入口（`[project.gui-scripts]`），安装 wheel 后可直接调起窗口。

### 新增：桌面产物打包

- `scripts/gui_entry.py`：`--windowed` 打包入口，无控制台黑框；异常写入
  `%LOCALAPPDATA%\via54dl\gui-error.log` 并弹框提示，避免"双击没反应"。
- `scripts/build_binary.py --gui / --all`：构建桌面程序（`via54dl-gui-*`）与命令行程序（`via54dl-*`）。
- `scripts/build_release.py --binary [cli|gui|all]`：发布构建默认同时产出两类可执行。
- `scripts/install.ps1`：安装桌面程序为 `via54Download.exe`，自动创建开始菜单与桌面快捷方式；
  `-NoShortcuts` 跳过，`-AddToPath` 登记 `via54dl` 命令。
- `scripts/install.sh`：Linux/macOS 同时安装 `via54dl` 与 `via54download`。
- CI：`release.yml` 各平台构建桌面 GUI + 命令行两类产物并随 Release 发布。

### 修复

- 运行期可调整并发上限：`TaskManager` 用 `_ConcurrencyGate` 取代固定 `Semaphore`，新增
  `set_max_concurrent()`，设置对话框改并发即时生效。
- 取消/删除后输出文件被重建的竞态：
  - `DownloadTask.cancel()` 保留 `_delete_on_cancel` 标记，`_run_guarded` 兜底再删一次；
  - 新增 `_open_writer()` 在锁内判定取消状态，避免"检查未取消→打开文件"空隙；
  - BT 任务同样在 `_run_guarded` 收尾与初始化关键点检查取消标记。
- 单源任务遇瞬时网络错误被误判为任务失败：`OSError` 改为可重试（仅标记源短暂不可用），
  不再把唯一源永久移出源池。
- `_fetch_span()` 在写入句柄被关闭后仍访问 `self._writer` 导致 `AttributeError`：改用局部引用并提前返回。

### 测试

- 新增 `tests/test_gui.py`：界面构造、链接解析、设置读写、历史存储、真实 HTTP 下载落盘、
  暂停/继续、移除、对话框校验等 14 项；窗口级用例由 `VIA54_RUN_GUI_TESTS=1` 开启，
  默认跳过以免影响无人值守测试。弹窗在测试中被打桩，不会阻塞进程。
- 全量测试 115 项通过（连续多轮）。

## 2.4.0 — 2026-12-05

- 跨平台打包与分发：wheel、sdist、zipapp、平台单文件可执行，GitHub Actions 三平台矩阵发布。
- 版本号在 `pyproject.toml`、`via54dl/__init__.py`、`api_server.API_VERSION`、
  `browser-extension/manifest.json` 之间保持一致，`verify_release.py` 自检。

## 2.3.0

- 补齐 eD2K 协议：链接解析、服务器取源、块级下载、MD4 分块校验、断点续传、多源。
