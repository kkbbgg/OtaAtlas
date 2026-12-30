"""Typer CLI for OtaAtlas: query (alias: search) / resolve / download / verify / parts / extract / history / cache / doctor."""

from __future__ import annotations

import json
import os
import platform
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
from ..core.models import Capability, DeviceQuery, OtaPackage, brand_label
from ..core.naming import humanize_fallback_reason
from ..core.runtime import Runtime, build_runtime
from ..download.downloader import Downloader, filename_from_url
from ..download.verify import verify_file
from ..infra.config import AppSettings, load_settings
from ..infra.logging import setup_logging
from ..infra.redact import redact_url, url_for_log
from ..payload.source import OpenedPayload, open_payload_from_local, open_payload_from_remote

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
    print(json.dumps(data, ensure_ascii=False, indent=2, default=str))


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


@app.command("search")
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
    """查询官方公开稳定版全量包（ota query 的别名，参数与行为完全一致）。"""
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
            console.print("[dim]下一步：ota download --package-id <package id>  （加 --probe 只探测不下载）[/dim]")
        finally:
            rt.close()


# --------------------------------------------------------------------- resolve
@app.command("resolve")
def resolve_cmd(
    link: str = typer.Argument(..., help="官方 OTA 动态链接或直链（downloadCheck / gauss / 小米 CDN）"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """解析官方动态链接为 CDN 下载直链（不下载）。"""
    with _guard(json_output):
        rt = _runtime()
        try:
            result = rt.resolver.resolve_text(link)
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
            if json_output:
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
    if not source.lower().startswith(("http://", "https://")):
        raise InvalidQueryError(f"文件不存在，且不是官方链接：{source}")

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


# ----------------------------------------------------------------------- parts
@app.command("parts")
def parts_cmd(
    source: Optional[str] = typer.Argument(None, help="本地 zip 或官方链接（downloadCheck / 直链）"),
    package_id: Optional[str] = typer.Option(None, "--package-id", help="使用最近一次 query 结果中的 package id"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """列出全量包 payload 中的分区（大小、操作类型、SHA256、是否可抽取）。"""
    with _guard(json_output):
        if bool(source) == bool(package_id):
            raise typer.BadParameter("请提供本地 zip/官方链接，或使用 --package-id（二选一）")
        rt = _runtime()
        opened: OpenedPayload | None = None
        try:
            opened, label = _open_payload(rt, source, package_id)
            infos = opened.extractor.partitions()
            manifest = opened.extractor.manifest
            if json_output:
                _print_json(
                    {
                        "source": label,
                        "source_mode": opened.source_mode,
                        "meta": opened.meta,
                        "block_size": manifest.block_size,
                        "manifest_size": manifest.manifest_size,
                        "partition_count": len(infos),
                        "partitions": [info.model_dump(mode="json") for info in infos],
                    }
                )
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
            rt.close()


# --------------------------------------------------------------------- extract
@app.command("extract")
def extract_cmd(
    source: Optional[str] = typer.Argument(None, help="本地 zip 或官方链接（downloadCheck / 直链）"),
    package_id: Optional[str] = typer.Option(None, "--package-id", help="使用最近一次 query 结果中的 package id"),
    partitions: Optional[str] = typer.Option(None, "-p", "--partitions", help="逗号分隔的分区名，例如 boot,init_boot"),
    all_parts: bool = typer.Option(False, "--all", help="抽取全部分区（跳过含增量操作的分区）"),
    output_dir: Optional[Path] = typer.Option(None, "-o", "--output-dir", help="输出目录（默认 config 中的 extracted）"),
    force: bool = typer.Option(False, "--force", help="覆盖已存在且哈希不一致的目标文件"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """从全量包 payload 中按需抽取指定分区镜像（远程只拉取所需数据块）。"""
    with _guard(json_output):
        if bool(source) == bool(package_id):
            raise typer.BadParameter("请提供本地 zip/官方链接，或使用 --package-id（二选一）")
        if not partitions and not all_parts:
            raise typer.BadParameter("请使用 -p/--partitions 指定分区，或使用 --all")
        rt = _runtime()
        opened: OpenedPayload | None = None
        progress: Progress | None = None
        try:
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
                _print_json(
                    {
                        "source": label,
                        "source_mode": opened.source_mode,
                        "output_dir": str(dest_dir),
                        "results": [r.model_dump(mode="json") for r in results],
                        "skipped_unsupported": skipped_unsupported,
                    }
                )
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
            rt.close()


# -------------------------------------------------------------------- download
@app.command("download")
def download_cmd(
    target: Optional[str] = typer.Argument(None, help="官方 OTA 动态链接或直链"),
    package_id: Optional[str] = typer.Option(None, "--package-id", help="使用最近一次 query 结果中的 package id"),
    output_dir: Optional[Path] = typer.Option(None, "--output-dir", "-o", help="下载目录（默认 config 中的 downloads）"),
    md5: Optional[str] = typer.Option(None, "--md5", help="期望的整包 MD5（可选）"),
    sha256: Optional[str] = typer.Option(None, "--sha256", help="期望的整包 SHA256（可选）"),
    segments: Optional[int] = typer.Option(None, "--segments", help="并发分段数（默认取配置）"),
    probe_only: bool = typer.Option(False, "--probe", help="只解析并探测大小/断点续传支持，不下载"),
    original_name: bool = typer.Option(False, "--original-name", help="保留原始文件名（不使用“英文设备名+版本+地区”友好命名）"),
    mirror: Optional[list[str]] = typer.Option(None, "--mirror", help="备用镜像 URL（可多次指定；主链接失败时自动切换）"),
    json_output: bool = typer.Option(False, "--json", help="以 JSON 输出"),
) -> None:
    """解析（如需要）并下载全量包，支持断点续传与整包哈希校验。"""
    with _guard(json_output):
        if bool(target) == bool(package_id):
            raise typer.BadParameter("请提供 TARGET 链接，或使用 --package-id（二选一）")
        rt = _runtime()
        downloader: Downloader | None = None
        try:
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
                resolved_result = rt.resolver.resolve_text(target)
                resolved = resolved_result.resolved
                expected_md5 = md5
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
            if probe_only:
                info = downloader.probe(url=resolved.url, headers=resolved.required_headers, re_resolve=re_resolve)
                if json_output:
                    _print_json(info)
                    return
                table = Table(box=box.SIMPLE_HEAVY, header_style="bold cyan", show_header=False)
                table.add_column("字段", style="bold", no_wrap=True)
                table.add_column("值", overflow="fold")
                table.add_row("直链主机", escape(info["host"]))
                table.add_row("HTTP 状态", str(info["status"]))
                table.add_row("文件大小", _fmt_size(info["total_size"]))
                table.add_row("支持 Range", "是" if info["accept_ranges"] else "否")
                table.add_row("ETag", escape(str(info["etag"] or "-")))
                console.print(table)
                return

            if not json_output:
                console.print(f"[bold]下载[/bold] {escape(filename or '-')}")
                console.print(f"[dim]直链主机：{escape(url_for_log(resolved.url))}[/dim]")
                if resolved.expires_at:
                    console.print(f"[dim]直链过期：{_fmt_dt(resolved.expires_at)}（剩余 {resolved.ttl_seconds} 秒）[/dim]")

            progress_cb = None
            progress: Progress | None = None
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
                task_id = progress.add_task(escape(filename or "download"), total=resolved.size_bytes or None)
                progress.start()

                def progress_cb(done: int, total: int, speed: float) -> None:  # type: ignore[misc]
                    if progress is None or task_id is None:
                        return
                    progress.update(task_id, completed=done, total=total or None)

            try:
                result = downloader.download(
                    url=resolved.url,
                    mirror_urls=mirror_list,
                    expected_md5=expected_md5,
                    expected_sha256=expected_sha256,
                    headers=resolved.required_headers,
                    dest_dir=output_dir or rt.settings.downloads_path,
                    re_resolve=re_resolve,
                    progress=progress_cb,
                    segments=segments,
                    naming_plan=plan,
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
            if json_output:
                _print_json(result)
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
            else:
                table.add_row("校验", "[yellow]未提供官方哈希，仅完成下载与大小检查[/yellow]")
            table.add_row("续传", "是" if result.resumed else "否")
            table.add_row("耗时", f"{result.elapsed_seconds:.1f} 秒")
            console.print(table)
        finally:
            if downloader is not None:
                downloader.close()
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
    on_d = value.upper().startswith("D:") if value else False
    return {"name": name, "value": value, "on_d_drive": on_d, "set": bool(value)}


@app.command("doctor")
def doctor_cmd(json_output: bool = typer.Option(False, "--json", help="以 JSON 输出")) -> None:
    """环境自检：虚拟环境隔离、缓存变量、D 盘路径、适配器状态（只读）。"""
    settings: AppSettings = load_settings()
    env_rows = [_env_row(name) for name in ("TEMP", "TMP", "PIP_CACHE_DIR", "UV_CACHE_DIR")]
    try:
        free = shutil.disk_usage(settings.root).free
    except OSError:
        free = None
    report: dict[str, Any] = {
        "version": __version__,
        "python": {
            "executable": sys.executable,
            "version": platform.python_version(),
            "prefix": sys.prefix,
            "base_prefix": sys.base_prefix,
            "in_venv": sys.prefix != sys.base_prefix,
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
    table.add_row("虚拟环境", ("[green]已启用[/green] " if report["python"]["in_venv"] else "[red]未启用[/red] ") + escape(report["python"]["prefix"]))
    for row in env_rows:
        status = "[green]D 盘[/green]" if row["on_d_drive"] else ("[red]未生效/非 D 盘[/red]" if row["set"] else "[red]未设置[/red]")
        table.add_row(row["name"], f"{escape(row['value'] or '(空)')} · {status}")
    table.add_row("项目根目录", escape(report["paths"]["root"]))
    table.add_row("配置文件", escape(f"{report['paths']['config']} ({'存在' if report['paths']['config_exists'] else '使用默认值'})"))
    table.add_row("下载目录", escape(report["paths"]["downloads"]))
    table.add_row("数据/日志", escape(f"{report['paths']['var']} · {report['paths']['logs']}"))
    if free is not None:
        table.add_row("D 盘可用", _fmt_size(free))
    console.print(table)
    console.print("[dim]doctor 为只读检查，不会修改系统环境变量。[/dim]")


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
