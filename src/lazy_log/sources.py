"""Multi-source activity readers for lazy-log (strictly scoped to work repos).

Reads local AI coding sessions (T3 Code, agy CLI, Claude Code, Codex, OpenCode)
and recent repo docs/artifacts, keeping ONLY activity whose workspace/cwd
matches one of the configured work repos. Personal projects and home-directory
sessions are always skipped.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import RepoConfig

logger = logging.getLogger(__name__)

_SKIP_ARTIFACT_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    "build",
    "__pycache__",
    "logs",
    ".next",
    ".pytest_cache",
}
_SKIP_ARTIFACT_NAMES = {
    "voice-worksheet.md",
    "voice-profile.md",
    "README.md",
    "CLAUDE.md",
    "AGENTS.md",
}


def _local_date_from_iso(iso_str: str) -> str:
    """Convert an ISO timestamp string to local YYYY-MM-DD, or '' on failure."""
    if not iso_str:
        return ""
    try:
        s = iso_str.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.date().isoformat()
    except Exception:
        return iso_str[:10] if len(iso_str) >= 10 else ""


def _local_date_from_ms(ts_ms: int | float | None) -> str:
    if not ts_ms:
        return ""
    try:
        return datetime.fromtimestamp(float(ts_ms) / 1000.0).date().isoformat()
    except Exception:
        return ""


def _in_date_range(date_str: str, since_date: str | None, until_date: str | None) -> bool:
    if not date_str:
        return False
    if since_date and date_str < since_date:
        return False
    if until_date and date_str > until_date:
        return False
    return True


def _match_repo(path_str: str | None, allowed_repos: dict[Path, RepoConfig]) -> RepoConfig | None:
    """Return RepoConfig only if path_str is equal to or inside an allowed repo."""
    if not path_str:
        return None
    try:
        candidate = Path(os.path.expanduser(path_str)).resolve()
    except Exception:
        return None
    for repo_path, repo_cfg in allowed_repos.items():
        if candidate == repo_path or repo_path in candidate.parents:
            return repo_cfg
    return None


def _is_noise_prompt(text: str) -> bool:
    s = " ".join((text or "").split())
    if not s:
        return True
    low = s.lower()
    if s.startswith("<") or s.startswith("[T3 Code:") or s.startswith("Context handoff"):
        return True
    if s.startswith("/"):
        return True
    if low.startswith("this session is being continued from a previous conversation"):
        return True
    if low.startswith("your response above was stopped by a safety classifier"):
        return True
    if low in {"continue", "continue it got cut off", "yes", "ok", "okay"}:
        return True
    return False


def collect_t3_sessions(
    allowed_repos: dict[Path, RepoConfig],
    since_date: str | None,
    until_date: str | None,
) -> list[dict[str, Any]]:
    """Read top-level T3 Code thread messages matched to configured work repos."""
    db_path = Path(os.path.expanduser("~/.t3/userdata/statev2.sqlite"))
    if not db_path.exists():
        return []

    items: dict[tuple[str, str, str], dict[str, Any]] = {}
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = con.cursor()
        cur.execute(
            """
            SELECT t.thread_id, t.title, t.branch, p.workspace_root, m.role, m.text, m.created_at
            FROM projection_thread_messages m
            JOIN projection_threads t ON m.thread_id = t.thread_id
            JOIN projection_projects p ON t.project_id = p.project_id
            WHERE t.deleted_at IS NULL
              AND p.deleted_at IS NULL
              AND t.thread_id NOT LIKE 'thread:delegated-task:%'
            ORDER BY m.created_at ASC
            """
        )
        rows = cur.fetchall()
        con.close()
    except Exception as exc:
        logger.debug("Skipping T3 Code session read: %s", exc)
        return []

    for thread_id, title, branch, ws_root, role, text, created_at in rows:
        repo_cfg = _match_repo(ws_root, allowed_repos)
        if repo_cfg is None:
            continue
        date_str = _local_date_from_iso(created_at or "")
        if not _in_date_range(date_str, since_date, until_date):
            continue
        cleaned = " ".join((text or "").split())
        if not cleaned:
            continue

        key = (date_str, repo_cfg.project, thread_id)
        entry = items.setdefault(
            key,
            {
                "id": f"t3:{thread_id}:{date_str}",
                "source": "t3-code",
                "date": date_str,
                "project": repo_cfg.project,
                "repo_path": str(repo_cfg.expanded_path()),
                "sensitive": repo_cfg.sensitive,
                "branch": branch or "",
                "title": title or "",
                "user_prompts": [],
                "assistant_notes": [],
            },
        )
        if role == "user" and not _is_noise_prompt(cleaned):
            entry["user_prompts"].append(cleaned[:240])
        elif role == "assistant":
            entry["assistant_notes"].append(cleaned[:320])

    return [v for v in items.values() if v["user_prompts"] or v["assistant_notes"]]


def collect_agy_sessions(
    allowed_repos: dict[Path, RepoConfig],
    since_date: str | None,
    until_date: str | None,
) -> list[dict[str, Any]]:
    """Read agy CLI history.jsonl entries matched strictly to configured work repos."""
    hist_path = Path(os.path.expanduser("~/.gemini/antigravity-cli/history.jsonl"))
    if not hist_path.exists():
        return []

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    try:
        with hist_path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("type") == "slash_command":
                    continue
                repo_cfg = _match_repo(d.get("workspace"), allowed_repos)
                if repo_cfg is None:
                    continue
                date_str = _local_date_from_ms(d.get("timestamp"))
                if not _in_date_range(date_str, since_date, until_date):
                    continue
                display = " ".join(str(d.get("display") or "").split())
                if _is_noise_prompt(display):
                    continue
                cid = str(d.get("conversationId") or "unknown")
                key = (date_str, repo_cfg.project, cid)
                entry = grouped.setdefault(
                    key,
                    {
                        "id": f"agy:{cid}:{date_str}",
                        "source": "agy-cli",
                        "date": date_str,
                        "project": repo_cfg.project,
                        "repo_path": str(repo_cfg.expanded_path()),
                        "sensitive": repo_cfg.sensitive,
                        "branch": "",
                        "title": "",
                        "user_prompts": [],
                        "assistant_notes": [],
                    },
                )
                entry["user_prompts"].append(display[:240])
    except Exception as exc:
        logger.debug("Skipping agy session read: %s", exc)
        return []

    return list(grouped.values())


def collect_claude_sessions(
    allowed_repos: dict[Path, RepoConfig],
    since_date: str | None,
    until_date: str | None,
) -> list[dict[str, Any]]:
    """Read Claude Code session JSONLs matched strictly to configured work repos."""
    root = Path(os.path.expanduser("~/.claude/projects"))
    if not root.exists():
        return []

    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for jsonl in root.glob("*/*.jsonl"):
        try:
            # Quick mtime pre-filter: skip files older than since_date.
            if since_date:
                mtime_date = datetime.fromtimestamp(jsonl.stat().st_mtime).date().isoformat()
                if mtime_date < since_date:
                    continue
            session_id = jsonl.stem
            with jsonl.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    repo_cfg = _match_repo(d.get("cwd"), allowed_repos)
                    if repo_cfg is None:
                        continue
                    date_str = _local_date_from_iso(str(d.get("timestamp") or ""))
                    if not _in_date_range(date_str, since_date, until_date):
                        continue
                    msg_type = d.get("type")
                    if msg_type not in ("user", "assistant"):
                        continue
                    content = d.get("message", {}).get("content", "")
                    if isinstance(content, list):
                        parts = [
                            x.get("text", "")
                            for x in content
                            if isinstance(x, dict) and (msg_type == "user" or x.get("type") == "text")
                        ]
                        content = " ".join(parts)
                    text = " ".join(str(content or "").split())
                    if not text:
                        continue

                    key = (date_str, repo_cfg.project, session_id)
                    entry = grouped.setdefault(
                        key,
                        {
                            "id": f"claude:{session_id}:{date_str}",
                            "source": "claude-code",
                            "date": date_str,
                            "project": repo_cfg.project,
                            "repo_path": str(repo_cfg.expanded_path()),
                            "sensitive": repo_cfg.sensitive,
                            "branch": str(d.get("gitBranch") or ""),
                            "title": "",
                            "user_prompts": [],
                            "assistant_notes": [],
                        },
                    )
                    if msg_type == "user" and not _is_noise_prompt(text):
                        entry["user_prompts"].append(text[:240])
                    elif msg_type == "assistant":
                        entry["assistant_notes"].append(text[:320])
        except Exception:
            continue

    return [v for v in grouped.values() if v["user_prompts"] or v["assistant_notes"]]


def collect_codex_sessions(
    allowed_repos: dict[Path, RepoConfig],
    since_date: str | None,
    until_date: str | None,
) -> list[dict[str, Any]]:
    """Read Codex CLI session JSONLs matched strictly to configured work repos."""
    root = Path(os.path.expanduser("~/.codex/sessions"))
    if not root.exists():
        return []

    results: list[dict[str, Any]] = []
    for jsonl in root.glob("*/*/*/*.jsonl"):
        try:
            cwd = ""
            prompts: list[str] = []
            session_date = ""
            with jsonl.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    try:
                        d = json.loads(line)
                    except Exception:
                        continue
                    if d.get("type") == "session_meta":
                        cwd = str(d.get("payload", {}).get("cwd") or "")
                        session_date = _local_date_from_iso(str(d.get("timestamp") or ""))
                    elif d.get("type") == "event_msg" and d.get("payload", {}).get("type") == "user_message":
                        msg = " ".join(str(d["payload"].get("message") or "").split())
                        if not _is_noise_prompt(msg):
                            prompts.append(msg[:240])
            repo_cfg = _match_repo(cwd, allowed_repos)
            if repo_cfg is None or not prompts:
                continue
            if not _in_date_range(session_date, since_date, until_date):
                continue
            results.append(
                {
                    "id": f"codex:{jsonl.stem}:{session_date}",
                    "source": "codex",
                    "date": session_date,
                    "project": repo_cfg.project,
                    "repo_path": str(repo_cfg.expanded_path()),
                    "sensitive": repo_cfg.sensitive,
                    "branch": "",
                    "title": "",
                    "user_prompts": prompts[:5],
                    "assistant_notes": [],
                }
            )
        except Exception:
            continue
    return results


def collect_opencode_sessions(
    allowed_repos: dict[Path, RepoConfig],
    since_date: str | None,
    until_date: str | None,
) -> list[dict[str, Any]]:
    """Read OpenCode sessions matched strictly to configured work repos."""
    db_path = Path(os.path.expanduser("~/.local/share/opencode/opencode.db"))
    if not db_path.exists():
        return []

    results: list[dict[str, Any]] = []
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cur = con.cursor()
        cur.execute(
            "SELECT id, directory, title, time_updated FROM session WHERE time_archived IS NULL AND parent_id IS NULL"
        )
        rows = cur.fetchall()
        con.close()
    except Exception as exc:
        logger.debug("Skipping OpenCode session read: %s", exc)
        return []

    for sid, directory, title, time_updated in rows:
        repo_cfg = _match_repo(directory, allowed_repos)
        if repo_cfg is None:
            continue
        date_str = _local_date_from_ms(time_updated)
        if not _in_date_range(date_str, since_date, until_date):
            continue
        clean_title = " ".join(str(title or "").split())
        if not clean_title or clean_title.startswith("New session"):
            continue
        results.append(
            {
                "id": f"opencode:{sid}:{date_str}",
                "source": "opencode",
                "date": date_str,
                "project": repo_cfg.project,
                "repo_path": str(repo_cfg.expanded_path()),
                "sensitive": repo_cfg.sensitive,
                "branch": "",
                "title": clean_title[:200],
                "user_prompts": [clean_title[:200]],
                "assistant_notes": [],
            }
        )
    return results


def collect_repo_artifacts(
    allowed_repos: dict[Path, RepoConfig],
    since_date: str | None,
    until_date: str | None,
) -> list[dict[str, Any]]:
    """Find recently created/updated .md/.html artifacts inside configured work repos."""
    artifacts: list[dict[str, Any]] = []
    for repo_path, repo_cfg in allowed_repos.items():
        if not repo_path.exists():
            continue
        for root_dir, dirs, files in os.walk(repo_path):
            dirs[:] = [d for d in dirs if d not in _SKIP_ARTIFACT_DIRS and not d.startswith(".")]
            for fname in files:
                if fname in _SKIP_ARTIFACT_NAMES:
                    continue
                if not fname.endswith((".md", ".html")):
                    continue
                fpath = Path(root_dir) / fname
                try:
                    mtime_date = datetime.fromtimestamp(fpath.stat().st_mtime).date().isoformat()
                except OSError:
                    continue
                if not _in_date_range(mtime_date, since_date, until_date):
                    continue
                rel = str(fpath.relative_to(repo_path))
                artifacts.append(
                    {
                        "id": f"artifact:{repo_cfg.project}:{rel}:{mtime_date}",
                        "date": mtime_date,
                        "project": repo_cfg.project,
                        "repo_path": str(repo_path),
                        "sensitive": repo_cfg.sensitive,
                        "path": rel,
                    }
                )
    return artifacts


def collect_all_extra_sources(
    repos: list[RepoConfig],
    since_date: str | None,
    until_date: str | None,
    *,
    include_sessions: bool = True,
    include_artifacts: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Collect work-repo-scoped AI sessions and artifacts."""
    allowed_repos: dict[Path, RepoConfig] = {}
    for r in repos:
        p = r.expanded_path()
        allowed_repos[p] = r

    sessions: list[dict[str, Any]] = []
    if include_sessions:
        sessions.extend(collect_t3_sessions(allowed_repos, since_date, until_date))
        sessions.extend(collect_agy_sessions(allowed_repos, since_date, until_date))
        sessions.extend(collect_claude_sessions(allowed_repos, since_date, until_date))
        sessions.extend(collect_codex_sessions(allowed_repos, since_date, until_date))
        sessions.extend(collect_opencode_sessions(allowed_repos, since_date, until_date))

    artifacts: list[dict[str, Any]] = []
    if include_artifacts:
        artifacts.extend(collect_repo_artifacts(allowed_repos, since_date, until_date))

    return sessions, artifacts


__all__ = [
    "collect_t3_sessions",
    "collect_agy_sessions",
    "collect_claude_sessions",
    "collect_codex_sessions",
    "collect_opencode_sessions",
    "collect_repo_artifacts",
    "collect_all_extra_sources",
]
