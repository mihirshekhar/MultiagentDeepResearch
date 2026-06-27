"""GoogleSearchAgent — REAL search results only, no LLM, no synthetic data.

Engines (in strict order): Google via Selenium Chrome (scrapes the top organic
results), then Bing via httpx — both major engines with high-quality indexes. The
first one that returns real results is LOCKED IN and used for the rest of the run.
The low-quality independent fallbacks (Mojeek, Marginalia, DuckDuckGo) are NOT in
the default cascade because they surfaced off-topic noise; their scrapers remain in
this file but are disabled by default. If every active engine fails, the agent logs
a CONTROL message and returns an empty list; the node then yields zero evidence
rather than anything fabricated.

Every result carries its search RANK (1 = top), which downstream becomes the
primary confidence signal.

CSS/HTML selectors are isolated in the `_parse_*` functions so they're easy to fix
when the engines change their markup.
"""
from __future__ import annotations

import asyncio
import html
import re
import time
import urllib.parse

import httpx

import config
from core.message_bus import MessageBus
from core.models import Message

NAME = "GoogleSearchAgent"

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# Global politeness throttle: pods run concurrently, so serialize the actual
# network search calls and space them out to avoid tripping rate limits / CAPTCHA.
_search_lock = asyncio.Lock()
_last_search_at = 0.0

# Strict fallback order. We cascade through these until one returns real results,
# then LOCK onto that engine (_chosen_engine) and use ONLY it for the rest of the
# run. Engines that hard-fail (CAPTCHA / challenge / connect-timeout) are marked
# dead so we never re-probe them during the determination phase.
#
# Default engines: Mojeek then Marginalia — independent indexes that (unlike Google /
# Bing / DuckDuckGo) don't CAPTCHA or IP-block automated scraping, so they return real
# results reliably from restricted environments. Override the order/set any time with
# e.g. MARS_SEARCH_ENGINES="google,bing".
import os as _os

_ALL_ENGINES = {"google", "bing", "duckduckgo", "mojeek", "marginalia"}
_env_engines = [e.strip().lower() for e in _os.getenv("MARS_SEARCH_ENGINES", "").split(",")
                if e.strip().lower() in _ALL_ENGINES]
ENGINE_ORDER = _env_engines or ["mojeek", "marginalia"]
_chosen_engine: str | None = None
_dead_engines: set[str] = set()


def reset_engine_state() -> None:
    """Clear the locked/dead engine state (useful for tests or a fresh run)."""
    global _chosen_engine, _dead_engines
    _chosen_engine = None
    _dead_engines = set()


async def search(query: str, *, node_id: str, label: str, bus: MessageBus,
                 top_k: int = None) -> list[dict]:
    """Return up to ``top_k`` real results: [{rank, title, url, snippet, engine}].

    Retries once (after a longer back-off) if the first attempt returns nothing,
    since the most common empty result is a transient rate-limit / CAPTCHA, not a
    genuinely sourceless query.
    """
    top_k = top_k or config.GOOGLE_TOP_K
    t0 = time.perf_counter()

    results, engine, note = await _run_search(query, top_k)
    if not results:
        backoff = config.SEARCH_THROTTLE[1] + 2.0
        bus.send(Message.make(
            conversation_id=bus.conversation_id, task_id=node_id, type="CONTROL",
            sender=NAME, receiver="bus",
            payload={"event": "search_retry", "query": query, "after_note": note,
                     "backoff_s": round(backoff, 1)}))
        await asyncio.sleep(backoff)
        results, engine, note = await _run_search(query, top_k)
    latency_ms = (time.perf_counter() - t0) * 1000

    config.record_event(
        NAME, "google_search",
        input_text=query,
        output_text="\n".join(f"#{r['rank']} {r['title']} — {r['url']}" for r in results)
        or f"(no results — {note})",
        tags={"agent": NAME, "node_id": node_id, "label": label, "engine": engine},
        latency_ms=latency_ms, model=f"(search:{engine})")

    if not results:
        bus.send(Message.make(
            conversation_id=bus.conversation_id, task_id=node_id, type="CONTROL",
            sender=NAME, receiver="bus",
            payload={"event": "search_failed", "query": query, "engine": engine, "note": note}))
    else:
        bus.send(Message.make(
            conversation_id=bus.conversation_id, task_id=node_id, type="CONTROL",
            sender=NAME, receiver="bus",
            payload={"event": "search_done", "query": query, "engine": engine,
                     "result_count": len(results)}))
    return results


_ENGINE_FNS = {
    "google": lambda q, k: asyncio.to_thread(_google_selenium, q, k),
    "bing": lambda q, k: _bing(q, k),
    "duckduckgo": lambda q, k: _duckduckgo(q, k),
    "mojeek": lambda q, k: _mojeek(q, k),
    "marginalia": lambda q, k: _marginalia(q, k),
}


async def _run_search(query: str, top_k: int) -> tuple[list[dict], str, str]:
    """Cascade through ENGINE_ORDER until one returns real results, then LOCK onto
    that engine and use only it on every subsequent query."""
    global _last_search_at, _chosen_engine
    async with _search_lock:
        # Global throttle: one network search at a time, spaced by SEARCH_THROTTLE.
        lo, hi = config.SEARCH_THROTTLE
        wait = (lo + hi) / 2 - (time.monotonic() - _last_search_at)
        if wait > 0:
            await asyncio.sleep(wait)

        # Once an engine is chosen, use ONLY it. Otherwise walk the order, skipping
        # engines already proven dead this run.
        if _chosen_engine:
            order = [_chosen_engine]
        else:
            order = [e for e in ENGINE_ORDER if e not in _dead_engines]

        notes: list[str] = []
        for engine in order:
            fn = _ENGINE_FNS[engine]
            try:
                res = await fn(query, top_k)
            except Exception as exc:  # noqa: BLE001 - CAPTCHA / challenge / timeout
                notes.append(f"{engine}:{type(exc).__name__}")
                _dead_engines.add(engine)  # never re-probe a hard-failed engine
                # If the LOCKED engine just died, release the lock so the NEXT query
                # re-probes the remaining engines instead of hammering a dead one.
                if engine == _chosen_engine:
                    _chosen_engine = None
                continue
            if res:
                if _chosen_engine is None:
                    _chosen_engine = engine  # lock onto the first engine that works
                _last_search_at = time.monotonic()
                return res, engine, "locked" if len(order) == 1 else "selected"
            notes.append(f"{engine}:empty")

        _last_search_at = time.monotonic()
        return [], (_chosen_engine or "none"), ("; ".join(notes) or "all_empty")


# --------------------------------------------------------------------------- #
# Google (Selenium headless Chrome)
# --------------------------------------------------------------------------- #
def _google_selenium(query: str, top_k: int) -> list[dict]:
    """Scrape Google's top organic results with a real Chrome via Selenium.

    NOTE: Google aggressively bot-detects automated browsers and frequently
    serves a CAPTCHA / "unusual traffic" / /sorry/ page — this happens even with
    a VISIBLE (non-headless) window and consent cookies when the source IP looks
    automated. When that happens we raise so the caller falls back to the real
    Marginalia/Mojeek engines. Set MARS_BROWSER_HEADFUL=1 (+ optionally
    MARS_CHROME_PROFILE and MARS_CAPTCHA_WAIT=120) to run a visible window and
    solve a CAPTCHA by hand once; the persistent profile then keeps that session.
    """
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    opts = Options()
    if config.CHROME_BINARY:
        opts.binary_location = config.CHROME_BINARY
    if not config.BROWSER_HEADFUL:
        opts.add_argument("--headless=new")
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--window-size=1280,900")
    opts.add_argument(f"--user-agent={_UA}")
    opts.add_argument("--lang=en-US")
    if config.CHROME_PROFILE:
        opts.add_argument(f"--user-data-dir={config.CHROME_PROFILE}")
    # Reduce the most obvious automation fingerprints.
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)

    driver = None
    try:
        try:
            from webdriver_manager.chrome import ChromeDriverManager
            service = Service(ChromeDriverManager().install())
            driver = webdriver.Chrome(service=service, options=opts)
        except Exception:
            driver = webdriver.Chrome(options=opts)  # Selenium Manager / PATH driver

        try:  # hide navigator.webdriver before any page script runs
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"})
        except Exception:
            pass

        driver.set_page_load_timeout(config.HTTP_TIMEOUT)
        # Land on the homepage first and drop a consent cookie to skip the EU
        # consent interstitial, then run the search.
        driver.get("https://www.google.com/")
        try:
            driver.add_cookie({"name": "CONSENT",
                               "value": "YES+cb.20210720-07-p0.en+FX+000",
                               "domain": ".google.com"})
        except Exception:
            pass
        url = (f"https://www.google.com/search?q={urllib.parse.quote(query)}"
               f"&num={top_k}&hl=en&gl=us")
        driver.get(url)
        time.sleep(2.0)

        page = driver.page_source
        if _looks_like_captcha(page):
            # If a human is watching a visible window, give them a chance to solve it.
            if config.BROWSER_HEADFUL and config.CAPTCHA_WAIT_S > 0:
                deadline = time.time() + config.CAPTCHA_WAIT_S
                while time.time() < deadline:
                    time.sleep(3.0)
                    page = driver.page_source
                    if not _looks_like_captcha(page):
                        break
            if _looks_like_captcha(page):
                raise RuntimeError("captcha")
        return _parse_google(page, top_k)
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


def _looks_like_captcha(page: str) -> bool:
    low = page.lower()
    return ("our systems have detected unusual traffic" in low
            or "/sorry/index" in low or "recaptcha" in low)


def _parse_google(page: str, top_k: int) -> list[dict]:
    """Isolated Google selectors — update here if markup changes."""
    results: list[dict] = []
    seen = set()
    # Each organic result wraps an <h3> inside an <a href="...">.
    for m in re.finditer(r'<a href="(https?://[^"]+)"[^>]*>\s*<br?[^>]*>?\s*<h3[^>]*>(.*?)</h3>',
                         page, re.S):
        url, title = m.group(1), _strip(m.group(2))
        if _skip_url(url) or url in seen or not title:
            continue
        seen.add(url)
        results.append({"rank": len(results) + 1, "title": title, "url": url,
                        "snippet": "", "engine": "google"})
        if len(results) >= top_k:
            break
    return results


# --------------------------------------------------------------------------- #
# Bing (httpx, real fallback) — second in the cascade after Google
# --------------------------------------------------------------------------- #
async def _bing(query: str, top_k: int) -> list[dict]:
    async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT, follow_redirects=True,
                                 headers={"User-Agent": _UA,
                                          "Accept-Language": "en-US,en;q=0.9"},
                                 cookies={"SRCHHPGUSR": "SRCHLANG=en"}) as client:
        for attempt in range(2):
            resp = await client.get("https://www.bing.com/search",
                                    params={"q": query, "count": top_k,
                                            "setlang": "en-us", "cc": "us"})
            res = _parse_bing(resp.text, top_k)
            if res:
                return res
            await asyncio.sleep(2.0)
    return []


def _bing_decode(href: str) -> str:
    """Bing wraps result links in bing.com/ck/a?...&u=<base64>. Decode to the real
    target; pass through direct hrefs unchanged."""
    if "bing.com/ck/a" not in href:
        return href
    try:
        import base64
        u = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("u", [""])[0]
        if u.startswith("a1"):
            u = u[2:]
        pad = "=" * (-len(u) % 4)
        return base64.urlsafe_b64decode(u + pad).decode("utf-8", "ignore") or href
    except Exception:
        return href


def _parse_bing(page: str, top_k: int) -> list[dict]:
    """Isolated Bing selectors — each organic result is <li class="b_algo"> with an
    <h2><a href>title</a> and a <p> snippet."""
    results: list[dict] = []
    seen = set()
    for block in re.finditer(r'<li class="b_algo".*?</li>', page, re.S):
        b = block.group(0)
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', b, re.S)
        if not m:
            continue
        url = _bing_decode(m.group(1))
        title = _strip(m.group(2))
        if _skip_url(url) or url in seen or not title:
            continue
        seen.add(url)
        sm = (re.search(r'<p[^>]*class="[^"]*b_lineclamp[^"]*"[^>]*>(.*?)</p>', b, re.S)
              or re.search(r'<p[^>]*>(.*?)</p>', b, re.S))
        snippet = _strip(sm.group(1)) if sm else ""
        results.append({"rank": len(results) + 1, "title": title, "url": url,
                        "snippet": snippet, "engine": "bing"})
        if len(results) >= top_k:
            break
    return results


# --------------------------------------------------------------------------- #
# Marginalia (httpx, real fallback — independent index, scrape-friendly)
# --------------------------------------------------------------------------- #
async def _marginalia(query: str, top_k: int) -> list[dict]:
    """Marginalia occasionally serves a throttle/interstitial page instead of
    results; retry a few times with a short back-off (these are REAL results)."""
    async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT, follow_redirects=True,
                                 headers={"User-Agent": _UA,
                                          "Accept-Language": "en-US,en;q=0.9"}) as client:
        for attempt in range(3):
            resp = await client.get("https://search.marginalia.nu/search",
                                    params={"query": query})
            res = _parse_marginalia(resp.text, top_k)
            if res:
                return res
            await asyncio.sleep(2.5)
    return []


def _parse_marginalia(page: str, top_k: int) -> list[dict]:
    """Isolated Marginalia selectors — each organic result's title is an external
    anchor inside an <h2> heading. Scoping to <h2> avoids header/footer/nav links
    and, crucially, returns NOTHING for the throttle/interstitial page (which has
    no result headings) so the caller retries instead of trusting noise."""
    results: list[dict] = []
    seen = set()
    for h2 in re.finditer(r'<h2[^>]*>(.*?)</h2>', page, re.S):
        m = re.search(r'<a[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', h2.group(1), re.S)
        if not m:
            continue
        url = m.group(1)
        title = _strip(m.group(2)).replace("\u00ad", "")  # drop soft hyphens
        if _skip_url(url) or url in seen or len(title) < 5:
            continue
        seen.add(url)
        results.append({"rank": len(results) + 1, "title": title, "url": url,
                        "snippet": "", "engine": "marginalia"})
        if len(results) >= top_k:
            break
    return results


# --------------------------------------------------------------------------- #
# Mojeek (httpx, real fallback — independent index, scrape-friendly)
# --------------------------------------------------------------------------- #
async def _mojeek(query: str, top_k: int) -> list[dict]:
    """Mojeek intermittently serves a results-less 200 page under load; retry a few
    times with a short back-off before giving up (these are REAL organic results)."""
    async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT, follow_redirects=True,
                                 headers={"User-Agent": _UA,
                                          "Accept-Language": "en-US,en;q=0.9"}) as client:
        for attempt in range(3):
            resp = await client.get("https://www.mojeek.com/search", params={"q": query})
            res = _parse_mojeek(resp.text, top_k)
            if res:
                return res
            await asyncio.sleep(2.5)
    return []


def _parse_mojeek(page: str, top_k: int) -> list[dict]:
    """Isolated Mojeek selectors — <a class="title" href="..."> + <p class="s">."""
    results: list[dict] = []
    seen = set()
    anchors = re.findall(r'<a class="title"[^>]*href="(https?://[^"]+)"[^>]*>(.*?)</a>', page, re.S)
    snippets = re.findall(r'<p class="s">(.*?)</p>', page, re.S)
    for i, (url, title_html) in enumerate(anchors):
        title = _strip(title_html)
        if _skip_url(url) or url in seen or not title:
            continue
        seen.add(url)
        snip = _strip(snippets[i]) if i < len(snippets) else ""
        results.append({"rank": len(results) + 1, "title": title, "url": url,
                        "snippet": snip, "engine": "mojeek"})
        if len(results) >= top_k:
            break
    return results


# --------------------------------------------------------------------------- #
# DuckDuckGo (httpx, real fallback)
# --------------------------------------------------------------------------- #
async def _duckduckgo(query: str, top_k: int) -> list[dict]:
    """Real DuckDuckGo scrape. Tries the lite endpoint first (most lenient), then
    the html endpoint; one backoff retry if both come back empty (rate limited)."""
    headers = {"User-Agent": _UA}
    async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT, follow_redirects=True,
                                 headers=headers) as client:
        for attempt in range(2):
            resp = await client.post("https://lite.duckduckgo.com/lite/",
                                     data={"q": query, "kl": "us-en"})
            res = _parse_ddg_lite(resp.text, top_k)
            if res:
                return res
            resp = await client.get("https://html.duckduckgo.com/html/",
                                    params={"q": query, "kl": "us-en"})
            res = _parse_duckduckgo(resp.text, top_k)
            if res or attempt == 1:
                return res
            await asyncio.sleep(3.0)  # likely rate limited -> back off once
    return []


def _parse_ddg_lite(page: str, top_k: int) -> list[dict]:
    """Isolated DuckDuckGo *lite* selectors — simple <a class="result-link">."""
    results: list[dict] = []
    seen = set()
    pairs = re.findall(r'<a[^>]*class="result-link"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)
    snippets = re.findall(r'class="result-snippet"[^>]*>(.*?)</td>', page, re.S)
    for i, (href, title_html) in enumerate(pairs):
        url = _ddg_decode(href)
        title = _strip(title_html)
        if _skip_url(url) or url in seen or not title:
            continue
        seen.add(url)
        snip = _strip(snippets[i]) if i < len(snippets) else ""
        results.append({"rank": len(results) + 1, "title": title, "url": url,
                        "snippet": snip, "engine": "duckduckgo"})
        if len(results) >= top_k:
            break
    return results


def _parse_duckduckgo(page: str, top_k: int) -> list[dict]:
    """Isolated DuckDuckGo selectors — update here if markup changes."""
    results: list[dict] = []
    seen = set()
    anchors = re.findall(r'<a[^>]*class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, re.S)
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', page, re.S)
    for i, (href, title_html) in enumerate(anchors):
        url = _ddg_decode(href)
        title = _strip(title_html)
        if _skip_url(url) or url in seen or not title:
            continue
        seen.add(url)
        snip = _strip(snippets[i]) if i < len(snippets) else ""
        results.append({"rank": len(results) + 1, "title": title, "url": url,
                        "snippet": snip, "engine": "duckduckgo"})
        if len(results) >= top_k:
            break
    return results


def _ddg_decode(href: str) -> str:
    if href.startswith("//"):
        href = "https:" + href
    parsed = urllib.parse.urlparse(href)
    qs = urllib.parse.parse_qs(parsed.query)
    if "uddg" in qs:
        return qs["uddg"][0]
    return href


# --------------------------------------------------------------------------- #
def _strip(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", s or "")).strip()


def _skip_url(url: str) -> bool:
    bad = ("google.com/search", "google.com/url", "youtube.com/results",
           "duckduckgo.com", "mojeek.com/", "/aclk?", "webcache.googleusercontent",
           "marginalia.nu", "ip2location.com", "marginalia-search.com",
           "/submit-site-to-marginalia", "github.com/MarginaliaSearch",
           "bing.com", "microsoft.com/", "go.microsoft.com")
    return any(b in url for b in bad)
