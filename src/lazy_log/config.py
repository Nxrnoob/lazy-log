"""Config loading for lazy-log.

- YAML config with env-var expansion (${VAR} and ${VAR:default})
- Dataclasses for typed access
- Dynamic project additions = one entry in `repos`
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


_ENV_RE = re.compile(r"\$\{([^}:]+)(?::([^}]*))?\}")


def _expand_env(value: str) -> str:
    def repl(m: re.Match[str]) -> str:
        var, default = m.group(1), m.group(2)
        return os.environ.get(var, default if default is not None else m.group(0))

    return _ENV_RE.sub(repl, value)


def _expand_env_in_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _expand_env(obj)
    if isinstance(obj, dict):
        return {k: _expand_env_in_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_expand_env_in_obj(v) for v in obj]
    return obj


@dataclass
class RepoConfig:
    path: str
    project: str
    author: str | None = None
    sensitive: bool = False

    def expanded_path(self) -> Path:
        # Support ~/ and env vars in path
        p = _expand_env(self.path)
        p = os.path.expanduser(p)
        return Path(p).resolve()


@dataclass
class SummarizerConfig:
    enabled: bool = True
    provider: str = "auto"  # auto | agy | claude | anthropic | template
    model: str = "claude-sonnet-4-20250514"
    max_tokens: int = 512
    cli_timeout: float = 60.0
    fallback_to_template: bool = True
    voice_profile_path: str = "voice-profile.md"
    prompt_template: str = ""


@dataclass
class SourcesConfig:
    git: bool = True
    uncommitted: bool = True
    ai_sessions: bool = True
    artifacts: bool = True
    exclude_t3_checkpoints: bool = True


@dataclass
class CoffeeOsConfig:
    base_url: str = ""
    api_key: str = ""
    api_key_file: str = ""
    default_status: str = "Completed"
    create_missing_projects: bool = False


@dataclass
class ApiAuthConfig:
    type: str = "none"  # cookie | bearer | header | none
    value: str = ""
    header_name: str = "Authorization"


@dataclass
class ApiCsrfConfig:
    enabled: bool = False
    header_name: str = "x-csrf-token"
    value: str = ""
    body_field: str | None = None


@dataclass
class ApiWriterConfig:
    endpoint: str = ""
    method: str = "POST"
    auth: ApiAuthConfig = field(default_factory=ApiAuthConfig)
    csrf: ApiCsrfConfig = field(default_factory=ApiCsrfConfig)
    payload_template: dict[str, Any] = field(default_factory=dict)
    extra_headers: dict[str, str] = field(default_factory=dict)


@dataclass
class PlaywrightWriterConfig:
    url: str = ""
    storage_state: str = "auth.json"
    selectors: dict[str, str] = field(default_factory=dict)
    headless: bool = True
    timeout_ms: int = 10000
    screenshot_on_failure: bool = True
    screenshot_path: str = "logs/playwright-failure.png"


@dataclass
class WriterConfig:
    mode: str = "dry-run"  # dry-run | api | playwright | coffee_os
    api: ApiWriterConfig = field(default_factory=ApiWriterConfig)
    playwright: PlaywrightWriterConfig = field(default_factory=PlaywrightWriterConfig)
    coffee_os: CoffeeOsConfig = field(default_factory=CoffeeOsConfig)


@dataclass
class OrchestrationConfig:
    log_dir: str = "logs"
    save_collector_json: bool = True
    collector_json_path: str = "logs/collector-{date}.json"
    state_path: str = "logs/state.json"
    pending_dir: str = "logs/pending"


@dataclass
class Config:
    author: str = ""
    since: str = "yesterday"
    since_date: str | None = None
    until_date: str | None = None
    repos: list[RepoConfig] = field(default_factory=list)
    sources: SourcesConfig = field(default_factory=SourcesConfig)
    summarizer: SummarizerConfig = field(default_factory=SummarizerConfig)
    writer: WriterConfig = field(default_factory=WriterConfig)
    orchestration: OrchestrationConfig = field(default_factory=OrchestrationConfig)
    config_dir: str = "."

    @property
    def effective_since(self) -> str:
        return self.since_date or self.since

    @property
    def log_dir_path(self) -> Path:
        return Path(_expand_env(self.orchestration.log_dir))

    def resolve_path(self, raw_path: str) -> Path:
        p = Path(os.path.expanduser(_expand_env(raw_path)))
        if not p.is_absolute():
            p = Path(self.config_dir) / p
        return p


def load_config(path: str | Path) -> Config:
    p = Path(path).resolve()
    if not p.exists():
        raise FileNotFoundError(f"Config file not found: {p} (copy config.example.yaml -> config.yaml)")
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    raw = _expand_env_in_obj(raw)

    # Repos
    repos: list[RepoConfig] = []
    for r in raw.get("repos", []) or []:
        repos.append(
            RepoConfig(
                path=str(r.get("path", "")),
                project=str(r.get("project", "")),
                author=r.get("author"),
                sensitive=bool(r.get("sensitive", False)),
            )
        )

    # Sources
    src_raw = raw.get("sources", {}) or {}
    sources = SourcesConfig(
        git=bool(src_raw.get("git", True)),
        uncommitted=bool(src_raw.get("uncommitted", True)),
        ai_sessions=bool(src_raw.get("ai_sessions", True)),
        artifacts=bool(src_raw.get("artifacts", True)),
        exclude_t3_checkpoints=bool(src_raw.get("exclude_t3_checkpoints", True)),
    )

    # Summarizer
    s_raw = raw.get("summarizer", {}) or {}
    summarizer = SummarizerConfig(
        enabled=bool(s_raw.get("enabled", True)),
        provider=str(s_raw.get("provider", "auto")),
        model=str(s_raw.get("model", "claude-sonnet-4-20250514")),
        max_tokens=int(s_raw.get("max_tokens", 512)),
        cli_timeout=float(s_raw.get("cli_timeout", 60.0)),
        fallback_to_template=bool(s_raw.get("fallback_to_template", True)),
        voice_profile_path=str(s_raw.get("voice_profile_path", "voice-profile.md")),
        prompt_template=str(s_raw.get("prompt_template", "")),
    )

    # Writer
    w_raw = raw.get("writer", {}) or {}
    api_raw = w_raw.get("api", {}) or {}
    auth_raw = api_raw.get("auth", {}) or {}
    csrf_raw = api_raw.get("csrf", {}) or {}
    api_cfg = ApiWriterConfig(
        endpoint=str(api_raw.get("endpoint", "")),
        method=str(api_raw.get("method", "POST")).upper(),
        auth=ApiAuthConfig(
            type=str(auth_raw.get("type", "none")),
            value=str(auth_raw.get("value", "")),
            header_name=str(auth_raw.get("header_name", "Authorization")),
        ),
        csrf=ApiCsrfConfig(
            enabled=bool(csrf_raw.get("enabled", False)),
            header_name=str(csrf_raw.get("header_name", "x-csrf-token")),
            value=str(csrf_raw.get("value", "")),
            body_field=csrf_raw.get("body_field"),
        ),
        payload_template=dict(api_raw.get("payload_template", {}) or {}),
        extra_headers=dict(api_raw.get("extra_headers", {}) or {}),
    )
    pw_raw = w_raw.get("playwright", {}) or {}
    pw_cfg = PlaywrightWriterConfig(
        url=str(pw_raw.get("url", "")),
        storage_state=str(pw_raw.get("storage_state", "auth.json")),
        selectors=dict(pw_raw.get("selectors", {}) or {}),
        headless=bool(pw_raw.get("headless", True)),
        timeout_ms=int(pw_raw.get("timeout_ms", 10000)),
        screenshot_on_failure=bool(pw_raw.get("screenshot_on_failure", True)),
        screenshot_path=str(pw_raw.get("screenshot_path", "logs/playwright-failure.png")),
    )
    cos_raw = w_raw.get("coffee_os", {}) or {}
    cos_cfg = CoffeeOsConfig(
        base_url=str(cos_raw.get("base_url", "")),
        api_key=str(cos_raw.get("api_key", "")),
        api_key_file=str(cos_raw.get("api_key_file", "")),
        default_status=str(cos_raw.get("default_status", "Completed")),
        create_missing_projects=bool(cos_raw.get("create_missing_projects", False)),
    )
    writer = WriterConfig(
        mode=str(w_raw.get("mode", "dry-run")),
        api=api_cfg,
        playwright=pw_cfg,
        coffee_os=cos_cfg,
    )

    # Orchestration
    o_raw = raw.get("orchestration", {}) or {}
    orch = OrchestrationConfig(
        log_dir=str(o_raw.get("log_dir", "logs")),
        save_collector_json=bool(o_raw.get("save_collector_json", True)),
        collector_json_path=str(o_raw.get("collector_json_path", "logs/collector-{date}.json")),
        state_path=str(o_raw.get("state_path", "logs/state.json")),
        pending_dir=str(o_raw.get("pending_dir", "logs/pending")),
    )

    return Config(
        author=str(raw.get("author", "")),
        since=str(raw.get("since", "yesterday")),
        since_date=raw.get("since_date"),
        until_date=raw.get("until_date"),
        repos=repos,
        sources=sources,
        summarizer=summarizer,
        writer=writer,
        orchestration=orch,
        config_dir=str(p.parent),
    )
