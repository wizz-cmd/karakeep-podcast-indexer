#!/usr/bin/env python3
"""karakeep_podcast_indexer -- RFC-035 Phase 1+2.

Polls Karakeep for new Pocket Casts bookmarks (pca.st/episode/<uuid>),
fetches episode metadata via the unofficial Pocket Casts API, and writes
Obsidian notes + Podcast-Index.md into the NFS-mounted vault.

Two processing paths, determined by Karakeep tags:
  - Full-Path (steuer/finanzen/immobilien/...): transcript + LLM analysis
      Phase 2: SearXNG web search for transcript, OpenAI Whisper API fallback
  - Light-Path: episode description + short LLM summary

Runs as a systemd oneshot service on pro, triggered at 10:05 + 16:05 CEST.
State persisted in state.json (processed episode UUIDs).
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin
from urllib.request import Request

import yaml

LOG = logging.getLogger("karakeep_podcast_indexer")

PCA_HOST = "pca.st"
MAX_DESCRIPTION_CHARS = 6000
MAX_TRANSCRIPT_CHARS = 12000

# Tags triggering Full-Path (transcript + deep analysis)
FULL_PATH_TAGS = {
    "finanzen", "steuern", "versicherung", "rente", "vertrag",
    "immobilien", "vermietung", "wohnen", "sanierung", "renovierung",
    "dre6", "pre21", "12pri", "aug3", "bis31",
}

PODCAST_INDEX_CATEGORIES = [
    "Finanzen & Steuern",
    "Immobilien",
    "Business & Unternehmertum",
    "Tech & KI",
    "Persönlichkeit & Lernen",
    "Sonstiges",
]


# ── Config ────────────────────────────────────────────────────────────────────

def load_config(path: str) -> dict[str, Any]:
    with open(path) as f:
        return yaml.safe_load(f)


# ── State ─────────────────────────────────────────────────────────────────────

def load_state(path: str) -> dict[str, Any]:
    p = Path(path)
    if p.exists():
        return json.loads(p.read_text())
    return {"processed_episode_uuids": [], "last_run": None}


def save_state(path: str, state: dict[str, Any]) -> None:
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    Path(path).write_text(json.dumps(state, indent=2))


# ── Karakeep API ───────────────────────────────────────────────────────────────

def _karakeep_get(base_url: str, token: str, endpoint: str) -> Any:
    url = urljoin(base_url.rstrip("/") + "/", endpoint.lstrip("/"))
    req = Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def fetch_all_bookmarks(base_url: str, token: str) -> list[dict]:
    bookmarks: list[dict] = []
    cursor: str | None = None
    while True:
        params = "limit=50"
        if cursor:
            params += f"&cursor={cursor}"
        data = _karakeep_get(base_url, token, f"/api/v1/bookmarks?{params}")
        bookmarks.extend(data.get("bookmarks", []))
        cursor = data.get("nextCursor")
        if not cursor:
            break
    return bookmarks


def extract_episode_uuid(url: str) -> str | None:
    """Extract Pocket Casts episode UUID from pca.st URL."""
    m = re.search(r"pca\.st/episode/([0-9a-f-]{36})", url)
    return m.group(1) if m else None


def filter_new_podcasts(bookmarks: list[dict], processed_uuids: set[str]) -> list[dict]:
    result = []
    for b in bookmarks:
        url = b.get("content", {}).get("url", "")
        ep_uuid = extract_episode_uuid(url)
        if ep_uuid and ep_uuid not in processed_uuids:
            b["_episode_uuid"] = ep_uuid
            b["_pca_url"] = url
            result.append(b)
    return result


# ── Pocket Casts Resolution ────────────────────────────────────────────────────

def resolve_pca_url(pca_url: str) -> tuple[str | None, str]:
    """Follow pca.st redirect → extract (podcast_uuid, redirect_url)."""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def http_error_302(self, req, fp, code, msg, headers):
            raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)
        http_error_301 = http_error_302
        http_error_307 = http_error_302

    opener = urllib.request.build_opener(_NoRedirect)
    try:
        opener.open(pca_url, timeout=10)
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location", "")
        m = re.search(r"/podcast/[^/]+/([0-9a-f-]{36})/", loc)
        return (m.group(1) if m else None), loc
    except Exception as exc:
        LOG.warning("pca_redirect_failed url=%s err=%s", pca_url, exc)
    return None, ""


def _pc_login(email: str, password: str) -> dict[str, str]:
    """Login to Pocket Casts API, return auth headers with Bearer JWT."""
    payload = json.dumps({"email": email, "password": password, "scope": "webplayer"}).encode()
    req = Request(
        "https://api.pocketcasts.com/user/login",
        data=payload,
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        token = json.loads(resp.read())["token"]
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _pc_post(auth_headers: dict, url: str, body: dict) -> dict:
    payload = json.dumps(body).encode()
    req = Request(url, data=payload, headers=auth_headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


def fetch_episode_metadata(pc_email: str, pc_password: str,
                            podcast_uuid: str, episode_uuid: str) -> dict | None:
    """Fetch episode metadata via Pocket Casts JWT API.

    Searches the user's history/starred/in_progress/new_releases lists for
    full episode data (title, mp3 URL, duration). Falls back to podcast-level
    data (title, author) from the subscribed podcast list.
    """
    try:
        auth = _pc_login(pc_email, pc_password)

        ep = None
        for endpoint in [
            "https://api.pocketcasts.com/user/history",
            "https://api.pocketcasts.com/user/starred",
            "https://api.pocketcasts.com/user/in_progress",
            "https://api.pocketcasts.com/user/new_releases",
        ]:
            data = _pc_post(auth, endpoint, {})
            for e in data.get("episodes", []):
                if e.get("uuid") == episode_uuid:
                    ep = e
                    break
            if ep:
                LOG.info("pc_episode_found source=%s uuid=%s", endpoint.split("/")[-1], episode_uuid)
                break

        pod = None
        pods_data = _pc_post(auth, "https://api.pocketcasts.com/user/podcast/list", {})
        for p in pods_data.get("podcasts", []):
            if p.get("uuid") == podcast_uuid:
                pod = p
                break

        if not ep and not pod:
            LOG.warning("pc_episode_not_found uuid=%s", episode_uuid)
            return None

        if not ep:
            LOG.info("pc_episode_not_in_lists uuid=%s using_podcast_info_only=%s", episode_uuid, pod is not None)

        return {
            "title": (ep or {}).get("title", ""),
            "show": (ep or {}).get("podcastTitle", "") or (pod or {}).get("title", ""),
            "show_author": (ep or {}).get("author", "") or (pod or {}).get("author", ""),
            # Only use episode-specific description; pod.description is podcast-level and not useful as content
            "description": "",
            "mp3_url": (ep or {}).get("url", ""),
            "duration_seconds": int((ep or {}).get("duration", 0) or 0),
            "published_at": (ep or {}).get("published", ""),
        }
    except Exception as exc:
        LOG.warning("pc_api_failed podcast=%s episode=%s err=%s", podcast_uuid, episode_uuid, exc)
        return None


def _duration_str(seconds: int) -> str:
    if not seconds:
        return "unbekannt"
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# ── Full-Path Routing ──────────────────────────────────────────────────────────

def is_full_path(tags: list[str]) -> bool:
    return bool(set(t.lower() for t in tags) & FULL_PATH_TAGS)


# ── Transcript (Phase 2) ───────────────────────────────────────────────────────

def search_transcript_web(searxng_url: str, title: str, show: str) -> str | None:
    """Search SearXNG for an existing published transcript."""
    query = f'"{title}" "{show}" transcript'
    params = urlencode({"q": query, "format": "json", "language": "all"})
    url = searxng_url.rstrip("/") + f"/?{params}"
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            data = json.loads(resp.read())
        results = data.get("results", [])[:3]
        for r in results:
            content = r.get("content", "")
            if len(content) > 500:
                LOG.info("transcript_found_web url=%s words=%d", r.get("url"), len(content.split()))
                return content
    except Exception as exc:
        LOG.warning("searxng_failed err=%s", exc)
    return None


def transcribe_whisper(mp3_url: str, openai_api_key: str) -> str | None:
    """Download MP3 and transcribe via OpenAI Whisper API."""
    if not mp3_url:
        LOG.warning("whisper_skip no_mp3_url")
        return None
    try:
        import tempfile, os
        # Download MP3 to temp file
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            tmp_path = tmp.name
        LOG.info("whisper_download url=%s", mp3_url[:80])
        urllib.request.urlretrieve(mp3_url, tmp_path)
        size_mb = os.path.getsize(tmp_path) / 1024 / 1024
        LOG.info("whisper_downloaded size_mb=%.1f", size_mb)

        # Call OpenAI Whisper API
        boundary = "----FormBoundary7MA4YWxkTrZu0gW"
        with open(tmp_path, "rb") as f:
            audio_data = f.read()
        os.unlink(tmp_path)

        body = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="model"\r\n\r\nwhisper-1\r\n'
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="episode.mp3"\r\n'
            f"Content-Type: audio/mpeg\r\n\r\n"
        ).encode() + audio_data + f"\r\n--{boundary}--\r\n".encode()

        req = Request(
            "https://api.openai.com/v1/audio/transcriptions",
            data=body,
            headers={
                "Authorization": f"Bearer {openai_api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        )
        with urllib.request.urlopen(req, timeout=600) as resp:
            result = json.loads(resp.read())
        transcript = result.get("text", "")
        LOG.info("whisper_done chars=%d", len(transcript))
        return transcript
    except Exception as exc:
        LOG.warning("whisper_failed err=%s", exc)
        return None


class AnalyseFailed(RuntimeError):
    """Der LLM-Aufruf ist gescheitert — im Unterschied zu „kein Inhalt".

    Beide erzeugten frueher ``None``; der Aufrufer schrieb daraufhin eine
    Stub-Notiz UND markierte die Episode dauerhaft als verarbeitet, sodass
    kein Lauf sie je wieder anfasste (RFC-130 Befund A).
    """


# Nach so vielen aufeinanderfolgenden LLM-Fehlschlaegen fuer dieselbe Episode
# wird aufgegeben und der Stub geschrieben -- sonst blockieren dauerhaft
# scheiternde Episoden den max_per_run-Platz fuer alle anderen.
MAX_LLM_ATTEMPTS = 3


def get_transcript(cfg: dict, meta: dict) -> str | None:
    """Full-Path: try web search, then Whisper fallback."""
    searxng_url = cfg.get("searxng", {}).get("url", "")
    if searxng_url:
        transcript = search_transcript_web(searxng_url, meta.get("title", ""), meta.get("show", ""))
        if transcript:
            return transcript

    openai_key_file = cfg.get("whisper", {}).get("api_key_file", "")
    if openai_key_file and Path(openai_key_file).exists():
        key = Path(openai_key_file).read_text().strip()
        return transcribe_whisper(meta.get("mp3_url", ""), key)

    LOG.warning("no_transcript_source configured")
    return None


# ── LLM (OpenAI-kompatibel, direkt gegen api.mistral.ai) ─────────────────────

def _chat(url: str, model: str, prompt: str, timeout: int, api_key: str = "") -> str:
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(
        url.rstrip("/") + "/v1/chat/completions",
        data=payload,
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())["choices"][0]["message"]["content"]


_FULL_PROMPT = """\
Du bist ein Wissensmanagement-Assistent für Christian Schömer, selbständiger
Unternehmensberater und Immobilienbesitzer (Saarbrücken/Leipzig).

Analysiere diesen Podcast-Inhalt für eine Obsidian-Notiz.

Show: {show}
Episode: {title}
Dauer: {duration}
Karakeep-Tags: {tags}
URL: {url}

Inhalt (Transkript oder Beschreibung):
{content}

Antworte NUR mit einem JSON-Objekt (keine Markdown-Fences), Schema:
{{
  "language": "DE" oder "EN",
  "category": eines von {categories},
  "summary": "3-5 Sätze zum Episoden-Inhalt",
  "key_takeaways": ["präziser Takeaway", ...],
  "action_items": ["konkrete nächste Schritte für Chris", ...],
  "description_oneliner": "ein Satz für den Index",
  "obsidian_tags": ["tag1", "tag2"]
}}
Verwende die Sprache des Inhalts. Sei präzise und handlungsorientiert.
"""

_LIGHT_PROMPT = """\
Fasse diese Podcast-Episode kurz für eine Obsidian-Notiz zusammen.

Show: {show}
Episode: {title}
Beschreibung:
{content}

Antworte NUR mit einem JSON-Objekt (keine Markdown-Fences), Schema:
{{
  "language": "DE" oder "EN",
  "category": eines von {categories},
  "summary": "2-3 Sätze",
  "key_takeaways": ["Takeaway", ...],
  "description_oneliner": "ein Satz für den Index",
  "obsidian_tags": ["tag1", "tag2"]
}}
"""


def analyse(cfg: dict, meta: dict, content: str, full_path: bool) -> dict | None:
    prompt_tpl = _FULL_PROMPT if full_path else _LIGHT_PROMPT
    ec = cfg["llm"]
    content_excerpt = content[:MAX_TRANSCRIPT_CHARS if full_path else MAX_DESCRIPTION_CHARS]
    prompt = prompt_tpl.format(
        show=meta.get("show", ""),
        title=meta.get("title", ""),
        duration=_duration_str(meta.get("duration_seconds", 0)),
        tags=", ".join(meta.get("tags", [])),
        url=meta.get("pca_url", ""),
        content=content_excerpt,
        categories=json.dumps(PODCAST_INDEX_CATEGORIES),
    )
    try:
        api_key = ""
        if ec.get("api_key_file"):
            api_key = Path(ec["api_key_file"]).read_text().strip()
        raw = _chat(ec["url"], ec["model"], prompt, ec.get("timeout_seconds", 180), api_key)
        raw = raw.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```[a-z]*\n?", "", raw).rstrip("`").strip()
        return json.loads(raw)
    except Exception as exc:
        # RFC-130 Befund A: hier stand frueher `return None` -- derselbe Wert,
        # den auch "keine Beschreibung vorhanden" erzeugt. Der Aufrufer konnte
        # beide Faelle nicht trennen und verbrannte die Episode.
        LOG.warning("analyse_failed title=%r err=%s", meta.get("title"), exc)
        raise AnalyseFailed(f"{type(exc).__name__}: {exc}") from exc


# ── Slug ────────────────────────────────────────────────────────────────────────

def make_slug(title: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9äöüÄÖÜß\s\-]", "", title)
    slug = re.sub(r"\s+", "-", slug.strip())
    return slug[:70].rstrip("-")


# ── Obsidian Note ──────────────────────────────────────────────────────────────

_NOTE_FULL = """\
---
tags:
{tag_lines}
source: podcast
show: {show}
created: {date}
language: {language}
episodeUuid: {episode_uuid}
published: {published}
duration: {duration}
processing: full
---

# {title}

**Show:** {show}
**Datum:** {published}  **Dauer:** {duration}
**Pocket Casts:** [Link]({pca_url})

## Zusammenfassung

{summary}

## Key Takeaways

{takeaways}

## Action Items

{action_items}

## Transkript / Quellentext

{transcript}
"""

_NOTE_LIGHT = """\
---
tags:
{tag_lines}
source: podcast
show: {show}
created: {date}
language: {language}
episodeUuid: {episode_uuid}
published: {published}
duration: {duration}
processing: light
---

# {title}

**Show:** {show}
**Datum:** {published}  **Dauer:** {duration}
**Pocket Casts:** [Link]({pca_url})

## Zusammenfassung

{summary}

## Key Takeaways

{takeaways}
"""

_NOTE_STUB = """\
---
tags:
{tag_lines}
source: podcast
show: {show}
created: {date}
episodeUuid: {episode_uuid}
published: {published}
duration: {duration}
processing: stub
---

# {title}

**Show:** {show}
**Pocket Casts:** [Link]({pca_url})

*Keine Zusammenfassung verfügbar (API/LLM-Fehler).*
"""


def build_note(meta: dict, info: dict | None, transcript: str | None, full_path: bool) -> str:
    date = datetime.now().strftime("%Y-%m-%d")
    bm_tags = meta.get("tags", [])
    auto_tags = (info or {}).get("obsidian_tags", [])
    all_tags = list(dict.fromkeys(["podcast"] + bm_tags + auto_tags))
    tag_lines = "\n".join(f"  - {t}" for t in all_tags)
    common = dict(
        tag_lines=tag_lines,
        show=meta.get("show", ""),
        title=meta.get("title", ""),
        date=date,
        language=(info or {}).get("language", "DE"),
        episode_uuid=meta.get("episode_uuid", ""),
        published=meta.get("published_at", "")[:10],
        duration=_duration_str(meta.get("duration_seconds", 0)),
        pca_url=meta.get("pca_url", ""),
    )

    if info is None:
        return _NOTE_STUB.format(**common)

    takeaways = "\n".join(f"- {t}" for t in info.get("key_takeaways", []))
    summary = info.get("summary", "")

    if full_path:
        action_items = "\n".join(f"- [ ] {a}" for a in info.get("action_items", []))
        return _NOTE_FULL.format(
            **common,
            summary=summary,
            takeaways=takeaways,
            action_items=action_items,
            transcript=(transcript or "_Kein Transkript verfügbar._"),
        )
    else:
        return _NOTE_LIGHT.format(
            **common,
            summary=summary,
            takeaways=takeaways,
        )


def write_note(vault_root: Path, resources_dir: str, slug: str, content: str) -> Path:
    dest = vault_root / resources_dir / f"{slug}.md"
    if dest.exists():
        LOG.info("note_exists slug=%s", slug)
        return dest
    dest.write_text(content, encoding="utf-8")
    LOG.info("note_written slug=%s", slug)
    return dest


# ── Podcast-Index.md ───────────────────────────────────────────────────────────

def update_podcast_index(index_path: Path, slug: str, title: str,
                          description: str, language: str, category: str,
                          date: str, show: str) -> None:
    if not index_path.exists():
        index_path.write_text(
            "# Podcast-Index\n\n"
            "*Automatisch generiert von karakeep-podcast-indexer (RFC-035).*\n\n---\n",
            encoding="utf-8",
        )

    text = index_path.read_text(encoding="utf-8")
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        m = re.match(r"^## (.+)", line)
        if m:
            current = m.group(1).strip()
            sections.setdefault(current, [])
        elif current is not None:
            sections[current].append(line)

    lang_tag = language if language in ("EN", "DE") else "DE"
    entry = f"- [[{slug}|{title}]] — {show} — {description} ({lang_tag}) ({date})"

    if category not in sections:
        sections[category] = []
    if not any(slug in line for line in sections.get(category, [])):
        sections[category].append(entry)

    # Rebuild
    lines: list[str] = []
    for line in text.splitlines():
        if re.match(r"^## ", line):
            break
        lines.append(line)

    known = [c for c in PODCAST_INDEX_CATEGORIES if c in sections]
    extra = [c for c in sections if c not in PODCAST_INDEX_CATEGORIES and c != "Statistics"]
    for cat in known + extra:
        lines.append(f"\n## {cat}\n")
        # Strip --- separators (Statistics delimiter) and trailing blank lines from section content
        sec = [l for l in sections[cat] if l.strip() != "---"]
        while sec and not sec[-1].strip():
            sec.pop()
        lines.extend(sec)
        lines.append("")

    all_entries = [l for ls in sections.values() for l in ls if re.match(r"^\s*- \[\[", l)]
    total = len(all_entries)
    lines.append("\n---\n## Statistics\n")
    lines.append(f"- **Gesamt:** {total} Episoden")
    lines.append(f"\n*Zuletzt verarbeitet: {datetime.now().strftime('%Y-%m-%d %H:%M')}*\n")

    index_path.write_text("\n".join(lines), encoding="utf-8")
    LOG.info("index_updated slug=%s category=%s", slug, category)


# ── Prometheus Metrics ─────────────────────────────────────────────────────────

def bump(state: dict, name: str, label: str, by: int = 1) -> None:
    """Erhoeht einen kumulativen Zaehler im State (ueberlebt den Timer-Job)."""
    state.setdefault("counters", {}).setdefault(name, {})
    state["counters"][name][label] = int(state["counters"][name].get(label, 0)) + by


def write_metrics(textfile_dir: str, total: int, this_run: int,
                  full_this_run: int, light_this_run: int,
                  state: dict | None = None) -> None:
    ts = int(datetime.now(timezone.utc).timestamp())
    content = (
        "# HELP karakeep_podcast_indexer_episodes_total Total podcast episodes indexed\n"
        "# TYPE karakeep_podcast_indexer_episodes_total gauge\n"
        f"karakeep_podcast_indexer_episodes_total {total}\n"
        "# HELP karakeep_podcast_indexer_last_run_timestamp_seconds Unix timestamp of last run\n"
        "# TYPE karakeep_podcast_indexer_last_run_timestamp_seconds gauge\n"
        f"karakeep_podcast_indexer_last_run_timestamp_seconds {ts}\n"
        "# HELP karakeep_podcast_indexer_episodes_this_run Episodes processed in last run\n"
        "# TYPE karakeep_podcast_indexer_episodes_this_run gauge\n"
        f"karakeep_podcast_indexer_episodes_this_run {this_run}\n"
        "# HELP karakeep_podcast_indexer_full_path_this_run Full-path episodes in last run\n"
        "# TYPE karakeep_podcast_indexer_full_path_this_run gauge\n"
        f"karakeep_podcast_indexer_full_path_this_run {full_this_run}\n"
        "# HELP karakeep_podcast_indexer_light_path_this_run Light-path episodes in last run\n"
        "# TYPE karakeep_podcast_indexer_light_path_this_run gauge\n"
        f"karakeep_podcast_indexer_light_path_this_run {light_this_run}\n"
    )
    # RFC-130 Phase 3: Signale, die die Fehlerklasse treffen statt den Prozess.
    # Die Metriken oben koennen einen Lauf, der jede Episode an einem LLM-Fehler
    # verbrennt, nicht von einem Lauf ohne Arbeit unterscheiden.
    state = state or {}
    counters = state.get("counters", {})
    stubs = counters.get("stub_notes_total", {})
    calls = counters.get("llm_calls_total", {})
    pending = len(state.get("failed_attempts", {}))
    lines = [
        "# HELP karakeep_podcast_indexer_stub_notes_total Stub-Notizen kumulativ, nach Ursache",
        "# TYPE karakeep_podcast_indexer_stub_notes_total counter",
    ]
    for reason in ("no_transcript", "llm_error"):
        lines.append(
            f'karakeep_podcast_indexer_stub_notes_total{{reason="{reason}"}} '
            f"{int(stubs.get(reason, 0))}"
        )
    lines += [
        "# HELP karakeep_podcast_indexer_llm_calls_total LLM-Aufrufe kumulativ, nach Ergebnis",
        "# TYPE karakeep_podcast_indexer_llm_calls_total counter",
    ]
    for outcome in ("ok", "error"):
        lines.append(
            f'karakeep_podcast_indexer_llm_calls_total{{outcome="{outcome}"}} '
            f"{int(calls.get(outcome, 0))}"
        )
    lines += [
        "# HELP karakeep_podcast_indexer_pending_retries Episoden, die auf einen Wiederholungsversuch warten",
        "# TYPE karakeep_podcast_indexer_pending_retries gauge",
        f"karakeep_podcast_indexer_pending_retries {pending}",
    ]
    content += "\n".join(lines) + "\n"

    path = Path(textfile_dir) / "karakeep_podcast_indexer.prom"
    tmp = path.with_suffix(".prom.tmp")
    tmp.write_text(content)
    tmp.replace(path)  # atomar: node_exporter darf nie eine halbe Datei lesen
    LOG.info("metrics_written path=%s pending_retries=%d", path, pending)


# ── Main ───────────────────────────────────────────────────────────────────────

def main(config_path: str) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s level=%(levelname)s logger=%(name)s %(message)s",
        stream=sys.stdout,
    )
    cfg = load_config(config_path)
    state_path = cfg["state"]["file"]
    state = load_state(state_path)
    processed_uuids: set[str] = set(state.get("processed_episode_uuids", []))

    token = Path(cfg["karakeep"]["token_file"]).read_text().strip()
    pc_email = Path(cfg["pocket_casts"]["email_file"]).read_text().strip()
    pc_password = Path(cfg["pocket_casts"]["password_file"]).read_text().strip()

    vault_root = Path(cfg["obsidian"]["vault_root"])
    resources_dir = cfg["obsidian"]["resources_dir"]
    index_path = vault_root / cfg["obsidian"]["index_file"]
    max_per_run = cfg.get("processing", {}).get("max_per_run", 2)

    LOG.info("start processed=%d", len(processed_uuids))

    bookmarks = fetch_all_bookmarks(cfg["karakeep"]["url"], token)
    LOG.info("bookmarks_total=%d", len(bookmarks))

    new_episodes = filter_new_podcasts(bookmarks, processed_uuids)
    LOG.info("new_podcast_bookmarks=%d", len(new_episodes))

    if not new_episodes:
        LOG.info("nothing_to_do")
        _maybe_write_metrics(cfg, processed_uuids, 0, 0, 0, state)
        return

    processed_this_run = full_count = light_count = 0

    for bm in new_episodes[:max_per_run]:
        ep_uuid: str = bm["_episode_uuid"]
        pca_url: str = bm["_pca_url"]
        bm_tags: list[str] = [t["name"] for t in bm.get("tags", [])]
        LOG.info("processing ep_uuid=%s tags=%s", ep_uuid, bm_tags)

        # Resolve podcast UUID from pca.st redirect (no auth required)
        podcast_uuid, redirect_url = resolve_pca_url(pca_url)
        if not podcast_uuid:
            LOG.warning("pca_resolve_failed ep_uuid=%s skipping", ep_uuid)
            continue

        # Fetch episode metadata via Pocket Casts API
        bm_title = bm.get("title") or bm.get("content", {}).get("title", "") or ""
        bm_description = bm.get("content", {}).get("description", "") or ""
        raw_meta = fetch_episode_metadata(pc_email, pc_password, podcast_uuid, ep_uuid)
        if not raw_meta:
            raw_meta = {
                "title": bm_title or f"Episode {ep_uuid[:8]}",
                "show": "Unbekannt",
                "show_author": "",
                "description": bm_description,
                "mp3_url": "",
                "duration_seconds": 0,
                "published_at": "",
            }
        else:
            # PC API may return show info without episode title (episode not in user lists yet)
            if not raw_meta.get("title") and bm_title:
                raw_meta["title"] = bm_title
            if not raw_meta.get("title"):
                raw_meta["title"] = f"Episode {ep_uuid[:8]}"
            # If no episode description from API, use Karakeep bookmark description
            if not raw_meta.get("description") and bm_description:
                raw_meta["description"] = bm_description

        meta = {**raw_meta, "episode_uuid": ep_uuid, "pca_url": pca_url, "tags": bm_tags}
        title = meta["title"]
        slug = make_slug(title)
        full = is_full_path(bm_tags)
        LOG.info("ep_uuid=%s title=%r slug=%s path=%s", ep_uuid, title, slug, "full" if full else "light")

        # Content for LLM
        content = meta.get("description", "") or ""
        transcript: str | None = None

        if full:
            transcript = get_transcript(cfg, meta)
            content = transcript or content
            full_count += 1
        else:
            light_count += 1

        attempts = int(state.get("failed_attempts", {}).get(ep_uuid, 0))
        info = None
        if content:
            try:
                info = analyse(cfg, meta, content, full)
                bump(state, "llm_calls_total", "ok")
            except AnalyseFailed as exc:
                bump(state, "llm_calls_total", "error")
                attempts += 1
                if attempts < MAX_LLM_ATTEMPTS:
                    # Weder Notiz noch State -- der naechste Lauf holt es nach.
                    state.setdefault("failed_attempts", {})[ep_uuid] = attempts
                    save_state(state_path, state)
                    LOG.warning(
                        "llm_failed_retry_pending ep_uuid=%s attempt=%d/%d err=%s",
                        ep_uuid, attempts, MAX_LLM_ATTEMPTS, exc,
                    )
                    continue
                LOG.error("llm_failed_giving_up ep_uuid=%s attempts=%d err=%s",
                          ep_uuid, attempts, exc)
        if info is None:
            # Stub-Notiz. "llm_error" ist der Datenverlust-Kandidat und traegt
            # den Alert; ohne Inhalt ist "no_transcript" der legitime Fall.
            bump(state, "stub_notes_total",
                 "llm_error" if content else "no_transcript")
        note = build_note(meta, info, transcript, full)
        write_note(vault_root, resources_dir, slug, note)

        category = (info or {}).get("category", "Sonstiges")
        if category not in PODCAST_INDEX_CATEGORIES:
            category = "Sonstiges"
        desc = (info or {}).get("description_oneliner", title)
        lang = (info or {}).get("language", "DE")
        update_podcast_index(index_path, slug, title, desc, lang, category,
                              datetime.now().strftime("%Y-%m-%d"), meta.get("show", ""))

        processed_uuids.add(ep_uuid)
        state["processed_episode_uuids"] = list(processed_uuids)
        state.get("failed_attempts", {}).pop(ep_uuid, None)
        save_state(state_path, state)
        LOG.info("done ep_uuid=%s path=%s", ep_uuid, "full" if full else "light")
        processed_this_run += 1

    LOG.info("run_complete processed=%d full=%d light=%d", processed_this_run, full_count, light_count)
    _maybe_write_metrics(cfg, processed_uuids, processed_this_run, full_count, light_count, state)


def _maybe_write_metrics(cfg: dict, uuids: set, this_run: int, full: int, light: int,
                         state: dict | None = None) -> None:
    metrics_dir = cfg.get("metrics", {}).get("textfile_dir")
    if metrics_dir:
        write_metrics(metrics_dir, len(uuids), this_run, full, light, state)


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Karakeep Podcast Indexer (RFC-035)")
    p.add_argument("--config", default="/opt/karakeep-podcast-indexer/config.yaml")
    args = p.parse_args()
    main(args.config)
