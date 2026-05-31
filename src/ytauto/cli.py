"""ytauto CLI."""

from __future__ import annotations

import random
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from .config import DATA_DIR, ensure_data_dirs, load_config
from .ingest import list_channel_videos
from .pipeline import process_url
from .queue import Queue, Status
from .upload import run_oauth_flow, upload_clip
from .utils import get_logger

# `.discover` and `.analytics` are imported lazily inside their commands so
# `ytauto status` etc. never pay the import cost of yt-dlp/google libs.

app = typer.Typer(help="Semi-auto YouTube Shorts factory.", no_args_is_help=True)
console = Console()
log = get_logger(__name__)


@app.command()
def auth() -> None:
    """Run the YouTube OAuth flow (one-time)."""
    run_oauth_flow()


@app.command()
def process(
    url: str,
    mode: str = typer.Option(
        "auto", "--mode", "-m",
        help="Output mode: auto (use config) | single | compilation.",
    ),
    force: bool = typer.Option(
        False, "--force", "-f",
        help="Bypass the already-processed de-dup check (e.g. for A/B comparing modes).",
    ),
) -> None:
    """Process a single source URL end-to-end (no upload)."""
    cfg = load_config()
    mode_arg = None if mode == "auto" else mode
    if mode_arg not in (None, "single", "compilation"):
        console.print(f"[red]Invalid --mode {mode!r}. Use auto | single | compilation.[/]")
        raise typer.Exit(2)
    ids = process_url(cfg, url, mode=mode_arg, force=force)
    if ids:
        console.print(f"\n[bold green]Done.[/] Added clips: {ids}")
        console.print("Next: [cyan]ytauto queue[/] to review, then [cyan]ytauto upload[/].")


@app.command()
def run() -> None:
    """Pull new videos from configured sources and process them."""
    cfg = load_config()
    if not cfg.sources:
        console.print("[yellow]No sources configured in config.yaml[/]")
        return
    for src in cfg.sources:
        console.print(f"\n[bold]→ {src.url}[/]")
        if src.type == "video":
            urls = [src.url]
        else:
            urls = list_channel_videos(src.url, max_count=src.max_per_run)
        for u in urls:
            try:
                process_url(cfg, u)
            except Exception as e:
                log.error(f"Failed on {u}: {e}")


@app.command("queue")
def show_queue() -> None:
    """Show the review queue."""
    q = Queue.load()
    if not q.items:
        console.print("[dim]Queue is empty. Run `ytauto process <url>` to add some clips.[/]")
        return
    table = Table(title="Clip Queue", show_lines=False)
    table.add_column("ID", style="cyan", justify="right")
    table.add_column("Status", style="magenta")
    table.add_column("Title", style="white")
    table.add_column("Dur", justify="right")
    table.add_column("Source")
    for it in q.items:
        table.add_row(
            str(it.id),
            it.status.value,
            (it.suggested_title or it.hook)[:55],
            f"{it.end - it.start:.0f}s",
            it.source_title[:30],
        )
    console.print(table)


@app.command()
def preview(clip_id: int) -> None:
    """Open the processed (or final) clip in the system's default player."""
    q = Queue.load()
    item = q.get(clip_id)
    path = item.final_path or item.processed_path
    if not path:
        console.print(f"[red]Clip #{clip_id} has no video to preview.[/]")
        raise typer.Exit(1)
    opener = shutil.which("xdg-open") or shutil.which("open")
    if opener:
        subprocess.Popen([opener, path])
        console.print(f"Opening {path}")
    else:
        console.print(f"Path: {path}")


@app.command("mark-ready")
def mark_ready(clip_id: int) -> None:
    """Promote a PROCESSED clip to READY.

    Sets `final_path = processed_path` so `ytauto upload` will pick it up.
    Mostly a back-compat helper for clips that predate the auto-READY
    pipeline; new clips are marked READY by `process_url` directly.
    """
    q = Queue.load()
    item = q.get(clip_id)
    if item.status == Status.UPLOADED:
        console.print(
            f"[red]Clip #{clip_id} is already UPLOADED (youtube_id={item.youtube_id}).[/]\n"
            "Refusing to mark READY — that would queue a duplicate upload."
        )
        raise typer.Exit(1)
    if not item.processed_path or not Path(item.processed_path).exists():
        console.print(f"[red]Clip #{clip_id} has no processed video on disk.[/]")
        raise typer.Exit(1)
    if not item.final_path:
        item.final_path = item.processed_path
    item.status = Status.READY
    q.save()
    console.print(
        f"[green]✓ Clip #{clip_id} marked READY[/] (final_path = {item.final_path})"
    )


@app.command()
def skip(clip_id: int) -> None:
    """Mark a clip as skipped."""
    q = Queue.load()
    item = q.get(clip_id)
    item.status = Status.SKIPPED
    q.save()
    console.print(f"Skipped clip #{clip_id}.")


@app.command()
def upload(
    jitter: bool = typer.Option(False, "--jitter", help="Randomize delay before each upload (anti-pattern detection)."),
    only: int = typer.Option(0, "--only", help="Upload just this clip ID."),
) -> None:
    """Upload all READY clips (capped by daily_limit)."""
    cfg = load_config()
    ensure_data_dirs()
    q = Queue.load()

    if only:
        targets = [q.get(only)]
    else:
        targets = q.by_status(Status.READY)

    if not targets:
        console.print("[dim]Nothing READY to upload.[/]")
        return

    # Enforce daily limit
    today = datetime.now(timezone.utc).date()
    today_count = sum(
        1
        for i in q.items
        if i.uploaded_at and datetime.fromisoformat(i.uploaded_at).date() == today
    )
    remaining = max(0, cfg.upload.daily_limit - today_count)
    if remaining == 0:
        console.print(f"[yellow]Daily limit ({cfg.upload.daily_limit}) reached.[/]")
        return
    targets = targets[:remaining]

    for item in targets:
        if not item.final_path or not Path(item.final_path).exists():
            log.warning(f"Skipping #{item.id}: no final_path.")
            continue
        if jitter:
            delay = random.randint(0, cfg.upload.jitter_minutes * 60)
            console.print(f"⏳ Jitter sleep: {delay}s before clip #{item.id}")
            time.sleep(delay)
        try:
            video_id = upload_clip(cfg, item, Path(item.final_path))
            item.youtube_id = video_id
            item.status = Status.UPLOADED
        except Exception as e:
            log.error(f"Upload failed for #{item.id}: {e}")
            item.status = Status.FAILED
        finally:
            q.save()


@app.command()
def discover(
    limit: int = typer.Option(10, "--limit", help="Max candidates to show."),
    json_out: bool = typer.Option(False, "--json", help="Output JSON (for scripts)."),
) -> None:
    """Search YouTube for new long-form source videos using `discovery.queries`.

    Filters by view-velocity / duration / recency / channel-allowlist from
    config. Prints a ranked table; the `auto` command consumes the same
    function programmatically.
    """
    from .discover import discover_candidates  # lazy: heavy yt-dlp import

    cfg = load_config()
    hits = discover_candidates(cfg, limit=limit)
    if json_out:
        import json as _json

        console.print_json(_json.dumps(hits))
        return
    if not hits:
        console.print("[dim]No candidates passed filters. "
                      "Tweak `discovery.queries` or lower `min_views_per_hour`.[/]")
        return
    table = Table(title=f"Top {len(hits)} candidates", show_lines=False)
    table.add_column("#", style="cyan", justify="right")
    table.add_column("Title", style="white")
    table.add_column("Channel", style="green")
    table.add_column("Dur", justify="right")
    table.add_column("Views", justify="right")
    table.add_column("Age", justify="right")
    table.add_column("v/hr", justify="right", style="magenta")
    for i, e in enumerate(hits, 1):
        table.add_row(
            str(i),
            e["title"][:55],
            (e["channel"] or "")[:25],
            f"{e['duration'] // 60}m",
            f"{e['view_count']:,}",
            f"{e['age_hours'] / 24:.1f}d",
            f"{e['velocity']:.0f}",
        )
    console.print(table)


@app.command("pull-metrics")
def pull_metrics_cmd(
    only: int = typer.Option(0, "--only", help="Pull metrics for just this clip ID."),
) -> None:
    """Snapshot YouTube Analytics for uploaded clips into the queue.

    First-time use after upgrading: requires re-authenticating because
    the analytics scope is new — run `ytauto auth` if you see a scope error.
    """
    from .analytics import pull_metrics  # lazy: google libs

    cfg = load_config()
    rows = pull_metrics(
        only_id=only or None,
        max_age_days=cfg.analytics.max_age_days,
    )
    if not rows:
        console.print("[dim]No metrics pulled (no eligible clips, or all queries failed).[/]")
        return
    console.print(f"[green]✓ Recorded {len(rows)} metric snapshot(s).[/]")


@app.command()
def auto(
    dry_run: bool = typer.Option(False, "--dry-run", help="Print plan, don't execute."),
    skip_discover: bool = typer.Option(False, "--no-discover",
                                       help="Don't search for new sources; only drain queue."),
    mode: str = typer.Option(
        "auto", "--mode", "-m",
        help="Per-run output mode: auto (use config) | single | compilation. "
             "Only affects sources processed during *this* run.",
    ),
) -> None:
    """Daily autonomous loop: discover → process → mark-ready → upload.

    Logic:
      1. Compute today's remaining upload budget (`daily_limit` minus today's uploads).
      2. If anything PROCESSED or READY exists, drain it first (don't burn discover quota).
      3. Else discover top candidates and process them until budget is filled.
      4. Auto-promote any leftover PROCESSED → READY (legacy items).
      5. Upload up to remaining budget.
    """
    cfg = load_config()
    ensure_data_dirs()
    q = Queue.load()

    mode_arg = None if mode == "auto" else mode
    if mode_arg not in (None, "single", "compilation"):
        console.print(f"[red]Invalid --mode {mode!r}. Use auto | single | compilation.[/]")
        raise typer.Exit(2)

    today = datetime.now(timezone.utc).date()
    today_count = sum(
        1 for i in q.items
        if i.uploaded_at and datetime.fromisoformat(i.uploaded_at).date() == today
    )
    remaining = max(0, cfg.upload.daily_limit - today_count)
    console.print(
        f"[bold]auto[/]  daily_limit={cfg.upload.daily_limit}  "
        f"today_uploaded={today_count}  remaining={remaining}"
    )
    if remaining == 0:
        console.print("[yellow]Daily limit reached. Nothing to do.[/]")
        return

    # Step 1: drain existing READY first.
    ready = q.by_status(Status.READY)
    processed = q.by_status(Status.PROCESSED)
    plan_uploads: list[int] = [it.id for it in ready[:remaining]]
    plan_promote: list[int] = []
    plan_process: list[str] = []

    # Step 2: promote PROCESSED to fill the rest.
    needed = remaining - len(plan_uploads)
    if needed > 0:
        for it in processed[:needed]:
            plan_promote.append(it.id)
            plan_uploads.append(it.id)

    # Step 3: only discover if we still don't have enough.
    needed = remaining - len(plan_uploads)
    if needed > 0 and not skip_discover:
        from .discover import discover_candidates  # lazy
        hits = discover_candidates(cfg, limit=max(needed, 3))
        # Take the top `needed` URLs to process. Each source produces N
        # clips, so one source URL is usually enough — but allow more if
        # daily_limit is high and queue is empty.
        for h in hits[:needed]:
            plan_process.append(h["url"])

    console.print(
        f"  plan: process={len(plan_process)} promote={len(plan_promote)} "
        f"upload={len(plan_uploads)}"
    )
    if dry_run:
        for u in plan_process:
            console.print(f"    process: {u}")
        for cid in plan_promote:
            console.print(f"    promote: #{cid}")
        for cid in plan_uploads:
            console.print(f"    upload:  #{cid}")
        return

    # Execute.
    for url in plan_process:
        try:
            new_ids = process_url(cfg, url, mode=mode_arg)
            # Take the first successful clip; leave the rest as PROCESSED
            # for future days.
            if new_ids:
                plan_promote.append(new_ids[0])
                plan_uploads.append(new_ids[0])
        except Exception as e:
            log.error(f"process {url} failed: {e}")

    # Reload queue (process_url mutates it).
    q = Queue.load()
    for cid in plan_promote:
        try:
            it = q.get(cid)
            if it.status == Status.UPLOADED:
                continue
            if not it.processed_path or not Path(it.processed_path).exists():
                log.warning(f"#{cid} has no processed_path; skipping promote.")
                continue
            if not it.final_path:
                it.final_path = it.processed_path
            it.status = Status.READY
        except KeyError:
            log.warning(f"#{cid} not found in queue (post-process).")
    q.save()

    # Cap uploads at remaining; de-dup ids.
    seen_ids: set[int] = set()
    upload_ids = [i for i in plan_uploads if not (i in seen_ids or seen_ids.add(i))][:remaining]
    for cid in upload_ids:
        try:
            it = q.get(cid)
            if it.status != Status.READY or not it.final_path:
                continue
            if not Path(it.final_path).exists():
                log.warning(f"#{cid} final_path missing on disk; skipping.")
                continue
            # Always jitter in `auto` mode — cron should call this at the
            # same time daily, but the actual upload time should vary.
            delay = random.randint(0, cfg.upload.jitter_minutes * 60)
            console.print(f"⏳ Jitter sleep: {delay}s before clip #{cid}")
            time.sleep(delay)
            video_id = upload_clip(cfg, it, Path(it.final_path))
            it.youtube_id = video_id
            it.status = Status.UPLOADED
        except Exception as e:
            log.error(f"upload #{cid} failed: {e}")
            try:
                q.get(cid).status = Status.FAILED
            except KeyError:
                pass
        finally:
            q.save()

    console.print("[bold green]✓ auto run complete.[/]")


@app.command()
def clean() -> None:
    """Delete artifacts older than retention_days for clips that are uploaded or skipped."""
    cfg = load_config()
    q = Queue.load()
    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg.retention_days)
    removed = 0
    for it in q.items:
        if it.status not in (Status.UPLOADED, Status.SKIPPED):
            continue
        created = datetime.fromisoformat(it.created_at)
        if created > cutoff:
            continue
        for p in (it.processed_path, it.final_path):
            if p and Path(p).exists():
                Path(p).unlink()
                removed += 1
    console.print(f"Removed {removed} files older than {cfg.retention_days}d.")


@app.command()
def status() -> None:
    """One-line health check."""
    cfg = load_config()
    q = Queue.load()
    counts = {s.value: len(q.by_status(s)) for s in Status}
    console.print(
        f"Niche: [bold]{cfg.channel.niche}[/]  |  "
        f"Sources: {len(cfg.sources)}  |  "
        f"Queue: {counts}"
    )
    if not cfg.groq_api_key:
        console.print("[red]⚠️  GROQ_API_KEY not set in .env[/]")
    if not (DATA_DIR / "youtube_token.json").exists():
        console.print("[yellow]⚠️  YouTube not authenticated — run `ytauto auth`[/]")


if __name__ == "__main__":
    # Allow `python -m ytauto.cli`
    app()
