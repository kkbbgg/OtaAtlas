# OtaAtlas

[![CI](https://github.com/kkbbgg/OtaAtlas/actions/workflows/ci.yml/badge.svg)](https://github.com/kkbbgg/OtaAtlas/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-blue)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

OtaAtlas 是一个多品牌 Android **官方 OTA 全量包查询、`downloadCheck` 链接解析与下载校验**工具，同时提供命令行程序（`ota`）与 Python 包（`ota_atlas`）。

- **支持品牌**：OPPO、一加（OnePlus）、realme（欧加系）以及小米（Xiaomi，含 Redmi 机型）。
- **统一入口**：命令行命令为 `ota`（与 `python -m ota_atlas` 等价），提供 `devices`、`query`、`resolve`、`download`、`verify`、`parts`、`extract` 等子命令。
- **按机型名直达最新全量包**：只需给机型名称（支持模糊输入），即可在 `ota download` / `ota extract` / `ota parts` 中通过 `--device` 自动定位最新官方全量包：既支持下载整包，也支持远程按需只拉取指定分区（如 `boot.img`、`init_boot.img`）的数据块而不下载整包。
- **合规边界**：仅访问厂商公开 OTA 接口与官方 CDN，仅支持公开稳定版全量包；不包含账号登录、风控绕过或真实设备标识伪造功能。

## 功能特性

| 能力 | OPPO / 一加 / realme（欧加系） | 小米 / Redmi |
|---|---|---|
| 在线查询（`query`） | 公开 `/update/v6` 接口（AES-CTR + RSA-OAEP 加密）；支持 `cn`、`cn_cmcc`、`in`、`global`（`gl`）等区域；`in`、`gl` 可用性较高，`eu`、`sg` 因机型与运营商而异 | `miotaV3` 公开免登录稳定版通道（`s=1`）；支持 `cn`、`global`、`eea`、`in` 等地区；自动从版本串推断 Android 版本，并支持通过 HTTP Range 读取包内元数据补全补丁日期 |
| 链接解析（`resolve`） | `downloadCheck` 动态链接（`HEAD` 请求携带公开协议头）解析为 302 CDN 直链并读取 `Expires` 有效期；支持 `*.allawnfs.com`、`*.allawnofs.com` 等官方 CDN 直链 | `*.miui.com` 官方 CDN 直链处理；默认主链接 `superota`，备用镜像 `ultimateota`、`cdnorg`；返回 `expires_at=null`（链接中的 `t` 为签名时间戳而非过期时间） |
| 下载与校验（`download` / `verify`） | 多段并发 + 断点续传；401/403/410 时自动用原始链接重解析；支持 MD5/SHA256 校验（官方仅提供 payload 哈希时 `verified` 为 `null`） | 多段并发 + 断点续传 + 镜像自动切换；官方整包 MD5 校验，不匹配文件自动隔离为 `.bad` 后缀 |

通用能力：

- **内置机型目录与模糊匹配**：`data/catalog/` 内置 1,348 条公开机型对照记录（型号代码、中英文市场名称、别名与地区），支持通过 `ota devices` 离线搜索，以及 `--device` 模糊输入自动匹配标准机型，并可通过 `scripts/build_catalog.py` 离线幂等重建。
- **内置已核验官方快照库**：`data/latest_snapshot.json` 收录 298 款热门国行机型（欧加 139 款、小米/红米 159 款）的已验证官方全量包链接，配合本地已验证缓存与多镜像社区索引，提供多层可用性保障（定位策略详见下文“按机型名自动定位最新全量包”）。
- **友好的文件命名**：默认生成 `英文设备名 (代号)_版本_地区.zip` 格式的文件名（如 `OnePlus Ace 3 Pro (PJX110)_17.0.1.200(CN01)_CN.zip`），在信息缺失、超长或文件冲突时自动安全回退为原始文件名；也可通过 `--original-name` 直接保留原名。
- **payload 分区查看与按需抽取**：`ota parts` / `ota extract` 支持本地 zip 文件、`--package-id` 或官方链接，通过 HTTP Range 只拉取所需数据块（兼容 ZIP64），并对抽取的分区执行 SHA256 校验。工具仅输出镜像文件，不提供刷机引导。
- **本地缓存与历史**：查询结果、解析和下载记录保存在本地 SQLite 数据库 `var/ota.db`，日志写入 `logs/ota.log`；写入前自动对 URL 签名参数、`Bearer` Token 等敏感字段脱敏。

## 安装

环境要求 **Python >= 3.11**。

```bash
git clone https://github.com/kkbbgg/OtaAtlas.git
cd OtaAtlas
```

### Windows（PowerShell）

```powershell
py -3.12 -m venv .venv

# 安装项目与命令行入口（运行依赖）
.venv\Scripts\python.exe -m pip install -e .

# 如需参与开发或运行测试，可安装开发依赖：
.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

### macOS / Linux

```bash
python3 -m venv .venv

.venv/bin/python -m pip install -e .
# 可选：开发 / 测试依赖
.venv/bin/python -m pip install -e ".[dev]"
```

依赖声明位于 `pyproject.toml` 与 `requirements.txt`（运行依赖），测试与代码检查依赖单独维护在 `requirements-dev.txt` 及可选依赖组 `dev` 中。安装完成后可通过 `ota --help` 或 `python -m ota_atlas --help` 查看入口。

## 配置

OtaAtlas 默认使用内置配置即可运行，默认路径（`downloads/`、`var/`、`logs/`、`extracted/`）均相对于运行根目录解析。

如需自定义配置，可将模板复制为 `config/config.toml`：

```powershell
# Windows PowerShell
Copy-Item config.example.toml config\config.toml
```

```bash
# macOS / Linux
cp config.example.toml config/config.toml
```

本地配置文件 `config/config.toml` 已被 `.gitignore` 忽略，不会被 Git 跟踪。常用配置项示例（完整字段见 `config.example.toml`）：

```toml
[http]
timeout_connect = 10.0
timeout_read = 40.0
api_min_interval = 3.0       # 同一主机查询最小间隔（秒）
resolve_min_interval = 1.0
max_retries = 3
http2 = false
user_agent = "OtaAtlas/0.1"

[query]
enrich_package_metadata = true   # 通过 HTTP Range 读取包内 metadata 补全安全补丁日期

[download]
segments = 4                     # 默认并发连接数
chunk_size = 8388608             # 分段大小：8 MiB
verify = true
naming = "friendly"              # friendly 或 original
naming_template = "{device} ({codename})_{version}_{region}"
naming_fallback = "original"

[paths]
downloads_dir = "downloads"
var_dir = "var"
logs_dir = "logs"
config_file = "config/config.toml"
```

### 环境变量

| 变量 | 作用 | 默认值 |
|---|---|---|
| `OTA_ATLAS_HOME` | 覆盖可写运行根目录（用于定位 `var/`、`logs/`、`downloads/`、`extracted/` 等运行时数据；若该目录下显式放置了非空 `data/` 则优先作为机型库数据源） | 自动探测（包含 `pyproject.toml` 的项目根目录，否则为当前工作目录） |
| `OTA_DEBUG` | 设为 `1` 时，CLI 遇到未预期异常会输出完整异常堆栈 | 未设置（默认输出简洁错误信息与提示） |
| `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` | 网络代理设置（底层 `httpx.Client(trust_env=True)` 自动读取） | 系统环境变量 |
| `OTA_ATLAS_OPLUS_INDEX_REPO` / `OTA_ATLAS_OPLUS_INDEX_BRANCH` | `--device` 欧加实时社区索引的 GitHub 仓库与分支（当原仓库迁移或分叉维护时可指向镜像仓库） | `chlink2025/oplusrom` / `main` |
| `OTA_ATLAS_XIAOMI_INDEX_REPO` / `OTA_ATLAS_XIAOMI_INDEX_BRANCH` | `--device` 小米实时社区索引的 GitHub 仓库与分支 | `XiaomiFirmwareUpdater/miui-updates-tracker` / `master` |

内置只读机型数据（`data/catalog` 与 `data/xiaomi_devices.json`）默认从项目自带的数据目录读取，与 `OTA_ATLAS_HOME` 指向的可写运行目录解耦；仅当 `OTA_ATLAS_HOME` 下存在包含有效数据的 `data/` 目录时才优先使用其中的覆盖数据。同时程序支持 `OTA_DEBUG`、`HTTP_PROXY` 等通用环境变量。

根目录的 `.env.example` 列出了环境变量模板。程序通过 `os.environ` 直接读取环境变量，不自动解析 `.env` 文件；可通过 shell、IDE 或 `direnv` 等工具将变量加载到进程环境中。

## CLI 使用说明

以下示例中的命令均可加 `--json` 输出结构化 JSON，便于脚本或第三方界面集成（JSON 契约详见 `docs/client-contract.md`）。

### 1. 品牌列表与离线机型目录（不访问网络）

```bash
ota brands
ota devices --search "Ace 3 Pro"
ota devices oneplus --search "一加" --limit 10
```

### 2. 按机型名自动定位最新全量包（`--device`）

如果只知道手机的市场名称或型号，不知道内部版本串，也不想手动找官方下载链接，可以直接在 `download`、`extract`、`parts` 中使用 `--device`（简写 `-d`），与位置参数链接、`--package-id` **三选一**互斥使用。

```bash
# 1. 模糊输入机型名，自动定位最新全量包并下载到 ./downloads
ota download --device "一加Ace3Pro"

# 2. 不知道确切怎么打，模糊搜索（大小写、空格、中英文品牌写法不敏感）
#    终端交互模式下会列出匹配到的标准机型名称供你确认
ota download --device "一加ace7pro"

# 3. 只想要 boot.img / init_boot.img，不想下载 9GB 整包：
#    远程按需只拉取所需分区数据块，直接在本地生成指定 img
ota extract --device "一加Ace3Pro" -p boot,init_boot -o ./extracted

# 4. 既要把整包下载保存到本地，又顺便提取指定分区（从本地 zip 提取，不额外消耗流量）
ota download --device "小米18" --extract boot,init_boot

# 5. 查看该机型收录了哪些版本（只读列出官方链接，绝不触发下载）
ota download --device "一加 Ace 3 Pro" --list-versions

# 6. 查看分区列表 / 脚本自动化（--yes 跳过交互确认）
ota parts --device "PJX110"
ota download --device "红米K90" --yes --json
```

#### 机型名匹配与二次确认规则

- **支持的模糊形式**：`一加Ace3Pro`、`一加 ace3pro`、`1+ Ace3 Pro`、`1加ace3pro`、`OnePlus Ace 3 Pro`、型号代码 `PJX110`、内部代号（小米如 `venice`）等写法均可识别，不区分大小写、空格、连字符与全半角。
- **何时需要二次确认**：
  - **唯一精确命中**（归一化后与标准名、别名、型号代码完全一致）：直接展示标准机型信息并继续执行，无需手敲确认；
  - **模糊匹配（非精确）或同时命中多个并列标准机型**（例如国行/海外同名不同型号）：交互式终端会列出带序号的标准机型列表供你选择（输入 `q` 取消）；脚本/管道等非交互环境或 `--json` 模式下不会挂起等待输入，而是返回**退出码 1** 并在错误信息 / `details.candidates` 中列出候选标准机型，确认目标后加 `--yes` 自动选择首选，或直接输入更精确的机型名称。
  - `--list-versions` 属于只读查询，始终跳过二次确认且不下载任何文件。

#### 最新版本的定位顺序（档位 B）

`--device` 按以下顺序自动定位并**验证官方包归属与可用性**（欧加读取远程 zip 内 `metadata` 核对机型与版本，小米核对官方域名与版本路径并做 Range 探测），每次执行都会在输出面板中明确告诉你**最终下载/提取的是哪个版本、来自哪里**：

1. **实时社区索引优先**：从公开社区索引（欧加 `oplusrom`、小米 `miui-updates-tracker`）拉取收录的版本，按数值比较版本号（而非字符串字典序）并优先匹配请求地区（默认 `--region cn` 国行）。欧加索引拉取依次尝试 GitHub Raw → jsDelivr CDN → GitHub Contents API，并使用操作系统根证书库进行严格证书校验（兼容 Windows 本地网络加速工具）。
2. **失败/超时自动退回内置官方快照 + 官方接口自动补查**：当实时社区索引不可达、超时或未收录时，自动回退到内置 `data/latest_snapshot.json` 及本机此前验证成功的缓存快照；随后**自动使用快照中的基准版本向厂商官方 OTA 接口补查是否有更高版本**（欧加沿内部 OTA 版本串链式追踪）：
   - 补查到可验证的更高版本 → **自动改用更新版本**，并标明来源为“内置快照 + 官方接口补查更新”；
   - 补查未返回更高版本（或官方普通通道返回 `2004` 无更新，例如部分尝鲜手动包不在普通推送通道）→ **保留快照版本，绝不降级**，并在面板中如实输出补查结论和最终采用的版本号。
3. **快照也未收录时的兜底**：直接以公开初始基准串查询厂商官方 OTA 接口尝试定位最新包。

相关开关：`--no-index`（跳过实时社区索引直接使用快照与官方接口）、`--no-official-refresh`（快照兜底时不做官方补查）、`--brand`（同名候选按品牌过滤）、`--region`（地区过滤，默认 `cn`）。

需要历史版本时，通过 `--list-versions` 复制对应版本的官方链接，再传给 `ota download <链接>` 或 `ota extract <链接> -p ...` 即可。工具刻意不提供“按模糊历史版本名自动搜索下载”，避免与官方直链下载功能重叠、引入不确定的版本匹配错误。

### 3. 查询官方稳定版全量包

`query` 用于向厂商官方接口查询“从指定当前版本升级，下一版推送哪个全量包”，适合追踪特定基线版本升级路径、海外地区或运营商通道。其中 `-b/--brand`、`-m/--model` 与 `-v/--version` 均为必填参数（`[required]`），遗漏时命令行会直接提示缺少必填选项。

> 命令分工速览：只想确认手机型号代号用 `ota devices`；只想按机型名直接下载最新包或提取镜像用 `ota download/extract --device <机型名>`；需要指定当前内部版本串追踪“下一跳升级包”或查询海外分区时用 `ota query`。

```bash
# 小米 / Redmi 示例
ota query --brand xiaomi --model houji --region cn --version OS2.0.5.0.VNCCNXM
ota query --brand xiaomi --model houji --region cn --version OS2.0.5.0.VNCCNXM --json

# 欧加系示例（-v / --version 需传入设备内部 OTA 版本串）
ota query --brand realme --model RMX3706 --region cn --version "RMX3706_11.A.36_0360_202305152136"
ota query --brand oneplus --model CPH2649 --region in --version "CPH2649_11.A.45_0450_202503211524" --json
```

兼容说明：`search` 保留为 `query` 的隐藏兼容别名（参数与行为完全一致，不在 `ota --help` 命令列表中展示），已有使用 `ota search ...` 的脚本可继续正常运行；新用法建议统一使用 `query`。

欧加接口的 `-v`（`--version`）参数需要填写**系统内部 OTA 版本串**（对应设备属性 `ro.build.version.ota`，可通过 `adb shell getprop ro.build.version.ota` 获取，格式如 `PJX110_11.A.38_0380_202409241710`）；传入设置界面显示的版本号（如 `14.0.1.790(CN01)`）可能被服务端拒绝并返回 `responseCode=500`。另外，欧加接口按“下一个版本”返回升级包，若需获取跨大版本的特定全量包，可直接使用官方 `downloadCheck` 链接解析或下载。

### 4. 解析 downloadCheck 链接或官方直链（不下载）

```bash
ota resolve "<downloadCheck 链接或 CDN 直链>"
ota resolve "<downloadCheck 链接或 CDN 直链>" --json
```

### 5. 下载与校验

```bash
# 仅探测文件大小与 Range 支持情况，不下载
ota download "<官方链接>" --probe

# 使用最近一次查询返回的 package id 下载到 ./downloads
ota download --package-id <package_id> -o ./downloads

# 指定备用镜像与 MD5 校验下载，保留原始文件名
ota download "<官方链接>" --mirror "<官方备用镜像直链>" --md5 "<期望MD5>" -o ./downloads --original-name

# 提高并发分段数以适配单连接限速的 CDN
ota download "<官方链接>" --segments 40 -o ./downloads

# 单独校验本地文件（省略 --md5 / --sha256 时仅计算并输出哈希）
ota verify "./downloads/example.zip" --md5 "<期望MD5>"
ota verify "./downloads/example.zip" --sha256 "<期望SHA256>"
```

下载相关说明：

- `--segments N` 指定并发 TCP 连接数（默认 `4`）。部分 CDN 对单连接限速时，适当提高并发数（如 `16`~`40`）可提升吞吐；若出现连接超时或限流，可降低并发数，重跑相同命令即可断点续传。
- 布尔开关选项（如 `--json`、`--probe`、`--force`、`--original-name`、`--refresh`、`--all`）均为纯开关参数，直接指定选项名即可生效，无需附加布尔取值。

### 6. 查看与抽取 payload 分区（远程按需拉取，无需下载整包）

```bash
# 查看分区列表（仅读取远端包元数据与 manifest）
ota parts "<downloadCheck 链接或 zip 直链>"

# 按需抽取指定分区
ota extract "<downloadCheck 链接或 zip 直链>" --partitions boot,init_boot -o ./extracted

# 结合最近一次查询的 package id 抽取分区
ota parts --package-id <package_id>
ota extract --package-id <package_id> --all -o ./extracted
```

### 7. 本地状态与环境诊断

```bash
ota doctor                # 检查运行目录、Python 环境与适配器注册状态
ota cache                 # 查看查询缓存统计（加 --clear 清空）
ota history --limit 10    # 查看最近的本地查询与操作记录
ota config --json         # 输出当前生效的配置与路径
```

## 开发与测试

```bash
# 运行离线测试套件（全部使用 mock 数据，不访问真实 OTA 接口）
python -m pytest

# 代码风格检查
python -m ruff check src tests scripts

# 离线幂等重建内置机型目录（纯标准库，读取 data/sources 快照）
python scripts/build_catalog.py

# （可选，需联网）重新采集并核验内置最新全量包快照 data/latest_snapshot.json
python scripts/build_latest_snapshot.py --help
```

`scripts/live_download_test.py` 是一个**手动联网的大文件下载与断点续传测试脚本**（默认查询小米 `houji` CN 包并测试中断恢复）。该脚本在独立的隔离目录 `var/live_dl_test_*` 下运行并在结束时自动清理临时数据，仅在需要联网验证下载器行为时手动执行。

## 目录结构

```text
OtaAtlas/
├─ pyproject.toml              # 包元数据、依赖与命令行入口配置
├─ requirements.txt            # 运行依赖
├─ requirements-dev.txt        # 测试 / lint 依赖
├─ config.example.toml         # 配置模板（复制为 config/config.toml 后生效）
├─ .env.example                # 环境变量参考模板
├─ src/
│  └─ ota_atlas/
│     ├─ cli/main.py           # Typer CLI（query/search/resolve/download/verify/parts/extract 等）
│     ├─ core/                 # 数据模型、注册表、机型目录、最新包定位（latest.py）、查询/解析/命名服务
│     ├─ adapters/             # oplus（OPPO/一加/realme）与 xiaomi（Xiaomi/Redmi）适配器
│     ├─ download/             # 分段并发下载、断点续传、镜像切换与哈希校验
│     ├─ infra/                # 配置、HTTP 传输、限速、SQLite 缓存 Store、日志脱敏、远程 zip 读取
│     └─ payload/              # payload manifest 解析与本地/远程分区抽取
├─ data/                       # 公开机型目录 JSON、内置已核验最新全量包快照与公开来源快照
├─ docs/                       # 协议说明与客户端接入契约
├─ scripts/                    # 目录构建脚本与手动联网测试脚本
└─ tests/                      # 离线单元测试与合成测试夹具
```

## 隐私与安全设计

- **不采集真实设备标识**：欧加 `/update/v6` 请求头中的 `deviceId` 为每次请求随机生成的 64 位匿名标识，请求体 `deviceId` 为全零值；不读取或发送 IMEI、序列号、MAC、DUID 等设备标识。
- **公开协议常量**：代码中的加密公钥与请求常量均来自厂商公开客户端或公开协议实现，用于访问公开免登录接口，不涉及任何用户私密账号凭据（协议细节见 `docs/protocol-notes.md`）。
- **日志与存储脱敏**：`src/ota_atlas/infra/redact.py` 在写入日志前替换 `sign`、`Signature`、`token`、`s`、`t` 等 URL 参数值与 `Authorization` 请求头；`ota resolve` 的历史记录仅保存脱敏后的 URL。本地 `var/ota.db` 与 `logs/ota.log` 默认保存在运行目录内并已被 Git 忽略；对外分享日志文件前建议先确认内容已脱敏。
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
