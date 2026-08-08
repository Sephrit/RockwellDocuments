#!/usr/bin/env python3
"""Extract every page of every PDF into library.db.

This is the full-text pass, separate from extract_text.py's front-matter pass.
It walks all 84k pages in the library, splits each page into overlapping
chunks, and stores them in SQLite with an FTS5 index over the text.

Page numbers are kept on every chunk so answers can cite "1756-UM543 p.147"
and link straight to that page in the viewer.

Uses PyMuPDF, not pypdf. It is ~17x faster over this library (minutes instead
of hours for 85k pages) and, more importantly, it does not produce the
letter-spaced garbage pypdf returns for the older publications — pypdf renders
the 1756-UM543 cover as "C o n tro lL o g ix", PyMuPDF reads "ControlLogix".
That corruption was the extractor, not the PDFs.

Resumable at document granularity — a killed run re-does only the document it
was in the middle of. Rerun freely.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import time

from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import pymupdf

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "library.db"
ENRICHED = ROOT / ".index_cache" / "enriched.jsonl"

CHUNK = 1800        # characters
OVERLAP = 200
MIN_CHUNK = 80      # below this a chunk is page furniture, not content

GLYPH_RE = re.compile(r"/C\d{3,5}-?")
CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
DASHES_RE = re.compile(r"-{3,}")
SPACES_RE = re.compile(r"[ \t]+")
BLANKS_RE = re.compile(r"\n{3,}")

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS docs(
  path TEXT PRIMARY KEY,
  publication TEXT, title TEXT, category TEXT, category_name TEXT,
  family TEXT, doc_type TEXT, pubdate TEXT, revision TEXT,
  pages INTEGER, size_mb REAL, summary TEXT,
  topics TEXT, answers TEXT, catalog_numbers TEXT, unverified TEXT,
  fulltext_done INTEGER DEFAULT 0,
  fingerprint TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY,
  path TEXT NOT NULL,
  page INTEGER NOT NULL,
  ord INTEGER NOT NULL,
  text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts
  USING fts5(text, content='chunks', content_rowid='id', tokenize='porter unicode61');

CREATE TABLE IF NOT EXISTS vecs(
  chunk_id INTEGER PRIMARY KEY,
  embedding BLOB NOT NULL
);
"""


def clean(text: str) -> str:
    """Regex-only, because this runs over ~85k pages.

    An earlier version walked the string character by character calling
    unicodedata.category() on each one to rebuild hyphens from control
    characters. That was a workaround for pypdf's mangled output and it cost
    more wall clock than the PDF parsing did. PyMuPDF does not produce that
    damage, so control characters are simply dropped.
    """
    if not text:
        return ""
    text = CTRL_RE.sub("", text)
    text = GLYPH_RE.sub(" ", text)
    text = DASHES_RE.sub(" ", text)
    text = SPACES_RE.sub(" ", text)
    return BLANKS_RE.sub("\n\n", text).strip()


def split(text: str) -> list[str]:
    """Overlapping windows, preferring to break at a sentence or newline."""
    if len(text) <= CHUNK:
        return [text] if len(text) >= MIN_CHUNK else []
    out, i = [], 0
    while i < len(text):
        end = min(i + CHUNK, len(text))
        if end < len(text):
            window = text[i:end]
            brk = max(window.rfind("\n"), window.rfind(". "))
            if brk > CHUNK * 0.5:
                end = i + brk + 1
        piece = text[i:end].strip()
        if len(piece) >= MIN_CHUNK:
            out.append(piece)
        if end >= len(text):
            break
        i = max(end - OVERLAP, i + 1)
    return out


def read_doc(path_rel: str) -> tuple[str, list[tuple[int, int, str]], str]:
    """-> (path, [(page, ord, text)], status)"""
    rows: list[tuple[int, int, str]] = []
    try:
        with pymupdf.open(str(ROOT / path_rel)) as doc:
            for pno in range(doc.page_count):
                try:
                    body = clean(doc[pno].get_text())
                except Exception:
                    continue
                for k, piece in enumerate(split(body)):
                    rows.append((pno + 1, k, piece))
        return path_rel, rows, "ok"
    except Exception as exc:
        return path_rel, rows, f"error: {type(exc).__name__}"


def migrate(con: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created."""
    have = {r[1] for r in con.execute("PRAGMA table_info(docs)")}
    for col, decl in (("fingerprint", "TEXT DEFAULT ''"),
                      ("fulltext_done", "INTEGER DEFAULT 0")):
        if col not in have:
            con.execute(f"ALTER TABLE docs ADD COLUMN {col} {decl}")
    con.commit()


def fingerprint(path_rel: str) -> str:
    """Cheap change detector: size + mtime. Catches a re-downloaded revision."""
    try:
        st = (ROOT / path_rel).stat()
        return f"{st.st_size}:{int(st.st_mtime)}"
    except OSError:
        return ""


def load_docs(con: sqlite3.Connection) -> None:
    """Sync the docs table to the enriched catalog.

    Handles the three things that happen as the library grows: documents added
    (inserted, unread), documents replaced by a newer revision at the same path
    (fingerprint changes, so their chunks are dropped and they are re-read),
    and documents removed from the catalog (their rows and chunks go too).
    """
    payload = json.loads((ROOT / "catalog_enriched.json").read_text())
    con.executemany(
        """INSERT INTO docs(path,publication,title,category,category_name,family,
                            doc_type,pubdate,revision,pages,size_mb,summary,
                            topics,answers,catalog_numbers,unverified)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(path) DO UPDATE SET
             summary=excluded.summary, family=excluded.family,
             doc_type=excluded.doc_type, pubdate=excluded.pubdate,
             revision=excluded.revision, topics=excluded.topics,
             answers=excluded.answers, catalog_numbers=excluded.catalog_numbers,
             unverified=excluded.unverified""",
        [(d["path"], d.get("publication", ""), d.get("title", ""),
          d.get("category", ""), d.get("category_name", ""),
          d.get("product_family", ""), d.get("doc_type", ""),
          d.get("publication_date", ""), d.get("revision", ""),
          0, d.get("size_mb", 0), d.get("summary", ""),
          json.dumps(d.get("topics", [])), json.dumps(d.get("answers", [])),
          json.dumps(d.get("catalog_numbers", [])),
          json.dumps(d.get("catalog_numbers_unverified", [])))
         for d in payload["documents"]],
    )

    catalog_paths = {d["path"] for d in payload["documents"]}

    # Replaced revisions: same path, different file on disk.
    stale = []
    for path, old in con.execute("SELECT path, fingerprint FROM docs").fetchall():
        if path not in catalog_paths:
            continue
        now = fingerprint(path)
        if now and now != old:
            stale.append((now, path))
    for now, path in stale:
        con.execute("DELETE FROM vecs WHERE chunk_id IN "
                    "(SELECT id FROM chunks WHERE path=?)", (path,))
        con.execute("DELETE FROM chunks WHERE path=?", (path,))
        con.execute("UPDATE docs SET fulltext_done=0, fingerprint=? WHERE path=?",
                    (now, path))

    # Documents dropped from the catalog.
    gone = [p for (p,) in con.execute("SELECT path FROM docs")
            if p not in catalog_paths]
    for path in gone:
        con.execute("DELETE FROM vecs WHERE chunk_id IN "
                    "(SELECT id FROM chunks WHERE path=?)", (path,))
        con.execute("DELETE FROM chunks WHERE path=?", (path,))
        con.execute("DELETE FROM docs WHERE path=?", (path,))

    con.commit()
    if stale or gone:
        print(f"catalog sync: {len(stale)} replaced, {len(gone)} removed")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    migrate(con)
    load_docs(con)

    if args.force:
        con.executescript("DELETE FROM chunks; DELETE FROM chunks_fts; "
                          "DELETE FROM vecs; UPDATE docs SET fulltext_done=0;")
        con.commit()

    todo = [r[0] for r in con.execute(
        "SELECT path FROM docs WHERE fulltext_done=0 ORDER BY size_mb")]
    if args.limit:
        todo = todo[: args.limit]
    total = con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    print(f"{total} documents, {len(todo)} still to read")
    if not todo:
        return 0

    # Processes, not threads. PyMuPDF segfaults when several threads open
    # documents concurrently, and processes sidestep the GIL as a bonus.
    started, nchunks, errs = time.time(), 0, 0
    with ProcessPoolExecutor(args.workers) as pool:
        futures = [pool.submit(read_doc, p) for p in todo]
        for i, fut in enumerate(as_completed(futures), 1):
            path, rows, status = fut.result()
            if status != "ok":
                errs += 1
            cur = con.cursor()
            cur.execute("DELETE FROM chunks WHERE path=?", (path,))
            cur.executemany(
                "INSERT INTO chunks(path,page,ord,text) VALUES(?,?,?,?)",
                [(path, p, o, t) for p, o, t in rows])
            cur.execute(
                "UPDATE docs SET fulltext_done=1, pages=?, fingerprint=? WHERE path=?",
                (max((p for p, _, _ in rows), default=0), fingerprint(path), path))
            nchunks += len(rows)
            if i % 20 == 0 or i == len(todo):
                con.commit()
                rate = i / (time.time() - started)
                print(f"  {i}/{len(todo)}  {nchunks:,} chunks  errors={errs}  "
                      f"{rate:.1f} doc/s  eta {(len(todo)-i)/rate/60:.1f}m", flush=True)
    con.commit()

    print("rebuilding FTS index...")
    con.executescript("INSERT INTO chunks_fts(chunks_fts) VALUES('rebuild');")
    con.commit()
    n = con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    print(f"{n:,} chunks indexed -> {DB.name}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
