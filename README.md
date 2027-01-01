# OtaAtlas

[![CI](https://github.com/kkbbgg/OtaAtlas/actions/workflows/ci.yml/badge.svg)](https://github.com/kkbbgg/OtaAtlas/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

OtaAtlas 是一个多品牌 Android **官方 OTA 全量包查询、链接解析、下载校验与分区镜像提取**工具，同时提供命令行程序（`ota`）与 Python 包（`ota_atlas`）。

- **支持品牌**：OPPO、一加（OnePlus）、realme（欧加系）以及小米（Xiaomi，含 Redmi 机型）。
- **按机型名直达**：只知道手机名称或型号代码时，通过 `--device` 即可自动定位最新全量包，支持模糊匹配与标准机型二次确认。
- **远程按需提取**：提取 `boot.img`、`init_boot.img` 等分区时，通过 HTTP Range 仅拉取所需数据块，无需下载数 GB 的完整包。
- **合规边界**：仅访问厂商公开 OTA 接口与官方 CDN，仅支持公开稳定版全量包；不包含账号登录、风控绕过或真实设备标识伪造功能。

## 快速上手与安装

环境要求 **Python >= 3.11**。克隆仓库后按你的操作系统创建虚拟环境并安装：

```powershell
# Windows（PowerShell）
git clone https://github.com/kkbbgg/OtaAtlas.git
cd OtaAtlas
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -e .
```

```bash
# macOS / Linux
git clone https://github.com/kkbbgg/OtaAtlas.git
cd OtaAtlas
python3 -m venv .venv
.venv/bin/python -m pip install -e .
```

安装完成后命令行入口为 `ota`（与 `python -m ota_atlas` 等价；未激活虚拟环境时也可使用 `.venv/Scripts/python -m ota_atlas` 或 `.venv/bin/python -m ota_atlas`）。如需参与开发或运行测试，追加安装开发依赖：`pip install -e ".[dev]"`（或 `pip install -r requirements-dev.txt`）。

**默认配置开箱即用**，不需要创建任何配置文件即可运行。执行 `ota doctor` 可查看当前运行模式（虚拟环境或免安装内置运行时）、内置机型目录与官方快照完整性、缓存环境变量、运行与配置目录及适配器状态（严格只读检查，不修改本地数据库与日志）。

### Windows 免安装版下载与使用

Windows 10 / 11（x64）用户如果不想安装 Python，可以直接从 [Releases 页面](https://github.com/kkbbgg/OtaAtlas/releases/latest) 下载免安装版本。两种发行形态功能完全一致，都支持「双击进入交互终端」和「带参数直接运行」两种用法：

| 形态 | 文件名 | 体积 | 适用场景与特点 |
|---|---|---|---|
| 单文件版 | `OtaAtlas-0.1.2-windows-x64.exe` | 约 21.4 MiB | 单文件即拷即用，适合 U 盘携带或临时使用；双击进入交互窗口时只解压一次并持续复用运行库，窗口关闭后自动清理临时文件 |
| 目录压缩包版 | `OtaAtlas-0.1.2-windows-x64.zip` | 约 21.3 MiB | 运行文件常驻本地、无需向系统临时目录解压，适合放在固定文件夹长期使用；**必须完整解压整个压缩包**，保持 `OtaAtlas.exe` 与 `_internal/` 目录在一起，不能单独把 exe 拖出来运行 |

#### 用法一：双击进入交互终端（推荐）

直接双击 `OtaAtlas.exe`（不带任何参数），会自动打开一个 PowerShell 交互窗口并停在 exe 所在目录，**进入后会自动显示一次完整的帮助信息**。窗口内已经配置好了 `ota` 命令，**像使用虚拟环境一样直接输入 `ota <子命令>` 即可，不需要再写 `OtaAtlas.exe`**：

```powershell
# 1. 查看运行环境、数据目录与适配器状态
ota doctor

# 2. 离线搜索机型目录
ota devices --search "一加Ace3Pro"

# 3. 只读列出收录的版本与官方链接（不下载 ROM）
ota download --device "ace3pro" --list-versions -n 0

# 3b. 交互式连续复制版本链接（输入序号回车即复制到剪贴板，q 退出）
ota download --device "ace5pro" --list-versions --pick

# 3c. 把剪贴板里刚复制的官方链接直接用于探测或解析（无需粘贴，不怕折行）
ota download -c --probe
ota resolve -c --copy

# 4. 远程提取最新包中的 boot.img（仅下载所需数据块，不下整包）
ota extract --device "一加 Ace 3 Pro" -p boot
```

- **查看帮助（help）**：除了进入窗口时自动显示的那次帮助外，在窗口里随时**直接输入 `ota` 再按回车**，就会立即输出完整的帮助信息（全部命令列表与参数说明，效果同 `ota --help`，正常退出不报错）。不需要输入 `help` 或记 `--help` 参数。
- **窗口生命周期**：提示符显示为 `[OtaAtlas] PS <当前目录>>`。只要你不输入 `exit` 也不手动关闭窗口，它就会一直开着，不会跑完一条命令就闪退；输入 `exit` 或点击窗口右上角关闭按钮结束会话时，本次使用的临时解压目录会被自动清理（若遇强制结束进程等异常退出导致临时文件残留，可用系统磁盘清理或手动删除 `%TEMP%` 下的 `_MEI*` 目录）。
- **单文件版会话内提速**：单文件版双击进入交互窗口时只把运行库解压到系统临时目录一次，之后窗口里的每条 `ota` 命令都直接复用这份已解压的运行库，不再重复解压（本机实测会话内连续执行 `doctor` 平均约 1.0 秒/条，而每次单独启动一次单文件版需重新自解压、约 2 秒左右）。下载的分区镜像、日志与数据库保存在下面的持久数据目录里，**不会**随临时目录一起被清理。
- **会话环境说明**：
  - 交互会话使用 Windows 自带的 `powershell.exe`，以 `-NoProfile` 启动（不加载个人 PowerShell 配置文件，保证启动快且行为一致），并将管道输出编码设为 UTF-8（在会话里执行 `ota doctor --json | ConvertFrom-Json` 也能正确解析中文）。
  - 不修改系统 PowerShell 执行策略；交互窗口里的 `ota` 只是指向当前这个 exe 的 PowerShell 函数，退出窗口后不会在你电脑上残留全局配置。
  - 在交互窗口里输入不带参数的 `ota`（回车）即可直接查看完整帮助；输入不带参数的 `OtaAtlas.exe` 同理只打印帮助信息并退出，不会层层嵌套打开新窗口。
  - 请在交互窗口内**前台**运行 `ota` 命令（下载中可按 Ctrl+C 中断当前命令回到提示符，窗口不会关闭）。不要在交互窗口里用 `Start-Process` 或后台 Job 把 `ota` 挂到脱离窗口的后台后立刻关窗，否则外层会话退出回收临时目录会影响还在运行的后台进程；如确需启动脱离窗口继续运行的独立实例，可在启动它之前设置 `$env:PYINSTALLER_RESET_ENVIRONMENT=1`（仅对这一次启动生效）。

#### 用法二：在已有 PowerShell 或 CMD 中带参数运行

如果你不想进入交互会话，也可以在 PowerShell / CMD 里直接带参数调用（后续章节中的所有 `ota` 命令均可替换为 `OtaAtlas.exe`）：

```powershell
# 单次执行指定命令后自动结束
.\OtaAtlas.exe doctor
.\OtaAtlas.exe devices --search "一加Ace3Pro"
```

如果你已经打开了一个 PowerShell 窗口，希望直接在这个窗口里敲 `ota`（而不是另开新窗口），可以运行：

```powershell
# 在当前 PowerShell 窗口内进入带 ota 命令的子会话，输入 exit 即回到原来的提示符
# （进入后会自动打印一次完整帮助；会话内直接输入 ota 回车也可随时再次查看帮助）
.\OtaAtlas.exe shell

# 也可以指定初始工作目录
.\OtaAtlas.exe shell --cwd "D:\ROMs"
```

`ota shell` 对通过 pip 源码安装的 `ota` 命令同样可用。交互会话仅在 Windows 上提供；在脚本或管道等非交互环境里执行 `OtaAtlas.exe shell` 会直接报错退出，不会挂起等待输入。

- **默认数据落盘位置**：所有运行数据默认生成在 **`OtaAtlas.exe` 所在目录**（而不是当前终端路径）：
  - `downloads/`：整包下载保存目录；
  - `extracted/`：分区镜像默认输出目录；
  - `var/`：本地 SQLite 缓存与历史库（写盘前自动脱敏）；
  - `logs/`：本地运行日志；
  - `config/config.toml`：可选自定义配置文件（不存在时自动使用默认配置）。
  - 若 `OtaAtlas.exe` 所在目录没有写入权限（例如放在受系统保护的目录中），会自动回退到 `%LOCALAPPDATA%\OtaAtlas`；也可以通过环境变量 `OTA_ATLAS_HOME` 指定任意目录。
  - 在交互窗口里执行 `cd` 后，默认的 `downloads/`、`extracted/` 等目录仍按上述数据根目录生成；但如果你手动给 `-o` 传相对路径或给本地 zip 传相对路径，这些相对路径会按窗口当前 `cd` 的目录解析（可用 `pwd` 查看当前位置，用 `ota config` 查看默认数据目录）。
- **卸载与彻底清理**：免安装版为纯绿色软件，不写注册表。不再需要时，直接删除整个软件文件夹（包含解压出的 `_internal/` 以及生成的 `downloads/`、`extracted/`、`var/`、`logs/`）即可；如果曾因目录不可写触发过回退，再一并删除 `%LOCALAPPDATA%\OtaAtlas`。若下载的 ROM 放在了自定义目录，请单独清理对应的大体积文件。
- **SmartScreen 提示与哈希校验**：本软件未购买商业代码签名证书，首次运行若弹出「Windows 已保护你的电脑」，点击「更多信息」→「仍要运行」即可。建议下载后对照 Release 页面的 `SHA256SUMS.txt` 核验文件完整性：

  ```powershell
  Get-FileHash .\OtaAtlas-0.1.2-windows-x64.exe -Algorithm SHA256
  Get-FileHash .\OtaAtlas-0.1.2-windows-x64.zip -Algorithm SHA256
  ```

- **交互确认与脚本调用**：在交互式终端里使用 `--device` 模糊匹配机型时，程序会列出候选并等待你确认；在批处理脚本或非交互环境中，确认首选候选后请加 `--yes`（只读的 `--list-versions` 始终免确认）。

### 30 秒跑通

下面 4 条命令覆盖了最常见的使用方式（未激活虚拟环境时可将 `ota` 换成 `python -m ota_atlas`）：

```bash
# 1. 离线查机型目录，确认标准名称与型号代码（不联网）
ota devices --search "一加Ace3Pro"

# 2. 只读列出该机收录的历史与最新版本链接（只读，绝不下载 ROM）
ota download --device "ace3pro" --list-versions -n 0 --save-links versions.txt

# 3. 不下载整包，直接远程提取最新全量包中的 boot.img
ota extract --device "一加 Ace 3 Pro" -p boot -o ./extracted

# 4. 下载最新官方全量包整包（支持断点续传与哈希校验）
ota download --device "一加 Ace 3 Pro"
```

**目录导航**

- [快速上手与安装](#快速上手与安装)
- [Windows 免安装版下载与使用](#windows-免安装版下载与使用)
- [命令总纲（先看大纲速查）](#命令总纲)
- [常用组合场景（6 条端到端流水线）](#常用组合场景)
- [命令详细手册（参数与边界详解）](#命令详细手册)
- [配置与运行数据](#配置与运行数据)
- [开发与数据维护](#开发与数据维护)
- [隐私与安全设计](#隐私与安全设计)
- [合规与免责声明](#合规与免责声明)
- [许可证与第三方数据致谢](#许可证与第三方数据致谢)

## 命令总纲

先在这一节浏览全局命令地图和通用规则，再按场景或单命令查阅后续章节。

### 命令一览表

下表中的命令名均可点击，直接跳转到对应章节的详细参数表。

| 分类 | 命令 / 入口 | 一句话作用 | 最简示例 |
|---|---|---|---|
| 找机型与找包 | [`ota devices`](#ota-devices-离线机型目录) | 离线搜索内置机型目录（代号、型号、中英文别名） | `ota devices -s "Ace 3 Pro"` |
| 找机型与找包 | [`--device` 参数](#机型名参数-device-使用详解) | 在 `download` / `parts` / `extract` 中按模糊机型名定位最新包 | `ota extract -d "红米K90" -p boot` |
| 找机型与找包 | [`--list-versions` 参数](#ota-download-整包下载与版本列表) | 只读列出机型收录版本与官方链接（索引与快照均为空时自动直查官方接口兜底） | `ota download -d "ace3pro" --list-versions` |
| 找机型与找包 | [`ota query`](#ota-query-查询升级全量包) | 给定品牌、型号与当前内部版本串，查询下一跳官方推送的全量包 | `ota query -b xiaomi -m houji -v OS2.0.5.0.VNCCNXM` |
| 解析与下载 | [`ota resolve`](#ota-resolve-解析链接) | 将 `downloadCheck` 动态链接解析为 CDN 直链并读取有效期（不下载） | `ota resolve "<链接>"` |
| 解析与下载 | [`ota download`](#ota-download-整包下载与版本列表) | 多段并发下载整包、断点续传、按需哈希校验与镜像切换 | `ota download "<链接>" -o ./downloads` |
| 解析与下载 | [`ota verify`](#ota-verify-校验文件哈希) | 计算本地文件 MD5 / SHA256 并与期望值比对 | `ota verify ./a.zip --sha256 "<SHA256>"` |
| 分区操作 | [`ota parts`](#ota-parts-查看分区列表) | 列出包内 payload 分区的大小、哈希与是否可抽取 | `ota parts "<链接>"` |
| 分区操作 | [`ota extract`](#ota-extract-提取分区镜像) | 从远程链接或本地 zip 中按需提取指定分区镜像 | `ota extract "<链接>" -p boot,init_boot` |
| 本地状态 | [`其他辅助命令`](#其他辅助命令) | `brands` / `doctor` / `cache` / `history` / `config` | `ota history -n 10` |
| 交互终端 | [`ota shell`](#其他辅助命令) | 在已有 PowerShell 窗口内进入带 `ota` 命令的交互会话，`exit` 返回原终端 | `ota shell` |

### 通用参数与规则

- **包来源互斥规则**：`download`、`parts`、`extract` 的数据来源支持以下几种方式，每次只传其中一种：
  1. 位置参数（`target` 或 `source`）：官方 `downloadCheck` 链接、官方 CDN `.zip` 直链，或 `parts`/`extract` 支持的本地 `.zip` 文件路径；
  2. `--device` / `-d`：机型名称、型号代码或代号（走自动定位流程）；
  3. `--package-id`：最近一次 `ota query` 返回结果中的 `package id`（免去复制长链接）；
  4. `--clipboard` / `-c`（仅 `download`）：直接读取系统剪贴板中的链接作为目标，与以上三种来源及 `--list-versions` 互斥。`resolve` 同样支持 `-c` 或位置参数 `link` 二选一。
- **`--json`**：输出结构化 JSON，便于脚本与第三方界面集成（JSON 字段契约详见 `docs/client-contract.md`）。传入 `--json` 后命令不会进入交互式提问。
- **`--region` / `--brand` 的地区与品牌过滤**：
  - `--region` 均支持短参数 `-r`；在 `--device` 定位类命令（`download` / `parts` / `extract`）中，未指定 `--region` 时**默认国行优先，若该机型未收录国行目录条目则自动采用目录标注的地区**（如 `global`），品牌过滤均为 `--brand` / `-b`。
  - `--brand` 仅支持 `oppo` / `oneplus` / `realme` / `xiaomi` / `redmi`（不区分大小写）；传入其它品牌名，或传入与精确机型所属品牌明显冲突的 `--brand`（如给一加型号 `PJX110` 指定 `--brand redmi`），会直接报错提示而不会强行改标查询。
  - 地区常用值：小米支持 `cn`、`global`、`eea`、`in` 等；欧加支持 `cn`、`cn_cmcc`、`in`、`global`（`gl`）等（海外通道可用性随机型而异）。
- **布尔开关直接写参数名**：`--json`、`--probe`、`--yes`、`--all`、`--force`、`--original-name`、`--refresh`、`--no-index` 等均为纯开关，直接写上即生效，**不要在后面追加 `true` 或 `false`**。
- **退出码约定**：

| 退出码 | 含义 |
|---|---|
| `0` | 执行成功 |
| `1` | 运行期失败（网络/接口错误、校验失败）或用户取消、非交互环境需要二次确认 |
| `2` | 命令行参数错误（缺少必填项、参数互斥冲突、`--limit` 为负数等） |

### 命令选型速查

| 你的需求 | 推荐入口 |
|---|---|
| 只知道手机叫什么（如“一加 Ace 3 Pro”），想下最新包或提取最新镜像 | `ota download/extract/parts --device "机型名"` |
| 想知道某机型收录过哪些版本，并拿到官方链接去下历史旧包 | 连续挑选复制：`ota download -d "机型名" --list-versions --pick`；指定单条：`--list-versions --copy 序号`；导出留档：`-n 0 --save-links` |
| 手上已经有官方 `downloadCheck` 链接或 CDN 直链 | 直接 `ota download "<链接>"` 或 `ota extract "<链接>" -p ...` |
| 剪贴板里已经有官方链接（或从网页复制的链接带了换行） | `ota download -c --probe`（探测）/ `ota download -c`（下载）/ `ota resolve -c --copy`（解析并复制直链） |
| 手机已有一个明确的系统内部版本串，想知道下一跳推送什么包或查海外通道 | `ota query --brand ... --model ... --version ...` |

## 常用组合场景

现实中的需求通常需要把几个命令串起来用。以下 6 条组合流水线覆盖了绝大多数完整工作流。

### 场景一：按机型名远程提取最新分区镜像（不下载整包）

**目标**：只想要最新版的 `boot.img` 和 `init_boot.img`（例如用于本地研究），不想下载 9 GB 的整包。

```bash
# 1. 离线搜索确认标准机型名与型号代码（可选，拿不准名字时先跑这一步）
ota devices --search "ace3pro"

# 2. 查看该机最新全量包里有哪些分区、大小与哈希（远程只读元数据）
ota parts --device "一加Ace3Pro"

# 3. 远程按需只拉取这两个分区的数据块并做 SHA256 校验
ota extract --device "一加Ace3Pro" -p boot,init_boot -o ./extracted
```

**搭配要点**：`--device` 会先定位最新官方包，再对远端 zip 发起 HTTP Range 请求，只下载目标分区对应的压缩数据块。提取出的文件位于 `./extracted/`（默认目录）下。

### 场景二：挑选历史收录版本并下载提取

**目标**：最新版不喜欢，想下某个旧版本并提取其中的分区。全程无需用鼠标框选长链接，不会触发 PowerShell「粘贴多行文本」警告。

**方法一：交互式连续挑选复制（最方便，适合逐个看版本）**

```bash
# 1. 开启连续复制模式：版本列表只联网拉取一次，随后进入输入循环
ota download --device "ace3pro" --list-versions -n 0 --pick
# 提示后输入序号回车 -> 该版本完整链接立即写入剪贴板（不带任何换行）
# 直接按回车 -> 复制推荐版本链接
# 可以接着输入另一个序号回车继续复制下一条；输入 q 回车退出循环

# 2. 退出循环（或另开一个终端窗口）后，直接用剪贴板里的链接操作，完全不用粘贴：
ota download -c --probe
ota download -c -o ./downloads --extract boot
```

**方法二：非交互指定序号一键复制（适合脚本或已知序号）**

```bash
# 复制表格里序号第 3 的版本链接到剪贴板，命令执行完即退出、不提问
ota download -d "ace3pro" --list-versions -n 0 --copy 3

# 紧接着免粘贴下载（若剪贴板里是 downloadCheck 链接会自动解析直链）
ota download -c
```

**方法三：导出文件留档（适合把全部版本链接保存发给别人或长期备份）**

```bash
# 1. 列出全部收录版本，同时导出一份干净的链接清单到 links.txt（只读操作）
ota download --device "ace3pro" --list-versions -n 0 --save-links links.txt

# 2. 用文本编辑器打开 links.txt，复制目标版本那一行链接（即使多复制了换行或说明文字也没关系，程序会自动还原）
# 3. 可选：先探测一下链接是否有效、文件多大、是否支持断点续传
ota download "<目标版本链接>" --probe

# 4. 下载该历史整包，并在下载完成后直接从本地 zip 提取 boot.img（不额外消耗网络流量）
ota download "<目标版本链接>" -o ./downloads --extract boot
```

**搭配要点**：
- `links.txt` 中 URL 独占一行、不折行，比在窄终端窗口里复制链接可靠得多；
- 如果你**只要分区、不需要保留 9 GB 整包**，第 4 步可换成 `ota extract "<目标版本链接>" -p boot -o ./extracted`，连整包都不用下。

### 场景三：使用官方链接完成探测下载与校验

**目标**：手里已有一条从官网或社区拿到的官方 `downloadCheck` 链接，想稳妥下载并校验。

```bash
# 1. （可选）先查看 CDN 直链与链接剩余有效期
ota resolve "<downloadCheck 链接>"

# 2. 探测远端大小与 Range 支持情况（不下载）
ota download "<downloadCheck 链接>" --probe

# 3. 提高并发分段数下载（应对单连接限速 CDN），可指定备用镜像
ota download "<downloadCheck 链接>" --segments 16 --mirror "<备用官方链接>" -o ./downloads

# 4. 下载完成后如有官方 MD5/SHA256，可独立复核（下载器内置校验通过后此步可选）
ota verify "./downloads/<文件名>.zip" --sha256 "<期望SHA256>"
```

**搭配要点**：
- **日常下载不必手动先跑 `resolve`**：`download` / `extract` / `parts` 内部会自动解析 `downloadCheck`，遇到 `401/403/410` 链接过期时还会自动重新解析换链。单独使用 `ota resolve` 主要用于提前查看有效期、排查链接或把直链交给外部下载器。
- 中断或限流后**重跑同一条 `ota download` 命令即可断点续传**；若并发过高导致超时，可适当调低 `--segments`。
- **单连接也能续传，且不怕“假 200”**：并行分段遇到服务端忽略 `Range`（返回 `200` 全量流）时自动回退单连接重写；单连接续传前会核对 `Content-Range` 起始偏移，若服务端实际不支持断点（返回 `200`），先清空旧文件并更新进度记录再从 0 重下，绝不会把两段数据错误拼在一起。

### 场景四：追踪指定版本升级并接力下载提取

**目标**：明确知道某台设备当前的内部版本号，想看看官方下一跳推送哪个包，并直接下载或提取。

```bash
# 1. 小米 / Redmi：传入当前版本串（如 OS2.0.5.0.VNCCNXM）
ota query -b xiaomi -m houji -r cn -v OS2.0.5.0.VNCCNXM

# 欧加系：传入 ro.build.version.ota 内部串（可通过 adb shell getprop ro.build.version.ota 获取）
ota query -b oneplus -m CPH2649 -r in -v "CPH2649_11.A.45_0450_202503211524"

# 2. 上一步完成后，结果已缓存在本地，直接通过 --package-id 接力，无需复制长链接：
ota download --package-id <package_id> -o ./downloads
# 或者只提取其中的分区：
ota parts --package-id <package_id>
ota extract --package-id <package_id> -p boot -o ./extracted
```

**搭配要点**：欧加接口返回的是“从 `-v` 当前版本升级的下一包”，适合追踪链式升级路径；若你需要跨版本的历史特定全量包，用场景二中的 `--list-versions` 或直接获取官方链接更合适。

### 场景五：校验与解包本地已下载的整包

**目标**：整包已经躺在硬盘上（无论是本工具下的还是别处拷来的），想验证完整性并解出分区。

```bash
# 1. 计算本地文件哈希并与官方值比对（不传期望值则只计算输出哈希值）
ota verify "./downloads/example.zip" --md5 "<官方MD5>"
ota verify "./downloads/example.zip" --sha256 "<官方SHA256>"

# 2. 读取本地 zip 的 payload 分区列表（纯本地读取）
ota parts "./downloads/example.zip"

# 3. 从本地 zip 提取指定分区（全程零网络消耗）
ota extract "./downloads/example.zip" -p boot,vendor_boot -o ./extracted
```

**搭配要点**：向 `parts` / `extract` 传**本地文件路径**时，工具会自动识别为本地 zip 解析，不访问网络。若目标 img 已存在且哈希不一致，加 `--force` 才会覆盖。

### 场景六：脚本自动化与非交互调用

**目标**：在 Python / PowerShell 脚本中批量调用，要求绝不卡在交互提问上。

```python
import json
import subprocess

# 非交互模式铁律：加 --json 与 --yes（确认首选机型）
# 若想先让用户/程序核对候选，第一次可不加 --yes，捕获退出码 1 并读取 details.candidates
proc = subprocess.run(
    ["ota", "download", "--device", "一加ace3pro", "--list-versions", "-n", "0", "--json"],
    capture_output=True,
    text=True,
    encoding="utf-8",
)

if proc.returncode == 0:
    data = json.loads(proc.stdout)
    for item in data["items"]:
        print(item["version"], item["url"])
else:
    # returncode == 1：运行错误或需要确认候选（见 stderr / 错误 JSON）
    # returncode == 2：参数错误
    print("调用失败：", proc.stderr or proc.stdout)
```

**搭配要点**：非 TTY 环境（管道、CI、脚本）或加 `--json` 时，模糊匹配不会挂起等待 stdin，而是返回退出码 `1` 并在 `details.candidates` 中给出候选标准机型；确认首选后加 `--yes` 重跑即可。`--list-versions` 与 `--save-links` 组合可完全绕开终端复制问题。

## 命令详细手册

### ota devices 离线机型目录

搜索项目内置的公开机型对照目录（包含型号代码如 `PJX110`、内部代号如 `houji`、中英文市场名称与别名），**全程不访问网络**。

```bash
ota devices
ota devices oneplus --search "一加" --limit 10
ota devices xiaomi --search "K90" --region cn
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `brand`（位置参数，可选） | 全部品牌 | 限定品牌：`oppo` / `oneplus` / `realme` / `xiaomi` / `redmi` |
| `--search` / `-s` | — | 按代号、英文名、中文名或别名搜索（支持空格分词） |
| `--region` / `-r` | — | 按地区过滤（目录中未标注地区的条目保留） |
| `--series` | — | 按产品系列过滤，例如 `Ace`、`Find X`、`GT` |
| `--limit` / `-n` | — | 最多显示条数 |

### 机型名参数 device 使用详解

`--device` / `-d` 适用于 `ota download`、`ota parts`、`ota extract` 三条命令，让你无需知道官方下载链接和内部版本串，只凭日常叫法就能定位全量包。

**支持的输入写法**：不区分大小写、空格、连字符、全半角，例如 `一加Ace3Pro`、`一加 ace3pro`、`1+ Ace3 Pro`、`OnePlus Ace 3 Pro`、型号代码 `PJX110` 或小米内部代号（如 `venice`）均可识别。

#### 匹配与二次确认规则

| 输入匹配情况 | 交互式终端 | 脚本 / 管道 / `--json`（未加 `--yes`） |
|---|---|---|
| **唯一精确命中**（归一化后与标准名、别名或型号代码完全一致） | 直接展示标准机型信息并继续，无需确认 | 直接采用，无需确认 |
| **非精确模糊命中** 或 **多个并列标准机型**（如国行/海外同名） | 展示候选标准机型列表，按提示 `[Y/n]` 确认首选或输入序号选择其它项（取消则退出码 1） | **不挂起读取输入**，返回退出码 `1`，并在错误信息或 JSON `details.candidates` 中列出候选标准机型 |
| 任意模糊情况 + `--yes` / `-y` | 跳过提问，自动采用首选候选 | 自动采用首选候选 |
| `--list-versions`（只读列版本） | 始终免确认，按首选机型列出并附带相近候选提示 | 同左（绝不下载文件） |

如需缩小同名候选范围，可搭配 `--brand`（如 `-b oneplus`）或 `--region`（默认国行优先，海外专属机型自动采用目录地区；显式指定 `-r` 时严格按指定地区过滤）。

#### 最新版本的多源定位顺序

当使用 `--device` 下载、查看分区或提取镜像时，工具按以下顺序定位**可验证的官方全量包**，并在结果面板中明确告诉你**最终采用的版本号、链接来源与补查结论**：

1. **实时社区索引优先**：从公开社区索引（欧加 `oplusrom`、小米 `miui-updates-tracker`）拉取收录链接，按版本号数值大小比较（而非字符串字典序）并优先匹配请求地区。索引文件与链接文件拉取依次尝试 jsDelivr CDN → GitHub Raw → GitHub Contents API（优先使用 CDN 加速源以避免部分网络下 GitHub Raw 高延迟等待），并使用操作系统根证书库进行 TLS 证书校验。
2. **回退内置官方快照并自动向官方接口补查**：当实时索引超时、不可达或未收录目标机型时，自动回退到内置快照 `data/latest_snapshot.json`（收录 298 款热门国行机型：欧加 139 款、小米/红米 159 款）及本机此前验证成功的缓存快照。随后**自动以快照基准版本向厂商官方 OTA 接口补查是否有更高版本**：
   - 补查到可验证的更高版本 → **自动改用更新版本**；
   - 未返回更高版本（或普通升级通道返回 `2004` 表示当前通道无更高更新）→ **保留快照版本，绝不降级**，并在输出面板中如实写明补查结论。
3. **快照也未收录时的直查兜底**：若快照同样未收录该机型，则以公开初始基准版本串查询厂商官方 OTA 接口尝试定位当前可推送版本。

相关控制开关：

| 开关 | 适用命令 | 作用 |
|---|---|---|
| `--no-index` | `download` / `parts` / `extract` | 跳过实时社区索引，直接使用内置/本地缓存快照与官方接口定位 |
| `--no-official-refresh` | `download` / `extract` | 快照兜底时不再向官方 OTA 接口自动补查更新版本 |
| `--brand` / `-b` | `download` / `parts` / `extract` | 候选机型品牌过滤 |
| `--region` / `-r` | `download` / `parts` / `extract` | 版本地区（未指定时国行优先、海外专属机型自动采用目录地区；指定后严格按指定地区过滤） |

内置机型对照目录可通过 `scripts/build_catalog.py` 离线幂等重建；最新包快照可通过 `scripts/build_latest_snapshot.py` 联网重新采集核验（详见 [开发与数据维护](#开发与数据维护)）。

### ota query 查询升级全量包

`ota query` 向厂商官方免登录接口查询“从指定当前内部版本升级，下一版推送哪个公开稳定版全量包”，适合追踪特定基线的升级路径、海外地区或运营商通道。

```bash
# 小米 / Redmi（--version 为当前 MIUI / HyperOS 版本串，Android 版本自动推断）
ota query --brand xiaomi --model houji --region cn --version OS2.0.5.0.VNCCNXM

# 欧加系（--version 必须为设备内部 OTA 版本串）
ota query --brand realme --model RMX3706 --region cn --version "RMX3706_11.A.36_0360_202305152136"
ota query --brand oneplus --model CPH2649 --region in --version "CPH2649_11.A.45_0450_202503211524" --json
```

| 参数 | 默认值 / 必填 | 说明 |
|---|---|---|
| `--brand` / `-b` | **必填** | `oppo` / `oneplus` / `realme` / `xiaomi` / `redmi` |
| `--model` / `-m` | **必填** | 型号代码或代号（欧加如 `PJX110`、`RMX3706`；小米如 `houji`） |
| `--version` / `-v` | **必填** | 当前设备 OTA 版本串（格式要求见下方注意事项） |
| `--region` / `-r` | `cn` | 地区：小米 `cn`/`global`/`eea`/`in` 等；欧加 `cn`/`cn_cmcc`/`in`/`global`/`sg`/`eu`（`in`、`global` 可用性较高，`sg`、`eu` 视机型与运营商而定） |
| `--branch` | `stable` | 升级分支（公开稳定版） |
| `--android` | 自动推断 | Android 大版本号（小米一般可省略；欧加可按需指定） |
| `--carrier` | — | 运营商/NV 标识（欧加 `nvCarrier` 覆盖，如 `00011011`） |
| `--refresh` | 关 | 忽略本地查询缓存强制重新请求 |
| `--no-cache` | 关 | 不读取本地查询缓存 |

**注意事项与兼容说明**：

- **欧加 `-v` 与设置页版本号不同**：欧加接口要求传**系统内部 OTA 版本串**（对应属性 `ro.build.version.ota`，格式如 `PJX110_11.A.38_0380_202409241710`），可在已连接电脑并开启 USB 调试的手机上执行 `adb shell getprop ro.build.version.ota` 获取。直接传设置界面显示的 `14.0.1.790(CN01)` 可能被服务端拒绝并返回 `responseCode=500`。
- **“下一跳”而非任意版本**：接口返回的是从 `-v` 出发的下一版升级包；跨大版本指定包请使用 `--list-versions` 或官方链接。部分手动尝鲜/特定通道包不在普通升级通道中，官方接口返回 `2004` 代表当前查询通道下无更新包。
- **同版本返回提示**：若官方接口本次仅下发与输入版本号完全相同的完整包（例如当前已处于该分支可推送的最新状态），终端与 JSON `warnings` 字段都会明确给出提示，便于区分“同版本完整包”与“跨版本升级包”。
- **欧加各区域元数据补全**：默认开启 `enrich_package_metadata` 时，小米等通道会通过 HTTP Range 读取包内 `metadata` 补全安全补丁日期与发布时间（可在配置中关闭）。
- **兼容别名**：`ota search` 保留为 `ota query` 的隐藏兼容别名（参数与行为完全一致，不在 `ota --help` 列表中显示），供已有脚本平滑过渡；新调用建议统一使用 `ota query`。

### ota resolve 解析链接

将官方 `downloadCheck` 动态链接解析为 CDN 下载直链并读取有效期，**只发探测请求，绝不下载文件内容**。链接可通过位置参数 `link` 传入，或用 `--clipboard`（`-c`）直接从剪贴板读取（两者二选一）。

```bash
# 常规解析
ota resolve "<downloadCheck 链接或官方 CDN 直链>"
ota resolve "<downloadCheck 链接或官方 CDN 直链>" --json

# 从剪贴板读链接解析，并把解析出的 CDN 直链写回剪贴板（随后可直接 Ctrl+V 到下载工具，单行不换行）
ota resolve -c --copy
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `link`（位置参数，可选） | — | 官方 `downloadCheck` 链接或官方 CDN 直链（与 `-c` 二选一，不能都不传或同时传） |
| `--clipboard`（短参数 `-c`） | 关 | 从系统剪贴板读取链接作为输入，免手动粘贴；剪贴板为空时报 `invalid_query` |
| `--copy` | 关 | 解析成功后把 CDN 直链写入系统剪贴板（纯开关，不加 `--copy` 不会改动你的剪贴板） |
| `--json` | 关 | 以 JSON 输出；指定 `--copy` 时结果中会附带 `"clipboard_copied": true` |

- **欧加系**：对 `downloadCheck` 链接执行携带公开协议头的请求，跟随 302 跳转获取 CDN 直链并解析 `Expires` 有效期；对 `*.allawnfs.com`、`*.allawnofs.com` 等官方 CDN 直链直接处理。
- **小米 / Redmi**：处理 `*.miui.com` 官方直链，返回主链接 `superota` 与备用镜像 `ultimateota`、`cdnorg`；其链接中的 `t` 参数为签名时间戳而非过期时间，因此返回 `expires_at: null`。
- 未知域名或非官方链接会被拒绝并返回退出码 `1`（错误码 `invalid_query`）。
- **手动粘贴断行自愈**：如果你手动复制时链接被终端按窗口宽度折成了多行、夹带了表格竖线 `│`、外层引号，或者混在 `ota resolve "..."` 命令文字里，程序会自动识别并拼接还原成完整单行 URL（非 JSON 模式打印一行黄色整理提示），域名白名单安全校验保持不变。未加 `--copy` 时打印的直链也使用软折行输出，不会因硬插入换行符而断链。

### ota download 整包下载与版本列表

多段并发下载官方全量包、断点续传、备用镜像切换与哈希校验；同时承载只读列版本功能 `--list-versions`。

#### 参数表

| 参数 | 默认值 | 说明 |
|---|---|---|
| `target`（位置参数，可选） | — | 官方 `downloadCheck` 链接或 CDN `.zip` 直链（与 `--device`、`--package-id`、`-c` 互斥） |
| `--clipboard`<br>`-c` | 关 | 从系统剪贴板读取链接作为下载/探测目标（免粘贴，与 `target`、`--device`、`--package-id`、`--list-versions` 互斥） |
| `--package-id` | — | 使用最近一次 `ota query` 返回的 package id |
| `--device`<br>`-d` | — | 按机型名称自动定位最新全量包（详见 [`--device` 专节](#机型名参数-device-使用详解)） |
| `--brand`<br>`-b` | — | 配合 `--device` 时的候选品牌过滤（仅限五品牌；非法品牌或与精确机型品牌冲突时报错） |
| `--region`<br>`-r` | 国行优先（海外专属自动回退） | 地区过滤（配合 `--device` / `--list-versions`；显式指定后严格匹配） |
| `--yes`<br>`-y` | 关 | 自动确认 `--device` 模糊匹配的首选机型，不交互询问 |
| `--no-index` | 关 | 跳过实时社区索引，直接使用快照与官方接口补查 |
| `--no-official-refresh` | 关 | 快照兜底时不向官方 OTA 接口自动补查更新版 |
| `--list-versions` | 关 | **只读模式**：只列出该机型收录的版本与官方链接后退出，不下载文件 |
| `--limit`<br>`-n` | `20` | **仅配合 `--list-versions`**：最多列出多少个版本；传 `0` 表示全部列出（负数报错） |
| `--save-links` | — | **仅配合 `--list-versions`**：将全部版本号与完整未折行链接导出到指定文本文件 |
| `--copy 序号` | — | **仅配合 `--list-versions`**：把表格「序号」列对应那一条官方链接直接复制到系统剪贴板后退出（序号从 1 开始，对应列表全部列出项，不受屏幕预览前 5 条限制） |
| `--pick` | 关 | **仅配合 `--list-versions`**：进入连续复制交互循环——列表只拉取一次，输入序号回车复制该条、直接回车复制推荐版本、输入 `q` 退出（可与 `-n 0` 搭配列出全部） |
| `--extract` | — | 整包下载完成后从本地 zip 顺便提取指定分区（逗号分隔，如 `boot,init_boot`），输出到默认提取目录 `extracted/`（或配置 `[extract].output_dir`），不额外消耗网络流量 |
| `--output-dir`<br>`-o` | `downloads/` | 整包下载保存目录（默认取配置 `[paths].downloads_dir`） |
| `--md5` | — | 期望的整包 MD5（指定后必校验，优先级高于配置 `[download].verify`；不能与 `--skip-verify` 同传） |
| `--sha256` | — | 期望的整包 SHA256（指定后必校验，规则同 `--md5`） |
| `--segments` | 配置默认 `4` | 并发下载分段数（范围 `1`~`256`；**一加/OPPO/realme 单流基本不限速，默认 `4` 即可跑满百兆网**；**小米 CDN 实测单连接限速约 1 MiB/s，默认 `4` 在百兆网只能跑到约 34 Mbps，建议小米包显式加 `--segments 16`（百兆网）或 `32` 及以上（更高带宽）**；连接池容量随并发自动扩大） |
| `--chunk-size` | 配置默认 `8388608`（8M） | 分段块大小：支持纯字节整数或带单位写法（如 `4M`、`512K`、`16MiB`），允许范围 `64K`~`256M`；缩小可减少末尾慢尾巴，变更后旧分块进度会提示作废重下 |
| `--hash` | 关 | 强制计算并显示整包 MD5 与 SHA256（即使无期望值比对；若同时有期望值仍正常比对） |
| `--skip-verify` | 关 | 跳过整包期望哈希比对（不能与 `--md5` / `--sha256` 同时使用；若同时开启 `--hash` 仍计算双哈希仅展示） |
| `--no-proxy` | 关 | 本次强制直连，忽略系统代理与环境变量代理（对代理软件的 TUN 虚拟网卡模式不保证生效；不能与 `--proxy` 同用） |
| `--proxy` | — | 指定本次使用的代理地址（如 `http://127.0.0.1:7890`，仅写 `IP:端口` 会自动补 `http://`；与 `--no-proxy` 互斥） |
| `--probe` | 关 | 只解析并探测文件大小与断点续传支持情况，不下载（配合 `--device` 且加 `--json` 时，结果同样附带 `located` 机型与版本定位信息） |
| `--original-name` | 关 | 保留源文件名（不使用默认友好命名 `英文设备名 (代号)_版本_地区.zip`） |
| `--mirror` | — | 备用镜像 URL，**可重复指定多次**，主链接失败时自动切换 |
| `--json` | 关 | 以 JSON 格式输出结果 |

#### 整包哈希策略、分块与代理规则

**1. 什么时候会计算整包哈希（下完不会再“卡在 100% 不动”）**

大 ROM 包动辄数 GB，下完后还要额外全盘读一遍算哈希。现在下载器按以下优先级按需计算，并在真正开始哈希时显示「正在本地计算/校验哈希…」与实时哈希进度条；`--json` 模式下输出保持纯净 JSON，不混入提示文本：

| 场景 | 行为 | `verified` 字段 |
|---|---|---|
| 显式传了 `--md5` 或 `--sha256` | **一定校验**（只算你给了期望值的那种哈希） | `true` / `false` |
| 加 `--skip-verify` | 跳过期望哈希；若同时加了 `--hash`，仍计算双哈希仅展示 | 跳过校验为 `null`（`--hash` 同时开启时也仅展示） |
| 未显式传哈希，但来源包或 `--device` 定位结果自带官方 MD5（如小米索引包）且配置 `[download].verify = true`（默认） | 用官方 MD5 自动校验 | `true` / `false` |
| 直接给链接 / `--device` 且未带期望哈希（或 `download.verify = false`） | **默认不读盘算哈希**（直接输出下载文件，大幅省时）；加 `--hash` 可强制算双哈希展示 | `null` |

> 独立复核已有文件的完整哈希仍可使用 `ota verify "<本地文件>" --md5 ... --sha256 ...`，该命令不受上述按需策略影响，始终完整计算 MD5 与 SHA256。

**2. 分块大小与长任务稳定性**

- 多线程并行按 `--chunk-size`（默认取配置 `8 MiB`，范围 `64 KiB` ~ `256 MiB`）切分下载块，`--segments` 控制同时下载的线程数。各线程在**独立的段级锁**下并行写盘（写盘不再被全局大锁串行卡住），配合无缓冲直接落盘，强杀进程或关窗后断点进度与实际已写文件字节一致。在下载进入收尾阶段、只有个别连接拉得慢时，内置的**末尾动态细分**会把未完成的慢段剩余部分再切分给空闲线程并行下载，减少最后几十 MB 的单流拖尾。连接中途断流会自动从已落盘偏移重连续传，且只要重连后有字节推进就清零连续失败计数，长任务偶发掉线不会累计误判失败；个别 CDN 边缘节点握手超时或临时 5xx 只会把该分段的剩余部分退回队列换连接/换线程重试，**不会误杀其它健康下载连接**，只有全局持续多轮完全拿不到任何字节时才会放弃当前链接并切换备用镜像。
- 断点续传文件（`.part` 与 `.part.json`）记录的是 `chunk_size` 划分的分段表。**修改 `--chunk-size` 后，旧的并行进度无法按新块边界安全复用**：程序会打印醒目的作废提示后自动清掉旧进度重新下载（不会弹交互卡住脚本），下次保持相同的 `--chunk-size` 即可正常续传。只改 `--segments` 不影响续传复用。
- 下载中途遇到直链过期（`401/403/410`）会自动重解析换链：**同一代际内多个线程同时撞 403 只合并触发一次重新解析请求**，换链间隔最少 5 秒；只要每次换链后能拉到新字节，长任务持续换链多少次都不会被累计上限中断。只有连续 **5 次**换链后都没有任何新字节写入（被判定为死链/持续拒绝），才会报错退出，已下载的 `.part` 进度仍会保留。
- 部分 CDN 在 HEAD 响应里省略 `Accept-Ranges` 头，但真实 GET 其实支持断点续传。现在遇到 HEAD 未声明 `Accept-Ranges` 时会自动发一个 `bytes=0-0`（仅 1 字节）的轻量请求补验，确认支持 `206` 后照常使用多线程分段下载，不会因为少了响应头就退回单线程慢速下载。
- **跨进程 `.part` 互斥锁保护**：同一个目标 `.part` 文件同时只允许一个 OtaAtlas 进程下载。如果你已经开了一个窗口在下载某个包，又在另一个窗口对同一目标路径执行下载，后启动的进程会立即以退出码 `1` 报 `concurrent_download` 并提示你先关闭另一个下载进程，而**不会**让两个进程互抢写坏文件（也不会徒劳地切换镜像重试）。锁文件统一放在系统临时目录的 `OtaAtlas/locks/` 下，不会在下载目录留下 `.lock` 垃圾文件，进程退出后锁自动释放（即使强杀进程，操作系统也会自动回收文件锁）。
- **进度状态文件并发隔离与自动清理**：`.part.json` 进度文件的临时写入文件按进程 ID + 线程 ID 隔离命名，多进程同时写不同下载任务互不干扰；每次进入下载任务会自动清理上次被强杀遗留的孤儿 `*.tmp` 状态文件，下载目录更干净。
- **单流下载断流同样按字节推进清零重试计数**：`--segments 1`（或服务器不支持 Range 退回单流）时，只要本次连接拉到了新数据再断流，就会清零连续失败计数并接着已落盘位置续传，不会因为偶发断流次数多就被误判放弃。
- HEAD 探测与 `bytes=0-0` 补验请求遇到偶发 `ConnectTimeout` 等网络异常时会自动短退避重试（最多尝试 3 次），减少 CDN 多 IP 下首次握手命中慢节点导致的探测假失败；若 `--device` 定位结果携带官方 MD5，在默认 `download.verify = true` 下也会自动用于整包 MD5 比对（无需再手动抄哈希）。
- 各品牌 CDN 单连接策略差异很大（以下为百兆宽带下对同一包 `Range` 拉流的稳态实测参考）：一加/OPPO 直链（`allawnfs.com`）单连接即可跑到约 `90 Mbps`（`10.7 MiB/s`），4 连接约 `93.7 Mbps`，默认 `--segments 4` 已足够跑满；小米 `cdnorg.d.miui.com` 单连接仅约 `8.6 Mbps`（`1.02 MiB/s`），4 连接约 `34.0 Mbps`、8 连接约 `65.4 Mbps`、16 连接约 `95.6 Mbps`（跑满百兆）、32 连接约 `94.0 Mbps`。因此**下载小米 ROM 时建议显式指定 `--segments 16`~`32`（或更高）**以避开单流限速，享受满带宽下载；同时小米 CDN DNS 返回的多个边缘 IP 中偶发个别 IP 存在 TLS 握手超时（本轮实测 16 个 IP 中有 2 个超时），多连接并发下个别慢 IP 只会影响对应线程的重连节奏，不再影响整包完成。

**3. 代理与网络路径选择**

下载器默认**跟随系统代理与环境变量代理**（`trust_env=True`），开始下载前（以及 `--probe` 非 JSON 输出中）会打印当前的「网络路径」，方便确认流量走向（显示代理地址时会剔除账号密码）：

- **规则分流模式（推荐日常开代理的用法）**：代理软件对国内域名走直连、海外域名走节点时，`ota download` 下载国内 CDN ROM 包自然走国内直连，访问 GitHub 索引或海外 OTA 接口时自动走代理加速，**一般不需要额外加参数**。
- **全局代理模式**：代理软件将所有流量发往代理节点时，下载国内 ROM 包也会经海外节点绕一圈（可能导致速度变慢或消耗机场流量）。可在下载时临时加 `--no-proxy` 强制直连绕过 HTTP 代理；或直接在代理软件里给国内 CDN 加直连规则。
- **TUN / 虚拟网卡模式边界**：TUN 是在操作系统网络层接管 IP 流量，**`--no-proxy` 和 `NO_PROXY` 只作用于应用层 HTTP 代理，对 TUN 模式不保证生效**。使用 TUN 时请依靠代理软件自身的分流规则放行国内 CDN 直连。
- **手动指定代理**：临时想走某个特定本地或局域网代理，用 `--proxy http://127.0.0.1:7890`（不能与 `--no-proxy` 同时使用）。
- **对外访问的域名并不全是国内**：欧加 `eu`（法国）/`in`（印度）/`sg`（新加坡）等区域接口、小米海外 `update.intl.miui.com`（海外节点）与部分镜像域名位于海外，`--device` 实时版本索引默认请求 GitHub 相关域名。因此默认保留跟随代理（不强制全局绕过系统代理）反而更合理。

#### 关于 `--list-versions` 的收录范围说明

`--list-versions` 是**只读聚合查询**，结果来自社区公开索引与本地快照/缓存的并集（欧加链接支持 `downloadCheck` 与无过期签名的官方 `allawn*` `.zip` 直链两种格式）：

- **收录不等于厂商全部历史**：厂商官方 OTA 接口本身不提供“列出全部历史版本”的接口。欧加系列出的数量取决于社区索引（如 `oplusrom`）与内置快照收录了多少个版本文件；未被收录的早期版本不会凭空出现。
- **小米/Redmi 列表特点**：实时社区索引 `miui-updates-tracker` 的 `latest.yml` 按设计仅收录各区域**当前最新版**，因此小米机型的 `--list-versions` 通常只返回最新一条（命令备注中会明确提示这一点）。
- **官方接口直查兜底（索引与快照均为空时自动触发）**：如果实时社区索引与内置官方快照里都没有该机型（或该区域的匹配版本）记录，`--list-versions` 会自动调用该品牌**官方公开 OTA 接口**做一次只读直查，尽量给出当前官方通道返回的版本信息（列表备注中标注「官方 OTA 接口直查」）。这次兜底查询**不会写入 `ota history` 查询历史，也不会覆盖 `last_query` 上下文**（因此不会干扰随后使用 `--package-id` 引用之前查询到的包）；若官方接口也未收录或暂时请求失败，会在备注中说明原因并返回空列表（退出码 `0`），不会直接抛错崩溃。
- **导出文件格式**：`--save-links` 生成的 UTF-8 文本以 `#` 开头写说明注释，每个条目以 `序号. 版本号` 标识，下一行紧跟完整 URL（条目之间空行分隔），方便直接阅读与复制。

#### 为什么推荐用 `--pick` / `--copy` 一键复制，而不是鼠标框选链接？

Windows 终端对长文本的复制行为直接影响 `ota resolve` / `ota download`：

1. **普通打印的长链接会被按窗口宽度插入真实换行符**：如果直接把 200 多字符的 URL 按窗口宽度硬折行打印，用鼠标复制时剪贴板里就已经带着换行符，粘贴到 PowerShell 时 PSReadLine 必然弹出「多行文本粘贴确认」警告，粘贴结果也是断成几段的无效命令。因此 `--list-versions` 的链接预览和 `resolve` 结果中的直链都改成了**视觉软折行**（终端显示折行、文本流本身不插换行）。
2. **不同终端对跨屏鼠标框选的处理不一致**：Windows 11 新版 Windows Terminal 拖选软折行文本通常能复制成单行，但 Windows 10 经典控制台窗口跨屏框选仍可能补入回车换行。
3. **程序直接写剪贴板最可靠**：`--copy 序号` 与 `--pick` 由程序把完整 URL 直接写入 Windows 系统剪贴板（`CF_UNICODETEXT`），**剪贴板内容从头到尾只有一行、不含任何 `\r` 或 `\n`**，粘贴到任何位置都不会触发多行警告。命令结束后剪贴板由系统持有，退出 `ota` 或退出交互会话后剪贴板内容依然有效。
4. **如果习惯鼠标复制也不用担心**：万一你从表格、网页或记事本里复制了折行成多段的链接、带 `│` 边框的文字或整句 `ota resolve "..."` 命令，直接粘贴给 `ota resolve`、`ota download` 或先复制再用 `-c` 读入，程序都会自动清洗拼接还原成完整链接（非 JSON 模式会提示已自动整理）。域名白名单校验照常执行，非官方链接不会被放行。
5. **剪贴板不可用时（如部分无图形界面的 Linux/macOS 环境未安装 `pbcopy` / `xclip` / `xsel`）**：程序会返回明确错误提示（退出码 `1`，错误码 `clipboard_error`），提示你改用 `--save-links` 导出文件或直接传位置参数链接，不会静默丢失链接。

### ota verify 校验文件哈希

对本地任意文件计算哈希并与期望值比对。支持位置参数 `file`（必填），以及 `--md5`、`--sha256`（至少传一个才做比对；都不传时仅计算并输出文件哈希）。

```bash
ota verify "./downloads/example.zip" --md5 "<期望MD5>"
ota verify "./downloads/example.zip" --sha256 "<期望SHA256>"
```

### ota parts 查看分区列表

列出全量包 payload 中各分区的大小、操作类型、SHA256 与是否支持全量抽取（含增量操作的分区会被标记为不可抽取）。

```bash
ota parts "<downloadCheck 链接或官方 zip 直链>"
ota parts "./downloads/example.zip"
ota parts --device "一加Ace3Pro"
ota parts --package-id <package_id>
```

参数：`source`（位置参数，本地 zip 或官方链接，可选），以及 `--package-id`、`--device/-d`、`--brand/-b`、`--region/-r`（默认国行优先，海外专属机型自动采用目录地区）、`--yes/-y`、`--no-index`、`--json`。数据来源须满足“三选一”。

### ota extract 提取分区镜像

从全量包 payload 中提取指定分区镜像并输出为 `img` 文件，自动执行分区级 SHA256 校验（兼容 ZIP64）。远程链接只通过 HTTP Range 拉取目标分区数据块；本地 zip 则纯本地解包。**本工具仅输出镜像文件，不提供刷机、解锁或引导教程。**

```bash
# 远程按需提取（不下整包）
ota extract "<downloadCheck 链接或官方 zip 直链>" -p boot,init_boot -o ./extracted

# 按机型名定位最新版提取
ota extract --device "一加Ace3Pro" -p boot -o ./extracted

# 提取全部可抽取的全量分区（自动跳过含增量操作的分区）
ota extract "./downloads/example.zip" --all -o ./extracted
```

| 参数 | 默认值 | 说明 |
|---|---|---|
| `source`（位置参数，可选） | — | 本地 zip 路径或官方链接（与 `--device`、`--package-id` 三选一） |
| `--partitions` / `-p` | — | 逗号分隔的分区名，如 `boot,init_boot`（与 `--all` 至少传一个） |
| `--all` | 关 | 抽取全部分区（自动跳过含增量操作的分区） |
| `--output-dir` / `-o` | `extracted/` | 分区镜像输出目录 |
| `--force` | 关 | 当目标文件已存在且哈希不一致时强制覆盖 |
| `--package-id` | — | 使用最近一次 `ota query` 结果中的 package id |
| `--device` / `-d` | — | 按机型名称自动定位最新全量包 |
| `--brand` / `-b` | — | 配合 `--device` 时的品牌过滤 |
| `--region` / `-r` | 国行优先（海外专属自动回退） | 地区过滤（显式指定后严格匹配） |
| `--yes` / `-y` | 关 | 自动确认模糊匹配首选机型 |
| `--no-index` | 关 | 跳过实时社区索引 |
| `--no-official-refresh` | 关 | 快照兜底时不自动向官方接口补查 |

### 其他辅助命令

| 命令 | 作用 | 常用选项与示例 |
|---|---|---|
| `ota brands` | 列出已注册的品牌适配器与能力（`--json` 输出详情） | `ota brands` |
| `ota doctor` | 环境自检：运行模式（Python 虚拟环境或免安装版内置运行时，免安装版不再误报未启用 venv）、内置机型目录与官方快照完整性、缓存环境变量、运行与配置目录、磁盘剩余空间、适配器注册状态（只读，不改数据库与日志） | `ota doctor` / `ota doctor --json` |
| `ota cache` | 查看查询缓存统计 | `ota cache`；清空缓存加 `--clear` |
| `ota history` | 查看或清空本地 SQLite（`var/ota.db`）中的查询/解析/下载历史（仅保存脱敏后 URL） | `ota history -n 10`；`--kind query/resolve/download` 过滤类型；`--clear` 清空 |
| `ota config` | 打印当前生效的配置（默认值 + `config/config.toml`）与解析后的路径 | `ota config --json` |
| `ota shell` | 进入带 `ota` 命令的持久 PowerShell 交互会话（仅 Windows；输入 `exit` 或关闭窗口退出，临时运行文件自动清理） | `ota shell`；指定初始目录加 `--cwd "<目录>"` |

## 配置与运行数据

OtaAtlas **零配置即可运行**。默认的可写目录与文件如下（均相对于运行根目录解析）：

| 路径 | 用途 |
|---|---|
| `downloads/` | 下载的整包默认保存目录（可用 `-o` 或配置修改） |
| `extracted/` | 提取的分区镜像默认保存目录（可用 `-o` 或配置修改） |
| `var/ota.db` | 本地 SQLite 数据库，保存查询缓存、历史记录与已验证快照缓存（写入前自动脱敏） |
| `logs/ota.log` | 本地运行日志（默认按 5 MB 轮转、保留 14 天） |

### 运行根目录与自定义配置文件

运行根目录默认自动探测（源码安装时优先取包含 `pyproject.toml` 的项目根目录，否则取当前工作目录；免安装版默认取 `OtaAtlas.exe` 所在目录，目录不可写时回退 `%LOCALAPPDATA%/OtaAtlas`），也可通过环境变量 `OTA_ATLAS_HOME` 指向任意目录（适合多实例隔离或便携部署）。

如需修改超时、并发数、限速间隔、命名模板等高级配置，可将模板复制为 `config/config.toml`（该文件已被 `.gitignore` 忽略，不会进入 Git）：

```powershell
# Windows（PowerShell）
New-Item -ItemType Directory -Force config
Copy-Item config.example.toml config\config.toml
```

```bash
# macOS / Linux
mkdir -p config
cp config.example.toml config/config.toml
```

<details>
<summary>点击展开查看完整配置项示例（config.toml）</summary>

完整字段与默认值以仓库中的 `config.example.toml` 为准：

```toml
[http]
timeout_connect = 10.0
timeout_read = 40.0
api_min_interval = 3.0        # 同一主机接口请求最小间隔（秒）
resolve_min_interval = 1.0    # 链接解析请求最小间隔（秒）
jitter = 0.3
max_retries = 3
backoff_base = 1.5
http2 = false
user_agent = "OtaAtlas/0.1"

[cache]
query_ttl_seconds = 21600     # 查询缓存有效期（6 小时）
negative_ttl_seconds = 300    # 无更新结果的缓存时间
history_retention_days = 90     # 查询历史保留天数（写入缓存/历史时自动清理超期记录）

[query]
enrich_package_metadata = true  # 通过 HTTP Range 读取 zip metadata 补全补丁日期

[download]
segments = 4
chunk_size = 8388608          # 分段块大小（默认 8 MiB，可被 --chunk-size 覆盖；改变会使旧并行进度作废重下）
retries = 3
verify = true                 # 未显式传 --md5/--sha256 时，是否自动用包自带官方哈希校验（直接链接无哈希默认跳过，--hash 强制计算）
naming = "friendly"           # friendly 或 original
naming_template = "{device} ({codename})_{version}_{region}"
naming_fallback = "original"  # 命名信息缺失、超长或冲突时回退为原始文件名

[extract]
output_dir = "extracted"

[logging]
level = "INFO"
rotation = "5 MB"
retention_days = 14

[paths]
downloads_dir = "downloads"
var_dir = "var"
logs_dir = "logs"
config_file = "config/config.toml"
```

</details>

### 环境变量

| 变量 | 作用 | 默认值 |
|---|---|---|
| `OTA_ATLAS_HOME` | 指定可写运行根目录（用于定位 `var/`、`logs/`、`downloads/`、`extracted/` 等运行时数据；若该目录下放置了包含有效数据的 `data/` 目录，则优先作为机型库与快照数据源） | 自动探测（源码运行为项目根目录或当前工作目录；免安装版为 exe 所在目录） |
| `OTA_DEBUG` | 设为 `1` 时，CLI 遇到未预期异常会输出完整异常堆栈（默认仅输出简洁错误与提示） | 未设置 |
| `PYINSTALLER_RESET_ENVIRONMENT` | PyInstaller 保留开关：设为 `1` 时该次启动强制作为全新独立实例重新解压运行库，不共享当前交互会话的临时目录（用于从交互窗口派生脱离会话独立运行的子进程） | 未设置 |
| `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` | 网络代理设置（下载、索引请求等底层 `httpx.Client(trust_env=True)` 默认自动读取；下载时可用 `--proxy` 指定代理或 `--no-proxy` 强制忽略系统/环境 HTTP 代理） | 系统环境变量 |
| `OTA_ATLAS_OPLUS_INDEX_REPO` / `OTA_ATLAS_OPLUS_INDEX_BRANCH` | `--device` 欧加实时社区索引的 GitHub 仓库与分支（社区原仓库迁移或维护镜像分叉时可指向新地址） | `chlink2025/oplusrom` / `main` |
| `OTA_ATLAS_XIAOMI_INDEX_REPO` / `OTA_ATLAS_XIAOMI_INDEX_BRANCH` | `--device` 小米实时社区索引的 GitHub 仓库与分支 | `XiaomiFirmwareUpdater/miui-updates-tracker` / `master` |

内置只读机型目录（`data/catalog/`、`data/xiaomi_devices.json`）与快照默认从程序包自带的数据目录读取，与 `OTA_ATLAS_HOME` 指向的可写目录解耦。

根目录 `.env.example` 仅列出环境变量参考模板。程序通过 `os.environ` 直接读取环境变量，**不会自动加载 `.env` 文件**；如需使用 `.env`，请通过 shell、`direnv` 或 IDE 运行配置将其注入进程环境。

## 开发与数据维护

```bash
# 1. 运行离线测试套件（全部使用 mock 数据，不访问真实 OTA 接口）
python -m pytest

# 2. 代码风格检查
python -m ruff check src tests scripts

# 3. 离线幂等重建内置机型目录（纯标准库，读取 data/sources 中的公开来源快照）
python scripts/build_catalog.py

# 4. （可选，需联网）重新采集并核验内置最新全量包快照 data/latest_snapshot.json
# 支持断点续跑与耗时预算控制，参数详见 --help
python scripts/build_latest_snapshot.py --help
```

`scripts/live_download_test.py` 是一个**手动联网的大文件下载与断点续传验证脚本**（默认查询小米 `houji` 国行包并测试中途中断恢复）。该脚本在独立的隔离目录 `var/live_dl_test_*` 下运行并在结束时自动清理临时数据，仅在需要真实联网验证下载器行为时手动执行。

<details>
<summary>点击展开查看项目目录结构</summary>

```text
OtaAtlas/
├─ pyproject.toml              # 包元数据、依赖与命令行入口配置
├─ requirements.txt            # 运行依赖
├─ requirements-dev.txt        # 测试与 lint 依赖
├─ config.example.toml         # 配置模板（复制为 config/config.toml 后生效）
├─ .env.example                # 环境变量参考模板
├─ src/
│  └─ ota_atlas/
│     ├─ cli/main.py           # Typer CLI（devices / query / resolve / download / verify / parts / extract 等）
│     ├─ core/                # 数据模型、机型目录、最新包多源定位（latest.py）、查询/解析/命名服务
│     ├─ adapters/            # oplus（OPPO/一加/realme）与 xiaomi（Xiaomi/Redmi）适配器
│     ├─ download/            # 分段并发下载、断点续传、镜像切换与哈希校验
│     ├─ infra/               # 配置、HTTP 传输、限速、SQLite Store、日志脱敏、远程 zip 读取
│     └─ payload/             # payload manifest 解析与本地/远程分区提取
├─ data/                      # 公开机型目录、内置已核验最新全量包快照与公开来源快照
├─ docs/                      # 协议说明与客户端接入契约
├─ scripts/                   # 机型目录/快照构建脚本与手动联网测试脚本
└─ tests/                     # 离线单元测试与合成测试夹具
```

</details>

## 隐私与安全设计

- **不采集真实设备标识**：欧加 `/update/v6` 请求头中的 `deviceId` 为每次请求随机生成的 64 位匿名标识，请求体 `deviceId` 为全零值；不读取或发送 IMEI、序列号、MAC、DUID 等设备标识。
- **公开协议常量**：代码中的加密公钥与请求常量均来自厂商公开客户端或公开协议实现，用于访问公开免登录接口，不涉及任何用户私密账号凭据（协议细节见 `docs/protocol-notes.md`）。
- **日志与存储脱敏**：`src/ota_atlas/infra/redact.py` 在写入日志前替换 `sign`、`Signature`、`token`、`s`、`t` 等 URL 参数值与 `Authorization` 请求头；`ota resolve` 的历史记录仅保存脱敏后的 URL。本地 `var/ota.db` 与 `logs/ota.log` 默认保存在运行目录内并已被 Git 忽略；如需对外分享本地日志文件，建议先确认其内容。
- **测试数据合成**：`tests/fixtures/` 下的测试数据均为合成数据（下载路径、哈希、`TraceId` 与签名字段均为占位符），不包含真实抓包参数。

安全漏洞反馈渠道与详细安全边界说明见 [SECURITY.md](SECURITY.md)。

## 合规与免责声明

1. 本项目仅供学习、协议研究及对个人合法持有设备进行官方系统包查询、下载与校验使用。
2. 本工具只访问厂商公开 OTA 服务器与公开 CDN，**不破解加密授权、不绕过登录或风控、不抓取内测或受限灰度通道、不分发任何固件本体**。所有固件文件均直接下载自厂商官方服务器并保存在本地运行目录。
3. 使用者应自行遵守 OPPO、一加、realme、小米等厂商的服务条款、知识产权规则及所在地法律法规。厂商接口策略可能随时调整，本项目不保证所有机型或地区持续可用。
4. ColorOS、HyperOS / MIUI、Android 及各品牌名称与商标归各自权利人所有，本项目与上述厂商无隶属、授权或官方背书关系。
5. 本软件按“现状”（AS IS）提供，不附带任何明示或默示担保。因使用或无法使用本工具、自行刷写固件或操作不当导致的设备损坏、数据丢失、保修失效或其他损失，均由使用者自行承担。
6. 固件再分发限制：下载所得固件包的权利归对应厂商所有。请勿利用本工具从事未经授权的批量抓取或商业分发行为，并遵守各厂商的服务条款。

## 许可证与第三方数据致谢

- 本项目代码采用 **MIT License**（见 [LICENSE](LICENSE)）。
- `data/` 中的机型目录数据整理自公开社区项目与公开资料（包括 `KHwang9883/MobileModels`、`Bartixxx32/OnePlus-antirollchecker`、`chlink2025/oplusrom`、`YuKongA/Updater-KMP` 等）；内置最新全量包快照索引来自公开社区索引（`chlink2025/oplusrom`、`XiaomiFirmwareUpdater/miui-updates-tracker`）及厂商公开 OTA 接口，相关数据版权与许可证归原项目所有。来源 URL 与快照说明见 [data/sources/README.md](data/sources/README.md) 及目录条目中的 `source` / `source_url` 字段；协议参考说明见 [docs/protocol-notes.md](docs/protocol-notes.md)。
