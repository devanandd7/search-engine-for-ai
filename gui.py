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
        mode = "search"
        json_path = md_path.with_suffix(".json")
        try:
            if json_path.is_file() and json_path.stat().st_size <= 400_000:
                meta = json.loads(json_path.read_text(encoding="utf-8"))
                if isinstance(meta, dict) and meta.get("source_mode"):
                    mode = str(meta["source_mode"])
        except (OSError, json.JSONDecodeError):
            pass
        items.append(
            {
                "name": md_path.name,
                "title": title,
                "has_json": json_path.exists(),
                "mode": mode,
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


# ---------------------------------------------------------------- AI providers (Groq / Gemini / DeepSeek / custom)

AI_PROVIDERS = {
    "groq": {
        "label": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "default_model": "openai/gpt-oss-120b",
        "models": [
            "openai/gpt-oss-120b",
            "openai/gpt-oss-20b",
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
        ],
    },
    "gemini": {
        "label": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"],
    },
    "deepseek": {
        "label": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
    },
    "custom": {
        "label": "OpenAI-compatible (custom)",
        "base_url": "",
        "default_model": "",
        "models": [],
    },
}

SETTINGS_FILE = BASE_DIR / "settings.json"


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


def _load_settings_file() -> dict:
    try:
        if SETTINGS_FILE.is_file():
            parsed = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                return parsed
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _mask_key(key: str) -> str:
    if not key:
        return ""
    if len(key) <= 8:
        return "•" * len(key)
    return key[:4] + "•" * 6 + key[-4:]


def _provider_config(provider: str) -> dict:
    """Saved settings + .env/env fallback merged for one provider."""
    provider = provider if provider in AI_PROVIDERS else "groq"
    spec = AI_PROVIDERS[provider]
    env_values = _load_env_file()
    stored_all = _load_settings_file()
    stored = (stored_all.get("providers") or {}).get(provider) or {}

    if provider == "groq":
        key_names = ("GROQ_API_KEY", "QROQ_API_KEY")
        model_names = ("GROQ_MODEL",)
        base_names = ("GROQ_BASE_URL", "AI_BASE_URL")
    elif provider == "gemini":
        key_names = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
        model_names = ("GEMINI_MODEL",)
        base_names = ("GEMINI_BASE_URL",)
    elif provider == "deepseek":
        key_names = ("DEEPSEEK_API_KEY",)
        model_names = ("DEEPSEEK_MODEL",)
        base_names = ("DEEPSEEK_BASE_URL",)
    else:
        key_names = ("CUSTOM_API_KEY", "OPENAI_API_KEY", "API_KEY")
        model_names = ("CUSTOM_MODEL", "OPENAI_MODEL", "AI_MODEL")
        base_names = ("CUSTOM_BASE_URL", "OPENAI_BASE_URL", "AI_BASE_URL")

    def pick(field: str, env_names: tuple, default: str = "") -> str:
        val = stored.get(field)
        if val not in (None, ""):
            return str(val).strip()
        for name in env_names:
            found = env_values.get(name) or os.environ.get(name)
            if found:
                return str(found).strip()
        return default

    return {
        "provider": provider,
        "label": spec["label"],
        "api_key": pick("api_key", key_names),
        "model": pick("model", model_names, spec["default_model"]),
        "base_url": pick("base_url", base_names, spec["base_url"]),
    }


def _get_ai_config() -> dict:
    stored_all = _load_settings_file()
    provider = str(stored_all.get("provider") or "groq").strip().lower()
    if provider not in AI_PROVIDERS:
        provider = "groq"
    return _provider_config(provider)


def _settings_summary() -> dict:
    stored_all = _load_settings_file()
    provider = str(stored_all.get("provider") or "groq").strip().lower()
    if provider not in AI_PROVIDERS:
        provider = "groq"
    providers = {}
    for name, spec in AI_PROVIDERS.items():
        cfg = _provider_config(name)
        providers[name] = {
            "label": spec["label"],
            "default_model": spec["default_model"],
            "models": spec["models"],
            "default_base_url": spec["base_url"],
            "model": cfg["model"],
            "base_url": cfg["base_url"],
            "has_key": bool(cfg["api_key"]),
            "api_key_masked": _mask_key(cfg["api_key"]),
        }
    return {"provider": provider, "providers": providers}


def _save_settings_payload(payload: dict) -> dict:
    provider = str(payload.get("provider") or "").strip().lower()
    if provider not in AI_PROVIDERS:
        raise ValueError("Unknown AI provider.")
    stored = _load_settings_file()
    providers = stored.get("providers")
    if not isinstance(providers, dict):
        providers = {}
    existing = providers.get(provider)
    entry = dict(existing) if isinstance(existing, dict) else {}
    if "model" in payload:
        entry["model"] = str(payload.get("model") or "").strip()
    if "base_url" in payload:
        entry["base_url"] = str(payload.get("base_url") or "").strip()
    new_key = str(payload.get("api_key") or "").strip()
    if new_key:
        entry["api_key"] = new_key
    providers[provider] = entry
    stored["provider"] = provider
    stored["providers"] = providers
    SETTINGS_FILE.write_text(
        json.dumps(stored, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return _settings_summary()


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


def _chat_endpoint(base_url: str) -> str:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise RuntimeError("Base URL set nahi hai (AI Settings me daalo).")
    if base.endswith("/chat/completions"):
        return base
    return base + "/chat/completions"


def _extract_chat_text(choice: dict) -> str:
    content = (choice.get("message") or {}).get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text", "")))
            else:
                parts.append(str(part))
        return "".join(parts).strip()
    return str(content or "").strip()


def _ai_chat(
    messages: list[dict],
    max_completion_tokens: int = 2048,
    reasoning_effort: str = "medium",
    temperature: float = 0.3,
    timeout: float = 90.0,
    config: dict | None = None,
) -> tuple[str, str]:
    cfg = config or _get_ai_config()
    provider = cfg.get("provider") or "groq"
    label = cfg.get("label") or provider
    key = (cfg.get("api_key") or "").strip()
    model = (cfg.get("model") or "").strip()
    base_url = (cfg.get("base_url") or "").strip()
    if not key:
        raise RuntimeError(
            f"{label} API key nahi mili. Sidebar me AI Settings se key save karo."
        )
    if not model:
        raise RuntimeError("Model set nahi hai (AI Settings me daalo).")
    endpoint = _chat_endpoint(base_url)
    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "top_p": 1,
        "max_completion_tokens": max_completion_tokens,
        "stream": False,
    }
    if provider == "groq" and "gpt-oss" in model.lower() and reasoning_effort:
        payload["reasoning_effort"] = reasoning_effort
    headers = {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    last_error: Exception | None = None
    for attempt in range(3):
        try:
            resp = httpx.post(
                endpoint, headers=headers, json=payload, timeout=timeout
            )
        except Exception as exc:  # noqa: BLE001
            last_error = RuntimeError(f"{label} API request failed: {exc}")
            time.sleep(1.5 * (attempt + 1))
            continue

        if (
            resp.status_code == 400
            and "reasoning_effort" in payload
            and "reasoning_effort" in resp.text.lower()
        ):
            payload.pop("reasoning_effort", None)
            continue

        if resp.status_code == 429 or resp.status_code >= 500:
            last_error = RuntimeError(
                f"{label} API error {resp.status_code}: {resp.text[:160]}"
            )
            time.sleep(2.0 * (attempt + 1))
            continue

        if resp.status_code != 200:
            message = resp.text[:200]
            try:
                message = (resp.json().get("error") or {}).get("message") or message
            except Exception:
                pass
            raise RuntimeError(f"{label} API error {resp.status_code}: {message}")

        body = resp.json()
        choice = (body.get("choices") or [{}])[0]
        text = _extract_chat_text(choice)
        if not text:
            last_error = RuntimeError(f"{label} se empty response mila.")
            time.sleep(1.0)
            continue
        return text, body.get("model") or model
    raise last_error or RuntimeError(f"{label} API failed")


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


def analyze_with_ai(
    query: str, data: dict, full_text: str | None = None
) -> dict:
    """Configured AI provider se analysis; long content ke liye chunked map-reduce."""
    cfg = _get_ai_config()
    if not cfg.get("api_key"):
        raise RuntimeError(
            f"{cfg.get('label')} API key nahi mili. Sidebar me AI Settings se key save karo."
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
        text, model = _ai_chat(
            messages, max_completion_tokens=2048, reasoning_effort="medium"
        )
        return {
            "analysis": text,
            "model": model,
            "provider": cfg.get("label") or cfg.get("provider"),
            "chunks": 1,
        }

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
            note, _ = _ai_chat(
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
            text, _ = _ai_chat(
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
    text, model = _ai_chat(
        messages, max_completion_tokens=2048, reasoning_effort="medium"
    )
    return {
        "analysis": text,
        "model": model,
        "provider": cfg.get("label") or cfg.get("provider"),
        "chunks": total,
    }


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
        elif path == "/api/settings":
            self._send_json(200, _settings_summary())
        elif path.startswith("/preview/"):
            self._serve_preview(unquote(path[len("/preview/"):]))
        else:
            self._send_json(404, {"error": "Not found"})

    def do_POST(self):  # noqa: N802
        if self.path not in (
            "/api/search",
            "/api/analyze",
            "/api/url",
            "/api/files",
            "/api/settings",
            "/api/settings/test",
        ):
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
        elif self.path == "/api/settings":
            self._handle_settings(payload)
        elif self.path == "/api/settings/test":
            self._handle_settings_test(payload)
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
            result = analyze_with_ai(query, data, full_text=full_text)
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, {"error": str(exc)})
            return

        ai_body = result["analysis"]
        chunks = result.get("chunks") or 1
        chunk_note = f" · Chunks: {chunks}" if chunks > 1 else ""
        provider_note = f"{result.get('provider')} · " if result.get("provider") else ""
        ai_md = (
            f"# AI Analysis: {query}\n\n"
            f"_{provider_note}Model: {result['model']} · Generated: "
            f"{time.strftime('%Y-%m-%d %H:%M:%S')}{chunk_note}_\n\n"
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

    def _handle_settings(self, payload: dict) -> None:
        try:
            summary = _save_settings_payload(payload)
        except (ValueError, OSError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(200, summary)

    def _handle_settings_test(self, payload: dict) -> None:
        provider = str(payload.get("provider") or "").strip().lower()
        try:
            cfg = (
                _provider_config(provider)
                if provider in AI_PROVIDERS
                else _get_ai_config()
            )
            if payload.get("model"):
                cfg["model"] = str(payload["model"]).strip()
            if payload.get("base_url"):
                cfg["base_url"] = str(payload["base_url"]).strip()
            if payload.get("api_key"):
                cfg["api_key"] = str(payload["api_key"]).strip()
            text, model = _ai_chat(
                [{"role": "user", "content": "Reply with exactly: OK"}],
                max_completion_tokens=300,
                reasoning_effort="low",
                temperature=0,
                timeout=30.0,
                config=cfg,
            )
            self._send_json(200, {"ok": True, "model": model, "reply": text[:60]})
        except Exception as exc:  # noqa: BLE001
            self._send_json(400, {"error": str(exc)})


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

TEMPLATES_DIR = BASE_DIR / "templates"


def _load_template(name: str) -> str:
    return (TEMPLATES_DIR / name).read_text(encoding="utf-8")


INDEX_HTML = _load_template("index.html").replace("__MARKDOWN_JS__", MARKDOWN_JS)

PREVIEW_HTML = _load_template("preview.html")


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
