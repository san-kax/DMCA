import asyncio
import os
import re

import requests

SERPAPI_KEY = os.environ.get("SERPAPI_KEY", "")
SERPAPI_URL = "https://serpapi.com/search"

DATAFORSEO_LOGIN    = os.environ.get("DATAFORSEO_LOGIN", "")
DATAFORSEO_PASSWORD = os.environ.get("DATAFORSEO_PASSWORD", "")
DATAFORSEO_URL = "https://api.dataforseo.com/v3/serp/google/organic/live/advanced"

GSC_CLIENT_ID     = os.environ.get("GSC_CLIENT_ID", "")
GSC_CLIENT_SECRET = os.environ.get("GSC_CLIENT_SECRET", "")
GSC_REFRESH_TOKEN = os.environ.get("GSC_REFRESH_TOKEN", "")

# Domains where we use GSC URL Inspection API for indexing checks.
# Maps registered domain → GSC siteUrl (sc-domain: for domain properties,
# https://www. for URL-prefix properties).
GSC_DOMAIN_MAP = {
    "gambling.com":      "https://www.gambling.com/",
    "casinos.com":       "https://www.casinos.com/",
    "bonusfinder.com":   "sc-domain:bonusfinder.com",
    "bonusfinder.co.uk": "sc-domain:bonusfinder.co.uk",
    "bonus.ca":          "sc-domain:bonus.ca",
    "bonus.net.nz":      "sc-domain:bonus.net.nz",
    "bonus.com.de":      "sc-domain:bonus.com.de",
    "bookies.com":       "sc-domain:bookies.com",
    "freebets.com":      "sc-domain:freebets.com",
    "nettikasinot.com":    "sc-domain:nettikasinot.com",
    "fi.nettikasinot.com": "sc-domain:fi.nettikasinot.com",
    "rotowire.com":      "sc-domain:rotowire.com",
    "vedonlyonti.com":   "sc-domain:vedonlyonti.com",
    "whichbingo.co.uk":  "sc-domain:whichbingo.co.uk",
    "svenskacasino.se":  "https://svenskacasino.se/",
}

# Map URL path segment → (gl, location) for SerpAPI
# location pin ensures Google uses the right regional datacenter
_GEO_MAP = {
    "/uk/": ("gb", "London,England,United Kingdom"),
    "/gb/": ("gb", "London,England,United Kingdom"),
    "/ie/": ("ie", "Dublin,County Dublin,Ireland"),
    "/nz/": ("nz", "Auckland,Auckland,New Zealand"),
    "/ca/": ("ca", "Toronto,Ontario,Canada"),
    "/au/": ("au", "Sydney,New South Wales,Australia"),
    "/us/": ("us", "New York,New York,United States"),
    "/za/": ("za", "Johannesburg,Gauteng,South Africa"),
    "/in/": ("in", "Mumbai,Maharashtra,India"),
    "/de/": ("de", "Berlin,Berlin,Germany"),
    "/fr/": ("fr", "Paris,Ile-de-France,France"),
    "/es/": ("es", "Madrid,Community of Madrid,Spain"),
    "/it/": ("it", "Rome,Lazio,Italy"),
    "/fi/": ("fi", "Helsinki,Uusimaa,Finland"),
    "/se/": ("se", "Stockholm,Stockholm,Sweden"),
    "/no/": ("no", "Oslo,Oslo,Norway"),
    "/dk/": ("dk", "Copenhagen,Capital Region,Denmark"),
}

# Domain-level geo detection (checked before path patterns)
_DOMAIN_GEO_MAP = {
    ".co.uk":          ("gb", "London,England,United Kingdom"),
    ".com.au":         ("au", "Sydney,New South Wales,Australia"),
    ".com.de":         ("de", "Berlin,Berlin,Germany"),
    ".net.nz":         ("nz", "Auckland,Auckland,New Zealand"),
    ".bonus.ca":       ("ca", "Toronto,Ontario,Canada"),
    ".bonusfinder.ie": ("ie", "Dublin,County Dublin,Ireland"),
    ".bonusfinder.it": ("it", "Rome,Lazio,Italy"),
    "bonus.ca":        ("ca", "Toronto,Ontario,Canada"),
    "bonusfinder.ie":  ("ie", "Dublin,County Dublin,Ireland"),
    "bonusfinder.it":  ("it", "Rome,Lazio,Italy"),
    "nettikasinot.com": ("fi", "Helsinki,Uusimaa,Finland"),
    "vedonlyonti.com":  ("fi", "Helsinki,Uusimaa,Finland"),
    "svenskacasino.se": ("se", "Stockholm,Stockholm,Sweden"),
    "freebets.com":     ("gb", "London,England,United Kingdom"),
}

# gl code -> (location_code, language_code) for DataForSEO
_DATAFORSEO_GEO = {
    "us": (2840, "en"), "gb": (2826, "en"), "ie": (2372, "en"),
    "nz": (2554, "en"), "ca": (2124, "en"), "au": (2036, "en"),
    "za": (2710, "en"), "in": (2356, "en"), "de": (2276, "de"),
    "fr": (2250, "fr"), "es": (2724, "es"), "it": (2380, "it"),
    "fi": (2246, "fi"), "se": (2752, "sv"), "no": (2578, "no"),
    "dk": (2208, "da"),
}


def _domain_of(url: str) -> str:
    """Return the hostname without www. prefix."""
    host = url.lower().split("//")[-1].split("/")[0].split("?")[0]
    # NOTE: str.lstrip() strips a set of characters, not a literal prefix —
    # using it here caused domains starting with "w" after "www." (e.g.
    # whichbingo.co.uk) to be over-stripped (-> "hichbingo.co.uk"), silently
    # breaking GSC/DataForSEO domain matching for that site.
    if host.startswith("www."):
        host = host[4:]
    return host


def _gsc_site_url(url: str) -> str:
    """Return the GSC siteUrl for this URL, or None if not in GSC_DOMAIN_MAP."""
    domain = _domain_of(url)
    # Exact match first
    if domain in GSC_DOMAIN_MAP:
        return GSC_DOMAIN_MAP[domain]
    # Check if host ends with a mapped domain (e.g. fi.nettikasinot.com -> nettikasinot.com)
    for d, site_url in GSC_DOMAIN_MAP.items():
        if domain.endswith("." + d):
            return site_url
    return None


def _use_gsc(url: str) -> bool:
    return _gsc_site_url(url) is not None


def _geo_for_url(url: str) -> tuple:
    lower = url.lower()
    for pattern, geo in _DOMAIN_GEO_MAP.items():
        if pattern in lower:
            return geo
    for pattern, geo in _GEO_MAP.items():
        if pattern in lower:
            return geo
    return ("us", "New York,New York,United States")


# ── GSC URL Inspection API ────────────────────────────────────────────────────

_gsc_access_token = None

def _get_gsc_access_token() -> str:
    global _gsc_access_token
    if _gsc_access_token:
        return _gsc_access_token
    resp = requests.post(
        "https://oauth2.googleapis.com/token",
        data={
            "client_id":     GSC_CLIENT_ID,
            "client_secret": GSC_CLIENT_SECRET,
            "refresh_token": GSC_REFRESH_TOKEN,
            "grant_type":    "refresh_token",
        },
        timeout=15,
    )
    resp.raise_for_status()
    _gsc_access_token = resp.json()["access_token"]
    return _gsc_access_token


def _gsc_inspect(url: str) -> dict:
    """Call GSC URL Inspection API and return the inspection result dict."""
    site_url = _gsc_site_url(url)
    token = _get_gsc_access_token()
    resp = requests.post(
        "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect",
        headers={"Authorization": f"Bearer {token}"},
        json={"inspectionUrl": url, "siteUrl": site_url},
        timeout=30,
    )
    if resp.status_code == 401:
        # Token expired mid-run, refresh once
        global _gsc_access_token
        _gsc_access_token = None
        token = _get_gsc_access_token()
        resp = requests.post(
            "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect",
            headers={"Authorization": f"Bearer {token}"},
            json={"inspectionUrl": url, "siteUrl": site_url},
            timeout=30,
        )
    resp.raise_for_status()
    return resp.json()


def _gsc_is_indexed(result: dict) -> bool:
    verdict = (
        result.get("inspectionResult", {})
              .get("indexStatusResult", {})
              .get("verdict", "")
    )
    # Only an explicit FAIL means Google has excluded the page from the index.
    # Any other value — PASS, NEUTRAL, VERDICT_UNSPECIFIED (Google could not
    # determine status, often under quota/rate pressure), or unexpected/empty
    # values — is treated as indexed (benefit of the doubt), since only FAIL
    # is an unambiguous "not indexed" signal.
    return verdict != "FAIL"


# ── SerpAPI ───────────────────────────────────────────────────────────────────

def _serpapi_query(url: str, gl: str = None, location: str = None, retries: int = 3) -> dict:
    import time
    params = {
        "engine":   "google",
        "q":        f"site:{url}",
        "num":      10,
        "api_key":  SERPAPI_KEY,
        "hl":       "en",
        "no_cache": "true",
    }
    if gl:
        params["gl"] = gl
    if location:
        params["location"] = location
    for attempt in range(retries):
        resp = requests.get(SERPAPI_URL, params=params, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        if _is_indexed(data):
            return data
        if attempt < retries - 1:
            time.sleep(5)
    return data


def _is_indexed(data: dict) -> bool:
    organic = data.get("organic_results", [])
    state   = data.get("search_information", {}).get("organic_results_state", "")
    return bool(organic) and "empty" not in state.lower()


# ── DataForSEO (primary indexing check) ───────────────────────────────────────

def _dataforseo_query(url: str, gl: str = "us", retries: int = 2) -> dict:
    """Query DataForSEO live advanced SERP API for a site: search. Returns the task dict."""
    import time
    location_code, language_code = _DATAFORSEO_GEO.get(gl, (2840, "en"))
    payload = [{
        "keyword":       f"site:{url}",
        "location_code": location_code,
        "language_code": language_code,
        "device":        "desktop",
    }]
    last_exc = None
    for attempt in range(retries):
        try:
            resp = requests.post(
                DATAFORSEO_URL,
                json=payload,
                auth=(DATAFORSEO_LOGIN, DATAFORSEO_PASSWORD),
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json()
            task = (data.get("tasks") or [{}])[0]
            if task.get("status_code") == 20000:
                return task
            last_exc = Exception(task.get("status_message", "DataForSEO task error"))
        except Exception as exc:
            last_exc = exc
        if attempt < retries - 1:
            time.sleep(3)
    raise last_exc


def _dataforseo_is_indexed(task: dict, url: str) -> bool:
    """Check whether the URL's domain appears as an organic result."""
    domain  = _domain_of(url)
    results = task.get("result") or [{}]
    items   = results[0].get("items", []) if results else []
    for item in items:
        if item.get("type") == "organic":
            item_domain = _domain_of(item.get("url", ""))
            if item_domain == domain or item_domain.endswith("." + domain) or domain.endswith("." + item_domain):
                return True
    return False


def _dataforseo_check_indexed(url: str) -> tuple:
    """Check indexing via DataForSEO: geo-targeted, then US confirmation if not found.
    Returns (indexed: bool, error: str or None). On API failure, defaults to indexed=True
    (benefit of the doubt) rather than falsely flagging as not indexed."""
    gl, _ = _geo_for_url(url)
    try:
        task = _dataforseo_query(url, gl=gl)
        if _dataforseo_is_indexed(task, url):
            return True, None
    except Exception as exc:
        return True, f"DataForSEO error (geo): {exc}"

    if gl != "us":
        try:
            task2 = _dataforseo_query(url, gl="us")
            if _dataforseo_is_indexed(task2, url):
                return True, None
        except Exception as exc:
            return True, f"DataForSEO error (us): {exc}"

    return False, None


def _notice_type_from_content(content: str) -> str:
    c = content.lower()
    if "digital millennium copyright act" in c or "dmca" in c:
        return "DMCA Copyright"
    if "legal request" in c or "local law" in c:
        return "Legal Request (Local Law)"
    if "court order" in c:
        return "Court Order"
    return "Legal Notice"


def _extract_notices(dmca_block: dict, dmca_block2: dict, url: str) -> list:
    geo_confirmed = bool(dmca_block2.get("messages"))
    notices = []
    for msg in dmca_block.get("messages", []):
        msg_content = msg.get("content", "")
        lumen_url = None
        lumen_id  = None
        for hw in msg.get("highlighted_words", []):
            link = hw.get("link", "")
            m = re.search(r'lumendatabase\.org/notices/(\d+)', link)
            if m:
                lumen_id  = int(m.group(1))
                lumen_url = link
                break
        if lumen_id is None:
            m = re.search(r'lumendatabase\.org/notices/(\d+)', str(dmca_block))
            if m:
                lumen_id  = int(m.group(1))
                lumen_url = f"https://lumendatabase.org/notices/{lumen_id}"
        notices.append({
            "id":             lumen_id,
            "lumen_url":      lumen_url,
            "content":        msg_content,
            "recipient_name": "Google LLC",
            "affected_url":   url,
            "source":         "serpapi_dmca",
            "geo_confirmed":  geo_confirmed,
            "notice_type":    _notice_type_from_content(msg_content),
        })
    return notices


# ── Main check ────────────────────────────────────────────────────────────────

def _check_zero_result_dmca(data: dict, url: str) -> list:
    """When SerpAPI's site: search returns zero organic results, it does NOT
    parse the "Notices about Filtered Results" DMCA block into dmca_messages
    at all (confirmed: the JSON has no such key, just a generic
    "Google hasn't returned any results" error) — even though Google's own
    page clearly shows the removal notice with a Lumen Database link.
    Fetch the raw HTML SerpAPI stored for this search and look for that
    link directly as a fallback."""
    raw_html_url = data.get("search_metadata", {}).get("raw_html_file")
    if not raw_html_url or not SERPAPI_KEY:
        return []
    try:
        sep = "&" if "?" in raw_html_url else "?"
        resp = requests.get(f"{raw_html_url}{sep}api_key={SERPAPI_KEY}", timeout=30)
        resp.raise_for_status()
        html = resp.text
    except Exception as exc:
        print(f"  Raw HTML fetch error for {url}: {exc}")
        return []

    if "lumendatabase.org/notices/" not in html.lower():
        return []

    m = re.search(r'lumendatabase\.org/notices/(\d+)', html)
    lumen_id  = int(m.group(1)) if m else None
    lumen_url = f"https://lumendatabase.org/notices/{lumen_id}" if lumen_id else None

    content = ""
    cm = re.search(r'(In response to [^<]{0,400})', html)
    if cm:
        content = cm.group(1).strip()

    return [{
        "id":             lumen_id,
        "lumen_url":      lumen_url,
        "content":        content or "DMCA removal notice (zero search results)",
        "recipient_name": "Google LLC",
        "affected_url":   url,
        "source":         "serpapi_raw_html",
        "geo_confirmed":  True,
        "notice_type":    _notice_type_from_content(content or "dmca"),
    }]


def _check_dmca_notices(url: str, attempts: int = 3) -> list:
    """Look for DMCA removal notices via SerpAPI.

    A DMCA removal can be geo/datacenter-specific, so the same URL may show
    as "removed" on one SerpAPI request and "present" on the next, depending
    on which Google edge answered it. A single snapshot can miss an active
    notice, so this retries a few times — if the notice is real, at least
    one attempt should catch the "zero results" state."""
    import time
    for attempt in range(attempts):
        try:
            gl, location = _geo_for_url(url)
            data  = _serpapi_query(url, gl=gl, location=location, retries=1)
            data2 = _serpapi_query(url, gl=None, retries=1)
            dmca_block  = data.get("dmca_messages", {})
            dmca_block2 = data2.get("dmca_messages", {})
            if dmca_block.get("messages"):
                return _extract_notices(dmca_block, dmca_block2, url)

            if not _is_indexed(data):
                notices = _check_zero_result_dmca(data, url)
                if notices:
                    return notices
            if not _is_indexed(data2):
                notices = _check_zero_result_dmca(data2, url)
                if notices:
                    return notices
        except Exception as exc:
            print(f"  DMCA lookup error for {url} (attempt {attempt + 1}): {exc}")
        if attempt < attempts - 1:
            time.sleep(4)
    return []


def check_single_url(url: str) -> dict:
    indexed = False
    indexed_error = None
    notices = []
    gsc_error = None

    try:
        if _use_gsc(url) and GSC_CLIENT_ID and GSC_REFRESH_TOKEN:
            try:
                result  = _gsc_inspect(url)
                indexed = _gsc_is_indexed(result)
                verdict = (
                    result.get("inspectionResult", {})
                          .get("indexStatusResult", {})
                          .get("verdict", "")
                )
                if verdict == "FAIL":
                    print(f"  GSC verdict FAIL for {url}")
            except Exception as gsc_err:
                # GSC call itself failed (auth/rate-limit/network) — we have no
                # reliable way to verify right now (site: scraping is also
                # unreliable due to an ongoing Google-side change), so give
                # the benefit of the doubt rather than risk a false alarm.
                print(f"  GSC error for {url}: {gsc_err}")
                indexed = True
                gsc_error = f"GSC error — assumed indexed: {gsc_err}"
        else:
            indexed, indexed_error = _dataforseo_check_indexed(url)

        # DMCA takedowns are processed at the search-results layer by
        # Google's legal/policy team — a separate system from GSC's crawl
        # eligibility or DataForSEO's indexing check. A page can be fully
        # "indexed" per GSC while still being excluded from actual search
        # results under an active DMCA notice. So this always runs,
        # regardless of the indexed verdict above, instead of only running
        # for URLs already flagged as not-indexed.
        notices = _check_dmca_notices(url)
        indexed_error = indexed_error or gsc_error

    except Exception as exc:
        indexed_error = str(exc)

    return {
        "url":           url,
        "indexed":       indexed,
        "indexed_error": indexed_error,
        "notices":       notices,
    }


# ── Async shims (app.py calls these) ─────────────────────────────────────────

async def _check_url_with_browser(url: str, browser=None) -> dict:
    return check_single_url(url)


async def check_url(url: str, api_key: str = "") -> dict:
    return check_single_url(url)


async def check_all_urls(urls: list, site_name: str, api_key: str = "") -> list:
    results = []
    for url in urls:
        results.append(check_single_url(url))
        await asyncio.sleep(0.5)
    return results
