"""Loaders for claims_index.json, gold_set_20.json, and local claim folders.

Prefers `data/` (`data/claims`, `data/claims_index.json`, `data/gold_set_20.json`)
and falls back cleanly to repo-root equivalents.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.config import resolve_data_path


def default_claims_dir() -> Path:
    return resolve_data_path("CLAIMS_DIR", "data/claims", "claims")


def default_claims_index_path() -> Path:
    return resolve_data_path("CLAIMS_INDEX_PATH", "data/claims_index.json", "claims_index.json")


def default_gold_set_path() -> Path:
    return resolve_data_path("GOLD_SET_PATH", "data/gold_set_20.json", "gold_set_20.json")


@dataclass(frozen=True)
class ClaimIndexEntry:
    claim_id: str
    policy_number: str
    files: list[str]

    def resolved_paths(self, claims_dir: Path | None = None) -> list[Path]:
        base = (claims_dir or default_claims_dir()) / self.claim_id
        return [base / fname for fname in self.files]

    def local_availability(self, claims_dir: Path | None = None) -> dict[str, Any]:
        paths = self.resolved_paths(claims_dir)
        existing = [p for p in paths if p.exists()]
        missing = [p.name for p in paths if not p.exists()]
        return {
            "claim_id": self.claim_id,
            "total_files": len(paths),
            "downloaded": len(existing),
            "missing": missing,
            "ready": len(missing) == 0,
        }


def load_claims_index(path: Path | None = None) -> list[ClaimIndexEntry]:
    index_path = path or default_claims_index_path()
    raw = json.loads(index_path.read_text(encoding="utf-8"))
    return [
        ClaimIndexEntry(
            claim_id=str(item["claim_id"]),
            policy_number=str(item["policy_number"]),
            files=[str(f) for f in item.get("files", [])],
        )
        for item in raw
    ]


def load_gold_set(path: Path | None = None) -> list[dict[str, Any]]:
    gold_path = path or default_gold_set_path()
    return json.loads(gold_path.read_text(encoding="utf-8"))


def get_unique_policy_numbers(path: Path | None = None) -> list[str]:
    entries = load_claims_index(path)
    return list(dict.fromkeys(entry.policy_number for entry in entries))


def summarize_local_claims(claims_dir: Path | None = None, index_path: Path | None = None) -> dict[str, Any]:
    entries = load_claims_index(index_path)
    root = claims_dir or default_claims_dir()
    statuses = [e.local_availability(root) for e in entries]
    ready = sum(1 for s in statuses if s["ready"])
    total_files = sum(s["total_files"] for s in statuses)
    downloaded_files = sum(s["downloaded"] for s in statuses)
    return {
        "claims_dir": str(root),
        "total_claims": len(entries),
        "ready_claims": ready,
        "total_files": total_files,
        "downloaded_files": downloaded_files,
    }
