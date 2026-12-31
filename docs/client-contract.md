# 客户端接入契约

> 契约版本：v1。本文件定义数据模型、JSON 输出结构、错误格式与目录 Schema，供 CLI 以及后续 HTTP 服务、桌面或移动端客户端共同遵循。
> 在契约版本不变的前提下字段只增不减；破坏性变更须升级契约版本号。

## 1. 可复用的核心入口

| 模块 | 入口 | 说明 |
|---|---|---|
| `core.runtime` | `build_runtime(settings=None) -> Runtime` | 组装 settings / Store / HttpTransport / registry / catalog / query / resolver / naming |
| `core.catalog` | `CatalogService.search(query=None, brand=None, region=None, series=None, limit=None)` | 统一机型搜索与筛选（各客户端共用） |
| `core.catalog` | `CatalogService.find_candidates(query, brand=None, region=None, limit=10) -> list[DeviceCandidate]` | 模糊机型匹配，返回 `{entry, score, tier, exact, matched_text}` |
| `core.latest` | `LatestPackageResolver(rt).resolve_latest(...) -> LocatedPackage` | 按机型定位最新全量包（实时索引 → 快照+官方补查 → 官方直查），核验官方链接 |
| `core.latest` | `LatestPackageResolver(rt).list_versions(...) -> tuple[list[VersionListItem], list[str]]` | 只读列出收录版本与官方链接（绝不下载 ROM） |
| `core.services` | `QueryService.search(DeviceQuery, use_cache=True, refresh=False)` | 官方查询（缓存 + 历史 + last_query） |
| `core.services` | `ResolveService.resolve_text(link)` / `resolve_package(pkg)` | 动态链接解析 / 直链过期重解析；`resolve_text` 先经 `normalize_link_input` 还原粘贴中的折行/引号/边框再交给域名白名单匹配 |
| `core.link_input` | `normalize_link_input(raw) -> tuple[str, bool]` | 清洗粘贴的链接文本（拼接硬换行、去引号/边框/命令前缀），返回 `(清洗后文本, 是否发生内容级整理)`；不做域名放行 |
| `infra.clipboard` | `read_clipboard_text()` / `set_clipboard_text(text)` | 跨平台系统剪贴板读写（Windows 原生 `CF_UNICODETEXT`，Linux/macOS 走 `pbcopy`/`wl-copy`/`xclip`/`xsel`）；失败抛 `ClipboardError`（`code = "clipboard_error"`） |
| `core.services` | `NamingService.plan_for_package(pkg)` / `plan_for_link(resolved, source_link, re_resolve)` | 生成友好文件名或回退原文件名 |
| `download.downloader` | `Downloader.download(..., naming_plan=plan)` | 分段下载、断点续传、校验、命名回退 |
| `payload.source` | `open_payload_from_remote/local(...)` → `OpenedPayload` | 打开全量包 payload（远程 Range / 本地 zip） |
| `payload.extractor` | `PayloadExtractor.partitions()` / `extract(name, dest_dir, force=False)` | 分区列表 / 按需抽取与校验 |

## 2. 错误与退出码

- CLI 错误（`--json` 模式）：

```json
{"ok": false, "error": {"code": "invalid_query", "message": "...", "hint": "...", "details": {}}}
```

- 错误码：`invalid_query`、`latest_lookup_failed`、`unsupported_capability`、`not_found`、`upstream_error`、`network_error`、`rate_limited`、`resolve_error`、`link_expired`、`download_error`、`insufficient_space`、`checksum_mismatch`、`config_error`、`clipboard_error`、`unexpected_error`。
- 退出码：`0` 成功；`1` 业务/校验/定位失败；`2` 用法错误（互斥参数同时指定、缺少必填参数等）；`130` 用户取消（`Ctrl+C` 中断）。
  - 注：交互式终端中用户在机型确认提示处输入 `n` / `q` 主动取消时，CLI 输出“已取消操作”并以退出码 `1` 结束（`typer.Exit(1)`），避免脚本误将取消视为成功继续执行。

## 3. CLI `--json` 输出结构

| 命令 | 顶层结构 |
|---|---|
| `brands --json` | `[{adapter_id, brands[], capabilities[], display_name, description, catalog_entries}]` |
| `devices ... --json` | `[{brand, codename, primary_name, names[], aliases[], series, year, regions[], source, source_url, updated_at}]` |
| `query ... --json`（`search` 为隐藏兼容别名） | `QueryResult {packages: OtaPackage[], cached, fetched_at, adapter_id, warnings[]}` |
| `resolve <link> --json` | `ResolveResult {resolved: ResolvedLink, adapter_id, brand, kind}`（`resolve -c --copy --json` 时顶层额外包含 `"clipboard_copied": true`） |
| `download ... --json` | `DownloadResult`（见下）；`--probe --json` 时为 `{status, host, total_size, accept_ranges, etag, last_modified}` |
| `verify <file> --json` | `VerifyResult {path, size_bytes, md5, sha256, expected_md5, expected_sha256, ok, mismatches[]}` |
| `parts ... --json` | `{source, source_mode, meta, block_size, manifest_size, partition_count, partitions: PartitionInfo[]}` |
| `extract ... --json` | `{source, source_mode, output_dir, results: ExtractResult[], skipped_unsupported[]}` |
| `download --device X --list-versions [--limit N] [--save-links FILE] [--copy 序号] [--json]` | `{ok: true, device: {brand, model_code, display_name, chinese_name, region}, recommended_version, count, versions: VersionListItem[], notes[], saved_links_file?, copied_index?, copied_version?, copied_url?}`（纯只读，不下载；`--limit` 默认 20，`0` 为全部；`--copy 序号` 把对应版本链接写入系统剪贴板并附 `copied_index`、`copied_version`、`copied_url`，若与 `--save-links` 同用也包含 `saved_links_file`；`--pick` 为交互模式、不可与 `--json` 同用；欧加列表支持 `downloadCheck` 及不带过期签名的官方 `*.allawnfs.com` / `*.allawnos.com` / `*.allawnofs.com` 直链） |
| `history --json` | `[{id, created_at, kind, brand, model, region, branch, version, summary}]` |
| `cache --json` | `{total, valid, expired}` 或 `{cleared}` |
| `config --json` | 生效配置（含 `_effective` 绝对路径） |
| `doctor --json` | `{version, python{executable, version, prefix, base_prefix, in_venv}, env[], paths{}, adapters[]}` |

`--device` 模式附加字段（仅传入 `--device` 时出现，原有字段保持不变）：
- `download`（含 `--probe --json`）/ `parts` / `extract` 的 JSON 结果会额外包含 `"located": LocatedPackage`；`download --device ... --extract p1,p2` 还会包含 `"extract_results": ExtractResult[]`。
- `LocatedPackage` 字段：`brand, adapter_id, model_code, display_name, chinese_name, region, source_url, version_label, ota_version, size_bytes, md5, origin_type, origin_detail, index_attempted, index_status, official_refresh_attempted, official_refresh_status, notes[]`。
- `VersionListItem` 字段：`version_label, url, size_bytes, region, source, recommended`。

### 3.1 `OtaPackage`

`id, brand, sub_brand, model_code, device_name, region, branch, os_version, ota_version, android_version, security_patch, publish_time, size_bytes, md5, sha256, package_type, format, filename, download_url, mirror_urls[], source, fetched_at, expires_at, notes, extra{}`

补充约定：
- 小米 `extra`：`security_patch_source`（`package_metadata`）、`publish_time_source`（`cdn_last_modified` 或 `package_build_timestamp`）、`package_build_time`；`expires_at` 恒为 `null`（签名 URL 的 `t` 是签名时间戳，不是过期时间）。补全失败时 `extra.metadata_enrichment_error` 记录异常类型，不影响查询成功。
- 欧加 `extra`：`query_profile`（cn/in/gl/eu/sg）、`query_model`（实际使用的型号，如印度自动补 `IN` 后缀后的 `CPH2649IN`）、`nv_carrier`。欧加 `region` 返回展示用地区（`cn` / `in` / `global` / `eu` / `sg`）。
- 欧加 `model_code` 是用户输入的型号（查询参数），实际请求型号看 `extra.query_model`。

### 3.2 `DownloadResult`（含命名回退字段）

`path, filename, bytes_downloaded, total_bytes, md5, sha256, verified, resumed, attempts, elapsed_seconds, url, original_filename, requested_filename, naming_mode, naming_fallback, naming_fallback_reason, downloaded_from_host`

- `mirror_urls`（`Downloader.download` 参数）与 CLI `--mirror`（可重复）支持备用镜像；主链接失败（网络/5xx/校验失败/链接过期重解析失败）自动切换下一个镜像，成功后 `downloaded_from_host` 记录实际使用的下载域名。

- `naming_mode`: `friendly` | `original` | `fallback_original`
- `naming_fallback=true` 表示文件名已回退为原始文件名，调用端可据此展示提示；`naming_fallback_reason` 为机器可读原因（`conflict`、`missing_device_name`、`metadata_unavailable`、`rename_failed:PermissionError`、`conflict; original_collision` 等），用 `core.naming.humanize_fallback_reason()` 转中文。

### 3.3 `PartitionInfo` / `ExtractResult`

- `PartitionInfo {name, size, sha256, ops_count, op_types{}, extractable, reason}`
- `ExtractResult {partition, path, size_bytes, sha256, verified, skipped, source_mode, elapsed_seconds}`

## 4. `--device` 机型输入与非交互确认契约

- **来源互斥**：`download` 的 `target`（位置参数链接）/ `--package-id` / `--device` / `--clipboard`（`-c`）必须且只能提供一个（`parts` / `extract` 无 `-c`，仍为前三者三选一），否则退出码 `2`（`BadParameter`）。`--list-versions` 必须与 `--device` 搭配且不能同时传链接、`--package-id` 或 `-c`；`--limit`（`0` 表示全部，负数报错）、`--save-links`、`--copy 序号`、`--pick` 仅在搭配 `--list-versions` 时有效（`-o` 仍保留给 `--output-dir`；`--pick` 不可与 `--json` 同用）。
- **`resolve` 输入互斥**：位置参数 `link` 与 `-c` / `--clipboard` 必须且只能传一个，否则退出码 `2`；`--copy` 为布尔开关。剪贴板为空时返回退出码 `1` 与 `invalid_query`；剪贴板读写失败返回退出码 `1` 与 `clipboard_error`。
- **`--brand` 与 `--region` 校验规则**：
  - `--brand` 仅接受 `oppo / oneplus / realme / xiaomi / redmi`（不区分大小写），非法值返回退出码 `1` 与 `invalid_query`；若 `--brand` 与精确匹配的已知机型品牌冲突（小米/红米子品牌互通除外），同样返回 `invalid_query`，不强行改标查询。目录未收录型号代码兜底时，`RMX*` 判为 `realme`、`CPH*` 判为 `oppo`、纯代号默认 `xiaomi`，若传入合法 `--brand` 则优先采用用户指定品牌。
  - `--region`（支持 `-r`）未显式指定时：目录候选先按 `cn` 国行查找，无国行候选时再回退全部地区候选并采用条目 `regions[0]`；显式传入 `--region` 时严格按指定地区过滤与查询。
- **确认决策**（调用 `CatalogService.find_candidates` 后）：
  1. 唯一精确匹配（`exact=True` 且无并列同分精确候选）：直接采用；
  2. 模糊匹配（`exact=False`）或多候选并列精确匹配：
     - 交互式 TTY（`sys.stdin.isatty()` 且非 `--json`）：展示候选标准机型表格并提示确认或输入序号，用户取消退出码 `1`；
     - 非交互（非 TTY）或 `--json` 模式且未加 `--yes`：不读取 stdin、不挂起，返回退出码 `1`、错误码 `invalid_query`，`error.details.candidates` 包含 `[{primary_name, codename, brand, exact}]`；
     - 传 `--yes`：跳过询问直接采用首选候选（按分数与地区优先级排序第 1 项）。
  3. `--list-versions`：纯只读，跳过确认，使用首选候选并在人类可读输出中列出其它相近候选提示。

## 5. 机型目录 schema（`data/catalog/<brand>.json`）

```json
{
  "brand": "oneplus",
  "version": 1,
  "updated_at": "2026-12-28",
  "source": "公开资料说明",
  "entries": [
    {
      "brand": "oneplus", "codename": "PJX110", "primary_name": "OnePlus Ace 3 Pro",
      "names": ["OnePlus Ace 3 Pro", "一加 Ace 3 Pro"], "aliases": ["Ace 3 Pro", "一加Ace3Pro"],
      "series": "Ace", "year": 2024, "regions": ["cn"],
      "source": "公开来源说明", "source_url": null, "updated_at": "2026-12-28"
    }
  ]
}
```

- `primary_name` 必须是英文主名（ASCII，用于下载文件命名）；`names`/`aliases` 可含中文用于搜索。
- 对一加/OPPO/realme，`codename` 字段存放用于 OTA 查询的**型号代码**（如 `PJX110`、`CPH2649`、`RMX3706`），board codename（如 `corvette`）在 `aliases` 中；小米存代号（如 `houji`）。
- `regions` 为空表示“未标注/多地区”，`--region` 过滤时不会被排除；非空则严格匹配。
- 同品牌文件内 `codename` 唯一；`by_codename` 会先精确匹配，再去除 `_global` / `_eea_global` 等后缀重试。
- `search` 排序优先级：完全匹配代号/主名 > 精确名称/别名 > 名称中连续包含查询短语 > 名称/别名逐词命中 > 含代号命中的泛匹配。

## 6. HTTP API 设计草案（规划中，尚未实现）

| 方法与路径 | 对应服务 | 备注 |
|---|---|---|
| `GET /api/brands` | registry + catalog.counts | 品牌、能力、目录条目数 |
| `GET /api/devices?brand=&q=&region=&series=&limit=` | `CatalogService.search` | 筛选/搜索 |
| `POST /api/query` | `QueryService.search` | body = DeviceQuery |
| `POST /api/resolve` | `ResolveService.resolve_text` | body = `{link}` |
| `POST /api/download` | Downloader + NamingService | 创建下载任务，返回 `job_id` |
| `GET /api/jobs/{id}` / `GET /api/jobs/{id}/events` | 任务状态 | 轮询或 SSE 进度 |
| `GET /api/parts` / `POST /api/extract` | payload.source / extractor | 远程按需抽取，返回进度与结果 |

约束：默认仅监听 `127.0.0.1`；局域网访问需显式开启并加 token；下载/抽取目录限定在配置的输出目录（默认项目内 `downloads/`、`extracted/`）下；
所有文件操作做路径穿越校验；`download` 任务在服务端完成，浏览器通过后端下载以保留友好文件名与断点续传能力。
移动端建议优先采用 PWA 或瘦客户端形式调用后端接口，避免在移动端内嵌 Python 运行时。

## 7. GUI 交互流程建议（规划中）

品牌页签 → 搜索/筛选（系列、年份、地区）→ 选机型 → 选地区/分支 → 手动输入当前版本串（带“如何查看版本”帮助与格式校验）→
结果卡片（版本、系统、Android、补丁、大小、哈希、备注）→ 操作：复制直链 / 解析 / 下载 / 抽取分区。
另保留“粘贴官方链接”页签（ColorOS 17 等官方查询不直接返回的包，通过 downloadCheck 链接解析/抽取）。
