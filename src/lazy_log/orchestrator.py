"""Orchestration layer for lazy-log.

Chains the pipeline stages together:

    Collector  ->  Summarizer  ->  Writer

and adds run-level concerns: config loading, CLI overrides, logging to
``logs/`` (JSONL submissions + a human-readable dry-run markdown preview),
optional collector JSON dumps, and robust per-project error handling so a
single bad repo never aborts the whole run.

This module owns only ``src/lazy_log/orchestrator.py``. It imports the
collector, summarizer, writer and config modules but none of them import it,
so there is no circular dependency.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from .collector import collect_all, collect_all_by_date
from .config import Config, load_config
from .notify import queue_unseen_drafts, review_pending
from .state import StateStore, bundle_item_ids
from .summarizer import summarize_all, summarize_bundle_rows
from .writer import write_all
from .writer_coffee_os import CoffeeOsClient

logger = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Core pipeline
# --------------------------------------------------------------------------- #
def run_pipeline(
    cfg: Config,
    *,
    dry_run: bool,
    mode_override: str | None = None,
    date_str: str | None = None,
    verbose: bool = False,
) -> dict:
    """Run the full Collector -> Summarizer -> Writer pipeline.

    Args:
        cfg: Fully-resolved :class:`Config` (overrides already applied).
        dry_run: When True, force the writer into dry-run dispatch regardless
            of ``cfg.writer.mode``.
        mode_override: If set, overrides ``cfg.writer.mode`` (used for logging
            and writer dispatch unless ``dry_run`` forces dry-run).
        date_str: Explicit ``YYYY-MM-DD`` for the run (testing). Defaults to
            today's date.
        verbose: Emit extra debug logging.

    Returns:
        A summary dict with keys: ``date``, ``dry_run``, ``mode``,
        ``projects_total``, ``projects_with_commits``, ``writes``,
        ``collector_output``, ``summarized``.
    """
    # --- effective mode / date -------------------------------------------- #
    original_mode = cfg.writer.mode
    if mode_override:
        cfg.writer.mode = mode_override
    effective_mode = "dry-run" if dry_run else cfg.writer.mode

    date_str = date_str or datetime.now().date().isoformat()

    if verbose:
        logger.debug(
            "run_pipeline start: date=%s dry_run=%s mode_override=%r "
            "effective_mode=%s original_mode=%s",
            date_str, dry_run, mode_override, effective_mode, original_mode,
        )

    # --- log dir ---------------------------------------------------------- #
    log_dir = cfg.log_dir_path
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:  # pragma: no cover - filesystem edge case
        logger.warning("Could not create log dir %s: %s", log_dir, exc)

    # --- Stage 1: Collector ---------------------------------------------- #
    logger.info("Collecting commits (since=%r, until=%r, author=%r)",
                cfg.effective_since, cfg.until_date, cfg.author or "<all>")
    try:
        collector_output = collect_all(cfg)
    except Exception as exc:  # last-resort guard
        logger.exception("Collector failed catastrophically: %s", exc)
        collector_output = []

    if not cfg.repos:
        logger.warning("No repos configured; nothing to collect.")

    # Optional collector JSON dump.
    if cfg.orchestration.save_collector_json:
        _save_collector_json(cfg, collector_output, date_str, log_dir, verbose)

    # --- Stage 2: Summarizer --------------------------------------------- #
    logger.info("Summarizing %d project(s)", len(collector_output))
    try:
        summarized = summarize_all(collector_output, cfg, date_str)
    except Exception as exc:  # last-resort guard
        logger.exception("Summarizer failed catastrophically: %s", exc)
        summarized = []

    # --- Stage 3: Writer -------------------------------------------------- #
    # Skip the writer entirely for projects with no commits / empty entry,
    # but still record them as skipped in the run log.
    active_items = [
        item for item in summarized
        if item.get("commits_count", 0) > 0 and (item.get("entry") or "").strip()
    ]
    skipped_items = [item for item in summarized if item not in active_items]

    writes: list[dict] = []
    write_by_project: dict[str, dict] = {}

    if active_items:
        try:
            results = write_all(active_items, cfg.writer, date_str, dry_run=dry_run)
        except Exception as exc:  # last-resort guard
            logger.exception("Writer failed: %s", exc)
            results = [
                {
                    "mode": effective_mode,
                    "ok": False,
                    "error": f"writer error: {exc}",
                    "project": item.get("project", ""),
                    "skipped": False,
                }
                for item in active_items
            ]
        for item, result in zip(active_items, results):
            result.setdefault("project", item.get("project", ""))
            writes.append(result)
            write_by_project[item.get("project", "")] = result

    for item in skipped_items:
        project = item.get("project", "")
        logger.info("Skipping writer for %s (no commits / empty entry)", project)
        skipped_result = {
            "mode": effective_mode,
            "ok": True,
            "skipped": True,
            "would_submit": {
                "project": project,
                "date": date_str,
                "entry": item.get("entry", ""),
            },
            "project": project,
        }
        writes.append(skipped_result)
        write_by_project[project] = skipped_result

    # --- Run logging ------------------------------------------------------ #
    _append_submissions_jsonl(
        cfg, summarized, write_by_project, date_str, effective_mode, dry_run, log_dir
    )
    if dry_run:
        _write_dry_run_preview(
            cfg, collector_output, summarized, date_str, log_dir, verbose
        )

    # --- Summary ---------------------------------------------------------- #
    projects_total = len(summarized)
    projects_with_commits = sum(
        1 for item in summarized if item.get("commits_count", 0) > 0
    )

    summary = {
        "date": date_str,
        "dry_run": dry_run,
        "mode": effective_mode,
        "original_mode": original_mode,
        "projects_total": projects_total,
        "projects_with_commits": projects_with_commits,
        "writes": writes,
        "collector_output": collector_output,
        "summarized": summarized,
    }
    logger.info(
        "Run complete: date=%s mode=%s projects=%d with_commits=%d dry_run=%s",
        date_str, effective_mode, projects_total, projects_with_commits, dry_run,
    )
    return summary


# --------------------------------------------------------------------------- #
# Logging helpers
# --------------------------------------------------------------------------- #
def _save_collector_json(
    cfg: Config,
    collector_output: list[dict],
    date_str: str,
    log_dir: Path,
    verbose: bool,
) -> None:
    """Write the collector output to JSON if configured."""
    raw_path = cfg.orchestration.collector_json_path
    out_path = Path(raw_path.replace("{date}", date_str))
    # The configured path already includes its own directory (e.g. "logs/...").
    # Just ensure its parent directory exists; do not re-anchor under log_dir.
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(collector_output, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info("Saved collector JSON -> %s", out_path)
        if verbose:
            logger.debug("collector JSON bytes: %d", out_path.stat().st_size)
    except OSError as exc:
        logger.warning("Failed to write collector JSON %s: %s", out_path, exc)


def _append_submissions_jsonl(
    cfg: Config,
    summarized: list[dict],
    write_by_project: dict[str, dict],
    date_str: str,
    effective_mode: str,
    dry_run: bool,
    log_dir: Path,
) -> None:
    """Append one JSONL record per project to submissions-YYYY-MM-DD.jsonl."""
    jsonl_path = log_dir / f"submissions-{date_str}.jsonl"
    try:
        with jsonl_path.open("a", encoding="utf-8") as fh:
            for item in summarized:
                project = item.get("project", "")
                entry = item.get("entry", "")
                result = write_by_project.get(project, {})
                record = {
                    "timestamp": datetime.now().isoformat(),
                    "project": project,
                    "date": date_str,
                    "entry": entry,
                    "mode": effective_mode,
                    "result": result,
                    "dry_run": dry_run,
                }
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        logger.info("Appended run log -> %s", jsonl_path)
    except OSError as exc:
        logger.warning("Failed to write submissions JSONL %s: %s", jsonl_path, exc)


def _write_dry_run_preview(
    cfg: Config,
    collector_output: list[dict],
    summarized: list[dict],
    date_str: str,
    log_dir: Path,
    verbose: bool,
) -> None:
    """Write a human-readable markdown preview for dry-run mode."""
    md_path = log_dir / f"dry-run-{date_str}.md"
    warnings_by_project = {
        item.get("project", ""): item.get("warnings")
        for item in collector_output
    }
    lines: list[str] = []
    lines.append(f"# lazy-log dry-run preview — {date_str}\n")
    lines.append(f"- **Mode:** dry-run")
    lines.append(f"- **Since:** `{cfg.effective_since}`")
    if cfg.until_date:
        lines.append(f"- **Until:** `{cfg.until_date}`")
    lines.append(f"- **Author:** `{cfg.author or '<all>'}`")
    lines.append(f"- **Projects:** {len(summarized)}\n")

    for item in summarized:
        project = item.get("project", "")
        entry = item.get("entry", "")
        commits_count = item.get("commits_count", 0)
        lines.append(f"## {project}\n")
        lines.append(f"- **Commits:** {commits_count}")
        if commits_count == 0 or not (entry or "").strip():
            lines.append("- **Status:** skipped (no commits / empty entry)\n")
            continue
        lines.append("\n**Entry preview:**\n")
        lines.append(f"> {entry}\n")

    # Collector warnings section.
    active_warnings = {
        p: w for p, w in warnings_by_project.items() if w
    }
    if active_warnings:
        lines.append("## Collector warnings\n")
        for project, warning in active_warnings.items():
            lines.append(f"- **{project}**: {warning}")
        lines.append("")

    try:
        md_path.write_text("\n".join(lines), encoding="utf-8")
        logger.info("Wrote dry-run preview -> %s", md_path)
        if verbose:
            logger.debug("dry-run markdown bytes: %d", md_path.stat().st_size)
    except OSError as exc:
        logger.warning("Failed to write dry-run preview %s: %s", md_path, exc)


def run_backfill(
    cfg: Config,
    *,
    dry_run: bool,
    verbose: bool = False,
) -> dict[str, Any]:
    """Collect, summarize, and preview/submit per-day work logs across a date range."""
    log_dir = cfg.log_dir_path
    log_dir.mkdir(parents=True, exist_ok=True)
    state = StateStore(
        cfg.resolve_path(cfg.orchestration.state_path),
        cfg.resolve_path(cfg.orchestration.pending_dir),
    )

    by_date = collect_all_by_date(cfg)
    client = CoffeeOsClient(cfg.writer.coffee_os) if cfg.writer.mode == "coffee_os" else None
    drafts: list[dict[str, Any]] = []
    md_lines = [f"# lazy-log backfill preview ({cfg.effective_since} -> {cfg.until_date or 'today'})\n"]

    for date_str, bundles in by_date.items():
        day_blocks: list[str] = []
        for bundle in bundles:
            rows = summarize_bundle_rows(bundle, cfg)
            if not rows:
                continue
            item_ids = bundle_item_ids(bundle)
            draft_entry = {
                "date": date_str,
                "project": bundle["project"],
                "sensitive": bundle.get("sensitive", False),
                "rows": rows,
                "item_ids": item_ids,
            }
            if client is not None:
                res = client.submit_rows(bundle["project"], date_str, rows, dry_run=dry_run)
                draft_entry["result"] = res
                if not dry_run and res.get("ok"):
                    state.mark_logged(item_ids)
            drafts.append(draft_entry)

            day_blocks.append(f"### {bundle['project']}")
            for r in rows:
                line = f"- **[{r['status']}]** {r['task']}"
                if r.get("reference"):
                    line += f" *(ref: `{r['reference']}`)*"
                if r.get("comments"):
                    line += f"\n  - *comments:* {r['comments']}"
                day_blocks.append(line)
            day_blocks.append("")

        if day_blocks:
            md_lines.append(f"## {date_str}\n")
            md_lines.extend(day_blocks)

    drafts_path = log_dir / "backfill-drafts.json"
    preview_path = log_dir / "backfill-preview.md"
    drafts_path.write_text(json.dumps(drafts, indent=2, ensure_ascii=False), encoding="utf-8")
    preview_path.write_text("\n".join(md_lines), encoding="utf-8")
    logger.info("Wrote backfill drafts -> %s and preview -> %s", drafts_path, preview_path)
    return {
        "dates": len({d["date"] for d in drafts}),
        "bundles": len(drafts),
        "rows": sum(len(d["rows"]) for d in drafts),
        "dry_run": dry_run,
        "drafts_path": str(drafts_path),
        "preview_path": str(preview_path),
    }


def post_saved_drafts(cfg: Config, drafts_path: str | Path, *, dry_run: bool = False) -> dict[str, int]:
    """Post an edited backfill-drafts.json file to Coffee OS."""
    p = Path(drafts_path)
    drafts = json.loads(p.read_text(encoding="utf-8"))
    client = CoffeeOsClient(cfg.writer.coffee_os)
    state = StateStore(
        cfg.resolve_path(cfg.orchestration.state_path),
        cfg.resolve_path(cfg.orchestration.pending_dir),
    )
    posted = 0
    errors = 0
    for d in drafts:
        res = client.submit_rows(d["project"], d["date"], d["rows"], dry_run=dry_run)
        if res.get("ok"):
            posted += len(res.get("posted", d["rows"] if dry_run else []))
            if not dry_run:
                state.mark_logged(d.get("item_ids") or [])
        else:
            errors += 1
    return {"posted": posted, "errors": errors}


# --------------------------------------------------------------------------- #
# Config-path entrypoint (applies CLI overrides)
# --------------------------------------------------------------------------- #
def _load_and_apply_overrides(
    config_path: str | Path,
    *,
    mode_override: str | None = None,
    since: str | None = None,
    until: str | None = None,
    author: str | None = None,
    log_dir: str | None = None,
    provider: str | None = None,
) -> Config:
    config_path = Path(config_path)
    if not config_path.exists():
        raise FileNotFoundError(
            f"Config file not found: {config_path} "
            f"(copy config.example.yaml -> config.yaml)"
        )
    cfg = load_config(config_path)
    if since is not None:
        cfg.since = since
        cfg.since_date = None
    if until is not None:
        cfg.until_date = until
    if author is not None:
        cfg.author = author
    if log_dir is not None:
        cfg.orchestration.log_dir = log_dir
    if mode_override is not None:
        cfg.writer.mode = mode_override
    if provider is not None:
        cfg.summarizer.provider = provider
    return cfg


def run_from_config_path(
    config_path: str | Path,
    *,
    dry_run: bool | None = None,
    live: bool = False,
    mode_override: str | None = None,
    since: str | None = None,
    until: str | None = None,
    author: str | None = None,
    log_dir: str | None = None,
    date_str: str | None = None,
    verbose: bool = False,
) -> dict:
    """Load a config file, apply overrides, then run the pipeline.

    Returns the summary dict from :func:`run_pipeline`.
    """
    cfg = _load_and_apply_overrides(
        config_path,
        mode_override=mode_override,
        since=since,
        until=until,
        author=author,
        log_dir=log_dir,
    )

    # Resolve dry_run default from config when neither flag is explicit.
    if dry_run is None:
        dry_run = live is False and cfg.writer.mode == "dry-run"

    return run_pipeline(
        cfg,
        dry_run=dry_run,
        mode_override=mode_override,
        date_str=date_str,
        verbose=verbose,
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lazy-log",
        description="Auto Work-Log Pipeline: git commits + coding sessions -> daily logs.",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to config file (default: config.yaml). "
             "Copy config.example.yaml -> config.yaml to start.",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dry-run",
        action="store_true",
        help="Force writer dry-run regardless of config.writer.mode.",
    )
    group.add_argument(
        "--live",
        action="store_true",
        help="Respect config writer mode (or --mode override); submit for real.",
    )
    parser.add_argument(
        "--mode",
        choices=["dry-run", "api", "playwright", "coffee_os"],
        default=None,
        help="Override writer mode (dry-run|api|playwright|coffee_os).",
    )
    parser.add_argument(
        "--provider",
        choices=["auto", "agy", "claude", "anthropic", "template"],
        default=None,
        help="Override summarizer LLM backend.",
    )
    parser.add_argument("--backfill", action="store_true", help="Group by date across range and draft/post backfill.")
    parser.add_argument("--notify", action="store_true", help="Queue unseen work and prompt via dunstify/rofi.")
    parser.add_argument("--review", action="store_true", help="Review saved pending notification batches.")
    parser.add_argument("--tui", action="store_true", help="Force terminal prompts instead of dunstify/rofi.")
    parser.add_argument("--post-drafts", default=None, help="Post an edited backfill-drafts.json file.")
    parser.add_argument("--since", default=None, help="Override git --since value.")
    parser.add_argument("--until", default=None, help="Override git --until value.")
    parser.add_argument("--author", default=None, help="Override author filter.")
    parser.add_argument("--log-dir", default=None, help="Override orchestration log dir.")
    parser.add_argument(
        "--date",
        default=None,
        help="Override run date YYYY-MM-DD (mainly for testing).",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="Enable verbose debug logging."
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint. Returns a process exit code (0 = success)."""
    # Best-effort dotenv load so ANTHROPIC_API_KEY etc. are available.
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv()
    except Exception:  # pragma: no cover - optional dependency
        pass

    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # Resolve dry_run: explicit flags win; otherwise fall back to config mode.
    if args.dry_run:
        dry_run = True
    elif args.live:
        dry_run = False
    else:
        dry_run = None  # resolved from config

    try:
        cfg = _load_and_apply_overrides(
            args.config,
            mode_override=args.mode,
            since=args.since,
            until=args.until,
            author=args.author,
            log_dir=args.log_dir,
            provider=args.provider,
        )
        resolved_dry = (cfg.writer.mode == "dry-run") if dry_run is None else dry_run

        if args.post_drafts:
            res = post_saved_drafts(cfg, args.post_drafts, dry_run=resolved_dry)
            print(f"\nPosted drafts: posted={res['posted']} errors={res['errors']} dry_run={resolved_dry}\n")
            return 0 if res["errors"] == 0 else 1

        if args.backfill:
            res = run_backfill(cfg, dry_run=resolved_dry, verbose=args.verbose)
            print(
                f"\nBackfill complete: dates={res['dates']} bundles={res['bundles']} "
                f"rows={res['rows']} dry_run={res['dry_run']}\n"
                f"  preview={res['preview_path']}\n  drafts={res['drafts_path']}\n"
            )
            return 0

        if args.notify or args.review:
            if args.notify:
                queue_unseen_drafts(cfg)
            counts = review_pending(cfg, dry_run=resolved_dry, force_tui=args.tui)
            print(f"\nReview complete: {counts}\n")
            return 0

        summary = run_pipeline(
            cfg,
            dry_run=resolved_dry,
            mode_override=args.mode,
            date_str=args.date,
            verbose=args.verbose,
        )
    except FileNotFoundError as exc:
        logger.error(str(exc))
        print(
            "\nERROR: config file not found.\n"
            "  -> copy config.example.yaml -> config.yaml and edit it.\n",
            file=sys.stderr,
        )
        return 2
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("Pipeline aborted: %s", exc)
        return 1

    # Friendly console summary.
    print(
        f"\nlazy-log run complete:\n"
        f"  date={summary['date']} mode={summary['mode']} "
        f"dry_run={summary['dry_run']}\n"
        f"  projects={summary['projects_total']} "
        f"with_commits={summary['projects_with_commits']}\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
