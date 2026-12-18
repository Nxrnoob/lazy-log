"""Summarizer module for lazy-log.

Turns collected commits into a short 1-2 line human-readable summary per
project. Two paths exist:

1. ``template_summarize`` — a deterministic, dependency-free fallback that
   joins commit subjects into a compact summary. Always available.
2. ``summarize_project`` / ``summarize_project_async`` — optionally calls the
   Anthropic API to produce a richer summary. On any failure (no key, import
   error, timeout, API error) it falls back to the template path when
   ``fallback_to_template`` is enabled.

This module owns only ``src/lazy_log/summarizer.py``. It must not import the
writer or orchestrator modules. The collector is imported lazily inside
functions to avoid any potential circular import at module load time.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .config import Config, SummarizerConfig

logger = logging.getLogger(__name__)

# Default prompt used when the config does not supply one.
_DEFAULT_PROMPT_TEMPLATE = (
    "You are writing a concise changelog entry for the project '{project}' "
    "covering work done on {date}.\n\n"
    "Here are the commits authored in that period:\n"
    "{commits_text}\n\n"
    "Write a single short paragraph (1-2 sentences) summarizing what changed. "
    "Be specific about features/fixes, mention notable files only if relevant. "
    "Do not include commit hashes or bullet points. Keep it under 280 characters."
)

# Subjects that are pure noise unless they are the only commit available.
_NOISE_SUBJECTS = {"wip", "fix typo", "typo", "fix", "update", "changes", "misc"}
# A commit subject is considered "noise" if it matches one of the above exactly
# (case-insensitive) or is a single non-word character / very short.
_NOISE_EXACT = _NOISE_SUBJECTS
_MAX_NOISE_LEN = 3  # single-char / very short messages


def _load_dotenv() -> None:
    """Best-effort load of a .env file if python-dotenv is available."""
    try:
        from dotenv import load_dotenv as _load  # type: ignore

        _load()
    except Exception:  # pragma: no cover - optional dependency
        pass


def _is_noise(subject: str) -> bool:
    """Return True if a commit subject looks like noise worth filtering."""
    s = (subject or "").strip().lower()
    if not s:
        return True
    if s in _NOISE_EXACT:
        return True
    # Single character or only punctuation/whitespace.
    if len(s) <= _MAX_NOISE_LEN and not any(ch.isalnum() for ch in s):
        return True
    # Single character message.
    if len(s) <= 1:
        return True
    return False


def _commits_text(commits: list[dict]) -> str:
    """Build the commits_text block, using the collector helper if available."""
    try:
        from .collector import commits_to_commits_text

        return commits_to_commits_text(commits)
    except Exception:  # pragma: no cover - fallback path
        if not commits:
            return "(no commits)"
        lines = []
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


def template_summarize(project: str, commits: list[dict]) -> str:
    """Deterministic fallback summary when the LLM is unavailable.

    Rules:
    - Returns "No commits" if there are no commits.
    - Filters out noise subjects (wip, fix typo, single-char) *unless* that
      would leave nothing, in which case the original subjects are used.
    - Deduplicates subjects.
    - Joins into 1-2 lines, prefixed with project context.
    - Includes a file hint when useful (e.g. many files touched).
    """
    if not commits:
        return "No commits"

    subjects = [c.get("subject") or "" for c in commits]
    # Deduplicate while preserving order.
    seen: set[str] = set()
    deduped: list[str] = []
    for s in subjects:
        key = s.strip().lower()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(s.strip())

    # Filter noise, but keep at least one subject if everything is noise.
    filtered = [s for s in deduped if not _is_noise(s)]
    if not filtered:
        filtered = deduped

    if not filtered:
        return "No commits"

    # Build a compact subject line.
    joined = "; ".join(filtered)
    # Cap the subject line to keep it to ~1 line (soft limit).
    if len(joined) > 200:
        joined = joined[:197].rstrip() + "..."

    # File hints: aggregate touched files across commits.
    total_files = sum(int(c.get("files_changed", 0) or 0) for c in commits)
    total_ins = sum(int(c.get("insertions", 0) or 0) for c in commits)
    total_del = sum(int(c.get("deletions", 0) or 0) for c in commits)

    prefix = f"[{project}]"
    summary = f"{prefix} {joined}"

    # Add a file hint only when it adds value.
    if total_files > 0:
        hint = f"({total_files} files changed, +{total_ins} -{total_del})"
        # Keep the whole thing to ~2 lines; only append if not too long.
        if len(summary) + len(hint) + 1 <= 240:
            summary = f"{summary} {hint}"

    return summary


def build_prompt(
    project: str,
    commits: list[dict],
    date_str: str,
    template: str,
) -> str:
    """Expand the prompt template with {project}, {commits_text}, {date}."""
    if not template or not template.strip():
        template = _DEFAULT_PROMPT_TEMPLATE
    commits_text = _commits_text(commits)
    try:
        return template.format(
            project=project,
            commits_text=commits_text,
            date=date_str or "the configured period",
        )
    except (KeyError, IndexError, ValueError) as exc:
        # If the template has unexpected placeholders, fall back to default
        # with the same substitutions.
        logger.warning("Prompt template expansion failed (%s); using default", exc)
        return _DEFAULT_PROMPT_TEMPLATE.format(
            project=project,
            commits_text=commits_text,
            date=date_str or "the configured period",
        )


def _resolve_cfg(cfg: Config | None) -> SummarizerConfig:
    """Return the SummarizerConfig from cfg, or a default if cfg is None."""
    if cfg is not None:
        return cfg.summarizer
    return SummarizerConfig()


def _anthropic_text(prompt: str, scfg: SummarizerConfig, timeout: float = 30.0) -> str:
    """Call the Anthropic API synchronously and return the response text.

    Raises on any failure so the caller can decide on fallback behavior.
    """
    from anthropic import Anthropic  # imported here; optional dependency

    client = Anthropic(timeout=timeout)
    resp = client.messages.create(
        model=scfg.model,
        max_tokens=scfg.max_tokens,
        messages=[{"role": "user", "content": prompt}],
    )
    # Response content is a list of blocks; extract text blocks.
    text_parts: list[str] = []
    content = getattr(resp, "content", None)
    if isinstance(content, list):
        for block in content:
            if getattr(block, "type", None) == "text":
                text_parts.append(getattr(block, "text", "") or "")
            elif isinstance(block, dict) and block.get("type") == "text":
                text_parts.append(block.get("text", "") or "")
    elif isinstance(content, str):
        text_parts.append(content)
    return "\n".join(text_parts).strip()


def summarize_project(
    project: str,
    commits: list[dict],
    cfg: Config | None = None,
    date_str: str | None = None,
) -> str:
    """Synchronous summary for a single project.

    Tries the Anthropic API when enabled and ``ANTHROPIC_API_KEY`` is set.
    On any failure and ``fallback_to_template`` enabled, returns the template
    summary. If fallback is disabled, re-raises the original error (or, if the
    error is a missing key/import, returns the raw joined subjects).
    """
    _load_dotenv()
    scfg = _resolve_cfg(cfg)

    if not commits:
        return template_summarize(project, commits)

    prompt = build_prompt(project, commits, date_str or "", scfg.prompt_template)

    use_llm = scfg.enabled and bool(os.getenv("ANTHROPIC_API_KEY"))
    if use_llm:
        try:
            return _anthropic_text(prompt, scfg)
        except Exception as exc:  # noqa: BLE001 - we intentionally catch all
            logger.warning(
                "Anthropic summarization failed for %s: %s", project, exc
            )
            if not scfg.fallback_to_template:
                # Avoid crashing on missing-key/import issues.
                if isinstance(exc, (ImportError, KeyError, ValueError)):
                    return template_summarize(project, commits)
                raise
            # fall through to template

    return template_summarize(project, commits)


async def summarize_project_async(
    project: str,
    commits: list[dict],
    cfg: Config | None = None,
    date_str: str | None = None,
) -> str:
    """Async summary for a single project.

    Uses the Anthropic async client when available; otherwise runs the sync
    implementation in a thread executor so callers can ``await`` uniformly.
    """
    _load_dotenv()
    scfg = _resolve_cfg(cfg)

    if not commits:
        return template_summarize(project, commits)

    use_llm = scfg.enabled and bool(os.getenv("ANTHROPIC_API_KEY"))
    if use_llm:
        try:
            from anthropic import AsyncAnthropic  # optional dependency

            prompt = build_prompt(
                project, commits, date_str or "", scfg.prompt_template
            )
            client = AsyncAnthropic()
            resp = await client.messages.create(
                model=scfg.model,
                max_tokens=scfg.max_tokens,
                messages=[{"role": "user", "content": prompt}],
            )
            text_parts: list[str] = []
            content = getattr(resp, "content", None)
            if isinstance(content, list):
                for block in content:
                    if getattr(block, "type", None) == "text":
                        text_parts.append(getattr(block, "text", "") or "")
                    elif isinstance(block, dict) and block.get("type") == "text":
                        text_parts.append(block.get("text", "") or "")
            elif isinstance(content, str):
                text_parts.append(content)
            result = "\n".join(text_parts).strip()
            if result:
                return result
            # Empty result -> fall back.
            if not scfg.fallback_to_template:
                return template_summarize(project, commits)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Async Anthropic summarization failed for %s: %s", project, exc
            )
            if not scfg.fallback_to_template:
                if isinstance(exc, (ImportError, KeyError, ValueError)):
                    return template_summarize(project, commits)
                raise
            # fall through to template
        return template_summarize(project, commits)

    # No LLM path: run the sync template summarizer in an executor to stay async.
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, template_summarize, project, commits)


def summarize_all(
    collector_output: list[dict],
    cfg: Config | None = None,
    date_str: str | None = None,
) -> list[dict]:
    """Summarize every project from ``collect_all`` output.

    ``collector_output`` is the list returned by ``collect_all``: each element
    has ``project``, ``commits``, and ``repo_path``.

    Returns a list of dicts:
        {
            "project": str,
            "repo_path": str,
            "entry": str,            # 1-2 line summary
            "commits_count": int,
            "raw_commits": list,    # the original commit dicts
        }

    Projects with zero commits are still included with ``entry=""`` and a
    note, so downstream writers see a complete picture.
    """
    results: list[dict] = []
    for item in collector_output or []:
        project = item.get("project", "")
        repo_path = item.get("repo_path", "")
        commits = item.get("commits", []) or []
        commits_count = len(commits)

        if commits_count == 0:
            entry = ""  # no commits -> empty entry (caller may skip/annotate)
        else:
            entry = summarize_project(project, commits, cfg, date_str)

        results.append(
            {
                "project": project,
                "repo_path": repo_path,
                "entry": entry,
                "commits_count": commits_count,
                "raw_commits": commits,
            }
        )
    return results


def sanitize_log_text(text: str, *, strip_trailing_period: bool = False) -> str:
    """Normalize generated Coffee OS text: ban em/en dashes and clean whitespace."""
    if not text:
        return ""
    s = re.sub(r"\s*[—–]\s*", ", ", str(text))
    s = re.sub(r",\s*,+", ", ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if strip_trailing_period and s.endswith(".") and not s.endswith("..."):
        s = s[:-1].rstrip()
    return s


def load_voice_profile(cfg: Config | None) -> str:
    """Read voice-profile.md if configured and present."""
    if cfg is None:
        return ""
    raw_path = cfg.summarizer.voice_profile_path
    if not raw_path:
        return ""
    p = cfg.resolve_path(raw_path)
    if p.exists():
        try:
            return p.read_text(encoding="utf-8")[:4000]
        except OSError:
            return ""
    return ""


def _cli_prompt(provider: str, prompt: str, timeout: float) -> str:
    """Invoke a headless local CLI ('agy' or 'claude') and return stdout."""
    exe = shutil.which(provider)
    if not exe:
        raise FileNotFoundError(f"CLI not found: {provider}")
    if provider == "agy":
        cmd = [
            exe,
            "-p",
            prompt,
            "--output-format",
            "text",
            "--disable-slash-commands",
            "--model",
            "flash",
            "--print-timeout",
            f"{max(10, int(timeout))}s",
        ]
    elif provider == "claude":
        cmd = [exe, "-p", prompt, "--output-format", "text"]
    else:
        raise ValueError(f"Unsupported CLI provider: {provider}")

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("ANTIGRAVITY_") and k not in {"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"}
    }
    res = subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=clean_env,
        timeout=timeout + 5,
        check=True,
    )
    return res.stdout.strip()


def _invoke_llm(prompt: str, cfg: Config | None) -> str:
    """Run the configured summarizer provider; raises if all configured LLMs fail."""
    _load_dotenv()
    scfg = _resolve_cfg(cfg)
    if not scfg.enabled:
        raise RuntimeError("Summarizer disabled")

    pref = (scfg.provider or "auto").lower()
    has_anthropic = bool(os.getenv("ANTHROPIC_API_KEY"))

    order: list[str]
    if pref == "auto":
        order = (["anthropic"] if has_anthropic else []) + ["agy", "claude"]
    elif pref == "template":
        raise RuntimeError("Template mode selected")
    else:
        order = [pref]

    last_exc: Exception | None = None
    for backend in order:
        try:
            if backend == "anthropic":
                if not has_anthropic:
                    raise RuntimeError("ANTHROPIC_API_KEY not set")
                return _anthropic_text(prompt, scfg, timeout=scfg.cli_timeout)
            if backend in ("agy", "claude"):
                return _cli_prompt(backend, prompt, timeout=scfg.cli_timeout)
        except Exception as exc:
            last_exc = exc
            logger.debug("Summarizer backend %s unavailable/failed: %s", backend, exc)
    raise RuntimeError(f"All LLM backends failed ({last_exc})")


def _bundle_context_text(bundle: dict[str, Any]) -> str:
    """Format commits, AI sessions, and artifacts from one project+date bundle."""
    lines: list[str] = []
    commits = bundle.get("commits") or []
    sessions = bundle.get("sessions") or []
    artifacts = bundle.get("artifacts") or []
    if commits:
        lines.append("Git commits:")
        lines.append(_commits_text(commits))
    if sessions:
        lines.append("\nCoding sessions:")
        for s in sessions[:6]:
            title = s.get("title") or s.get("source") or "session"
            prompts = "; ".join((s.get("user_prompts") or [])[:3])
            notes = " | ".join((s.get("assistant_notes") or [])[-1:])
            lines.append(f"- [{s.get('source')}] {title}: {prompts}")
            if notes:
                lines.append(f"    outcome: {notes[:240]}")
    if artifacts:
        lines.append("\nArtifacts modified/created:")
        for a in artifacts[:10]:
            lines.append(f"- {a.get('path')}")
    return "\n".join(lines).strip()


def _extract_json_rows(raw_text: str) -> list[dict[str, Any]]:
    """Extract a JSON list of task row dicts from LLM output."""
    txt = (raw_text or "").strip()
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", txt)
    if m:
        txt = m.group(1).strip()
    start = txt.find("[")
    end = txt.rfind("]")
    if start != -1 and end != -1 and end > start:
        txt = txt[start : end + 1]
    data = json.loads(txt)
    if not isinstance(data, list):
        raise ValueError("Expected JSON array of rows")
    return [r for r in data if isinstance(r, dict) and str(r.get("task", "")).strip()]


def _clean_rows(
    rows: list[dict[str, Any]],
    *,
    default_branch: str = "",
    default_status: str = "Completed",
    sensitive: bool = False,
) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for r in rows:
        task = sanitize_log_text(str(r.get("task", "")), strip_trailing_period=True)
        if not task:
            continue
        comments = "" if sensitive else sanitize_log_text(str(r.get("comments", "")))
        reference = sanitize_log_text(str(r.get("reference") or default_branch or ""))
        status = str(r.get("status") or default_status).strip()
        if status not in ("Completed", "In Progress", "Not Started", "Tomorrow"):
            status = default_status
        cleaned.append(
            {
                "task": task,
                "comments": comments,
                "reference": reference,
                "status": status,
            }
        )
    return cleaned


def _format_commit_subject_fallback(subject: str) -> str:
    """Turn 'feat(ui): add X' into 'Added X' when falling back deterministically."""
    s = re.sub(r"^(feat|fix|refactor|docs|chore|perf|style|test|port|ci|merge)(\([^)]*\))?:\s*", "", subject.strip(), flags=re.I)
    if not s:
        return sanitize_log_text(subject, strip_trailing_period=True)
    low = s.lower()
    if low.startswith(("add ", "added ", "fix ", "fixed ", "enable ", "enabled ", "update ", "updated ", "remove ", "removed ", "restrict ", "restricted ")):
        first, rest = s.split(" ", 1) if " " in s else (s, "")
        past = {
            "add": "Added",
            "fix": "Fixed",
            "enable": "Enabled",
            "update": "Updated",
            "remove": "Removed",
            "restrict": "Restricted",
        }.get(first.lower(), first.capitalize())
        return sanitize_log_text(f"{past} {rest}".strip(), strip_trailing_period=True)
    return sanitize_log_text(s[0].upper() + s[1:], strip_trailing_period=True)


def template_rows_fallback(bundle: dict[str, Any], default_status: str = "Completed") -> list[dict[str, Any]]:
    """Deterministic fallback producing Coffee OS rows without an LLM."""
    project = bundle.get("project", "")
    sensitive = bool(bundle.get("sensitive", False))
    branch = str(bundle.get("branch", ""))
    commits = bundle.get("commits") or []
    sessions = bundle.get("sessions") or []

    if sensitive:
        if not commits and not sessions:
            return []
        return [
            {
                "task": f"Worked on {project.lower()} updates and workflow fixes",
                "comments": "",
                "reference": branch,
                "status": default_status,
            }
        ]

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in commits:
        subj = (c.get("subject") or "").strip()
        if _is_noise(subj) or subj.lower().startswith("merge "):
            continue
        formatted = _format_commit_subject_fallback(subj)
        key = formatted.lower()
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "task": formatted,
                "comments": "",
                "reference": branch,
                "status": default_status,
            }
        )

    if not rows and commits:
        rows.append(
            {
                "task": template_summarize(project, commits),
                "comments": "",
                "reference": branch,
                "status": default_status,
            }
        )
    elif not rows and sessions:
        s0 = sessions[0]
        title = sanitize_log_text(s0.get("title") or (s0.get("user_prompts") or [""])[0], strip_trailing_period=True)
        if title:
            rows.append(
                {
                    "task": f"Worked on {title[:100]}",
                    "comments": "",
                    "reference": branch or s0.get("branch", ""),
                    "status": "In Progress",
                }
            )
    return _clean_rows(rows, default_branch=branch, default_status=default_status, sensitive=sensitive)


def summarize_bundle_rows(
    bundle: dict[str, Any],
    cfg: Config | None = None,
) -> list[dict[str, Any]]:
    """Generate structured Coffee OS task rows for a single (date, project) bundle."""
    commits = bundle.get("commits") or []
    sessions = bundle.get("sessions") or []
    artifacts = bundle.get("artifacts") or []
    if not commits and not sessions and not artifacts:
        return []

    project = bundle.get("project", "")
    date_str = bundle.get("date", "")
    sensitive = bool(bundle.get("sensitive", False))
    branch = str(bundle.get("branch", ""))
    default_status = cfg.writer.coffee_os.default_status if cfg else "Completed"
    voice_profile = load_voice_profile(cfg)
    context_text = _bundle_context_text(bundle)

    sensitivity_note = (
        "HALF-INFO PRIVACY MODE IS ON for this project: summarize ONLY the high-level outcome in 1 short row, "
        "do NOT mention local automation tools (dunstify, rofi), voice extraction, internal scripts, or sensitive details, and leave comments empty."
        if sensitive
        else "Keep any sensitive credentials, internal IPs, or private tooling details out of the logs."
    )

    prompt = (
        f"Generate Coffee OS daily log rows for project '{project}' on {date_str}.\n\n"
        f"Voice & Style Rules:\n{voice_profile}\n\n"
        f"Extra instructions:\n"
        f"- Output ONLY a JSON array of objects: "
        f'[{{"task": "...", "comments": "...", "reference": "...", "status": "Completed|In Progress"}}].\n'
        f"- NEVER use em dashes (—) or en dashes (–).\n"
        f"- Merge tiny related fix commits into one row; split unrelated big features into 2-3 rows.\n"
        f"- Default branch for reference (use only if helpful, or leave empty): {branch!r}.\n"
        f"- {sensitivity_note}\n\n"
        f"Work Activity:\n{context_text}"
    )

    try:
        raw = _invoke_llm(prompt, cfg)
        rows = _extract_json_rows(raw)
        cleaned = _clean_rows(
            rows,
            default_branch=branch,
            default_status=default_status,
            sensitive=sensitive,
        )
        if cleaned:
            return cleaned
    except Exception as exc:
        logger.info("LLM row summary fell back to template for %s (%s): %s", project, date_str, exc)

    return template_rows_fallback(bundle, default_status=default_status)


def revise_bundle_rows(
    rows: list[dict[str, Any]],
    feedback: str,
    bundle: dict[str, Any],
    cfg: Config | None = None,
) -> list[dict[str, Any]]:
    """Revise draft Coffee OS rows using user feedback from the notification edit loop."""
    sensitive = bool(bundle.get("sensitive", False))
    branch = str(bundle.get("branch", ""))
    default_status = cfg.writer.coffee_os.default_status if cfg else "Completed"
    voice_profile = load_voice_profile(cfg)
    context_text = _bundle_context_text(bundle)

    prompt = (
        f"Revise these Coffee OS draft rows for '{bundle.get('project', '')}' ({bundle.get('date', '')}) "
        f"according to the user's feedback.\n\n"
        f"Current draft rows:\n{json.dumps(rows, indent=2)}\n\n"
        f"User feedback: {feedback}\n\n"
        f"Voice Rules (must still follow; NEVER use em dashes or en dashes):\n{voice_profile}\n\n"
        f"Original activity context:\n{context_text}\n\n"
        f"Output ONLY the updated JSON array of objects "
        f'[{{"task": "...", "comments": "...", "reference": "...", "status": "Completed|In Progress"}}].'
    )
    raw = _invoke_llm(prompt, cfg)
    updated = _extract_json_rows(raw)
    return _clean_rows(
        updated,
        default_branch=branch,
        default_status=default_status,
        sensitive=sensitive,
    )


__all__ = [
    "template_summarize",
    "build_prompt",
    "summarize_project",
    "summarize_project_async",
    "summarize_all",
    "sanitize_log_text",
    "load_voice_profile",
    "template_rows_fallback",
    "summarize_bundle_rows",
    "revise_bundle_rows",
]
