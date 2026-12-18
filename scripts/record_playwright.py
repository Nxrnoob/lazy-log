#!/usr/bin/env python3
"""Helper to bootstrap Branch B (Playwright) selector capture.

This script is NOT imported by lazy-log. It is a convenience utility you run
once to (a) record an authenticated browser session to ``auth.json`` and
(b) generate a starting ``selectors`` block by inspecting the page.

Usage
-----
1. Record a logged-in session (do the login manually in the opened browser,
   then close it). The cookies/storage are saved to ``auth.json``:

    python scripts/record_playwright.py --url https://tool.internal/logs/new \
        --storage auth.json

2. (Optional) Dump discovered selectors for the configured fields. The script
   opens the URL with the saved storage state and prints CSS selectors it
   guesses for the project dropdown, date field, entry field and save button.
   You then copy the relevant ones into ``config.yaml`` under
   ``writer.playwright.selectors``.

    python scripts/record_playwright.py --url https://tool.internal/logs/new \
        --storage auth.json --inspect

Requirements
------------
    pip install playwright && playwright install chromium

No LLM is used; this only drives the browser and prints raw selector hints.
"""

from __future__ import annotations

import argparse
import sys


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # pragma: no cover - import guard
        print(
            "playwright is not installed. Run:\n"
            "  pip install playwright && playwright install chromium",
            file=sys.stderr,
        )
        raise SystemExit(1) from exc
    return sync_playwright


def record_session(url: str, storage: str) -> None:
    """Open a browser so the user can log in; persist state to ``storage``."""
    sync_playwright = _require_playwright()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        print(f"Opened {url}. Log in manually, then close the browser window.")
        page.goto(url, wait_until="domcontentloaded")
        # Block until the user signals they are done (after logging in).
        input("Press Enter after you have logged in and are ready to save...")
        context.storage_state(path=storage)
        browser.close()
    print(f"Saved authenticated session to {storage}")


def inspect_selectors(url: str, storage: str) -> None:
    """Open the URL with saved auth and print guessed selectors."""
    sync_playwright = _require_playwright()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=storage)
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded")

        hints = {
            "add_row_button": [
                "button:has-text('Add Row')",
                "button:has-text('New')",
                "button[aria-label*='add' i]",
            ],
            "project_dropdown": [
                "select[name*='project' i]",
                "input[name*='project' i]",
                "[data-field*='project' i]",
            ],
            "date_field": [
                "input[type='date']",
                "input[name*='date' i]",
                "input[placeholder*='date' i]",
            ],
            "entry_field": [
                "textarea[name*='description' i]",
                "textarea[name*='entry' i]",
                "textarea[placeholder*='log' i]",
            ],
            "save_button": [
                "button:has-text('Save')",
                "button[type='submit']",
                "button:has-text('Submit')",
            ],
        }

        print("Suggested selectors (verify manually in DevTools):\n")
        print("selectors:")
        for key, candidates in hints.items():
            found = None
            for sel in candidates:
                try:
                    if page.query_selector(sel) is not None:
                        found = sel
                        break
                except Exception:  # noqa: BLE001
                    continue
            print(f"  {key}: \"{found or ''}\"")
        browser.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", required=True, help="Target form URL")
    parser.add_argument(
        "--storage", default="auth.json", help="Path to save/load auth state"
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Open the URL and print guessed selectors",
    )
    args = parser.parse_args(argv)

    if args.inspect:
        inspect_selectors(args.url, args.storage)
    else:
        record_session(args.url, args.storage)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
