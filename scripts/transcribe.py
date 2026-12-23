#!/usr/bin/env python3
"""Resolve a Kikar program link, transcribe Hebrew speech, write transcript files."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, urlunparse

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "data" / "catalog.json"
TRANSCRIPTS_DIR = ROOT / "data" / "transcripts"
INDEX_PATH = TRANSCRIPTS_DIR / "index.json"
WHISPER_MODEL_ID = "ivrit-ai/whisper-large-v3-turbo-ct2"
GEMINI_MODEL_ID = "gemini-transcribe-1"
GEMINI_API_ROOT = "https://generativelanguage.googleapis.com"
USER_AGENT = "kikar-radio/1.0"
ALLOWED_PAGE_HOSTS = {"kikar.co.il", "www.kikar.co.il"}
ALLOWED_MEDIA_HOSTS = {"stream.kikar.co.il", "audios.kikar.co.il"}
MEDIA_EXT = (".mp4", ".mp3", ".m4a", ".aac", ".wav", ".ogg")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_INDEX_ITEMS = 50
CHUNK_SECONDS = 25 * 60
SEGMENT_SECONDS = 12


class TranscribeError(Exception):
    pass


class GeminiRetryable(TranscribeError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_url(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        raise TranscribeError("חסר קישור")
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"}:
        raise TranscribeError("הקישור חייב להתחיל ב־https")
    host = (parsed.hostname or "").lower()
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    cleaned = parsed._replace(scheme="https", netloc=host, path=path, params="", fragment="")
    return urlunparse(cleaned)


def classify_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    path = (parsed.path or "").lower()
    if host in ALLOWED_MEDIA_HOSTS:
        return "media"
    if host in ALLOWED_PAGE_HOSTS:
        if path.endswith(MEDIA_EXT):
            return "media"
        return "page"
    raise TranscribeError("אפשר לתמלל רק קישורים מאתר כיכר או מקבצי המדיה של כיכר")


def load_json(path: Path, fallback):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return fallback
    except json.JSONDecodeError as err:
        raise TranscribeError(f"קובץ JSON לא תקין: {path.name}") from err


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def catalog_match(url: str, catalog: dict) -> dict | None:
    items = catalog.get("items") or []
    for item in items:
        candidates = [item.get("link"), item.get("guid"), item.get("mediaUrl")]
        for candidate in candidates:
            if not candidate:
                continue
            try:
                if normalize_url(candidate) == url:
                    return item
            except TranscribeError:
                continue
    return None


def fetch_text(url: str) -> str:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*"},
    )
    try:
        with urllib.request.urlopen(req, timeout=40) as res:
            return res.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as err:
        raise TranscribeError(f"לא הצלחנו לפתוח את דף התוכנית (HTTP {err.code})") from err
    except urllib.error.URLError as err:
        raise TranscribeError("לא הצלחנו לפתוח את דף התוכנית") from err


def walk_ld(node, acc: dict) -> None:
    if isinstance(node, list):
        for item in node:
            walk_ld(item, acc)
        return
    if not isinstance(node, dict):
        return
    types = node.get("@type")
    type_list = types if isinstance(types, list) else [types]
    if "VideoObject" in type_list or "AudioObject" in type_list:
        content = node.get("contentUrl")
        if isinstance(content, str) and "/play_480p.mp4" in content:
            acc["mediaUrl"] = content
        duration = node.get("duration")
        if duration and not acc.get("durationIso"):
            acc["durationIso"] = str(duration)
        name = node.get("name")
        if isinstance(name, str) and not acc.get("title"):
            acc["title"] = name
    headline = node.get("headline")
    if isinstance(headline, str) and not acc.get("title"):
        acc["title"] = headline
    for value in node.values():
        walk_ld(value, acc)


def extract_media_from_html(html: str) -> dict:
    acc = {"mediaUrl": None, "durationIso": None, "title": None}
    for match in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>([\s\S]*?)</script>',
        html,
        flags=re.I,
    ):
        try:
            walk_ld(json.loads(match.group(1).strip()), acc)
        except json.JSONDecodeError:
            continue
    if not acc["mediaUrl"]:
        found = re.search(
            r"https://stream\.kikar\.co\.il/[0-9a-fA-F-]{36}/play_480p\.mp4",
            html,
        )
        if found:
            acc["mediaUrl"] = found.group(0)
    if acc["mediaUrl"]:
        acc["mediaUrl"] = acc["mediaUrl"].replace("\\u0026", "&").replace("&amp;", "&")
    return acc


def resolve_source(raw_url: str, catalog: dict | None = None) -> dict:
    url = normalize_url(raw_url)
    kind = classify_url(url)
    catalog = catalog if catalog is not None else load_json(CATALOG_PATH, {"items": []})
    matched = catalog_match(url, catalog)
    if matched and matched.get("mediaUrl"):
        media = normalize_url(matched["mediaUrl"])
        classify_url(media)
        return {
            "sourceUrl": url,
            "mediaUrl": media,
            "title": matched.get("title") or matched.get("seriesName") or "תוכנית מכיכר",
            "durationSec": matched.get("durationSec"),
            "catalogId": matched.get("id"),
            "resolvedBy": "catalog",
        }
    if kind == "media":
        return {
            "sourceUrl": url,
            "mediaUrl": url,
            "title": Path(urlparse(url).path).name or "קובץ מדיה",
            "durationSec": None,
            "catalogId": None,
            "resolvedBy": "direct",
        }
    html = fetch_text(url)
    extracted = extract_media_from_html(html)
    if not extracted.get("mediaUrl"):
        raise TranscribeError("לא מצאנו קובץ וידאו בדף הזה")
    media = normalize_url(extracted["mediaUrl"])
    classify_url(media)
    return {
        "sourceUrl": url,
        "mediaUrl": media,
        "title": extracted.get("title") or "תוכנית מכיכר",
        "durationSec": None,
        "catalogId": None,
        "resolvedBy": "page",
    }


def run_ffmpeg(args: list[str]) -> None:
    proc = subprocess.run(["ffmpeg", "-y", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        err = (proc.stderr or "")[-400:]
        raise TranscribeError(f"עיבוד השמע נכשל: {err}")


def extract_mp3(media_url: str, mp3_path: Path) -> None:
    run_ffmpeg(
        [
            "-i",
            media_url,
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "libmp3lame",
            "-b:a",
            "48k",
            str(mp3_path),
        ]
    )
    if not mp3_path.exists() or mp3_path.stat().st_size < 1000:
        raise TranscribeError("חילוץ השמע נכשל")


def media_duration_sec(path: Path) -> float:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    try:
        return float((proc.stdout or "").strip())
    except ValueError as err:
        raise TranscribeError("לא הצלחנו למדוד את אורך השמע") from err


def split_mp3(mp3_path: Path, dest_dir: Path, chunk_seconds: int = CHUNK_SECONDS) -> list[tuple[Path, float]]:
    duration = media_duration_sec(mp3_path)
    chunks = []
    start = 0.0
    index = 0
    while start < duration - 0.05:
        out = dest_dir / f"chunk-{index:02d}.mp3"
        run_ffmpeg(
            [
                "-ss",
                f"{start:.3f}",
                "-t",
                f"{chunk_seconds:.3f}",
                "-i",
                str(mp3_path),
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "48k",
                str(out),
            ]
        )
        chunks.append((out, start))
        start += chunk_seconds
        index += 1
    if not chunks:
        raise TranscribeError("פיצול השמע נכשל")
    return chunks


def gemini_key() -> str:
    return (os.environ.get("GEMINI_API_KEY") or "").strip()


def redact(text: str) -> str:
    key = gemini_key()
    cleaned = str(text or "")
    if key:
        cleaned = cleaned.replace(key, "[redacted]")
    cleaned = re.sub(r"key=[^&\s]+", "key=[redacted]", cleaned)
    return cleaned


def http_json(method: str, url: str, headers: dict, body: bytes | None = None, timeout: int = 120):
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            raw = res.read()
            return res.status, dict(res.headers), raw
    except urllib.error.HTTPError as err:
        raw = err.read() if err.fp else b""
        return err.code, dict(err.headers or {}), raw
    except urllib.error.URLError as err:
        raise GeminiRetryable("החיבור לשירות התמלול נכשל") from err


def parse_json_bytes(raw: bytes) -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def gemini_error_message(status: int, payload: dict, raw: bytes) -> str:
    err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    message = err.get("message") or raw.decode("utf-8", "replace")[:240]
    return redact(f"HTTP {status}: {message}".strip())


def is_limit_error(status: int, message: str) -> bool:
    text = message.lower()
    if status in {413, 429}:
        return True
    needles = (
        "rate limit",
        "quota",
        "resource exhausted",
        "too large",
        "payload",
        "token",
        "limit",
        "exceed",
    )
    return status in {400, 403, 500, 503} and any(item in text for item in needles)


def upload_gemini_file(path: Path, mime_type: str = "audio/mpeg") -> dict:
    key = gemini_key()
    if not key:
        raise TranscribeError("חסר מפתח Gemini")
    size = path.stat().st_size
    start_headers = {
        "x-goog-api-key": key,
        "X-Goog-Upload-Protocol": "resumable",
        "X-Goog-Upload-Command": "start",
        "X-Goog-Upload-Header-Content-Length": str(size),
        "X-Goog-Upload-Header-Content-Type": mime_type,
        "Content-Type": "application/json",
    }
    status, headers, raw = http_json(
        "POST",
        f"{GEMINI_API_ROOT}/upload/v1beta/files",
        start_headers,
        json.dumps({"file": {"display_name": path.name}}).encode("utf-8"),
        timeout=60,
    )
    if status >= 400:
        payload = parse_json_bytes(raw)
        message = gemini_error_message(status, payload, raw)
        if is_limit_error(status, message):
            raise GeminiRetryable(message)
        raise TranscribeError(f"העלאת השמע נכשלה ({message})")
    upload_url = headers.get("X-Goog-Upload-URL") or headers.get("x-goog-upload-url")
    if not upload_url:
        raise TranscribeError("העלאת השמע נכשלה")
    upload_headers = {
        "Content-Length": str(size),
        "X-Goog-Upload-Offset": "0",
        "X-Goog-Upload-Command": "upload, finalize",
    }
    status, _, raw = http_json("POST", upload_url, upload_headers, path.read_bytes(), timeout=180)
    payload = parse_json_bytes(raw)
    if status >= 400:
        message = gemini_error_message(status, payload, raw)
        if is_limit_error(status, message):
            raise GeminiRetryable(message)
        raise TranscribeError(f"העלאת השמע נכשלה ({message})")
    info = payload.get("file") if isinstance(payload.get("file"), dict) else payload
    name = info.get("name")
    uri = info.get("uri")
    if not name or not uri:
        raise TranscribeError("העלאת השמע לא החזירה קובץ")
    for _ in range(30):
        state = (info.get("state") or "").upper()
        if state in {"", "ACTIVE", "STATE_ACTIVE"}:
            return {"name": name, "uri": uri, "mime_type": info.get("mimeType") or mime_type}
        if state in {"FAILED", "STATE_FAILED"}:
            raise TranscribeError("עיבוד קובץ השמע נכשל")
        time.sleep(2)
        status, _, raw = http_json(
            "GET",
            f"{GEMINI_API_ROOT}/v1beta/{name}",
            {"x-goog-api-key": key},
            timeout=40,
        )
        info = parse_json_bytes(raw)
        if status >= 400:
            raise TranscribeError("בדיקת קובץ השמע נכשלה")
    raise TranscribeError("קובץ השמע לא היה מוכן בזמן")


def delete_gemini_file(name: str) -> None:
    key = gemini_key()
    if not key or not name:
        return
    try:
        http_json("DELETE", f"{GEMINI_API_ROOT}/v1beta/{name}", {"x-goog-api-key": key}, timeout=30)
    except TranscribeError:
        pass


def parse_offset(value) -> float:
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, dict):
        seconds = float(value.get("seconds") or 0)
        nanos = float(value.get("nanos") or 0)
        return seconds + nanos / 1_000_000_000
    text = str(value).strip()
    if text.endswith("s"):
        text = text[:-1]
    try:
        return float(text)
    except ValueError:
        return 0.0


def content_nodes(payload: dict) -> list[dict]:
    nodes = []
    for step in payload.get("steps") or []:
        if not isinstance(step, dict):
            continue
        content = step.get("content")
        if isinstance(content, list):
            nodes.extend(item for item in content if isinstance(item, dict))
        elif isinstance(content, dict):
            nodes.append(content)
    if not nodes and isinstance(payload.get("output"), dict):
        nodes.append(payload["output"])
    return nodes


def words_from_gemini(payload: dict) -> tuple[str, list[dict]]:
    texts = []
    words = []
    for node in content_nodes(payload):
        text = node.get("text")
        if isinstance(text, str) and text.strip():
            texts.append(text.strip())
        for annotation in node.get("annotations") or []:
            if not isinstance(annotation, dict):
                continue
            kind = annotation.get("type") or annotation.get("annotationType")
            info = annotation.get("word_info") or annotation.get("wordInfo") or annotation
            has_timing = any(
                key in info for key in ("start_offset", "startOffset", "end_offset", "endOffset")
            )
            if kind and kind != "word_info" and not has_timing:
                continue
            word = (info.get("text") or annotation.get("text") or "").strip()
            if not word:
                continue
            words.append(
                {
                    "text": word,
                    "start": parse_offset(info.get("start_offset") or info.get("startOffset")),
                    "end": parse_offset(info.get("end_offset") or info.get("endOffset")),
                }
            )
    full = " ".join(texts).strip() or " ".join(item["text"] for item in words).strip()
    return full, words


def group_words(words: list[dict], offset: float = 0.0) -> list[dict]:
    segments = []
    current = []
    start = None
    end = None
    for word in words:
        word_start = float(word["start"]) + offset
        word_end = float(word["end"]) + offset
        if start is None:
            start = word_start
        current.append(word["text"])
        end = word_end
        closing = word["text"].endswith((".", "?", "!", "׃", "…"))
        if closing or (end - start) >= SEGMENT_SECONDS:
            segments.append({"start": round(start, 2), "end": round(end, 2), "text": " ".join(current).strip()})
            current = []
            start = None
            end = None
    if current and start is not None:
        segments.append({"start": round(start, 2), "end": round(end or start, 2), "text": " ".join(current).strip()})
    return segments


def transcribe_gemini_file(path: Path) -> tuple[str, list[dict]]:
    uploaded = upload_gemini_file(path)
    key = gemini_key()
    body = {
        "model": GEMINI_MODEL_ID,
        "input": [
            {
                "type": "audio",
                "uri": uploaded["uri"],
                "mime_type": uploaded["mime_type"],
            }
        ],
        "generation_config": {
            "transcription_config": {
                "language_codes": ["he-IL"],
                "mode": {"type": "verbatim", "timestamp_granularities": ["word"]},
            }
        },
    }
    try:
        last_error = None
        for attempt in range(3):
            status, _, raw = http_json(
                "POST",
                f"{GEMINI_API_ROOT}/v1beta/interactions",
                {"x-goog-api-key": key, "Content-Type": "application/json"},
                json.dumps(body).encode("utf-8"),
                timeout=300,
            )
            payload = parse_json_bytes(raw)
            if status < 400:
                text, words = words_from_gemini(payload)
                if not text:
                    raise TranscribeError("התמלול יצא ריק")
                return text, words
            message = gemini_error_message(status, payload, raw)
            last_error = message
            if status == 429 and attempt < 2:
                time.sleep(8 * (attempt + 1))
                continue
            if is_limit_error(status, message):
                raise GeminiRetryable(message)
            raise TranscribeError(f"התמלול נכשל ({message})")
        raise GeminiRetryable(last_error or "התמלול נכשל")
    finally:
        delete_gemini_file(uploaded["name"])


def transcribe_gemini_mp3(mp3_path: Path) -> tuple[str, list[dict], float]:
    duration = media_duration_sec(mp3_path)
    try:
        print("gemini full file", flush=True)
        text, words = transcribe_gemini_file(mp3_path)
        segments = group_words(words) if words else [{"start": 0.0, "end": round(duration, 2), "text": text}]
        return text, segments, duration
    except GeminiRetryable as err:
        print(f"gemini full file limited, splitting: {redact(str(err))}", flush=True)
    with tempfile.TemporaryDirectory(prefix="kikar-tx-chunks-") as tmp:
        chunks = split_mp3(mp3_path, Path(tmp))
        texts = []
        segments = []
        for path, offset in chunks:
            print(f"gemini chunk offset={offset:.1f}", flush=True)
            text, words = transcribe_gemini_file(path)
            texts.append(text)
            if words:
                segments.extend(group_words(words, offset))
            elif text:
                segments.append(
                    {
                        "start": round(offset, 2),
                        "end": round(offset + media_duration_sec(path), 2),
                        "text": text,
                    }
                )
        merged = "\n".join(part for part in texts if part).strip()
        if not merged:
            raise TranscribeError("התמלול יצא ריק")
        return merged, segments, duration


def transcribe_whisper(audio_path: Path) -> tuple[str, list[dict], float]:
    from faster_whisper import WhisperModel

    threads = max(1, os.cpu_count() or 4)
    model = WhisperModel(WHISPER_MODEL_ID, device="cpu", compute_type="int16", cpu_threads=threads)
    segments_iter, info = model.transcribe(
        str(audio_path),
        language="he",
        vad_filter=True,
        beam_size=5,
        condition_on_previous_text=True,
    )
    segments = []
    parts = []
    for seg in segments_iter:
        text = (seg.text or "").strip()
        if not text:
            continue
        segments.append(
            {
                "start": round(float(seg.start), 2),
                "end": round(float(seg.end), 2),
                "text": text,
            }
        )
        parts.append(text)
        print(f"[{seg.start:.1f}-{seg.end:.1f}] {text}", flush=True)
    duration = float(getattr(info, "duration", 0) or 0) or media_duration_sec(audio_path)
    return "\n".join(parts).strip(), segments, duration


def format_timestamp(seconds: float) -> str:
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def transcript_txt(record: dict) -> str:
    lines = [
        record.get("title") or "תמלול",
        record.get("sourceUrl") or "",
        "",
    ]
    for seg in record.get("segments") or []:
        lines.append(f"[{format_timestamp(seg['start'])}] {seg['text']}")
    if not record.get("segments") and record.get("text"):
        lines.append(record["text"])
    return "\n".join(lines).strip() + "\n"


def update_index(record: dict) -> None:
    index = load_json(INDEX_PATH, {"schemaVersion": 1, "updatedAt": None, "items": []})
    items = [item for item in (index.get("items") or []) if item.get("id") != record["id"]]
    items.insert(
        0,
        {
            "id": record["id"],
            "title": record.get("title"),
            "sourceUrl": record.get("sourceUrl"),
            "mediaUrl": record.get("mediaUrl"),
            "status": record.get("status"),
            "createdAt": record.get("createdAt"),
            "finishedAt": record.get("finishedAt"),
            "durationSec": record.get("durationSec"),
            "engine": record.get("engine"),
            "error": record.get("error"),
        },
    )
    index = {
        "schemaVersion": 1,
        "updatedAt": utc_now(),
        "items": items[:MAX_INDEX_ITEMS],
    }
    write_json(INDEX_PATH, index)


def write_record(record: dict) -> None:
    TRANSCRIPTS_DIR.mkdir(parents=True, exist_ok=True)
    write_json(TRANSCRIPTS_DIR / f"{record['id']}.json", record)
    if record.get("status") == "done":
        (TRANSCRIPTS_DIR / f"{record['id']}.txt").write_text(transcript_txt(record), encoding="utf-8")
    update_index(record)


def choose_engine(requested: str) -> str:
    if requested == "whisper":
        return "whisper"
    if requested == "gemini":
        if not gemini_key():
            raise TranscribeError("חסר מפתח Gemini")
        return "gemini"
    return "gemini" if gemini_key() else "whisper"


def run_job(url: str, job_id: str, engine: str) -> dict:
    if not JOB_ID_RE.match(job_id):
        raise TranscribeError("מזהה העבודה אינו תקין")
    created = utc_now()
    resolved = resolve_source(url)
    print(f"resolved {resolved['resolvedBy']} {resolved['mediaUrl']}", flush=True)
    chosen = choose_engine(engine)
    print(f"engine {chosen}", flush=True)
    with tempfile.TemporaryDirectory(prefix="kikar-tx-") as tmp:
        mp3_path = Path(tmp) / "audio.mp3"
        print("extracting audio", flush=True)
        extract_mp3(resolved["mediaUrl"], mp3_path)
        print("transcribing", flush=True)
        if chosen == "gemini":
            try:
                text, segments, duration = transcribe_gemini_mp3(mp3_path)
                model = GEMINI_MODEL_ID
            except Exception as err:
                if engine == "gemini":
                    raise TranscribeError(redact(str(err))) from err
                print(f"gemini failed, falling back to whisper: {redact(str(err))}", flush=True)
                chosen = "whisper"
                text, segments, duration = transcribe_whisper(mp3_path)
                model = WHISPER_MODEL_ID
        else:
            text, segments, duration = transcribe_whisper(mp3_path)
            model = WHISPER_MODEL_ID
    if not text:
        raise TranscribeError("התמלול יצא ריק")
    record = {
        "id": job_id,
        "status": "done",
        "sourceUrl": resolved["sourceUrl"],
        "mediaUrl": resolved["mediaUrl"],
        "title": resolved["title"],
        "catalogId": resolved.get("catalogId"),
        "resolvedBy": resolved["resolvedBy"],
        "createdAt": created,
        "finishedAt": utc_now(),
        "durationSec": round(duration, 1),
        "engine": chosen,
        "model": model,
        "language": "he",
        "text": text,
        "segments": segments,
        "error": None,
    }
    write_record(record)
    return record


def write_failure(job_id: str, url: str, message: str) -> None:
    if not JOB_ID_RE.match(job_id or ""):
        return
    record = {
        "id": job_id,
        "status": "error",
        "sourceUrl": url,
        "mediaUrl": None,
        "title": None,
        "createdAt": utc_now(),
        "finishedAt": utc_now(),
        "durationSec": None,
        "engine": None,
        "model": None,
        "language": "he",
        "text": "",
        "segments": [],
        "error": redact(message),
    }
    write_record(record)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--job-id", default="")
    parser.add_argument("--engine", choices=("auto", "gemini", "whisper"), default="auto")
    parser.add_argument("--resolve-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.resolve_only:
            print(json.dumps(resolve_source(args.url), ensure_ascii=False, indent=2))
            return 0
        if not args.job_id:
            raise TranscribeError("חסר מזהה עבודה")
        record = run_job(args.url, args.job_id, args.engine)
        print(f"wrote {record['id']} engine={record['engine']} chars={len(record['text'])}", flush=True)
        return 0
    except TranscribeError as err:
        print(f"error: {redact(str(err))}", file=sys.stderr)
        if args.job_id and not args.resolve_only and args.engine != "gemini":
            write_failure(args.job_id, args.url, str(err))
        return 1
    except Exception as err:
        print(f"error: {redact(str(err))}", file=sys.stderr)
        if args.job_id and not args.resolve_only and args.engine != "gemini":
            write_failure(args.job_id, args.url, "התמלול נכשל")
        return 1


if __name__ == "__main__":
    sys.exit(main())
