"""Typer CLI for OtaAtlas: query (alias: search) / resolve / download / verify / parts / extract / history / cache / doctor."""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Optional

import typer
from loguru import logger
from rich import box
from rich.console import Console
from rich.markup import escape
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.table import Table

from .. import __version__
from ..adapters import build_default_registry
from ..core.errors import DownloadError, InvalidQueryError, OtaError, UnsupportedCapabilityError
from ..core.latest import LatestPackageResolver, LocatedPackage, VersionListItem
from ..core.link_input import normalize_link_input
from ..core.models import Capability, DeviceQuery, OtaPackage, brand_label
from ..core.naming import humanize_fallback_reason
from ..core.runtime import Runtime, build_runtime
from ..download.downloader import (
    MAX_CHUNK_SIZE,
    MIN_CHUNK_SIZE,
    Downloader,
    filename_from_url,
    normalize_proxy_url,
)
from ..download.verify import verify_file
from ..infra.clipboard import ClipboardError, read_clipboard_text, set_clipboard_text
from ..infra.config import AppSettings, load_settings
from ..infra.logging import setup_logging
from ..infra.redact import redact_url, url_for_log
from ..payload.source import OpenedPayload, open_payload_from_local, open_payload_from_remote
from .shell import launch_interactive_shell, shell_support_error

console = Console()
err_console = Console(stderr=True)

app = typer.Typer(
    name="ota",
    help="OtaAtlas：多品牌安卓设备官方 OTA 全量包查询、downloadCheck 直链解析与下载校验工具（OPPO / 一加 / realme / 小米 / Redmi）。",
    add_completion=False,
    no_args_is_help=True,
)

_CAP_LABELS = {Capability.SEARCH: "查询", Capability.RESOLVE: "解析", Capability.PACKAGE_INSPECT: "包检查"}


# --------------------------------------------------------------------- helpers
def _print_json(data: Any) -> None:
    if hasattr(data, "model_dump"):
        data = data.model_dump(mode="json")
    text = json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n"
    stream = sys.stdout
    # When piped or redirected to a file on Windows, sys.stdout defaults to the
    # locale codepage (gbk / cp1252), which produces non-UTF-8 JSON files that
    # standard parsers reject, or raises UnicodeEncodeError on cp1252. Emit UTF-8
    # bytes on non-TTY streams, while keeping native console writes on real TTYs
    # (WindowsConsoleIO writes UTF-16 via Win32) and StringIO/capsys-like objects.
    buffer = getattr(stream, "buffer", None)
    is_tty = bool(stream.isatty()) if hasattr(stream, "isatty") else False
    if buffer is not None and not is_tty:
        buffer.write(text.encode("utf-8"))
        buffer.flush()
    else:
        stream.write(text)


@contextmanager
def _guard(json_output: bool = False):
    try:
        yield
    except OtaError as exc:
        if json_output:
            _print_json({"ok": False, "error": exc.to_dict()})
        else:
            err_console.print(f"[bold red]错误：[/bold red]{escape(exc.message)}")
            if exc.hint:
                err_console.print(f"[yellow]提示：[/yellow]{escape(exc.hint)}")
        raise typer.Exit(code=1)
    except KeyboardInterrupt:  # pragma: no cover
        err_console.print("[yellow]已取消[/yellow]")
        raise typer.Exit(code=130)
    except (typer.Exit, typer.BadParameter):
        raise
    except Exception as exc:  # pragma: no cover - unexpected failure
        if os.environ.get("OTA_DEBUG"):
            raise
        logger.exception("unexpected error: {}", type(exc).__name__)
        if json_output:
            _print_json({"ok": False, "error": {"code": "unexpected_error", "message": f"{type(exc).__name__}: {exc}"}})
        else:
            err_console.print(f"[bold red]未预期错误：[/bold red]{escape(type(exc).__name__)}: {escape(str(exc))}")
            err_console.print("[dim]设置 OTA_DEBUG=1 可查看完整堆栈；日志位于 logs/ota.log[/dim]")
        raise typer.Exit(code=1)


def _runtime() -> Runtime:
    return build_runtime()


def _fmt_size(value: int | None) -> str:
    if value is None:
        return "-"
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.2f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{value} B"


def _fmt_dt(value: Any) -> str:
    if value is None:
        return "-"
    try:
        return value.strftime("%Y-%m-%d %H:%M:%S UTC")
    except AttributeError:
        return str(value)


def _short(text: str | None, width: int = 64) -> str:
    if not text:
        return "-"
    return text if len(text) <= width else text[: width - 1] + "…"


def _read_clipboard_link() -> str:
    """Read system clipboard text and clean it into a link candidate string."""
    raw = read_clipboard_text()
    cleaned, _ = normalize_link_input(raw)
    if not cleaned:
        raise InvalidQueryError(
            "剪贴板为空或不含文本内容",
            hint="请先在浏览器、聊天窗口或其它地方复制官方链接到剪贴板，或在命令行直接传入链接参数。",
        )
    return cleaned


def _clean_cli_link(raw: str, *, json_output: bool) -> str:
    """Normalize pasted link formatting and print a dim note when line wraps were fixed."""
    cleaned, changed = normalize_link_input(raw)
    if changed and not json_output:
        console.print("[dim]提示：已自动整理粘贴内容中的换行/多余字符，还原为完整链接。[/dim]")
    return cleaned


def _package_table(packages: list[OtaPackage]) -> Table:
    table = Table(box=box.SIMPLE_HEAVY, show_lines=False, header_style="bold cyan")
    table.add_column("package id", no_wrap=True)
    table.add_column("版本", overflow="fold")
    table.add_column("系统", overflow="fold")
    table.add_column("Android", no_wrap=True)
    table.add_column("补丁", no_wrap=True)
    table.add_column("大小", no_wrap=True, justify="right")
    table.add_column("格式", no_wrap=True)
    for pkg in packages:
        table.add_row(
            pkg.id,
            escape(pkg.ota_version),
            escape(pkg.os_version or "-"),
            escape(pkg.android_version or "-"),
            escape(pkg.security_patch or "-"),
            _fmt_size(pkg.size_bytes),
            pkg.format.value,
        )
    return table


@app.callback()
def _main_callback() -> None:
    """OtaAtlas 多品牌 OTA 工具入口（ota query / search / resolve / download）。"""
    try:
        settings = load_settings()
        setup_logging(settings)
    except Exception:  # pragma: no cover - never block --help
        pass


# ---------------------------------------------------------------------- brands
@app.command("brands")
def brands_cmd(json_output: bool = typer.Option(False, "--json", help="以 JSON 输出")) -> None:
    """列出已注册的品牌适配器与能力。"""
    with _guard(json_output):
        rt = _runtime()
        try:
            adapters = rt.registry.all()
            counts = rt.catalog.counts()
            if json_output:
                _print_json(
                    [
                        {
                            "adapter_id": a.adapter_id,
                            "brands": list(a.brands),
                            "capabilities": sorted(c.value for c in a.capabilities),
                            "display_name": a.display_name,
                            "description": a.description,
                            "catalog_entries": sum(counts.get(b, 0) for b in a.brands),
                        }
                        for a in adapters
                    ]
                )
                return
            table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan")
            table.add_column("Adapter", no_wrap=True)
            table.add_column("品牌", no_wrap=True)
            table.add_column("能力", no_wrap=True)
            table.add_column("目录", no_wrap=True, justify="right")
            table.add_column("说明", overflow="fold")
            for adapter in adapters:
                caps = " / ".join(_CAP_LABELS.get(c, c.value) for c in sorted(adapter.capabilities, key=lambda x: x.value))
                names = "、".join(brand_label(b) for b in adapter.brands)
                entries = sum(counts.get(b, 0) for b in adapter.brands)
                table.add_row(adapter.adapter_id, names, caps or "-", str(entries), escape(adapter.description or "-"))
            console.print(table)
        finally:
            rt.close()


# --------------------------------------------------------------------- devices
@app.command("devices")
def devices_cmd(
    brand: Optional[str] = typer.Argument(None, help="品牌：oppo / oneplus / realme / xiaomi / redmi（省略则列出全部）"),
    search: Optional[str] = typer.Option(None, "--search", "-s", help="按代号、英文名、中文名或别名搜索（空格分词，全部命中）"),
    region: Optional[str] = typer.Option(None, "--region", "-r", help="按地区过滤（目录中未标注地区的条目不会被过滤掉）"),
    series: Optional[str] = typer.Option(None, "--series", help="按系列过滤，例如 Ace / Find X / GT"),
    limit: Optional[int] = typer.Option(None, "--limit", "-n", help="最多显示条数"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """搜索/筛选内置机型目录（CLI 与未来 Web/桌面/Android 共用同一数据源）。"""
    with _guard(json_output):
        rt = _runtime()
        try:
            if brand:
                rt.registry.for_brand(brand)  # validate registered brand
            entries = rt.catalog.search(search, brand=brand, region=region, series=series, limit=limit)
            if json_output:
                _print_json([entry.model_dump(mode="json") for entry in entries])
                return
            if not entries:
                console.print("[yellow]没有匹配的机型。[/yellow]")
                console.print("[dim]可尝试减少筛选条件，或直接用 --model 输入机型代号（如 PJX110 / RMX3706 / houji）。[/dim]")
                return
            table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan")
            table.add_column("品牌", no_wrap=True)
            table.add_column("代号", no_wrap=True)
            table.add_column("英文主名", overflow="fold")
            table.add_column("别名/其他名称", overflow="fold")
            table.add_column("系列", no_wrap=True)
            table.add_column("年份", no_wrap=True)
            table.add_column("地区", no_wrap=True)
            for entry in entries:
                others: list[str] = []
                for n in [*entry.aliases, *entry.names]:
                    if n and n != entry.primary_name and "`" not in n and len(n) <= 48 and n not in others:
                        others.append(n)
                alias_text = " / ".join(others[:4]) + (" …" if len(others) > 4 else "") if others else "-"
                table.add_row(
                    entry.brand,
                    entry.codename,
                    escape(entry.primary_name),
                    escape(alias_text),
                    escape(entry.series or "-"),
                    str(entry.year or "-"),
                    ",".join(entry.regions).upper() if entry.regions else "-",
                )
            console.print(table)
            console.print(
                f"[dim]共 {len(entries)} 条（data/catalog/*.json，含公开社区 MobileModels/Updater-KMP/ARB 数据，详见各条目 source 字段）。[/dim]"
            )
        finally:
            rt.close()


# ----------------------------------------------------------------------- query
@app.command("query")
def query_cmd(
    brand: str = typer.Option(..., "--brand", "-b", help="品牌：oppo / oneplus / realme / xiaomi / redmi"),
    model: str = typer.Option(..., "--model", "-m", help="机型代号，例如 houji / PJZ110 / RMX3706"),
    region: str = typer.Option("cn", "--region", "-r", help="地区：小米 cn/global/eea/in...；欧加 cn/in/global/sg/eu（in/global 已实测）"),
    branch: str = typer.Option("stable", "--branch", help="分支：stable（公开稳定版）"),
    version: str = typer.Option(..., "--version", "-v", help="当前 OTA 版本串，例如 OS2.0.5.0.VNCCNXM 或 RMX3706_11.A.36_0360_202305152136"),
    android: Optional[str] = typer.Option(None, "--android", help="Android 版本（小米可省略，自动从版本串推断）"),
    carrier: Optional[str] = typer.Option(None, "--carrier", help="运营商/NV 标识（欧加 nvCarrier 可覆盖默认，如 00011011）"),
    refresh: bool = typer.Option(False, "--refresh", help="忽略缓存强制刷新"),
    no_cache: bool = typer.Option(False, "--no-cache", help="不读取缓存"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """查询官方公开稳定版全量包。"""
    _run_query(
        brand=brand,
        model=model,
        region=region,
        branch=branch,
        version=version,
        android=android,
        carrier=carrier,
        refresh=refresh,
        no_cache=no_cache,
        json_output=json_output,
    )


@app.command("search", hidden=True)
def search_cmd(
    brand: str = typer.Option(..., "--brand", "-b", help="品牌：oppo / oneplus / realme / xiaomi / redmi"),
    model: str = typer.Option(..., "--model", "-m", help="机型代号，例如 houji / PJZ110 / RMX3706"),
    region: str = typer.Option("cn", "--region", "-r", help="地区：小米 cn/global/eea/in...；欧加 cn/in/global/sg/eu（in/global 已实测）"),
    branch: str = typer.Option("stable", "--branch", help="分支：stable（公开稳定版）"),
    version: str = typer.Option(..., "--version", "-v", help="当前 OTA 版本串，例如 OS2.0.5.0.VNCCNXM 或 RMX3706_11.A.36_0360_202305152136"),
    android: Optional[str] = typer.Option(None, "--android", help="Android 版本（小米可省略，自动从版本串推断）"),
    carrier: Optional[str] = typer.Option(None, "--carrier", help="运营商/NV 标识（欧加 nvCarrier 可覆盖默认，如 00011011）"),
    refresh: bool = typer.Option(False, "--refresh", help="忽略缓存强制刷新"),
    no_cache: bool = typer.Option(False, "--no-cache", help="不读取缓存"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """ota query 的兼容别名（不在帮助列表展示，参数与行为与 query 完全一致）。"""
    _run_query(
        brand=brand,
        model=model,
        region=region,
        branch=branch,
        version=version,
        android=android,
        carrier=carrier,
        refresh=refresh,
        no_cache=no_cache,
        json_output=json_output,
    )


def _run_query(
    *,
    brand: str,
    model: str,
    region: str,
    branch: str,
    version: str,
    android: Optional[str],
    carrier: Optional[str],
    refresh: bool,
    no_cache: bool,
    json_output: bool,
) -> None:
    with _guard(json_output):
        rt = _runtime()
        try:
            query = DeviceQuery(
                brand=brand,
                model=model,
                region=region,
                branch=branch,
                current_version=version,
                android_version=android,
                carrier=carrier,
            )
            result = rt.query.search(query, use_cache=not no_cache, refresh=refresh)
            if json_output:
                _print_json(result)
                return
            state = "缓存" if result.cached else "实时"
            console.print(
                f"[bold]{escape(brand_label(query.brand))}[/bold] "
                f"model={escape(query.model)} region={escape(query.region)} · {state} · {len(result.packages)} 个结果"
            )
            console.print(_package_table(result.packages))
            for pkg in result.packages:
                console.print(
                    f"[bold cyan]{pkg.id}[/bold cyan]  {escape(pkg.filename or '-')}\n"
                    f"  MD5={pkg.md5 or '未提供'}  大小={_fmt_size(pkg.size_bytes)}  直链={escape(url_for_log(pkg.download_url))}"
                )
            for warning in result.warnings:
                console.print(f"[yellow]提示：{escape(str(warning))}[/yellow]")
            console.print("[dim]下一步：ota download --package-id <package id>  （加 --probe 只探测不下载）[/dim]")
        finally:
            rt.close()


# --------------------------------------------------------------------- resolve
@app.command("resolve")
def resolve_cmd(
    link: Optional[str] = typer.Argument(None, help="官方 OTA 动态链接或直链（downloadCheck / gauss / 小米 CDN）；使用 --clipboard 时省略"),
    use_clipboard: bool = typer.Option(False, "--clipboard", "-c", help="从系统剪贴板读取官方链接进行解析（无需手动粘贴，与位置参数 LINK 二选一）"),
    copy_result: bool = typer.Option(False, "--copy", help="解析成功后自动把 CDN 直链写入系统剪贴板（完整单行、无换行符）"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """解析官方动态链接为 CDN 下载直链（不下载），支持剪贴板读取与直链一键复制。"""
    with _guard(json_output):
        if bool(link) == use_clipboard:
            raise typer.BadParameter("请提供 LINK 链接，或使用 --clipboard (-c) 从剪贴板读取（二选一，不能同时提供或都不提供）")
        if use_clipboard:
            source_link = _read_clipboard_link()
            if not json_output:
                console.print(f"[dim]已从剪贴板读取链接（{len(source_link)} 字符）。[/dim]")
        else:
            assert link is not None
            source_link = _clean_cli_link(link, json_output=json_output)

        rt = _runtime()
        try:
            result = rt.resolver.resolve_text(source_link)
            resolved = result.resolved
            rt.store.add_history(
                kind="resolve",
                brand=result.brand,
                summary=resolved.filename or url_for_log(resolved.url),
                payload={
                    "adapter_id": result.adapter_id,
                    "kind": result.kind,
                    "filename": resolved.filename,
                    "expires_at": resolved.expires_at.isoformat() if resolved.expires_at else None,
                    "url": redact_url(resolved.url),
                },
            )
            copied_ok = False
            if copy_result:
                set_clipboard_text(resolved.url)
                copied_ok = True
            if json_output:
                if copied_ok:
                    payload = (
                        result.model_dump(mode="json")
                        if hasattr(result, "model_dump")
                        else json.loads(json.dumps(result, default=lambda o: vars(o) if hasattr(o, "__dict__") else str(o)))
                    )
                    payload["clipboard_copied"] = True
                    _print_json(payload)
                else:
                    _print_json(result)
                return
            table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan", show_header=False)
            table.add_column("字段", style="bold", no_wrap=True)
            table.add_column("值", overflow="fold")
            table.add_row("适配器", escape(result.adapter_id))
            table.add_row("链接类型", escape(result.kind))
            table.add_row("直链", escape(resolved.url))
            table.add_row("文件名", escape(resolved.filename or "-"))
            table.add_row("过期时间", _fmt_dt(resolved.expires_at))
            table.add_row("剩余有效期", f"{resolved.ttl_seconds} 秒" if resolved.ttl_seconds is not None else "-")
            table.add_row("所需请求头", escape(json.dumps(resolved.required_headers, ensure_ascii=False) if resolved.required_headers else "-"))
            console.print(table)
            if copied_ok:
                console.print("[bold green]直链已复制到剪贴板[/bold green]（完整单行、不含任何换行符），直接在目标窗口按 Ctrl+V 粘贴即可：")
            else:
                console.print("[dim]单行直链（Windows Terminal 中可直接拖选复制；追加 --copy 可自动写入剪贴板）：[/dim]")
            console.print(resolved.url, soft_wrap=True)
            if resolved.ttl_seconds is not None and resolved.ttl_seconds <= 0:
                console.print("[yellow]注意：该直链已过期，请重新获取官方动态链接后再解析。[/yellow]")
        finally:
            rt.close()


def _short_hash(value: str | None, width: int = 16) -> str:
    if not value:
        return "-"
    return value if len(value) <= width else value[:width] + "…"


def _open_payload(
    rt: Runtime,
    source: Optional[str],
    package_id: Optional[str],
    progress: Any = None,
) -> tuple[OpenedPayload, str]:
    """Open a payload from --package-id, a local zip or an official link."""
    if package_id:
        package = rt.query.last_package(package_id)
        resolved = rt.resolver.resolve_package(package).resolved

        def re_resolve_pkg():
            return rt.resolver.resolve_package(package).resolved  # type: ignore[union-attr]

        opened = open_payload_from_remote(
            rt.http.client,
            resolved.url,
            headers=resolved.required_headers,
            re_resolve=re_resolve_pkg,
            progress=progress,
        )
        return opened, f"{package.brand}:{package.model_code}:{package.ota_version}"

    assert source is not None
    local = Path(source)
    if local.exists() and local.is_file():
        return open_payload_from_local(local, progress=progress), str(local)
    cleaned_source = normalize_link_input(source)[0]
    if not cleaned_source.lower().startswith(("http://", "https://")):
        raise InvalidQueryError(f"文件不存在，且不是官方链接：{source}")
    source = cleaned_source

    resolved_result = rt.resolver.resolve_text(source)
    resolved = resolved_result.resolved

    def re_resolve_link():
        return rt.resolver.resolve_text(source).resolved

    opened = open_payload_from_remote(
        rt.http.client,
        resolved.url,
        headers=resolved.required_headers,
        re_resolve=re_resolve_link,
        progress=progress,
    )
    return opened, url_for_log(resolved.url)


# ------------------------------------------------------------- --device helpers
def _model_brand_defaults(entry_brand: str) -> tuple[str, str]:
    """Return (catalog_brand, adapter_id) for an entry brand."""
    b = (entry_brand or "").strip().lower()
    if b in ("oneplus", "oppo", "realme"):
        return b, b
    return (b if b in ("xiaomi", "redmi") else "xiaomi"), "xiaomi"


def _print_device_candidates_hint(candidates: list[Any], out: Any = None) -> None:
    target = out or err_console
    table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan")
    table.add_column("序号", no_wrap=True)
    table.add_column("标准机型名称", overflow="fold")
    table.add_column("型号代码", no_wrap=True)
    table.add_column("品牌", no_wrap=True)
    table.add_column("匹配方式", no_wrap=True)
    for idx, c in enumerate(candidates[:8], start=1):
        e = c.entry
        cname = None
        for n in [*e.aliases, *e.names]:
            if any("一" <= ch <= "鿿" for ch in n) and len(n.strip()) <= 28 and "版" not in n:
                cname = n.strip()
                break
        label = f"{e.primary_name}（{cname}）" if cname and cname.lower() not in e.primary_name.lower() else e.primary_name
        kind = "精确匹配" if c.exact else ("前缀/相近匹配" if c.tier in (2, 3) else "模糊匹配")
        table.add_row(str(idx), escape(label), escape(e.codename), escape(e.brand), kind)
    target.print(table)


def _is_interactive_stdin() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        return False


def _entry_matches_brand_filter(entry_brand: str, brand_filter: str) -> bool:
    eb = (entry_brand or "").strip().lower()
    bf = (brand_filter or "").strip().lower()
    if bf in ("xiaomi", "redmi"):
        # Xiaomi / Redmi share sub-brand naming in the catalogue; do not treat them
        # as cross-vendor conflicts.
        return eb in ("xiaomi", "redmi")
    return eb == bf


def _select_catalog_device(
    rt: Runtime,
    *,
    device_text: str,
    brand_filter: Optional[str],
    region: Optional[str],
    assume_yes: bool,
    json_output: bool,
    for_listing: bool = False,
) -> tuple[str, str, str, str, str, Optional[str]]:
    """Return ``(brand_label, adapter_id, model_code, region, display_name, chinese_name)``.

    Confirmation contract:
    - Exact unique match (codename or normalised full name/alias) is accepted
      directly (prints standard model info). Non-exact fuzzy matches or multiple
      tied exact matches require confirmation:
      * interactive TTY: prompt to confirm `[Y/n]` or pick an index from the list;
      * non-interactive (scripts / CI / piped stdin): raise exit-code-1 error
        listing standard candidates, asking for exact name or ``--yes``.
    - ``--yes`` confirms the top candidate without prompting.
    - ``--list-versions`` (read-only) never blocks on prompts; uses top match and notes alternatives.
    """
    bf = (brand_filter or "").strip().lower() or None
    supported_brands = {"oppo", "oneplus", "realme", "xiaomi", "redmi"}
    if bf and bf not in supported_brands:
        raise InvalidQueryError(
            f"不支持的品牌参数 --brand {brand_filter!r}",
            hint="可选品牌：oppo / oneplus / realme / xiaomi / redmi（不区分大小写）。",
            details={"brand": brand_filter},
        )
    user_region = (region or "").strip().lower() or None

    # Region policy: an explicit --region is respected strictly. When omitted, look
    # up CN entries first (preserving domestic defaults); only if the model has no
    # CN catalogue listing fall back to other regions so overseas-only models (e.g.
    # regions=["global"]) are not filtered out and misclassified by guesswork.
    candidates = rt.catalog.find_candidates(device_text, brand=bf, region=user_region or "cn", limit=10)
    used_overseas_fallback = False
    if not candidates and user_region is None:
        candidates = rt.catalog.find_candidates(device_text, brand=bf, region=None, limit=10)
        used_overseas_fallback = bool(candidates)

    def _pack(entry: Any) -> tuple[str, str, str, str, str, Optional[str]]:
        b_label, adapter = _model_brand_defaults(entry.brand)
        zh = rt.catalog.chinese_name_for(entry) if hasattr(rt.catalog, "chinese_name_for") else None
        return b_label, adapter, entry.codename, (entry.regions[0] if entry.regions else (user_region or "cn")), entry.primary_name, zh

    if not candidates:
        # Reject an explicit brand conflict when the exact input is a known model of
        # another brand (e.g. --device PJX110 --brand redmi), instead of silently
        # labelling PJX110 as Redmi and querying the wrong index.
        if bf:
            unfiltered = rt.catalog.find_candidates(device_text, brand=None, region=None, limit=10)
            conflict = next(
                (c.entry for c in unfiltered if c.exact and not _entry_matches_brand_filter(c.entry.brand, bf)),
                None,
            )
            if conflict is not None:
                raise InvalidQueryError(
                    f"机型 {conflict.primary_name}（型号 {conflict.codename}）属于品牌 {conflict.brand}，与指定的 --brand {bf} 不一致",
                    hint="请移除 --brand，或改为与该机一致的品牌后重试。",
                    details={"model_code": conflict.codename, "model_brand": conflict.brand, "brand": bf},
                )

        cleaned = device_text.strip()
        import re as _re

        # Direct model code (e.g. CPH2745, RMX9999, PMS110) or pure codename fallback.
        looks_model_code = bool(_re.match(r"^[A-Za-z]{2,5}[0-9]{3,}[A-Za-z0-9]{0,3}$", cleaned))
        looks_codename = bool(_re.match(r"^[a-zA-Z][a-zA-Z0-9_]{2,24}$", cleaned)) and not any(
            "\u4e00" <= ch <= "\u9fff" for ch in cleaned
        )
        if looks_model_code or looks_codename:
            cleaned_upper = cleaned.upper()
            if bf:
                b_label, adapter = _model_brand_defaults(bf)
            elif cleaned_upper.startswith("RMX"):
                b_label, adapter = "realme", "realme"
            elif looks_model_code and cleaned_upper.startswith("CPH"):
                b_label, adapter = "oppo", "oppo"
            elif looks_model_code and cleaned_upper.startswith("P") and len(cleaned) == 6:
                b_label, adapter = "oneplus", "oneplus"
            elif looks_model_code:
                b_label, adapter = "oneplus", "oneplus"
            else:
                b_label, adapter = "xiaomi", "xiaomi"
            if not json_output:
                console.print(
                    f"[yellow]机型目录未收录该名称，按型号/代号直接尝试定位：{escape(cleaned)}（品牌 {escape(b_label)}）[/yellow]"
                )
            return b_label, adapter, cleaned, (user_region or "cn"), cleaned, None
        raise InvalidQueryError(
            f"机型目录中未找到与 {device_text!r} 匹配的机型",
            hint="可先运行 ota devices <关键词> 搜索标准机型名称；若知道精确型号代码（如 PJX110）可直接输入型号代码。",
        )

    top = candidates[0]
    tied_exact = [c for c in candidates if c.exact and c.score == top.score] if top.exact else []
    is_unique_exact = top.exact and len(tied_exact) == 1
    is_interactive = _is_interactive_stdin() and not json_output

    chosen = top
    needs_confirm = (not is_unique_exact) and (not for_listing)

    if needs_confirm and not assume_yes:
        if is_interactive:
            _print_device_candidates_hint(candidates, out=console)
            if is_unique_exact:
                e = top.entry
                prompt = f"确认为 [{e.primary_name} / {e.codename}] 吗？[Y/n]"
                raw_ans = typer.prompt(prompt, default="Y", show_default=False)
                if raw_ans.strip().lower() in ("n", "no", "否"):
                    console.print("[yellow]已取消操作，未执行下载或提取。[/yellow]")
                    raise typer.Exit(code=1)
            else:
                raw_ans = typer.prompt(
                    "请输入序号选择机型（默认 1，输入 q 取消）",
                    default="1",
                    show_default=False,
                )
                ans = raw_ans.strip().lower()
                if ans in ("q", "quit", "n", "no", "取消"):
                    console.print("[yellow]已取消操作，未执行下载或提取。[/yellow]")
                    raise typer.Exit(code=1)
                if ans.isdigit() and 1 <= int(ans) <= min(len(candidates), 8):
                    chosen = candidates[int(ans) - 1]
                else:
                    raise InvalidQueryError(f"无效的选择序号：{raw_ans!r}", hint="请输入候选列表中的序号（如 1）或加 --yes 选择首选。")
        else:
            brief = "；".join(
                f"{i}. {c.entry.primary_name} ({c.entry.codename}, {c.entry.brand})"
                for i, c in enumerate(candidates[:5], start=1)
            )
            raise InvalidQueryError(
                f"机型输入 {device_text!r} 为非唯一精确匹配或模糊匹配，需要二次确认",
                hint=f"候选标准机型：{brief}。请确认后输入精确机型名称/型号代码，或在脚本中显式加 --yes 自动确认首选。",
                details={
                    "candidates": [
                        {
                            "primary_name": c.entry.primary_name,
                            "codename": c.entry.codename,
                            "brand": c.entry.brand,
                            "exact": c.exact,
                        }
                        for c in candidates[:8]
                    ]
                },
            )

    b_label, adapter, mcode, eff_region, disp_name, zh = _pack(chosen.entry)
    if user_region:
        eff_region = user_region
    elif used_overseas_fallback and chosen.entry.regions:
        eff_region = chosen.entry.regions[0]
        if not json_output:
            console.print(
                f"[dim]该机型未匹配到国行目录条目，已自动采用目录标注地区：{escape(eff_region)}（可用 --region 覆盖）[/dim]"
            )
    else:
        eff_region = "cn"

    if for_listing and not json_output:
        if not is_unique_exact:
            alt = "、".join(f"{c.entry.primary_name}({c.entry.codename})" for c in candidates[1:4])
            console.print(
                f"[dim]机型匹配提示：已按首选匹配机型 {escape(disp_name)}（{escape(mcode)}）列出；"
                f"{('其它相近候选：' + escape(alt)) if alt else ''}[/dim]"
            )
    return b_label, adapter, mcode, eff_region, disp_name, zh


def _make_latest_resolver(rt: Runtime) -> LatestPackageResolver:
    return LatestPackageResolver(rt)


def _write_versions_links_file(
    path: Path,
    items: list[VersionListItem],
    *,
    display_name: str,
    chinese_name: str | None,
    model_code: str,
    region: str,
) -> Path:
    """Write listed version labels and full single-line URLs to a UTF-8 text file."""
    header_lines = [
        "# OtaAtlas 收录版本官方链接清单",
        f"# 机型：{display_name}" + (f"（{chinese_name}）" if chinese_name else "") + f" | 型号代码：{model_code} | 地区：{region.upper()}",
        f"# 共 {len(items)} 个版本（★ 为推荐最高版本；链接独占一行，可直接复制给 ota download / ota extract）",
        "",
    ]
    blocks: list[str] = []
    for idx, it in enumerate(items, start=1):
        rec = "  ★ 推荐" if it.recommended else ""
        blocks.append(f"{idx}. {it.version_label}{rec}\n{it.url}")
    content = "\n".join(header_lines) + "\n\n".join(blocks) + ("\n" if blocks else "")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError as exc:
        raise typer.BadParameter(f"无法写入链接文件 {path}：{exc}") from exc
    return path.resolve()


def _validate_copy_index(index: int, count: int) -> None:
    if index < 1 or index > count:
        raise InvalidQueryError(
            f"--copy 序号 {index} 超出范围：当前共列出 {count} 个版本（有效序号 1~{count}）",
            hint="序号对应表格「序号」列、从 1 开始；如需更多条目可加 -n 0 全部列出或调大 -n 上限。",
        )


def _pick_versions_loop(items: list[VersionListItem]) -> None:
    """Interactive consecutive-copy loop over an already fetched ``items`` list (no re-querying)."""
    if not items:
        console.print("[yellow]当前没有可复制的版本条目，已结束连续复制模式。[/yellow]")
        return
    default_idx = next((i for i, it in enumerate(items, start=1) if it.recommended), 1)
    console.print(
        f"[bold]连续复制模式[/bold]：输入表格序号（1~{len(items)}）后回车，立即把该条官方链接写入剪贴板；"
        f"直接回车默认复制推荐项（序号 {default_idx}）；输入 q 退出。"
        "列表仅上面这一次拉取，后续复制不再联网。"
    )
    while True:
        try:
            raw = typer.prompt("序号", default="", show_default=False)
        except (typer.Abort, EOFError, KeyboardInterrupt):
            console.print("\n[dim]已退出连续复制模式。[/dim]")
            break
        text = (raw or "").strip().lower()
        if text in ("q", "quit", "exit"):
            console.print("[dim]已退出连续复制模式。[/dim]")
            break
        if not text:
            idx = default_idx
        elif text.isdigit():
            idx = int(text)
        else:
            console.print(f"[yellow]请输入 1~{len(items)} 的数字序号（直接回车复制推荐项，输入 q 退出）[/yellow]")
            continue
        if not (1 <= idx <= len(items)):
            console.print(f"[yellow]序号 {idx} 超出范围，请输入 1~{len(items)} 之间的数字（输入 q 退出）[/yellow]")
            continue
        it = items[idx - 1]
        try:
            set_clipboard_text(it.url)
        except ClipboardError as exc:
            console.print(f"[red]复制失败：{escape(exc.message)}[/red]")
            if exc.hint:
                console.print(f"[yellow]提示：{escape(exc.hint)}[/yellow]")
            continue
        console.print(
            f"[bold green]已复制序号 {idx}[/bold green]（{escape(it.version_label)}）的官方链接到剪贴板，"
            "完整单行无换行，可直接 Ctrl+V 粘贴。"
        )


def _print_located_summary(
    loc: LocatedPackage,
    action_text: str,
    *,
    json_output: bool,
    extra_hint: str | None = None,
) -> None:
    if json_output:
        return
    from rich.panel import Panel

    lines: list[str] = []
    title = loc.headline_name()
    lines.append(f"[bold]标准机型[/bold]：{escape(title)}  [dim](型号代码 {escape(loc.model_code)} · 品牌 {escape(loc.brand)} · 地区 {escape(loc.region.upper())})[/dim]")
    lines.append(f"[bold]定位版本[/bold]：[bold cyan]{escape(loc.version_label)}[/bold cyan]（大小 {_fmt_size(loc.size_bytes)}）")
    lines.append(f"[bold]版本来源[/bold]：{escape(loc.origin_type)} — {escape(loc.origin_detail)}")
    if loc.index_attempted and loc.origin_type != "社区实时索引":
        lines.append(f"[yellow]索引回退说明[/yellow]：{escape(loc.index_status or '实时社区索引未返回可用结果')}")
    if loc.official_refresh_attempted and loc.official_refresh_status:
        lines.append(f"[green]官方接口补查[/green]：{escape(loc.official_refresh_status)}")
    for note in loc.notes:
        if note and not (loc.index_status and loc.index_status in note):
            lines.append(f"[dim]备注：{escape(note)}[/dim]")
    lines.append(f"[bold green]即将{action_text}的版本：{escape(loc.version_label)}[/bold green]")
    if extra_hint:
        lines.append(f"[dim]{escape(extra_hint)}[/dim]")
    console.print(Panel("\n".join(lines), title="OtaAtlas 最新全量包定位结果", border_style="cyan"))


# ----------------------------------------------------------------------- parts
@app.command("parts")
def parts_cmd(
    source: Optional[str] = typer.Argument(None, help="本地 zip 或官方链接（downloadCheck / 直链）"),
    package_id: Optional[str] = typer.Option(None, "--package-id", help="使用最近一次 query 结果中的 package id"),
    device: Optional[str] = typer.Option(None, "--device", "-d", help="按机型名称自动定位最新全量包（与 SOURCE、--package-id 三选一）"),
    device_brand: Optional[str] = typer.Option(None, "--brand", "-b", help="可选品牌过滤：oppo / oneplus / realme / xiaomi / redmi"),
    region: Optional[str] = typer.Option(None, "--region", "-r", help="地区（默认国行优先，海外专属机型自动采用目录地区；可指定 cn/global/in 等）"),
    assume_yes: bool = typer.Option(False, "--yes", "-y", help="自动确认模糊匹配的首选机型，不进行交互询问"),
    no_index: bool = typer.Option(False, "--no-index", help="跳过实时社区索引，直接使用快照与官方接口补查"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """列出全量包 payload 中的分区（大小、操作类型、SHA256、是否可抽取）。"""
    with _guard(json_output):
        if not device and bool(source) == bool(package_id):
            raise typer.BadParameter("请提供本地 zip/官方链接，或使用 --package-id（二选一）")
        if device and (source or package_id):
            raise typer.BadParameter("--device 与位置参数链接、--package-id 互斥，请只提供一种来源")
        rt = _runtime()
        opened: OpenedPayload | None = None
        located: LocatedPackage | None = None
        latest_resolver: LatestPackageResolver | None = None
        try:
            if device:
                b_label, adapter, mcode, eff_region, disp_name, zh = _select_catalog_device(
                    rt,
                    device_text=device,
                    brand_filter=device_brand,
                    region=region,
                    assume_yes=assume_yes,
                    json_output=json_output,
                )
                latest_resolver = _make_latest_resolver(rt)
                located = latest_resolver.resolve_latest(
                    brand=b_label,
                    adapter_id=adapter,
                    model_code=mcode,
                    display_name=disp_name,
                    chinese_name=zh,
                    region=eff_region,
                    allow_index=not no_index,
                )
                source = located.source_url
                _print_located_summary(
                    located,
                    "列出分区",
                    json_output=json_output,
                    extra_hint="远程按需读取，无需下载整包",
                )
            opened, label = _open_payload(rt, source, package_id)
            infos = opened.extractor.partitions()
            manifest = opened.extractor.manifest
            if json_output:
                payload_out: dict[str, Any] = {
                    "source": label,
                    "source_mode": opened.source_mode,
                    "meta": opened.meta,
                    "block_size": manifest.block_size,
                    "manifest_size": manifest.manifest_size,
                    "partition_count": len(infos),
                    "partitions": [info.model_dump(mode="json") for info in infos],
                }
                if located is not None:
                    payload_out["located"] = located.model_dump(mode="json")
                _print_json(payload_out)
                return
            console.print(
                f"[bold]来源[/bold] {escape(label)} · {opened.source_mode} · payload {_fmt_size(opened.meta.get('payload_size'))} · "
                f"block={manifest.block_size} · {len(infos)} 个分区"
            )
            table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan")
            table.add_column("分区", no_wrap=True)
            table.add_column("大小", no_wrap=True, justify="right")
            table.add_column("操作类型", overflow="fold")
            table.add_column("可抽取", no_wrap=True)
            table.add_column("SHA256（前 16 位）", no_wrap=True)
            for info in infos:
                ops = " ".join(f"{k}×{v}" for k, v in sorted(info.op_types.items())) or "-"
                table.add_row(
                    info.name,
                    _fmt_size(info.size),
                    escape(ops),
                    "是" if info.extractable else "[red]否[/red]",
                    _short_hash(info.sha256),
                )
            console.print(table)
            unsupported = [i.name for i in infos if not i.extractable]
            if unsupported:
                console.print(f"[yellow]不支持抽取的分区（含增量/未知操作）：{escape(', '.join(unsupported))}[/yellow]")
            console.print("[dim]下一步：ota extract --package-id <id> -p boot,init_boot[/dim]")
        finally:
            if opened is not None:
                opened.close()
            if latest_resolver is not None:
                latest_resolver.close()
            rt.close()


# --------------------------------------------------------------------- extract
@app.command("extract")
def extract_cmd(
    source: Optional[str] = typer.Argument(None, help="本地 zip 或官方链接（downloadCheck / 直链）"),
    package_id: Optional[str] = typer.Option(None, "--package-id", help="使用最近一次 query 结果中的 package id"),
    device: Optional[str] = typer.Option(None, "--device", "-d", help="按机型名称自动定位最新全量包（远程只拉取所需 img 数据块，与 SOURCE、--package-id 三选一）"),
    device_brand: Optional[str] = typer.Option(None, "--brand", "-b", help="可选品牌过滤：oppo / oneplus / realme / xiaomi / redmi"),
    region: Optional[str] = typer.Option(None, "--region", "-r", help="地区（默认国行优先，海外专属机型自动采用目录地区；可指定 cn/global/in 等）"),
    assume_yes: bool = typer.Option(False, "--yes", "-y", help="自动确认模糊匹配的首选机型，不进行交互询问"),
    no_index: bool = typer.Option(False, "--no-index", help="跳过实时社区索引，直接使用快照与官方接口补查"),
    no_official_refresh: bool = typer.Option(False, "--no-official-refresh", help="快照兜底时不向官方 OTA 接口自动补查更新版"),
    partitions: Optional[str] = typer.Option(None, "-p", "--partitions", help="逗号分隔的分区名，例如 boot,init_boot"),
    all_parts: bool = typer.Option(False, "--all", help="抽取全部分区（跳过含增量操作的分区）"),
    output_dir: Optional[Path] = typer.Option(None, "-o", "--output-dir", help="输出目录（默认 config 中的 extracted）"),
    force: bool = typer.Option(False, "--force", help="覆盖已存在且哈希不一致的目标文件"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """从全量包 payload 中按需抽取指定分区镜像（远程只拉取所需数据块）。"""
    with _guard(json_output):
        if not device and bool(source) == bool(package_id):
            raise typer.BadParameter("请提供本地 zip/官方链接，或使用 --package-id（二选一）")
        if device and (source or package_id):
            raise typer.BadParameter("--device 与位置参数链接、--package-id 互斥，请只提供一种来源")
        if not partitions and not all_parts:
            raise typer.BadParameter("请使用 -p/--partitions 指定分区，或使用 --all")
        rt = _runtime()
        opened: OpenedPayload | None = None
        progress: Progress | None = None
        located: LocatedPackage | None = None
        latest_resolver: LatestPackageResolver | None = None
        try:
            if device:
                b_label, adapter, mcode, eff_region, disp_name, zh = _select_catalog_device(
                    rt,
                    device_text=device,
                    brand_filter=device_brand,
                    region=region,
                    assume_yes=assume_yes,
                    json_output=json_output,
                )
                latest_resolver = _make_latest_resolver(rt)
                located = latest_resolver.resolve_latest(
                    brand=b_label,
                    adapter_id=adapter,
                    model_code=mcode,
                    display_name=disp_name,
                    chinese_name=zh,
                    region=eff_region,
                    allow_index=not no_index,
                    allow_official_refresh=not no_official_refresh,
                )
                source = located.source_url
                _print_located_summary(
                    located,
                    "提取指定分区",
                    json_output=json_output,
                    extra_hint="远程按需只拉取分区数据块，无需下载整包",
                )
            opened, label = _open_payload(rt, source, package_id)
            infos = opened.extractor.partitions()
            by_name = {info.name.lower(): info for info in infos}
            skipped_unsupported: list[str] = []
            if all_parts:
                selected = [info for info in infos if info.extractable]
                skipped_unsupported = [info.name for info in infos if not info.extractable]
                if not selected:
                    raise DownloadError("该包中没有可抽取的全量分区")
            else:
                assert partitions is not None
                selected = []
                seen: set[str] = set()
                for raw_name in (part.strip() for part in partitions.split(",")):
                    if not raw_name:
                        continue
                    info = by_name.get(raw_name.lower())
                    if info is None:
                        raise InvalidQueryError(
                            f"payload 中不存在分区 {raw_name!r}",
                            hint="使用 `ota parts` 查看可用分区名。",
                        )
                    if not info.extractable:
                        raise UnsupportedCapabilityError(
                            f"分区 {info.name} 包含非全量操作：{info.reason}",
                            hint="仅支持全量包（REPLACE / REPLACE_BZ / REPLACE_XZ / ZERO）。",
                        )
                    if info.name not in seen:
                        selected.append(info)
                        seen.add(info.name)
                if not selected:
                    raise typer.BadParameter("未提供有效的分区名")

            dest_dir = output_dir or rt.settings.extracted_path
            dest_dir.mkdir(parents=True, exist_ok=True)
            overall_total = sum(info.size for info in selected)

            completed_before = [0]
            current_name = [selected[0].name]

            def on_progress(done: int, total: int, speed: float) -> None:
                if progress is None or task_id is None:
                    return
                progress.update(
                    task_id,
                    completed=min(overall_total, completed_before[0] + done),
                    total=overall_total,
                    description=escape(current_name[0]),
                )

            task_id = None
            if not json_output:
                progress = Progress(
                    SpinnerColumn(),
                    TextColumn("[bold blue]{task.description}"),
                    BarColumn(bar_width=36),
                    DownloadColumn(),
                    TransferSpeedColumn(),
                    TimeRemainingColumn(),
                    console=console,
                )
                task_id = progress.add_task(escape(selected[0].name), total=overall_total)
                progress.start()
                opened.extractor.progress = on_progress

            results = []
            try:
                for index, info in enumerate(selected):
                    current_name[0] = info.name
                    result = opened.extractor.extract(info.name, dest_dir, force=force)
                    results.append(result)
                    completed_before[0] += info.size
                    if progress is not None and task_id is not None:
                        progress.update(task_id, completed=min(overall_total, completed_before[0]), total=overall_total)
            finally:
                if progress is not None:
                    progress.stop()

            rt.store.add_history(
                kind="extract",
                brand=None,
                summary=f"{len(results)} 个分区 ← {label}",
                payload={
                    "source": label,
                    "source_mode": opened.source_mode,
                    "partitions": [
                        {"partition": r.partition, "path": r.path, "size": r.size_bytes, "sha256": r.sha256, "verified": r.verified}
                        for r in results
                    ],
                },
            )

            if json_output:
                payload_out: dict[str, Any] = {
                    "source": label,
                    "source_mode": opened.source_mode,
                    "output_dir": str(dest_dir),
                    "results": [r.model_dump(mode="json") for r in results],
                    "skipped_unsupported": skipped_unsupported,
                }
                if located is not None:
                    payload_out["located"] = located.model_dump(mode="json")
                _print_json(payload_out)
                return

            table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan")
            table.add_column("分区", no_wrap=True)
            table.add_column("文件", overflow="fold")
            table.add_column("大小", no_wrap=True, justify="right")
            table.add_column("SHA256（前 16 位）", no_wrap=True)
            table.add_column("校验", no_wrap=True)
            table.add_column("耗时", no_wrap=True, justify="right")
            for r in results:
                verified = "[green]通过[/green]" if r.verified else ("[yellow]跳过[/yellow]" if r.skipped else "-")
                table.add_row(
                    r.partition,
                    escape(r.path),
                    _fmt_size(r.size_bytes),
                    _short_hash(r.sha256),
                    verified,
                    f"{r.elapsed_seconds:.1f}s",
                )
            console.print(f"[bold]来源[/bold] {escape(label)} · {opened.source_mode} · 输出目录 {escape(str(dest_dir))}")
            console.print(table)
            if skipped_unsupported:
                console.print(f"[yellow]已跳过含非全量操作的分区：{escape(', '.join(skipped_unsupported))}[/yellow]")
            console.print("[dim]仅输出镜像文件；本工具不提供刷机/解锁引导。[/dim]")
        finally:
            if opened is not None:
                opened.close()
            if latest_resolver is not None:
                latest_resolver.close()
            rt.close()


# -------------------------------------------------------------------- download
def _extract_local_partitions(
    rt: Runtime,
    zip_path: Path,
    parts_spec: str,
    *,
    dest_dir: Optional[Path] = None,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Extract named partitions from an already-downloaded local zip (zero extra network)."""
    target_dir = dest_dir or rt.settings.extracted_path
    target_dir.mkdir(parents=True, exist_ok=True)
    opened = open_payload_from_local(zip_path)
    try:
        infos = opened.extractor.partitions()
        by_name = {info.name.lower(): info for info in infos}
        out: list[dict[str, Any]] = []
        for raw in parts_spec.split(","):
            name = raw.strip()
            if not name:
                continue
            info = by_name.get(name.lower())
            if info is None:
                raise InvalidQueryError(f"本地包 payload 中不存在分区 {name!r}", hint="使用 ota parts 查看分区名。")
            if not info.extractable:
                raise UnsupportedCapabilityError(f"分区 {info.name} 非全量可抽取：{info.reason}")
            r = opened.extractor.extract(info.name, target_dir, force=force)
            out.append(r.model_dump(mode="json"))
        return out
    finally:
        opened.close()


def _parse_chunk_size(value: str | None) -> int | None:
    """Parse --chunk-size accepting raw bytes or K/M/G suffixes (64 KiB..256 MiB)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    m = re.fullmatch(r"(\d+)\s*([kmg](?:i?b)?|b)?", text, flags=re.IGNORECASE)
    if not m:
        raise ValueError(f"--chunk-size 格式无效：{value!r}（示例：8388608、4M、16M）")
    num = int(m.group(1))
    unit = (m.group(2) or "b").lower()
    mult = 1
    if unit.startswith("k"):
        mult = 1024
    elif unit.startswith("m"):
        mult = 1024**2
    elif unit.startswith("g"):
        mult = 1024**3
    size = num * mult
    if size < MIN_CHUNK_SIZE or size > MAX_CHUNK_SIZE:
        raise ValueError("--chunk-size 超出允许范围（64K ~ 256M，即 65536 ~ 268435456 字节）")
    return size


@app.command("download")
def download_cmd(
    target: Optional[str] = typer.Argument(None, help="官方 OTA 动态链接或直链"),
    package_id: Optional[str] = typer.Option(None, "--package-id", help="使用最近一次 query 结果中的 package id"),
    device: Optional[str] = typer.Option(None, "--device", "-d", help="按机型名称模糊匹配并自动定位最新全量包下载（与 TARGET、--package-id 三选一）"),
    device_brand: Optional[str] = typer.Option(None, "--brand", "-b", help="可选品牌过滤：oppo / oneplus / realme / xiaomi / redmi"),
    region: Optional[str] = typer.Option(None, "--region", "-r", help="地区（默认国行优先，海外专属机型自动采用目录地区；可指定 cn/global/in 等）"),
    assume_yes: bool = typer.Option(False, "--yes", "-y", help="自动确认模糊匹配的首选机型，不进行交互询问"),
    no_index: bool = typer.Option(False, "--no-index", help="跳过实时社区索引，直接使用快照与官方接口补查"),
    no_official_refresh: bool = typer.Option(False, "--no-official-refresh", help="快照兜底时不向官方 OTA 接口自动补查更新版"),
    list_versions: bool = typer.Option(False, "--list-versions", help="只读列出该机型收录的版本与官方链接后退出（不下载）"),
    version_limit: Optional[int] = typer.Option(None, "--limit", "-n", help="配合 --list-versions：最多列出多少个版本（默认 20；传 0 表示全部列出）"),
    save_links: Optional[Path] = typer.Option(None, "--save-links", help="配合 --list-versions：将全部版本号与完整未折行官方链接导出到指定文本文件"),
    copy_index: Optional[int] = typer.Option(None, "--copy", help="配合 --list-versions：将指定序号（对应表格序号列，从 1 开始）的官方链接写入剪贴板（单行无换行）"),
    pick_links: bool = typer.Option(False, "--pick", help="配合 --list-versions：进入序号连续复制循环（输入序号回车复制，回车默认推荐项，q 退出），列表只拉取一次"),
    use_clipboard: bool = typer.Option(False, "--clipboard", "-c", help="从系统剪贴板读取官方链接作为下载目标（无需手动粘贴，与位置参数 TARGET、--device、--package-id 互斥）"),
    extract_after: Optional[str] = typer.Option(None, "--extract", help="整包下载完成后顺便从本地 zip 提取指定分区（逗号分隔，如 boot,init_boot；不额外消耗网络流量）"),
    output_dir: Optional[Path] = typer.Option(None, "--output-dir", "-o", help="下载目录（默认 config 中的 downloads）"),
    md5: Optional[str] = typer.Option(None, "--md5", help="期望的整包 MD5（可选，指定后必校验）"),
    sha256: Optional[str] = typer.Option(None, "--sha256", help="期望的整包 SHA256（可选，指定后必校验）"),
    segments: Optional[int] = typer.Option(None, "--segments", help="并发分段数（默认取配置）"),
    chunk_size: Optional[str] = typer.Option(None, "--chunk-size", help="分段大小（字节整数或 K/M/G 后缀，如 4M、16M；范围 64K~256M，默认取配置）"),
    hash_output: bool = typer.Option(False, "--hash", help="强制计算并显示整包 MD5 与 SHA256（即使无期望哈希用于比对）"),
    skip_verify: bool = typer.Option(False, "--skip-verify", help="跳过整包哈希校验（不能与显式 --md5/--sha256 同时使用）"),
    no_proxy: bool = typer.Option(False, "--no-proxy", help="本次强制直连，忽略系统代理与环境变量代理（对 TUN 模式不保证生效）"),
    proxy_url: Optional[str] = typer.Option(None, "--proxy", help="指定本次使用的代理地址（如 http://127.0.0.1:7890），与 --no-proxy 互斥"),
    probe_only: bool = typer.Option(False, "--probe", help="只解析并探测大小/断点续传支持，不下载"),
    original_name: bool = typer.Option(False, "--original-name", help="保留原始文件名（不使用“英文设备名+版本+地区”友好命名）"),
    mirror: Optional[list[str]] = typer.Option(None, "--mirror", help="备用镜像 URL（可多次指定；主链接失败时自动切换）"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """解析（如需要）并下载全量包，支持断点续传与整包哈希校验，以及 --device 机型名直达最新版。"""
    with _guard(json_output):
        if (version_limit is not None or save_links is not None or copy_index is not None or pick_links) and not list_versions:
            raise typer.BadParameter("--limit、--save-links、--copy 与 --pick 仅在配合 --list-versions 使用时有效")
        if version_limit is not None and version_limit < 0:
            raise typer.BadParameter("--limit 不能为负数（传 0 表示全部列出）")
        if copy_index is not None and copy_index < 1:
            raise typer.BadParameter("--copy 序号必须大于等于 1（对应表格「序号」列）")
        if copy_index is not None and pick_links:
            raise typer.BadParameter("--copy 与 --pick 不能同时使用，请选择单条复制或连续挑选模式")
        if pick_links and json_output:
            raise typer.BadParameter("--pick 为交互选择模式，不能与 --json 同时使用")
        if use_clipboard and list_versions:
            raise typer.BadParameter("--clipboard 与 --list-versions 互斥，请只选择一种方式")
        if use_clipboard and (target or package_id or device):
            raise typer.BadParameter("--clipboard 与位置参数链接、--device、--package-id 互斥，请只提供一种来源")
        if list_versions:
            if not device:
                raise typer.BadParameter("--list-versions 需要与 --device 一起使用")
            if target or package_id:
                raise typer.BadParameter("--list-versions 为只读查询，请只传 --device，不要传链接或 --package-id")
        if not device and not use_clipboard and bool(target) == bool(package_id):
            raise typer.BadParameter("请提供 TARGET 链接，或使用 --package-id（二选一）")
        if device and (target or package_id):
            raise typer.BadParameter("--device 与位置参数链接、--package-id 互斥，请只提供一种来源")
        if no_proxy and proxy_url is not None:
            raise typer.BadParameter("--no-proxy 与 --proxy 不能同时使用")
        if skip_verify and (md5 or sha256):
            raise typer.BadParameter("--skip-verify 不能与显式指定的 --md5/--sha256 同时使用")
        if segments is not None and not (1 <= segments <= 256):
            raise typer.BadParameter("--segments 超出允许范围（1 ~ 256，家用宽带推荐 4 ~ 32）")
        try:
            chunk_bytes = _parse_chunk_size(chunk_size)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        try:
            proxy_norm = normalize_proxy_url(proxy_url) if proxy_url is not None else None
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc

        rt = _runtime()
        downloader: Downloader | None = None
        located: LocatedPackage | None = None
        latest_resolver: LatestPackageResolver | None = None
        try:
            if use_clipboard:
                target = _read_clipboard_link()
                if not json_output:
                    console.print(f"[dim]已从剪贴板读取下载链接（{len(target)} 字符）。[/dim]")
            if device:
                b_label, adapter, mcode, eff_region, disp_name, zh = _select_catalog_device(
                    rt,
                    device_text=device,
                    brand_filter=device_brand,
                    region=region,
                    assume_yes=assume_yes,
                    json_output=json_output,
                    for_listing=list_versions,
                )
                latest_resolver = _make_latest_resolver(rt)
                if list_versions:
                    eff_limit = 20 if version_limit is None else version_limit
                    items, notes = latest_resolver.list_versions(
                        adapter_id=adapter,
                        model_code=mcode,
                        region=eff_region,
                        allow_index=not no_index,
                        limit=eff_limit,
                        brand=b_label,
                    )
                    if eff_limit > 0:
                        items = items[:eff_limit]
                    rec_version = next((it.version_label for it in items if it.recommended), items[0].version_label if items else None)
                    saved_links_path: Path | None = None
                    if save_links is not None:
                        saved_links_path = _write_versions_links_file(
                            save_links,
                            items,
                            display_name=disp_name,
                            chinese_name=zh,
                            model_code=mcode,
                            region=eff_region,
                        )
                    if json_output:
                        if copy_index is not None:
                            _validate_copy_index(copy_index, len(items))
                            set_clipboard_text(items[copy_index - 1].url)
                        payload: dict[str, Any] = {
                            "ok": True,
                            "device": {
                                "brand": b_label,
                                "model_code": mcode,
                                "display_name": disp_name,
                                "chinese_name": zh,
                                "region": eff_region,
                            },
                            "recommended_version": rec_version,
                            "count": len(items),
                            "versions": [it.model_dump(mode="json") for it in items],
                            "notes": notes,
                        }
                        if saved_links_path is not None:
                            payload["saved_links_file"] = str(saved_links_path)
                        if copy_index is not None:
                            payload["copied_index"] = copy_index
                            payload["copied_version"] = items[copy_index - 1].version_label
                            payload["copied_url"] = items[copy_index - 1].url
                        _print_json(payload)
                        return
                    console.print(
                        f"[bold]机型[/bold]：{escape(disp_name)}"
                        + (f"（{escape(zh)}）" if zh and zh.lower() not in disp_name.lower() else "")
                        + f" · 型号代码 {escape(mcode)} · 品牌 {escape(b_label)}"
                    )
                    for n in notes:
                        console.print(f"[dim]{escape(n)}[/dim]")
                    if not items:
                        console.print("[yellow]未在实时索引、内置快照或官方接口中找到该机型收录的版本记录。[/yellow]")
                        return
                    console.print(f"[dim]共列出 {len(items)} 个收录版本" + ("（已按 --limit 0 全部列出）" if version_limit == 0 else "（可用 -n 0 全部列出）") + "[/dim]")
                    table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan")
                    table.add_column("序号", no_wrap=True)
                    table.add_column("版本号", no_wrap=True)
                    table.add_column("大小", no_wrap=True, justify="right")
                    table.add_column("地区", no_wrap=True)
                    table.add_column("来源", overflow="ellipsis", max_width=22)
                    table.add_column("推荐", no_wrap=True)
                    for idx, it in enumerate(items, start=1):
                        src_short = it.source.replace("实时社区索引 (", "").replace(")", "").replace("内置官方快照", "内置快照")
                        table.add_row(
                            str(idx),
                            escape(it.version_label),
                            _fmt_size(it.size_bytes),
                            escape(it.region.upper()),
                            escape(src_short),
                            "[green]★ 推荐[/green]" if it.recommended else "",
                        )
                    console.print(table)
                    if saved_links_path is not None:
                        console.print(
                            f"[bold green]已导出全部 {len(items)} 个版本的完整链接到文件[/bold green]：{escape(str(saved_links_path))}"
                        )
                    if copy_index is not None:
                        _validate_copy_index(copy_index, len(items))
                        chosen_item = items[copy_index - 1]
                        set_clipboard_text(chosen_item.url)
                        console.print(
                            f"[bold green]已复制序号 {copy_index} 的官方链接到剪贴板[/bold green]（{escape(chosen_item.version_label)}），"
                            "完整单行、不含换行符，直接 Ctrl+V 粘贴即可。"
                        )
                        console.print("[dim]下一步免粘贴：ota resolve -c --copy（读剪贴板解析并把直链放回剪贴板）或 ota download -c --probe（只探测不下载）[/dim]")
                        return
                    if pick_links:
                        _pick_versions_loop(items)
                        return
                    console.print("[dim]官方链接预览（前 5 条，已取消硬折行；完整未折行清单可用 --save-links <文件> 导出或加 --json 查看）：[/dim]")
                    for idx, it in enumerate(items[:5], start=1):
                        console.print(f"  {idx}. {escape(it.version_label)}")
                        console.print(f"     {escape(it.url)}", soft_wrap=True)
                    console.print(
                        f"[dim]防折行一键复制：ota download -d \"{escape(mcode)}\" --list-versions --copy <序号>（单条复制）"
                        "或 --pick（连续挑选复制，输入 q 退出）；也可将链接传给 ota download / ota extract。[/dim]"
                    )
                    return

                located = latest_resolver.resolve_latest(
                    brand=b_label,
                    adapter_id=adapter,
                    model_code=mcode,
                    display_name=disp_name,
                    chinese_name=zh,
                    region=eff_region,
                    allow_index=not no_index,
                    allow_official_refresh=not no_official_refresh,
                )
                target = located.source_url
                _print_located_summary(located, "下载到本地", json_output=json_output)

            package: OtaPackage | None = None
            if package_id:
                package = rt.query.last_package(package_id)
                resolved_result = rt.resolver.resolve_package(package)
                resolved = resolved_result.resolved
                expected_md5 = md5 or package.md5
                expected_sha256 = sha256 or package.sha256
                mirror_list = list(package.mirror_urls or [])
                mirror_list.extend(mirror or [])

                def re_resolve():
                    return rt.resolver.resolve_package(package).resolved  # type: ignore[union-attr]

                original_filename = package.filename or resolved.filename or filename_from_url(resolved.url) or "download.bin"
                plan = rt.naming.plan_original(original_filename) if original_name else rt.naming.plan_for_package(package)
            else:
                assert target is not None
                target = _clean_cli_link(target, json_output=json_output)
                resolved_result = rt.resolver.resolve_text(target)
                resolved = resolved_result.resolved
                # Keep official MD5 found during --device resolution so download.verify can auto-verify.
                expected_md5 = md5 or (located.md5 if located is not None else None)
                expected_sha256 = sha256
                mirror_list = list(mirror or [])

                def re_resolve():
                    return rt.resolver.resolve_text(target).resolved  # type: ignore[arg-type]

                original_filename = resolved.filename or filename_from_url(resolved.url) or "download.bin"
                plan = (
                    rt.naming.plan_original(original_filename)
                    if original_name
                    else rt.naming.plan_for_link(resolved, source_link=target, re_resolve=re_resolve)
                )

            filename = plan.filename
            warned_reason: str | None = None
            if plan.fallback:
                warned_reason = plan.reason
                if not json_output:
                    console.print(
                        f"[yellow]命名回退：{escape(humanize_fallback_reason(plan.reason))}；"
                        f"已改用原文件名 {escape(plan.filename)}[/yellow]"
                    )

            downloader = Downloader(rt.settings)
            configure_net = getattr(downloader, "configure_proxy", None)
            if callable(configure_net):
                configure_net(trust_env=not no_proxy, proxy=proxy_norm, max_workers=segments)
            describe_net = getattr(downloader, "describe_proxy_path", None)

            def net_label() -> str:
                if callable(describe_net):
                    try:
                        return str(describe_net(url=resolved.url))
                    except Exception:
                        return "默认网络路径"
                return "跟随系统代理（默认）"

            if probe_only:
                info = downloader.probe(url=resolved.url, headers=resolved.required_headers, re_resolve=re_resolve)
                if json_output:
                    probe_out = dict(info)
                    if located is not None:
                        probe_out["located"] = located.model_dump(mode="json")
                    _print_json(probe_out)
                    return
                table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan", show_header=False)
                table.add_column("字段", style="bold", no_wrap=True)
                table.add_column("值", overflow="fold")
                table.add_row("直链主机", escape(info["host"]))
                table.add_row("HTTP 状态", str(info["status"]))
                table.add_row("文件大小", _fmt_size(info["total_size"]))
                table.add_row("支持 Range", "是" if info["accept_ranges"] else "否")
                table.add_row("ETag", escape(str(info["etag"] or "-")))
                table.add_row("网络路径", escape(net_label()))
                console.print(table)
                return

            # Checksum policy: explicit --md5/--sha256 always verified > package-provided hash
            # (when config download.verify is true) > no expected hash (skipped unless --hash).
            user_explicit_hash = bool(md5 or sha256)
            settings_verify = bool(getattr(getattr(getattr(rt, "settings", None), "download", None), "verify", True))
            final_md5 = expected_md5
            final_sha256 = expected_sha256
            if skip_verify or (not user_explicit_hash and not settings_verify):
                final_md5 = None
                final_sha256 = None
            compute_hash_flag = bool(hash_output)
            skipped_by_flag = bool(skip_verify)

            if not json_output:
                console.print(f"[bold]下载[/bold] {escape(filename or '-')}")
                console.print(f"[dim]直链主机：{escape(url_for_log(resolved.url))}[/dim]")
                console.print(f"[dim]网络路径：{escape(net_label())}[/dim]")
                if resolved.expires_at:
                    console.print(f"[dim]直链过期：{_fmt_dt(resolved.expires_at)}（剩余 {resolved.ttl_seconds} 秒）[/dim]")
                if compute_hash_flag and not (final_md5 or final_sha256):
                    console.print("[dim]已开启 --hash：下载完成后将计算并展示整包 MD5 与 SHA256（无期望值时不做比对）。[/dim]")

            progress_cb = None
            verify_progress_cb = None
            status_cb = None
            progress: Progress | None = None
            task_id = None
            verify_state = {"announced": False, "last_cb": 0.0}
            if not json_output:
                progress = Progress(
                    SpinnerColumn(),
                    TextColumn("[bold blue]{task.description}"),
                    BarColumn(bar_width=16),
                    DownloadColumn(),
                    TransferSpeedColumn(),
                    TimeRemainingColumn(),
                    console=console,
                )
                raw_label = filename or "download"
                short_label = raw_label if len(raw_label) <= 26 else raw_label[:25] + "…"
                task_id = progress.add_task(escape(short_label), total=resolved.size_bytes or None)
                progress.start()

                def progress_cb(done: int, total: int, speed: float) -> None:  # type: ignore[misc]
                    if progress is None or task_id is None:
                        return
                    progress.update(task_id, completed=done, total=total or None)

                def status_cb(msg: str) -> None:  # type: ignore[misc]
                    if not json_output:
                        console.print(f"[yellow]{escape(msg)}[/yellow]")

                def verify_progress_cb(hashed: int, v_total: int) -> None:  # type: ignore[misc]
                    if progress is None or task_id is None:
                        return
                    now = time.monotonic()
                    if not verify_state["announced"]:
                        verify_state["announced"] = True
                        verify_state["last_cb"] = now
                        progress.update(task_id, description="校验哈希", completed=hashed, total=v_total or None)
                        console.print(f"[dim]下载完成，正在本地计算/校验哈希（{escape(_fmt_size(v_total))}）…[/dim]")
                        return
                    if now - verify_state["last_cb"] < 0.2 and (not v_total or hashed < v_total):
                        return
                    verify_state["last_cb"] = now
                    progress.update(task_id, description="校验哈希", completed=hashed, total=v_total or None)

            try:
                result = downloader.download(
                    url=resolved.url,
                    mirror_urls=mirror_list,
                    expected_md5=final_md5,
                    expected_sha256=final_sha256,
                    headers=resolved.required_headers,
                    dest_dir=output_dir or rt.settings.downloads_path,
                    re_resolve=re_resolve,
                    progress=progress_cb,
                    segments=segments,
                    chunk_size=chunk_bytes,
                    naming_plan=plan,
                    compute_hash=compute_hash_flag,
                    verify_progress=verify_progress_cb,
                    status_cb=status_cb,
                )
            finally:
                if progress is not None:
                    progress.stop()

            if result.naming_fallback and result.naming_fallback_reason != warned_reason and not json_output:
                console.print(
                    f"[yellow]命名回退：{escape(humanize_fallback_reason(result.naming_fallback_reason))}；"
                    f"已改用原文件名 {escape(result.filename)}[/yellow]"
                )

            rt.store.add_history(
                kind="download",
                brand=package.brand if package else resolved_result.brand,
                model=package.model_code if package else None,
                region=package.region if package else None,
                version=package.ota_version if package else None,
                summary=f"{result.filename} ({_fmt_size(result.bytes_downloaded)})",
                payload={
                    "package_id": package_id,
                    "path": result.path,
                    "md5": result.md5,
                    "sha256": result.sha256,
                    "verified": result.verified,
                    "elapsed_seconds": result.elapsed_seconds,
                    "original_filename": result.original_filename,
                    "requested_filename": result.requested_filename,
                    "naming_mode": result.naming_mode,
                    "naming_fallback": result.naming_fallback,
                    "naming_fallback_reason": result.naming_fallback_reason,
                    "downloaded_from_host": result.downloaded_from_host,
                },
            )
            if json_output and located is None and not extract_after:
                _print_json(result)
                return
            extract_rows: list[dict[str, Any]] = []
            if extract_after:
                extract_rows = _extract_local_partitions(
                    rt,
                    Path(result.path),
                    extract_after,
                    dest_dir=None,
                    force=False,
                )
            if json_output:
                out_dict = result.model_dump(mode="json")
                if located is not None:
                    out_dict["located"] = located.model_dump(mode="json")
                if extract_after:
                    out_dict["extract_results"] = extract_rows
                _print_json(out_dict)
                return
            table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan", show_header=False)
            table.add_column("字段", style="bold", no_wrap=True)
            table.add_column("值", overflow="fold")
            table.add_row("文件", escape(result.path))
            table.add_row("文件名", escape(result.filename))
            if result.original_filename and result.original_filename != result.filename:
                table.add_row("原文件名", escape(result.original_filename))
            if result.naming_mode == "friendly":
                table.add_row("命名", "英文设备名 + 版本 + 地区")
            elif result.naming_mode == "fallback_original":
                table.add_row(
                    "命名",
                    f"[yellow]回退为原文件名：{escape(humanize_fallback_reason(result.naming_fallback_reason))}[/yellow]",
                )
            else:
                table.add_row("命名", "原始文件名")
            table.add_row("大小", _fmt_size(result.bytes_downloaded))
            if result.downloaded_from_host:
                table.add_row("下载主机", escape(result.downloaded_from_host))
            table.add_row("MD5", result.md5 or "-")
            table.add_row("SHA256", result.sha256 or "-")
            if result.verified is True:
                table.add_row("校验", "[green]通过[/green]")
            elif result.verified is False:
                table.add_row("校验", "[red]失败[/red]")
            elif skipped_by_flag and compute_hash_flag:
                table.add_row("校验", "[yellow]已按 --skip-verify 跳过哈希比对（--hash 仅计算展示）[/yellow]")
            elif skipped_by_flag:
                table.add_row("校验", "[yellow]已按 --skip-verify 跳过哈希校验[/yellow]")
            elif compute_hash_flag:
                table.add_row("校验", "已计算哈希（未提供期望值比对）")
            else:
                table.add_row("校验", "[yellow]未提供官方哈希，未执行整包哈希计算（可加 --hash 计算）[/yellow]")
            table.add_row("续传", "是" if result.resumed else "否")
            table.add_row("耗时", f"{result.elapsed_seconds:.1f} 秒")
            console.print(table)
            if extract_rows:
                etable = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan")
                etable.add_column("分区", no_wrap=True)
                etable.add_column("提取文件", overflow="fold")
                etable.add_column("大小", no_wrap=True, justify="right")
                etable.add_column("SHA256（前 16 位）", no_wrap=True)
                for r in extract_rows:
                    etable.add_row(str(r["partition"]), escape(str(r["path"])), _fmt_size(r.get("size_bytes")), _short_hash(r.get("sha256")))
                console.print(f"[bold]已从本地整包提取指定分区[/bold]（输出目录：{escape(str(rt.settings.extracted_path))}）")
                console.print(etable)
        finally:
            if downloader is not None:
                downloader.close()
            if latest_resolver is not None:
                latest_resolver.close()
            rt.close()


# ---------------------------------------------------------------------- verify
@app.command("verify")
def verify_cmd(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="待校验文件"),
    md5: Optional[str] = typer.Option(None, "--md5", help="期望的 MD5"),
    sha256: Optional[str] = typer.Option(None, "--sha256", help="期望的 SHA256"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """计算文件 MD5/SHA256 并与期望值比对。"""
    with _guard(json_output):
        result = verify_file(file, md5=md5, sha256=sha256)
        if json_output:
            _print_json(result)
        else:
            table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan", show_header=False)
            table.add_column("字段", style="bold", no_wrap=True)
            table.add_column("值", overflow="fold")
            table.add_row("文件", escape(str(result.path)))
            table.add_row("大小", _fmt_size(result.size_bytes))
            table.add_row("MD5", result.md5)
            table.add_row("SHA256", result.sha256)
            if result.ok is True:
                table.add_row("结果", "[green]通过[/green]")
            elif result.ok is False:
                table.add_row("结果", f"[red]不匹配：{escape(', '.join(result.mismatches))}[/red]")
            else:
                table.add_row("结果", "[yellow]未提供期望哈希[/yellow]")
            console.print(table)
        if result.ok is False:
            raise typer.Exit(code=1)


# --------------------------------------------------------------------- history
@app.command("history")
def history_cmd(
    limit: int = typer.Option(20, "--limit", "-n", help="显示条数"),
    kind: Optional[str] = typer.Option(None, "--kind", help="过滤类型：query / resolve / download"),
    clear: bool = typer.Option(False, "--clear", help="清空历史记录"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """查看或清空查询/解析/下载历史（保存在 var/ota.db）。"""
    with _guard(json_output):
        rt = _runtime()
        try:
            if clear:
                removed = rt.store.clear_history()
                if json_output:
                    _print_json({"cleared": removed})
                else:
                    console.print(f"已清空 {removed} 条历史记录")
                return
            rows = rt.store.list_history(limit=limit, kind=kind)
            if json_output:
                _print_json(rows)
                return
            if not rows:
                console.print("[dim]暂无历史记录[/dim]")
                return
            table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan")
            table.add_column("ID", justify="right", no_wrap=True)
            table.add_column("时间", no_wrap=True)
            table.add_column("类型", no_wrap=True)
            table.add_column("品牌", no_wrap=True)
            table.add_column("机型", overflow="fold")
            table.add_column("版本", overflow="fold")
            table.add_column("摘要", overflow="fold")
            for row in rows:
                table.add_row(
                    str(row["id"]),
                    str(row["created_at"]),
                    str(row["kind"]),
                    str(row["brand"] or "-"),
                    escape(str(row["model"] or "-")),
                    escape(str(row["version"] or "-")),
                    escape(str(row["summary"] or "-")),
                )
            console.print(table)
        finally:
            rt.close()


# ----------------------------------------------------------------------- cache
@app.command("cache")
def cache_cmd(
    clear: bool = typer.Option(False, "--clear", help="清空查询缓存"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """查看或清空查询缓存。"""
    with _guard(json_output):
        rt = _runtime()
        try:
            if clear:
                removed = rt.store.clear_cache()
                if json_output:
                    _print_json({"cleared": removed})
                else:
                    console.print(f"已清空 {removed} 条缓存")
                return
            stats = rt.store.cache_stats()
            if json_output:
                _print_json(stats)
            else:
                console.print(
                    f"查询缓存：共 {stats['total']} 条（有效 {stats['valid']}，过期 {stats['expired']}） · {escape(str(rt.settings.db_path))}"
                )
        finally:
            rt.close()


# ---------------------------------------------------------------------- config
@app.command("config")
def config_cmd(json_output: bool = typer.Option(False, "--json", help="以 JSON 输出")) -> None:
    """显示生效中的配置（默认值 + config/config.toml）。"""
    settings = load_settings()
    data = settings.model_dump(mode="json")
    data["_effective"] = {
        "config_path": str(settings.config_path),
        "downloads_path": str(settings.downloads_path),
        "var_path": str(settings.var_path),
        "logs_path": str(settings.logs_path),
        "db_path": str(settings.db_path),
    }
    _print_json(data)


# ---------------------------------------------------------------------- doctor
def _env_row(name: str) -> dict[str, Any]:
    value = os.environ.get(name, "")
    return {"name": name, "value": value, "set": bool(value)}


@app.command("doctor")
def doctor_cmd(json_output: bool = typer.Option(False, "--json", help="以 JSON 输出")) -> None:
    """环境自检：运行模式、内置数据完整性、缓存环境变量、运行目录与磁盘空间、适配器状态（只读）。"""
    from ..core.catalog import CatalogService
    from ..infra.config import default_data_dir, is_frozen

    settings: AppSettings = load_settings()
    frozen = is_frozen()
    env_rows = [_env_row(name) for name in ("TEMP", "TMP", "PIP_CACHE_DIR", "UV_CACHE_DIR")]
    try:
        free = shutil.disk_usage(settings.root).free
    except OSError:
        free = None

    # Read-only bundled dataset health check (pure file reads; never opens SQLite).
    data_dir = default_data_dir()
    catalog_entries = CatalogService().entries
    snapshot_generated_at: str | None = None
    snapshot_models = 0
    snapshot_ok = False
    snap_path = data_dir / "latest_snapshot.json"
    try:
        if snap_path.is_file():
            snap_raw = json.loads(snap_path.read_text(encoding="utf-8"))
            if isinstance(snap_raw, dict):
                snapshot_generated_at = str(snap_raw.get("generated_at") or "")[:10] or None
                snapshot_models = len(snap_raw.get("oplus") or {}) + len(snap_raw.get("xiaomi") or {})
                snapshot_ok = isinstance(snap_raw.get("oplus") or {}, dict) and isinstance(snap_raw.get("xiaomi") or {}, dict)
    except (OSError, ValueError):
        snapshot_ok = False
    data_health = {
        "data_dir": str(data_dir),
        "catalog_count": len(catalog_entries),
        "catalog_ok": len(catalog_entries) > 0,
        "snapshot_path": str(snap_path),
        "snapshot_generated_at": snapshot_generated_at,
        "snapshot_models": snapshot_models,
        "snapshot_ok": snapshot_ok,
    }

    report: dict[str, Any] = {
        "version": __version__,
        "python": {
            "executable": sys.executable,
            "version": platform.python_version(),
            "prefix": sys.prefix,
            "base_prefix": sys.base_prefix,
            "in_venv": sys.prefix != sys.base_prefix,
            "frozen": frozen,
        },
        "env": env_rows,
        "paths": {
            "root": str(settings.root),
            "config": str(settings.config_path),
            "config_exists": settings.config_path.exists(),
            "downloads": str(settings.downloads_path),
            "downloads_exists": settings.downloads_path.exists(),
            "var": str(settings.var_path),
            "logs": str(settings.logs_path),
            "db": str(settings.db_path),
            "db_exists": settings.db_path.exists(),
            "free_bytes": free,
        },
        "bundled_data": data_health,
        "adapters": [
            {
                "adapter_id": adapter.adapter_id,
                "brands": list(adapter.brands),
                "capabilities": sorted(c.value for c in adapter.capabilities),
            }
            for adapter in build_default_registry().all()
        ],
    }
    if json_output:
        _print_json(report)
        return

    table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan")
    table.add_column("检查项", no_wrap=True)
    table.add_column("结果", overflow="fold")
    table.add_row("版本", escape(report["version"]))
    table.add_row("Python", escape(f"{report['python']['version']} · {report['python']['executable']}"))
    if frozen:
        table.add_row("运行模式", "[green]免安装版（内置 Python 运行时，无需虚拟环境）[/green]")
    else:
        table.add_row("虚拟环境", ("[green]已启用[/green] " if report["python"]["in_venv"] else "[red]未启用[/red] ") + escape(report["python"]["prefix"]))
    if data_health["catalog_ok"]:
        table.add_row("内置机型目录", f"[green]正常[/green] {data_health['catalog_count']} 个机型条目 · {escape(data_health['data_dir'])}")
    else:
        table.add_row("内置机型目录", f"[red]未加载到机型数据[/red] · {escape(data_health['data_dir'])}")
    if data_health["snapshot_ok"]:
        snap_date = data_health["snapshot_generated_at"] or "未知日期"
        table.add_row("内置官方快照", f"[green]正常[/green] 生成日期 {escape(snap_date)} · 收录 {data_health['snapshot_models']} 个型号")
    else:
        table.add_row("内置官方快照", f"[red]快照文件缺失或损坏[/red] · {escape(data_health['snapshot_path'])}")
    for row in env_rows:
        status = "[green]已设置[/green]" if row["set"] else "[dim]未设置（可选）[/dim]"
        table.add_row(row["name"], f"{escape(row['value'] or '(默认)')} · {status}")
    table.add_row("项目根目录", escape(report["paths"]["root"]))
    table.add_row("配置文件", escape(f"{report['paths']['config']} ({'存在' if report['paths']['config_exists'] else '使用默认值'})"))
    table.add_row("下载目录", escape(report["paths"]["downloads"]))
    table.add_row("数据/日志", escape(f"{report['paths']['var']} · {report['paths']['logs']}"))
    if free is not None:
        table.add_row("运行目录磁盘可用空间", _fmt_size(free))
    console.print(table)
    if not (data_health["catalog_ok"] and data_health["snapshot_ok"]):
        console.print("[yellow]提示：内置只读数据不完整，请确认 data/ 目录随软件完整分发，或通过 OTA_ATLAS_HOME/data 指定有效数据目录。[/yellow]")
    console.print("[dim]doctor 为只读检查，不会修改系统环境变量。[/dim]")


# ----------------------------------------------------------------------- shell
@app.command("shell")
def shell_cmd(
    cwd: Optional[str] = typer.Option(
        None,
        "--cwd",
        help="交互会话初始工作目录（默认取当前目录；双击 OtaAtlas.exe 时取 exe 所在目录）",
    ),
) -> None:
    """进入带 ota 命令的交互会话（自动显示帮助；会话内输入 ota 回车查帮助）。"""
    err = shell_support_error(require_tty=True)
    if err:
        err_console.print(f"[bold red]无法进入交互终端：[/bold red]{escape(err)}")
        raise typer.Exit(code=1)
    work_dir = Path(cwd).expanduser().resolve() if cwd else Path.cwd()
    if not work_dir.is_dir():
        err_console.print(f"[bold red]初始目录不存在：[/bold red]{escape(str(work_dir))}")
        raise typer.Exit(code=2)
    raise typer.Exit(code=launch_interactive_shell(cwd=work_dir))


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
