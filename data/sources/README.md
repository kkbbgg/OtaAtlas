# 公开数据源快照（用于生成机型目录）

快照日期：2026-12-28。仅供离线、可重复地运行 `scripts/build_catalog.py` 生成 `data/catalog/*.json`。

| 目录/文件 | 来源 | 说明 |
|---|---|---|
| `mobilemodels/mm_oneplus.md`、`mm_oneplus_en.md`、`mm_oppo_cn.md`、`mm_oppo_global_en.md`、`mm_realme_cn.md`、`mm_realme_global_en.md` | GitHub `gatieme/MobileModels`（`brands/` 目录，抓取时 commit `9932e49f1e86...` 目录列表） | 型号代码 ↔ 市场名称对照；文件名以 `mm_` 前缀保存，内容原样未改 |
| `arb_device_metadata.json` | GitHub `Bartixxx32/OnePlus-antirollchecker` 的 `config.py` 中 `DEVICE_METADATA`（仅提取 `name` 与 `models` 字段） | 一加及部分 OPPO 机型各区域型号代码与系列名 |
| `oplusrom_link_paths.txt` | GitHub `chlink2025/oplusrom` 仓库 `links/` 下的文件名列表（GitHub API tree，未截断，531 个 txt） | 文件名前缀为 OTA 型号代码（如 `PJX110`），用于补充/合并代号与地区 |

注意：
- 这些都是公开社区整理的资料，不保证 100% 覆盖或实时准确；目录 JSON 中每条记录保留 `source` 字段。
- 型号代码 ≠ 内部 board codename：一加/OPPO/realme 的 `codename` 字段存的是用于 OTA 查询/命名的**型号代码**（如 `PJX110`、`CPH2653`、`RMX3706`），board codename（如 `fussi`）放在 `aliases` 中；小米 `codename` 为代号（如 `houji`）。
- `oneplus.md` 中部分早期机型名称为“一加手机 ...”而非现代“一加 ...”，英文 `primary_name` 优先取英文数据源（`oneplus_en.md`）或人工整理种子。
- 另有 `../catalog_curated_seeds.json`（18 条人工核实的优先种子，独立保存以保证 `scripts/build_catalog.py` 多次运行幂等，结果哈希不变）。
- 重建命令（纯标准库、离线）：`.venv\Scripts\python.exe scripts/build_catalog.py`。当前产物共 1245 条：OPPO 511、OnePlus 180、realme 327、xiaomi.json 227（含 redmi 条目）。
