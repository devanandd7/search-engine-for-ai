"""Local web GUI for research_engine.py.

Run:  python gui.py
Opens http://127.0.0.1:8765 in the default browser.
"""

import asyncio
import base64
import html
import json
import os
import re
import socket
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

from research_engine import (
    DEFAULT_MAX_CHARS,
    DEFAULT_MAX_PAGES,
    research_topic,
    scrape_page as scrape_web_page,
)

try:
    from markitdown import MarkItDown
except Exception:  # pragma: no cover
    MarkItDown = None

BASE_DIR = Path(__file__).resolve().parent
RESULTS_DIR = BASE_DIR / "results"
UPLOADS_DIR = BASE_DIR / "uploads"
HOST = "127.0.0.1"
DEFAULT_PORT = 8765


# ---------------------------------------------------------------- helpers

def _slugify(query: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", query.lower()).strip("-")
    return slug[:48] or "search"


def _clamp_int(value, default: int, lo: int, hi: int) -> int:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, num))


def build_markdown(data: dict) -> str:
    """research_topic() ke result ko readable Markdown me convert karta hai."""
    lines: list[str] = []
    lines.append(f"# Research: {data.get('query', '')}")
    lines.append("")
    lines.append(f"_Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}_")
    source_mode = data.get("source_mode") or "search"
    if source_mode != "search":
        lines.append("")
        lines.append(f"_Mode: Direct {source_mode} (MarkItDown conversion)_")
    if data.get("search_query") and data.get("search_query") != data.get("query"):
        lines.append("")
        lines.append(f"_Search query: {data['search_query']}_")
    lines.append("")

    # Direct images
    direct_images = data.get("direct_images") or []
    if direct_images or source_mode == "search":
        lines.append(f"## Direct Images ({len(direct_images)})")
        lines.append("")
        if direct_images:
            for idx, img in enumerate(direct_images, 1):
                lines.append(f"![Direct image {idx}]({img})")
                lines.append("")
        else:
            lines.append("_No direct images found._")
            lines.append("")

    # Articles
    articles = data.get("articles") or []
    lines.append(f"## Articles ({len(articles)})")
    lines.append("")
    if not articles:
        lines.append("_No articles scraped._")
        lines.append("")

    for idx, art in enumerate(articles, 1):
        url = art.get("url", "")
        title = (art.get("title") or "").strip() or url
        lines.append(f"### {idx}. {title}")
        lines.append("")
        if url.startswith("http"):
            lines.append(f"**Source:** [{url}]({url})")
        else:
            lines.append(f"**Source:** {url or 'local content'}")
        meta_bits = []
        if art.get("published"):
            meta_bits.append(f"Published: {art['published']}")
        if art.get("content_chars") is not None:
            meta_bits.append(f"Chars: {art['content_chars']}")
        if art.get("score") is not None:
            meta_bits.append(f"Relevance score: {art['score']}")
        if meta_bits:
            lines.append("")
            lines.append(" · ".join(meta_bits))
        lines.append("")

        page_images = art.get("page_images") or []
        if page_images:
            lines.append("**Page images:**")
            lines.append("")
            for img_idx, img in enumerate(page_images, 1):
                lines.append(f"- ![Page image {img_idx}]({img})")
            lines.append("")

        content = (art.get("content") or "").strip()
        lines.append("#### Content")
        lines.append("")
        if content:
            for para in re.split(r"\n\s*\n", content):
                para = para.strip()
                if para:
                    lines.append(para)
                    lines.append("")
        else:
            lines.append("_No content extracted._")
            lines.append("")

        sub_links = art.get("sub_links") or []
        if sub_links:
            lines.append("#### Sub-links")
            lines.append("")
            for link in sub_links:
                lines.append(f"- [{link}]({link})")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def save_result_files(query: str, data: dict, markdown: str) -> dict:
    """JSON aur Markdown dono ko results/ folder me save karta hai."""
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    base = f"{_slugify(query)}-{time.strftime('%Y%m%d-%H%M%S')}"
    json_path = RESULTS_DIR / f"{base}.json"
    suffix = 2
    while json_path.exists() or (RESULTS_DIR / f"{base}.md").exists():
        base = f"{_slugify(query)}-{time.strftime('%Y%m%d-%H%M%S')}-{suffix}"
        json_path = RESULTS_DIR / f"{base}.json"
        suffix += 1
    md_path = RESULTS_DIR / f"{base}.md"

    json_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    md_path.write_text(markdown, encoding="utf-8")
    return {
        "paths": {"json": str(json_path), "md": str(md_path)},
        "filenames": {"json": json_path.name, "md": md_path.name},
    }


def list_saved_results(limit: int = 40) -> list[dict]:
    """results/ folder ki saved .md files ki list (latest first)."""
    if not RESULTS_DIR.is_dir():
        return []
    md_files = sorted(
        RESULTS_DIR.glob("*.md"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    items: list[dict] = []
    for md_path in md_files[:limit]:
        title = md_path.stem
        try:
            first_line = md_path.read_text(encoding="utf-8").splitlines()[0]
            if first_line.startswith("# "):
                title = first_line[2:].strip()
        except (OSError, IndexError):
            pass
        items.append(
            {
                "name": md_path.name,
                "title": title,
                "has_json": md_path.with_suffix(".json").exists(),
                "modified": time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(md_path.stat().st_mtime)
                ),
            }
        )
    return items


def render_preview_page(markdown_text: str, filename: str) -> str:
    """Saved .md file ko nicely formatted, organized HTML preview page me render karta hai."""
    title = filename
    for line in markdown_text.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            break
    data_json = json.dumps(markdown_text, ensure_ascii=False).replace("</", "<\\/")
    return (
        PREVIEW_HTML.replace("__MARKDOWN_JS__", MARKDOWN_JS)
        .replace("__TITLE_JSON__", json.dumps(title, ensure_ascii=False))
        .replace("__FILENAME__", html.escape(filename))
        .replace("__MARKDOWN_DATA__", data_json)
    )


# ---------------------------------------------------------------- direct file/URL conversion (MarkItDown)

MARKITDOWN_UPLOAD_ACCEPT = (
    ".pdf,.docx,.pptx,.xlsx,.xls,.csv,.json,.xml,.html,.htm,.txt,.md,"
    ".epub,.zip,.ipynb,.rss,.msg,.jpg,.jpeg,.png,.webp,.gif,.bmp,.tif,.tiff,"
    ".mp3,.wav,.m4a,.ogg,.flac"
)
MARKITDOWN_URL_EXTS = (
    ".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".csv", ".json", ".xml",
    ".epub", ".ipynb", ".rss", ".msg", ".txt", ".md", ".html", ".htm",
)
YOUTUBE_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be",
}


def _sanitize_upload_name(name: str) -> str:
    name = Path(name or "upload").name.replace("\\", "_")
    name = re.sub(r"[^A-Za-z0-9._\-\u0900-\u097F]+", "_", name).strip("._") or "upload"
    if len(name) > 120:
        stem, ext = os.path.splitext(name)
        name = stem[:100] + ext
    return name


def markitdown_convert(source: str) -> tuple[str, str]:
    """MarkItDown se kisi bhi supported file/URL ko Markdown me convert karta hai."""
    if MarkItDown is None:
        raise RuntimeError(
            "MarkItDown installed nahi hai. Run: python -m pip install --user 'markitdown[all]'"
        )
    result = MarkItDown().convert(str(source))
    text = (getattr(result, "markdown", "") or "").strip()
    title = (getattr(result, "title", "") or "").strip()
    return text, title


def _direct_article(
    url: str, title: str, content: str, max_chars: int, source: str
) -> dict:
    content = (content or "").strip()
    stored = content if max_chars <= 0 else content[:max_chars]
    return {
        "url": url,
        "title": title or url,
        "published": "",
        "source": source,
        "content": stored,
        "content_chars": len(stored),
        "page_images": [],
        "sub_links": [],
        "content_source": "markitdown",
    }


def _save_direct_result(
    query: str,
    articles: list[dict],
    full_text: str,
    source_mode: str,
    max_chars: int,
) -> dict:
    data = {
        "query": query,
        "search_query": query,
        "corrected_query": None,
        "wants_fresh": False,
        "effective_year": None,
        "max_chars": max_chars,
        "source_mode": source_mode,
        "direct_images": [],
        "articles": articles,
    }
    markdown = build_markdown(data)
    saved = save_result_files(query, data, markdown)
    full_text = (full_text or "").strip()
    if full_text:
        stem = Path(saved["paths"]["json"]).stem
        try:
            (RESULTS_DIR / f"{stem}-full.txt").write_text(full_text, encoding="utf-8")
        except OSError:
            pass
    return {
        "data": data,
        "markdown": markdown,
        "files": saved["paths"],
        "filenames": saved["filenames"],
    }


# ---------------------------------------------------------------- Groq AI analysis

GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"


def _load_env_file() -> dict:
    values: dict[str, str] = {}
    env_path = BASE_DIR / ".env"
    try:
        if env_path.is_file():
            for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                raw = line.strip()
                if not raw or raw.startswith("#") or "=" not in raw:
                    continue
                key, val = raw.split("=", 1)
                values[key.strip()] = val.strip().strip('"').strip("'")
    except OSError:
        pass
    return values


def _get_groq_key() -> str:
    env_values = _load_env_file()
    # User ke .env me typo 'QROQ_API_KEY' bhi ho sakta hai - dono support hain.
    for name in ("GROQ_API_KEY", "QROQ_API_KEY"):
        if env_values.get(name):
            return env_values[name]
    return os.environ.get("GROQ_API_KEY", "") or os.environ.get("QROQ_API_KEY", "")


def _get_groq_model() -> str:
    env_values = _load_env_file()
    return (
        env_values.get("GROQ_MODEL")
        or os.environ.get("GROQ_MODEL")
        or DEFAULT_GROQ_MODEL
    )


GROQ_FINAL_SYSTEM = (
    "You are a precise research assistant. You will get scraped source data / notes "
    "for a user's search query. Using ONLY the given sources, write a clean, "
    "well-organized, informative Markdown report.\n"
    "Rules:\n"
    "- Start with '## Summary' (3-5 sentence overview).\n"
    "- Then '## Key Points' with specific facts, dates, numbers as bullets.\n"
    "- Then '## Details' with short thematic sub-sections if useful.\n"
    "- Cite facts inline as [1](url), [2](url) matching the SOURCE URLs.\n"
    "- If sources conflict or something important is missing, say so briefly.\n"
    "- End with '## Sources' numbered list of used URLs.\n"
    "- Reply in the same language/style as the user's query (English, Hindi or Hinglish).\n"
    "- Keep it factual, no invented info, max ~500 words."
)

GROQ_MAP_SYSTEM = (
    "You are a precise research assistant summarizing one part of a longer document "
    "or transcript. Extract all important facts, names, dates, numbers and claims as "
    "concise bullet points. No preamble, no conclusion. Use the same language as the "
    "user query. Max ~140 words."
)

ANALYSIS_DIRECT_LIMIT = 28000
ANALYSIS_CHUNK_CHARS = 7000
ANALYSIS_CHUNK_OVERLAP = 400
ANALYSIS_MAP_WORKERS = 3


def _groq_chat(
    messages: list[dict],
    max_completion_tokens: int = 2048,
    reasoning_effort: str = "medium",
    temperature: float = 0.3,
    timeout: float = 90.0,
) -> tuple[str, str]:
    key = _get_groq_key()
    if not key:
        raise RuntimeError(
            "Groq API key nahi mili. .env me GROQ_API_KEY (ya QROQ_API_KEY) daalo."
        )
    model = _get_groq_model()
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "top_p": 1,
        "max_completion_tokens": max_completion_tokens,
        "reasoning_effort": reasoning_effort,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            resp = httpx.post(
                GROQ_API_URL, headers=headers, json=payload, timeout=timeout
            )
        except Exception as exc:  # noqa: BLE001
            last_error = RuntimeError(f"Groq API request failed: {exc}")
            time.sleep(1.5 * (attempt + 1))
            continue

        if resp.status_code == 429 or resp.status_code >= 500:
            last_error = RuntimeError(
                f"Groq API error {resp.status_code}: {resp.text[:160]}"
            )
            time.sleep(2.0 * (attempt + 1))
            continue

        if resp.status_code != 200:
            message = resp.text[:200]
            try:
                message = (resp.json().get("error") or {}).get("message") or message
            except Exception:
                pass
            raise RuntimeError(f"Groq API error {resp.status_code}: {message}")

        body = resp.json()
        choice = (body.get("choices") or [{}])[0]
        text = ((choice.get("message") or {}).get("content") or "").strip()
        if not text:
            last_error = RuntimeError("Groq se empty response mila.")
            time.sleep(1.0)
            continue
        return text, body.get("model") or model
    raise last_error or RuntimeError("Groq API failed")


def _prepare_analysis_input(
    query: str, data: dict, full_text: str | None = None
) -> tuple[str, list[dict]]:
    meta: list[dict] = []
    if full_text and full_text.strip():
        for idx, art in enumerate(data.get("articles") or [], 1):
            meta.append(
                {
                    "index": idx,
                    "title": art.get("title") or art.get("url") or query,
                    "url": art.get("url") or "",
                    "published": art.get("published") or "",
                }
            )
        if not meta:
            meta.append({"index": 1, "title": query, "url": "", "published": ""})
        return full_text.strip(), meta

    parts: list[str] = []
    for art in data.get("articles") or []:
        content = (art.get("content") or "").strip()
        if not content:
            continue
        idx = len(meta) + 1
        title = art.get("title") or art.get("url") or f"Source {idx}"
        url = art.get("url") or ""
        meta.append(
            {
                "index": idx,
                "title": title,
                "url": url,
                "published": art.get("published") or "",
            }
        )
        block = [f"--- SOURCE [{idx}] ---", f"Title: {title}", f"URL: {url}"]
        if art.get("published"):
            block.append(f"Published: {art['published']}")
        block.extend(["Content:", content])
        parts.append("\n".join(block))
    return "\n\n".join(parts), meta


def _sources_block(meta: list[dict]) -> str:
    lines = []
    for item in meta:
        entry = f"[{item['index']}] {item['title']}"
        if item.get("url"):
            entry += f" — {item['url']}"
        if item.get("published"):
            entry += f" (published: {item['published']})"
        lines.append(entry)
    return "\n".join(lines) or f"[1] {meta[0]['title'] if meta else 'source'}"


def _split_text_chunks(text: str, chunk_chars: int, overlap: int = 0) -> list[str]:
    text = (text or "").strip()
    if not text:
        return []
    if len(text) <= chunk_chars:
        return [text]
    chunks: list[str] = []
    start = 0
    n = len(text)
    while start < n:
        end = min(n, start + chunk_chars)
        if end < n:
            window = text[start:end]
            br = max(
                window.rfind("\n\n"),
                window.rfind("\n"),
                window.rfind(". "),
                window.rfind("। "),
            )
            if br > chunk_chars * 0.5:
                end = start + br + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= n:
            break
        next_start = end - overlap
        if next_start <= start:
            next_start = end
        start = next_start
    return chunks


def analyze_with_groq(
    query: str, data: dict, full_text: str | None = None
) -> dict:
    """Groq se analysis; long content/transcript ke liye chunked map-reduce."""
    if not _get_groq_key():
        raise RuntimeError(
            "Groq API key nahi mili. .env me GROQ_API_KEY (ya QROQ_API_KEY) daalo."
        )
    source_text, meta = _prepare_analysis_input(query, data, full_text)
    if not source_text:
        raise RuntimeError("Analyse karne ke liye content nahi hai.")
    sources = _sources_block(meta)

    # Short content: single direct call
    if len(source_text) <= ANALYSIS_DIRECT_LIMIT:
        messages = [
            {"role": "system", "content": GROQ_FINAL_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"Search query: {query}\n\nSOURCES:\n{sources}\n\n"
                    f"RESEARCH SOURCES:\n{source_text}"
                ),
            },
        ]
        text, model = _groq_chat(
            messages, max_completion_tokens=2048, reasoning_effort="medium"
        )
        return {"analysis": text, "model": model, "chunks": 1}

    # Long content/file/transcript: chunk -> map notes -> reduce -> final report
    chunks = _split_text_chunks(
        source_text, ANALYSIS_CHUNK_CHARS, ANALYSIS_CHUNK_OVERLAP
    )
    total = len(chunks)

    def map_chunk(item: tuple[int, str]) -> tuple[int, str, str | None]:
        idx, chunk = item
        messages = [
            {"role": "system", "content": GROQ_MAP_SYSTEM},
            {
                "role": "user",
                "content": (
                    f"User query: {query}\n\nDocument part {idx}/{total}:\n\n{chunk}"
                ),
            },
        ]
        try:
            note, _ = _groq_chat(
                messages,
                max_completion_tokens=900,
                reasoning_effort="low",
                timeout=75.0,
            )
            return idx, note, None
        except Exception as exc:  # noqa: BLE001
            return idx, "", str(exc)

    mapped = []
    with ThreadPoolExecutor(max_workers=ANALYSIS_MAP_WORKERS) as pool:
        for item in pool.map(map_chunk, list(enumerate(chunks, 1))):
            mapped.append(item)
    mapped.sort(key=lambda r: r[0])

    notes: list[str] = []
    map_errors: list[str] = []
    for idx, note, err in mapped:
        if err:
            map_errors.append(f"part {idx}: {err}")
            continue
        notes.append(f"[Part {idx}/{total}]\n{note}")
    if not notes:
        raise RuntimeError(
            "Groq chunk analysis failed: "
            + "; ".join(map_errors[:2] or ["unknown error"])
        )

    notes_text = "\n\n".join(notes)
    reduce_round = 0
    while len(notes_text) > 42000 and reduce_round < 3:
        batches = _split_text_chunks(notes_text, 24000, 0)

        def reduce_batch(pair: tuple[int, str]) -> str:
            bidx, batch = pair
            messages = [
                {
                    "role": "system",
                    "content": (
                        "You are a precise research assistant. Combine these notes into "
                        "a compact, information-dense summary preserving key facts, names, "
                        "numbers and dates. Use the same language as the query."
                    ),
                },
                {
                    "role": "user",
                    "content": f"User query: {query}\n\nNotes batch {bidx}:\n\n{batch}",
                },
            ]
            text, _ = _groq_chat(
                messages,
                max_completion_tokens=1200,
                reasoning_effort="low",
                timeout=75.0,
            )
            return f"[Reduced batch {bidx}]\n{text}"

        with ThreadPoolExecutor(max_workers=ANALYSIS_MAP_WORKERS) as pool:
            notes_text = "\n\n".join(
                pool.map(reduce_batch, list(enumerate(batches, 1)))
            )
        reduce_round += 1

    final_user = (
        f"Search query: {query}\n\nSOURCES:\n{sources}\n\n"
        f"CHUNK NOTES (from the full document/transcript, in order):\n{notes_text}"
    )
    messages = [
        {"role": "system", "content": GROQ_FINAL_SYSTEM},
        {"role": "user", "content": final_user},
    ]
    text, model = _groq_chat(
        messages, max_completion_tokens=2048, reasoning_effort="medium"
    )
    return {"analysis": text, "model": model, "chunks": total}


# ---------------------------------------------------------------- server

class ResearchHandler(BaseHTTPRequestHandler):
    server_version = "ResearchEngineGUI/1.0"

    def log_message(self, format, *args):  # noqa: A002 - silence default logs
        pass

    def _send_bytes(self, status: int, body: bytes, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _serve_preview(self, name: str) -> None:
        """results/<name>.md ko readable HTML preview page ke roop me serve karta hai."""
        if (
            not name
            or "/" in name
            or "\\" in name
            or ".." in name
            or not name.lower().endswith(".md")
        ):
            self._send_json(400, {"error": "Invalid file name."})
            return
        target = (RESULTS_DIR / name).resolve()
        try:
            if target.parent != RESULTS_DIR.resolve() or not target.is_file():
                self._send_json(404, {"error": "Markdown file not found."})
                return
            md_text = target.read_text(encoding="utf-8")
        except OSError as exc:
            self._send_json(500, {"error": f"Could not read file: {exc}"})
            return
        page = render_preview_page(md_text, name)
        self._send_bytes(200, page.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send_bytes(
                200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8"
            )
        elif path == "/api/results":
            self._send_json(200, {"results": list_saved_results()})
        elif path.startswith("/preview/"):
            self._serve_preview(unquote(path[len("/preview/"):]))
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self):  # noqa: N802
        if self.path not in ("/api/search", "/api/analyze", "/api/url", "/api/files"):
            self._send_json(404, {"error": "Not found"})
            return

        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length > 220 * 1024 * 1024:
            self._send_json(413, {"error": "Request too large."})
            return
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            self._send_json(400, {"error": "Invalid JSON body."})
            return

        if self.path == "/api/analyze":
            self._handle_analyze(payload)
        elif self.path == "/api/url":
            self._handle_url(payload)
        elif self.path == "/api/files":
            self._handle_files(payload)
        else:
            self._handle_search(payload)

    def _handle_search(self, payload: dict) -> None:
        query = str(payload.get("query", "")).strip()
        if not query:
            self._send_json(400, {"error": "Query khali hai - kuch topic likho."})
            return

        max_pages = _clamp_int(payload.get("max_pages"), DEFAULT_MAX_PAGES, 1, 10)
        max_images = _clamp_int(payload.get("max_images"), 5, 1, 20)
        max_chars = _clamp_int(payload.get("max_chars"), DEFAULT_MAX_CHARS, 0, 500000)

        try:
            data = asyncio.run(research_topic(query, max_pages, max_images, max_chars))
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": f"Search failed: {exc}"})
            return

        markdown = build_markdown(data)
        try:
            saved = save_result_files(query, data, markdown)
        except OSError as exc:
            self._send_json(500, {"error": f"File save failed: {exc}"})
            return

        self._send_json(
            200,
            {
                "data": data,
                "markdown": markdown,
                "files": saved["paths"],
                "filenames": saved["filenames"],
            },
        )

    def _handle_analyze(self, payload: dict) -> None:
        json_file = str(payload.get("json_file", "")).strip()
        if (
            not json_file
            or "/" in json_file
            or "\\" in json_file
            or ".." in json_file
            or not json_file.lower().endswith(".json")
        ):
            self._send_json(400, {"error": "Invalid json_file."})
            return
        target = (RESULTS_DIR / json_file).resolve()
        try:
            if target.parent != RESULTS_DIR.resolve() or not target.is_file():
                self._send_json(404, {"error": "Result JSON file nahi mili."})
                return
            data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            self._send_json(500, {"error": f"Result load nahi hua: {exc}"})
            return

        query = str(payload.get("query") or data.get("query") or "").strip()
        full_path = target.with_name(target.stem + "-full.txt")
        full_text = ""
        try:
            if full_path.is_file():
                full_text = full_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            full_text = ""
        try:
            result = analyze_with_groq(query, data, full_text=full_text)
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, {"error": str(exc)})
            return

        ai_body = result["analysis"]
        chunks = result.get("chunks") or 1
        chunk_note = f" · Chunks: {chunks}" if chunks > 1 else ""
        ai_md = (
            f"# AI Analysis: {query}\n\n"
            f"_Model: {result['model']} · Generated: {time.strftime('%Y-%m-%d %H:%M:%S')}{chunk_note}_\n\n"
            f"{ai_body}\n"
        )
        ai_path = target.with_name(target.stem + "-ai.md")
        try:
            ai_path.write_text(ai_md, encoding="utf-8")
        except OSError as exc:
            self._send_json(500, {"error": f"AI file save failed: {exc}"})
            return

        self._send_json(
            200,
            {
                "analysis": ai_body,
                "markdown": ai_md,
                "model": result["model"],
                "chunks": chunks,
                "files": {"ai": str(ai_path)},
                "filenames": {"ai": ai_path.name},
            },
        )

    def _handle_url(self, payload: dict) -> None:
        url = str(payload.get("url", "")).strip()
        max_chars = _clamp_int(
            payload.get("max_chars"), DEFAULT_MAX_CHARS, 0, 2000000
        )
        if not re.match(r"^https?://", url, re.IGNORECASE):
            self._send_json(400, {"error": "Valid http(s) URL do."})
            return
        parts = urlparse(url)
        host = parts.netloc.lower()
        is_youtube = host in YOUTUBE_HOSTS or host.endswith(".youtube.com")
        is_special = is_youtube or parts.path.lower().endswith(MARKITDOWN_URL_EXTS)
        content = ""
        title = ""
        try:
            if is_special:
                content, title = markitdown_convert(url)
            else:
                async def _fetch_article() -> dict:
                    async with httpx.AsyncClient() as client:
                        return await scrape_web_page(client, url, 0)

                try:
                    article = asyncio.run(_fetch_article())
                    content = (article.get("content") or "").strip()
                    title = article.get("title") or ""
                except Exception:
                    content = ""
                if len(content) < 120:
                    md_text, md_title = markitdown_convert(url)
                    if len(md_text) > len(content):
                        content, title = md_text, md_title or title
        except Exception as exc:  # noqa: BLE001
            self._send_json(500, {"error": f"URL convert failed: {exc}"})
            return

        content = content.strip()
        if not content:
            self._send_json(422, {"error": "Is URL se koi content nahi mila."})
            return
        title = title or url
        article = _direct_article(url, title, content, max_chars, "url")
        try:
            saved = _save_direct_result(title, [article], content, "url", max_chars)
        except OSError as exc:
            self._send_json(500, {"error": f"File save failed: {exc}"})
            return
        self._send_json(200, saved)

    def _handle_files(self, payload: dict) -> None:
        files = payload.get("files")
        max_chars = _clamp_int(
            payload.get("max_chars"), DEFAULT_MAX_CHARS, 0, 2000000
        )
        if not isinstance(files, list) or not files:
            self._send_json(400, {"error": "Koi file nahi mili."})
            return
        try:
            UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._send_json(500, {"error": f"Uploads folder create failed: {exc}"})
            return

        articles: list[dict] = []
        full_parts: list[str] = []
        errors: list[str] = []
        total_bytes = 0
        stamp = time.strftime("%Y%m%d-%H%M%S")

        for idx, item in enumerate(files[:12], 1):
            if not isinstance(item, dict):
                continue
            raw_name = str(item.get("name") or f"file-{idx}")
            data_b64 = str(item.get("data") or "")
            if data_b64.startswith("data:") and "," in data_b64:
                data_b64 = data_b64.split(",", 1)[1]
            try:
                blob = base64.b64decode(data_b64)
            except Exception:
                errors.append(f"{raw_name}: invalid file data")
                continue
            if not blob:
                errors.append(f"{raw_name}: empty file")
                continue
            if len(blob) > 60 * 1024 * 1024:
                errors.append(f"{raw_name}: 60MB limit se bada hai")
                continue
            total_bytes += len(blob)
            if total_bytes > 150 * 1024 * 1024:
                errors.append(f"{raw_name}: total upload limit cross")
                break

            safe_name = _sanitize_upload_name(raw_name)
            stored_path = UPLOADS_DIR / f"{stamp}-{idx}-{safe_name}"
            try:
                stored_path.write_bytes(blob)
                md_text, md_title = markitdown_convert(str(stored_path))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{raw_name}: {exc}")
                continue
            md_text = (md_text or "").strip()
            if not md_text:
                errors.append(f"{raw_name}: content nahi nikla")
                continue
            title = md_title or Path(raw_name).stem
            articles.append(
                _direct_article(
                    f"uploads/{stored_path.name}", title, md_text, max_chars, "upload"
                )
            )
            full_parts.append(f"# {title}\n\nSource file: {raw_name}\n\n{md_text}")

        if not articles:
            self._send_json(
                422,
                {"error": "Files convert nahi hui: " + "; ".join(errors[:5])},
            )
            return

        first = files[0] if isinstance(files[0], dict) else {}
        first_name = str(first.get("name") or "upload")
        query = (
            Path(first_name).stem
            if len(articles) == 1
            else f"Uploaded files ({len(articles)})"
        )
        full_text = "\n\n---\n\n".join(full_parts)
        try:
            saved = _save_direct_result(query, articles, full_text, "file", max_chars)
        except OSError as exc:
            self._send_json(500, {"error": f"File save failed: {exc}"})
            return
        saved["errors"] = errors
        self._send_json(200, saved)


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def find_free_port(start: int) -> int:
    for port in range(start, start + 50):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((HOST, port))
                return port
            except OSError:
                continue
    raise RuntimeError("No free port found.")


# ---------------------------------------------------------------- frontend

# Shared Markdown -> HTML renderer (INDEX_HTML aur PREVIEW_HTML dono me use hota hai).
MARKDOWN_JS = r"""
  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function renderInline(text) {
    var t = escapeHtml(text);
    t = t.replace(/`([^`]+)`/g, '<code>$1</code>');
    t = t.replace(/!\[([^\]]*)\]\((https?:\/\/[^\s)]+)\)/g, '<a class="img-link" href="$2" target="_blank" rel="noopener noreferrer"><img alt="$1" src="$2" loading="lazy"></a>');
    t = t.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    t = t.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
    t = t.replace(/(^|[\s(])_([^_\n]+)_(?=$|[\s).,;:!?])/g, '$1<em>$2</em>');
    return t;
  }

  function splitTableRow(line) {
    var s = line.trim();
    if (s.charAt(0) === '|') s = s.slice(1);
    if (s.charAt(s.length - 1) === '|') s = s.slice(0, -1);
    return s.split('|').map(function (c) { return c.trim(); });
  }

  function isTableSeparator(line) {
    return /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(line);
  }

  function parseAlign(cell) {
    var l = cell.charAt(0) === ':';
    var r = cell.charAt(cell.length - 1) === ':';
    if (l && r) return 'center';
    if (r) return 'right';
    if (l) return 'left';
    return '';
  }

  function renderMarkdown(md) {
    var lines = String(md).replace(/\r\n?/g, '\n').split('\n');
    var out = [];
    var para = [];
    var i = 0;

    function flushPara() {
      if (para.length) {
        out.push('<p>' + para.map(renderInline).join('<br>') + '</p>');
        para = [];
      }
    }

    while (i < lines.length) {
      var raw = lines[i];
      var line = raw.trim();

      if (/^```/.test(line)) {
        flushPara();
        i++;
        var code = [];
        while (i < lines.length && !/^```/.test(lines[i].trim())) {
          code.push(escapeHtml(lines[i]));
          i++;
        }
        i++;
        out.push('<pre><code>' + code.join('\n') + '</code></pre>');
        continue;
      }

      if (!line) { flushPara(); i++; continue; }

      var h = line.match(/^(#{1,4})\s+(.*)$/);
      if (h) {
        flushPara();
        var lvl = h[1].length;
        out.push('<h' + lvl + '>' + renderInline(h[2]) + '</h' + lvl + '>');
        i++;
        continue;
      }

      if (/^(-{3,}|\*{3,})$/.test(line)) {
        flushPara();
        out.push('<hr>');
        i++;
        continue;
      }

      if (line.indexOf('|') !== -1 && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
        flushPara();
        var header = splitTableRow(line);
        var alignCells = splitTableRow(lines[i + 1]);
        var aligns = header.map(function (_, idx) { return parseAlign(alignCells[idx] || ''); });
        var table = '<div class="table-wrap"><table><thead><tr>';
        header.forEach(function (cell, idx) {
          var style = aligns[idx] ? ' style="text-align:' + aligns[idx] + '"' : '';
          table += '<th' + style + '>' + renderInline(cell) + '</th>';
        });
        table += '</tr></thead><tbody>';
        i += 2;
        while (i < lines.length && lines[i].trim() !== '' && lines[i].indexOf('|') !== -1) {
          var cells = splitTableRow(lines[i]);
          table += '<tr>';
          for (var ci = 0; ci < header.length; ci++) {
            var cellStyle = aligns[ci] ? ' style="text-align:' + aligns[ci] + '"' : '';
            table += '<td' + cellStyle + '>' + renderInline(cells[ci] || '') + '</td>';
          }
          table += '</tr>';
          i++;
        }
        table += '</tbody></table></div>';
        out.push(table);
        continue;
      }

      if (/^!\[[^\]]*\]\(https?:\/\/[^\s)]+\)$/.test(line)) {
        flushPara();
        out.push('<figure>' + renderInline(line) + '</figure>');
        i++;
        continue;
      }

      if (/^[-*]\s+/.test(line)) {
        flushPara();
        out.push('<ul>');
        while (i < lines.length && /^\s*[-*]\s+/.test(lines[i])) {
          out.push('<li>' + renderInline(lines[i].replace(/^\s*[-*]\s+/, '')) + '</li>');
          i++;
        }
        out.push('</ul>');
        continue;
      }

      if (/^\d+\.\s+/.test(line)) {
        flushPara();
        out.push('<ol>');
        while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
          out.push('<li>' + renderInline(lines[i].replace(/^\s*\d+\.\s+/, '')) + '</li>');
          i++;
        }
        out.push('</ol>');
        continue;
      }

      if (/^>\s?/.test(line)) {
        flushPara();
        var quote = [];
        while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
          quote.push(lines[i].trim().replace(/^>\s?/, ''));
          i++;
        }
        out.push('<blockquote><p>' + quote.map(renderInline).join('<br>') + '</p></blockquote>');
        continue;
      }

      para.push(line);
      i++;
    }
    flushPara();
    return out.join('\n');
  }
"""

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Research Engine GUI</title>
<style>
  :root {
    --bg: #f1f5f9;
    --card: #ffffff;
    --text: #0f172a;
    --muted: #64748b;
    --border: #e2e8f0;
    --accent: #4f46e5;
    --accent-dark: #4338ca;
    --accent-soft: #eef2ff;
    --good: #059669;
    --bad: #dc2626;
    --radius: 16px;
    --shadow: 0 6px 24px rgba(15, 23, 42, 0.07);
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; padding: 0; }
  body {
    font-family: "Segoe UI", system-ui, -apple-system, Roboto, Arial, sans-serif;
    background:
      radial-gradient(900px 400px at 10% -10%, #e0e7ff 0%, transparent 60%),
      radial-gradient(800px 400px at 100% 0%, #ccfbf1 0%, transparent 55%),
      var(--bg);
    color: var(--text);
    min-height: 100vh;
    line-height: 1.5;
  }
  .app { max-width: 1020px; margin: 0 auto; padding: 28px 18px 60px; }
  header { margin-bottom: 18px; }
  .brand { display: flex; align-items: center; gap: 14px; }
  .logo {
    width: 48px; height: 48px; border-radius: 14px;
    background: linear-gradient(135deg, #4f46e5, #0ea5e9);
    color: #fff; font-weight: 800; font-size: 22px;
    display: grid; place-items: center;
    box-shadow: 0 8px 20px rgba(79, 70, 229, 0.35);
  }
  h1 { margin: 0; font-size: 24px; letter-spacing: -0.02em; }
  .sub { margin: 2px 0 0; color: var(--muted); font-size: 13.5px; }

  .card {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: var(--radius);
    box-shadow: var(--shadow);
    padding: 18px;
    margin-bottom: 16px;
  }
  .hidden { display: none !important; }

  .search-row { display: flex; gap: 10px; }
  .search-row input[type="text"] {
    flex: 1; min-width: 0;
    font-size: 15.5px; padding: 13px 15px;
    border: 1.5px solid var(--border); border-radius: 12px;
    outline: none; background: #f8fafc; color: var(--text);
    transition: border-color 0.15s, background 0.15s, box-shadow 0.15s;
  }
  .search-row input[type="text"]:focus {
    border-color: var(--accent); background: #fff;
    box-shadow: 0 0 0 4px rgba(79, 70, 229, 0.12);
  }
  .btn {
    border: none; cursor: pointer; font-weight: 600; font-size: 14.5px;
    padding: 12px 20px; border-radius: 12px;
    background: linear-gradient(135deg, var(--accent), #6366f1);
    color: #fff; transition: transform 0.08s, filter 0.15s, opacity 0.15s;
    white-space: nowrap;
  }
  .btn:hover { filter: brightness(1.06); }
  .btn:active { transform: translateY(1px); }
  .btn:disabled { opacity: 0.55; cursor: not-allowed; }
  .btn.secondary {
    background: var(--accent-soft); color: var(--accent-dark);
    border: 1px solid #c7d2fe; padding: 9px 14px; font-size: 13.5px;
  }
  .btn.secondary:hover { background: #e0e7ff; }

  .options-row {
    display: flex; flex-wrap: wrap; align-items: center; gap: 14px;
    margin-top: 13px; padding-top: 13px; border-top: 1px dashed var(--border);
    color: var(--muted); font-size: 13px;
  }
  .options-row label { display: inline-flex; align-items: center; gap: 7px; }
  .options-row input[type="number"] {
    width: 82px; padding: 6px 8px; border: 1px solid var(--border);
    border-radius: 8px; font-size: 13px; color: var(--text); background: #f8fafc;
  }
  .samples { display: flex; flex-wrap: wrap; align-items: center; gap: 7px; margin-left: auto; }
  .chip {
    border: 1px solid var(--border); background: #f8fafc; color: #334155;
    font-size: 12px; padding: 5px 10px; border-radius: 999px; cursor: pointer;
    transition: background 0.15s, border-color 0.15s;
  }
  .chip:hover { background: var(--accent-soft); border-color: #c7d2fe; color: var(--accent-dark); }

  .upload-card { border-style: dashed; border-width: 1.5px; }
  .upload-head { display: flex; flex-wrap: wrap; align-items: baseline; gap: 8px; margin-bottom: 10px; }
  .upload-title { font-weight: 700; font-size: 14.5px; }
  .upload-row { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
  input[type="file"] {
    flex: 1; min-width: 220px; font-size: 13px; color: var(--muted);
    padding: 8px 10px; border: 1px solid var(--border); border-radius: 10px;
    background: #f8fafc; max-width: 100%;
  }
  input[type="file"]::file-selector-button {
    border: none; border-radius: 8px; padding: 7px 12px; margin-right: 10px;
    background: var(--accent-soft); color: var(--accent-dark); font-weight: 600;
    cursor: pointer;
  }

  .loading { display: flex; align-items: center; gap: 14px; }
  .spinner {
    width: 30px; height: 30px; border-radius: 50%;
    border: 3.5px solid #e0e7ff; border-top-color: var(--accent);
    animation: spin 0.8s linear infinite; flex: 0 0 auto;
  }
  @keyframes spin { to { transform: rotate(360deg); } }
  .muted { color: var(--muted); font-size: 13px; }

  .error {
    border-color: #fecaca; background: #fef2f2; color: #991b1b;
    font-size: 14px; white-space: pre-wrap; word-break: break-word;
  }

  .result-head { display: flex; flex-wrap: wrap; align-items: center; gap: 14px; justify-content: space-between; }
  .stats { display: flex; flex-wrap: wrap; gap: 10px; }
  .stat {
    background: #f8fafc; border: 1px solid var(--border); border-radius: 12px;
    padding: 8px 14px; display: flex; flex-direction: column; min-width: 92px;
  }
  .stat-num { font-size: 18px; font-weight: 700; color: var(--text); line-height: 1.2; }
  .stat span:last-child { font-size: 11.5px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
  .actions { display: flex; flex-wrap: wrap; gap: 8px; }

  .tabs-card { padding: 0; overflow: hidden; }
  .tabs {
    display: flex; flex-wrap: wrap; gap: 4px; padding: 10px 12px 0;
    border-bottom: 1px solid var(--border); background: #f8fafc;
  }
  .tab {
    border: 1px solid transparent; border-bottom: none;
    background: transparent; color: var(--muted); font-weight: 600; font-size: 13.5px;
    padding: 10px 15px; border-radius: 10px 10px 0 0; cursor: pointer;
  }
  .tab:hover { color: var(--text); }
  .tab.active {
    background: #fff; color: var(--accent-dark);
    border-color: var(--border); position: relative; top: 1px;
  }
  .tab-panel { padding: 20px 22px; }
  .raw {
    margin: 0; font-family: ui-monospace, "Cascadia Code", Consolas, monospace;
    font-size: 12.5px; line-height: 1.55; white-space: pre-wrap;
    word-break: break-word; max-height: 70vh; overflow: auto;
    background: #0f172a; color: #e2e8f0; border-radius: 0;
  }
  #panel-md, #panel-json { padding: 18px 20px; }

  .md-body { font-size: 14.5px; overflow-wrap: anywhere; }
  .md-body h1 { font-size: 23px; margin: 0 0 4px; letter-spacing: -0.02em; }
  .md-body h2 {
    font-size: 18px; margin: 26px 0 12px; padding-bottom: 7px;
    border-bottom: 1px solid var(--border);
  }
  .md-body h3 {
    font-size: 15.5px; margin: 24px 0 8px; padding: 10px 12px;
    background: var(--accent-soft); border-left: 4px solid var(--accent);
    border-radius: 8px; word-break: break-word;
  }
  .md-body h4 { font-size: 13px; margin: 16px 0 6px; color: var(--accent-dark); text-transform: uppercase; letter-spacing: 0.05em; }
  .md-body p { margin: 8px 0; }
  .md-body a { color: var(--accent-dark); word-break: break-all; }
  .md-body img { border-radius: 10px; border: 1px solid var(--border); background: #f8fafc; }
  .md-body figure { display: inline-block; margin: 0 10px 10px 0; vertical-align: top; }
  .md-body figure img { max-height: 170px; max-width: 250px; object-fit: cover; display: block; }
  .md-body li img { max-height: 92px; max-width: 160px; object-fit: cover; vertical-align: middle; margin: 4px 0; display: block; }
  .md-body ul, .md-body ol { margin: 8px 0; padding-left: 22px; }
  .md-body li { margin: 5px 0; }
  .md-body blockquote {
    margin: 10px 0; padding: 8px 14px; border-left: 4px solid #94a3b8;
    background: #f8fafc; border-radius: 0 8px 8px 0; color: #334155;
  }
  .md-body code {
    background: #eef2ff; color: #3730a3; padding: 1px 5px;
    border-radius: 5px; font-size: 0.9em;
    font-family: ui-monospace, Consolas, monospace;
  }
  .md-body pre {
    background: #0f172a; color: #e2e8f0; padding: 14px;
    border-radius: 10px; overflow: auto; font-size: 12.5px;
  }
  .md-body pre code { background: transparent; color: inherit; padding: 0; }
  .md-body hr { border: none; border-top: 1px solid var(--border); margin: 18px 0; }
  .md-body em { color: var(--muted); }
  .md-body .img-link { display: inline-block; }
  .md-body .table-wrap { overflow-x: auto; margin: 12px 0; }
  .md-body table { border-collapse: collapse; width: 100%; font-size: 13px; }
  .md-body th, .md-body td { border: 1px solid var(--border); padding: 7px 10px; text-align: left; vertical-align: top; }
  .md-body thead th { background: #f1f5f9; font-weight: 600; }

  .saved-card { font-size: 13px; }
  .saved-title { font-weight: 700; margin-bottom: 8px; }
  .saved-row { display: flex; align-items: center; gap: 9px; margin: 6px 0; }
  .tag {
    font-size: 10.5px; font-weight: 700; letter-spacing: 0.04em;
    padding: 3px 8px; border-radius: 6px; flex: 0 0 auto;
  }
  .tag.md { background: #dcfce7; color: #166534; }
  .tag.json { background: #e0e7ff; color: #3730a3; }
  .saved-row code {
    font-family: ui-monospace, Consolas, monospace; font-size: 12px;
    color: #334155; background: #f8fafc; border: 1px solid var(--border);
    padding: 4px 8px; border-radius: 7px; word-break: break-all; flex: 1; min-width: 0;
  }
  a.btn { text-decoration: none; display: inline-block; text-align: center; }
  .saved-list { display: flex; flex-direction: column; gap: 8px; }
  .saved-item {
    display: flex; align-items: center; justify-content: space-between; gap: 12px;
    padding: 9px 12px; border: 1px solid var(--border); border-radius: 10px;
    background: #f8fafc;
  }
  .saved-item-meta { min-width: 0; }
  .saved-item-title { font-weight: 600; font-size: 13.5px; color: var(--text); word-break: break-word; }
  .saved-item .muted { font-size: 12px; }
  .saved-item a.btn { flex: 0 0 auto; padding: 7px 12px; font-size: 12.5px; }

  @media (max-width: 640px) {
    .app { padding: 16px 12px 40px; }
    .search-row { flex-direction: column; }
    .samples { margin-left: 0; }
    .tab-panel { padding: 14px; }
  }
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="brand">
      <div class="logo">R</div>
      <div>
        <h1>Research Engine</h1>
        <p class="sub">Search topic, paste a URL, or upload files → Markdown preview + JSON + AI Analysis</p>
      </div>
    </div>
  </header>

  <form id="searchForm" class="card search-card" autocomplete="off">
    <div class="search-row">
      <input id="query" type="text" placeholder="Search topic ya question likho... ya direct URL paste karo (YouTube / PDF / webpage)" autofocus>
      <button id="searchBtn" class="btn" type="submit">Search</button>
    </div>
    <div class="options-row">
      <label>Max pages <input id="maxPages" type="number" min="1" max="10" value="5"></label>
      <label>Max images <input id="maxImages" type="number" min="1" max="20" value="5"></label>
      <label>Max chars/article <input id="maxChars" type="number" min="0" max="500000" step="1000" value="15000" title="0 = unlimited"></label>
      <div class="samples">
        <span>Try:</span>
        <button type="button" class="chip" data-q="ISRO Gaganyaan latest mission update">ISRO Gaganyaan</button>
        <button type="button" class="chip" data-q="FastAPI vs Django 2026">FastAPI vs Django</button>
        <button type="button" class="chip" data-q="AI agents latest news">AI agents news</button>
      </div>
    </div>
  </form>

  <div class="card upload-card">
    <div class="upload-head">
      <span class="upload-title">Ya direct file upload karo</span>
      <span class="muted">PDF, DOCX, PPTX, XLSX/XLS, CSV, JSON, XML, HTML, TXT, MD, EPUB, ZIP, IPYNB, RSS, MSG, images, audio — MarkItDown se convert honge</span>
    </div>
    <div class="upload-row">
      <input type="file" id="fileInput" multiple accept=".pdf,.docx,.pptx,.xlsx,.xls,.csv,.json,.xml,.html,.htm,.txt,.md,.epub,.zip,.ipynb,.rss,.msg,.jpg,.jpeg,.png,.webp,.gif,.bmp,.tif,.tiff,.mp3,.wav,.m4a,.ogg,.flac">
      <button id="uploadBtn" class="btn" type="button">Upload &amp; Convert</button>
    </div>
    <div class="muted" style="margin-top:9px;">URL bhi daal sakte ho — search box me YouTube / PDF / docs / webpage ka direct link paste karke Search dabao.</div>
  </div>

  <div id="loading" class="card loading hidden">
    <div class="spinner"></div>
    <div>
      <strong id="loadingTitle">Searching &amp; scraping...</strong>
      <div class="muted" id="loadingText"></div>
    </div>
  </div>

  <div id="errorBox" class="card error hidden"></div>

  <section id="result" class="hidden">
    <div class="card result-head">
      <div class="stats">
        <div class="stat"><span class="stat-num" id="statArticles">0</span><span>Articles</span></div>
        <div class="stat"><span class="stat-num" id="statImages">0</span><span>Direct images</span></div>
        <div class="stat"><span class="stat-num" id="statChars">0</span><span>Content chars</span></div>
        <div class="stat"><span class="stat-num" id="statTime">0s</span><span>Time taken</span></div>
      </div>
      <div class="actions">
        <button id="dlMd" class="btn secondary" type="button">Download .md</button>
        <button id="dlJson" class="btn secondary" type="button">Download .json</button>
        <button id="dlAi" class="btn secondary" type="button">Download AI .md</button>
      </div>
    </div>

    <div class="card tabs-card">
      <div class="tabs" role="tablist">
        <button class="tab active" data-tab="preview" type="button">Markdown Preview</button>
        <button class="tab" data-tab="ai" type="button">AI Analysis</button>
        <button class="tab" data-tab="md" type="button">Markdown Source</button>
        <button class="tab" data-tab="json" type="button">JSON Response</button>
      </div>
      <div id="panel-preview" class="tab-panel md-body"></div>
      <div id="panel-ai" class="tab-panel md-body hidden"></div>
      <pre id="panel-md" class="tab-panel raw hidden"></pre>
      <pre id="panel-json" class="tab-panel raw hidden"></pre>
    </div>

    <div class="card saved-card">
      <div class="saved-title">Saved files (results/ folder)</div>
      <div class="saved-row"><span class="tag md">MD</span><code id="pathMd"></code><a id="previewMd" class="btn secondary" href="#" target="_blank" rel="noopener">Open Preview ↗</a></div>
      <div class="saved-row"><span class="tag json">JSON</span><code id="pathJson"></code></div>
      <div class="saved-row"><span class="tag md">AI</span><code id="pathAi">AI analysis pending...</code></div>
    </div>
  </section>

  <div class="card saved-list-card">
    <div class="saved-title">Saved Markdown Previews <span class="muted">— results/ folder</span></div>
    <div id="savedList" class="saved-list"><div class="muted">Loading...</div></div>
  </div>
</div>

<script>
(function () {
  'use strict';

  var state = {
    md: '',
    json: '',
    query: '',
    analysis: '',
    aiFilename: '',
    filenames: { md: 'result.md', json: 'result.json' }
  };

  function $(id) { return document.getElementById(id); }

__MARKDOWN_JS__

  // ---------- UI helpers ----------
  function setTab(name) {
    var tabs = document.querySelectorAll('.tab');
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].classList.toggle('active', tabs[i].getAttribute('data-tab') === name);
    }
    $('panel-preview').classList.toggle('hidden', name !== 'preview');
    $('panel-ai').classList.toggle('hidden', name !== 'ai');
    $('panel-md').classList.toggle('hidden', name !== 'md');
    $('panel-json').classList.toggle('hidden', name !== 'json');
  }

  function showLoading(queryText, titleText) {
    $('loadingTitle').textContent = titleText || 'Searching & scraping...';
    $('loadingText').textContent = queryText;
    $('loading').classList.remove('hidden');
  }

  function isDirectUrl(text) {
    var t = (text || '').trim();
    if (!t || /\s/.test(t)) return false;
    return (
      /^https?:\/\/\S+$/i.test(t) ||
      /^www\.\S+\.\S+/i.test(t) ||
      /^youtu\.be\/\S+/i.test(t) ||
      /^(www\.|m\.)?(youtube\.com)\/\S+/i.test(t)
    );
  }
  function hideLoading() { $('loading').classList.add('hidden'); }

  function showError(msg) {
    $('errorBox').textContent = msg;
    $('errorBox').classList.remove('hidden');
  }
  function hideError() { $('errorBox').classList.add('hidden'); }

  function setBusy(busy) {
    $('searchBtn').disabled = busy;
    $('searchBtn').textContent = busy ? 'Searching...' : 'Search';
  }

  function download(filename, content, mime) {
    if (!content) return;
    var blob = new Blob([content], { type: mime + ';charset=utf-8' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
  }

  // ---------- Result rendering ----------
  function renderResult(res, elapsedMs) {
    var data = res.data || {};
    var md = res.markdown || '';
    var jsonText = JSON.stringify(data, null, 2);

    state.md = md;
    state.json = jsonText;
    state.query = data.query || '';
    state.analysis = '';
    state.aiFilename = '';
    if (res.filenames) state.filenames = res.filenames;

    var articles = data.articles || [];
    var images = data.direct_images || [];
    var chars = 0;
    for (var i = 0; i < articles.length; i++) {
      chars += (articles[i].content || '').length;
    }

    $('statArticles').textContent = articles.length;
    $('statImages').textContent = images.length;
    $('statChars').textContent = chars.toLocaleString();
    $('statTime').textContent = (elapsedMs / 1000).toFixed(1) + 's';

    $('panel-preview').innerHTML = renderMarkdown(md);
    $('panel-md').textContent = md;
    $('panel-json').textContent = jsonText;

    var files = res.files || {};
    $('pathMd').textContent = files.md || '';
    $('pathJson').textContent = files.json || '';
    $('pathAi').textContent = 'AI analysis pending...';
    var aiMsg = chars > 20000
      ? 'Long content (' + chars.toLocaleString() + ' chars) — chunked Groq analysis chal raha hai, thoda time lagega...'
      : 'Groq AI se research data analyse ho raha hai... thoda wait karo (10-20 sec).';
    $('panel-ai').innerHTML = '';
    var aiPending = document.createElement('p');
    aiPending.className = 'muted';
    aiPending.textContent = aiMsg;
    $('panel-ai').appendChild(aiPending);

    var previewLink = $('previewMd');
    if (state.filenames.md) {
      previewLink.href = '/preview/' + encodeURIComponent(state.filenames.md);
      previewLink.classList.remove('hidden');
    } else {
      previewLink.classList.add('hidden');
    }

    $('result').classList.remove('hidden');
    setTab('preview');
    $('result').scrollIntoView({ behavior: 'smooth', block: 'start' });
    loadSavedResults();
    runAiAnalysis();
  }

  // ---------- Groq AI analysis ----------
  async function runAiAnalysis() {
    var panel = $('panel-ai');
    var jsonFile = state.filenames.json || '';
    if (!jsonFile) return;
    try {
      var resp = await fetch('/api/analyze', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ json_file: jsonFile, query: state.query })
      });
      var body = await resp.json().catch(function () { return null; });
      if (!resp.ok) {
        throw new Error((body && body.error) || ('Groq error ' + resp.status));
      }
      state.analysis = body.markdown || body.analysis || '';
      state.aiFilename = (body.filenames || {}).ai || '';
      panel.innerHTML = renderMarkdown(state.analysis);
      $('pathAi').textContent = (body.files || {}).ai || '';
      loadSavedResults();
    } catch (err) {
      panel.innerHTML = '';
      var p = document.createElement('p');
      p.className = 'muted';
      p.textContent = 'AI analysis available nahi: ' + (err && err.message ? err.message : String(err));
      panel.appendChild(p);
      $('pathAi').textContent = 'AI analysis failed';
    }
  }

  // ---------- Saved results list ----------
  async function loadSavedResults() {
    var list = $('savedList');
    try {
      var resp = await fetch('/api/results');
      if (!resp.ok) return;
      var body = await resp.json();
      var items = (body && body.results) || [];
      list.innerHTML = '';
      if (!items.length) {
        var empty = document.createElement('div');
        empty.className = 'muted';
        empty.textContent = 'Abhi koi saved result nahi. Search karke dekho.';
        list.appendChild(empty);
        return;
      }
      for (var i = 0; i < items.length; i++) {
        var item = items[i];
        var row = document.createElement('div');
        row.className = 'saved-item';

        var meta = document.createElement('div');
        meta.className = 'saved-item-meta';
        var titleEl = document.createElement('div');
        titleEl.className = 'saved-item-title';
        titleEl.textContent = item.title || item.name;
        var sub = document.createElement('div');
        sub.className = 'muted';
        sub.textContent = item.modified + ' · ' + item.name;
        meta.appendChild(titleEl);
        meta.appendChild(sub);

        var link = document.createElement('a');
        link.className = 'btn secondary';
        link.target = '_blank';
        link.rel = 'noopener';
        link.href = '/preview/' + encodeURIComponent(item.name);
        link.textContent = 'Preview ↗';

        row.appendChild(meta);
        row.appendChild(link);
        list.appendChild(row);
      }
    } catch (e) {
      list.innerHTML = '';
      var err = document.createElement('div');
      err.className = 'muted';
      err.textContent = 'Saved results load nahi ho paaye.';
      list.appendChild(err);
    }
  }

  // ---------- Events ----------
  $('searchForm').addEventListener('submit', async function (e) {
    e.preventDefault();
    var query = $('query').value.trim();
    if (!query) {
      showError('Query khali hai - kuch topic likho ya URL paste karo.');
      $('query').focus();
      return;
    }
    var maxPages = parseInt($('maxPages').value, 10) || 5;
    var maxImages = parseInt($('maxImages').value, 10) || 5;
    var maxChars = parseInt($('maxChars').value, 10);
    if (isNaN(maxChars)) maxChars = 15000;

    var urlMode = isDirectUrl(query);
    if (urlMode && !/^https?:\/\//i.test(query)) {
      query = 'https://' + query;
    }

    hideError();
    $('result').classList.add('hidden');
    showLoading(
      urlMode ? 'URL: ' + query : 'Query: ' + query,
      urlMode ? 'Fetching URL & converting...' : 'Searching & scraping...'
    );
    setBusy(true);
    var t0 = performance.now();

    try {
      var endpoint = urlMode ? '/api/url' : '/api/search';
      var requestBody = urlMode
        ? { url: query, max_chars: maxChars }
        : { query: query, max_pages: maxPages, max_images: maxImages, max_chars: maxChars };
      var resp = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(requestBody)
      });
      var body = await resp.json().catch(function () { return null; });
      if (!resp.ok) {
        throw new Error((body && body.error) || ('Server error: ' + resp.status));
      }
      renderResult(body, performance.now() - t0);
    } catch (err) {
      showError((urlMode ? 'URL fetch failed: ' : 'Search failed: ') + (err && err.message ? err.message : String(err)));
    } finally {
      hideLoading();
      setBusy(false);
    }
  });

  // ---------- File upload (MarkItDown) ----------
  function readFileAsBase64(file) {
    return new Promise(function (resolve, reject) {
      var reader = new FileReader();
      reader.onload = function () { resolve(String(reader.result || '')); };
      reader.onerror = function () { reject(new Error('File read failed: ' + file.name)); };
      reader.readAsDataURL(file);
    });
  }

  $('uploadBtn').addEventListener('click', async function () {
    var input = $('fileInput');
    var files = Array.prototype.slice.call(input.files || []);
    if (!files.length) {
      showError('Pehle koi file select karo.');
      return;
    }
    var maxChars = parseInt($('maxChars').value, 10);
    if (isNaN(maxChars)) maxChars = 15000;
    hideError();
    $('result').classList.add('hidden');
    showLoading(
      files.map(function (f) { return f.name; }).join(', '),
      'Converting files with MarkItDown...'
    );
    setBusy(true);
    $('uploadBtn').disabled = true;
    var t0 = performance.now();
    try {
      var payloadFiles = [];
      for (var i = 0; i < files.length; i++) {
        var dataUrl = await readFileAsBase64(files[i]);
        payloadFiles.push({ name: files[i].name, data: dataUrl });
      }
      var resp = await fetch('/api/files', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ files: payloadFiles, max_chars: maxChars })
      });
      var body = await resp.json().catch(function () { return null; });
      if (!resp.ok) {
        throw new Error((body && body.error) || ('Server error: ' + resp.status));
      }
      renderResult(body, performance.now() - t0);
      if (body.errors && body.errors.length) {
        showError('Kuch files skip hui: ' + body.errors.join('; '));
      }
      input.value = '';
    } catch (err) {
      showError('File convert failed: ' + (err && err.message ? err.message : String(err)));
    } finally {
      hideLoading();
      setBusy(false);
      $('uploadBtn').disabled = false;
    }
  });

  var tabs = document.querySelectorAll('.tab');
  for (var ti = 0; ti < tabs.length; ti++) {
    (function (btn) {
      btn.addEventListener('click', function () { setTab(btn.getAttribute('data-tab')); });
    })(tabs[ti]);
  }

  var chips = document.querySelectorAll('.chip');
  for (var ci = 0; ci < chips.length; ci++) {
    (function (chip) {
      chip.addEventListener('click', function () {
        $('query').value = chip.getAttribute('data-q');
        $('query').focus();
      });
    })(chips[ci]);
  }

  $('dlMd').addEventListener('click', function () {
    download(state.filenames.md || 'result.md', state.md, 'text/markdown');
  });
  $('dlJson').addEventListener('click', function () {
    download(state.filenames.json || 'result.json', state.json, 'application/json');
  });
  $('dlAi').addEventListener('click', function () {
    download(state.aiFilename || 'analysis.md', state.analysis, 'text/markdown');
  });

  loadSavedResults();
})();
</script>
</body>
</html>
"""

INDEX_HTML = INDEX_HTML.replace("__MARKDOWN_JS__", MARKDOWN_JS)

PREVIEW_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Research Preview</title>
<style>
  :root {
    --bg: #f1f5f9;
    --card: #ffffff;
    --text: #0f172a;
    --muted: #64748b;
    --border: #e2e8f0;
    --accent: #4f46e5;
    --accent-dark: #4338ca;
    --accent-soft: #eef2ff;
    --radius: 16px;
    --shadow: 0 6px 24px rgba(15, 23, 42, 0.07);
  }
  * { box-sizing: border-box; }
  html { scroll-behavior: smooth; }
  html, body { margin: 0; padding: 0; }
  body {
    font-family: "Segoe UI", system-ui, -apple-system, Roboto, Arial, sans-serif;
    background:
      radial-gradient(900px 400px at 10% -10%, #e0e7ff 0%, transparent 60%),
      radial-gradient(800px 400px at 100% 0%, #ccfbf1 0%, transparent 55%),
      var(--bg);
    color: var(--text);
    min-height: 100vh;
    line-height: 1.6;
  }
  .topbar {
    position: sticky; top: 0; z-index: 20;
    background: rgba(255, 255, 255, 0.9);
    backdrop-filter: blur(10px);
    border-bottom: 1px solid var(--border);
  }
  .topbar-inner {
    max-width: 960px; margin: 0 auto; padding: 10px 16px;
    display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  }
  .brand { display: flex; align-items: center; gap: 11px; min-width: 0; }
  .logo {
    width: 38px; height: 38px; border-radius: 11px; flex: 0 0 auto;
    background: linear-gradient(135deg, #4f46e5, #0ea5e9);
    color: #fff; font-weight: 800; font-size: 18px;
    display: grid; place-items: center;
    box-shadow: 0 6px 16px rgba(79, 70, 229, 0.3);
  }
  .brand-title { font-weight: 700; font-size: 15px; line-height: 1.2; }
  .brand-file {
    font-size: 12px; color: var(--muted);
    font-family: ui-monospace, Consolas, monospace;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 46vw;
  }
  .top-actions { display: flex; gap: 8px; flex-wrap: wrap; }
  .pbtn {
    display: inline-block; text-decoration: none; cursor: pointer;
    font: inherit; font-weight: 600; font-size: 13px;
    padding: 8px 13px; border-radius: 10px;
    border: 1px solid #c7d2fe; background: var(--accent-soft); color: var(--accent-dark);
  }
  .pbtn:hover { background: #e0e7ff; }
  .pbtn.primary { border-color: transparent; background: linear-gradient(135deg, var(--accent), #6366f1); color: #fff; }

  .wrap { max-width: 960px; margin: 0 auto; padding: 20px 16px 70px; }
  .toc-card, .doc-card {
    background: var(--card); border: 1px solid var(--border);
    border-radius: var(--radius); box-shadow: var(--shadow);
  }
  .toc-card { padding: 12px 18px; margin-bottom: 16px; }
  .toc-card summary {
    cursor: pointer; font-weight: 700; font-size: 13px;
    color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em;
  }
  .toc-list { display: flex; flex-direction: column; gap: 3px; margin-top: 10px; }
  .toc-list a {
    text-decoration: none; color: #334155; padding: 3px 0;
    border-radius: 6px; font-size: 13.5px;
  }
  .toc-list a:hover { color: var(--accent-dark); }
  .toc-list a.toc-h2 { font-weight: 600; }
  .toc-list a.toc-h3 { padding-left: 16px; color: var(--muted); }

  .doc-card { padding: 28px 32px 36px; }
  .md-body { font-size: 15px; overflow-wrap: anywhere; }
  .md-body h1 { font-size: 28px; margin: 0 0 4px; letter-spacing: -0.02em; line-height: 1.25; }
  .md-body h2 {
    font-size: 20px; margin: 32px 0 14px; padding-bottom: 8px;
    border-bottom: 2px solid var(--border);
  }
  .md-body h3 {
    font-size: 16px; margin: 28px 0 10px; padding: 11px 14px;
    background: var(--accent-soft); border-left: 4px solid var(--accent);
    border-radius: 8px; word-break: break-word; line-height: 1.4;
  }
  .md-body h4 {
    font-size: 12.5px; margin: 18px 0 6px; color: var(--accent-dark);
    text-transform: uppercase; letter-spacing: 0.06em;
  }
  .md-body p { margin: 9px 0; line-height: 1.75; }
  .md-body a { color: var(--accent-dark); word-break: break-all; }
  .md-body img {
    border-radius: 10px; border: 1px solid var(--border);
    background: #f8fafc; transition: transform 0.12s;
  }
  .md-body a.img-link:hover img { transform: scale(1.02); }
  .md-body figure { display: inline-block; margin: 0 12px 12px 0; vertical-align: top; }
  .md-body figure img { max-height: 190px; max-width: 280px; object-fit: cover; display: block; }
  .md-body li img { max-height: 100px; max-width: 170px; object-fit: cover; vertical-align: middle; margin: 4px 0; display: block; }
  .md-body ul, .md-body ol { margin: 8px 0; padding-left: 24px; }
  .md-body li { margin: 6px 0; line-height: 1.65; }
  .md-body blockquote {
    margin: 12px 0; padding: 10px 16px; border-left: 4px solid #94a3b8;
    background: #f8fafc; border-radius: 0 8px 8px 0; color: #334155;
  }
  .md-body blockquote p { margin: 4px 0; }
  .md-body code {
    background: #eef2ff; color: #3730a3; padding: 1px 5px;
    border-radius: 5px; font-size: 0.9em;
    font-family: ui-monospace, Consolas, monospace;
  }
  .md-body pre {
    background: #0f172a; color: #e2e8f0; padding: 16px;
    border-radius: 10px; overflow: auto; font-size: 13px;
  }
  .md-body pre code { background: transparent; color: inherit; padding: 0; }
  .md-body hr { border: none; border-top: 1px solid var(--border); margin: 22px 0; }
  .md-body em { color: var(--muted); }
  .md-body .img-link { display: inline-block; }
  .md-body .table-wrap { overflow-x: auto; margin: 14px 0; }
  .md-body table { border-collapse: collapse; width: 100%; font-size: 13.5px; }
  .md-body th, .md-body td { border: 1px solid var(--border); padding: 8px 11px; text-align: left; vertical-align: top; }
  .md-body thead th { background: #f1f5f9; font-weight: 600; }
  .hidden { display: none !important; }

  @media (max-width: 640px) {
    .doc-card { padding: 18px 15px 26px; }
    .md-body h1 { font-size: 23px; }
    .brand-file { max-width: 60vw; }
  }
  @media print {
    body { background: #fff; }
    .topbar, .toc-card { display: none; }
    .wrap { max-width: none; padding: 0; }
    .doc-card { border: none; box-shadow: none; padding: 0; }
    .md-body a { color: inherit; text-decoration: none; }
  }
</style>
</head>
<body>
<div class="topbar">
  <div class="topbar-inner">
    <div class="brand">
      <div class="logo">R</div>
      <div>
        <div class="brand-title">Research Preview</div>
        <div class="brand-file">__FILENAME__</div>
      </div>
    </div>
    <div class="top-actions">
      <a class="pbtn" href="/">← Back to GUI</a>
      <button class="pbtn primary" type="button" onclick="window.print()">Print / Save PDF</button>
    </div>
  </div>
</div>
<div class="wrap">
  <details id="tocCard" class="toc-card" open>
    <summary>Contents</summary>
    <nav id="tocList" class="toc-list"></nav>
  </details>
  <article id="content" class="md-body doc-card"></article>
</div>
<script>
__MARKDOWN_JS__
(function () {
  'use strict';
  var md = __MARKDOWN_DATA__;
  var content = document.getElementById('content');
  content.innerHTML = renderMarkdown(md);

  var headings = content.querySelectorAll('h2, h3');
  var tocList = document.getElementById('tocList');
  for (var i = 0; i < headings.length; i++) {
    var h = headings[i];
    var id = 'sec-' + i;
    h.id = id;
    var a = document.createElement('a');
    a.href = '#' + id;
    a.textContent = h.textContent;
    a.className = h.tagName === 'H3' ? 'toc-h3' : 'toc-h2';
    tocList.appendChild(a);
  }
  if (!headings.length) {
    document.getElementById('tocCard').classList.add('hidden');
  }

  var h1 = content.querySelector('h1');
  document.title = (h1 ? h1.textContent : __TITLE_JSON__) + ' - Research Preview';
})();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------- main

def main() -> None:
    port = find_free_port(DEFAULT_PORT)
    server = ReusableThreadingHTTPServer((HOST, port), ResearchHandler)
    url = f"http://{HOST}:{port}/"
    print(f"Research Engine GUI running at {url}")
    print("Press Ctrl+C to stop.")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
