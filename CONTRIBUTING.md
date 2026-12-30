# Contributing to OtaAtlas

感谢你对 OtaAtlas 的贡献！在提交 Issue 或 Pull Request 前，请阅读以下约定。

## 1. 开发环境搭建

需要 Python >= 3.11。建议在项目本地虚拟环境中安装开发依赖：

```powershell
# Windows
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.venv\Scripts\python.exe -m pip install -e .
```

```bash
# macOS / Linux
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m pip install -e .
```

## 2. 运行测试与代码检查

```bash
# 运行全部离线测试（默认不访问真实 OTA 接口）
python -m pytest

# 代码风格检查
python -m ruff check src tests scripts
```

提交 PR 时请确保 `pytest` 全部通过。CI（`.github/workflows/ci.yml`）会在 Ubuntu 与 Windows、Python 3.11/3.12 的 `.venv` 环境中运行测试。

## 3. 包结构与命名约定

- 项目展示名与仓库名：`OtaAtlas`；Python 包名与导入路径：`ota_atlas`（位于 `src/ota_atlas/`）。
- CLI 入口统一使用 `ota` 命令（`pyproject.toml` 中配置为 `ota = "ota_atlas.cli.main:app"`）。
- 子命令约定：`query` 与 `search` 为等价的查询子命令；新增或修改子命令时需同步更新 `README.md`、`docs/client-contract.md`（若涉及 JSON 契约）和 `tests/`。

## 4. 适配器与插件开发

- 所有品牌适配器继承 `ota_atlas.core.adapter.BrandAdapter`，保持 `api_version = 1`，统一通过内置限速与重试机制的 `ctx.http` 发起请求，不在适配器内单独创建 HTTP 客户端或直接调用 `sleep`。
- 第三方适配器插件通过 Python entry point 注册，entry point 组名为 **`ota_atlas.adapters`**：

```toml
[project.entry-points."ota_atlas.adapters"]
my_brand = "my_package.adapter:MyAdapterFactory"
```

- 新增品牌时请先明确区分“公开稳定版能力”与“需要登录/内测资格的能力”。本项目**不实现账号登录、不绕过风控/授权、不支持内测/开发版/灰度通道**。

## 5. 隐私与脱敏红线（PR 必查）

代码、测试、fixtures、文档、脚本及提交历史中均不应包含以下敏感信息：

- 真实 `downloadCheck` 参数值、带签名 CDN 直链、真实的 `Expires` / `sign` / `Signature` / `token` 值；
- Cookie、`Authorization` / `Bearer` Token、API Key、账号密码；
- 真实设备 IMEI、MAC、序列号、DUID、真实个人 `userId`（公开协议常量如 `userid: oplus-ota|` 除外，且须注明为公开协议常量）；
- 本机用户目录或本机开发盘的绝对路径，以及包含个人用户名/机器名的文件路径；
- 真实的 `var/ota.db`、`logs/*.log`、`.env` 或本地 `config/config.toml`。

测试 fixtures 请使用**合成的脱敏 mock 数据**（例如 `https://example.com/...`、零填充哈希、`MOCK_*` 占位符、`1700000000` 等示例时间戳），并在同步修改断言后运行 `pytest` 验证。

## 6. 提交 Pull Request

1. Fork 仓库并在自己的分支开发（建议分支名如 `feat/...`、`fix/...`、`docs/...`）。
2. 保持提交聚焦单一改动，补充或更新相应测试与文档。
3. 如有面向用户的行为变化，请在 `CHANGELOG.md` 的 `Unreleased` 小节记录。
4. 在 PR 描述中说明改动动机、验证方式，并确认未包含任何真实隐私或签名链接。
