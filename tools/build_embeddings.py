#!/usr/bin/env python3
"""Embed every chunk in library.db so the library can be searched by meaning.

Runs against local nomic-embed-text through Ollama — no cloud, no quota, and
it keeps working when the cloud allowance resets. 768 dimensions, stored as
float32 blobs alongside the chunks.

nomic-embed-text is an asymmetric model: documents want a "search_document: "
prefix and queries want "search_query: ". Both sides have to agree or
retrieval quality drops, so the prefix used here is mirrored in server.py.

Resumable — only chunks without a vector are processed.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import struct
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "library.db"

API = "http://localhost:11434/api/embed"
MODEL = "nomic-embed-text"
DOC_PREFIX = "search_document: "
BATCH = 64

write_lock = threading.Lock()


def embed(texts: list[str], timeout: int = 180) -> list[list[float]]:
    body = json.dumps({
        "model": MODEL,
        "input": [DOC_PREFIX + t for t in texts],
    }).encode()
    req = urllib.request.Request(API, data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())["embeddings"]


def pack(vec: list[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB, check_same_thread=False)
    con.execute("PRAGMA journal_mode=WAL")
    if args.force:
        con.execute("DELETE FROM vecs")
        con.commit()

    rows = con.execute(
        "SELECT c.id, c.text FROM chunks c "
        "LEFT JOIN vecs v ON v.chunk_id = c.id WHERE v.chunk_id IS NULL "
        + (f"LIMIT {int(args.limit)}" if args.limit else "")
    ).fetchall()

    total_chunks = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    print(f"{total_chunks:,} chunks in library, {len(rows):,} still to embed")
    if not rows:
        return 0

    batches = [rows[i:i + BATCH] for i in range(0, len(rows), BATCH)]
    started, done, failed = time.time(), 0, 0

    def run(batch):
        nonlocal done, failed
        ids = [r[0] for r in batch]
        texts = [r[1] for r in batch]
        for attempt in range(3):
            try:
                vecs = embed(texts)
                with write_lock:
                    con.executemany("INSERT OR REPLACE INTO vecs VALUES(?,?)",
                                    list(zip(ids, (pack(v) for v in vecs))))
                    done += len(batch)
                return
            except Exception:
                time.sleep(2 ** attempt)
        with write_lock:
            failed += len(batch)

    with ThreadPoolExecutor(args.workers) as pool:
        for i, _ in enumerate(pool.map(run, batches), 1):
            if i % 20 == 0 or i == len(batches):
                with write_lock:
                    con.commit()
                rate = done / max(time.time() - started, 1e-6)
                left = (len(rows) - done) / rate if rate else 0
                print(f"  {done:,}/{len(rows):,} embedded  failed={failed}  "
                      f"{rate:.0f}/s  eta {left/60:.1f}m", flush=True)
    con.commit()

    n = con.execute("SELECT COUNT(*) FROM vecs").fetchone()[0]
    dim = len(con.execute("SELECT embedding FROM vecs LIMIT 1").fetchone()[0]) // 4
    print(f"\n{n:,} vectors at {dim} dims -> {DB.name}")
    if failed:
        print(f"{failed:,} chunks failed — rerun to pick them up")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
