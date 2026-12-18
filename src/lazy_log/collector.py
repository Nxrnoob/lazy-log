"""Collector module for lazy-log.

Runs `git log` per repo and produces structured JSON describing the commits
authored by a given author since a given date. Designed to be robust:

- Uses control-char delimiters (\\x1f field sep, \\x1e record sep) so multiline
  commit bodies parse cleanly.
- Two git passes per repo: one for commit metadata + numstat (for
  insertions/deletions/files counts), one for the human-readable --stat text.
- Never crashes on a single bad repo: failures are recorded in the `warnings`
  field and collection moves on to the next repo.
"""

from __future__ import annotations

import logging
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import Config, RepoConfig

logger = logging.getLogger(__name__)

# Field separator (unit separator) and record separator (file separator).
_FIELD = "\x1f"
_RECORD = "\x1e"

# Pretty format: hash, author name, author email, author timestamp (unix),
# committer timestamp (unix), subject, body. Each record BEGINS with _RECORD
# so that the trailing numstat/stat (which git prints *after* the format
# string) stays associated with the correct commit when we split by _RECORD.
_PRETTY = (
    _RECORD
    + "%H" + _FIELD
    + "%an" + _FIELD
    + "%ae" + _FIELD
    + "%at" + _FIELD
    + "%ct" + _FIELD
    + "%s" + _FIELD
    + "%b"
)

# A numstat line looks like:  <added>\t<removed>\t<path>
# added/removed are a number, or "-" for binary files.
_NUMSTAT_RE = re.compile(r"^([0-9]+|-)\t([0-9]+|-)\t(.*)$")

# A bare date like "2026-08-26" (no time component).
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _to_iso(unix_seconds: str) -> str:
    """Convert a unix-seconds string to an ISO-8601 UTC timestamp."""
    try:
        ts = int(unix_seconds)
    except (TypeError, ValueError):
        return ""
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.isoformat()


def _is_git_repo(path: Path) -> bool:
    """Return True if `path` is inside a git working tree."""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            cwd=str(path),
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _git_log(args: list[str], cwd: Path) -> str:
    """Run a git log command and return stdout, raising on failure."""
    cmd = ["git", "log", *args]
    result = subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    if result.stderr:
        # Non-fatal noise (e.g. deprecated config); surface at debug level.
        logger.debug("git stderr: %s", result.stderr.strip())
    return result.stdout


def _normalize_git_date(value: str | None, is_until: bool = False) -> str | None:
    """Normalize a bare ``YYYY-MM-DD`` value to an explicit time.

    git interprets a date-only ``--since=2026-08-26`` as the *start of the
    following day*, which silently drops that day's commits. Appending an
    explicit time makes the boundary deterministic: ``T00:00:00`` for the
    start of the day (``since``) and ``T23:59:59`` for the end of the day
    (``until``). Non-date values (e.g. "yesterday", "1 day ago") pass through
    untouched.
    """
    if not value:
        return value
    if _DATE_ONLY_RE.match(value):
        return value + ("T23:59:59" if is_until else "T00:00:00")
    return value


def _build_common_args(author: str, since: str, until: str | None) -> list[str]:
    """Build the git-log args shared by both passes (author/since/until)."""
    since_arg = _normalize_git_date(since, is_until=False)
    until_arg = _normalize_git_date(until, is_until=True)
    args: list[str] = [f"--since={since_arg}"]
    if until_arg:
        args.append(f"--until={until_arg}")
    if author and author.strip():
        args.append(f"--author={author}")
    return args


def _parse_numstat_blocks(output: str) -> list[dict[str, Any]]:
    """Parse the metadata+numstat pass into per-commit dicts.

    Each record is split on _RECORD. Within a record the first 7 fields
    (split on _FIELD) are the metadata; everything after is the numstat
    section (preceded by the commit body).
    """
    commits: list[dict[str, Any]] = []
    # Splitting on _RECORD leaves a trailing empty element; filter it.
    for raw in output.split(_RECORD):
        if not raw.strip("\n"):
            continue
        fields = raw.split(_FIELD)
        if len(fields) < 7:
            logger.warning("Skipping malformed commit record (fields=%d)", len(fields))
            continue

        hash_, an, ae, at, ct, subject, rest = fields[:7]

        # `rest` = body + newline + numstat lines. Walk lines; once we hit a
        # numstat line, the remainder belongs to the numstat section.
        body_lines: list[str] = []
        numstat_lines: list[str] = []
        in_numstat = False
        for line in rest.split("\n"):
            if not in_numstat and _NUMSTAT_RE.match(line):
                in_numstat = True
            if in_numstat:
                numstat_lines.append(line)
            else:
                body_lines.append(line)

        # Drop a single leading blank line that separates body from numstat.
        while body_lines and body_lines[0] == "":
            body_lines.pop(0)
        body = "\n".join(body_lines).strip("\n")

        insertions = 0
        deletions = 0
        files_changed = 0
        clean_numstat: list[str] = []
        for line in numstat_lines:
            m = _NUMSTAT_RE.match(line)
            if not m:
                continue
            added, removed, _fpath = m.group(1), m.group(2), m.group(3)
            clean_numstat.append(line)
            files_changed += 1
            if added != "-":
                insertions += int(added)
            if removed != "-":
                deletions += int(removed)

        commits.append(
            {
                "hash": hash_,
                "author_name": an,
                "author_email": ae,
                "authored_at": _to_iso(at),
                "committed_at": _to_iso(ct),
                "subject": subject,
                "body": body,
                "files_changed": files_changed,
                "insertions": insertions,
                "deletions": deletions,
                "numstat_text": "\n".join(clean_numstat).strip("\n"),
            }
        )
    return commits


def _parse_stat_blocks(output: str) -> dict[str, str]:
    """Parse the --stat pass into a {hash: stat_text} mapping.

    The stat pass uses the same _RECORD-start convention as the numstat pass,
    so each chunk is `<hash>\\x1f<stat text>` (stat text may contain newlines
    but never _FIELD or _RECORD).
    """
    mapping: dict[str, str] = {}
    for chunk in output.split(_RECORD):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        parts = chunk.split(_FIELD, 1)
        if len(parts) != 2:
            continue
        hash_, stat_text = parts[0], parts[1]
        mapping[hash_] = stat_text.strip("\n")
    return mapping


def _current_branch(path: Path) -> str:
    """Return current branch name or empty string."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=str(path),
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            b = res.stdout.strip()
            return "" if b == "HEAD" else b
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _is_t3_checkpoint(commit: dict[str, Any]) -> bool:
    if (commit.get("author_name") or "").strip() == "T3 Code":
        return True
    if (commit.get("subject") or "").strip().lower().startswith("t3 checkpoint"):
        return True
    return False


def local_date_from_commit(commit: dict[str, Any]) -> str:
    """Return local YYYY-MM-DD for a commit dict based on authored_at."""
    raw = str(commit.get("authored_at") or commit.get("committed_at") or "")
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.date().isoformat()
    except Exception:
        return raw[:10] if len(raw) >= 10 else ""


def group_commits_by_date(commits: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Group commits by local YYYY-MM-DD."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for c in commits:
        d = local_date_from_commit(c)
        if not d:
            continue
        grouped.setdefault(d, []).append(c)
    return grouped


def collect_repo(
    repo: RepoConfig,
    author: str,
    since: str,
    until: str | None = None,
    *,
    exclude_t3_checkpoints: bool = True,
) -> dict:
    """Collect commits for a single repo.

    Returns a dict:
        {
            "project": str,
            "repo_path": str,
            "sensitive": bool,
            "branch": str,
            "commits": [ {hash, author_name, author_email, authored_at,
                          committed_at, subject, body, files_changed,
                          insertions, deletions, stat_text, numstat_text}, ... ],
            "warnings": str | None,
        }
    On any failure the `warnings` field is populated and `commits` is empty;
    the function never raises.
    """
    repo_path = repo.expanded_path()
    result: dict[str, Any] = {
        "project": repo.project,
        "repo_path": str(repo_path),
        "sensitive": repo.sensitive,
        "branch": "",
        "commits": [],
        "warnings": None,
    }

    # --- Pre-flight checks (graceful) -------------------------------------
    if not repo_path.exists():
        result["warnings"] = f"path does not exist: {repo_path}"
        logger.warning("%s: %s", repo.project, result["warnings"])
        return result
    if not repo_path.is_dir():
        result["warnings"] = f"path is not a directory: {repo_path}"
        logger.warning("%s: %s", repo.project, result["warnings"])
        return result
    if not _is_git_repo(repo_path):
        result["warnings"] = f"not a git repository: {repo_path}"
        logger.warning("%s: %s", repo.project, result["warnings"])
        return result

    result["branch"] = _current_branch(repo_path)
    common = _build_common_args(author, since, until)

    # --- Pass 1: metadata + numstat ---------------------------------------
    try:
        out1 = _git_log(
            [*common, "--numstat", f"--pretty=format:{_PRETTY}"],
            cwd=repo_path,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        msg = f"git log (numstat) failed: {exc}"
        result["warnings"] = msg
        logger.warning("%s: %s", repo.project, msg)
        return result

    commits = _parse_numstat_blocks(out1)
    if exclude_t3_checkpoints:
        commits = [c for c in commits if not _is_t3_checkpoint(c)]

    # --- Pass 2: --stat text ----------------------------------------------
    stat_by_hash: dict[str, str] = {}
    try:
        out2 = _git_log(
            [*common, "--stat", "--pretty=format:" + _RECORD + "%H" + _FIELD],
            cwd=repo_path,
        )
        stat_by_hash = _parse_stat_blocks(out2)
    except (subprocess.CalledProcessError, OSError) as exc:
        # Stat text is non-essential; keep commits, just note the warning.
        msg = f"git log (stat) failed: {exc}"
        result["warnings"] = msg
        logger.warning("%s: %s", repo.project, msg)

    for c in commits:
        c["stat_text"] = stat_by_hash.get(c["hash"], "")

    result["commits"] = commits
    if not commits and result["warnings"] is None:
        logger.info("%s: no commits found for author=%r since=%r", repo.project, author, since)
    return result


def collect_all(cfg: Config) -> list[dict]:
    """Collect commits across all configured repos.

    Iterates `cfg.repos`, applies per-repo author override (falling back to
    `cfg.author`), and uses `cfg.effective_since` / `cfg.until_date`. A failure
    in one repo is recorded in that repo's `warnings` field; collection
    continues for the remaining repos.
    """
    since = cfg.effective_since
    until = cfg.until_date
    results: list[dict] = []

    for repo in cfg.repos:
        author = repo.author or cfg.author
        try:
            repo_result = collect_repo(
                repo,
                author,
                since,
                until,
                exclude_t3_checkpoints=cfg.sources.exclude_t3_checkpoints,
            )
        except Exception as exc:  # last-resort guard; should not normally trigger
            repo_path = str(repo.expanded_path())
            logger.exception("Unexpected error collecting %s", repo.project)
            repo_result = {
                "project": repo.project,
                "repo_path": repo_path,
                "sensitive": repo.sensitive,
                "branch": "",
                "commits": [],
                "warnings": f"unexpected error: {exc}",
            }
        results.append(repo_result)

    return results


def collect_all_by_date(cfg: Config) -> dict[str, list[dict[str, Any]]]:
    """Collect git commits + optional AI sessions & artifacts, grouped by YYYY-MM-DD and project."""
    by_date_proj: dict[tuple[str, str], dict[str, Any]] = {}

    def _bucket(date_str: str, project: str, repo_path: str = "", sensitive: bool = False, branch: str = "") -> dict[str, Any]:
        key = (date_str, project)
        b = by_date_proj.get(key)
        if b is None:
            b = {
                "date": date_str,
                "project": project,
                "repo_path": repo_path,
                "sensitive": sensitive,
                "branch": branch,
                "commits": [],
                "sessions": [],
                "artifacts": [],
            }
            by_date_proj[key] = b
        else:
            b["sensitive"] = b["sensitive"] or sensitive
            if not b["branch"] and branch:
                b["branch"] = branch
        return b

    if cfg.sources.git:
        for repo_res in collect_all(cfg):
            project = repo_res["project"]
            repo_path = repo_res["repo_path"]
            sensitive = bool(repo_res.get("sensitive", False))
            branch = str(repo_res.get("branch", ""))
            for c in repo_res.get("commits", []):
                d = local_date_from_commit(c)
                if not d:
                    continue
                _bucket(d, project, repo_path, sensitive, branch)["commits"].append(c)

    if cfg.sources.ai_sessions or cfg.sources.artifacts:
        from datetime import timedelta
        from .sources import collect_all_extra_sources

        since_date = cfg.since_date
        if not since_date:
            raw_since = (cfg.since or "").strip().lower()
            if re.match(r"^\d{4}-\d{2}-\d{2}$", raw_since):
                since_date = raw_since
            elif raw_since == "today":
                since_date = datetime.now().date().isoformat()
            else:
                # Handle "N days ago" or default to yesterday for relative expressions.
                m = re.match(r"^(\d+)\s+days?\s+ago$", raw_since)
                days = int(m.group(1)) if m else 1
                since_date = (datetime.now().date() - timedelta(days=days)).isoformat()
        sessions, artifacts = collect_all_extra_sources(
            cfg.repos,
            since_date,
            cfg.until_date,
            include_sessions=cfg.sources.ai_sessions,
            include_artifacts=cfg.sources.artifacts,
        )
        for s in sessions:
            _bucket(s["date"], s["project"], s["repo_path"], bool(s.get("sensitive", False)), s.get("branch", ""))["sessions"].append(s)
        for a in artifacts:
            _bucket(a["date"], a["project"], a["repo_path"], bool(a.get("sensitive", False)))["artifacts"].append(a)

    out: dict[str, list[dict[str, Any]]] = {}
    for (date_str, _proj), bucket in sorted(by_date_proj.items()):
        out.setdefault(date_str, []).append(bucket)
    return out


def commits_to_commits_text(commits: list[dict]) -> str:
    """Render commits into a compact text block for the summarizer prompt.

    Each commit becomes:
        - <subject> (<hash short>)
          files: N | +ins -del
          <body (indented, if present)>
    """
    if not commits:
        return "(no commits)"

    lines: list[str] = []
    for c in commits:
        short_hash = (c.get("hash") or "")[:8]
        files = c.get("files_changed", 0)
        ins = c.get("insertions", 0)
        dele = c.get("deletions", 0)
        lines.append(
            f"- {c.get('subject', '')} ({short_hash}) "
            f"[files: {files} | +{ins} -{dele}]"
        )
        body = (c.get("body") or "").strip()
        if body:
            for bl in body.split("\n"):
                lines.append(f"    {bl}")
    return "\n".join(lines)


if __name__ == "__main__":
    import json
    import sys

    from .config import load_config

    config_path = sys.argv[1] if len(sys.argv) > 1 else "config.yaml"
    cfg = load_config(config_path)
    data = collect_all(cfg)
    print(json.dumps(data, indent=2, ensure_ascii=False))
