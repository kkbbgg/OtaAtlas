# 客户端接入契约

> 契约版本：v1。本文件定义数据模型、JSON 输出结构、错误格式与目录 Schema，供 CLI 以及后续 HTTP 服务、桌面或移动端客户端共同遵循。
> 在契约版本不变的前提下字段只增不减；破坏性变更须升级契约版本号。

## 1. 可复用的核心入口

| 模块 | 入口 | 说明 |
|---|---|---|
| `core.runtime` | `build_runtime(settings=None) -> Runtime` | 组装 settings / Store / HttpTransport / registry / catalog / query / resolver / naming |
| `core.catalog` | `CatalogService.search(query=None, brand=None, region=None, series=None, limit=None)` | 统一机型搜索与筛选（各客户端共用） |
| `core.services` | `QueryService.search(DeviceQuery, use_cache=True, refresh=False)` | 官方查询（缓存 + 历史 + last_query） |
| `core.services` | `ResolveService.resolve_text(link)` / `resolve_package(pkg)` | 动态链接解析 / 直链过期重解析 |
| `core.services` | `NamingService.plan_for_package(pkg)` / `plan_for_link(resolved, source_link, re_resolve)` | 生成友好文件名或回退原文件名 |
| `download.downloader` | `Downloader.download(..., naming_plan=plan)` | 分段下载、断点续传、校验、命名回退 |
| `payload.source` | `open_payload_from_remote/local(...)` → `OpenedPayload` | 打开全量包 payload（远程 Range / 本地 zip） |
| `payload.extractor` | `PayloadExtractor.partitions()` / `extract(name, dest_dir, force=False)` | 分区列表 / 按需抽取与校验 |

## 2. 错误与退出码

- CLI 错误（`--json` 模式）：

```json
{"ok": false, "error": {"code": "invalid_query", "message": "...", "hint": "...", "details": {}}}
```

- 错误码：`invalid_query`、`unsupported_capability`、`not_found`、`upstream_error`、`network_error`、`rate_limited`、`resolve_error`、`link_expired`、`download_error`、`insufficient_space`、`checksum_mismatch`、`config_error`、`unexpected_error`。
- 退出码：`0` 成功；`1` 业务/校验失败；`2` 用法错误；`130` 用户取消。

## 3. CLI `--json` 输出结构

| 命令 | 顶层结构 |
|---|---|
| `brands --json` | `[{adapter_id, brands[], capabilities[], display_name, description, catalog_entries}]` |
| `devices ... --json` | `[{brand, codename, primary_name, names[], aliases[], series, year, regions[], source, source_url, updated_at}]` |
| `query` / `search`（别名）`... --json` | `QueryResult {packages: OtaPackage[], cached, fetched_at, adapter_id, warnings[]}` |
| `resolve <link> --json` | `ResolveResult {resolved: ResolvedLink, adapter_id, brand, kind}` |
| `download ... --json` | `DownloadResult`（见下） |
| `verify <file> --json` | `VerifyResult {path, size_bytes, md5, sha256, expected_md5, expected_sha256, ok, mismatches[]}` |
| `parts ... --json` | `{source, source_mode, meta, block_size, manifest_size, partition_count, partitions: PartitionInfo[]}` |
| `extract ... --json` | `{source, source_mode, output_dir, results: ExtractResult[], skipped_unsupported[]}` |
| `history --json` | `[{id, created_at, kind, brand, model, region, branch, version, summary}]` |
| `cache --json` | `{total, valid, expired}` 或 `{cleared}` |
| `config --json` | 生效配置（含 `_effective` 绝对路径） |
| `doctor --json` | `{version, python{executable, version, prefix, base_prefix, in_venv}, env[], paths{}, adapters[]}` |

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

## 4. 机型目录 schema（`data/catalog/<brand>.json`）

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

## 5. HTTP API 设计草案（规划中，尚未实现）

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

## 6. GUI 交互流程建议（规划中）

品牌页签 → 搜索/筛选（系列、年份、地区）→ 选机型 → 选地区/分支 → 手动输入当前版本串（带“如何查看版本”帮助与格式校验）→
结果卡片（版本、系统、Android、补丁、大小、哈希、备注）→ 操作：复制直链 / 解析 / 下载 / 抽取分区。
另保留“粘贴官方链接”页签（ColorOS 17 等官方查询不直接返回的包，通过 downloadCheck 链接解析/抽取）。
