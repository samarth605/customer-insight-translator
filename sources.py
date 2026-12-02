"""Public feedback collectors for VoiceBrief."""
import html
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from urllib.parse import urlsplit

import requests
from quality import filter_feedback

TIMEOUT = 8
UA = {"User-Agent": "ConsumerInsightTranslator/1.0 (student project)"}
ALL_SOURCES = ["YouTube", "App Store", "Hacker News"]
COMPANY_SUFFIX = re.compile(r"[\s,.]+(?:inc(?:orporated)?|corp(?:oration)?|llc|ltd|limited|plc)\.?$", re.I)
APP_STORE_PATH = re.compile(r"/(?:([a-z]{2})/)?app/(?:[^/]+/)?id([0-9]+)/?", re.I)


def _brand_name(company):
    company = company.strip()
    return COMPANY_SUFFIX.sub("", company).strip() or company


def _words(text):
    return " ".join(re.findall(r"[^\W_]+", (text or "").casefold()))


def _mentions(text, brand_words):
    return bool(brand_words) and f" {brand_words} " in f" {_words(text)} "


def app_store_target(url):
    """Return the storefront and app ID in an HTTPS App Store listing link."""
    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc.lower() != "apps.apple.com":
        return None
    match = APP_STORE_PATH.fullmatch(parsed.path)
    if match:
        country, app_id = match.groups()
        return (country or "us").lower(), app_id
    return None


def _clean(t: str) -> str:
    t = re.sub(r"<[^>]+>", " ", t or "")
    return re.sub(r"\s+", " ", html.unescape(t)).strip()


def _parse(ts):
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _fresh(date, cutoff):
    """Keep an item if there's no cutoff, or it has a date on/after the cutoff."""
    return cutoff is None or (date is not None and date >= cutoff)


def fetch_youtube(company, key, cutoff=None, max_videos=5, per_video=40):
    if not key:
        raise RuntimeError("no YOUTUBE_API_KEY set")
    query = _brand_name(company)
    brand_words = _words(query)
    base = "https://www.googleapis.com/youtube/v3"
    r = requests.get(f"{base}/search", timeout=TIMEOUT, params={
        "part": "snippet", "q": f"{query} review", "type": "video",
        "maxResults": max_videos, "relevanceLanguage": "en", "key": key,
        **({"publishedAfter": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")} if cutoff else {})})
    r.raise_for_status()
    items = []
    for v in r.json().get("items", []):
        vid = v["id"]["videoId"]
        title_matches = _mentions(_clean(v.get("snippet", {}).get("title")), brand_words)
        cr = requests.get(f"{base}/commentThreads", timeout=TIMEOUT, params={
            "part": "snippet", "videoId": vid, "maxResults": per_video,
            "order": "relevance", "textFormat": "plainText", "key": key})
        if cr.status_code != 200:  # comments disabled on that video
            continue
        for c in cr.json().get("items", []):
            top = c["snippet"]["topLevelComment"]
            text = _clean(top["snippet"]["textDisplay"])
            date = _parse(top["snippet"].get("publishedAt", ""))
            if len(text) >= 40 and _fresh(date, cutoff) and (title_matches or _mentions(text, brand_words)):
                items.append({"source": "YouTube", "text": text, "date": date.strftime("%Y-%m-%d") if date else "",
                              "url": f"https://www.youtube.com/watch?v={vid}&lc={top['id']}"})
    return items


def _find_store_apps(company, country):
    query = _brand_name(company)
    brand_words = _words(query)
    response = requests.get("https://itunes.apple.com/search", timeout=TIMEOUT, headers=UA,
                            params={"term": query, "entity": "software", "limit": 10, "country": country})
    response.raise_for_status()
    apps = [app for app in response.json().get("results", []) if app.get("trackId")]
    exact = [app for app in apps if _words(app.get("trackName")) == brand_words]
    if exact:
        return exact[:1]
    return [app for app in apps if _mentions(app.get("trackName"), brand_words)
            or _mentions(app.get("sellerName"), brand_words)][:2]


def _store_value(entry, name):
    field = entry.get(name)
    value = field.get("label") if isinstance(field, dict) else None
    return value if isinstance(value, str) else ""


def _store_review_page(url):
    try:
        response = requests.get(url, timeout=TIMEOUT, headers=UA)
        response.raise_for_status()
        payload = response.json()
        feed = payload.get("feed") if isinstance(payload, dict) else None
        if not isinstance(feed, dict):
            return [], False
        entries = feed.get("entry", [])
    except (requests.RequestException, ValueError):
        return [], False
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list):
        return [], False
    written = [entry for entry in entries if isinstance(entry, dict)
               and _store_value(entry, "im:rating") and _clean(_store_value(entry, "content"))]
    return written, True


def fetch_appstore(company, cutoff=None, country="us", *, app_url=None):
    """Return written reviews and a collection note for an empty or partial source."""
    if app_url:
        target = app_store_target(app_url)
        if not target:
            return [], "App Store: enter a valid apps.apple.com app link."
        country, app_id = target
        apps = [{"trackId": app_id}]
    else:
        apps = _find_store_apps(company, country)
    if not apps:
        return [], "App Store: no matching app found. Paste its App Store link to select it directly."

    items = []
    pages_read = pages_failed = written = dated = 0
    base = f"https://itunes.apple.com/{country}/rss/customerreviews"
    with ThreadPoolExecutor(max_workers=4) as pool:
        for app in apps:
            app_id = app["trackId"]
            page_urls = [f"{base}/page={page}/id={app_id}/sortby=mostrecent/json" for page in range(1, 11)]
            pages = list(pool.map(_store_review_page, page_urls[:4]))
            # An empty page can precede populated pages in Apple's legacy feed.
            if any(ok for _, ok in pages) and not any(entries for entries, _ in pages):
                pages.extend(pool.map(_store_review_page, page_urls[4:]))
                if not any(entries for entries, _ in pages):
                    pages.append(_store_review_page(f"{base}/id={app_id}/sortBy=mostRecent/json"))
            pages_read += sum(ok for _, ok in pages)
            pages_failed += sum(not ok for _, ok in pages)
            seen = set()
            for entry in (entry for entries, _ in pages for entry in entries):
                title = _clean(_store_value(entry, "title"))
                body = _clean(_store_value(entry, "content"))
                stamp = _store_value(entry, "updated")
                review_id = _store_value(entry, "id") or (title, body, stamp)
                if review_id in seen:
                    continue
                seen.add(review_id)
                written += 1
                date = _parse(stamp)
                dated += date is not None
                if not _fresh(date, cutoff):
                    continue
                text = f"{title}. {body}" if title else body
                items.append({"source": "App Store", "date": date.strftime("%Y-%m-%d") if date else "",
                              "text": f"({_store_value(entry, 'im:rating')}/5 stars) {text}",
                              "url": app.get("trackViewUrl") or f"https://apps.apple.com/{country}/app/id{app_id}"})

    if not pages_read:
        return [], "App Store: Apple's review feed could not be reached. Try again later."
    if not written:
        note = f"App Store: Apple's feed returned no written reviews for the {country.upper()} storefront."
    elif cutoff and not items:
        note = ("App Store: no reviews in this date range. Try All time." if dated
                else "App Store: the feed returned reviews without usable dates. Try All time.")
    else:
        note = ""
    if pages_failed:
        partial = "Some review pages were unavailable."
        note = f"{note} {partial}" if note else f"App Store: {partial}"
    return items, note


def fetch_hn(company, cutoff=None, limit=40):
    query = _brand_name(company)
    brand_words = _words(query)
    r = requests.get("https://hn.algolia.com/api/v1/search", timeout=TIMEOUT, headers=UA,
                     params={"query": query, "tags": "comment", "hitsPerPage": limit,
                             **({"numericFilters": f"created_at_i>{int(cutoff.timestamp())}"} if cutoff else {})})
    r.raise_for_status()
    items = []
    for h in r.json().get("hits", []):
        text = _clean(h.get("comment_text"))
        title = _clean(h.get("story_title"))
        if len(text) >= 60 and (_mentions(text, brand_words) or _mentions(title, brand_words)):
            items.append({"source": "Hacker News", "text": text,
                          "context": title[:240],
                          "date": (h.get("created_at") or "")[:10],
                          "url": f"https://news.ycombinator.com/item?id={h['objectID']}"})
    return items


def gather(company, sources, yt_key, months=6, max_items=120, item_chars=1200, *, appstore_url=None):
    """Run chosen fetchers, dedupe, interleave so no source dominates.
    Returns (items, status) where status maps source -> count or error note."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=30.44 * months) if months else None
    fetchers = {
        "YouTube": lambda: (fetch_youtube(company, yt_key, cutoff), ""),
        "App Store": lambda: fetch_appstore(company, cutoff, app_url=appstore_url),
        "Hacker News": lambda: (fetch_hn(company, cutoff), ""),
    }
    by_source, status, source_notes = {}, {}, []
    # Independent sources can load together. Error messages never include URLs
    # or raw exceptions, which may contain an API key in query parameters.
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs={s:pool.submit(fetchers[s]) for s in dict.fromkeys(sources) if s in fetchers}
        for s,job in jobs.items():
            try:
                by_source[s], note = job.result()
                status[s] = len(by_source[s])
                if note:
                    source_notes.append(note)
            except Exception:
                by_source[s],status[s]=[],'unavailable'
                source_notes.append(f"{s}: source unavailable during collection.")
    received=sum(len(v) for v in by_source.values());reasons={}
    for s,raw in by_source.items():
        by_source[s],counts=filter_feedback(raw)
        for reason,n in counts.items():reasons[reason]=reasons.get(reason,0)+n
        status[s]=len(by_source[s]) if status[s]!='unavailable' else 'unavailable'
    quality={'received':received,'excluded':reasons,'selected':0,'rules':'conservative-text-screen-v1',
             'source_notes':source_notes}
    status['_quality']=quality
    seen, merged = set(), []
    for group in zip_longest(*by_source.values()):
        for it in group:
            if not it:
                continue
            key = re.sub(r'\s+',' ',it['text']).strip().casefold()
            if key in seen:
                continue
            seen.add(key)
            it["text"] = it["text"][:item_chars]
            merged.append(it)
            if len(merged) >= max_items:
                quality['selected']=len(merged)
                return merged, status
    quality['selected']=len(merged)
    return merged, status
