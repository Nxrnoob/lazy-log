"""Writer dispatcher for lazy-log.

Routes a summarized daily-log entry to the appropriate submission backend based
on ``WriterConfig.mode``:

  - ``dry-run``    -> no submission, just describe what *would* be sent
  - ``api``        -> :mod:`writer_api` (hidden HTTP endpoint)
  - ``playwright`` -> :mod:`writer_playwright` (deterministic browser fill)

This module only depends on the config dataclasses and the two writer modules;
it does not import the collector, summarizer, or orchestrator.
"""

from __future__ import annotations

from typing import Any

from .config import WriterConfig
from .writer_api import write_api, write_api_async
from .writer_coffee_os import write_coffee_os
from .writer_playwright import write_playwright


def write_entry(
    project: str,
    date: str,
    entry: str,
    cfg: WriterConfig,
    dry_run: bool = False,
) -> dict:
    """Submit (or simulate) a single log entry.

    Returns a result dict. For ``dry-run`` it is::

        {"mode": "dry-run", "ok": True,
         "would_submit": {"project": ..., "date": ..., "entry": ...},
         "skipped": bool}

    where ``skipped`` is True when the entry was empty. Otherwise the dict is
    whatever the chosen backend returns.
    """
    is_dry = dry_run or cfg.mode == "dry-run"

    if is_dry:
        skipped = not entry
        return {
            "mode": "dry-run",
            "ok": True,
            "would_submit": {"project": project, "date": date, "entry": entry},
            "skipped": skipped,
        }

    if not entry:
        # Nothing to submit; treat as a skipped dry-run-style result.
        return {
            "mode": cfg.mode,
            "ok": True,
            "would_submit": {"project": project, "date": date, "entry": entry},
            "skipped": True,
        }

    if cfg.mode == "api":
        return write_api(project, date, entry, cfg.api)
    if cfg.mode == "playwright":
        return write_playwright(project, date, entry, cfg.playwright)
    if cfg.mode == "coffee_os":
        return write_coffee_os(project, date, entry, cfg.coffee_os, dry_run=dry_run)

    return {
        "mode": cfg.mode,
        "ok": False,
        "error": f"Unknown writer mode: {cfg.mode!r} (expected dry-run|api|playwright|coffee_os)",
    }


async def write_entry_async(
    project: str,
    date: str,
    entry: str,
    cfg: WriterConfig,
    dry_run: bool = False,
) -> dict:
    """Async counterpart of :func:`write_entry`.

    The Playwright backend is synchronous and is run in the default executor so
    this coroutine can be awaited safely.
    """
    import asyncio

    is_dry = dry_run or cfg.mode == "dry-run"

    if is_dry:
        skipped = not entry
        return {
            "mode": "dry-run",
            "ok": True,
            "would_submit": {"project": project, "date": date, "entry": entry},
            "skipped": skipped,
        }

    if not entry:
        return {
            "mode": cfg.mode,
            "ok": True,
            "would_submit": {"project": project, "date": date, "entry": entry},
            "skipped": True,
        }

    if cfg.mode == "api":
        return await write_api_async(project, date, entry, cfg.api)
    if cfg.mode == "playwright":
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, write_playwright, project, date, entry, cfg.playwright
        )
    if cfg.mode == "coffee_os":
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(
            None, lambda: write_coffee_os(project, date, entry, cfg.coffee_os, dry_run=dry_run)
        )

    return {
        "mode": cfg.mode,
        "ok": False,
        "error": f"Unknown writer mode: {cfg.mode!r} (expected dry-run|api|playwright|coffee_os)",
    }


def write_all(
    summarized: list[dict],
    cfg: WriterConfig,
    date_str: str,
    dry_run: bool,
) -> list[dict]:
    """Submit every summarized project entry.

    ``summarized`` is the list returned by ``summarizer.summarize_all``; each
    element must contain at least ``project`` and ``entry`` keys.

    Returns a list of per-project result dicts (same shape as ``write_entry``).
    """
    results: list[dict] = []
    for item in summarized or []:
        project = item.get("project", "")
        entry = item.get("entry", "")
        result = write_entry(project, date_str, entry, cfg, dry_run=dry_run)
        # Attach the project name for easier downstream aggregation.
        result.setdefault("project", project)
        results.append(result)
    return results
