#!/usr/bin/env python3
"""Ask a model what each document actually covers.

Stage 2 of the enrichment pipeline. Reads the text cache from extract_text.py
and asks an Ollama model for the things a filename cannot tell you: every
catalog number the document applies to, firmware revisions, and the questions
it answers. Writes one JSON line per document.

Runs against Ollama cloud models by default (deepseek-v4-flash:cloud), which
means requests leave the machine. This library is public vendor literature, so
that is fine here — do not point this script at anything that isn't.

Note on structured output: the cloud proxy ignores a JSON-schema `format`
object and answers in prose. `format: "json"` plus an explicit list of keys in
the prompt does hold, so that is what this uses, with a repair pass and a
smarter fallback model for the stragglers.

Resumable — rerunning picks up whatever isn't already in the output file.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / ".index_cache"
TEXT_CACHE = CACHE_DIR / "text.jsonl"
OUT_CACHE = CACHE_DIR / "enriched.jsonl"

API = "http://localhost:11434/api/chat"
PRIMARY = "deepseek-v4-flash:cloud"
FALLBACK = "qwen3.5:397b-cloud"   # for documents the fast model fumbles

FIELDS = """summary          - 2-3 sentences: what this document covers and when an engineer would reach for it
catalog_numbers  - array of every Allen-Bradley/vendor catalog number the document applies to (e.g. "1769-ADN", "PowerFlex 525"). [] if none stated.
product_family   - the product line, e.g. "CompactLogix 5370", "PowerFlex 750", "Kinetix 5700". "" if unclear.
doc_type         - one of: Installation Instructions, User Manual, Reference Manual, Programming Manual, Technical Data, Selection Guide, Application Technique, Quick Start, White Paper, Release Notes, Other
firmware_revisions - array of firmware/software revisions named (e.g. "v32.011", "Series B"). [] if none.
topics           - 4-8 lowercase keywords an engineer would search for
answers          - array of 2-4 concrete questions this document answers, phrased as an engineer would ask them
publication_date - "Month YYYY" from the publication line, or "" """

PROMPT = """You are indexing a Rockwell Automation controls-engineering document library.

Filename: {filename}
Category: {category_name}

Front matter of the document:
---
{text}
---

Return ONLY a JSON object with exactly these keys:
{fields}

Base every field on the text above. Do not invent catalog numbers or revisions
that are not stated. No prose, no markdown, JSON only."""

FILENAME_ONLY = """You are indexing a Rockwell Automation controls-engineering document library.

This document's text could not be extracted, so infer only what the filename
supports and leave the rest empty.

Filename: {filename}
Category: {category_name}

Return ONLY a JSON object with exactly these keys:
{fields}

Leave arrays empty and strings "" wherever the filename gives no basis. Do not
guess firmware revisions. No prose, no markdown, JSON only."""

KEYS = ["summary", "catalog_numbers", "product_family", "doc_type",
        "firmware_revisions", "topics", "answers", "publication_date"]
ARRAY_KEYS = {"catalog_numbers", "firmware_revisions", "topics", "answers"}

print_lock = threading.Lock()
write_lock = threading.Lock()
stats = {"ok": 0, "fallback": 0, "failed": 0, "prompt_tokens": 0, "eval_tokens": 0}


def call(model: str, prompt: str, timeout: int) -> tuple[str, int, int]:
    body = json.dumps({
        "model": model,
        "stream": False,
        "think": False,
        "format": "json",
        "options": {"temperature": 0},
        "messages": [{"role": "user", "content": prompt}],
    }).encode()
    req = urllib.request.Request(API, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read())
    return (data["message"]["content"],
            data.get("prompt_eval_count", 0),
            data.get("eval_count", 0))


def coerce(raw: str) -> dict | None:
    """Parse the reply, tolerating a stray code fence or trailing prose."""
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)      # first balanced-ish object
        if not m:
            return None
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError:
            return None
    if not isinstance(obj, dict) or "summary" not in obj:
        return None

    out = {}
    for k in KEYS:
        v = obj.get(k, [] if k in ARRAY_KEYS else "")
        if k in ARRAY_KEYS:
            if isinstance(v, str):
                v = [s.strip() for s in v.split(",") if s.strip()]
            elif not isinstance(v, list):
                v = []
            out[k] = [str(x).strip() for x in v if str(x).strip()]
        else:
            out[k] = str(v).strip() if v is not None else ""
    return out


def enrich(job: dict, timeout: int, retries: int) -> dict:
    doc, text = job["doc"], job["text"]
    template = PROMPT if text else FILENAME_ONLY
    prompt = template.format(filename=doc["filename"],
                             category_name=doc.get("category_name", ""),
                             text=text, fields=FIELDS)

    for attempt in range(retries):
        model = PRIMARY if attempt < retries - 1 else FALLBACK
        try:
            raw, ptok, etok = call(model, prompt, timeout)
            with write_lock:
                stats["prompt_tokens"] += ptok
                stats["eval_tokens"] += etok
            parsed = coerce(raw)
            if parsed:
                parsed["path"] = doc["path"]
                parsed["_model"] = model
                parsed["_text_ok"] = bool(text)
                with write_lock:
                    stats["fallback" if model == FALLBACK else "ok"] += 1
                return parsed
        except (urllib.error.URLError, TimeoutError, OSError,
                json.JSONDecodeError, KeyError):
            pass
        time.sleep(min(2 ** attempt, 8))

    with write_lock:
        stats["failed"] += 1
    return {"path": doc["path"], "_failed": True}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--timeout", type=int, default=180)
    ap.add_argument("--retries", type=int, default=3)
    ap.add_argument("--limit", type=int, help="stop after N documents")
    ap.add_argument("--retry-failed", action="store_true",
                    help="re-run documents previously recorded as failed")
    args = ap.parse_args()

    catalog = json.loads((ROOT / "catalog.json").read_text())
    by_path = {d["path"]: d for d in catalog["documents"]}

    if not TEXT_CACHE.exists():
        print("no text cache — run tools/extract_text.py first", file=sys.stderr)
        return 1
    texts = {}
    for line in TEXT_CACHE.read_text().splitlines():
        if line.strip():
            rec = json.loads(line)
            texts[rec["path"]] = rec["text"]

    done: set[str] = set()
    keep: list[str] = []
    if OUT_CACHE.exists():
        for line in OUT_CACHE.read_text().splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if args.retry_failed and rec.get("_failed"):
                continue
            done.add(rec["path"])
            keep.append(line)
        if args.retry_failed:
            OUT_CACHE.write_text("\n".join(keep) + ("\n" if keep else ""))

    jobs = [{"doc": by_path[p], "text": t}
            for p, t in texts.items() if p in by_path and p not in done]
    if args.limit:
        jobs = jobs[: args.limit]

    print(f"{len(texts)} extracted, {len(done)} enriched, {len(jobs)} to do")
    print(f"model {PRIMARY} (fallback {FALLBACK}), {args.workers} workers\n")
    if not jobs:
        return 0

    started = time.time()
    with OUT_CACHE.open("a") as fh, ThreadPoolExecutor(args.workers) as pool:
        futures = [pool.submit(enrich, j, args.timeout, args.retries) for j in jobs]
        for i, fut in enumerate(as_completed(futures), 1):
            rec = fut.result()
            with write_lock:
                fh.write(json.dumps(rec) + "\n")
                if i % 10 == 0:
                    fh.flush()
            if i % 25 == 0 or i == len(jobs):
                elapsed = time.time() - started
                rate = i / elapsed
                eta = (len(jobs) - i) / rate if rate else 0
                with print_lock:
                    print(f"  {i}/{len(jobs)}  ok={stats['ok']} "
                          f"fallback={stats['fallback']} failed={stats['failed']}  "
                          f"{rate:.2f} doc/s  eta {eta/60:.1f}m  "
                          f"tok in={stats['prompt_tokens']:,} out={stats['eval_tokens']:,}")

    print(f"\nenriched -> {OUT_CACHE.relative_to(ROOT)}")
    print(f"tokens: {stats['prompt_tokens']:,} in / {stats['eval_tokens']:,} out")
    if stats["failed"]:
        print(f"{stats['failed']} failed — rerun with --retry-failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
