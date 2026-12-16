"""Persistent deduplication state stored in posted.json."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Set

from src.models import PostRecord


class PostedStateStore:
    """Tracks previously published GitHub repositories to avoid duplicates."""

    SCHEMA_VERSION = 1

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._records: List[dict] = []
        self._posted_names: Set[str] = set()
        self.load()

    def load(self) -> None:
        """Load posted history from JSON, supporting legacy string-list format."""
        self._records = []
        self._posted_names = set()

        if not self.path.exists():
            return

        raw_text = self.path.read_text(encoding="utf-8").strip()
        if not raw_text:
            return

        payload = json.loads(raw_text)
        entries: Iterable = []
        if isinstance(payload, dict):
            entries = payload.get("posted", [])
        elif isinstance(payload, list):
            entries = payload

        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                repo_name = entry.strip()
                self._records.append(
                    {
                        "repo": repo_name,
                        "url": f"https://github.com/{repo_name}",
                        "posted_at": "",
                        "tweet_id": "",
                        "tweet_text": "",
                        "stars_at_post": 0,
                    }
                )
                self._posted_names.add(repo_name.lower())
            elif isinstance(entry, dict) and entry.get("repo"):
                repo_name = str(entry["repo"]).strip()
                self._records.append(entry)
                self._posted_names.add(repo_name.lower())

    def is_posted(self, repo_full_name: str) -> bool:
        return repo_full_name.strip().lower() in self._posted_names

    @property
    def posted_count(self) -> int:
        return len(self._posted_names)

    @property
    def records(self) -> List[dict]:
        return list(self._records)

    def add(self, record: PostRecord) -> None:
        """Append a newly posted repository record and persist atomically."""
        normalized = record.repo.strip().lower()
        if normalized in self._posted_names:
            return
        self._records.append(record.to_dict())
        self._posted_names.add(normalized)
        self.save()

    def save(self) -> None:
        """Atomically persist state to disk."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": self.SCHEMA_VERSION,
            "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "posted": self._records,
        }
        tmp_path = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, self.path)
