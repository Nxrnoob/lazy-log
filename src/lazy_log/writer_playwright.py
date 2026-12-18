"""Branch B: Deterministic Playwright writer for lazy-log.

Drives a real (headless) browser to fill a web form and submit a daily log
entry. This is fully deterministic — NO LLM is involved. Selectors come from
``PlaywrightWriterConfig.selectors`` and are captured via
``playwright codegen`` (see scripts/record_playwright.py).

The flow is intentionally simple and robust:
  1. Launch chromium (headless configurable).
  2. Load saved auth via ``storage_state`` if the file exists.
  3. Open the target URL.
  4. Optionally click an "add row" button.
  5. Optionally pick the project from a dropdown.
  6. Fill the date and entry fields.
  7. Click save and wait for the page to settle.
On any failure a screenshot is saved (if enabled) for debugging.
"""

from __future__ import annotations

import os
from typing import Any

from .config import PlaywrightWriterConfig

# playwright is an optional dependency; import lazily so this module is
# importable without it installed.
try:  # pragma: no cover - import guard
    from playwright.sync_api import sync_playwright
except Exception:  # pragma: no cover - import guard
    sync_playwright = None  # type: ignore[assignment]


def _sel(cfg: PlaywrightWriterConfig, key: str) -> str:
    """Return the selector for ``key`` or empty string if not configured."""
    return (cfg.selectors or {}).get(key, "") or ""


def write_playwright(
    project: str,
    date: str,
    entry: str,
    cfg: PlaywrightWriterConfig,
) -> dict:
    """Fill and submit the log form via Playwright.

    Returns:
        {"ok": bool, "error": str|None, "screenshot": str|None}
    """
    if sync_playwright is None:
        return {
            "ok": False,
            "error": "playwright is not installed (pip install playwright && playwright install chromium)",
            "screenshot": None,
        }

    if not cfg.url:
        return {
            "ok": False,
            "error": "PlaywrightWriterConfig.url is empty — set the target form URL",
            "screenshot": None,
        }

    screenshot: str | None = None
    browser = None
    context = None
    page = None

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=cfg.headless)

            launch_kwargs: dict[str, Any] = {}
            if cfg.storage_state and os.path.isfile(cfg.storage_state):
                launch_kwargs["storage_state"] = cfg.storage_state
            context = browser.new_context(**launch_kwargs)
            page = context.new_page()
            page.set_default_timeout(cfg.timeout_ms)

            page.goto(cfg.url, wait_until="domcontentloaded", timeout=cfg.timeout_ms)

            # 1. Add a new row if the form requires it.
            add_row = _sel(cfg, "add_row_button")
            if add_row:
                try:
                    page.click(add_row, timeout=cfg.timeout_ms)
                except Exception:  # noqa: BLE001
                    pass  # button may be optional / already present

            # 2. Pick the project from a dropdown if configured.
            project_dropdown = _sel(cfg, "project_dropdown")
            if project_dropdown:
                page.click(project_dropdown, timeout=cfg.timeout_ms)
                option_template = _sel(cfg, "project_option_template")
                if option_template:
                    option = option_template.replace("{project}", project)
                    page.click(option, timeout=cfg.timeout_ms)

            # 3. Fill date.
            date_field = _sel(cfg, "date_field")
            if date_field:
                page.fill(date_field, date, timeout=cfg.timeout_ms)

            # 4. Fill entry.
            entry_field = _sel(cfg, "entry_field")
            if entry_field:
                page.fill(entry_field, entry, timeout=cfg.timeout_ms)

            # 5. Save.
            save_button = _sel(cfg, "save_button")
            if not save_button:
                raise RuntimeError("save_button selector is not configured")
            page.click(save_button, timeout=cfg.timeout_ms)

            # 6. Wait for the page to settle (navigation or network idle).
            try:
                page.wait_for_load_state("networkidle", timeout=cfg.timeout_ms)
            except Exception:  # noqa: BLE001
                # networkidle may never trigger (e.g. websockets); fall back.
                page.wait_for_timeout(min(cfg.timeout_ms, 3000))

            return {"ok": True, "error": None, "screenshot": None}

    except Exception as exc:  # noqa: BLE001
        error_msg = f"{type(exc).__name__}: {exc}"
        if cfg.screenshot_on_failure and page is not None:
            try:
                os.makedirs(os.path.dirname(cfg.screenshot_path) or ".", exist_ok=True)
                page.screenshot(path=cfg.screenshot_path)
                screenshot = cfg.screenshot_path
            except Exception:  # noqa: BLE001
                pass
        return {"ok": False, "error": error_msg, "screenshot": screenshot}
    finally:
        try:
            if context is not None:
                context.close()
            if browser is not None:
                browser.close()
        except Exception:  # noqa: BLE001
            pass
