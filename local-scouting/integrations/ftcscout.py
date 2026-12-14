import re
from datetime import datetime, timezone
from urllib.parse import urljoin
import httpx

BASE = "https://ftcscout.mmathijs.nl/"

def discover_todays_events(now: datetime | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    date_label = now.strftime("%B %-d, %Y") if not __import__("sys").platform.startswith("win") else now.strftime("%B %#d, %Y")
    client = httpx.Client(timeout=15, follow_redirects=True, headers={"User-Agent": "TamanKeetAIScout/0.1"})
    html = client.get(BASE).text
    links = re.findall(r'href="([^"]*?/events/2026/[^"]+)"[^>]*>([^<]+)', html)
    events = []
    seen = set()
    for href, title in links:
        url = urljoin(BASE, href)
        if url in seen: continue
        seen.add(url)
        page = client.get(url).text
        if date_label.lower() not in page.lower() and now.strftime("%B").lower() not in page.lower(): continue
        streams = re.findall(r'href="(https?://[^"]+)"', page)
        stream = next((x for x in streams if any(token in x.lower() for token in ("live", "stream", "youtube", "twitch"))), None)
        events.append({"source": "FTCScout", "event": re.sub(r"\s+", " ", title).strip(), "event_url": url, "date": now.date().isoformat(), "livestream_url": stream, "status": "stream_link_found" if stream else "event_found_no_stream", "checked_at": now.isoformat()})
    return events
