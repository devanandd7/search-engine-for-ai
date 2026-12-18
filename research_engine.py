import argparse
import asyncio
import base64
import difflib
import json
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import parse_qs, unquote, urljoin, urlparse, urlunparse

import httpx
import trafilatura
from bs4 import BeautifulSoup
from ddgs import DDGS

try:
    from markitdown import MarkItDown
except Exception:  # pragma: no cover
    MarkItDown = None

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )
}

# Wikimedia robot policy requires a descriptive User-Agent with contact info.
WIKI_HEADERS = {
    "User-Agent": "ResearchEngineBot/1.0 (local research tool; contact: research@example.org)"
}

MIN_TEXT_LENGTH = 200
IMAGE_SKIP_KEYWORDS = ("icon", "logo", "svg", "pixel")

DEFAULT_MAX_PAGES = 5
DEFAULT_MAX_IMAGES = 5
DEFAULT_MAX_CHARS = 15000  # per-article content limit (0 = unlimited)

PAGE_TIMEOUT = 8.0
JINA_TIMEOUT = 8.0
BING_TIMEOUT = 7.0
BING_NEWS_TIMEOUT = 7.0
WIKI_TIMEOUT = 6.0
DDGS_TIMEOUT = 5
SUGGEST_TIMEOUT = 4.0

# DDGS web backends: sab parallel me chalenge, jo block/fail ho wo baaki ko nahi rokta.
TEXT_BACKENDS = ("auto", "yahoo", "duckduckgo", "mojeek", "startpage")

RECENCY_WORDS = (
    "latest",
    "today",
    "current",
    "currently",
    "recent",
    "recently",
    "news",
    "update",
    "updates",
    "live",
    "trending",
    "breaking",
    "aaj",
    "abhi",
    "khabar",
    "samachar",
)

STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "for", "to", "and", "or", "is", "are",
    "was", "were", "be", "been", "being", "with", "by", "at", "from", "as", "it",
    "its", "this", "that", "these", "those", "what", "which", "who", "whom",
    "whose", "how", "why", "when", "where", "can", "could", "do", "does", "did",
    "will", "would", "should", "about", "into", "than", "then", "there", "here",
    "me", "my", "your", "you", "we", "our", "i", "he", "she", "they", "them",
    "his", "her", "their", "not", "no", "yes", "if", "but", "so", "very", "just",
    "also", "more", "most", "some", "any", "all", "one", "two", "best", "top",
    "latest", "update", "updates", "news", "today", "current", "recent",
}

BOILERPLATE_RE = re.compile(
    r"^\s*(?:continue reading|read more|read less|more for you|related articles?|"
    r"advertisement|share this|share on \w+.*|follow us.*|subscribe.*|sign in|"
    r"log in|discover the latest.*|stay on top of.*|find the best of.*|"
    r"click here.*|also read.*|recommended.*|trending.*|loading\.{0,3}|"
    r"enable javascript.*)\s*$",
    re.IGNORECASE,
)

SKIP_EXTENSIONS = (
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".mp4", ".mp3",
    ".zip", ".rar", ".exe", ".msi", ".css", ".js", ".xml",
)

CURRENT_YEAR = datetime.now().year


# ---------------------------------------------------------------- text helpers

def _clean_text(text: str) -> str:
    """Boilerplate lines aur junk punctuation lines hataata hai."""
    lines = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if stripped and BOILERPLATE_RE.match(stripped):
            continue
        if stripped and re.fullmatch(r"[;.,\-_*|~=]+", stripped):
            continue
        lines.append(line.rstrip())
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _clean_jina_text(text: str) -> str:
    """Jina Reader ke output se 'Title:/URL Source:' jaise metadata headers hataata hai."""
    text = (text or "").strip()
    if not text:
        return ""
    marker = "Markdown Content:"
    if marker in text:
        return _clean_text(text.split(marker, 1)[1].strip())
    lines = text.splitlines()
    while lines and (
        not lines[0].strip()
        or lines[0].startswith(
            (
                "Title:",
                "URL Source:",
                "Published Time:",
                "Description:",
                "Warning:",
            )
        )
    ):
        lines.pop(0)
    return _clean_text("\n".join(lines))


BLOCKED_PAGE_MARKERS = (
    "complete the security check",
    "verify you are not a robot",
    "verify that you are a human",
    "enable javascript and cookies to continue",
    "checking your browser",
    "attention required! | cloudflare",
    "just a moment...",
    "please enable cookies",
    "unusual traffic from your computer",
)


def _looks_blocked(text: str) -> bool:
    lowered = (text or "").lower()
    if len(lowered) > 1500:
        return False
    return any(marker in lowered for marker in BLOCKED_PAGE_MARKERS)


def _is_meaningful_content(text: str) -> bool:
    """Junk/empty pages (sirf menu ya 'Continue reading' ya bot-check) filter karta hai."""
    if not text or len(text) < 120:
        return False
    if _looks_blocked(text):
        return False
    words = re.findall(r"[A-Za-z0-9\u0900-\u097F]{2,}", text)
    return len(words) >= 20


def _query_tokens(text: str) -> set[str]:
    tokens = set()
    for token in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(token) < 2 or token in STOPWORDS:
            continue
        if re.fullmatch(r"(19|20)\d{2}", token):
            continue
        tokens.add(token)
    if not tokens:
        tokens = {
            t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) >= 2
        }
    return tokens


# ---------------------------------------------------------------- page extraction

def _extract_page(html: str, url: str) -> tuple[str, list[str], list[str], str, str]:
    """CPU-bound पार्सिंग (trafilatura + BeautifulSoup) अलग थ्रेड में।"""
    text = ""
    title = ""
    published = ""
    images: list[str] = []
    links: list[str] = []

    if not html:
        return text, images, links, title, published

    try:
        text = trafilatura.extract(html, url=url, include_comments=False) or ""
    except Exception:
        text = ""

    try:
        meta = trafilatura.extract_metadata(html, default_url=url)
        if meta is not None:
            title = (getattr(meta, "title", "") or "").strip()
            published = (getattr(meta, "date", "") or "").strip()
    except Exception:
        pass

    try:
        soup = BeautifulSoup(html, "html.parser")
        if not title and soup.title and soup.title.string:
            title = soup.title.string.strip()
        for img in soup.find_all("img", src=True):
            src = urljoin(url, img["src"])
            if src.startswith("http") and not any(
                x in src.lower() for x in IMAGE_SKIP_KEYWORDS
            ):
                images.append(src)
        for a in soup.find_all("a", href=True):
            href = urljoin(url, a["href"])
            if href.startswith("http"):
                links.append(href)
    except Exception:
        pass

    return _clean_text(text), images, links, re.sub(r"\s+", " ", title).strip(), published


YOUTUBE_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "youtu.be",
    "www.youtu.be",
}
MARKITDOWN_EXTENSIONS = (
    ".pdf",
    ".docx",
    ".pptx",
    ".xlsx",
    ".xls",
    ".csv",
    ".json",
    ".xml",
    ".epub",
    ".ipynb",
    ".rss",
    ".msg",
)


def _needs_markitdown(url: str) -> bool:
    try:
        parts = urlparse(url)
    except Exception:
        return False
    host = parts.netloc.lower()
    if host in YOUTUBE_HOSTS or host.endswith(".youtube.com"):
        return True
    return parts.path.lower().endswith(MARKITDOWN_EXTENSIONS)


def _convert_with_markitdown(source: str) -> tuple[str, str]:
    """MarkItDown se YouTube/PDF/Office/etc. ko clean Markdown me convert karta hai."""
    if MarkItDown is None:
        return "", ""
    try:
        result = MarkItDown().convert(source)
        text = _clean_text(getattr(result, "markdown", "") or "")
        title = (getattr(result, "title", "") or "").strip()
        return text, title
    except Exception:
        return "", ""


async def scrape_page(
    client: httpx.AsyncClient,
    url: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    fallback_title: str = "",
    fallback_published: str = "",
    source: str = "",
) -> dict:
    """एक वेबसाइट से क्लीन टेक्स्ट, इमेजेज़ और सब-लिंक्स निकालता है।"""
    # YouTube / PDF / Office / EPUB etc. ke liye MarkItDown
    if _needs_markitdown(url):
        md_text, md_title = await asyncio.to_thread(_convert_with_markitdown, url)
        if md_text:
            content = md_text if max_chars <= 0 else md_text[:max_chars]
            content = content.strip()
            return {
                "url": url,
                "title": md_title or fallback_title or "",
                "published": fallback_published or "",
                "source": source or "markitdown",
                "content": content,
                "content_chars": len(content),
                "page_images": [],
                "sub_links": [],
            }

    html = ""
    try:
        resp = await client.get(
            url, headers=HEADERS, follow_redirects=True, timeout=PAGE_TIMEOUT
        )
        html = resp.text if resp.status_code == 200 else ""
    except Exception:
        html = ""

    text, images, links, title, published = await asyncio.to_thread(
        _extract_page, html, url
    )

    # बैकअप: अगर साइट JS-heavy है या ब्लॉक हुई, तो फ्री Jina Reader यूज़ करें
    if len(text) < MIN_TEXT_LENGTH:
        try:
            jina = await client.get(f"https://r.jina.ai/{url}", timeout=JINA_TIMEOUT)
            jina_text = (
                _clean_jina_text(jina.text) if jina.status_code == 200 else ""
            )
            if len(jina_text) > len(text):
                text = jina_text
        except Exception:
            pass  # फ़ॉलबैक फेल हो तो जो टेक्स्ट पहले मिला वही रखें

    content = text if max_chars <= 0 else text[:max_chars]
    content = content.strip()

    return {
        "url": url,
        "title": title or fallback_title or "",
        "published": published or fallback_published or "",
        "source": source,
        "content": content,
        "content_chars": len(content),
        "page_images": list(dict.fromkeys(images))[:6],
        "sub_links": list(dict.fromkeys(links))[:8],
    }


# ---------------------------------------------------------------- query analysis

def _google_suggest(query: str) -> list[str]:
    try:
        resp = httpx.get(
            "https://suggestqueries.google.com/complete/search",
            params={"client": "firefox", "q": query},
            headers={"User-Agent": HEADERS["User-Agent"]},
            timeout=SUGGEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        payload = resp.json()
    except Exception:
        return []
    if isinstance(payload, list) and len(payload) > 1 and isinstance(payload[1], list):
        return [str(s).strip() for s in payload[1] if str(s).strip()]
    return []


def _close_suggestion(query: str, suggestions: list[str]) -> str | None:
    if not suggestions:
        return None
    top = suggestions[0]
    if not top or top.lower() == query.lower():
        return None
    if len(top) > len(query) * 1.6 + 5:
        return None
    ratio = difflib.SequenceMatcher(None, query.lower(), top.lower()).ratio()
    return top if ratio >= 0.85 else None


def _spell_suggest(query: str) -> str | None:
    """Typo fix ke liye Google Suggest; close spelling hi accept hoti hai."""
    suggestions = _google_suggest(query)
    if suggestions:
        return _close_suggestion(query, suggestions)

    # Pura query suggest nahi hua (common for multi-word typos):
    # pehle 2-3 words ka prefix correct karke baaki words jod do.
    words = query.split()
    if len(words) < 3:
        return None
    for n in (min(3, len(words) - 1), 2):
        if n < 2 or n >= len(words):
            continue
        prefix = " ".join(words[:n])
        rest = " ".join(words[n:])
        fixed_prefix = _close_suggestion(prefix, _google_suggest(prefix))
        if fixed_prefix:
            combined = f"{fixed_prefix} {rest}".strip()
            second = _close_suggestion(combined, _google_suggest(combined))
            return second or combined
    return None


def _analyze_query(query: str) -> dict:
    """Query intent: typo fix, recency detection, year detection, search query."""
    base = re.sub(r"\s+", " ", query).strip()
    lowered = base.lower()

    year_match = re.search(r"\b(19|20)\d{2}\b", lowered)
    year_in_query = year_match.group(0) if year_match else None
    has_recency_word = any(
        re.search(rf"\b{re.escape(word)}\b", lowered) for word in RECENCY_WORDS
    )

    if year_in_query:
        effective_year = int(year_in_query)
    elif has_recency_word:
        effective_year = CURRENT_YEAR
    else:
        effective_year = None

    strict_year = bool(year_in_query)
    wants_fresh = has_recency_word or effective_year == CURRENT_YEAR
    wants_news = has_recency_word or (
        year_in_query is not None and effective_year == CURRENT_YEAR
    )

    corrected = _spell_suggest(base)
    corrected_query = corrected or base
    search_query = corrected_query
    if (
        wants_fresh
        and effective_year is not None
        and str(effective_year) not in search_query
    ):
        search_query = f"{search_query} {effective_year}"

    tokens = _query_tokens(base) | _query_tokens(corrected_query)
    return {
        "query": base,
        "corrected_query": corrected,
        "search_query": search_query,
        "image_query": corrected_query,
        "query_tokens": tokens,
        "effective_year": effective_year,
        "strict_year": strict_year,
        "wants_fresh": wants_fresh,
        "wants_news": wants_news,
    }


# ---------------------------------------------------------------- search sources

def _normalize_url(url: str) -> str:
    try:
        parts = urlparse(url.strip())
        query_pairs = parse_qs(parts.query)
        kept = []
        for key, vals in query_pairs.items():
            if key.lower().startswith("utm_") or key.lower() in ("fbclid", "gclid"):
                continue
            for val in vals:
                kept.append(f"{key}={val}")
        query = "&".join(kept)
        path = parts.path.rstrip("/") or "/"
        return urlunparse(
            (parts.scheme.lower(), parts.netloc.lower(), path, "", query, "")
        )
    except Exception:
        return url.strip()


def _ddgs_backend_search(backend: str, query: str, max_results: int) -> list[dict]:
    """Ek DDGS backend se search; koi bhi error ho to khali list."""
    try:
        with DDGS(timeout=DDGS_TIMEOUT) as ddgs:
            results = list(ddgs.text(query, max_results=max_results, backend=backend))
    except Exception:
        return []
    out = []
    for r in results:
        href = r.get("href")
        if isinstance(href, str) and href.startswith("http"):
            out.append(
                {
                    "title": str(r.get("title") or "").strip(),
                    "href": href,
                    "body": str(r.get("body") or "").strip(),
                    "source": f"ddgs:{backend}",
                }
            )
    return out


def _decode_bing_href(href: str) -> str:
    """Bing ke redirect link (/ck/a?...) se असली URL निकालता है।"""
    if "bing.com/ck/a" not in href:
        return href
    try:
        query = parse_qs(urlparse(href).query)
        u = (query.get("u") or [""])[0]
        if u.startswith("a1"):
            raw = u[2:]
            raw += "=" * (-len(raw) % 4)
            decoded = base64.urlsafe_b64decode(raw).decode("utf-8", "ignore")
            if decoded.startswith("http"):
                return decoded
    except Exception:
        pass
    return href


def _bing_search(query: str, max_results: int) -> list[dict]:
    """Direct Bing HTML search (free, no key)."""
    try:
        resp = httpx.get(
            "https://www.bing.com/search",
            params={"q": query, "count": max(10, max_results)},
            headers={**HEADERS, "Accept-Language": "en-US,en;q=0.9"},
            follow_redirects=True,
            timeout=BING_TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        soup = BeautifulSoup(resp.text, "html.parser")
    except Exception:
        return []

    results: list[dict] = []
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a[href]")
        if not a:
            continue
        href = _decode_bing_href(a["href"])
        if not href.startswith("http") or "bing.com/ck/a" in href:
            continue
        snippet_el = li.select_one(".b_caption p") or li.select_one("p")
        snippet = snippet_el.get_text(" ", strip=True) if snippet_el else ""
        results.append(
            {
                "title": a.get_text(" ", strip=True),
                "href": href,
                "body": snippet,
                "source": "bing",
            }
        )
        if len(results) >= max_results:
            break
    return results


def _decode_bing_news_link(link: str) -> str:
    """Bing News RSS apiclick link se actual article URL nikalta hai."""
    link = (link or "").strip()
    if link.startswith("http") and "bing.com/news/apiclick" not in link:
        return link
    try:
        params = parse_qs(urlparse(link).query)
        target = (params.get("url") or [""])[0]
        if target.startswith("http"):
            return target
    except Exception:
        pass
    return ""


def _bing_news_rss(query: str, max_results: int) -> list[dict]:
    """Bing News RSS se latest/current news articles."""
    try:
        resp = httpx.get(
            "https://www.bing.com/news/search",
            params={"q": query, "format": "RSS"},
            headers={**HEADERS, "Accept-Language": "en-US,en;q=0.9"},
            follow_redirects=True,
            timeout=BING_NEWS_TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        root = ET.fromstring(resp.content)
    except Exception:
        return []

    results: list[dict] = []
    for item in root.findall(".//item")[:max_results]:
        title = (item.findtext("title") or "").strip()
        target = _decode_bing_news_link(item.findtext("link") or "")
        if not title or not target:
            continue
        description = item.findtext("description") or ""
        description = re.sub(r"<[^>]+>", " ", description)
        description = re.sub(r"\s+", " ", description).strip()
        results.append(
            {
                "title": title,
                "href": target,
                "body": description,
                "published": (item.findtext("pubDate") or "").strip(),
                "source": "bing-news",
            }
        )
    return results


def _wiki_search(query: str, limit: int = 2) -> list[dict]:
    """Wikipedia API se reliable content (history/science/people/etc. ke liye)."""
    try:
        resp = httpx.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "generator": "search",
                "gsrsearch": query,
                "gsrlimit": limit,
                "prop": "extracts|info",
                "inprop": "url",
                "explaintext": 1,
                "exintro": 1,
                "exlimit": "max",
                "redirects": 1,
                "format": "json",
            },
            headers=WIKI_HEADERS,
            timeout=WIKI_TIMEOUT,
        )
        if resp.status_code != 200:
            return []
        payload = resp.json()
    except Exception:
        return []

    pages = list(((payload.get("query") or {}).get("pages") or {}).values())
    pages.sort(key=lambda p: p.get("index") or 999)
    results = []
    for page in pages:
        title = (page.get("title") or "").strip()
        url = (page.get("fullurl") or "").strip()
        intro = (page.get("extract") or "").strip()
        if not title or not url.startswith("http"):
            continue
        results.append(
            {
                "title": title,
                "href": url,
                "body": intro[:400],
                "source": "wikipedia",
            }
        )
    return results


def _wiki_extract_from_url(url: str) -> tuple[str, str]:
    """Wikipedia URL se clean plain-text extract (HTML/Jina junk ke bajaye)."""
    try:
        parts = urlparse(url)
        host = parts.netloc.lower()
        if not host.endswith(".wikipedia.org") or "/wiki/" not in parts.path:
            return "", ""
        title = unquote(parts.path.split("/wiki/", 1)[1]).split("#", 1)[0]
        title = title.replace("_", " ").strip()
        if not title:
            return "", ""
        lang = host.split(".")[0]
        resp = httpx.get(
            f"https://{lang}.wikipedia.org/w/api.php",
            params={
                "action": "query",
                "titles": title,
                "prop": "extracts",
                "explaintext": 1,
                "exlimit": "max",
                "redirects": 1,
                "format": "json",
            },
            headers=WIKI_HEADERS,
            timeout=WIKI_TIMEOUT,
        )
        if resp.status_code != 200:
            return "", ""
        pages = list(((resp.json().get("query") or {}).get("pages") or {}).values())
        if not pages:
            return "", ""
        page = pages[0]
        return (page.get("title") or title), (page.get("extract") or "")
    except Exception:
        return "", ""


def _images_sync(query: str, max_images: int) -> list[str]:
    """Direct image URLs (DDGS images)."""
    try:
        with DDGS(timeout=DDGS_TIMEOUT) as ddgs:
            image_results = list(ddgs.images(query, max_results=max_images))
    except Exception:
        image_results = []
    return [
        img["image"]
        for img in image_results
        if isinstance(img.get("image"), str)
        and img["image"].startswith("http")
        and not img["image"].startswith(("data:", "blob:"))
    ]


def _merge_candidates(results: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for cand in results:
        href = (cand.get("href") or "").strip()
        if not href.startswith("http"):
            continue
        key = _normalize_url(href)
        if key not in merged:
            merged[key] = dict(cand)
            continue
        existing = merged[key]
        if len(cand.get("body") or "") > len(existing.get("body") or ""):
            existing["body"] = cand.get("body") or ""
        if not existing.get("title") and cand.get("title"):
            existing["title"] = cand["title"]
        if not existing.get("published") and cand.get("published"):
            existing["published"] = cand["published"]
        if not existing.get("extract") and cand.get("extract"):
            existing["extract"] = cand["extract"]
        sources = existing.setdefault(
            "sources", [existing.get("source") or ""]
        )
        if cand.get("source") and cand["source"] not in sources:
            sources.append(cand["source"])
    return list(merged.values())


def _collect_web_candidates(
    search_query: str, info: dict, max_pages: int
) -> list[dict]:
    """Saare web sources parallel me: DDGS backends, Bing, Wikipedia, Bing News RSS."""
    max_results = max(8, max_pages * 2)
    tasks = []

    with ThreadPoolExecutor(max_workers=9) as pool:
        for backend in TEXT_BACKENDS:
            tasks.append(
                pool.submit(_ddgs_backend_search, backend, search_query, max_results)
            )
        tasks.append(pool.submit(_bing_search, search_query, max_results))
        tasks.append(pool.submit(_wiki_search, search_query, 2))
        if info.get("wants_news"):
            tasks.append(pool.submit(_bing_news_rss, search_query, max_results))

        raw: list[dict] = []
        for future in tasks:
            try:
                raw.extend(future.result() or [])
            except Exception:
                continue
    return _merge_candidates(raw)


def _score_candidate(cand: dict, info: dict) -> float:
    title = (cand.get("title") or "").lower()
    body = (cand.get("body") or "").lower()
    href = (cand.get("href") or "").lower()
    text = f"{title} {body} {href}"
    words = set(re.findall(r"[a-z0-9]+", text))
    title_words = set(re.findall(r"[a-z0-9]+", title))
    tokens = info["query_tokens"]
    overlap = len(tokens & words) / max(1, len(tokens)) if tokens else 0.0
    title_overlap = (
        len(tokens & title_words) / max(1, len(tokens)) if tokens else 0.0
    )
    score = overlap * 6.0 + title_overlap * 3.0

    year = info.get("effective_year")
    if year is not None:
        year_str = str(year)
        if year_str in title or year_str in body or year_str in href:
            score += 3.0
        elif year_str in str(cand.get("published") or ""):
            score += 2.5
        else:
            score -= 0.5

    source = cand.get("source") or ""
    if source == "bing-news":
        score += 1.5
    elif source == "wikipedia":
        score += 0.8

    host = urlparse(cand.get("href") or "").netloc.lower()
    if host.endswith((".gov", ".gov.in", ".nic.in", ".edu", ".ac.in")):
        score += 1.5
    if cand.get("published"):
        score += 0.5
    return score


SKIP_HOSTS = ()

BAD_TITLE_PREFIXES = (
    "checking your browser",
    "just a moment",
    "attention required",
    "access denied",
    "403 forbidden",
    "404 not found",
    "page not found",
    "complete the security check",
)


def _clean_title(title: str, fallback: str = "") -> str:
    title = re.sub(r"\s+", " ", title or "").strip()
    lowered = title.lower()
    if not title or len(title) < 3 or any(
        lowered.startswith(bad) for bad in BAD_TITLE_PREFIXES
    ):
        return re.sub(r"\s+", " ", fallback or "").strip() or title
    return title


def _select_candidates(candidates: list[dict], info: dict, max_pages: int) -> list[dict]:
    scored = []
    for cand in candidates:
        href = cand.get("href") or ""
        host = urlparse(href).netloc.lower()
        if any(host == h or host.endswith("." + h) for h in SKIP_HOSTS):
            continue
        path = urlparse(href).path.lower()
        if path.endswith(SKIP_EXTENSIONS):
            continue
        if "bing.com/news/apiclick" in href:
            continue
        cand["pre_score"] = _score_candidate(cand, info)
        scored.append(cand)
    scored.sort(key=lambda c: c.get("pre_score", 0), reverse=True)
    limit = max(max_pages * 3, 8)
    limit = min(limit, 14)
    return scored[:limit]


async def _scrape_candidate(
    client: httpx.AsyncClient, cand: dict, max_chars: int
) -> dict | None:
    """Chosen candidate ko scrape karta hai (ya Wikipedia extract direct use karta hai)."""
    url = cand["href"]
    extract = (cand.get("extract") or "").strip()
    if len(extract) >= MIN_TEXT_LENGTH:
        content = extract if max_chars <= 0 else extract[:max_chars]
        content = _clean_text(content)
        return {
            "url": url,
            "title": cand.get("title") or "",
            "published": cand.get("published") or "",
            "source": cand.get("source") or "",
            "content": content,
            "content_chars": len(content),
            "page_images": [],
            "sub_links": [],
            "_candidate": cand,
        }

    host = urlparse(url).netloc.lower()
    if host.endswith(".wikipedia.org"):
        wiki_title, wiki_text = await asyncio.to_thread(_wiki_extract_from_url, url)
        wiki_text = _clean_text(wiki_text)
        if len(wiki_text) >= MIN_TEXT_LENGTH:
            content = wiki_text if max_chars <= 0 else wiki_text[:max_chars]
            return {
                "url": url,
                "title": wiki_title or cand.get("title") or "",
                "published": cand.get("published") or "",
                "source": cand.get("source") or "wikipedia",
                "content": content,
                "content_chars": len(content),
                "page_images": [],
                "sub_links": [],
                "_candidate": cand,
            }

    article = await scrape_page(
        client,
        url,
        max_chars,
        fallback_title=cand.get("title") or "",
        fallback_published=cand.get("published") or "",
        source=cand.get("source") or "",
    )
    if not article.get("title"):
        article["title"] = cand.get("title") or ""
    if not article.get("published"):
        article["published"] = cand.get("published") or ""
    article["_candidate"] = cand
    return article


def _finalize_articles(
    scraped: list[dict], info: dict, max_pages: int, max_chars: int
) -> list[dict]:
    """Content relevance/freshness score + junk/stale filter + sorting."""
    tokens = info["query_tokens"]
    year = info.get("effective_year")
    strict_year = bool(info.get("strict_year"))

    accepted: list[dict] = []
    relaxed: list[dict] = []

    for article in scraped:
        if not article:
            continue
        cand = article.pop("_candidate", {}) or {}
        article["title"] = _clean_title(
            article.get("title") or "", cand.get("title") or ""
        )
        content = article.get("content") or ""
        content_source = "page"
        if not _is_meaningful_content(content):
            # Blocked/JS pages ke liye search snippet fallback (title + snippet)
            snippet = _clean_text(
                f"{article.get('title') or ''}\n\n{cand.get('body') or ''}"
            )
            if _is_meaningful_content(snippet) and len(
                re.findall(r"[A-Za-z0-9\u0900-\u097F]{2,}", snippet)
            ) >= 15:
                content = snippet if max_chars <= 0 else snippet[:max_chars]
                content_source = "snippet"
                article["content"] = content
                article["content_chars"] = len(content)
            else:
                continue
        article["content_source"] = content_source

        url = article.get("url") or ""
        title = article.get("title") or ""
        published = str(article.get("published") or "")
        text_lower = f"{title} {content} {published} {url}".lower()
        words = set(re.findall(r"[a-z0-9]+", text_lower))
        title_words = set(re.findall(r"[a-z0-9]+", title.lower()))
        overlap = (
            len(tokens & words) / max(1, len(tokens)) if tokens else 0.0
        )
        title_overlap = (
            len(tokens & title_words) / max(1, len(tokens)) if tokens else 0.0
        )
        if tokens and overlap == 0:
            continue

        year_ok = True
        if year is not None:
            year_ok = str(year) in text_lower

        score = overlap * 6.0 + title_overlap * 3.0
        if year is not None and year_ok:
            score += 3.0
        source = article.get("source") or cand.get("source") or ""
        if source == "bing-news":
            score += 1.5
        elif source == "wikipedia":
            score += 0.8
        host = urlparse(url).netloc.lower()
        if host.endswith((".gov", ".gov.in", ".nic.in", ".edu", ".ac.in")):
            score += 1.5
        if published:
            score += 0.5
        if url and any(tok in url.lower() for tok in tokens):
            score += 0.3
        article["score"] = round(score, 2)

        if strict_year and year is not None and not year_ok:
            relaxed.append(article)
        else:
            accepted.append(article)

    accepted.sort(key=lambda a: (a.get("score", 0), a.get("content_chars", 0)), reverse=True)
    relaxed.sort(key=lambda a: (a.get("score", 0), a.get("content_chars", 0)), reverse=True)

    if not accepted and relaxed:
        accepted = relaxed
    return accepted[:max_pages]


# ---------------------------------------------------------------- main API

async def research_topic(
    query: str,
    max_pages: int = DEFAULT_MAX_PAGES,
    max_images: int = DEFAULT_MAX_IMAGES,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict:
    """Query samajhkar relevant sources collect karta hai.

    - Typo correction + recency/year intent detection
    - Parallel sources: DDGS auto/yahoo/duckduckgo/mojeek/startpage + Bing + Wikipedia (+ Bing News RSS)
    - Relevance + freshness scoring/filtering, clean content, max_chars customizable
    """
    info = await asyncio.to_thread(_analyze_query, query)

    web_task = asyncio.to_thread(
        _collect_web_candidates, info["search_query"], info, max_pages
    )
    image_task = asyncio.to_thread(
        _images_sync, info["image_query"], max_images
    )
    candidates, direct_images = await asyncio.gather(web_task, image_task)

    selected = _select_candidates(candidates, info, max_pages)

    async with httpx.AsyncClient() as client:
        scraped = await asyncio.gather(
            *(_scrape_candidate(client, cand, max_chars) for cand in selected)
        )

    articles = _finalize_articles(list(scraped), info, max_pages, max_chars)

    return {
        "query": query,
        "search_query": info["search_query"],
        "corrected_query": info["corrected_query"],
        "wants_fresh": info["wants_fresh"],
        "effective_year": info["effective_year"],
        "max_chars": max_chars,
        "direct_images": direct_images,
        "articles": articles,
    }


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        # Windows console (cp1252) पर Unicode प्रिंट करते समय crash न हो
        sys.stdout.reconfigure(encoding="utf-8")

    parser = argparse.ArgumentParser(description="Search & scrape research results.")
    parser.add_argument(
        "query",
        nargs="?",
        default="ISRO Gaganyaan latest mission update",
        help="Search query",
    )
    parser.add_argument(
        "--pages", type=int, default=DEFAULT_MAX_PAGES, help="Max pages to scrape"
    )
    parser.add_argument(
        "--images", type=int, default=DEFAULT_MAX_IMAGES, help="Max direct images"
    )
    parser.add_argument(
        "--chars",
        type=int,
        default=DEFAULT_MAX_CHARS,
        help="Max characters per article (0 = unlimited)",
    )
    args = parser.parse_args()

    data = asyncio.run(
        research_topic(args.query, args.pages, args.images, args.chars)
    )
    print(json.dumps(data, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
