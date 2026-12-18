"""Unit tests for lazy-log upgrades."""

from __future__ import annotations

import json
from pathlib import Path

from lazy_log.collector import _is_t3_checkpoint, collect_repo, local_date_from_commit
from lazy_log.config import CoffeeOsConfig, RepoConfig, load_config
from lazy_log.sources import _match_repo
from lazy_log.state import StateStore, bundle_item_ids, filter_unseen_bundle
from lazy_log.summarizer import sanitize_log_text, template_rows_fallback
from lazy_log.writer_coffee_os import CoffeeOsClient, resolve_coffee_os_auth


def test_sanitize_log_text_removes_dashes_and_period() -> None:
    assert (
        sanitize_log_text("Added API keys — scoped access – for scripts.", strip_trailing_period=True)
        == "Added API keys, scoped access, for scripts"
    )
    assert sanitize_log_text("Keeping ellipsis...", strip_trailing_period=True) == "Keeping ellipsis..."


def test_t3_checkpoint_detection_and_date_grouping() -> None:
    assert _is_t3_checkpoint({"author_name": "T3 Code", "subject": "t3 checkpoint"})
    assert _is_t3_checkpoint({"author_name": "alice", "subject": "t3 checkpoint ref=x"})
    assert not _is_t3_checkpoint({"author_name": "alice", "subject": "fix(ui): clean header"})
    assert len(local_date_from_commit({"authored_at": "2026-12-01T08:00:00+00:00"})) == 10


def test_sources_strictly_ignore_personal_paths(tmp_path: Path) -> None:
    work = tmp_path / "acme-backend"
    work.mkdir()
    personal = tmp_path / "personal-notes"
    personal.mkdir()
    allowed = {work.resolve(): RepoConfig(path=str(work), project="Acme Backend")}

    assert _match_repo(str(work / "backend"), allowed) is not None
    assert _match_repo(str(personal), allowed) is None
    assert _match_repo(str(tmp_path), allowed) is None


def test_sensitive_fallback_uses_half_info() -> None:
    rows = template_rows_fallback(
        {
            "project": "Misc",
            "sensitive": True,
            "branch": "main",
            "commits": [{"subject": "feat: extracted 41 rows and added dunstify rofi hook"}],
            "sessions": [],
        }
    )
    assert len(rows) == 1
    assert "dunstify" not in rows[0]["task"].lower()
    assert "rofi" not in rows[0]["task"].lower()
    assert rows[0]["comments"] == ""


def test_load_config_with_coffee_os(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
author: "alice"
repos:
  - path: "~/lazy-log"
    project: "Misc"
    sensitive: true
writer:
  mode: "coffee_os"
  coffee_os:
    base_url: "https://example.test"
    api_key_file: "~/missing.key"
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.writer.mode == "coffee_os"
    assert cfg.repos[0].sensitive is True
    assert cfg.writer.coffee_os.base_url == "https://example.test"


def test_resolve_coffee_os_auth_reads_key_file(tmp_path: Path) -> None:
    key_file = tmp_path / "coffee-os.key"
    key_file.write_text(
        "clog_testtoken12345\n\ncurl -H 'Authorization: Bearer clog_testtoken12345' https://coffee.example/api/whoami\n",
        encoding="utf-8",
    )
    base, tok = resolve_coffee_os_auth(CoffeeOsConfig(base_url="", api_key_file=str(key_file)))
    assert base == "https://coffee.example"
    assert tok == "clog_testtoken12345"


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict) -> None:
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._payload


class _FakeHttpClient:
    def __init__(self) -> None:
        self.posts: list[dict] = []

    def request(self, method: str, url: str, json: dict | None = None, headers: dict | None = None):
        if method == "GET" and url.endswith("/api/projects"):
            return _FakeResponse(200, {"projects": [{"id": "p1", "name": "Acme Web"}]})
        if method == "GET" and "/api/tasks?date=" in url:
            return _FakeResponse(200, {"tasks": [{"project_id": "p1", "task": "Existing task"}]})
        if method == "POST" and url.endswith("/api/tasks"):
            self.posts.append(json or {})
            return _FakeResponse(201, {"task": {"id": "t-new", **(json or {})}})
        raise AssertionError(f"Unexpected {method} {url}")


def test_coffee_os_client_deduplicates_tasks() -> None:
    fake = _FakeHttpClient()
    client = CoffeeOsClient(CoffeeOsConfig(base_url="https://coffee.test", api_key="clog_abc"), client=fake)
    res = client.submit_rows(
        "Acme Web",
        "2026-12-16",
        [
            {"task": "Existing task", "status": "Completed"},
            {"task": "Added BOM Excel export", "status": "Completed"},
        ],
    )
    assert res["ok"] is True
    assert len(res["posted"]) == 1
    assert res["duplicates_skipped"] == ["Existing task"]
    assert fake.posts[0]["project_id"] == "p1"


def test_state_store_roundtrip_and_filtering(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.json", tmp_path / "pending")
    bundle = {
        "date": "2026-12-16",
        "project": "Acme Web",
        "commits": [{"hash": "abc"}, {"hash": "def"}],
        "sessions": [{"id": "s1"}],
        "artifacts": [],
    }
    store.mark_logged(["commit:abc"])
    store.mark_skipped(["s1"])
    unseen = filter_unseen_bundle(bundle, store.seen_ids)
    assert bundle_item_ids(unseen) == ["commit:def"]
    p = store.save_pending({"date": "2026-12-16", "project": "Acme Web", "rows": [{"task": "x"}]})
    assert len(store.list_pending()) == 1
    store.remove_pending(p)
    assert len(store.list_pending()) == 0


def test_collect_repo_returns_head_commits_with_t3_exclusion(tmp_path: Path) -> None:
    import subprocess

    repo = tmp_path / "demo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "alice"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "alice@example.com"], cwd=repo, check=True)
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "feat: initial work"], cwd=repo, check=True, capture_output=True)
    # Create a T3 checkpoint ref pointing at a child commit off HEAD; HEAD commits must still be returned.
    head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    subprocess.run(["git", "update-ref", "refs/t3/orchestration-v2/checkpoints/x/0", head_sha], cwd=repo, check=True)

    res = collect_repo(
        RepoConfig(path=str(repo), project="Acme Web"),
        author="alice",
        since="2020-01-01",
        exclude_t3_checkpoints=True,
    )
    assert res["warnings"] is None
    assert len(res["commits"]) == 1
    assert res["commits"][0]["subject"] == "feat: initial work"
