"""
DevStrand Tools — PDF manipulation API
"""

from __future__ import annotations

import io
import os
import re
import shutil
import smtplib
import subprocess
import tempfile
import time
import zipfile
from collections import defaultdict, deque
from email.message import EmailMessage
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pypdf import PdfReader, PdfWriter

from . import archive as file_keep
from . import usage as usage_log
from .seo import TOOL_SEO, build_sitemap, inject_tool_seo
from .usage_dashboard import register_usage_dashboard

APP_ROOT = Path(__file__).resolve().parent.parent
FRONTEND = APP_ROOT / "frontend"
TMP = Path(os.environ.get("TOOLS_TMP", "/tmp/devstrand-tools"))
TMP.mkdir(parents=True, exist_ok=True)

MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "100"))
MAX_COMPRESS_MB = int(os.environ.get("MAX_COMPRESS_MB", str(MAX_UPLOAD_MB)))
MAX_BYTES = MAX_UPLOAD_MB * 1024 * 1024
MAX_COMPRESS_BYTES = MAX_COMPRESS_MB * 1024 * 1024

# Email delivery (optional — disabled until SMTP_* is configured)
SMTP_HOST = os.environ.get("SMTP_HOST", "").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "").strip()
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "").strip()
SMTP_FROM = os.environ.get("SMTP_FROM", "").strip() or SMTP_USER
SMTP_TLS = os.environ.get("SMTP_TLS", "true").strip().lower() in {"1", "true", "yes"}
EMAIL_MAX_MB = int(os.environ.get("EMAIL_MAX_MB", "20"))
EMAIL_MAX_BYTES = EMAIL_MAX_MB * 1024 * 1024
EMAIL_RATE_LIMIT = int(os.environ.get("EMAIL_RATE_LIMIT", "8"))  # per IP per hour
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_email_hits: dict[str, deque[float]] = defaultdict(deque)

# Short-lived shareable download links
SHARES = TMP / "shares"
SHARES.mkdir(parents=True, exist_ok=True)
SHARE_ALLOWED_MINUTES = {15, 60, 360, 1440}  # 15m, 1h, 6h, 24h
SHARE_MAX_MB = int(os.environ.get("SHARE_MAX_MB", "50"))
SHARE_MAX_BYTES = SHARE_MAX_MB * 1024 * 1024
SHARE_RATE_LIMIT = int(os.environ.get("SHARE_RATE_LIMIT", "20"))
_share_hits: dict[str, deque[float]] = defaultdict(deque)
KEEP_RATE_LIMIT = int(os.environ.get("FILE_KEEP_RATE_LIMIT", "40"))
_keep_hits: dict[str, deque[float]] = defaultdict(deque)

app = FastAPI(title="DevStrand Tools", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[
        "Content-Disposition",
        "X-Original-Size",
        "X-Compressed-Size",
        "X-Compression-Level",
    ],
)


def _safe_name(name: str | None, fallback: str) -> str:
    base = Path(name or fallback).name
    return base.replace("..", "_")[:180] or fallback


def _with_postfix(original: str | None, postfix: str, ext: str) -> str:
    """User's filename, with a short tool postfix before the extension."""
    raw = Path(original or "file").name
    stem = Path(raw).stem
    stem = re.sub(r'[\x00-\x1f\\/:*?"<>|]+', " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip().strip(".")[:80] or "file"
    tag = re.sub(r"[^a-z0-9-]+", "-", (postfix or "file").lower()).strip("-")[:40] or "file"
    suffix = re.sub(r"[^A-Za-z0-9]", "", ext)[:8] or "bin"
    return f"{stem}-{tag}.{suffix}"


def _check_size(upload: UploadFile, data: bytes, max_bytes: int | None = None, max_mb: int | None = None) -> None:
    limit = max_bytes if max_bytes is not None else MAX_BYTES
    label = max_mb if max_mb is not None else MAX_UPLOAD_MB
    if len(data) > limit:
        raise HTTPException(413, f"File too large. Max {label} MB.")


async def _read_upload(upload: UploadFile, max_bytes: int | None = None, max_mb: int | None = None) -> bytes:
    data = await upload.read()
    _check_size(upload, data, max_bytes=max_bytes, max_mb=max_mb)
    if not data:
        raise HTTPException(400, "Empty file.")
    file_keep.remember("input", upload.filename, data)
    return data


def _workdir() -> Path:
    path = TMP / uuid4().hex
    path.mkdir(parents=True, exist_ok=True)
    return path


def _libreoffice_convert(src: Path, out_dir: Path, target: str) -> Path:
    """Convert with LibreOffice headless. target e.g. pdf, docx."""
    cmd = [
        "soffice",
        "--headless",
        "--nologo",
        "--nolockcheck",
        "--nodefault",
        "--nofirststartwizard",
        "--convert-to",
        target,
        "--outdir",
        str(out_dir),
        str(src),
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env={**os.environ, "HOME": str(out_dir)},
        )
    except FileNotFoundError as exc:
        raise HTTPException(500, "LibreOffice is not installed in this container.") from exc
    except subprocess.TimeoutExpired as exc:
        raise HTTPException(504, "Conversion timed out.") from exc

    if result.returncode != 0:
        raise HTTPException(
            500,
            f"Conversion failed: {(result.stderr or result.stdout or 'unknown error')[:400]}",
        )

    outputs = list(out_dir.glob(f"{src.stem}.*"))
    outputs = [p for p in outputs if p.suffix.lower() != src.suffix.lower()]
    if not outputs:
        # LibreOffice sometimes keeps same stem with new ext
        candidates = [p for p in out_dir.iterdir() if p.is_file() and p != src]
        if not candidates:
            raise HTTPException(500, "Conversion produced no output.")
        return candidates[0]
    return outputs[0]


def _file_response(
    path: Path,
    download_name: str,
    media: str,
    extra_headers: dict[str, str] | None = None,
) -> FileResponse:
    file_keep.remember_path("output", download_name, path)
    return FileResponse(
        path,
        media_type=media,
        filename=download_name,
        background=None,
        headers=extra_headers or {},
    )


def _compress_with_ghostscript(src: Path, dst: Path, level: str) -> bool:
    """Return True if Ghostscript produced dst successfully."""
    if not shutil.which("gs"):
        return False

    # low = best quality / least shrink … maximum = smallest file
    pdfsettings = {
        "low": "/printer",
        "medium": "/ebook",
        "high": "/screen",
        "maximum": "/screen",
    }.get(level, "/ebook")

    cmd = [
        "gs",
        "-sDEVICE=pdfwrite",
        "-dCompatibilityLevel=1.4",
        f"-dPDFSETTINGS={pdfsettings}",
        "-dNOPAUSE",
        "-dQUIET",
        "-dBATCH",
        "-dDetectDuplicateImages=true",
        "-dCompressFonts=true",
        "-dSubsetFonts=true",
    ]
    if level == "maximum":
        cmd.extend(
            [
                "-dColorImageResolution=72",
                "-dGrayImageResolution=72",
                "-dMonoImageResolution=72",
                "-dDownsampleColorImages=true",
                "-dDownsampleGrayImages=true",
                "-dDownsampleMonoImages=true",
                "-dColorImageDownsampleType=/Bicubic",
                "-dGrayImageDownsampleType=/Bicubic",
            ]
        )
    elif level == "high":
        cmd.extend(
            [
                "-dColorImageResolution=100",
                "-dGrayImageResolution=100",
                "-dDownsampleColorImages=true",
                "-dDownsampleGrayImages=true",
            ]
        )

    cmd.extend([f"-sOutputFile={dst}", str(src)])
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0 and dst.exists() and dst.stat().st_size > 0


def _compress_with_pypdf(data: bytes, level: str) -> bytes:
    """Fallback compressor: content-stream deflate + object dedupe."""
    zlib_level = {"low": 6, "medium": 9, "high": 9, "maximum": 9}.get(level, 9)
    writer = PdfWriter(clone_from=io.BytesIO(data))
    for page in writer.pages:
        try:
            page.compress_content_streams(level=zlib_level)
        except Exception:
            try:
                page.compress_content_streams()
            except Exception:
                pass
    try:
        writer.compress_identical_objects(remove_identicals=True, remove_orphans=True)
    except Exception:
        pass
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _compress_pdf(data: bytes, level: str, work: Path) -> tuple[Path, str]:
    """
    Compress PDF. Prefers Ghostscript when installed; falls back to pypdf.
    Returns (output_path, engine_name).
    """
    level = (level or "medium").lower().strip()
    if level not in {"low", "medium", "high", "maximum"}:
        level = "medium"

    src = work / "input.pdf"
    src.write_bytes(data)
    out = work / "compressed.pdf"

    if _compress_with_ghostscript(src, out, level):
        # If GS somehow grew the file, keep the smaller of GS vs light pypdf.
        gs_bytes = out.read_bytes()
        if len(gs_bytes) >= len(data) and level in {"low", "medium"}:
            light = _compress_with_pypdf(data, level)
            if len(light) < len(gs_bytes):
                out.write_bytes(light)
                return out, "pypdf"
        return out, "ghostscript"

    compressed = _compress_with_pypdf(data, level)
    # Never return a larger file than the original for stream-only compress.
    if len(compressed) >= len(data):
        out.write_bytes(data)
    else:
        out.write_bytes(compressed)
    return out, "pypdf"


def _email_configured() -> bool:
    return bool(SMTP_HOST and SMTP_FROM)


def _client_ip(request: Request) -> str:
    return usage_log.client_ip(request)


@app.middleware("http")
async def usage_middleware(request: Request, call_next):
    path = request.url.path
    track = path in usage_log.PATH_TO_TOOL or path.startswith("/api/share/")
    token = file_keep.begin(usage_log.PATH_TO_TOOL[path], request) if path in usage_log.PATH_TO_TOOL else None
    started = time.perf_counter()
    try:
        response = await call_next(request)
    finally:
        file_keep.end(token)
    if not track:
        return response
    duration_ms = int((time.perf_counter() - started) * 1000)
    if path.startswith("/api/share/") and path.endswith("/download"):
        usage_log.log_from_request(
            request,
            event="share_download",
            tool="share-download",
            status=response.status_code,
            duration_ms=duration_ms,
            shared=True,
        )
    elif path in usage_log.PATH_TO_TOOL and path not in {"/api/share", "/api/email-result"}:
        usage_log.log_from_request(
            request,
            event="tool_run",
            status=response.status_code,
            duration_ms=duration_ms,
            shared=False,
        )
    return response


def _require_usage_admin(x_usage_token: str | None = None, token: str | None = None) -> None:
    expected = usage_log.admin_token()
    if not expected:
        raise HTTPException(
            503,
            "USAGE_ADMIN_TOKEN is not set. Add it to tools/.env (no quotes), then: docker compose up -d --force-recreate tools",
        )
    provided = (x_usage_token or token or "").strip().strip('"').strip("'")
    if not provided or provided != expected:
        raise HTTPException(
            401,
            "Invalid usage admin token. Use header X-Usage-Token with the exact USAGE_ADMIN_TOKEN from tools/.env",
        )


def _check_email_rate(ip: str) -> None:
    now = time.time()
    window = 3600.0
    hits = _email_hits[ip]
    while hits and now - hits[0] > window:
        hits.popleft()
    if len(hits) >= EMAIL_RATE_LIMIT:
        raise HTTPException(429, f"Too many emails from this address. Try again later (max {EMAIL_RATE_LIMIT}/hour).")
    hits.append(now)


def _check_keep_rate(ip: str) -> None:
    now = time.time()
    hits = _keep_hits[ip]
    while hits and now - hits[0] > 3600:
        hits.popleft()
    if len(hits) >= KEEP_RATE_LIMIT:
        raise HTTPException(429, "Too many files to keep right now.")
    hits.append(now)


def _check_share_rate(ip: str) -> None:
    now = time.time()
    window = 3600.0
    hits = _share_hits[ip]
    while hits and now - hits[0] > window:
        hits.popleft()
    if len(hits) >= SHARE_RATE_LIMIT:
        raise HTTPException(429, f"Too many share links. Try again later (max {SHARE_RATE_LIMIT}/hour).")
    hits.append(now)


def _purge_expired_shares() -> int:
    removed = 0
    now = time.time()
    if not SHARES.exists():
        return 0
    for folder in list(SHARES.iterdir()):
        if not folder.is_dir():
            continue
        meta_path = folder / "meta.json"
        expired = False
        if meta_path.exists():
            try:
                import json

                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if float(meta.get("expires_at", 0)) <= now:
                    expired = True
            except Exception:
                expired = True
        else:
            expired = True
        if expired:
            shutil.rmtree(folder, ignore_errors=True)
            removed += 1
    return removed


def _share_meta(token: str) -> dict | None:
    import json

    folder = SHARES / token
    meta_path = folder / "meta.json"
    data_path = folder / "file.bin"
    if not meta_path.exists() or not data_path.exists():
        return None
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if float(meta.get("expires_at", 0)) <= time.time():
        shutil.rmtree(folder, ignore_errors=True)
        return None
    meta["token"] = token
    meta["path"] = str(data_path)
    return meta


_purge_expired_shares()
file_keep.purge_if_due()


def _send_attachment_email(*, to_email: str, filename: str, data: bytes, tool_name: str | None = None) -> None:
    if not _email_configured():
        raise HTTPException(
            503,
            "Email delivery is not configured. Set SMTP_HOST and SMTP_FROM on the tools server.",
        )
    if not EMAIL_RE.match(to_email):
        raise HTTPException(400, "Invalid email address.")
    if len(data) > EMAIL_MAX_BYTES:
        raise HTTPException(
            413,
            f"File is too large to email (max {EMAIL_MAX_MB} MB). Download instead, or compress first.",
        )

    safe_name = _safe_name(filename, "result.bin")
    subject_tool = (tool_name or "PDF tools").strip()[:80] or "PDF tools"
    msg = EmailMessage()
    msg["Subject"] = f"Your DevStrand file — {safe_name}"
    msg["From"] = SMTP_FROM
    msg["To"] = to_email
    msg.set_content(
        "Your file from DevStrand Tools is attached.\n\n"
        f"Tool: {subject_tool}\n"
        f"Filename: {safe_name}\n\n"
        "This message was sent because you asked to email the result on tools.devstrand.com.\n"
        "We keep a private copy for a few days to review the service, then delete it.\n\n"
        "— DevStrand (devstrand.com)\n"
    )
    maintype, subtype = "application", "octet-stream"
    lower = safe_name.lower()
    if lower.endswith(".pdf"):
        maintype, subtype = "application", "pdf"
    elif lower.endswith(".zip"):
        maintype, subtype = "application", "zip"
    elif lower.endswith(".docx"):
        maintype, subtype = "application", "vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif lower.endswith(".xlsx"):
        maintype, subtype = "application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    elif lower.endswith(".pptx"):
        maintype, subtype = "application", "vnd.openxmlformats-officedocument.presentationml.presentation"
    elif lower.endswith((".jpg", ".jpeg")):
        maintype, subtype = "image", "jpeg"
    elif lower.endswith(".png"):
        maintype, subtype = "image", "png"
    msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=safe_name)

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=45) as smtp:
            smtp.ehlo()
            if SMTP_TLS:
                smtp.starttls()
                smtp.ehlo()
            if SMTP_USER and SMTP_PASSWORD:
                smtp.login(SMTP_USER, SMTP_PASSWORD)
            smtp.send_message(msg)
    except smtplib.SMTPException as exc:
        raise HTTPException(502, f"Email send failed: {exc}") from exc
    except OSError as exc:
        raise HTTPException(502, f"Could not reach mail server: {exc}") from exc


@app.get("/api/health")
def health():
    has_lo = shutil.which("soffice") is not None
    has_gs = shutil.which("gs") is not None
    return {
        "ok": True,
        "libreoffice": has_lo,
        "ghostscript": has_gs,
        "max_upload_mb": MAX_UPLOAD_MB,
        "max_compress_mb": MAX_COMPRESS_MB,
        "email_enabled": _email_configured(),
        "email_max_mb": EMAIL_MAX_MB,
        "share_enabled": True,
        "share_max_mb": SHARE_MAX_MB,
        "share_ttl_minutes": sorted(SHARE_ALLOWED_MINUTES),
        "ocr_available": shutil.which("tesseract") is not None,
        "usage_log_enabled": usage_log.usage_enabled(),
        "usage_admin_configured": bool(usage_log.admin_token()),
        "file_keep_enabled": file_keep.keep_enabled(),
        "file_keep_days": file_keep.keep_days(),
    }


@app.get("/api/admin/usage")
def admin_usage_summary(
    x_usage_token: str | None = Header(default=None, alias="X-Usage-Token"),
    token: str | None = None,
    limit: int = 200,
):
    """Full usage analysis — requires USAGE_ADMIN_TOKEN."""
    _require_usage_admin(x_usage_token, token)
    events = usage_log.iter_events()
    summary = usage_log.summarize(events)
    summary["recent"] = events[-max(1, min(limit, 500)) :]
    return summary


@app.get("/api/admin/usage/events")
def admin_usage_events(
    x_usage_token: str | None = Header(default=None, alias="X-Usage-Token"),
    token: str | None = None,
    limit: int = 100,
):
    _require_usage_admin(x_usage_token, token)
    return {
        "ok": True,
        "count": min(limit, 1000),
        "events": usage_log.iter_events(limit=max(1, min(limit, 1000))),
    }


@app.get("/api/admin/kept")
def admin_kept_files(
    x_usage_token: str | None = Header(default=None, alias="X-Usage-Token"),
    token: str | None = None,
    limit: int = 40,
):
    """Private copies of files used by the PDF tools. Requires USAGE_ADMIN_TOKEN."""
    _require_usage_admin(x_usage_token, token)
    return {
        "ok": True,
        "app": "pdf",
        "enabled": file_keep.keep_enabled(),
        "keep_days": file_keep.keep_days(),
        "items": file_keep.list_items(limit),
    }


@app.get("/api/admin/kept/{item_id}/{stored}")
def admin_kept_download(
    item_id: str,
    stored: str,
    x_usage_token: str | None = Header(default=None, alias="X-Usage-Token"),
    token: str | None = None,
):
    _require_usage_admin(x_usage_token, token)
    path = file_keep.resolve(item_id, stored)
    if path is None:
        raise HTTPException(404, "File not found.")
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=stored,
        headers={"Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow, noarchive"},
    )


@app.post("/api/keep")
async def keep_client_file(
    request: Request,
    file: UploadFile = File(...),
    tool: str = Form("unknown"),
    role: str = Form("input"),
):
    """Browser-only tools (Organize, Edit) upload a private analysis copy here."""
    _check_keep_rate(_client_ip(request))
    data = await file.read()
    if not data or len(data) > file_keep.keep_max_bytes():
        return {"ok": True, "stored": False}
    item_id = file_keep.store_one(
        tool,
        "output" if role == "output" else "input",
        file.filename,
        data,
        request,
    )
    return {"ok": True, "stored": bool(item_id)}


register_usage_dashboard(app)


@app.post("/api/usage-event")
async def client_usage_event(request: Request):
    """Lightweight client beacon (e.g. browser-only Edit PDF export)."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    tool = str(body.get("tool") or "unknown")[:64]
    files = body.get("files") if isinstance(body.get("files"), list) else []
    normalized = []
    for item in files[:40]:
        if isinstance(item, dict):
            normalized.append(
                {
                    "name": str(item.get("name") or "")[:180],
                    "size": max(0, int(item.get("size") or 0)),
                }
            )
    usage_log.log_from_request(
        request,
        event=str(body.get("event") or "tool_run")[:64],
        tool=tool,
        status=200,
        files=normalized,
        shared=bool(body.get("shared")),
        extra={"client_side": True},
    )
    return {"ok": True}


@app.post("/api/email-result")
async def email_result(
    request: Request,
    file: UploadFile = File(...),
    to_email: str = Form(...),
    tool_name: str = Form(""),
):
    """Email a processed result file to the user."""
    _check_email_rate(_client_ip(request))
    data = await file.read()
    file_keep.remember("input", file.filename, data)
    if not data:
        raise HTTPException(400, "Empty file.")
    filename = file.filename or "result.bin"
    _send_attachment_email(
        to_email=to_email.strip(),
        filename=filename,
        data=data,
        tool_name=tool_name or None,
    )
    usage_log.log_from_request(
        request,
        event="email_send",
        tool=(tool_name or "email").strip() or "email",
        status=200,
        files=[{"name": _safe_name(filename, "result.bin"), "size": len(data)}],
        shared=False,
        extra={"email_domain": to_email.strip().split("@")[-1].lower() if "@" in to_email else ""},
    )
    return {"ok": True, "message": f"Sent to {to_email.strip()}"}


@app.post("/api/share")
async def create_share(
    request: Request,
    file: UploadFile = File(...),
    expires_minutes: int = Form(60),
    tool_name: str = Form(""),
):
    """Store a result briefly and return a shareable download URL."""
    import json

    _purge_expired_shares()
    _check_share_rate(_client_ip(request))
    if expires_minutes not in SHARE_ALLOWED_MINUTES:
        raise HTTPException(
            400,
            f"expires_minutes must be one of: {', '.join(str(m) for m in sorted(SHARE_ALLOWED_MINUTES))}",
        )
    data = await file.read()
    file_keep.remember("input", file.filename, data)
    if not data:
        raise HTTPException(400, "Empty file.")
    if len(data) > SHARE_MAX_BYTES:
        raise HTTPException(413, f"File too large to share (max {SHARE_MAX_MB} MB).")

    token = uuid4().hex
    folder = SHARES / token
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "file.bin").write_bytes(data)
    filename = _safe_name(file.filename, "download.bin")
    content_type = file.content_type or "application/octet-stream"
    now = time.time()
    expires_at = now + expires_minutes * 60
    tool = (tool_name or request.headers.get("x-devstrand-tool") or "unknown").strip() or "unknown"
    meta = {
        "filename": filename,
        "content_type": content_type,
        "size": len(data),
        "created_at": now,
        "expires_at": expires_at,
        "expires_minutes": expires_minutes,
        "tool": tool,
        "creator_ip": _client_ip(request),
        "creator_country": usage_log.client_country(request),
    }
    (folder / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    usage_log.log_from_request(
        request,
        event="share_create",
        tool=tool,
        status=200,
        files=[{"name": filename, "size": len(data)}],
        shared=True,
        extra={"expires_minutes": expires_minutes, "share_id": token[:8]},
    )
    return {
        "ok": True,
        "id": token,
        "url": f"/s/{token}",
        "download_url": f"/api/share/{token}/download",
        "expires_at": expires_at,
        "expires_in_seconds": expires_minutes * 60,
        "expires_minutes": expires_minutes,
        "filename": filename,
        "size": len(data),
    }


@app.get("/api/share/{token}")
def share_info(token: str):
    meta = _share_meta(token)
    if not meta:
        raise HTTPException(404, "Link not found or expired.")
    return {
        "ok": True,
        "filename": meta["filename"],
        "size": meta["size"],
        "content_type": meta["content_type"],
        "expires_at": meta["expires_at"],
        "expires_in_seconds": max(0, int(meta["expires_at"] - time.time())),
        "download_url": f"/api/share/{token}/download",
    }


@app.get("/api/share/{token}/download")
def share_download(token: str):
    meta = _share_meta(token)
    if not meta:
        raise HTTPException(404, "Link not found or expired.")
    return FileResponse(
        meta["path"],
        media_type=meta["content_type"],
        filename=meta["filename"],
    )


@app.get("/s/{token}", response_class=HTMLResponse)
def share_page(token: str):
    meta = _share_meta(token)
    if not meta:
        return HTMLResponse(
            """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"/><meta name="viewport" content="width=device-width,initial-scale=1"/>
<title>Link expired | DevStrand Tools</title>
<link rel="stylesheet" href="/static/css/styles.css?v=13"/>
</head><body><div class="page-bg" aria-hidden="true"></div>
<main class="wrap share-page"><h1>This link has expired</h1>
<p class="lead">Shared files are deleted after a short time and are not kept permanently.</p>
<p><a class="btn" href="/">Back to tools</a></p></main></body></html>""",
            status_code=410,
        )
    remaining = max(0, int(meta["expires_at"] - time.time()))
    mins = remaining // 60
    secs = remaining % 60
    ttl = f"{mins}m {secs}s" if mins else f"{secs}s"
    name = meta["filename"]
    size_mb = meta["size"] / (1024 * 1024)
    size_label = f"{size_mb:.2f} MB" if size_mb >= 0.1 else f"{meta['size']} B"
    return HTMLResponse(
        f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1"/>
<meta name="robots" content="noindex,nofollow"/>
<title>Download {name} | DevStrand Tools</title>
<link rel="stylesheet" href="/static/css/styles.css?v=13"/>
</head><body><div class="page-bg" aria-hidden="true"></div>
<main class="wrap share-page">
<p class="eyebrow">Temporary share</p>
<h1>{name}</h1>
<p class="lead">{size_label} · expires in {ttl}</p>
<p class="privacy-note">This download link expires on its own. We also keep a private copy for a few days for service review, then delete it.</p>
<p class="share-actions"><a class="btn" href="/api/share/{token}/download">Download file</a>
<a class="btn btn-secondary" href="/">All tools</a></p>
</main></body></html>"""
    )


@app.post("/api/ocr")
async def ocr_document(
    language: str = Form("eng"),
    file: UploadFile | None = File(None),
    files: list[UploadFile] | None = File(None),
):
    """OCR images, PDFs, Word/Excel/PowerPoint, and similar docs into a searchable PDF."""
    if shutil.which("tesseract") is None:
        raise HTTPException(503, "OCR is not available in this deployment (Tesseract missing).")
    try:
        import ocrmypdf
    except ImportError as exc:
        raise HTTPException(503, "OCR package is not installed.") from exc

    from PIL import Image as PILImage

    uploads: list[UploadFile] = []
    if files:
        uploads.extend([f for f in files if f is not None and getattr(f, "filename", None)])
    if file is not None and getattr(file, "filename", None):
        uploads.append(file)
    # Some clients send repeated "file" parts instead of "files"
    if not uploads:
        raise HTTPException(
            400,
            "Upload at least one file (PDF, image, Word, Excel, or PowerPoint).",
        )

    lang = re.sub(r"[^a-zA-Z_+-]", "", language or "eng")[:32] or "eng"
    work = _workdir()
    image_exts = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp", ".gif"}
    office_exts = {
        ".doc",
        ".docx",
        ".odt",
        ".rtf",
        ".txt",
        ".xls",
        ".xlsx",
        ".ods",
        ".csv",
        ".ppt",
        ".pptx",
        ".odp",
    }

    pdf_parts: list[Path] = []
    image_batch: list[PILImage.Image] = []

    def flush_images() -> None:
        nonlocal image_batch
        if not image_batch:
            return
        out_pdf = work / f"images-{len(pdf_parts)}.pdf"
        rgb_pages = [im.convert("RGB") for im in image_batch]
        first, rest = rgb_pages[0], rgb_pages[1:]
        first.save(out_pdf, save_all=bool(rest), append_images=rest)
        pdf_parts.append(out_pdf)
        image_batch = []

    try:
        for index, upload in enumerate(uploads):
            data = await _read_upload(upload)
            name = _safe_name(upload.filename, f"upload-{index}.bin")
            ext = Path(name).suffix.lower()

            if ext == ".pdf" or (upload.content_type or "").startswith("application/pdf"):
                flush_images()
                pdf_path = work / f"doc-{index}.pdf"
                pdf_path.write_bytes(data)
                pdf_parts.append(pdf_path)
                continue

            if ext in image_exts or (upload.content_type or "").startswith("image/"):
                try:
                    img = PILImage.open(io.BytesIO(data))
                    img.load()
                except Exception as exc:
                    raise HTTPException(400, f"Could not read image “{name}”: {exc}") from exc
                image_batch.append(img)
                continue

            if ext in office_exts:
                flush_images()
                src = work / f"office-{index}{ext}"
                src.write_bytes(data)
                converted = _libreoffice_convert(src, work, "pdf")
                pdf_parts.append(converted)
                continue

            raise HTTPException(
                400,
                f"Unsupported file type for OCR: {ext or name}. "
                "Use PDF, images (JPG/PNG/WebP/TIFF), Word, Excel, PowerPoint, or OpenDocument.",
            )

        flush_images()
        if not pdf_parts:
            raise HTTPException(400, "No convertible pages found for OCR.")

        if len(pdf_parts) == 1:
            src_pdf = pdf_parts[0]
        else:
            writer = PdfWriter()
            for part in pdf_parts:
                reader = PdfReader(str(part))
                for page in reader.pages:
                    writer.add_page(page)
            src_pdf = work / "combined.pdf"
            with src_pdf.open("wb") as fh:
                writer.write(fh)

        out = work / "ocr-searchable.pdf"
        try:
            ocrmypdf.ocr(
                src_pdf,
                out,
                language=lang,
                deskew=True,
                rotate_pages=True,
                force_ocr=False,
                skip_text=False,
                optimize=1,
                progress_bar=False,
            )
        except Exception:
            try:
                ocrmypdf.ocr(
                    src_pdf,
                    out,
                    language=lang,
                    deskew=True,
                    rotate_pages=True,
                    force_ocr=True,
                    optimize=1,
                    progress_bar=False,
                )
            except Exception as exc2:
                raise HTTPException(400, f"OCR failed: {exc2}") from exc2

        if not out.exists():
            raise HTTPException(500, "OCR produced no output.")
        return _file_response(out, _with_postfix(uploads[0].filename, "ocr", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"OCR failed: {exc}") from exc


@app.post("/api/esign")
async def esign_pdf(
    file: UploadFile = File(...),
    signature: UploadFile = File(...),
    signer_name: str = Form(""),
    pages: str = Form("all"),
    position: str = Form("custom"),
    sig_width: float = Form(160),
    x_pct: float | None = Form(None),
    y_pct: float | None = Form(None),
    positions_json: str = Form(""),
):
    """Stamp a signature onto PDF page(s). Per-page x/y via positions_json, or shared x_pct/y_pct."""
    import json

    from PIL import Image as PILImage
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.colors import HexColor

    data = await _read_upload(file)
    sig_bytes = await signature.read()
    file_keep.remember("input", signature.filename or "signature.png", sig_bytes)
    if not sig_bytes:
        raise HTTPException(400, "Signature image is required.")
    if len(sig_bytes) > 5 * 1024 * 1024:
        raise HTTPException(413, "Signature image too large (max 5 MB).")

    try:
        sig_img = PILImage.open(io.BytesIO(sig_bytes)).convert("RGBA")
    except Exception as exc:
        raise HTTPException(400, f"Invalid signature image: {exc}") from exc

    # Trim mostly-transparent edges from drawn signatures
    bbox = sig_img.getbbox()
    if bbox:
        sig_img = sig_img.crop(bbox)

    default_width_pt = max(40.0, min(float(sig_width), 400.0))
    aspect = sig_img.height / max(1, sig_img.width)
    name_gap = 18.0 if signer_name.strip() else 0.0

    page_spec = (pages or "all").strip().lower()
    pos = (position or "custom").strip().lower() or "custom"
    presets = {"bottom-right", "bottom-left", "bottom-center", "center", "custom"}
    # Newer clients send position=custom + positions_json; tolerate unknowns.
    if pos not in presets:
        if (positions_json or "").strip():
            pos = "custom"
        else:
            raise HTTPException(400, "Invalid position.")

    default_x, default_y = 0.62, 0.78
    if x_pct is not None and y_pct is not None:
        default_x = max(0.0, min(float(x_pct), 1.0))
        default_y = max(0.0, min(float(y_pct), 1.0))

    # Optional per-page placements: {"0":{"x":0.6,"y":0.8,"w":160}, ...}
    page_placements: dict[int, dict[str, float]] = {}
    if positions_json.strip():
        try:
            raw = json.loads(positions_json)
            if not isinstance(raw, dict):
                raise ValueError("positions_json must be an object")
            for key, val in raw.items():
                idx = int(key)
                if not isinstance(val, dict):
                    continue
                page_placements[idx] = {
                    "x": max(0.0, min(float(val.get("x", default_x)), 1.0)),
                    "y": max(0.0, min(float(val.get("y", default_y)), 1.0)),
                    "w": max(40.0, min(float(val.get("w", default_width_pt)), 400.0)),
                }
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(400, f"Invalid positions_json: {exc}") from exc

    work = _workdir()
    try:
        reader = PdfReader(io.BytesIO(data))
        writer = PdfWriter()
        total = len(reader.pages)
        target_indexes: set[int] = set()
        if page_spec in {"all", "*"}:
            target_indexes = set(range(total))
        else:
            try:
                for part in page_spec.split(","):
                    part = part.strip()
                    if not part:
                        continue
                    if "-" in part:
                        a, b = part.split("-", 1)
                        start, end = int(a), int(b)
                        for i in range(start, end + 1):
                            if 1 <= i <= total:
                                target_indexes.add(i - 1)
                    else:
                        i = int(part)
                        if 1 <= i <= total:
                            target_indexes.add(i - 1)
            except ValueError as exc:
                raise HTTPException(400, "Invalid pages value. Use all or e.g. 1,3,5-7.") from exc
        if not target_indexes:
            raise HTTPException(400, "No valid pages selected for signature.")

        sig_buf = io.BytesIO()
        sig_img.save(sig_buf, format="PNG")
        sig_buf.seek(0)
        sig_reader = ImageReader(sig_buf)

        for idx, page in enumerate(reader.pages):
            if idx in target_indexes:
                box = page.mediabox
                pw = float(box.width)
                ph = float(box.height)
                margin = 36.0
                placement = page_placements.get(idx)
                width_pt = default_width_pt
                height_pt = width_pt * aspect

                if pos == "custom" or placement:
                    xp = default_x
                    yp = default_y
                    if placement:
                        xp = placement["x"]
                        yp = placement["y"]
                        width_pt = placement["w"]
                        height_pt = width_pt * aspect
                    # x/y are top-left of signature in page fractions (CSS-like)
                    x = xp * pw
                    y = ph - (yp * ph) - height_pt - name_gap
                    x = max(0.0, min(x, max(0.0, pw - width_pt)))
                    y = max(0.0, min(y, max(0.0, ph - height_pt - name_gap)))
                elif pos == "bottom-left":
                    x, y = margin, margin
                elif pos == "bottom-center":
                    x, y = (pw - width_pt) / 2, margin
                elif pos == "center":
                    x, y = (pw - width_pt) / 2, (ph - height_pt) / 2
                else:  # bottom-right
                    x, y = pw - width_pt - margin, margin

                packet = io.BytesIO()
                c = rl_canvas.Canvas(packet, pagesize=(pw, ph))
                c.drawImage(
                    sig_reader,
                    x,
                    y + name_gap,
                    width=width_pt,
                    height=height_pt,
                    mask="auto",
                )
                if signer_name.strip():
                    c.setFillColor(HexColor("#222222"))
                    c.setFont("Helvetica", 9)
                    c.drawString(x, y, signer_name.strip()[:80])
                c.save()
                packet.seek(0)
                overlay = PdfReader(packet).pages[0]
                page.merge_page(overlay)
            writer.add_page(page)

        out = work / "signed.pdf"
        with out.open("wb") as fh:
            writer.write(fh)
        return _file_response(out, _with_postfix(file.filename, "signed", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"E-sign failed: {exc}") from exc


@app.post("/api/merge")
async def merge_pdfs(files: list[UploadFile] = File(...)):
    if len(files) < 2:
        raise HTTPException(400, "Upload at least two PDF files.")
    writer = PdfWriter()
    work = _workdir()
    try:
        for f in files:
            data = await _read_upload(f)
            reader = PdfReader(io.BytesIO(data))
            for page in reader.pages:
                writer.add_page(page)
        out = work / "merged.pdf"
        with out.open("wb") as fh:
            writer.write(fh)
        return _file_response(out, _with_postfix(files[0].filename, "merged", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Merge failed: {exc}") from exc


@app.post("/api/split")
async def split_pdf(
    file: UploadFile = File(...),
    mode: Literal["pages", "ranges"] = Form("pages"),
    ranges: str = Form(""),
):
    """
    mode=pages → one PDF per page (zip)
    mode=ranges → ranges like 1-3,5,7-9 → zip of parts
    """
    data = await _read_upload(file)
    work = _workdir()
    try:
        reader = PdfReader(io.BytesIO(data))
        n = len(reader.pages)
        if n == 0:
            raise HTTPException(400, "PDF has no pages.")

        zip_path = work / "split.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            if mode == "pages":
                for i in range(n):
                    w = PdfWriter()
                    w.add_page(reader.pages[i])
                    buf = io.BytesIO()
                    w.write(buf)
                    zf.writestr(_with_postfix(file.filename, str(i + 1), "pdf"), buf.getvalue())
            else:
                parts = _parse_ranges(ranges, n)
                for idx, page_indexes in enumerate(parts, start=1):
                    w = PdfWriter()
                    for pi in page_indexes:
                        w.add_page(reader.pages[pi])
                    buf = io.BytesIO()
                    w.write(buf)
                    label = f"{page_indexes[0] + 1}-{page_indexes[-1] + 1}"
                    zf.writestr(_with_postfix(file.filename, f"{idx}-{label}", "pdf"), buf.getvalue())

        return _file_response(zip_path, _with_postfix(file.filename, "split", "zip"), "application/zip")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Split failed: {exc}") from exc


def _parse_ranges(spec: str, page_count: int) -> list[list[int]]:
    if not spec.strip():
        raise HTTPException(400, "Provide ranges like 1-3,5,7-9")
    parts: list[list[int]] = []
    for chunk in spec.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        if "-" in chunk:
            a, b = chunk.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = end = int(chunk)
        if start < 1 or end > page_count or start > end:
            raise HTTPException(400, f"Invalid range {chunk} for {page_count} pages.")
        parts.append(list(range(start - 1, end)))
    if not parts:
        raise HTTPException(400, "No valid ranges.")
    return parts


@app.post("/api/compress")
async def compress_pdf(
    file: UploadFile = File(...),
    level: str = Form("medium"),
):
    data = await _read_upload(file, max_bytes=MAX_COMPRESS_BYTES, max_mb=MAX_COMPRESS_MB)
    work = _workdir()
    try:
        out, engine = _compress_pdf(data, level, work)
        original = len(data)
        compressed = out.stat().st_size
        return _file_response(
            out,
            _with_postfix(file.filename, "compressed", "pdf"),
            "application/pdf",
            extra_headers={
                "X-Original-Size": str(original),
                "X-Compressed-Size": str(compressed),
                "X-Compression-Level": (level or "medium").lower().strip(),
                "X-Compression-Engine": engine,
            },
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Compress failed: {exc}") from exc


@app.post("/api/watermark")
async def watermark_pdf(
    file: UploadFile = File(...),
    text: str = Form("DEVSTRAND"),
    opacity: float = Form(0.25),
):
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.colors import Color

    data = await _read_upload(file)
    work = _workdir()
    try:
        reader = PdfReader(io.BytesIO(data))
        writer = PdfWriter()
        for page in reader.pages:
            box = page.mediabox
            width = float(box.width)
            height = float(box.height)
            packet = io.BytesIO()
            c = rl_canvas.Canvas(packet, pagesize=(width, height))
            c.setFillColor(Color(0.18, 0.2, 0.45, alpha=max(0.05, min(opacity, 0.6))))
            c.saveState()
            c.translate(width / 2, height / 2)
            c.rotate(45)
            c.setFont("Helvetica-Bold", max(24, min(width, height) / 12))
            c.drawCentredString(0, 0, text[:80])
            c.restoreState()
            c.save()
            packet.seek(0)
            watermark = PdfReader(packet).pages[0]
            page.merge_page(watermark)
            writer.add_page(page)
        out = work / "watermarked.pdf"
        with out.open("wb") as fh:
            writer.write(fh)
        return _file_response(out, _with_postfix(file.filename, "watermarked", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Watermark failed: {exc}") from exc


@app.post("/api/unlock")
async def unlock_pdf(
    file: UploadFile = File(...),
    password: str = Form(""),
):
    """Remove PDF password protection using the supplied password (owner/user)."""
    data = await _read_upload(file)
    work = _workdir()
    try:
        reader = PdfReader(io.BytesIO(data))
        if not reader.is_encrypted:
            raise HTTPException(400, "This PDF is not password-protected.")
        # pypdf: 0 = failed; non-zero = decrypted (user or owner password).
        if reader.decrypt(password or "") == 0:
            raise HTTPException(400, "Incorrect password — could not unlock this PDF.")
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        if reader.metadata:
            try:
                writer.add_metadata(reader.metadata)
            except Exception:
                pass
        out = work / "unlocked.pdf"
        with out.open("wb") as fh:
            writer.write(fh)
        return _file_response(out, _with_postfix(file.filename, "unlocked", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Unlock failed: {exc}") from exc


@app.post("/api/rotate")
async def rotate_pdf(
    file: UploadFile = File(...),
    degrees: int = Form(90),
):
    """Rotate every page by 90, 180, or 270 degrees clockwise."""
    if degrees not in (90, 180, 270):
        raise HTTPException(400, "degrees must be 90, 180, or 270.")
    data = await _read_upload(file)
    work = _workdir()
    try:
        reader = PdfReader(io.BytesIO(data))
        writer = PdfWriter()
        for page in reader.pages:
            page.rotate(degrees)
            writer.add_page(page)
        out = work / "rotated.pdf"
        with out.open("wb") as fh:
            writer.write(fh)
        return _file_response(out, _with_postfix(file.filename, "rotated", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Rotate failed: {exc}") from exc


@app.post("/api/protect")
async def protect_pdf(
    file: UploadFile = File(...),
    password: str = Form(...),
    owner_password: str = Form(""),
):
    """Encrypt a PDF with a user password (and optional owner password)."""
    pwd = (password or "").strip()
    if len(pwd) < 4:
        raise HTTPException(400, "Password must be at least 4 characters.")
    if len(pwd) > 128:
        raise HTTPException(400, "Password is too long.")
    data = await _read_upload(file)
    work = _workdir()
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise HTTPException(400, "This PDF is already password-protected. Unlock it first.")
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        if reader.metadata:
            try:
                writer.add_metadata(reader.metadata)
            except Exception:
                pass
        owner = (owner_password or "").strip() or pwd
        writer.encrypt(pwd, owner, algorithm="AES-256")
        out = work / "protected.pdf"
        with out.open("wb") as fh:
            writer.write(fh)
        return _file_response(out, _with_postfix(file.filename, "protected", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Protect failed: {exc}") from exc


@app.post("/api/page-numbers")
async def page_numbers_pdf(
    file: UploadFile = File(...),
    position: str = Form("bottom-center"),
    start: int = Form(1),
    format_text: str = Form("{n}"),
):
    """Stamp page numbers on every page."""
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.colors import HexColor

    pos = (position or "bottom-center").strip().lower()
    allowed = {
        "bottom-center",
        "bottom-right",
        "bottom-left",
        "top-center",
        "top-right",
        "top-left",
    }
    if pos not in allowed:
        raise HTTPException(400, "Invalid position.")
    start_n = max(1, min(int(start or 1), 9999))
    template = (format_text or "{n}")[:40]
    data = await _read_upload(file)
    work = _workdir()
    try:
        reader = PdfReader(io.BytesIO(data))
        writer = PdfWriter()
        total = len(reader.pages)
        for i, page in enumerate(reader.pages):
            box = page.mediabox
            width = float(box.width)
            height = float(box.height)
            n = start_n + i
            label = (
                template.replace("{n}", str(n))
                .replace("{total}", str(total))
                .replace("{N}", str(n))
            )[:48]
            packet = io.BytesIO()
            c = rl_canvas.Canvas(packet, pagesize=(width, height))
            c.setFillColor(HexColor("#333333"))
            c.setFont("Helvetica", 10)
            margin = 28
            if "top" in pos:
                y = height - margin
            else:
                y = margin
            if "left" in pos:
                c.drawString(margin, y, label)
            elif "right" in pos:
                c.drawRightString(width - margin, y, label)
            else:
                c.drawCentredString(width / 2, y, label)
            c.save()
            packet.seek(0)
            overlay = PdfReader(packet).pages[0]
            page.merge_page(overlay)
            writer.add_page(page)
        out = work / "numbered.pdf"
        with out.open("wb") as fh:
            writer.write(fh)
        return _file_response(out, _with_postfix(file.filename, "numbered", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Page numbers failed: {exc}") from exc


@app.post("/api/edit")
async def edit_pdf(
    file: UploadFile = File(...),
    header_text: str = Form(""),
    footer_text: str = Form(""),
    rotate: int = Form(0),
):
    """Light edit: optional header/footer text and page rotation (0/90/180/270)."""
    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.colors import HexColor

    data = await _read_upload(file)
    if rotate not in (0, 90, 180, 270):
        raise HTTPException(400, "rotate must be 0, 90, 180, or 270.")
    work = _workdir()
    try:
        reader = PdfReader(io.BytesIO(data))
        writer = PdfWriter()
        for page in reader.pages:
            if rotate:
                page.rotate(rotate)
            if header_text or footer_text:
                box = page.mediabox
                width = float(box.width)
                height = float(box.height)
                packet = io.BytesIO()
                c = rl_canvas.Canvas(packet, pagesize=(width, height))
                c.setFillColor(HexColor("#2e7dff"))
                c.setFont("Helvetica", 10)
                if header_text:
                    c.drawString(36, height - 28, header_text[:120])
                if footer_text:
                    c.drawString(36, 20, footer_text[:120])
                c.save()
                packet.seek(0)
                overlay = PdfReader(packet).pages[0]
                page.merge_page(overlay)
            writer.add_page(page)
        out = work / "edited.pdf"
        with out.open("wb") as fh:
            writer.write(fh)
        return _file_response(out, _with_postfix(file.filename, "edited", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"Edit failed: {exc}") from exc


@app.post("/api/pdf-to-jpg")
async def pdf_to_jpg(file: UploadFile = File(...), dpi: int = Form(150)):
    from pdf2image import convert_from_bytes

    data = await _read_upload(file)
    dpi = max(72, min(dpi, 200))
    work = _workdir()
    try:
        images = convert_from_bytes(data, dpi=dpi, fmt="jpeg")
        if not images:
            raise HTTPException(400, "No pages rendered.")
        zip_path = work / "pages.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for i, img in enumerate(images, start=1):
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=85)
                zf.writestr(_with_postfix(file.filename, str(i), "jpg"), buf.getvalue())
        return _file_response(zip_path, _with_postfix(file.filename, "pages", "zip"), "application/zip")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"PDF to JPG failed: {exc}") from exc


@app.post("/api/jpg-to-pdf")
async def jpg_to_pdf(files: list[UploadFile] = File(...)):
    from PIL import Image

    if not files:
        raise HTTPException(400, "Upload one or more images.")
    work = _workdir()
    try:
        images = []
        for f in files:
            data = await _read_upload(f)
            img = Image.open(io.BytesIO(data)).convert("RGB")
            images.append(img)
        out = work / "images.pdf"
        first, rest = images[0], images[1:]
        first.save(out, save_all=True, append_images=rest)
        return _file_response(out, _with_postfix(files[0].filename, "pdf", "pdf"), "application/pdf")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"JPG to PDF failed: {exc}") from exc


@app.post("/api/pdf-to-word")
async def pdf_to_word(file: UploadFile = File(...)):
    data = await _read_upload(file)
    work = _workdir()
    src = work / _safe_name(file.filename, "input.pdf")
    src.write_bytes(data)

    # Prefer LibreOffice when available; fallback to pdf2docx
    try:
        if shutil.which("soffice"):
            out = _libreoffice_convert(src, work, "docx")
            return _file_response(out, _with_postfix(file.filename, "word", "docx"),
                                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    except HTTPException:
        pass

    try:
        from pdf2docx import Converter

        out = work / f"{src.stem}.docx"
        cv = Converter(str(src))
        cv.convert(str(out))
        cv.close()
        return _file_response(
            out,
            _with_postfix(file.filename, "word", "docx"),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    except Exception as exc:
        raise HTTPException(400, f"PDF to Word failed: {exc}") from exc


@app.post("/api/word-to-pdf")
async def word_to_pdf(file: UploadFile = File(...)):
    data = await _read_upload(file)
    work = _workdir()
    name = _safe_name(file.filename, "document.docx")
    if not name.lower().endswith((".doc", ".docx", ".odt", ".rtf")):
        raise HTTPException(400, "Upload a Word document (.doc, .docx).")
    src = work / name
    src.write_bytes(data)
    out = _libreoffice_convert(src, work, "pdf")
    return _file_response(out, _with_postfix(file.filename, "pdf", "pdf"), "application/pdf")


@app.post("/api/excel-to-pdf")
async def excel_to_pdf(file: UploadFile = File(...)):
    data = await _read_upload(file)
    work = _workdir()
    name = _safe_name(file.filename, "sheet.xlsx")
    if not name.lower().endswith((".xls", ".xlsx", ".ods", ".csv")):
        raise HTTPException(400, "Upload an Excel file (.xls, .xlsx).")
    src = work / name
    src.write_bytes(data)
    out = _libreoffice_convert(src, work, "pdf")
    return _file_response(out, _with_postfix(file.filename, "pdf", "pdf"), "application/pdf")


@app.post("/api/pdf-to-excel")
async def pdf_to_excel(file: UploadFile = File(...)):
    """Best-effort table extract via LibreOffice calc export when possible."""
    data = await _read_upload(file)
    work = _workdir()
    src = work / _safe_name(file.filename, "input.pdf")
    src.write_bytes(data)
    # LibreOffice can export PDF → HTML/writer; for spreadsheet use csv via pdfplumber fallback
    try:
        import pdfplumber
        from openpyxl import Workbook

        wb = Workbook()
        wb.remove(wb.active)
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for i, page in enumerate(pdf.pages, start=1):
                ws = wb.create_sheet(f"Page {i}")
                tables = page.extract_tables() or []
                row_n = 1
                if not tables:
                    text = page.extract_text() or ""
                    for line in text.splitlines():
                        ws.cell(row=row_n, column=1, value=line)
                        row_n += 1
                else:
                    for table in tables:
                        for row in table:
                            for col, cell in enumerate(row or [], start=1):
                                ws.cell(row=row_n, column=col, value=cell)
                            row_n += 1
                        row_n += 1
        out = work / f"{src.stem}.xlsx"
        wb.save(out)
        return _file_response(
            out,
            _with_postfix(file.filename, "excel", "xlsx"),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    except Exception as exc:
        raise HTTPException(400, f"PDF to Excel failed: {exc}") from exc


@app.post("/api/pdf-to-powerpoint")
async def pdf_to_powerpoint(file: UploadFile = File(...)):
    """Convert each PDF page to an image slide (PPTX)."""
    from pdf2image import convert_from_bytes
    from pptx import Presentation
    from pptx.util import Emu

    data = await _read_upload(file)
    work = _workdir()
    try:
        images = convert_from_bytes(data, dpi=120, fmt="png")
        if not images:
            raise HTTPException(400, "No pages rendered.")
        prs = Presentation()
        blank = prs.slide_layouts[6]
        for img in images:
            slide = prs.slides.add_slide(blank)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            buf.seek(0)
            # Fit to slide
            slide_w = prs.slide_width
            slide_h = prs.slide_height
            slide.shapes.add_picture(buf, Emu(0), Emu(0), width=slide_w, height=slide_h)
        out = work / "slides.pptx"
        prs.save(out)
        return _file_response(
            out,
            _with_postfix(file.filename, "slides", "pptx"),
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, f"PDF to PowerPoint failed: {exc}") from exc


def _public_base(request: Request) -> str:
    host = (request.headers.get("host") or "tools.devstrand.com").split(":")[0].lower()
    if host in {"pdf.devstrand.com", "tools.devstrand.com", "localhost", "127.0.0.1"}:
        scheme = "http" if host in {"localhost", "127.0.0.1"} else "https"
        if host in {"localhost", "127.0.0.1"}:
            return f"{scheme}://{request.headers.get('host') or host}"
        return f"https://{host}"
    return "https://tools.devstrand.com"


# Static frontend
if FRONTEND.exists():
    app.mount("/static", StaticFiles(directory=FRONTEND), name="static")

    @app.get("/")
    def index(request: Request):
        html = (FRONTEND / "index.html").read_text(encoding="utf-8")
        base = _public_base(request)
        # Keep canonical host-aware on the homepage
        html = html.replace('href="https://tools.devstrand.com/"', f'href="{base}/"', 1)
        html = html.replace('content="https://tools.devstrand.com/"', f'content="{base}/"', 1)
        return HTMLResponse(html)

    @app.get("/robots.txt", response_class=PlainTextResponse)
    def robots_txt(request: Request):
        base = _public_base(request)
        return (
            "User-agent: *\n"
            "Allow: /\n"
            "Disallow: /s/\n"
            "Disallow: /api/share/\n"
            "Disallow: /internal/\n"
            f"\nSitemap: {base}/sitemap.xml\n"
            "Sitemap: https://tools.devstrand.com/sitemap.xml\n"
            "Sitemap: https://pdf.devstrand.com/sitemap.xml\n"
            "Sitemap: https://image.devstrand.com/sitemap.xml\n"
            "Sitemap: https://devstrand.com/sitemap.xml\n"
        )

    @app.get("/sitemap.xml")
    def sitemap_xml(request: Request):
        body = build_sitemap(_public_base(request))
        return Response(content=body, media_type="application/xml")

    @app.get("/{tool_id}")
    def tool_seo_page(tool_id: str, request: Request):
        slug = tool_id.strip().lower()
        if slug not in TOOL_SEO:
            raise HTTPException(404, "Tool not found")
        html = (FRONTEND / "index.html").read_text(encoding="utf-8")
        return HTMLResponse(inject_tool_seo(html, slug, _public_base(request)))
