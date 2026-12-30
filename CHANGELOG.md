# Changelog

本项目的所有重要变更记录在此文件中。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Changed

- 将 `ota query` / `ota search` 的 `-v/--version` 参数标记为命令行必填选项（帮助信息中显示 `[required]`），与 `--brand`、`--model` 行为保持一致；遗漏时在参数解析阶段按用法错误（退出码 2）明确提示。

### Fixed

- 修复设置 `OTA_ATLAS_HOME` 指向未包含 `data/` 的目录时，内置机型目录（`data/catalog`）与小米设备清单（`data/xiaomi_devices.json`）被错误解析到空运行目录，导致 `ota devices` 返回空列表、小米机型映射缺失及下载友好命名退化为原始哈希文件名的问题。只读机型数据现在与可写运行根目录解耦，同时保留在 `OTA_ATLAS_HOME` 下显式部署非空 `data/` 作为覆盖数据源的优先级。
- 收紧机型目录完整性测试断言（按磁盘 JSON 条目总数精确核对），自动隔离外部环境传入的 `OTA_ATLAS_HOME`，并补充空运行根与显式数据覆盖优先级的离线回归测试。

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
