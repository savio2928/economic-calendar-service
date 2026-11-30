"""Structured JSONL logging plus a readable rotating application log.

Never log API keys, cookies or alert destinations: `jlog` redacts known
secret-looking keys and query parameters.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_lock = threading.Lock()
_jsonl_path: Path | None = None
_SECRET_KEYS = re.compile(r"(key|token|secret|password|cookie|registrationkey|userid|destination|phone|to_addr)",
                          re.I)
_SECRET_QS = re.compile(r"(?i)(registrationkey|userid|key|api_key)=([^&\s\"']+)")


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return _SECRET_QS.sub(lambda m: f"{m.group(1)}=***", value)
    if isinstance(value, dict):
        return {k: ("***" if _SECRET_KEYS.search(str(k)) else redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def setup_logging(logs_dir: Path, name: str = "app", jsonl_name: str = "events.jsonl",
                  level: int = logging.INFO) -> None:
    global _jsonl_path
    logs_dir.mkdir(parents=True, exist_ok=True)
    _jsonl_path = logs_dir / jsonl_name
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)
    fh = logging.handlers.RotatingFileHandler(logs_dir / f"{name}.log", maxBytes=10_000_000, backupCount=10)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(fh)
    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root.addHandler(sh)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def jlog(event_type: str, **fields: Any) -> None:
    rec = {"ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), "event": event_type,
           **redact(fields)}
    line = json.dumps(rec, sort_keys=True, default=str)
    logging.getLogger("econ_calendar.events").info(line)
    if _jsonl_path is None:
        return
    with _lock:
        # Simple size-based rotation for the JSONL stream.
        try:
            if _jsonl_path.exists() and _jsonl_path.stat().st_size > 20_000_000:
                _jsonl_path.rename(_jsonl_path.with_suffix(f".{datetime.now():%Y%m%d%H%M%S}.jsonl"))
        except OSError:
            pass
        with open(_jsonl_path, "a") as f:
            f.write(line + "\n")
