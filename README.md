# Search Engine for AI

A local research engine that gathers clean, current, AI-ready content from the web, URLs and documents.

## Features

- **Multi-source search**: DDGS backends (`auto`, `yahoo`, `duckduckgo`, `mojeek`, `startpage`) in parallel + Bing + Wikipedia + Bing News RSS
- **Smart query handling**: typo correction, recency/latest intent, explicit year filtering, relevance & freshness scoring
- **Direct URLs**: YouTube (metadata + transcript), PDFs, Office docs, webpages
- **File uploads**: MarkItDown conversion for PDF, DOCX, PPTX, XLSX/XLS, CSV, JSON, XML, HTML, TXT, MD, EPUB, ZIP, IPYNB, RSS, MSG, images and audio
- **Markdown preview + JSON output** saved to `results/`
- **AI analysis**: pluggable providers (Groq, Google Gemini, DeepSeek, OpenAI-compatible) with chunked map-reduce for long content/transcripts
- **Customizable** max pages, images, chars per article

## Setup

```powershell
python -m pip install --user -r requirements.txt
```

Create `.env` in the project folder:

```
GROQ_API_KEY=gsk_...
# optional:
# GROQ_MODEL=openai/gpt-oss-120b
```

Other providers can be configured from the GUI sidebar (Settings).

## Run

```powershell
python gui.py
```

Opens `http://127.0.0.1:8765`. CLI usage:

```powershell
python research_engine.py "latest ISRO updates" --pages 5 --images 5 --chars 15000
```
