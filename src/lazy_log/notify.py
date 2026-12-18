"""Interactive desktop notification & edit loop for lazy-log.

Uses dunstify action buttons + rofi feedback prompt on SwayFX/Wayland,
with a clean terminal fallback when running headless without a display.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .collector import collect_all_by_date
from .config import Config
from .state import StateStore, bundle_item_ids, filter_unseen_bundle
from .summarizer import revise_bundle_rows, summarize_bundle_rows
from .writer_coffee_os import CoffeeOsClient

logger = logging.getLogger(__name__)


def _has_gui() -> bool:
    return bool(os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")) and bool(
        shutil.which("dunstify")
    )


def _format_preview(rows: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for i, r in enumerate(rows, 1):
        line = f"{i}. {r['task']} [{r.get('status', 'Completed')}]"
        if r.get("comments"):
            line += f"\n   note: {r['comments']}"
        lines.append(line)
    return "\n".join(lines)


def _dunstify_action(title: str, body: str) -> str:
    """Show dunstify notification with Approve/Edit/Skip actions."""
    cmd = [
        "dunstify",
        "-u",
        "normal",
        "-t",
        "0",
        "-a",
        "lazy-log",
        "-A",
        "approve,Approve & Log",
        "-A",
        "edit,Edit",
        "-A",
        "skip,Skip",
        title,
        body,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    return (res.stdout or "").strip()


def _prompt_edit_feedback(project: str, rows: list[dict[str, Any]], *, use_gui: bool) -> str:
    """Ask user for edit feedback via rofi (GUI) or stdin (terminal)."""
    if use_gui and shutil.which("rofi"):
        hint = _format_preview(rows).replace("\n", " | ")[:160]
        res = subprocess.run(
            ["rofi", "-dmenu", "-p", f"Edit {project}", "-mesg", hint],
            input="",
            capture_output=True,
            text=True,
            check=False,
        )
        return (res.stdout or "").strip()
    if use_gui and shutil.which("zenity"):
        res = subprocess.run(
            ["zenity", "--entry", "--title", f"Edit {project} log", "--text", _format_preview(rows)],
            capture_output=True,
            text=True,
            check=False,
        )
        return (res.stdout or "").strip()
    print("\nCurrent draft:")
    print(_format_preview(rows))
    return input("Edit instructions (blank to cancel): ").strip()


def _toast(title: str, body: str) -> None:
    if shutil.which("dunstify") and (os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY")):
        subprocess.run(["dunstify", "-t", "4000", "-a", "lazy-log", title, body], check=False)


def _interactive_review_batch(
    batch_path: Path,
    batch: dict[str, Any],
    cfg: Config,
    state: StateStore,
    client: CoffeeOsClient,
    *,
    dry_run: bool,
    force_tui: bool = False,
) -> str:
    """Run Approve / Edit / Skip loop for one pending batch. Returns outcome string."""
    use_gui = (not force_tui) and _has_gui()
    project = batch["project"]
    date_str = batch["date"]
    rows = batch["rows"]
    bundle = batch["bundle"]
    item_ids = batch.get("item_ids") or bundle_item_ids(bundle)

    while True:
        title = f"lazy-log: {project} ({date_str})"
        body = _format_preview(rows)

        if use_gui:
            action = _dunstify_action(title, body)
        else:
            print(f"\n=== {title} ===")
            print(body)
            choice = input("[a]pprove & log / [e]dit / [s]kip / [q]uit later: ").strip().lower()
            action = {"a": "approve", "e": "edit", "s": "skip"}.get(choice, "")

        if action == "approve":
            res = client.submit_rows(project, date_str, rows, dry_run=dry_run)
            if res.get("ok"):
                if not dry_run:
                    state.mark_logged(item_ids)
                state.remove_pending(batch_path)
                msg = f"Dry-run OK ({len(rows)} row)" if dry_run else f"Logged {len(res.get('posted', []))} row(s)"
                _toast(title, msg)
                return "approved"
            _toast(title, f"Error: {res.get('error', 'submit failed')}")
            return "error"

        if action == "skip":
            state.mark_skipped(item_ids)
            state.remove_pending(batch_path)
            return "skipped"

        if action == "edit":
            feedback = _prompt_edit_feedback(project, rows, use_gui=use_gui)
            if not feedback:
                continue
            try:
                rows = revise_bundle_rows(rows, feedback, bundle, cfg)
                batch["rows"] = rows
                state.save_pending(batch)
            except Exception as exc:
                logger.warning("Revision failed: %s", exc)
                _toast(title, f"Edit failed: {exc}")
            continue

        # Dismissed or quit: keep pending batch on disk for later review.
        return "deferred"


def queue_unseen_drafts(cfg: Config) -> list[tuple[Path, dict[str, Any]]]:
    """Collect unseen work activity and create pending draft files."""
    state = StateStore(
        cfg.resolve_path(cfg.orchestration.state_path),
        cfg.resolve_path(cfg.orchestration.pending_dir),
    )
    seen = state.seen_ids
    by_date = collect_all_by_date(cfg)

    created: list[tuple[Path, dict[str, Any]]] = []
    for date_str, bundles in by_date.items():
        for bundle in bundles:
            unseen = filter_unseen_bundle(bundle, seen)
            if not (unseen["commits"] or unseen["sessions"] or unseen["artifacts"]):
                continue
            rows = summarize_bundle_rows(unseen, cfg)
            if not rows:
                continue
            batch = {
                "id": f"{date_str}-{unseen['project'].replace('/', '_')}",
                "date": date_str,
                "project": unseen["project"],
                "rows": rows,
                "bundle": unseen,
                "item_ids": bundle_item_ids(unseen),
            }
            p = state.save_pending(batch)
            created.append((p, batch))
    return created


def review_pending(
    cfg: Config,
    *,
    dry_run: bool = False,
    force_tui: bool = False,
) -> dict[str, int]:
    """Review all saved pending batches via dunstify/rofi or terminal."""
    state = StateStore(
        cfg.resolve_path(cfg.orchestration.state_path),
        cfg.resolve_path(cfg.orchestration.pending_dir),
    )
    client = CoffeeOsClient(cfg.writer.coffee_os)
    counts = {"approved": 0, "skipped": 0, "deferred": 0, "error": 0}
    for path, batch in state.list_pending():
        outcome = _interactive_review_batch(
            path, batch, cfg, state, client, dry_run=dry_run, force_tui=force_tui
        )
        counts[outcome] = counts.get(outcome, 0) + 1
    return counts


__all__ = ["queue_unseen_drafts", "review_pending"]
