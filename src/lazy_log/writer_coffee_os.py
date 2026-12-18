"""Coffee OS writer backend for lazy-log.

Talks to Coffee OS (/api/projects, /api/tasks) using a personal Bearer token
from config or an API key file, with idempotent per-date deduplication.
"""

from __future__ import annotations

import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import CoffeeOsConfig

try:  # pragma: no cover - optional import guard
    import httpx
except Exception:  # pragma: no cover
    httpx = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_TOKEN_RE = re.compile(r"\b(clog_[A-Za-z0-9_-]+|cl_[A-Za-z0-9_-]+)\b")
_URL_RE = re.compile(r"https?://[^\s'\"`]+")


def resolve_coffee_os_auth(cfg: CoffeeOsConfig) -> tuple[str, str]:
    """Resolve (base_url, bearer_token) from config or api_key_file without logging secrets."""
    base_url = (cfg.base_url or "").strip().rstrip("/")
    token = (cfg.api_key or "").strip()

    key_file = Path(os.path.expanduser(cfg.api_key_file or "")).resolve() if cfg.api_key_file else None
    if (not token or not base_url) and key_file and key_file.exists():
        raw = key_file.read_text(encoding="utf-8", errors="ignore")
        if not token:
            m_tok = _TOKEN_RE.search(raw)
            if m_tok:
                token = m_tok.group(1)
            else:
                # Fall back to first non-empty single-token line
                for line in raw.splitlines():
                    s = line.strip()
                    if s and " " not in s and not s.startswith("#"):
                        token = s
                        break
        if not base_url:
            m_url = _URL_RE.search(raw)
            if m_url:
                pu = urlparse(m_url.group(0))
                base_url = f"{pu.scheme}://{pu.netloc}"

    return base_url, token


class CoffeeOsClient:
    """Thin HTTP client for Coffee OS daily task logging."""

    def __init__(self, cfg: CoffeeOsConfig, *, client: Any | None = None) -> None:
        self.cfg = cfg
        self.base_url, self.token = resolve_coffee_os_auth(cfg)
        self._external_client = client
        self._projects_cache: dict[str, str] | None = None
        self._tasks_cache: dict[str, list[dict[str, Any]]] = {}

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    def _request(self, method: str, path: str, *, json_body: dict | None = None) -> Any:
        if self._external_client is not None:
            resp = self._external_client.request(
                method, self.base_url + path, json=json_body, headers=self._headers()
            )
            resp.raise_for_status()
            return resp.json()

        if httpx is None:
            raise RuntimeError("httpx is not installed")
        if not self.base_url:
            raise RuntimeError("Coffee OS base_url missing (check config or api_key_file)")
        if not self.token:
            raise RuntimeError("Coffee OS API token missing (check config or api_key_file)")

        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                with httpx.Client(timeout=20.0) as client:
                    resp = client.request(
                        method, self.base_url + path, json=json_body, headers=self._headers()
                    )
                if resp.status_code >= 500 and attempt < 2:
                    time.sleep(1.0 * (attempt + 1))
                    continue
                resp.raise_for_status()
                return resp.json()
            except Exception as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.0)
        assert last_exc is not None
        raise last_exc

    def get_projects(self, *, refresh: bool = False) -> dict[str, str]:
        """Return mapping of lowercased project name -> project_id."""
        if self._projects_cache is not None and not refresh:
            return self._projects_cache
        data = self._request("GET", "/api/projects")
        mapping: dict[str, str] = {}
        for p in data.get("projects", []):
            name = str(p.get("name", "")).strip()
            pid = str(p.get("id", "")).strip()
            if name and pid:
                mapping[name.lower()] = pid
        self._projects_cache = mapping
        return mapping

    def resolve_project_id(self, project_name: str) -> str:
        """Resolve a Coffee OS project name to its UUID, optionally creating it."""
        key = (project_name or "").strip().lower()
        if not key:
            raise ValueError("Empty project name")
        projects = self.get_projects()
        if key in projects:
            return projects[key]
        if not self.cfg.create_missing_projects:
            raise KeyError(
                f"Coffee OS project {project_name!r} not found (available: {', '.join(sorted(projects))})"
            )
        res = self._request("POST", "/api/projects", json_body={"name": project_name.strip()})
        pid = str(res["project"]["id"])
        projects[key] = pid
        return pid

    def get_tasks_for_date(self, date_str: str, *, refresh: bool = False) -> list[dict[str, Any]]:
        if date_str in self._tasks_cache and not refresh:
            return self._tasks_cache[date_str]
        data = self._request("GET", f"/api/tasks?date={date_str}")
        tasks = [t for t in data.get("tasks", []) if (t.get("task") or "").strip()]
        self._tasks_cache[date_str] = tasks
        return tasks

    def submit_rows(
        self,
        project_name: str,
        date_str: str,
        rows: list[dict[str, Any]],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Post one or more task rows for (project_name, date_str), skipping duplicates."""
        clean_rows = [r for r in rows if (r.get("task") or "").strip()]
        if not clean_rows:
            return {"mode": "dry-run" if dry_run else "coffee_os", "ok": True, "skipped": True, "posted": []}

        if dry_run:
            return {
                "mode": "dry-run",
                "ok": True,
                "skipped": False,
                "would_submit": {"project": project_name, "date": date_str, "rows": clean_rows},
            }

        try:
            project_id = self.resolve_project_id(project_name)
            existing = self.get_tasks_for_date(date_str)
            existing_keys = {
                (str(t.get("project_id", "")), str(t.get("task", "")).strip().lower())
                for t in existing
            }
            posted: list[dict[str, Any]] = []
            duplicates: list[str] = []

            for row in clean_rows:
                task_txt = str(row.get("task", "")).strip()
                k = (project_id, task_txt.lower())
                if k in existing_keys:
                    duplicates.append(task_txt)
                    continue
                payload = {
                    "project_id": project_id,
                    "date": date_str,
                    "task": task_txt,
                    "comments": str(row.get("comments", "")).strip(),
                    "reference": str(row.get("reference", "")).strip(),
                    "status": str(row.get("status") or self.cfg.default_status).strip(),
                }
                res = self._request("POST", "/api/tasks", json_body=payload)
                created = res.get("task", payload)
                posted.append(created)
                existing.append(created)
                existing_keys.add(k)

            return {
                "mode": "coffee_os",
                "ok": True,
                "skipped": len(posted) == 0,
                "posted": posted,
                "duplicates_skipped": duplicates,
            }
        except Exception as exc:
            logger.warning("Coffee OS submit failed for %s (%s): %s", project_name, date_str, exc)
            return {
                "mode": "coffee_os",
                "ok": False,
                "error": str(exc),
                "posted": [],
            }


def write_coffee_os(
    project: str,
    date_str: str,
    rows_or_entry: list[dict[str, Any]] | str,
    cfg: CoffeeOsConfig,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Convenience function compatible with writer.py dispatcher."""
    if isinstance(rows_or_entry, str):
        rows = [{"task": rows_or_entry, "comments": "", "reference": "", "status": cfg.default_status}]
    else:
        rows = rows_or_entry
    client = CoffeeOsClient(cfg)
    return client.submit_rows(project, date_str, rows, dry_run=dry_run)


__all__ = [
    "resolve_coffee_os_auth",
    "CoffeeOsClient",
    "write_coffee_os",
]
