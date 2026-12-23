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
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse, urlunparse

ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = ROOT / "data" / "catalog.json"
TRANSCRIPTS_DIR = ROOT / "data" / "transcripts"
INDEX_PATH = TRANSCRIPTS_DIR / "index.json"
MODEL_ID = "ivrit-ai/whisper-large-v3-turbo-ct2"
USER_AGENT = "kikar-radio/1.0"
ALLOWED_PAGE_HOSTS = {"kikar.co.il", "www.kikar.co.il"}
ALLOWED_MEDIA_HOSTS = {"stream.kikar.co.il", "audios.kikar.co.il"}
MEDIA_EXT = (".mp4", ".mp3", ".m4a", ".aac", ".wav", ".ogg")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
MAX_INDEX_ITEMS = 50


class TranscribeError(Exception):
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


def run_ffmpeg(media_url: str, wav_path: Path) -> None:
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        media_url,
        "-vn",
        "-ac",
        "1",
        "-ar",
        "16000",
        "-f",
        "wav",
        str(wav_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 1000:
        err = (proc.stderr or "")[-400:]
        raise TranscribeError(f"חילוץ השמע נכשל: {err}")


def wav_duration_sec(wav_path: Path) -> float:
    import wave

    with wave.open(str(wav_path), "rb") as handle:
        frames = handle.getnframes()
        rate = handle.getframerate() or 16000
        return frames / float(rate)


def transcribe_wav(wav_path: Path) -> tuple[str, list[dict], float]:
    from faster_whisper import WhisperModel

    threads = max(1, os.cpu_count() or 4)
    model = WhisperModel(MODEL_ID, device="cpu", compute_type="int16", cpu_threads=threads)
    segments_iter, info = model.transcribe(
        str(wav_path),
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
    duration = float(getattr(info, "duration", 0) or 0) or wav_duration_sec(wav_path)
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


def run_job(url: str, job_id: str) -> dict:
    if not JOB_ID_RE.match(job_id):
        raise TranscribeError("מזהה העבודה אינו תקין")
    created = utc_now()
    resolved = resolve_source(url)
    print(f"resolved {resolved['resolvedBy']} {resolved['mediaUrl']}", flush=True)
    with tempfile.TemporaryDirectory(prefix="kikar-tx-") as tmp:
        wav_path = Path(tmp) / "audio.wav"
        print("extracting audio", flush=True)
        run_ffmpeg(resolved["mediaUrl"], wav_path)
        print("transcribing", flush=True)
        text, segments, duration = transcribe_wav(wav_path)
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
        "model": MODEL_ID,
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
        "model": MODEL_ID,
        "language": "he",
        "text": "",
        "segments": [],
        "error": message,
    }
    write_record(record)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--job-id", default="")
    parser.add_argument("--resolve-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.resolve_only:
            print(json.dumps(resolve_source(args.url), ensure_ascii=False, indent=2))
            return 0
        if not args.job_id:
            raise TranscribeError("חסר מזהה עבודה")
        record = run_job(args.url, args.job_id)
        print(f"wrote {record['id']} chars={len(record['text'])}", flush=True)
        return 0
    except TranscribeError as err:
        print(f"error: {err}", file=sys.stderr)
        if args.job_id and not args.resolve_only:
            write_failure(args.job_id, args.url, str(err))
        return 1
    except Exception as err:
        print(f"error: {err}", file=sys.stderr)
        if args.job_id and not args.resolve_only:
            write_failure(args.job_id, args.url, "התמלול נכשל")
        return 1


if __name__ == "__main__":
    sys.exit(main())
