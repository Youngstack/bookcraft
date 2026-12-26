"""Rich Typer CLI for BookCraft."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Literal, Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import IntPrompt, Prompt
from rich.table import Table

from bookcraft import __version__
from bookcraft.config import BookCraftConfig, load_config
from bookcraft.epub_optimizer import EpubOptimizer, EpubOptimizerError, read_epub_metadata
from bookcraft.kindle import KindleError, KindleSender
from bookcraft.metadata import MetadataFetcher
from bookcraft.models import BookMetadata
from bookcraft.txt_to_epub import convert_txt_to_epub
from bookcraft.zlib_client import ZlibClient, ZlibError

app = typer.Typer(
    name="bookcraft",
    help="个人电子书自动化流水线：Z-Library 搜书下载 → 元数据/高清封面与双模式精排 → 亚马逊原生 Send to Kindle 推送。",
    no_args_is_help=True,
)
kindle_app = typer.Typer(
    name="kindle",
    help="亚马逊原生 Send to Kindle（基于 OAuth + HTTP/S3 直传，非邮箱）。",
    no_args_is_help=True,
)
app.add_typer(kindle_app, name="kindle")

console = Console()


def _get_config(config_path: Optional[Path] = None) -> BookCraftConfig:
    cfg = load_config(config_path)
    cfg.ensure_dirs()
    return cfg


@app.command()
def version() -> None:
    """显示 BookCraft 版本号。"""
    console.print(f"bookcraft {__version__}")


@app.command()
def doctor(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="自定义 config.yaml 路径"),
) -> None:
    """检查本地依赖（zlib CLI、Calibre、Kindle 登录状态与工作目录）。"""
    cfg = _get_config(config)
    zlib_ok = ZlibClient(cfg.zlib).is_available()
    polish_ok = shutil.which("ebook-polish") is not None
    kindle_ok = KindleSender(cfg).is_logged_in()

    table = Table(title="BookCraft 环境自检", show_lines=True)
    table.add_column("组件", style="bold cyan")
    table.add_column("状态")
    table.add_column("说明")

    table.add_row(
        "Z-Library CLI (heartleo/zlib)",
        "[green]已安装[/green]" if zlib_ok else "[yellow]未安装[/yellow]",
        f"命令: {cfg.zlib.binary}" if zlib_ok else "运行: brew install heartleo/tap/zlib-cli",
    )
    table.add_row(
        "Calibre ebook-polish (可选)",
        "[green]已安装[/green]" if polish_ok else "[dim]未安装（不影响核心功能）[/dim]",
        "已启用自动润色" if polish_ok else "纯 Python 优化引擎可独立运行",
    )
    table.add_row(
        "Send to Kindle OAuth 凭证",
        "[green]已登录[/green]" if kindle_ok else "[yellow]未登录[/yellow]",
        str(cfg.resolved_kindle_token_path()) if kindle_ok else "运行: bookcraft kindle login",
    )
    table.add_row("下载目录", "[green]就绪[/green]", str(cfg.resolved_download_dir()))
    table.add_row("成品书库目录", "[green]就绪[/green]", str(cfg.resolved_output_dir()))
    console.print(table)


@app.command()
def search(
    query: str = typer.Argument(..., help="书名、作者或 ISBN"),
    ext: str = typer.Option("epub", "--ext", "-e", help="格式过滤，例如 epub / pdf / azw3 / all"),
    lang: Optional[str] = typer.Option(None, "--lang", "-l", help="语言过滤，例如 chinese / english"),
    count: int = typer.Option(10, "--count", "-n", help="返回结果数量"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="自定义 config.yaml 路径"),
) -> None:
    """在 Z-Library 中搜索电子书。"""
    cfg = _get_config(config)
    client = ZlibClient(cfg.zlib)
    try:
        with console.status(f"正在 Z-Library 搜索 `{query}` ({ext})..."):
            results = client.search(query, ext=ext, language=lang, count=count)
    except ZlibError as exc:
        console.print(f"[red]搜索失败：[/red]{exc}")
        raise typer.Exit(1)

    if not results:
        console.print("[yellow]未找到匹配的电子书。[/yellow]")
        return

    _render_candidates_table(results, query)


@app.command()
def download(
    book_ref: str = typer.Argument(..., help="搜索结果中的下载标识 (id:hash)"),
    output_dir: Optional[Path] = typer.Option(None, "--output-dir", "-o", help="保存目录"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="自定义 config.yaml 路径"),
) -> None:
    """从 Z-Library 下载指定电子书。"""
    cfg = _get_config(config)
    target_dir = output_dir or cfg.resolved_download_dir()
    client = ZlibClient(cfg.zlib)
    try:
        with console.status(f"正在下载 `{book_ref}`..."):
            saved_path = client.download(book_ref, target_dir)
    except ZlibError as exc:
        console.print(f"[red]下载失败：[/red]{exc}")
        raise typer.Exit(1)

    console.print(f"[green]下载完成：[/green]{saved_path}")


@app.command()
def optimize(
    input_file: Path = typer.Argument(..., exists=True, readable=True, help="待优化的 EPUB 或 TXT 文件路径"),
    output: Optional[Path] = typer.Option(None, "--output", "-o", help="输出文件路径（默认写入成品书库目录）"),
    deep: bool = typer.Option(False, "--deep", help="开启深度中文精排模式（TXT 输入将自动开启）"),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="手动指定书名"),
    author: Optional[str] = typer.Option(None, "--author", "-a", help="手动指定作者"),
    isbn: Optional[str] = typer.Option(None, "--isbn", help="手动指定 ISBN 用于精准抓取"),
    cover_url: Optional[str] = typer.Option(None, "--cover-url", help="手动指定高清封面图片 URL"),
    cover_file: Optional[Path] = typer.Option(None, "--cover-file", help="手动指定本地高清封面图片"),
    no_fetch: bool = typer.Option(False, "--no-fetch", help="跳过联网抓取元数据和封面"),
    send: bool = typer.Option(False, "--send", help="优化完成后直接通过原生 Send to Kindle 推送"),
    device: Optional[list[str]] = typer.Option(None, "--device", "-d", help="指定推送设备序列号"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="自定义 config.yaml 路径"),
) -> None:
    """优化 EPUB 或 TXT（自动分章转 EPUB）：补全信息、替换高清封面、精排版，并可选直推 Kindle。"""
    cfg = _get_config(config)
    is_txt = input_file.suffix.lower() == ".txt"
    mode: Literal["lossless", "deep"] = "deep" if (deep or is_txt) else cfg.optimizer.default_mode
    out_path = _run_optimize_flow(
        cfg=cfg,
        input_file=input_file,
        output_path=output,
        mode=mode,
        title=title,
        author=author,
        isbn=isbn,
        cover_url=cover_url,
        cover_file=cover_file,
        no_fetch=no_fetch,
    )
    console.print(f"[bold green]输出文件：[/bold green]{out_path}")

    if send:
        sender = KindleSender(cfg)
        try:
            with console.status("正在通过原生 Send to Kindle 直传推送..."):
                res = sender.send_book(out_path, target_devices=device)
        except KindleError as exc:
            console.print(f"[red]推送失败：[/red]{exc}")
            raise typer.Exit(1)
        console.print(f"[bold green]推送成功！[/bold green]Amazon SKU: {res.sku}")


@kindle_app.command("login")
def kindle_login(
    no_browser: bool = typer.Option(False, "--no-browser", help="不自动打开浏览器，仅打印登录链接"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="自定义 config.yaml 路径"),
) -> None:
    """通过亚马逊 OAuth 登录原生 Send to Kindle（不保存密码，不走邮箱）。"""
    import webbrowser

    cfg = _get_config(config)
    sender = KindleSender(cfg)
    oauth, signin_url = sender.start_oauth()

    if not no_browser:
        webbrowser.open(signin_url)

    console.print(
        Panel(
            "[bold]步骤 1：[/bold]已在默认浏览器中尝试打开亚马逊登录页（如未自动打开，请复制下方完整链接到浏览器）。\n"
            "[bold]步骤 2：[/bold]完成亚马逊账号登录（含两步验证）。\n"
            "[bold]步骤 3：[/bold]登录后页面可能会跳转到亚马逊的 [yellow]Looking for Something? (404)[/yellow] 页面——这是[bold green]正常现象[/bold green]！\n"
            "         只要浏览器地址栏里包含 [cyan]openid.oa2.authorization_code=[/cyan]，直接复制地址栏中的[bold]完整 URL[/bold] 粘贴到下方即可。",
            title="Amazon Send to Kindle OAuth 授权",
            border_style="blue",
        )
    )
    print(f"\n{signin_url}\n")

    redirect_url = Prompt.ask("请粘贴跳转后的完整 URL")
    try:
        with console.status("正在换取设备凭证并查询 Kindle 设备列表..."):
            devices = sender.finish_oauth(oauth, redirect_url)
    except KindleError as exc:
        console.print(f"[red]登录失败：[/red]{exc}")
        raise typer.Exit(1)

    console.print(f"[green]登录成功！凭证已保存至：[/green]{sender.token_path}")
    _render_devices_table(devices)


@kindle_app.command("devices")
def kindle_devices(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="自定义 config.yaml 路径"),
) -> None:
    """列出当前亚马逊账号下支持 Send to Kindle 的所有设备。"""
    cfg = _get_config(config)
    sender = KindleSender(cfg)
    try:
        with console.status("正在查询 Kindle 设备列表..."):
            devices = sender.list_devices()
    except KindleError as exc:
        console.print(f"[red]查询失败：[/red]{exc}")
        raise typer.Exit(1)

    _render_devices_table(devices)


@kindle_app.command("send")
def kindle_send(
    file_path: Path = typer.Argument(..., exists=True, readable=True, help="待推送的电子书文件（EPUB/PDF 等）"),
    device: Optional[list[str]] = typer.Option(
        None,
        "--device",
        "-d",
        help="目标设备序列号（可多次指定；留空则推送到默认或全部设备）",
    ),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="覆盖显示在 Kindle 上的书名"),
    author: Optional[str] = typer.Option(None, "--author", "-a", help="覆盖显示在 Kindle 上的作者"),
    force_convert: bool = typer.Option(False, "--force-convert", help="仅 PDF：让亚马逊重排为流式文本"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="自定义 config.yaml 路径"),
) -> None:
    """通过亚马逊原生 Send to Kindle 接口直传推送（非邮箱）。"""
    cfg = _get_config(config)
    sender = KindleSender(cfg)
    try:
        with console.status(f"正在直传推送 `{file_path.name}` 到 Amazon Send to Kindle..."):
            res = sender.send_book(
                file_path,
                target_devices=device,
                title=title,
                author=author,
                force_convert=force_convert,
            )
    except KindleError as exc:
        console.print(f"[red]推送失败：[/red]{exc}")
        raise typer.Exit(1)

    console.print(
        Panel(
            f"[bold]书名：[/bold]{res.title}\n"
            f"[bold]作者：[/bold]{res.author}\n"
            f"[bold]格式：[/bold]{res.format}\n"
            f"[bold]目标设备数：[/bold]{len(res.target_devices)} ({', '.join(res.target_devices)})\n"
            f"[bold]Amazon SKU：[/bold]{res.sku}",
            title="[green]Send to Kindle 推送成功[/green]",
            border_style="green",
        )
    )


@kindle_app.command("logout")
def kindle_logout(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="自定义 config.yaml 路径"),
) -> None:
    """注销并删除本地保存的 Send to Kindle 凭证。"""
    cfg = _get_config(config)
    KindleSender(cfg).logout()
    console.print("[green]已注销并清理本地 Send to Kindle 凭证。[/green]")


@app.command()
def pipeline(
    query: str = typer.Argument(..., help="书名、作者或 ISBN"),
    ext: str = typer.Option("epub", "--ext", "-e", help="目标格式，默认 epub"),
    lang: Optional[str] = typer.Option(None, "--lang", "-l", help="语言过滤"),
    deep: bool = typer.Option(False, "--deep", help="开启深度中文精排模式"),
    send: bool = typer.Option(False, "--send", help="优化完成后直接通过 Send to Kindle 推送"),
    device: Optional[list[str]] = typer.Option(None, "--device", "-d", help="指定推送设备序列号"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="自定义 config.yaml 路径"),
) -> None:
    """一条龙流程：Z-Library 搜书 → 选择下载 → 元数据/高清封面与精排 → 原生 Send to Kindle 推送。"""
    cfg = _get_config(config)
    zclient = ZlibClient(cfg.zlib)

    # 1. Search
    try:
        with console.status(f"正在 Z-Library 搜索 `{query}` ({ext})..."):
            results = zclient.search(query, ext=ext, language=lang)
    except ZlibError as exc:
        console.print(f"[red]搜索失败：[/red]{exc}")
        raise typer.Exit(1)

    if not results:
        console.print("[yellow]未找到匹配的电子书。[/yellow]")
        raise typer.Exit(0)

    _render_candidates_table(results, query)
    choice = IntPrompt.ask(
        f"请选择要下载的序号 (1-{len(results)}，输入 0 取消)",
        default=1,
    )
    if choice <= 0 or choice > len(results):
        console.print("[dim]已取消。[/dim]")
        raise typer.Exit(0)

    selected = results[choice - 1]

    # 2. Download
    try:
        with console.status(f"正在下载《{selected.title}》..."):
            downloaded = zclient.download(selected.download_ref, cfg.resolved_download_dir())
    except ZlibError as exc:
        console.print(f"[red]下载失败：[/red]{exc}")
        raise typer.Exit(1)
    console.print(f"[green]下载完成：[/green]{downloaded}")

    # 3. Optimize (if EPUB)
    final_file = downloaded
    if downloaded.suffix.lower() == ".epub":
        mode: Literal["lossless", "deep"] = "deep" if deep else cfg.optimizer.default_mode
        final_file = _run_optimize_flow(
            cfg=cfg,
            input_file=downloaded,
            output_path=None,
            mode=mode,
            title=selected.title,
            author=selected.author_display if selected.authors else None,
            isbn=None,
            cover_url=None,
            cover_file=None,
            no_fetch=False,
        )
    else:
        console.print(f"[yellow]当前格式为 {downloaded.suffix}，跳过 EPUB 排版优化。[/yellow]")

    # 4. Optional native Send to Kindle
    if send:
        sender = KindleSender(cfg)
        try:
            with console.status("正在通过原生 Send to Kindle 直传推送..."):
                res = sender.send_book(final_file, target_devices=device)
        except KindleError as exc:
            console.print(f"[red]推送失败：[/red]{exc}")
            raise typer.Exit(1)
        console.print(f"[bold green]推送成功！[/bold green]Amazon SKU: {res.sku}")
    else:
        console.print(f"[bold]成品文件已就绪：[/bold]{final_file}")
        console.print(f"[dim]如需推送到 Kindle，运行：bookcraft kindle send \"{final_file}\"[/dim]")


def _run_optimize_flow(
    *,
    cfg: BookCraftConfig,
    input_file: Path,
    output_path: Optional[Path],
    mode: Literal["lossless", "deep"],
    title: Optional[str],
    author: Optional[str],
    isbn: Optional[str],
    cover_url: Optional[str],
    cover_file: Optional[Path],
    no_fetch: bool,
) -> Path:
    working_epub = input_file
    tmp_dir_obj: tempfile.TemporaryDirectory[str] | None = None

    if input_file.suffix.lower() == ".txt":
        tmp_dir_obj = tempfile.TemporaryDirectory(prefix="bookcraft_txt_")
        tmp_epub = Path(tmp_dir_obj.name) / f"{input_file.stem}.epub"
        with console.status(f"正在将 TXT 自动分章并封装为 EPUB：{input_file.name}..."):
            conv = convert_txt_to_epub(
                input_file,
                tmp_epub,
                title=title,
                author=author or "",
                language=cfg.optimizer.default_language,
            )
        console.print(f"[green]TXT 自动分章完成：[/green]共识别 [bold]{conv.chapter_count}[/bold] 章")
        working_epub = conv.epub_path

    try:
        try:
            existing_meta = read_epub_metadata(working_epub)
        except EpubOptimizerError as exc:
            console.print(f"[red]读取 EPUB 失败：[/red]{exc}")
            raise typer.Exit(1)

        search_title = title or existing_meta.title or input_file.stem
        search_author = author or existing_meta.author_display
        search_isbn = isbn or existing_meta.isbn

        fetcher = MetadataFetcher(cfg.metadata)
        merged_meta: BookMetadata = existing_meta.model_copy(deep=True)
        candidate_cover_urls: list[str] = []
        if cover_url:
            candidate_cover_urls.append(cover_url)

        if not no_fetch:
            with console.status(f"正在多源抓取《{search_title}》的书籍信息与高清封面..."):
                online_meta, fetched_covers = fetcher.fetch_metadata(
                    search_title,
                    author=search_author,
                    isbn=search_isbn,
                )
                candidate_cover_urls.extend(fetched_covers)
                # Merge online metadata while preserving explicit user overrides
                for field in ("title", "publisher", "published_date", "language", "isbn", "description"):
                    val = getattr(online_meta, field)
                    if val and not getattr(merged_meta, field):
                        setattr(merged_meta, field, val)
                if online_meta.authors and not merged_meta.authors:
                    merged_meta.authors = online_meta.authors
                if online_meta.tags and not merged_meta.tags:
                    merged_meta.tags = online_meta.tags

        if title:
            merged_meta.title = title
        if author:
            merged_meta.authors = [a.strip() for a in author.split(",") if a.strip()]
        if isbn:
            merged_meta.isbn = isbn

        best_cover = None
        if cover_file or candidate_cover_urls:
            with console.status("正在比对并下载最高分辨率封面..."):
                best_cover = fetcher.fetch_best_cover(
                    candidate_cover_urls,
                    local_cover_path=cover_file,
                )

        safe_name = _sanitize_filename(merged_meta.title or input_file.stem)
        target_out = output_path or (cfg.resolved_output_dir() / f"{safe_name}.epub")

        optimizer = EpubOptimizer(cfg.optimizer)
        try:
            with console.status(f"正在执行 EPUB 优化（模式: {mode}）..."):
                report = optimizer.optimize(
                    working_epub,
                    target_out,
                    mode=mode,
                    metadata=merged_meta,
                    cover=best_cover,
                )
        except EpubOptimizerError as exc:
            console.print(f"[red]优化失败：[/red]{exc}")
            raise typer.Exit(1)

        lines = [
            f"[bold]模式：[/bold]{'深度中文精排 (deep)' if report.mode == 'deep' else '无损优化 (lossless)'}",
            f"[bold]书名 / 作者：[/bold]{merged_meta.title or '-'} / {merged_meta.author_display or '-'}",
            f"[bold]高清封面：[/bold]{f'{report.cover_resolution} ({report.cover_source})' if report.cover_updated else '保留原封面'}",
            f"[bold]中文精排 CSS：[/bold]{'已注入' if report.css_injected else '未启用（无损模式）'}",
            f"[bold]Calibre 润色：[/bold]{'已执行' if report.calibre_polished else '跳过'}",
        ]
        if report.kindle_fixes:
            lines.append("[bold]Kindle 兼容修复：[/bold]")
            lines.extend(f"  • {fix}" for fix in report.kindle_fixes)

        console.print(Panel("\n".join(lines), title="EPUB 优化报告", border_style="cyan"))
        return report.output_path
    finally:
        if tmp_dir_obj is not None:
            tmp_dir_obj.cleanup()


def _render_candidates_table(results, query: str) -> None:
    table = Table(title=f"Z-Library 搜索结果：{query}", show_lines=True)
    table.add_column("#", style="bold cyan", width=3)
    table.add_column("书名", style="bold")
    table.add_column("作者")
    table.add_column("年份", width=6)
    table.add_column("格式", width=6)
    table.add_column("大小", width=10)
    table.add_column("下载 ID (id:hash)", style="dim")

    for idx, book in enumerate(results, start=1):
        table.add_row(
            str(idx),
            book.title,
            book.author_display,
            book.year or "-",
            book.extension.upper() or "-",
            book.filesize or "-",
            book.download_ref,
        )
    console.print(table)


def _render_devices_table(devices) -> None:
    table = Table(title="已注册的 Kindle 设备", show_lines=True)
    table.add_column("设备名称", style="bold")
    table.add_column("序列号 (Serial Number)", style="cyan")
    for d in devices:
        table.add_row(d.name, d.serial_number)
    console.print(table)


def _sanitize_filename(name: str) -> str:
    cleaned = "".join("_" if ch in '\\/:*?"<>|' else ch for ch in name).strip(" .")
    return cleaned or "book"


if __name__ == "__main__":
    app()
