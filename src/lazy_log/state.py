"""Local state and pending review queue for lazy-log."""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any


class StateStore:
    """Tracks logged and skipped source item IDs plus pending notification drafts."""

    def __init__(self, state_path: Path, pending_dir: Path) -> None:
        self.state_path = state_path
        self.pending_dir = pending_dir
        self._data: dict[str, Any] = {"logged_ids": [], "skipped_ids": [], "updated_at": ""}
        self._load()

    def _load(self) -> None:
        if self.state_path.exists():
            try:
                loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data["logged_ids"] = list(loaded.get("logged_ids", []))
                    self._data["skipped_ids"] = list(loaded.get("skipped_ids", []))
                    self._data["updated_at"] = str(loaded.get("updated_at", ""))
            except Exception:
                pass

    def save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self._data["updated_at"] = datetime.now().isoformat()
        self.state_path.write_text(
            json.dumps(self._data, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    @property
    def seen_ids(self) -> set[str]:
        return set(self._data["logged_ids"]) | set(self._data["skipped_ids"])

    def mark_logged(self, item_ids: list[str]) -> None:
        existing = set(self._data["logged_ids"])
        for iid in item_ids:
            if iid and iid not in existing:
                self._data["logged_ids"].append(iid)
                existing.add(iid)
        self.save()

    def mark_skipped(self, item_ids: list[str]) -> None:
        existing = set(self._data["skipped_ids"])
        for iid in item_ids:
            if iid and iid not in existing:
                self._data["skipped_ids"].append(iid)
                existing.add(iid)
        self.save()

    def save_pending(self, batch: dict[str, Any]) -> Path:
        self.pending_dir.mkdir(parents=True, exist_ok=True)
        batch_id = batch.get("id") or f"{batch.get('date', 'unknown')}-{uuid.uuid4().hex[:8]}"
        batch["id"] = batch_id
        out = self.pending_dir / f"{batch_id}.json"
        out.write_text(json.dumps(batch, indent=2, ensure_ascii=False), encoding="utf-8")
        return out

    def list_pending(self) -> list[tuple[Path, dict[str, Any]]]:
        if not self.pending_dir.exists():
            return []
        items: list[tuple[Path, dict[str, Any]]] = []
        for p in sorted(self.pending_dir.glob("*.json")):
            try:
                items.append((p, json.loads(p.read_text(encoding="utf-8"))))
            except Exception:
                continue
        return items

    def remove_pending(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def bundle_item_ids(bundle: dict[str, Any]) -> list[str]:
    """Extract stable source IDs from a (date, project) bundle."""
    ids: list[str] = []
    for c in bundle.get("commits") or []:
        h = c.get("hash")
        if h:
            ids.append(f"commit:{h}")
    for s in bundle.get("sessions") or []:
        sid = s.get("id")
        if sid:
            ids.append(sid)
    for a in bundle.get("artifacts") or []:
        aid = a.get("id")
        if aid:
            ids.append(aid)
    return ids


def filter_unseen_bundle(bundle: dict[str, Any], seen_ids: set[str]) -> dict[str, Any]:
    """Return a copy of bundle containing only unseen commits, sessions, and artifacts."""
    commits = [c for c in (bundle.get("commits") or []) if f"commit:{c.get('hash')}" not in seen_ids]
    sessions = [s for s in (bundle.get("sessions") or []) if s.get("id") not in seen_ids]
    artifacts = [a for a in (bundle.get("artifacts") or []) if a.get("id") not in seen_ids]
    return {
        **bundle,
        "commits": commits,
        "sessions": sessions,
        "artifacts": artifacts,
    }


__all__ = ["StateStore", "bundle_item_ids", "filter_unseen_bundle"]
