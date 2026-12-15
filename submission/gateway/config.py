"""Settings, read once from environment variables. A missing or bad value stops startup."""
import os
from dataclasses import dataclass


def _required(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(f"Missing required environment variable {name}")
    return value


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name, str(default))
    if not raw.isdigit() or int(raw) == 0:
        raise SystemExit(f"{name} must be a positive integer, got {raw!r}")
    return int(raw)


@dataclass(frozen=True)
class Settings:
    database_url: str
    audit_key: bytes
    admin_token: str
    tool_timeout_ms: int      # per-attempt deadline unless the tool sets its own
    max_attempts: int         # HTTP requests per call, first try included
    backoff_base_ms: int      # wait before retry n is base * 2**(n-1)
    rate_limit_per_min: int   # per agent, per tool
    lease_margin_ms: int      # grace after a deadline before a `running` call counts as crashed
    loop_interval_ms: int     # how often the recovery loop runs
    seed_file: str | None


def load() -> Settings:
    return Settings(
        database_url=_required("DATABASE_URL"),
        audit_key=_required("AUDIT_KEY").encode(),
        admin_token=_required("ADMIN_TOKEN"),
        tool_timeout_ms=_positive_int("TOOL_TIMEOUT_MS", 5000),
        max_attempts=_positive_int("MAX_ATTEMPTS", 3),
        backoff_base_ms=_positive_int("BACKOFF_BASE_MS", 100),
        rate_limit_per_min=_positive_int("RATE_LIMIT_PER_MIN", 10),
        lease_margin_ms=_positive_int("LEASE_MARGIN_MS", 2000),
        loop_interval_ms=_positive_int("LOOP_INTERVAL_MS", 500),
        seed_file=os.environ.get("SEED_FILE") or None,
    )
