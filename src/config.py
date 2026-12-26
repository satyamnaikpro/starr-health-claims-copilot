"""Centralized environment-driven configuration for Starr Health Claims Copilot.

Loads values strictly from environment variables (with optional `.env` file support).
Zero credentials or API keys are hardcoded here.

Data directory resolution prefers `data/` (e.g. `data/claims`, `data/claims_index.json`,
`data/gold_set_20.json`, `data/policies`) and falls back to repo-root equivalents.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path | None = None) -> None:
    """Minimal stdlib .env loader (does not override existing environment variables)."""
    env_path = path or (REPO_ROOT / ".env")
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def resolve_data_path(env_var: str, *candidates: str) -> Path:
    """Resolve a path from env var if it exists, otherwise pick the first existing candidate."""
    raw = os.getenv(env_var, "").strip()
    if raw:
        p = Path(raw)
        resolved = p if p.is_absolute() else (REPO_ROOT / p)
        if resolved.exists():
            return resolved
    for rel in candidates:
        candidate = REPO_ROOT / rel
        if candidate.exists():
            return candidate
    return REPO_ROOT / candidates[0]


@dataclass(frozen=True)
class SOAPConfig:
    url: str
    username: str
    password: str
    timeout_seconds: float = 15.0
    max_retries: int = 3
    backoff_base_seconds: float = 0.5
    cache_ttl_seconds: float = 300.0
    cache_path: Path | None = None
    circuit_breaker_threshold: int = 5
    circuit_breaker_cooldown_seconds: float = 30.0

    @classmethod
    def from_env(cls) -> SOAPConfig:
        load_dotenv()
        url = os.getenv("SOAP_URL", "http://127.0.0.1:8099/soap").strip()
        username = os.getenv("SOAP_USERNAME", "").strip()
        password = os.getenv("SOAP_PASSWORD", "").strip()
        cache_path_env = os.getenv("SOAP_CACHE_PATH", "").strip()
        return cls(
            url=url,
            username=username,
            password=password,
            timeout_seconds=float(os.getenv("SOAP_TIMEOUT_SECONDS", "15")),
            max_retries=int(os.getenv("SOAP_MAX_RETRIES", "3")),
            backoff_base_seconds=float(os.getenv("SOAP_BACKOFF_BASE_SECONDS", "0.5")),
            cache_ttl_seconds=float(os.getenv("SOAP_CACHE_TTL_SECONDS", "300")),
            cache_path=Path(cache_path_env) if cache_path_env else None,
            circuit_breaker_threshold=int(os.getenv("SOAP_CIRCUIT_BREAKER_THRESHOLD", "5")),
            circuit_breaker_cooldown_seconds=float(
                os.getenv("SOAP_CIRCUIT_BREAKER_COOLDOWN_SECONDS", "30")
            ),
        )


@dataclass(frozen=True)
class AppConfig:
    env: str
    data_residency_region: str
    claims_dir: Path
    policies_dir: Path
    claims_index_path: Path
    gold_set_path: Path
    ocr_cache_dir: Path
    audit_log_path: Path
    soap: SOAPConfig

    @classmethod
    def from_env(cls) -> AppConfig:
        load_dotenv()
        return cls(
            env=os.getenv("APP_ENV", "development"),
            data_residency_region=os.getenv("DATA_RESIDENCY_REGION", "ap-south-1"),
            claims_dir=resolve_data_path("CLAIMS_DIR", "data/claims", "claims"),
            policies_dir=resolve_data_path("POLICIES_DIR", "data/policies", "policies"),
            claims_index_path=resolve_data_path("CLAIMS_INDEX_PATH", "data/claims_index.json", "claims_index.json"),
            gold_set_path=resolve_data_path("GOLD_SET_PATH", "data/gold_set_20.json", "gold_set_20.json"),
            ocr_cache_dir=Path(os.getenv("OCR_CACHE_DIR", str(REPO_ROOT / "data" / "ocr_cache"))),
            audit_log_path=Path(os.getenv("AUDIT_LOG_PATH", str(REPO_ROOT / "data" / "audit_log.jsonl"))),
            soap=SOAPConfig.from_env(),
        )
