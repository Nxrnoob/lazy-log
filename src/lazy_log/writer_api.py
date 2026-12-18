"""Branch A: Hidden-API writer for lazy-log.

Submits a daily log entry to an internal tool by replaying the HTTP request
captured from the browser's DevTools Network tab (see scripts/audit_helper.md).

No LLM is involved. The request shape (method, URL, headers, payload) is fully
described by ``ApiWriterConfig`` so it can be reproduced deterministically.
"""

from __future__ import annotations

import asyncio
from typing import Any

from .config import ApiAuthConfig, ApiCsrfConfig, ApiWriterConfig

# httpx is an optional (but expected) dependency. Import it lazily so this
# module stays importable even when it is missing.
try:  # pragma: no cover - import guard
    import httpx
except Exception:  # pragma: no cover - import guard
    httpx = None  # type: ignore[assignment]


def render_payload(template: dict, project: str, date: str, entry: str) -> dict:
    """Recursively replace ``{project}``, ``{date}``, ``{entry}`` placeholders.

    Walks dicts, lists and strings. Strings are formatted with ``.format``-style
    placeholders; unknown ``{...}`` tokens are left untouched (``.format`` would
    raise on unknown names, so we use a safe replacement instead).
    """

    def _replace(text: str) -> str:
        mapping = {"project": project, "date": date, "entry": entry}
        # Use a safe substitution so stray braces don't blow up.
        try:
            return text.format(**mapping)
        except (KeyError, IndexError, ValueError):
            return text

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            return _replace(node)
        if isinstance(node, dict):
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, (list, tuple)):
            return [_walk(v) for v in node]
        return node

    return _walk(template)


def _build_headers(cfg: ApiWriterConfig) -> dict[str, str]:
    """Compose request headers from extra_headers + auth + csrf."""
    headers: dict[str, str] = {}

    # Extra headers first so auth/csrf can override if needed.
    for k, v in (cfg.extra_headers or {}).items():
        headers[k] = v

    auth = cfg.auth or ApiAuthConfig()
    if auth.type == "cookie" and auth.value:
        headers["Cookie"] = auth.value
    elif auth.type == "bearer" and auth.value:
        headers["Authorization"] = f"Bearer {auth.value}"
    elif auth.type == "header" and auth.value:
        headers[auth.header_name or "Authorization"] = auth.value
    # "none" -> skip

    csrf = cfg.csrf or ApiCsrfConfig()
    if csrf.enabled and csrf.value and not csrf.body_field:
        headers[csrf.header_name] = csrf.value

    return headers


def _build_payload(cfg: ApiWriterConfig, project: str, date: str, entry: str) -> dict:
    """Render the JSON payload and inject CSRF into the body if configured."""
    payload = render_payload(cfg.payload_template or {}, project, date, entry)

    csrf = cfg.csrf or ApiCsrfConfig()
    if csrf.enabled and csrf.body_field:
        payload[csrf.body_field] = csrf.value

    return payload


async def write_api_async(
    project: str,
    date: str,
    entry: str,
    cfg: ApiWriterConfig,
) -> dict:
    """Submit a log entry to the hidden API described by ``cfg``.

    Returns a result dict:
        {"ok": bool, "status": int|None, "response_text": str,
         "url": str, "error": str|None}
    """
    if httpx is None:
        return {
            "ok": False,
            "status": None,
            "response_text": "",
            "url": cfg.endpoint,
            "error": "httpx is not installed (pip install httpx)",
        }

    if not cfg.endpoint:
        return {
            "ok": False,
            "status": None,
            "response_text": "",
            "url": "",
            "error": "ApiWriterConfig.endpoint is empty — capture it from DevTools (see audit_helper.md)",
        }

    headers = _build_headers(cfg)
    payload = _build_payload(cfg, project, date, entry)
    method = (cfg.method or "POST").upper()
    url = cfg.endpoint

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            request_fn = getattr(client, method.lower(), client.post)
            resp = await request_fn(url, json=payload, headers=headers)
        return {
            "ok": 200 <= resp.status_code < 300,
            "status": resp.status_code,
            "response_text": resp.text,
            "url": url,
            "error": None if 200 <= resp.status_code < 300 else f"HTTP {resp.status_code}",
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "status": None,
            "response_text": "",
            "url": url,
            "error": f"{type(exc).__name__}: {exc}",
        }


def write_api(project: str, date: str, entry: str, cfg: ApiWriterConfig) -> dict:
    """Synchronous wrapper around :func:`write_api_async`.

    Uses ``asyncio.run`` when an event loop is not already running; falls back to
    a blocking ``httpx.Client`` if the async path is unavailable.
    """
    if httpx is None:
        return {
            "ok": False,
            "status": None,
            "response_text": "",
            "url": cfg.endpoint,
            "error": "httpx is not installed (pip install httpx)",
        }

    # If a loop is already running (e.g. called from async context), use the
    # sync client to avoid "event loop already running" errors.
    try:
        asyncio.get_running_loop()
        loop_running = True
    except RuntimeError:
        loop_running = False

    if loop_running:
        try:
            with httpx.Client(timeout=15.0) as client:
                headers = _build_headers(cfg)
                payload = _build_payload(cfg, project, date, entry)
                method = (cfg.method or "POST").upper()
                url = cfg.endpoint
                request_fn = getattr(client, method.lower(), client.post)
                resp = request_fn(url, json=payload, headers=headers)
            return {
                "ok": 200 <= resp.status_code < 300,
                "status": resp.status_code,
                "response_text": resp.text,
                "url": url,
                "error": None if 200 <= resp.status_code < 300 else f"HTTP {resp.status_code}",
            }
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "status": None,
                "response_text": "",
                "url": cfg.endpoint,
                "error": f"{type(exc).__name__}: {exc}",
            }

    return asyncio.run(write_api_async(project, date, entry, cfg))
