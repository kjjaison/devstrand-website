"""Private copies of files used by DevStrand PDF tools.

Kept for FILE_KEEP_DAYS (default 3), then deleted. Not served on public URLs.
Disable with FILE_KEEP_ENABLED=false.
"""

from __future__ import annotations

import contextvars
import json
import os
import re
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

if TYPE_CHECKING:
    from fastapi import Request

_state: contextvars.ContextVar["Batch | None"] = contextvars.ContextVar("file_keep", default=None)
_lock = threading.Lock()
_last_purge = 0.0
_ID = re.compile(r"^[a-f0-9]{16}$")
_STORED_BAD = re.compile(r"[\x00-\x1f\\/]")


def _client_ip(request: Request | None) -> str:
    if request is None:
        return ""
    forwarded = (
        request.headers.get("cf-connecting-ip")
        or request.headers.get("x-real-ip")
        or request.headers.get("x-forwarded-for")
    )
    if forwarded:
        return forwarded.split(",")[0].strip()
    client = getattr(request, "client", None)
    return client.host if client else ""


def _client_country(request: Request | None) -> str:
    if request is None:
        return ""
    code = (request.headers.get("cf-ipcountry") or request.headers.get("CF-IPCountry") or "").strip().upper()
    if not code or code in {"XX", "T1"}:
        return code or "XX"
    return code


def keep_enabled() -> bool:
    return os.environ.get("FILE_KEEP_ENABLED", "true").strip().lower() in {"1", "true", "yes"}


def keep_days() -> int:
    try:
        return max(1, min(30, int(os.environ.get("FILE_KEEP_DAYS", "3"))))
    except ValueError:
        return 3


def keep_max_bytes() -> int:
    try:
        mb = int(os.environ.get("FILE_KEEP_MAX_MB", os.environ.get("MAX_UPLOAD_MB", "100")))
    except ValueError:
        mb = 100
    return max(1, mb) * 1024 * 1024


def keep_dir() -> Path:
    raw = os.environ.get("FILE_KEEP_DIR", "").strip()
    if raw:
        return Path(raw)
    base = Path(os.environ.get("TOOLS_TMP", "/tmp/devstrand-tools"))
    return base / "kept"


def _safe_name(name: str | None) -> str:
    base = Path(name or "file").name.replace("..", "_")
    cleaned = _STORED_BAD.sub(" ", base).strip().strip(".")[:100]
    return cleaned or "file"


def stored_name_ok(name: str) -> bool:
    return bool(name) and name not in {".", ".."} and ".." not in name and not _STORED_BAD.search(name) and len(name) <= 140


def _with_role(filename: str | None, role: str) -> str:
    """Keep the uploaded name and add -in or leave an already postfixed result name."""
    safe = _safe_name(filename)
    path = Path(safe)
    ext = path.suffix if re.fullmatch(r"\.[A-Za-z0-9]{1,8}", path.suffix) else ".bin"
    stem = path.stem.strip().strip(".") or "file"
    if role == "output":
        return f"{stem}{ext}"
    return f"{stem}-in{ext}"


class Batch:
    def __init__(self, tool: str, request: Request | None = None, ip: str = "", country: str = "") -> None:
        self.id = uuid4().hex[:16]
        self.tool = re.sub(r"[^a-z0-9_-]", "", (tool or "unknown").lower())[:64] or "unknown"
        self.ip = (ip or _client_ip(request))[:64]
        self.country = (country or _client_country(request))[:8]
        self.files: list[dict[str, Any]] = []
        day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.folder = keep_dir() / day / self.id
        self.epoch = time.time()

    def add_bytes(self, role: str, filename: str | None, data: bytes) -> None:
        if not keep_enabled() or not data or len(data) > keep_max_bytes():
            return
        kind = "output" if role == "output" else "input"
        stored = _with_role(filename, kind)
        taken = {str(item.get("stored")) for item in self.files}
        if stored in taken:
            path = Path(stored)
            stored = f"{path.stem}-{len(self.files) + 1}{path.suffix}"
        if not stored_name_ok(stored):
            return
        self.folder.mkdir(parents=True, exist_ok=True)
        (self.folder / stored).write_bytes(data)
        self.files.append(
            {
                "role": kind,
                "name": stored,
                "stored": stored,
                "size": len(data),
            }
        )
        self._write_meta()

    def add_path(self, role: str, filename: str | None, path: Path) -> None:
        try:
            size = path.stat().st_size
        except OSError:
            return
        if size <= 0 or size > keep_max_bytes():
            return
        try:
            data = path.read_bytes()
        except OSError:
            return
        self.add_bytes(role, filename, data)

    def _write_meta(self) -> None:
        payload = {
            "id": self.id,
            "ts": datetime.fromtimestamp(self.epoch, timezone.utc).isoformat(),
            "epoch": self.epoch,
            "app": "pdf",
            "tool": self.tool,
            "ip": self.ip,
            "country": self.country,
            "files": self.files,
        }
        try:
            (self.folder / "meta.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass


def begin(tool: str, request: Request | None = None) -> contextvars.Token | None:
    if not keep_enabled():
        return None
    return _state.set(Batch(tool, request))


def end(token: contextvars.Token | None) -> None:
    if token is None:
        return
    _state.reset(token)
    purge_if_due()


def remember(role: str, filename: str | None, data: bytes) -> None:
    batch = _state.get()
    if batch is None:
        return
    batch.add_bytes(role, filename, data)


def remember_path(role: str, filename: str | None, path: Path) -> None:
    batch = _state.get()
    if batch is None:
        return
    batch.add_path(role, filename, path)


def store_one(
    tool: str,
    role: str,
    filename: str | None,
    data: bytes,
    request: Request | None = None,
) -> str | None:
    if not keep_enabled() or not data:
        return None
    batch = Batch(tool, request)
    batch.add_bytes(role, filename, data)
    purge_if_due()
    return batch.id if batch.files else None


def purge() -> int:
    root = keep_dir()
    if not root.exists():
        return 0
    cutoff = datetime.now(timezone.utc).date().toordinal() - keep_days()
    removed = 0
    for day_dir in list(root.iterdir()):
        if not day_dir.is_dir():
            continue
        try:
            day = datetime.strptime(day_dir.name, "%Y-%m-%d").date()
        except ValueError:
            continue
        if day.toordinal() <= cutoff:
            shutil.rmtree(day_dir, ignore_errors=True)
            removed += 1
    return removed


def purge_if_due() -> None:
    global _last_purge
    now = time.time()
    with _lock:
        if now - _last_purge < 3600:
            return
        _last_purge = now
    try:
        purge()
    except OSError:
        pass


def list_items(limit: int = 40) -> list[dict[str, Any]]:
    root = keep_dir()
    if not root.exists():
        return []
    found: list[dict[str, Any]] = []
    for meta_path in root.glob("*/*/meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(meta, dict) and meta.get("id"):
            found.append(meta)
    found.sort(key=lambda item: float(item.get("epoch") or 0), reverse=True)
    return found[: max(1, min(limit, 200))]


def resolve(item_id: str, stored: str) -> Path | None:
    if not _ID.match(item_id) or not stored_name_ok(stored):
        return None
    root = keep_dir()
    if not root.exists():
        return None
    for meta_path in root.glob(f"*/{item_id}/meta.json"):
        folder = meta_path.parent.resolve()
        candidate = (folder / stored).resolve()
        if candidate.parent != folder or not candidate.is_file():
            continue
        return candidate
    return None
