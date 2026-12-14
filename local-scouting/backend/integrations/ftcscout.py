"""Descubrimiento read-only de eventos FTCScout de la temporada BIOBUZZ 2026.

Fuente: páginas públicas de https://ftcscout.mmathijs.nl/ (beta de FTCScout
que publica la temporada 2026 = BIOBUZZ 2026-2027, ver config/biobuzz_rules.yaml).
La portada renderiza un bloque "Today's Events" con fecha y enlaces a eventos;
cada página de evento incrusta el JSON de GraphQL (eventByCode) con fechas ISO
exactas (start/end), livestreamsByDay y liveStreamURL. Como respaldo se leen
los enlaces renderizados .livestream-row con su etiqueta de día.

Garantías de diseño:
- Solo HTTP GET; no se usan claves API, no se escriben datos remotos y no se
  descargan videos.
- Un enlace publicado NO implica emisión en vivo: ``is_live`` siempre es null
  (desconocido, política unknown_is_null de AGENTS.md). Los estados distinguen
  "stream publicado para hoy" de "stream publicado para otro día".
- Timeout, 429 y errores de red devuelven un resultado estructurado con
  ok=False y error.code; nunca lanzan una excepción que rompa la app.
- Los logs registran únicamente URL, código de error y conteos; jamás claves
  ni cabeceras de autenticación.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
from urllib.parse import urljoin

import httpx

logger = logging.getLogger("taman_keet.ftcscout")

BASE = "https://ftcscout.mmathijs.nl/"
BIOBUZZ_SEASON = 2026  # temporada 2026-2027, game BIOBUZZ (config/biobuzz_rules.yaml)
USER_AGENT = "TamanKeetAIScout/0.1 (read-only event discovery)"

REQUEST_TIMEOUT_SECONDS = 8.0
MAX_EVENT_PAGES = 50          # tope de páginas de evento por consulta (cortesía)
SCAN_BUDGET_SECONDS = 40.0    # presupuesto total de la consulta; si se excede, truncated=True
POLITENESS_DELAY_SECONDS = 0.1
CACHE_TTL_SECONDS = 120.0     # ambos endpoints comparten este caché

_MONTHS: dict[str, int] = {}
for _i, _name in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], 1
):
    _MONTHS[_name.lower()] = _i
    _MONTHS[_name[:3].lower()] = _i

_HEAD_RE = re.compile(r"Today's Events\s*</h2>\s*<p>\s*([^<]+?)\s*</p>", re.I)
_ITEM_RE = re.compile(
    r'<a\s+href="(/events/(\d{4})/([A-Za-z0-9]+)/matches)"[^>]*>\s*<span>(.*?)</span>'
    r"(?:\s*<em[^>]*>(.*?)</em>)?",
    re.S,
)
_FETCHED_RE = re.compile(r"<script[^>]*data-sveltekit-fetched[^>]*>(.*?)</script>", re.S)
_ROW_RE = re.compile(r'<div class="livestream-row[^"]*"[^>]*>(.*?)</div>', re.S)
_ROW_LINK_RE = re.compile(r'href="(https?://[^"]+)"')
_ROW_DAY_RE = re.compile(r'livestream-day[^"]*"[^>]*>\s*\[([^\]]+)\]')
_RANGE_CROSS_RE = re.compile(
    r"([A-Za-z]{3,9})\.?\s+(\d{1,2})\s*[–—-]\s*([A-Za-z]{3,9})\.?\s+(\d{1,2})\s*,\s*(\d{4})")
_RANGE_SAME_RE = re.compile(r"([A-Za-z]{3,9})\.?\s+(\d{1,2})\s*[–—-]\s*(\d{1,2})\s*,\s*(\d{4})")
_SINGLE_DATE_RE = re.compile(r"([A-Za-z]{3,9})\.?\s+(\d{1,2})\s*,\s*(\d{4})")


class _ScanError(Exception):
    """Error controlado de consulta; se convierte en error estructurado."""

    def __init__(self, code: str, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = retry_after


def _make_client() -> httpx.Client:
    # Sin autenticación: la fuente es pública. No se leen claves de settings/env.
    return httpx.Client(
        timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=5.0),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    )


def _clean_text(fragment: str) -> str:
    fragment = re.sub(r"<!--.*?-->", "", fragment, flags=re.S)
    fragment = re.sub(r"<[^>]+>", "", fragment)
    return re.sub(r"\s+", " ", unescape(fragment)).strip()


def _month(value: str) -> int | None:
    return _MONTHS.get(value.lower().rstrip("."))


def _safe_date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _parse_date_range(text: str) -> tuple[date, date] | None:
    """Parsea 'November 21, 2026', 'November 20 – 21, 2026' o rangos cross-month."""
    m = _RANGE_CROSS_RE.search(text)
    if m:
        m1, d1, m2, d2, y = m.groups()
        start = _safe_date(int(y), _month(m1) or 0, int(d1))
        end = _safe_date(int(y), _month(m2) or 0, int(d2))
        if start and end:
            return start, end
    m = _RANGE_SAME_RE.search(text)
    if m:
        mon, d1, d2, y = m.groups()
        start = _safe_date(int(y), _month(mon) or 0, int(d1))
        end = _safe_date(int(y), _month(mon) or 0, int(d2))
        if start and end:
            return start, end
    m = _SINGLE_DATE_RE.search(text)
    if m:
        mon, d, y = m.groups()
        single = _safe_date(int(y), _month(mon) or 0, int(d))
        if single:
            return single, single
    return None


def _parse_todays_events(html: str) -> tuple[date | None, list[dict]]:
    """Extrae fecha de portada y candidatos del bloque Today's Events."""
    head = _HEAD_RE.search(html)
    if not head:
        return None, []
    header_date = None
    rng = _parse_date_range(head.group(1))
    if rng:
        header_date = rng[0]
    end = html.find("</ul>", head.end())
    block = html[head.end():end if end != -1 else len(html)]
    candidates = []
    seen = set()
    for href, season, code, name, loc in _ITEM_RE.findall(block):
        if code in seen:
            continue
        seen.add(code)
        candidates.append({
            "href": href,
            "season": int(season),
            "code": code,
            "name": _clean_text(name),
            "location": _clean_text(loc) or None,
        })
    return header_date, candidates


def _extract_event_json(html: str) -> dict | None:
    """Busca eventByCode en los scripts data-sveltekit-fetched (JSON embebido)."""
    for m in _FETCHED_RE.finditer(html):
        try:
            outer = json.loads(m.group(1))
            body = outer.get("body") if isinstance(outer, dict) else None
            if isinstance(body, str):
                body = json.loads(body)
            if not isinstance(body, dict):
                continue
            event = (body.get("data") or {}).get("eventByCode")
            if isinstance(event, dict):
                return event
        except (ValueError, TypeError, AttributeError):
            continue
    return None


def _parse_livestream_rows(html: str) -> list[dict]:
    """Respaldo: enlaces renderizados .livestream-row con día '[Nov 20, 2026]'."""
    streams = []
    for row in _ROW_RE.findall(html):
        day_match = _ROW_DAY_RE.search(row)
        day_iso = None
        if day_match:
            rng = _parse_date_range(day_match.group(1))
            if rng:
                day_iso = rng[0].isoformat()
        for url in _ROW_LINK_RE.findall(row):
            streams.append({"url": unescape(url), "day": day_iso})
    return streams


def _iso_date(value) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _valid_url(value) -> bool:
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def _location_str(location) -> str | None:
    if not isinstance(location, dict):
        return None
    parts = [location.get(k) for k in ("venue", "city", "state", "country")]
    text = ", ".join(p for p in parts if isinstance(p, str) and p)
    return text or None


def _streams_from_event(event: dict, target: date) -> list[dict]:
    """Normaliza livestreamsByDay + liveStreamURL; marca si el día es el consultado."""
    target_iso = target.isoformat()
    streams: list[dict] = []
    seen: set[tuple] = set()

    def add(url, day):
        if not _valid_url(url) or (url, day) in seen:
            return
        seen.add((url, day))
        streams.append({"url": url, "day": day, "listed_for_today": day == target_iso})

    for entry in event.get("livestreamsByDay") or []:
        if not isinstance(entry, dict):
            continue
        day = entry.get("day") if isinstance(entry.get("day"), str) else None
        add(entry.get("liveStreamURL"), day)
        for webcast in entry.get("webcasts") or []:
            if isinstance(webcast, str):
                add(webcast, day)
            elif isinstance(webcast, dict):
                add(webcast.get("url") or webcast.get("liveStreamURL"), day)
    # URL a nivel de evento: si no aparece en livestreamsByDay, su día es desconocido.
    add(event.get("liveStreamURL"), None)
    return streams


def _classify_stream_status(streams: list[dict]) -> str:
    if any(s["listed_for_today"] for s in streams):
        return "stream_listed_for_today"
    if any(s["day"] for s in streams):
        return "stream_listed_other_day"
    if streams:
        return "stream_listed_day_unknown"
    return "no_stream_listed"


def _retry_after_seconds(resp: httpx.Response) -> int | None:
    raw = resp.headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0, int(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
        return max(0, int((when - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError):
        return None


def _get(client: httpx.Client, url: str) -> httpx.Response:
    try:
        resp = client.get(url)
    except httpx.TimeoutException as exc:
        logger.warning("ftcscout timeout url=%s", url)
        raise _ScanError("timeout", "FTCScout request timed out") from exc
    except httpx.TransportError as exc:
        logger.warning("ftcscout transport error url=%s type=%s", url, type(exc).__name__)
        raise _ScanError("unavailable", "FTCScout connection failed") from exc
    if resp.status_code == 429:
        retry = _retry_after_seconds(resp)
        logger.warning("ftcscout rate limited url=%s retry_after=%s", url, retry)
        raise _ScanError("rate_limited", "FTCScout responded 429 (rate limited)", retry_after=retry)
    if resp.status_code >= 400:
        logger.warning("ftcscout http error url=%s status=%d", url, resp.status_code)
        raise _ScanError("http_error", f"FTCScout responded {resp.status_code}")
    return resp


def _fail(report: dict, exc: _ScanError) -> None:
    report["ok"] = False
    report["error"] = {"code": exc.code, "message": exc.message, "retry_after": exc.retry_after}


def _error_entry(cand: dict, page_url: str, target: date, exc: _ScanError) -> dict:
    return {
        "source": "FTCScout", "event": cand["name"], "event_code": cand["code"],
        "season": cand["season"], "date": target.isoformat(), "event_url": page_url,
        "event_start": None, "event_end": None, "date_verified": False,
        "location": cand.get("location"), "event_type": None, "event_ongoing": None,
        "livestream_url": None, "livestreams": [], "status": "event_page_error",
        "is_live": None, "checked_at": datetime.now(timezone.utc).isoformat(),
        "error": {"code": exc.code, "message": exc.message},
    }


def _build_entry(cand: dict, page_url: str, text: str, target: date) -> dict | None:
    """Construye la entrada del evento; None si las fechas excluyen el día consultado."""
    event = _extract_event_json(text)
    name = cand["name"]
    location = cand.get("location")
    start = end = None
    date_verified = False
    ongoing = None
    event_type = None
    if event:
        name = event.get("name") or name
        start, end = _iso_date(event.get("start")), _iso_date(event.get("end"))
        if start and end:
            date_verified = True
            if not start <= target <= end:
                return None
        elif (start and target < start) or (end and target > end):
            return None
        location = _location_str(event.get("location")) or location
        ongoing = event.get("ongoing") if isinstance(event.get("ongoing"), bool) else None
        event_type = event.get("type") if isinstance(event.get("type"), str) else None
        streams = _streams_from_event(event, target)
    else:
        rng = _parse_date_range(text)
        if rng:
            start, end = rng
            date_verified = True
            if not start <= target <= end:
                return None
        streams = [
            {"url": s["url"], "day": s["day"], "listed_for_today": s["day"] == target.isoformat()}
            for s in _parse_livestream_rows(text)
        ]
    status = _classify_stream_status(streams)
    return {
        "source": "FTCScout",
        "event": name,
        "event_code": cand["code"],
        "season": cand["season"],
        "date": target.isoformat(),
        "event_url": page_url,
        "event_start": start.isoformat() if start else None,
        "event_end": end.isoformat() if end else None,
        "date_verified": date_verified,
        "location": location,
        "event_type": event_type,
        "event_ongoing": ongoing,  # bandera del EVENTO en FTCScout, no del stream
        "livestream_url": next((s["url"] for s in streams if s["listed_for_today"]), None),
        "livestreams": streams,
        "status": status,
        "is_live": None,  # desconocido: no se verifica emisión ni se descarga video
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "error": None,
    }


def scan_date(target: date, *, client: httpx.Client | None = None) -> dict:
    """Consulta read-only los eventos BIOBUZZ de ``target``. Nunca lanza por errores de red."""
    started = time.monotonic()
    report = {
        "ok": True, "source": "FTCScout", "source_base": BASE,
        "date": target.isoformat(), "checked_at": datetime.now(timezone.utc).isoformat(),
        "events": [], "events_total": 0, "events_scanned": 0,
        "skipped_not_today": 0, "skipped_other_season": 0,
        "truncated": False, "warnings": [], "error": None,
    }
    own_client = client is None
    if own_client:
        client = _make_client()
    try:
        try:
            home = _get(client, BASE)
        except _ScanError as exc:
            _fail(report, exc)
            return report
        header_date, candidates = _parse_todays_events(home.text)
        if header_date is None and not candidates:
            _fail(report, _ScanError("source_changed", "FTCScout home page has no Today's Events block"))
            return report
        if header_date is not None and header_date != target:
            report["warnings"].append(
                f"home page date {header_date.isoformat()} != requested {target.isoformat()}")
        report["events_total"] = len(candidates)
        consecutive_failures = 0
        for cand in candidates:
            if (report["events_scanned"] >= MAX_EVENT_PAGES
                    or time.monotonic() - started > SCAN_BUDGET_SECONDS):
                report["truncated"] = True
                break
            if cand["season"] != BIOBUZZ_SEASON:
                report["skipped_other_season"] += 1
                continue
            page_url = urljoin(BASE, f"/events/{cand['season']}/{cand['code']}/matches")
            report["events_scanned"] += 1
            try:
                page = _get(client, page_url)
            except _ScanError as exc:
                if exc.code == "rate_limited":
                    report["truncated"] = True
                    _fail(report, exc)
                    break
                consecutive_failures += 1
                report["events"].append(_error_entry(cand, page_url, target, exc))
                if consecutive_failures >= 4:
                    report["truncated"] = True
                    _fail(report, _ScanError("unavailable", "too many consecutive FTCScout page failures"))
                    break
                continue
            consecutive_failures = 0
            entry = _build_entry(cand, page_url, page.text, target)
            if entry is None:
                report["skipped_not_today"] += 1
            else:
                report["events"].append(entry)
            if POLITENESS_DELAY_SECONDS > 0:
                time.sleep(POLITENESS_DELAY_SECONDS)
    except Exception as exc:  # garantía: ninguna excepción interna rompe la app
        logger.warning("ftcscout internal error type=%s", type(exc).__name__)
        _fail(report, _ScanError("internal", type(exc).__name__))
    finally:
        if own_client:
            client.close()
    logger.info(
        "ftcscout scan date=%s ok=%s events=%d/%d truncated=%s error=%s",
        report["date"], report["ok"], len(report["events"]), report["events_total"],
        report["truncated"], (report["error"] or {}).get("code"),
    )
    return report


_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, dict]] = {}


def _clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def get_today_report(target: date | None = None, *, force: bool = False) -> dict:
    """Reporte del día (UTC por defecto) con caché compartido y single-flight."""
    target = target or datetime.now(timezone.utc).date()
    key = target.isoformat()
    with _cache_lock:
        hit = _cache.get(key)
        if not force and hit and hit[0] > time.monotonic():
            return hit[1]
        report = scan_date(target)
        ttl = CACHE_TTL_SECONDS
        error = report.get("error") or {}
        if error.get("code") == "rate_limited" and error.get("retry_after"):
            ttl = max(ttl, float(error["retry_after"]))
        _cache[key] = (time.monotonic() + ttl, report)
        return report


def live_report(target: date | None = None) -> dict:
    """Vista de streams para /api/ftcscout/live. Nunca afirma emisión en vivo."""
    report = get_today_report(target)
    streams = []
    with_stream_today = 0
    for event in report["events"]:
        for stream in event.get("livestreams") or []:
            streams.append({
                "event": event["event"], "event_code": event["event_code"],
                "event_url": event["event_url"], "url": stream["url"], "day": stream["day"],
                "listed_for_today": stream["listed_for_today"], "status": event["status"],
                "is_live": None, "checked_at": event["checked_at"],
            })
        if event.get("livestream_url"):
            with_stream_today += 1
    streams.sort(key=lambda s: (not s["listed_for_today"], s["event"] or ""))
    return {
        "ok": report["ok"], "source": "FTCScout", "date": report["date"],
        "checked_at": report["checked_at"], "live_verified": False,
        "note": ("Enlaces publicados por FTCScout; no se verifica emisión en vivo ni se "
                 "descarga video. is_live=null significa desconocido."),
        "streams": streams,
        "events_today": len(report["events"]),
        "events_with_stream_today": with_stream_today,
        "truncated": report["truncated"], "error": report["error"],
    }


def discover_todays_events(now: datetime | None = None) -> list[dict]:
    """Compatibilidad con la API anterior: devuelve solo la lista de eventos."""
    target = (now or datetime.now(timezone.utc)).date()
    return get_today_report(target)["events"]
