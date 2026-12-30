# 协议说明与接口笔记

> 本文记录各品牌公开 OTA 接口的请求端点、加密方式、字段含义与已知边界。
> 所有接口均为厂商公开服务，本文不包含任何有效签名直链、令牌或真实设备标识；示例中的型号与版本串仅用于说明协议格式与映射关系。

## 1. 小米 / Redmi（miotaV3，公开稳定版）

### 1.1 端点

| 区域 | Host | Path |
|---|---|---|
| 中国大陆（CN） | `https://update.miui.com` | `/updates/miotaV3.php` |
| 国际（非 CN） | `https://update.intl.miui.com` | `/updates/miotaV3.php` |

两个域名在 `s=1` 公开通道下返回的数据结构一致。

### 1.2 请求

- 方法：`POST`，`Content-Type: application/x-www-form-urlencoded`。
- 表单字段：
  - `q`：AES-128-CBC/PKCS#7 加密后的 JSON，经 URL-safe Base64 编码。
  - `t`：服务令牌；公开通道为空字符串。
  - `s`：`1` = 公开稳定版（免登录）；`2` = 需小米账号登录（本项目仅实现 `s=1` 通道）。
- 加密参数（官方客户端免登录通道使用的固定协议常量）：key `miuiotavalided11`，IV `0102030405060708`。
- 明文 JSON 字段：

| 字段 | 含义 | 示例 |
|---|---|---|
| `b` | 分支 | `F`（公开稳定版；开发版为 `X`，本项目不支持） |
| `c` | Android 版本 | `15.0` |
| `d` / `p` / `pn` | `codeNameExt` | 国行 `houji`；国际 `houji_global`；欧版 `houji_eea_global` |
| `f` | 固定值 | `1` |
| `id` | 用户 ID | 公开通道为空 |
| `l` | 语言 | `zh_CN` / `en_US` |
| `ov` | 当前版本串（大写） | `OS2.0.5.0.VNCCNXM` |
| `r` | 区域码 | `CN` / `MI`（Global）/ `EU` / `IN` 等 |
| `security` / `token` | 登录通道字段 | 公开通道为空 |
| `unlock` | 固定值 | `0` |
| `v` | 固定前缀 | `MIUI-<ov>` |
| `options.av` | Android ≥ 15 时附带 | `{"av":"9.3.7"}` |

- 区域后缀规则（`codeNameExt`）：`CN` 直接使用设备代号；其他地区使用 `代号 + 区域后缀`，如 `_global`、`_eea_global`、`_in_global`、`_id_global`、`_ru_global`、`_tr_global`、`_tw_global`、`_jp_global`、`_kr_global`、`_mx_global`、`_cl_global`、`_gt_global`、`_za_global`、`_lm_global`。
- Android 版本可从版本串末段首字母推断：`V=15.0`、`W=16.0`、`U=14.0`、`T=13.0`、`S=12.0`、`R=11.0`、`Q=10.0` 等。

### 1.3 响应

- 响应体为 Base64（MIME）编码密文，使用同一 key/IV 做 AES-CBC 解密后得到 JSON。
- 顶层字段：`AuthResult`、`CurrentRom`、`LatestRom`、`IncrementRom`、`CrossRom`、`FileMirror`、`GentleNotice`、`xmsUpdateInfo`、`Code`、`TraceId` 等。
- `LatestRom` 主要字段：`type`、`device`、`name`、`description`、`md5`、`codebase`、`branch`、`filename`、`filesize`、`version`、`changelog`、`bigversion`、`osbigversion`、`isBeta`、`isGov` 等。
- `filename` 携带签名查询串，例如 `houji-ota_full-OS2.0.215.0.VNCCNXM-user-15.0-<hash>.zip?t=<epoch>&s=<sig>`。其中 `t` 是**签名生成时间戳而非过期时间**，因此解析结果中的 `expires_at` 字段固定为 `None`；`s` 为签名值。
- `filesize` 是人类可读字符串（如 `6.0G`），按 1024 进制近似换算；精确字节数以 CDN 响应头 `Content-Length` 为准。

### 1.4 返回示例

| 查询参数 | 返回结果示例 |
|---|---|
| `houji` / `cn` / `OS2.0.5.0.VNCCNXM` | `OS2.0.215.0.VNCCNXM`，HyperOS 2.2，codebase 15.0，整包 MD5，`6.0G` |
| `houji_global` / `MI` / `OS2.0.4.0.VNCMIXM` | `OS2.0.206.0.VNCMIXM`，`6.0G` |

### 1.5 官方下载域名与镜像策略

针对同一签名 URL 在不同官方下载域名上的行为：

| Host | HEAD 响应 | Range 支持情况 |
|---|---|---|
| `https://superota.d.miui.com/{version}/{filename}` | `200`，返回 `Content-Length` | 支持分段下载，单连接吞吐取决于 CDN 限速策略 |
| `https://ultimateota.d.miui.com/...` | `200` | 支持分段下载 |
| `https://cdnorg.d.miui.com/...` | `200` | HEAD 正常，但在部分网络环境下大分段 Range GET 可能出现连接挂起或读取超时 |
| `https://bigota.d.miui.com/...` | `403` | 默认不采用 |

默认主链接使用 `superota`，备用镜像依次为 `ultimateota`、`cdnorg`。下载器支持镜像自动切换，在主链接超时或请求失败时自动尝试下一个可用镜像。当版本串与查询地区不匹配时，接口可能返回 `AuthResult=0` 但缺少 `LatestRom`，工具将其映射为“未查询到可用全量包”。查询结果中的 `size_bytes` 由 `filesize` 近似换算（`extra.size_is_approximate=true`），精确大小以 HEAD `Content-Length` 或下载完成后的 `total_bytes` 为准。

### 1.6 安全补丁 / 发布时间与边界

- 小米 miotaV3 接口响应本身不直接包含 `security_patch` / `publish_time` 字段。默认配置 `query.enrich_package_metadata = true` 会通过 HTTP Range 读取 zip 内的 `META-INF/com/android/metadata`（字段 `post-security-patch-level`，缺失时回退到 `payload_properties.txt` 的 `security_patch`）补全补丁日期，并读取 CDN HEAD 的 `Last-Modified` 作为 `publish_time`（`extra.publish_time_source = "cdn_last_modified"`）。若无 `Last-Modified`，则回退使用 metadata 中的 `post-timestamp` 构建时间（标记为 `"package_build_timestamp"`），同时在 `extra.package_build_time` 保留包内构建时间戳。
- 元数据补全失败不会影响查询主流程，工具会记录 `extra.metadata_enrichment_error` 并保持对应字段为 `None`；也可在 `config.toml` 中关闭 `query.enrich_package_metadata`。
- 范围限制：仅支持 `s=1` 公开稳定版通道，不包含需登录的 `s=2` 通道、开发版或内测版（`b=X` 或 `.DEV` 分支）；fastboot `.tgz` 线刷包不在 miota 接口返回范围内，不纳入查询。

## 2. 欧加体系（OPPO / 一加 / realme）

### 2.1 查询（`/update/v6`，国区与非国区）

- 国区端点：`POST https://component-ota-cn.allawntech.com/update/v6`。
- 加密握手：
  - 每次请求随机生成 32 字节 AES key 与 16 字节 IV，使用 AES-256-CTR 加密请求 JSON。
  - `protectedKey` 请求头格式：`{"SCENE_1":{"protectedKey": base64(RSA-OAEP-SHA1(base64(aes_key))), "version": "<ns 时间戳>", "negotiationVersion": "1615879139745"}}`；加密所用公钥为官方客户端内置的公开 RSA 公钥（见 `adapters/oplus/protocol.py`）。
  - 请求体格式：`{"params": "{\"cipher\":\"<b64>\",\"iv\":\"<b64>\"}"}`。
- 主要请求头：`language`、`newLanguage`、`androidVersion`、`colorOSVersion`、`romVersion`、`infVersion`、`otaVersion`（当前 OTA 版本串）、`model`（型号）、`mode`（`0`）、`nvCarrier`（国区默认 `10010111`）、`pipelineKey` / `operator`（`ALLNET`）、`companyId`、`version`（`2`）、`deviceId`（每次请求随机生成的 64 位大写字母数字匿名 ID）、`protectedKey`。
- 请求 JSON（AES 明文）字段：`mode=0`、`time`、`isRooted=0`、`isLocked=true`、`type=0`、`deviceId="0"*64`、`opex.check=true`、`isSuportPki=false`。
- 响应结构：外层为 `{"body":"<json string>","errMsg":"[traceId=...]","responseCode":200}`；将 `body` 解析为 JSON 得到 `{"cipher","iv"}` 后，使用同一 AES key 与响应 IV 做 CTR 解密。
- 常见 `responseCode`：
  - `2100`：未返回可用更新（版本串无效、无可用更新或通道受限），工具映射为 `NotFoundError`。当前版本串必须是真实存在格式的完整 OTA 版本（如 `RMX3706_11.A.36_0360_202305152136`），格式错误或虚构的版本串通常会返回 2100。
  - `2004`：通常表示当前版本已是最新，同样映射为 `NotFoundError`（`errMsg` 常包含 `artifactV1Result is empty`）。
- **升级链按“下一版本”返回**：例如一加 Ace 3 Pro（`PJX110`）从 `PJX110_11.F.15` 发起查询时，接口返回下一可用版本而非跨越多个大版本后的最新包；部分跨大版本的特定全量包（如 ColorOS 17 初始包 `PJX110_17.0.1.200(CN01)`）无法通过单次版本查询直接获得，可通过官方 `downloadCheck` 链接直接解析或下载，包内 `META-INF/com/android/metadata` 中的 `ota_version` 可用于核实内部版本号。

返回示例（realme GT Neo5 `RMX3706` / CN / `RMX3706_11.A.36_0360_202305152136`）：

- 返回版本 `RMX3706_11.A.48_0480_202311201335`（`RMX3706_13.1.0.118(SP01CN01)`），ColorOS 13.1.0，Android 13，安全补丁 `2023-10-05`，`publishedTime=1705331756699`，组件大小 `7549973765` 字节。
- 下载地址分布在 `*.allawnfs.com` 域名下（如 `gauss-compotacostauto-cn.allawnfs.com`、`gauss-componentotacostmanual-cn.allawnfs.com`），支持 HEAD 探测与 HTTP Range 分段请求。
- `componentPackets.md5` 与 `vabInfo.data.vab_package_hash` 相等，属于 **payload 数据哈希而非整包 zip 的 MD5**。因此工具将整包 `md5` 设为 `None`，把原值保存在 `extra.vab_package_hash`，并将 `payload_properties`（`FILE_HASH`、`FILE_SIZE`、`security_patch` 等）保存在 `extra` 中。

### 2.2 `downloadCheck` 链接解析

- 链接格式：`https://component-ota-cn.allawntech.com/downloadCheck?c=...&p=...&d=...&g=...&id=...&taste=0&supportDLTaste=0&mode=1&tr=auto&s=...`
- 解析方式：发送 `HEAD` 请求（禁止自动跟随重定向）并携带请求头 `userid: oplus-ota|`（末尾竖线不可省略）→ 返回 `302 Found`，响应头 `Location` 即为真实 CDN 直链。
- 重定向目标格式：`Location` 指向 `*.allawnfs.com` 下的带签名地址，查询参数包含 `sign`、`t`、`AWSAccessKeyId`、`Expires`、`Signature` 等；未携带 `userid` 请求头的请求通常直接返回 `200` 且不返回重定向 `Location`。
- 过期时间判定：以 `Expires`（十进制 Unix 时间戳，秒）为准；`t` 为十六进制签名时间戳（通常早于 `Expires` 一段时间），仅在缺少 `Expires` 参数时作为保守回退参考。
- CDN 直链响应：`HEAD` 正常返回 `200` 与 `Content-Length`，并声明 `accept-ranges: bytes` 支持分段下载。
- 直链有效期较短（通常 `Expires` 距签发时间为 600 秒）。下载器在探测或分段请求中遇到 `401 / 403 / 410` 状态时，会自动使用保存的原始 `downloadCheck` 链接重新解析获取新直链并继续下载（最多重试重解析 2 次）。
- 官方 CDN 域名白名单：`.allawnfs.com`、`.allawnofs.com`（非国区常见）、`.allawntech.com`、`.allawnos.com`。工具严格在官方域名内访问，不进行域名替换或绕过操作。

### 2.3 非国区查询配置

内置 `/update/v6` 区域配置（公钥对应公开协议实现中的区域参数，与 `negotiationVersion` 配套）：

| 配置 key | 用户 region 别名 | Host | language | 默认 nvCarrier | public_key_version | 支持情况 |
|---|---|---|---|---|---|---|
| `cn` | `cn` | `https://component-ota-cn.allawntech.com` | `zh-CN` | `10010111` | `1615879139745` | 已验证可用（如 `RMX3706`） |
| `cn_cmcc` | `cn_cmcc`、`cmcc` | 同上 | `zh-CN` | `10011000` | 同上 | 已内置配置（可用性视具体机型与运营商而定） |
| `in` | `in`、`india` | `https://component-ota-in.allawnos.com` | `en-IN` | `00011011` | `1615896309308` | 已验证可用 |
| `gl` | `gl`、`global`、`glo` | `https://component-ota-sg.allawnos.com` | `en-US` | `10100111` | `1615895993238` | 已验证可用 |
| `sg` | `sg`、`singapore` | `https://component-ota-sg.allawnos.com` | `en-SG` | `01011010` | `1615895993238` | 已内置配置（部分机型返回 2004，可用性因机型而异） |
| `eu` | `eu`、`europe` | `https://component-ota-eu.allawnos.com` | `en-GB` | `01000100` | `1615897067573` | 已内置配置（部分机型返回 2004 或 CDN 访问受限） |

区域适配规则：

- **印度 `in` 型号后缀规则**：部分印度版一加机型在接口中要求型号带 `IN` 后缀。例如 OnePlus 13 印度版基础型号 `CPH2649` 使用 `model=CPH2649` 查询返回 `2004`（`artifactV1Result is empty`），使用 `model=CPH2649IN` 则正常返回。工具在 `in` 区域遇到纯数字 `CPH\d+` 输入且首次返回 `2004/2100` 时，会自动追加 `IN` 后缀重试一次（实际使用的型号记录在 `extra.query_model`）。示例：`CPH2649` 配合版本 `CPH2649_11.A.45_0450_202503211524` 可查询到 `CPH2649_15.0.0.821(EX01)`（ColorOS 15.0.1，补丁 `2025-05-01`），下载域名为 `allawnofs.com`。
- **国际 `global` / `gl`（EX01）参数组合**：使用国际 `EX01` 包通道时，参数组合应为 `sg` Host + 对应公钥 + `en-US` + `nvCarrier=10100111`；若误用 `eu` Host 或默认的 `sg` carrier（`01011010`），会返回 `2004`。示例：`CPH2653` 配合 `CPH2653_11.A.45_0450_202503211525` 可查询到 `CPH2653_15.0.0.821(EX01)`。
- **运营商覆盖参数**：`--carrier` 选项可覆盖默认 `nvCarrier`（内部映射为 `query.carrier` → `nv_carrier`）。返回码 `2004` 且 `errMsg` 含 `artifactV1Result is empty` 表示无可用产物，常见原因包括版本/型号/区域不匹配或当前已是最新版本。

### 2.4 其他边界

- 未支持的功能：内测/招募/灰度/预览通道查询、降级包查询（需 DUID/SN/PrjNum 等设备专属标识）、`anti` 参数绕过及真实设备标识模拟。
- 区域支持现状：`cn`、`in`、`gl` 通道已在多款机型上验证可用；`eu`、`sg` 配置虽已内置，但对特定机型的可用性存在差异，遇到区域查询受限时建议直接通过官方 `downloadCheck` 链接解析或下载。

## 3. 合规边界

- 仅访问官方公开 OTA 域名，不绕过登录、付费、授权或风控机制。
- 不包含非公开接口抓取或密钥窃取逻辑，不伪造设备标识（`deviceId` 请求头为每次随机生成的匿名 ID，请求体 GUID 为全零值，不读取也不发送真实设备标识）。
- 不提供刷机操作引导；功能范围限于查询、链接解析、下载与完整性校验。
- 不分发固件；下载所得文件仅保存在本地运行目录。
- 日志与历史记录脱敏：不记录 URL 签名参数值（`sign`、`Signature`、`s`、`t` 等）、令牌或设备标识，链接历史仅保存脱敏形式。
- 内置请求限速与退避重试：查询默认间隔 3 秒、解析默认间隔 1 秒、同主机请求串行排队；查询缓存默认有效期 6 小时。

## 4. 参考来源（仅参考协议思路，代码为独立实现）

- `YuKongA/Updater-KMP`（Apache-2.0）：`RomInfoRepositoryImpl.kt`、`FetchRomInfoUseCase.kt`、`RomInfoMapper.kt`、`RomInfoHelper.kt`、`DeviceInfoHelper.kt`，以及 `device-list` 中的 `device.json`（小米机型代号目录原始快照保存于 `data/xiaomi_devices.json`）。
- `JerryTse-OSS/OPlus-Tracker`：`config.py` 中的区域公钥与参数配置说明。
- `chlink2025/oplusrom`：`downloadCheck` 链接格式与请求头说明、公开链接路径列表。
- `InoryS/RMX3706_ROM`：`downloadCheck` 示例与 CDN 域名格式说明。
- 机型目录数据源（原始快照保存于 `data/sources/`，说明见 `data/sources/README.md`）：`gatieme/MobileModels`（`brands/` 下各品牌中英文对照表）、`Bartixxx32/OnePlus-antirollchecker`（`config.py` 中的 `DEVICE_METADATA`）、`chlink2025/oplusrom`（链接文件名列表）。目录生成脚本为 `scripts/build_catalog.py`（支持离线、幂等执行）。

## 5. 已知限制与后续规划

- **非国区适配**：`eu`、`sg` profile 中部分机型与 `nvCarrier` 组合仍需持续验证；欧加接口返回的 `.ozip` 格式不在支持范围内。
- **下载后端**：当前内置基于 HTTP 的多线程分段下载器，暂未集成 aria2 等外部下载后端。
- **机型目录数据**：部分条目的字段（如个别中文别名组合格式、小米条目的 `regions` 区域标注）仍有完善空间，欢迎基于公开来源提交数据修正。
- **多形态客户端**：当前版本提供命令行工具（CLI）；HTTP API、Web 界面及桌面 GUI 处于设计规划阶段（接口与数据契约草案见 `docs/client-contract.md`）。

## 6. 全量包结构与命名元数据

以一加 Ace 3 Pro 全量包（版本 `PJX110_17.0.1.200(CN01)`，包大小约 9.23 GB）为例，说明 payload 结构解析与命名规则：

- **ZIP 条目结构**：包含 `META-INF/com/android/metadata`、`payload.bin`（采用 stored 无压缩存储，位于 zip 前部连续偏移处）、`payload_properties.txt`、`care_map.pb`、`metadata`、`metadata.pb`、`payload_metadata.bin` 等；大文件包使用 ZIP64 扩展目录（中央目录偏移超过 4 GiB）。
- **`META-INF/com/android/metadata` 关键字段**：`version_name`（显示版本，如 `PJX110_17.0.1.200(CN01)`）、`product_name`（产品型号 `PJX110`）、`pre-device`（内部代号）、`ota_version`（内部 OTA 版本串，如 `PJX110_11.H.11_...`）、`security_patch`（安全补丁日期）、`ota-property-files`（`payload.bin` 在 zip 内的偏移与长度索引）、`ota-type=AB`（A/B 无缝升级包）。
- **`payload.bin` 头部**：文件头魔数 `CrAU` + 版本号 `2` + `manifest_size` + `metadata_signature_size`；manifest 中 `block_size` 通常为 `4096`（扇区块大小）。
- **常见分区与操作类型**：典型 ColorOS 包包含 `boot`（约 192 MiB）、`init_boot`（8 MiB）等数十个逻辑分区。增量与全量 payload 中的 `install_operation` 常见类型为 `REPLACE`、`REPLACE_XZ`、`REPLACE_BZ`、`ZERO`（其中 `boot` 分区以 `REPLACE_XZ` 压缩块为主）。
- **数据块定位与校验**：操作目标位置使用 `dst_extents`（protobuf field 6，需按 `block_size` 换算为字节偏移），而非早期 payload v1 的单一 `dst_offset`；`data_sha256_hash`（field 8）校验的是 payload 中存储的压缩后数据块本身。
- **远程按需抽取机制**：`ota parts` 只需通过 HTTP Range 读取 ZIP64 目录、`META-INF/com/android/metadata` 与 `payload.bin` 头部和 manifest（合计通常仅数百 KB 网络流量），无需下载整包；`ota extract` 根据目标分区所有 `dst_extents` 计算需要拉取的数据块区间，仅下载对应分段并按块校验 `data_sha256_hash`。
- **友好命名元数据生成**：从 `version_name` 去除型号前缀（如去掉 `PJX110_`）得到版本字段；用 `product_name` 在本地机型目录中查询英文主名（如 `OnePlus Ace 3 Pro`）；地区由 CDN 域名特征或查询参数推断（如 `-cn` → `CN`）；最终按命名模板组合为 `OnePlus Ace 3 Pro (PJX110)_17.0.1.200(CN01)_CN.zip`。

## 7. 断点续传与完整性校验机制

下载器通过 `.part` 临时数据文件与同名 `.part.json` 分段状态文件实现可靠的断点续传，相关行为可通过手动联网脚本 `scripts/live_download_test.py` 在隔离目录中验证：

- **中断恢复**：下载进程被终止或网络连接中断后，重新执行相同命令会读取 `.part.json` 中已记录的分段进度，跳过已完成部分并从断点偏移继续下载（返回字段 `resumed=true`）。
- **完整性校验**：整包下载完成后，若接口返回了整包 MD5（如小米 `LatestRom.md5`）或用户显式传入了 `--md5` / `--sha256`，工具会计算本地文件哈希进行强校验（结果字段 `verified=true`）。若哈希不匹配，文件会被隔离标记为 `.bad` 后缀，防止误用损坏包；欧加接口仅提供 payload 哈希时 `verified` 为 `null`。
- **重复下载幂等性**：当输出目录中已存在同名完整文件时，再次执行相同命令会直接复用已有文件（不重复发起下载任务），重新计算哈希确认完整性后返回成功。
- **独立离线校验**：`ota verify <file> --md5 <值>` 或 `--sha256 <值>` 可对任意本地文件执行离线哈希比对，返回结构化的比对结果。
