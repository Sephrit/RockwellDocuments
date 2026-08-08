#!/usr/bin/env python3
"""Pull the front matter out of every PDF in the library into a text cache.

Stage 1 of the enrichment pipeline (extract_text -> enrich_catalog ->
build_search_page). Nothing here touches the network: it reads the PDFs listed
in catalog.json and writes one JSON line per document to the cache.

What gets grabbed: the first few pages (cover, contents, "About This
Publication") plus the "Summary of Changes" page when there is one, since that
is where firmware revisions live. Everything after that is body text a summary
does not need.

Uses PyMuPDF. The first version used pypdf and it mangled the older
publications into letter-spaced text ("C o n tro lL o g ix 5 5 8 0"), which was
blamed on the PDFs until PyMuPDF read the same file as "ControlLogix 5580".
It is also about 17x faster. Do not switch back.

Resumable — rerunning skips documents already in the cache. Use --force to
redo them.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / ".index_cache"
TEXT_CACHE = CACHE_DIR / "text.jsonl"

FRONT_PAGES = 6         # cover + contents + about-this-publication
SCAN_PAGES = 14         # how deep to look for Summary of Changes
MAX_CHARS = 9000        # prompt budget for stage 2
# Graphics-heavy drive manuals run to 80 MB and cost seconds per page in pypdf.
# Past this size the Summary of Changes scan is not worth the wall clock.
BIG_PDF_MB = 20

SOC_RE = re.compile(r"summary of changes", re.I)
# Headings in the older 1794/1785 publications decode to glyph escapes.
GLYPH_RE = re.compile(r"/C\d{3,5}-?")
MIN_ALPHA = 100


def clean(text: str) -> str:
    """Tidy the extraction enough to be worth prompt tokens.

    Deliberately conservative. Letter-spaced covers ("C o n tro lL o g ix") are
    left alone: no rule reliably rejoins them without a lexicon, and the model
    reads them correctly anyway.
    """
    if not text:
        return ""
    # A control char sometimes stands in for a hyphen (PLC\x065 -> PLC-5).
    # Only between alphanumerics — elsewhere it is noise, so drop it.
    out = []
    for i, ch in enumerate(text):
        if unicodedata.category(ch) == "Cc" and ch not in "\n\t":
            prev = text[i - 1] if i else ""
            nxt = text[i + 1] if i + 1 < len(text) else ""
            out.append("-" if prev.isalnum() and nxt.isalnum() else "")
        else:
            out.append(ch)
    text = "".join(out)

    text = GLYPH_RE.sub(" ", text)
    text = re.sub(r"-{3,}", " ", text)        # dash runs left by dead glyphs
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def readable(text: str) -> bool:
    """Only screens out empty or image-only PDFs.

    There is no cheap local signal that separates good text from bad here. The
    letter-spaced manuals score *worse* on every ratio test than the
    genuinely-broken ones (1756-UM543 lands at 0.21 alpha, 1794-UM009 at 0.70),
    and the broken ones still carry usable body text and catalog numbers. So
    anything with real words goes to the model and it decides.
    """
    return sum(ch.isalpha() for ch in text) >= MIN_ALPHA


def extract(doc: dict) -> dict:
    path = ROOT / doc["path"]
    out = {"path": doc["path"], "text": "", "pages": 0, "status": "ok"}
    try:
        with pymupdf.open(str(path)) as pdf:
            out["pages"] = n = pdf.page_count

            chunks: list[str] = []
            for i in range(min(FRONT_PAGES, n)):
                chunks.append(pdf[i].get_text())

            # Summary of Changes carries the firmware revisions. PyMuPDF is
            # fast enough that this scan is no longer worth size-gating.
            for i in range(FRONT_PAGES, min(SCAN_PAGES, n)):
                page = pdf[i].get_text()
                if SOC_RE.search(page):
                    chunks.append(page)
                    break

        text = clean("\n".join(chunks))
        if not readable(text):
            out["status"] = "unreadable"
            text = ""
        out["text"] = text[:MAX_CHARS]
    except Exception as exc:  # a corrupt PDF should not stop the run
        out["status"] = f"error: {type(exc).__name__}: {exc}"[:200]
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="re-extract everything")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--limit", type=int, help="stop after N documents (smoke test)")
    args = ap.parse_args()

    catalog = json.loads((ROOT / "catalog.json").read_text())
    docs = catalog["documents"]

    CACHE_DIR.mkdir(exist_ok=True)
    done: set[str] = set()
    if TEXT_CACHE.exists() and not args.force:
        for line in TEXT_CACHE.read_text().splitlines():
            if line.strip():
                done.add(json.loads(line)["path"])
    elif args.force:
        TEXT_CACHE.unlink(missing_ok=True)

    todo = [d for d in docs if d["path"] not in done]
    if args.limit:
        todo = todo[: args.limit]

    print(f"{len(docs)} in catalog, {len(done)} cached, {len(todo)} to extract")
    if not todo:
        return 0

    # as_completed, not map: results are written the moment they land, so one
    # 80 MB manual cannot hold up everything finished behind it. Processes, not
    # threads — PyMuPDF segfaults when several threads open documents at once.
    counts = {"ok": 0, "unreadable": 0, "error": 0}
    started = time.time()
    with TEXT_CACHE.open("a") as fh, ProcessPoolExecutor(args.workers) as pool:
        futures = [pool.submit(extract, d) for d in todo]
        for i, fut in enumerate(as_completed(futures), 1):
            rec = fut.result()
            fh.write(json.dumps(rec) + "\n")
            key = rec["status"] if rec["status"] in counts else "error"
            counts[key] += 1
            if i % 25 == 0 or i == len(todo):
                fh.flush()
                rate = i / (time.time() - started)
                print(f"  {i}/{len(todo)}  ok={counts['ok']} "
                      f"unreadable={counts['unreadable']} error={counts['error']}  "
                      f"{rate:.1f}/s  eta {(len(todo)-i)/rate/60:.1f}m", flush=True)

    print(f"\ntext cache -> {TEXT_CACHE.relative_to(ROOT)}")
    if counts["unreadable"] or counts["error"]:
        print(f"{counts['unreadable']} unreadable, {counts['error']} failed to open "
              "— these fall back to filename-only enrichment in stage 2")
    return 0


if __name__ == "__main__":
    sys.exit(main())
