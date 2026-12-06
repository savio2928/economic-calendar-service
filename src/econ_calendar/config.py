"""Configuration loading. Paths are absolute; secrets come only from env/.env."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

PACKAGE_ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        values[key.strip()] = val.strip().strip('"').strip("'")
    return values


@dataclass
class Settings:
    home: Path
    events: dict[str, Any]
    sources: dict[str, Any]
    env: dict[str, str] = field(default_factory=dict)
    watchdog: dict[str, Any] = field(default_factory=dict)

    # ---- paths
    @property
    def data_dir(self) -> Path:
        return self.home / "data"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "economic_calendar.sqlite3"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def health_dir(self) -> Path:
        return self.data_dir / "health"

    @property
    def exports_dir(self) -> Path:
        return self.data_dir / "exports"

    @property
    def logs_dir(self) -> Path:
        return self.home / "logs"

    # ---- env
    def get(self, key: str, default: str | None = None) -> str | None:
        val = os.environ.get(key)
        if val:
            return val
        val = self.env.get(key)
        return val if val else default

    @property
    def user_agent(self) -> str:
        from . import __version__

        return self.get(
            "ECON_CAL_USER_AGENT",
            f"economic-calendar-service/{__version__} (official-source research client; contact not configured)",
        )

    @property
    def api_host(self) -> str:
        return self.get("ECON_CAL_API_HOST", "127.0.0.1")

    @property
    def api_port(self) -> int:
        return int(self.get("ECON_CAL_API_PORT", "8765"))

    def event_defs(self) -> dict[str, dict[str, Any]]:
        return self.events["events"]

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.raw_dir, self.health_dir, self.exports_dir, self.logs_dir):
            p.mkdir(parents=True, exist_ok=True)


DEFAULT_WATCHDOG = {
    "check_interval_seconds": 90,
    "heartbeat_stale_seconds": 180,
    "scheduler_stale_seconds": 180,
    "api_failures_before_unhealthy": 3,
    "disk_warning_gb": 5.0,
    "disk_critical_gb": 2.0,
    "collector_stale_hours": 26,
    "release_poll_stale_seconds": 120,
    "parser_failure_threshold": 5,
    "fetch_failure_threshold": 10,
    "restart_wait_seconds": 45,
    "restart_backoff_minutes": [5, 15, 60],
    "duplicate_alert_suppress_minutes": 15,
    "prolonged_error_minutes": 30,
    "startup_grace_seconds": 240,
    "critical_confirm_checks": 2,
    "kickstart_timeout_seconds": 90,
}


def load_settings(home: Path | str | None = None) -> Settings:
    home_path = Path(home or os.environ.get("ECON_CAL_HOME") or PACKAGE_ROOT).resolve()
    cfg_dir = home_path / "config"
    if not (cfg_dir / "events.yaml").is_file():
        cfg_dir = PACKAGE_ROOT / "config"
    events = yaml.safe_load((cfg_dir / "events.yaml").read_text())
    sources = yaml.safe_load((cfg_dir / "sources.yaml").read_text())
    watchdog = dict(DEFAULT_WATCHDOG)
    wd_file = cfg_dir / "watchdog.yaml"
    if wd_file.is_file():
        watchdog.update(yaml.safe_load(wd_file.read_text()) or {})
    env = _load_dotenv(home_path / ".env")
    return Settings(home=home_path, events=events, sources=sources, env=env, watchdog=watchdog)


@lru_cache(maxsize=1)
def settings() -> Settings:
    return load_settings()
