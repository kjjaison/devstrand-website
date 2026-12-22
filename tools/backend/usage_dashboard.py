"""Private usage dashboard for tools, image, and LiveTranslate.

Not linked from the public site. A valid USAGE_ADMIN_TOKEN is required
before any numbers are shown. Remote apps are read server-side so the
browser never sees their tokens.
"""

from __future__ import annotations

from urllib.parse import quote, urlencode

import hashlib
import hmac
import html
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from fastapi import Form, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from . import archive as file_keep
from . import usage as usage_log

COOKIE = "ds_usage"
COOKIE_PATH = "/internal/usage"
SEAL = b"devstrand-usage-dashboard-v1"
_login_fails: dict[str, deque[float]] = defaultdict(deque)
FAIL_LIMIT = 8
FAIL_WINDOW = 900.0

_HEADERS = {
    "Cache-Control": "no-store",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
}


def _clean(raw: str | None) -> str:
    return (raw or "").strip().strip('"').strip("'")


def _env_token(name: str) -> str:
    return _clean(os.environ.get(name, "")) or usage_log.admin_token()


def _sources() -> list[dict[str, str]]:
    return [
        {
            "id": "image",
            "label": "Image editor",
            "url": _clean(os.environ.get("IMAGE_USAGE_URL", "")) or "https://image.devstrand.com",
            "token": _env_token("IMAGE_USAGE_TOKEN"),
        },
        {
            "id": "livetranslate",
            "label": "LiveTranslate",
            "url": _clean(os.environ.get("LIVETRANSLATE_USAGE_URL", "")) or "https://livetranslate.devstrand.com",
            "token": _env_token("LIVETRANSLATE_USAGE_TOKEN"),
        },
    ]


def _seal() -> str:
    token = usage_log.admin_token()
    return hmac.new(token.encode(), SEAL, hashlib.sha256).hexdigest()


def _authed(request) -> bool:
    if not usage_log.admin_token():
        return False
    given = request.cookies.get(COOKIE, "")
    expected = _seal()
    if len(given) != len(expected):
        return False
    return hmac.compare_digest(given, expected)


def _secure_cookie(request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto == "https" or "https" in (request.headers.get("cf-visitor") or ""):
        return True
    return request.url.scheme == "https"


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status, headers=_HEADERS)
    return HTMLResponse(body, status_code=status, headers=_HEADERS)


def _shell(title: str, inner: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="robots" content="noindex, nofollow, noarchive" />
  <title>{html.escape(title)}</title>
  <style>
    :root {{ color-scheme: dark; --ink:#eef2ff; --muted:#9aa3c7; --line:rgba(238,242,255,.12); --panel:#12182b; --bad:#f0a3a8; --ok:#8fd0b5; }}
    * {{ box-sizing: border-box; }}
    body {{ margin:0; font:15px/1.5 ui-sans-serif, system-ui, sans-serif; color:var(--ink);
      background:#070a14 radial-gradient(ellipse 70% 40% at 10% 0%, rgba(77,159,255,.18), transparent 55%); }}
    main {{ width:min(1100px, calc(100% - 2rem)); margin:0 auto; padding:1.5rem 0 3rem; }}
    h1 {{ font-size:1.6rem; margin:0 0 .25rem; }}
    h2 {{ font-size:1.05rem; margin:0 0 .75rem; }}
    p {{ color:var(--muted); }}
    a {{ color:#9ec5ff; }}
    header {{ display:flex; justify-content:space-between; gap:1rem; align-items:flex-end; margin-bottom:1.25rem; }}
    form.login {{ width:min(420px, 100%); background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:1.25rem; }}
    label {{ display:block; margin:.8rem 0 .3rem; }}
    input {{ width:100%; padding:.65rem .75rem; border-radius:10px; border:1px solid var(--line); background:#0b1020; color:var(--ink); }}
    button {{ margin-top:.9rem; border:0; border-radius:999px; padding:.6rem 1rem; background:#3d7eff; color:white; font-weight:650; cursor:pointer; }}
    button.ghost {{ background:transparent; color:var(--muted); border:1px solid var(--line); margin:0; }}
    .err {{ color:var(--bad); }}
    .grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(240px, 1fr)); gap:.8rem; }}
    .card, .panel {{ background:var(--panel); border:1px solid var(--line); border-radius:14px; padding:1rem; }}
    .stat {{ font-size:1.7rem; font-weight:700; }}
    table {{ width:100%; border-collapse:collapse; font-size:.86rem; }}
    th, td {{ text-align:left; padding:.45rem .4rem; border-bottom:1px solid var(--line); vertical-align:top; }}
    th {{ color:var(--muted); font-weight:600; }}
    .scroll {{ overflow:auto; }}
    .ok {{ color:var(--ok); }}
    .bad {{ color:var(--bad); }}
    .bars {{ display:flex; flex-direction:column; gap:.35rem; margin-top:.6rem; }}
    .bar {{ display:grid; grid-template-columns:6.5rem 1fr auto; gap:.5rem; align-items:center; color:var(--muted); font-size:.8rem; }}
    .bar span {{ height:.45rem; border-radius:99px; background:#3d7eff; display:block; }}
    details {{ margin-top:.2rem; }}
    summary {{ cursor:pointer; color:#9ec5ff; }}
    .section {{ margin-top:1.25rem; }}
    .pager {{ display:flex; flex-wrap:wrap; gap:.45rem; align-items:center; margin-top:.9rem; }}
    .pager a, .pager span {{ display:inline-block; min-width:2rem; text-align:center; padding:.28rem .55rem;
      border:1px solid var(--line); border-radius:8px; text-decoration:none; color:var(--ink); }}
    .pager .current {{ background:#3d7eff; border-color:#3d7eff; color:#fff; font-weight:650; }}
    .pager .muted {{ color:var(--muted); border-color:transparent; }}
    .table-meta {{ margin:.15rem 0 .7rem; }}
    .count-scroll {{ max-height:16rem; }}
    .filters {{ display:flex; flex-wrap:wrap; gap:.7rem 1rem; align-items:center; margin:.2rem 0 .9rem; }}
    .filters fieldset {{ border:1px solid var(--line); border-radius:12px; padding:.55rem .8rem .7rem; margin:0; }}
    .filters legend {{ color:var(--muted); padding:0 .3rem; }}
    .filters label {{ display:inline-flex; align-items:center; gap:.35rem; margin:.2rem .7rem .2rem 0; color:var(--ink); }}
    .filters input {{ width:auto; }}
    .filters button {{ margin:0; }}
    .filters a {{ color:#9ec5ff; }}
  </style>
</head>
<body><main>{inner}</main></body>
</html>"""


def _login_html(error: str = "") -> str:
    note = f'<p class="err">{html.escape(error)}</p>' if error else ""
    inner = f"""
    <h1>Usage</h1>
    <p>Private. This page is not part of the public site.</p>
    <form class="login" method="post" action="/internal/usage/login" autocomplete="off">
      {note}
      <label for="token">Admin token</label>
      <input id="token" name="token" type="password" autocomplete="off" spellcheck="false" required />
      <button type="submit">Open dashboard</button>
    </form>"""
    return _shell("Usage", inner)


def _limited(ip: str) -> bool:
    now = time.time()
    hits = _login_fails[ip]
    while hits and now - hits[0] > FAIL_WINDOW:
        hits.popleft()
    return len(hits) >= FAIL_LIMIT


def _mark_fail(ip: str) -> None:
    _login_fails[ip].append(time.time())


def _fetch_remote(url: str, token: str) -> dict[str, Any]:
    if not token:
        return {"ok": False, "error": "No usage token configured for this app."}
    target = url.rstrip("/") + "/api/admin/usage?limit=500"
    req = urllib.request.Request(
        target,
        headers={"X-Usage-Token": token, "Accept": "application/json", "User-Agent": "devstrand-usage-dashboard"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as res:
            data = json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            body = json.loads(exc.read().decode("utf-8"))
            detail = str(body.get("error") or "")[:180]
        except Exception:
            detail = ""
        return {"ok": False, "error": detail or f"HTTP {exc.code}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:180]}
    if not isinstance(data, dict):
        return {"ok": False, "error": "Unexpected response."}
    data["ok"] = True
    return data


def _fetch_remote_events(url: str, token: str) -> list[dict[str, Any]]:
    if not token:
        return []
    target = url.rstrip("/") + "/api/admin/usage/events?limit=1000"
    req = urllib.request.Request(
        target,
        headers={"X-Usage-Token": token, "Accept": "application/json", "User-Agent": "devstrand-usage-dashboard"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as res:
            data = json.loads(res.read().decode("utf-8"))
    except Exception:
        return []
    events = data.get("events") if isinstance(data, dict) else None
    if not isinstance(events, list):
        return []
    return [event for event in events if isinstance(event, dict)]


def _fetch_remote_kept(url: str, token: str) -> list[dict[str, Any]]:
    if not token:
        return []
    target = url.rstrip("/") + "/api/admin/kept?limit=40"
    req = urllib.request.Request(
        target,
        headers={"X-Usage-Token": token, "Accept": "application/json", "User-Agent": "devstrand-usage-dashboard"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as res:
            data = json.loads(res.read().decode("utf-8"))
    except Exception:
        return []
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _local_summary() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    events = usage_log.iter_events()
    summary = usage_log.summarize(events)
    summary["ok"] = True
    return summary, events


def _load() -> list[dict[str, Any]]:
    summary, events = _local_summary()
    local = {
        "id": "tools",
        "label": "PDF tools",
        "summary": summary,
        "events": events,
        "kept": file_keep.list_items(40),
    }
    remotes = _sources()

    def _bundle(src: dict[str, str]) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
        summary = _fetch_remote(src["url"], src["token"])
        if not summary.get("ok"):
            return summary, [], []
        events = _fetch_remote_events(src["url"], src["token"])
        if not events:
            recent = summary.get("recent") if isinstance(summary.get("recent"), list) else []
            events = [event for event in recent if isinstance(event, dict)]
        kept = _fetch_remote_kept(src["url"], src["token"])
        return summary, events, kept

    with ThreadPoolExecutor(max_workers=max(1, len(remotes))) as pool:
        fetched = list(pool.map(_bundle, remotes))
    panels = [local]
    for src, (summary, events, kept) in zip(remotes, fetched):
        panels.append(
            {
                "id": src["id"],
                "label": src["label"],
                "summary": summary,
                "events": events,
                "kept": kept,
            }
        )
    return panels


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _count_table(title: str, counts: dict[str, Any] | None, limit: int | None = None) -> str:
    rows = sorted((counts or {}).items(), key=lambda item: (-int(item[1] or 0), str(item[0])))
    if limit is not None:
        rows = rows[:limit]
    if not rows:
        return f"<h2>{_esc(title)}</h2><p>No events yet.</p>"
    body = "".join(f"<tr><td>{_esc(key)}</td><td>{int(value or 0)}</td></tr>" for key, value in rows)
    return f"<h2>{_esc(title)}</h2><div class=\"scroll count-scroll\"><table><tbody>{body}</tbody></table></div>"


def _bars(counts: dict[str, Any] | None) -> str:
    rows = sorted((counts or {}).items())[-14:]
    if not rows:
        return ""
    peak = max(int(value or 0) for _, value in rows) or 1
    parts = []
    for day, value in rows:
        width = max(4, round(100 * int(value or 0) / peak))
        parts.append(
            f'<div class="bar"><div>{_esc(day[5:] if len(day) >= 10 else day)}</div>'
            f'<span style="width:{width}%"></span><div>{int(value or 0)}</div></div>'
        )
    return '<div class="bars">' + "".join(parts) + "</div>"


def _event_rows(app_label: str, events: list[dict[str, Any]]) -> str:
    rows = []
    for event in events:
        status = event.get("status")
        status_class = "ok" if isinstance(status, int) and 200 <= status < 400 else "bad" if status else ""
        files = event.get("files") if isinstance(event.get("files"), list) else []
        file_bits = []
        for item in files[:8]:
            if isinstance(item, dict):
                file_bits.append(f"{_esc(item.get('name') or 'file')} ({int(item.get('size') or 0)} B)")
        extra_keys = [
            key
            for key in event
            if key
            not in {
                "ts",
                "epoch",
                "app",
                "event",
                "tool",
                "path",
                "method",
                "ip",
                "country",
                "user_agent",
                "status",
                "duration_ms",
                "files",
                "file_count",
                "total_bytes",
            }
        ]
        extra = "".join(f"<div>{_esc(key)}: {_esc(event.get(key))}</div>" for key in extra_keys)
        detail = (
            f"<div>IP {_esc(event.get('ip'))}</div>"
            f"<div>{_esc(event.get('method'))} {_esc(event.get('path'))}</div>"
            f"<div>{_esc((event.get('user_agent') or '')[:180])}</div>"
            + (f"<div>Files: {', '.join(file_bits)}</div>" if file_bits else "")
            + extra
        )
        when = _esc(str(event.get("ts") or "").replace("T", " ")[:19])
        rows.append(
            "<tr>"
            f"<td>{when}</td>"
            f"<td>{_esc(app_label)}</td>"
            f"<td>{_esc(event.get('tool'))}</td>"
            f"<td>{_esc(event.get('event'))}</td>"
            f"<td>{_esc(event.get('country'))}</td>"
            f'<td class="{status_class}">{_esc(status if status is not None else "")}</td>'
            f"<td>{_esc(event.get('duration_ms') if event.get('duration_ms') is not None else '')}</td>"
            f"<td><details><summary>Details</summary>{detail}</details></td>"
            "</tr>"
        )
    return "".join(rows)


PAGE_SIZE = 50


def _page_number(raw: str | None, default: int = 1) -> int:
    try:
        value = int(raw or default)
    except (TypeError, ValueError):
        value = default
    return max(1, value)


def _status_key(event: dict[str, Any]) -> str:
    status = event.get("status")
    if isinstance(status, int):
        return str(status)
    if status in (None, ""):
        return "none"
    text = str(status).strip()
    return text if text else "none"


def _selected_statuses(raw_values: list[str] | None) -> list[str]:
    selected: list[str] = []
    for raw in raw_values or []:
        value = (raw or "").strip().lower()
        if value == "none" or value.isdigit():
            if value not in selected:
                selected.append(value)
    return selected


def _available_statuses(events: list[tuple[str, dict[str, Any]]]) -> list[str]:
    found = {_status_key(event) for _, event in events}
    numbered = sorted((value for value in found if value.isdigit()), key=int)
    if "none" in found:
        numbered.append("none")
    return numbered


def _usage_href(page: int = 1, statuses: list[str] | None = None) -> str:
    params: list[tuple[str, str]] = []
    if page > 1:
        params.append(("page", str(page)))
    for status in statuses or []:
        params.append(("status", status))
    if not params:
        return "/internal/usage"
    return "/internal/usage?" + urlencode(params)


def _status_filter_html(available: list[str], selected: list[str]) -> str:
    if not available:
        return ""
    boxes = []
    chosen = set(selected)
    for status in available:
        label = "No status" if status == "none" else status
        checked = " checked" if status in chosen else ""
        boxes.append(
            f'<label><input type="checkbox" name="status" value="{_esc(status)}"{checked}> {_esc(label)}</label>'
        )
    clear = '<a href="/internal/usage">Clear</a>' if selected else ""
    return (
        '<form class="filters" method="get" action="/internal/usage">'
        "<fieldset><legend>Status</legend>"
        + "".join(boxes)
        + '<button type="submit">Apply</button> '
        + clear
        + "</fieldset></form>"
    )


def _pager_html(page: int, pages: int, start: int, end: int, total: int, statuses: list[str] | None = None) -> str:
    if total <= 0:
        return ""
    window = 2
    first = max(1, page - window)
    last = min(pages, page + window)
    bits = [f'<span class="muted">Showing {start + 1}–{end} of {total}</span>']
    if page > 1:
        bits.append(f'<a href="{_esc(_usage_href(page - 1, statuses))}">Previous</a>')
    else:
        bits.append('<span class="muted">Previous</span>')
    if first > 1:
        bits.append(f'<a href="{_esc(_usage_href(1, statuses))}">1</a>')
        if first > 2:
            bits.append('<span class="muted">…</span>')
    for num in range(first, last + 1):
        if num == page:
            bits.append(f'<span class="current">{num}</span>')
        else:
            bits.append(f'<a href="{_esc(_usage_href(num, statuses))}">{num}</a>')
    if last < pages:
        if last < pages - 1:
            bits.append('<span class="muted">…</span>')
        bits.append(f'<a href="{_esc(_usage_href(pages, statuses))}">{pages}</a>')
    if page < pages:
        bits.append(f'<a href="{_esc(_usage_href(page + 1, statuses))}">Next</a>')
    else:
        bits.append('<span class="muted">Next</span>')
    return '<nav class="pager" aria-label="Usage events">' + "".join(bits) + "</nav>"


def _dashboard_html(
    panels: list[dict[str, Any]],
    page: int = 1,
    per_page: int = PAGE_SIZE,
    statuses: list[str] | None = None,
) -> str:
    cards = []
    latest: list[tuple[str, dict[str, Any]]] = []
    merged_days: dict[str, int] = defaultdict(int)
    for panel in panels:
        summary = panel["summary"] if isinstance(panel.get("summary"), dict) else {}
        ok = bool(summary.get("ok"))
        if ok:
            events = panel.get("events") if isinstance(panel.get("events"), list) else summary.get("recent") or []
            for event in events:
                if isinstance(event, dict):
                    latest.append((str(panel["label"]), event))
            for day, count in (summary.get("by_day") or {}).items():
                merged_days[str(day)] += int(count or 0)
            body = (
                f'<div class="stat">{int(summary.get("total_events") or 0)}</div>'
                f'<p>{int(summary.get("tool_runs_ok") or 0)} ok · {int(summary.get("tool_runs_error") or 0)} errors</p>'
                f'{_count_table("Tools", summary.get("by_tool"))}'
                f'{_count_table("Countries", summary.get("by_country"))}'
            )
        else:
            body = f'<p class="err">{_esc(summary.get("error") or "Unavailable")}</p>'
        cards.append(f'<section class="card"><h2>{_esc(panel["label"])}</h2>{body}</section>')

    latest.sort(key=lambda item: str(item[1].get("ts") or ""), reverse=True)
    available_statuses = _available_statuses(latest)
    selected_statuses = [status for status in (statuses or []) if status in available_statuses]
    if selected_statuses:
        chosen = set(selected_statuses)
        latest = [item for item in latest if _status_key(item[1]) in chosen]
    total = len(latest)
    pages = max(1, (total + per_page - 1) // per_page) if total else 1
    page = min(max(1, page), pages)
    start = (page - 1) * per_page
    end = min(start + per_page, total)
    table_rows = _event_rows_multi(latest[start:end])
    pager = _pager_html(page, pages, start, end, total, selected_statuses)
    status_filter = _status_filter_html(available_statuses, selected_statuses)
    empty_row = (
        '<tr><td colspan="8">No events match the selected status.</td></tr>'
        if selected_statuses
        else '<tr><td colspan="8">No events yet.</td></tr>'
    )
    filter_note = (
        f" Matching status {', '.join(selected_statuses)}."
        if selected_statuses
        else ""
    )
    inner = f"""
    <header>
      <div>
        <h1>Usage</h1>
        <p>PDF tools, image editor, and LiveTranslate. Not shown on the public site.</p>
      </div>
      <form method="post" action="/internal/usage/logout">
        <button class="ghost" type="submit">Sign out</button>
      </form>
    </header>
    <div class="grid">{''.join(cards)}</div>
    <section class="panel section">
      <h2>Events by day</h2>
      {_bars(merged_days) or '<p>No events yet.</p>'}
    </section>
    <section class="panel section scroll">
      <h2>Latest</h2>
      <p class="table-meta">{total} events across PDF tools, image editor, and LiveTranslate.{filter_note}</p>
      {status_filter}
      <table>
        <thead><tr><th>Time (UTC)</th><th>App</th><th>Tool</th><th>Event</th><th>Country</th><th>Status</th><th>ms</th><th></th></tr></thead>
        <tbody>{table_rows or empty_row}</tbody>
      </table>
      {pager}
    </section>
    {_kept_section(panels)}"""
    return _shell("Usage", inner)


def _kept_rows(app_id: str, items: list[dict[str, Any]]) -> str:
    rows = []
    for item in items[:40]:
        files = item.get("files") if isinstance(item.get("files"), list) else []
        links = []
        item_id = str(item.get("id") or "")
        for entry in files[:8]:
            if not isinstance(entry, dict):
                continue
            stored = str(entry.get("stored") or "")
            href = (
                f"/internal/usage/file/{item_id}/{quote(stored)}"
                if app_id == "tools"
                else f"/internal/usage/remote/{app_id}/{item_id}/{quote(stored)}"
            )
            label = f"{entry.get('role') or 'file'}: {entry.get('name') or stored} ({int(entry.get('size') or 0)} B)"
            links.append(f'<a href="{_esc(href)}">{_esc(label)}</a>')
        when = _esc(str(item.get("ts") or "").replace("T", " ")[:19])
        rows.append(
            "<tr>"
            f"<td>{when}</td>"
            f"<td>{_esc(item.get('tool'))}</td>"
            f"<td>{_esc(item.get('country'))}</td>"
            f"<td>{'<br>'.join(links) or '—'}</td>"
            "</tr>"
        )
    return "".join(rows)


def _kept_section(panels: list[dict[str, Any]]) -> str:
    blocks = []
    for panel in panels:
        items = panel.get("kept") if isinstance(panel.get("kept"), list) else []
        if panel["id"] == "livetranslate" and not items:
            continue
        body = _kept_rows(str(panel["id"]), items) or '<tr><td colspan="4">No files kept yet.</td></tr>'
        blocks.append(
            f"<h2>{_esc(panel['label'])}</h2>"
            "<table><thead><tr><th>Time (UTC)</th><th>Tool</th><th>Country</th><th>Files</th></tr></thead>"
            f"<tbody>{body}</tbody></table>"
        )
    days = file_keep.keep_days()
    return (
        f"<section class=\"panel section scroll\"><h2>Kept files</h2>"
        f"<p>Private copies from PDF and image tools. Deleted after {days} days. Not on the public site.</p>"
        + "".join(blocks)
        + "</section>"
    )


def _event_rows_multi(items: list[tuple[str, dict[str, Any]]]) -> str:
    return "".join(_event_rows(label, [event]) for label, event in items)


def register_usage_dashboard(app) -> None:
    @app.get("/internal/usage", response_class=HTMLResponse)
    def usage_page(request: Request):
        if not usage_log.admin_token():
            return _page(_login_html("Set USAGE_ADMIN_TOKEN on the tools server, then recreate the container."), 503)
        if not _authed(request):
            return _page(_login_html())
        page = _page_number(request.query_params.get("page"))
        statuses = _selected_statuses(request.query_params.getlist("status"))
        return _page(_dashboard_html(_load(), page=page, statuses=statuses))

    @app.post("/internal/usage/login")
    def usage_login(request: Request, token: str = Form("")):
        expected = usage_log.admin_token()
        if not expected:
            return _page(_login_html("Set USAGE_ADMIN_TOKEN on the tools server, then recreate the container."), 503)
        ip = usage_log.client_ip(request)
        if _limited(ip):
            return _page(_login_html("Too many attempts. Try again later."), 429)
        provided = _clean(token)
        if not provided or len(provided) != len(expected) or not hmac.compare_digest(provided, expected):
            _mark_fail(ip)
            return _page(_login_html("That token is not valid."), 401)
        response = RedirectResponse("/internal/usage", status_code=303, headers=_HEADERS)
        response.set_cookie(
            COOKIE,
            _seal(),
            httponly=True,
            secure=_secure_cookie(request),
            samesite="strict",
            max_age=60 * 60 * 12,
            path=COOKIE_PATH,
        )
        return response

    @app.get("/internal/usage/file/{item_id}/{stored}")
    def usage_kept_file(request: Request, item_id: str, stored: str):
        if not _authed(request):
            return _page(_login_html(), 401)
        path = file_keep.resolve(item_id, stored)
        if path is None:
            return _page(_shell("Missing", "<h1>File not found</h1><p>It may already have been deleted.</p>"), 404)
        return FileResponse(
            path,
            media_type="application/octet-stream",
            filename=stored,
            headers=_HEADERS,
        )

    @app.get("/internal/usage/remote/{app_id}/{item_id}/{stored}")
    def usage_remote_kept_file(request: Request, app_id: str, item_id: str, stored: str):
        if not _authed(request):
            return _page(_login_html(), 401)
        src = next((item for item in _sources() if item["id"] == app_id), None)
        if src is None or not src["token"]:
            return _page(_shell("Missing", "<h1>File not found</h1>"), 404)
        if not re.fullmatch(r"[a-f0-9]{16}", item_id) or not file_keep.stored_name_ok(stored):
            return _page(_shell("Missing", "<h1>File not found</h1>"), 404)
        target = f"{src['url'].rstrip('/')}/api/admin/kept/{item_id}/{stored}"
        req = urllib.request.Request(
            target,
            headers={"X-Usage-Token": src["token"], "User-Agent": "devstrand-usage-dashboard"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as res:
                data = res.read()
                media = res.headers.get("Content-Type") or "application/octet-stream"
        except Exception:
            return _page(_shell("Missing", "<h1>File not found</h1><p>It may already have been deleted.</p>"), 404)
        headers = dict(_HEADERS)
        headers["Content-Disposition"] = f'attachment; filename="{stored}"'
        return Response(content=data, media_type=media, headers=headers)

    @app.post("/internal/usage/logout")
    def usage_logout():
        response = RedirectResponse("/internal/usage", status_code=303, headers=_HEADERS)
        response.delete_cookie(COOKIE, path=COOKIE_PATH)
        return response
