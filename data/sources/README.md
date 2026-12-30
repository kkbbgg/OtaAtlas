# 公开数据源快照（用于生成机型目录）

快照日期：2026-12-30。用于运行 `scripts/build_catalog.py` 离线、可重复地生成 `data/catalog/*.json`（生成过程纯本地、幂等）。

| 目录/文件 | 来源 | 说明 |
|---|---|---|
| `mobilemodels/mm_oneplus.md`、`mm_oneplus_en.md`、`mm_oppo_cn.md`、`mm_oppo_global_en.md`、`mm_realme_cn.md`、`mm_realme_global_en.md` | GitHub `KHwang9883/MobileModels`（`master` 分支 `brands/` 目录） | 型号代码 ↔ 市场名称对照；文件名以 `mm_` 前缀保存，内容原样未改（原上游 `gatieme/MobileModels` 已停止更新，现切换到持续维护的分支） |
| `arb_device_metadata.json` | GitHub `Bartixxx32/OnePlus-antirollchecker` 的 `config.py` 中 `DEVICE_METADATA`（仅提取 `name` 与 `models` 字段） | 一加及部分 OPPO 机型各区域型号代码与系列名 |
| `oplusrom_link_paths.txt` | GitHub `chlink2025/oplusrom` 仓库 `links/` 下的文件名列表（GitHub API tree，未截断，533 个 txt） | 文件名前缀为 OTA 型号代码（如 `PJX110`），用于补充/合并代号与地区 |

注意：
- 这些都是公开社区整理的资料，不保证 100% 覆盖或实时准确；目录 JSON 中每条记录保留 `source` 字段。
- 型号代码 ≠ 内部 board codename：一加/OPPO/realme 的 `codename` 字段存的是用于 OTA 查询/命名的**型号代码**（如 `PJX110`、`CPH2653`、`RMX3706`），board codename（如 `fussi`）放在 `aliases` 中；小米 `codename` 为内部代号（如 `houji`、`venice`）。
- `oneplus.md` 中部分早期机型名称为“一加手机 ...”而非现代“一加 ...”，英文 `primary_name` 优先取英文数据源（`oneplus_en.md`）或人工整理种子。
- 另有 `../catalog_curated_seeds.json`（47 条人工核实的优先种子：一加 17、OPPO 9、realme 4、小米 15、红米 2，含最新发布机型与中文别名），独立保存以保证 `scripts/build_catalog.py` 多次运行幂等，结果哈希不变。中文检索别名会自动派生带空格与去空格两种形式。
- 重建命令（纯标准库、离线）：`.venv\Scripts\python.exe scripts/build_catalog.py`。当前产物共 **1,348** 条：OPPO 573、OnePlus 199、realme 349、xiaomi.json 227（含 Redmi 条目）。

## 内置最新全量包快照 `../latest_snapshot.json`

- 由 `scripts/build_latest_snapshot.py` 联网核验生成（**生成脚本需联网；日常使用内置快照定位完全离线读取本地文件**）：
  - 欧加（OPPO / 一加 / realme）条目：社区公开索引候选与官方公开 OTA 接口返回的候选，经过 HTTP Range 读取远程 zip 包内 `META-INF/com/android/metadata` 核对机型后入库，链接统一采用长期可复用的官方 `downloadCheck` 入口；
  - 小米 / Redmi 条目：取自 `XiaomiFirmwareUpdater/miui-updates-tracker` 的公开 `latest.yml`，仅保留 `Stable` 分支、`Recovery` 方式、官方 `*.miui.com` 域名且版本号为国行 `CNXM` 后缀的最新稳定版整包，经官方 CDN 1 字节 Range 探测验证可用性。
- 快照中不包含任何用户私有票据或个性化链接，所有链接均可公开获取。
- 当前随仓库提供的快照规模（2026-12-30 核验生成）：共 **298 款**国行机型——欧加 139 款（OnePlus 32、OPPO 61、realme 46），小米/Redmi 159 款。精确统计可随时查阅文件内的 `stats` 字段。
