# Changelog

本项目的所有重要变更记录在此文件中。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [0.1.1] - 2026-12-31

### Added

- 新增 `ota shell` 子命令与免安装版双击交互体验：Windows 免安装版不带参数双击运行（或在真实终端中不带参数运行 `OtaAtlas.exe`）时，自动打开一个已注入 `ota` 命令的持久 PowerShell 交互窗口，直接输入 `ota <子命令>` 即可使用；用户输入 `exit` 或手动关闭窗口前不会自动退出，退出后交互终端临时文件由系统自动清理。
- 单文件版交互会话内的 `ota` 命令复用本次会话已解压到临时目录的运行库，无需每条命令重复解压；带参数调用（如 `OtaAtlas.exe doctor --json`）与非交互管道调用的行为保持为常规 CLI 输出。
- 新增链接一键复制与剪贴板免粘贴工作流，解决 `--list-versions` 长链接在终端折行后复制触发 PowerShell 多行粘贴警告、链接断成多行的问题：
  - `ota download -d "机型" --list-versions --copy <序号>`：将表格「序号」列对应版本的完整官方链接直接写入系统剪贴板后退出（支持 `-n 0` 的全部列出项），JSON 模式附带 `copied_index`、`copied_version` 与 `copied_url`。
  - `ota download -d "机型" --list-versions --pick`：交互式连续复制模式，版本列表只拉取一次；输入序号回车复制该条、直接回车复制推荐版本、输入 `q` 退出，循环内复制失败仅提示不中断。
  - `ota resolve` 新增 `-c` / `--clipboard`（从剪贴板读取链接，位置参数 `link` 改为与 `-c` 二选一）与 `--copy`（解析成功后将 CDN 直链写回剪贴板，JSON 模式附带 `clipboard_copied: true`）；未加 `--copy` 时也会打印完整软折行直链。
  - `ota download` 新增 `-c` / `--clipboard`（从剪贴板读取链接作为下载或 `--probe` 目标，与位置参数、`--device`、`--package-id`、`--list-versions` 互斥）。
  - 新增跨平台剪贴板支持模块：Windows 使用原生 Win32 `CF_UNICODETEXT` 接口（毫秒级读写，内容不含任何换行符，进程退出后剪贴板仍由系统保留）；Linux/macOS 自动尝试 `pbcopy/pbpaste`、`wl-copy/wl-paste`、`xclip`、`xsel`，不可用时报 `clipboard_error`（退出码 1）并给出替代提示。

### Changed

- 交互会话（Windows 免安装版双击或执行 `ota shell`）启动后自动显示一次完整帮助；会话内直接输入 `ota` 并回车也可随时输出帮助信息（退出码 0，与 `ota --help` 一致），欢迎提示与 README 已同步补充该用法说明。
- `--list-versions` 默认链接预览与 `ota resolve` 非 JSON 直链输出改为视觉软折行（`soft_wrap=True`），不再因终端宽度限制向输出流插入硬换行符；屏幕预览下方补充免粘贴用法提示。
- `ota resolve`、`ota download` 位置链接、`--list-versions --copy` 链路及远程打开 payload 统一接入粘贴内容规范化：自动拼接被终端硬折行成多行的 URL、剥离外层引号与表格竖线边框、从混合命令文本中提取首个合法官方链接，并在非 JSON 模式给出整理提示；域名白名单校验规则不变。
- 补充发行变更记录归档：将 `v0.1.0` 已包含的 `-v/--version` 必填标注与 `OTA_ATLAS_HOME` 机型目录解耦修复归入 `[0.1.0]` 章节。

### Fixed

- 修复英文等非 GBK 语言区域 Windows（ANSI 代码页为 `cp1252` 等）下，管道或重定向环境执行 `ota --help`、非 JSON 表格输出因中文无法用 `cp1252` 编码而抛出 `UnicodeEncodeError` 崩溃的问题：CLI 入口统一将未显式指定 `PYTHONIOENCODING` 的非 TTY 标准流设为 UTF-8（显式指定的编码保留但强制 `errors="replace"` 防崩），交互会话脚本同步设置 `PYTHONIOENCODING=utf-8` 与 PowerShell UTF-8 解码保持一致。

## [0.1.0] - 2026-12-30

### Added

- 首次公开发布。
- 多品牌官方公开稳定版 OTA 查询（`query` / `search`），支持 OPPO、一加、realme 与小米、Redmi，支持多地区区域参数与区域后缀自动处理。
- 内置 1,245 条公开机型目录记录与离线幂等构建脚本，支持通过 `ota devices` 离线检索。
- `downloadCheck` 动态链接解析（`resolve`）与官方 CDN 直链处理，支持链接过期后自动重新解析。
- 多段并发下载、断点续传、镜像自动切换与 MD5 / SHA256 校验（`download` / `verify`），支持友好文件命名与回退机制。
- 基于 HTTP Range 的远程元数据补全、payload 分区表查看与按需分区抽取（`parts` / `extract`）。
- 本地 SQLite 缓存与查询历史、URL 签名参数脱敏日志、`doctor` 环境诊断与 JSON 输出契约。
- 跨平台持续集成工作流（Ubuntu / Windows × Python 3.11 / 3.12）与离线单元测试套件。

### Changed

- 将 `ota query` / `ota search` 的 `-v/--version` 参数标记为命令行必填选项（帮助信息中显示 `[required]`），与 `--brand`、`--model` 行为保持一致；遗漏时在参数解析阶段按用法错误（退出码 2）明确提示。
- PyInstaller 免安装版支持便携路径解析（运行数据默认落在 exe 所在目录、不可写时回退 `%LOCALAPPDATA%/OtaAtlas`，只读机型数据从内置资源目录加载），并提供 `OtaAtlas-x.y.z-windows-x64.exe` 单文件版与 `.zip` 目录压缩包版构建脚本。

### Fixed

- 修复设置 `OTA_ATLAS_HOME` 指向未包含 `data/` 的目录时，内置机型目录（`data/catalog`）与小米设备清单（`data/xiaomi_devices.json`）被错误解析到空运行目录，导致 `ota devices` 返回空列表、小米机型映射缺失及下载友好命名退化为原始哈希文件名的问题。只读机型数据现在与可写运行根目录解耦，同时保留在 `OTA_ATLAS_HOME` 下显式部署非空 `data/` 作为覆盖数据源的优先级。
- 收紧机型目录完整性测试断言（按磁盘 JSON 条目总数精确核对），自动隔离外部环境传入的 `OTA_ATLAS_HOME`，并补充空运行根与显式数据覆盖优先级的离线回归测试。
- 修复非 TTY 管道/重定向环境下 `--json` 在中文 Windows 按 GBK 输出导致标准 JSON 解析失败的问题（非 TTY 统一输出 UTF-8 字节）。
- 修复 Windows 目录 ACL 拒绝写入时权限探针在 `tempfile` 内部反复重试导致启动卡死的问题（改为单次直接 `os.open` 探针，失败立即回退到可写用户目录）。
