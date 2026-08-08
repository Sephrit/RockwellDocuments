#!/usr/bin/env python3
"""Serve the library: search it, read it, ask it questions.

    .venv/bin/python3 tools/server.py [--port 8467] [--host 127.0.0.1]

Three things over one small HTTP server:

  /                 search UI with an inline PDF reader
  /api/search       hybrid search — FTS5 keyword + nomic-embed vector, fused
  /api/ask          retrieval-augmented answer, cited to document and page
  /pdf/<path>       the PDF itself, for the reader

Search is deliberately hybrid. Keyword alone misses "how do I stop a drive
safely" because the manual says "Safe Torque Off"; vectors alone are bad at
exact catalog numbers like 1769-IQ16. Running both and fusing the ranks covers
each other's blind spot.

Vectors are held in memory (a few hundred MB) so a query is one matrix
multiply. The database is opened read-only, so a rebuild can run underneath a
live server without fighting it for locks.
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sqlite3
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DB = ROOT / "library.db"

OLLAMA = "http://localhost:11434"
EMBED_MODEL = "nomic-embed-text"
QUERY_PREFIX = "search_query: "      # must match build_embeddings.py
ANSWER_MODEL = "qwen3.5:397b-cloud"
FALLBACK_MODEL = "deepseek-v4-flash:cloud"

TOP_K = 12            # chunks handed to the model
CANDIDATES = 60       # per retrieval arm before fusion

STATE: dict = {"ids": None, "mat": None, "loaded": False, "error": ""}
LOAD_LOCK = threading.Lock()


# ---------------------------------------------------------------- retrieval

def connect() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def load_vectors() -> None:
    """Pull every embedding into one float32 matrix, L2-normalised."""
    with LOAD_LOCK:
        if STATE["loaded"]:
            return
        try:
            con = connect()
            rows = con.execute("SELECT chunk_id, embedding FROM vecs").fetchall()
            con.close()
            if not rows:
                STATE.update(loaded=True, error="no embeddings yet")
                return
            dim = len(rows[0]["embedding"]) // 4
            mat = np.empty((len(rows), dim), dtype=np.float32)
            ids = np.empty(len(rows), dtype=np.int64)
            for i, r in enumerate(rows):
                ids[i] = r["chunk_id"]
                mat[i] = struct.unpack(f"{dim}f", r["embedding"])
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            mat /= np.maximum(norms, 1e-8)
            STATE.update(ids=ids, mat=mat, loaded=True, error="")
            print(f"[vectors] {len(ids):,} x {dim} in memory "
                  f"({mat.nbytes/1e6:.0f} MB)", flush=True)
        except Exception as exc:
            STATE.update(loaded=True, error=f"{type(exc).__name__}: {exc}")


def embed_query(text: str) -> np.ndarray | None:
    body = json.dumps({"model": EMBED_MODEL,
                       "input": [QUERY_PREFIX + text]}).encode()
    req = urllib.request.Request(f"{OLLAMA}/api/embed", data=body,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            v = np.asarray(json.loads(resp.read())["embeddings"][0],
                           dtype=np.float32)
        return v / max(float(np.linalg.norm(v)), 1e-8)
    except Exception:
        return None


FTS_SAFE = re.compile(r'[^\w\s/\-.]')


def fts_query(q: str) -> str:
    """FTS5 chokes on bare punctuation; quote each token and OR them."""
    toks = [t for t in FTS_SAFE.sub(" ", q).split() if len(t) > 1]
    return " OR ".join(f'"{t}"' for t in toks)


def search(con: sqlite3.Connection, q: str, k: int = CANDIDATES) -> list[dict]:
    """Reciprocal-rank fusion of a keyword arm and a vector arm."""
    scores: dict[int, float] = {}

    expr = fts_query(q)
    if expr:
        try:
            rows = con.execute(
                "SELECT c.id FROM chunks_fts f JOIN chunks c ON c.id=f.rowid "
                "WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT ?",
                (expr, k)).fetchall()
            for rank, r in enumerate(rows):
                scores[r["id"]] = scores.get(r["id"], 0) + 1.0 / (60 + rank)
        except sqlite3.OperationalError:
            pass

    load_vectors()
    if STATE["mat"] is not None:
        qv = embed_query(q)
        if qv is not None:
            sims = STATE["mat"] @ qv
            top = np.argpartition(-sims, min(k, len(sims) - 1))[:k]
            top = top[np.argsort(-sims[top])]
            for rank, idx in enumerate(top):
                cid = int(STATE["ids"][idx])
                scores[cid] = scores.get(cid, 0) + 1.0 / (60 + rank)

    if not scores:
        return []
    best = sorted(scores, key=scores.get, reverse=True)[:k]
    placeholders = ",".join("?" * len(best))
    rows = con.execute(
        f"""SELECT c.id, c.path, c.page, c.text,
                   d.publication, d.revision, d.title, d.doc_type,
                   d.family, d.pubdate, d.summary
            FROM chunks c JOIN docs d ON d.path = c.path
            WHERE c.id IN ({placeholders})""", best).fetchall()
    by_id = {r["id"]: dict(r) for r in rows}
    out = []
    for cid in best:
        if cid in by_id:
            rec = by_id[cid]
            rec["score"] = round(scores[cid], 5)
            out.append(rec)
    return out


# ------------------------------------------------------------------- answer

SYSTEM = """You are a controls-engineering reference assistant working strictly \
from Rockwell Automation documentation excerpts.

Rules:
- Answer only from the excerpts. If they do not cover it, say so plainly and \
name what document would.
- Cite every claim inline as [PUB p.N] using the publication and page given \
with each excerpt.
- Catalog numbers, terminal assignments, torque values and firmware revisions \
must be quoted exactly as written, never inferred.
- This is safety-relevant equipment. If the excerpts are ambiguous on a safety \
function, say the manual must be verified rather than guessing.
- Be concise and practical, the way a senior controls engineer answers a peer."""


def build_context(hits: list[dict]) -> str:
    parts = []
    for h in hits[:TOP_K]:
        tag = f"{h['publication']}{h['revision'] or ''} p.{h['page']}"
        parts.append(f"[{tag}] ({h['title'][:70]})\n{h['text']}")
    return "\n\n---\n\n".join(parts)


def ask_model(question: str, context: str, model: str) -> tuple[str, dict]:
    body = json.dumps({
        "model": model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0.2},
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user",
             "content": f"Excerpts:\n\n{context}\n\n---\n\nQuestion: {question}"},
        ],
    }).encode()
    req = urllib.request.Request(f"{OLLAMA}/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read())
    return data["message"]["content"], {
        "model": data.get("model", model),
        "prompt_tokens": data.get("prompt_eval_count", 0),
        "eval_tokens": data.get("eval_count", 0),
    }


# -------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "RockwellLibrary/1.0"

    def log_message(self, fmt, *a):        # keep the console readable
        if "--verbose" in sys.argv:
            super().log_message(fmt, *a)

    # -- helpers
    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def _resolve_pdf(self, raw: str) -> Path | None:
        """Resolve a request path to a PDF inside the library, or nothing.

        The library is served over the tailnet, so this is the boundary that
        keeps a crafted path from reaching the rest of the disk. Resolve first,
        then require the result to still be under ROOT and still be a PDF.
        """
        rel = urllib.parse.unquote(raw)
        candidate = (ROOT / rel).resolve()
        try:
            candidate.relative_to(ROOT.resolve())
        except ValueError:
            return None
        if candidate.suffix.lower() != ".pdf" or not candidate.is_file():
            return None
        return candidate

    # -- routes
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        route, qs = parsed.path, urllib.parse.parse_qs(parsed.query)

        if route == "/":
            return self._send(200, PAGE.encode(), "text/html; charset=utf-8")

        if route == "/api/stats":
            con = connect()
            row = con.execute(
                "SELECT (SELECT COUNT(*) FROM docs) d,"
                " (SELECT COUNT(*) FROM chunks) c,"
                " (SELECT COUNT(*) FROM vecs) v,"
                " (SELECT SUM(pages) FROM docs) p").fetchone()
            con.close()
            load_vectors()
            return self._json({"documents": row["d"], "chunks": row["c"],
                               "vectors": row["v"], "pages": row["p"] or 0,
                               "answer_model": ANSWER_MODEL,
                               "vector_error": STATE["error"]})

        if route == "/api/search":
            q = (qs.get("q") or [""])[0].strip()
            if not q:
                return self._json({"hits": []})
            con = connect()
            hits = search(con, q)
            con.close()
            # Collapse to one entry per document, keeping its best passages.
            docs: dict[str, dict] = {}
            for h in hits:
                d = docs.setdefault(h["path"], {
                    "path": h["path"], "publication": h["publication"],
                    "revision": h["revision"], "title": h["title"],
                    "doc_type": h["doc_type"], "family": h["family"],
                    "pubdate": h["pubdate"], "summary": h["summary"],
                    "score": 0.0, "passages": []})
                d["score"] += h["score"]
                if len(d["passages"]) < 3:
                    d["passages"].append({"page": h["page"],
                                          "text": h["text"][:420]})
            ranked = sorted(docs.values(), key=lambda d: -d["score"])
            return self._json({"hits": ranked[:25], "query": q})

        if route.startswith("/pdf/"):
            target = self._resolve_pdf(route[len("/pdf/"):])
            if not target:
                return self._send(404, b"not found", "text/plain")
            data = target.read_bytes()
            return self._send(200, data, "application/pdf",
                              {"Content-Disposition":
                               f'inline; filename="{target.name}"',
                               "Cache-Control": "private, max-age=3600"})

        return self._send(404, b"not found", "text/plain")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/ask":
            return self._send(404, b"not found", "text/plain")
        try:
            n = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return self._json({"error": "bad request"}, 400)

        question = (payload.get("question") or "").strip()
        if not question:
            return self._json({"error": "no question"}, 400)

        started = time.time()
        con = connect()
        hits = search(con, question)
        con.close()
        if not hits:
            return self._json({"answer": "Nothing in the library matches that.",
                               "sources": []})

        context = build_context(hits)
        try:
            answer, meta = ask_model(question, context, ANSWER_MODEL)
        except (urllib.error.URLError, TimeoutError, OSError, KeyError):
            try:
                answer, meta = ask_model(question, context, FALLBACK_MODEL)
            except Exception as exc:
                return self._json({"error": f"model unavailable: {exc}"}, 502)

        seen, sources = set(), []
        for h in hits[:TOP_K]:
            key = (h["path"], h["page"])
            if key in seen:
                continue
            seen.add(key)
            sources.append({"path": h["path"], "page": h["page"],
                            "publication": h["publication"],
                            "revision": h["revision"], "title": h["title"]})
        return self._json({"answer": answer, "sources": sources,
                           "meta": {**meta, "seconds": round(time.time() - started, 1),
                                    "chunks": len(hits)}})


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Rockwell Library</title>
<style>
:root{--bg:#faf9f7;--panel:#fff;--ink:#1b1a18;--muted:#6c6863;--line:#e3ded7;
      --accent:#b8410e;--soft:#fdf1ea;--chip:#f1ede7}
@media(prefers-color-scheme:dark){:root{--bg:#16151a;--panel:#1e1d23;--ink:#eceaf0;
      --muted:#9d98a6;--line:#302e38;--accent:#ff8a5c;--soft:#2a1d18;--chip:#2a2832}}
*{box-sizing:border-box}
body{margin:0;height:100vh;display:flex;flex-direction:column;background:var(--bg);
     color:var(--ink);font:15px/1.5 ui-sans-serif,-apple-system,"Segoe UI",sans-serif}
header{padding:11px 16px;border-bottom:1px solid var(--line);display:flex;
       gap:11px;align-items:center;flex-wrap:wrap}
h1{margin:0;font-size:15px;letter-spacing:-.01em;white-space:nowrap}
h1 span{color:var(--muted);font-weight:400;font-size:12.5px;margin-left:7px}
#q{flex:1;min-width:220px;padding:9px 12px;font-size:15px;border:1px solid var(--line);
   border-radius:8px;background:var(--panel);color:var(--ink)}
#q:focus{outline:2px solid var(--accent);outline-offset:-1px;border-color:transparent}
.tabs{display:flex;gap:4px}
.tab{padding:8px 15px;font-size:13.5px;border:1px solid var(--line);border-radius:8px;
     background:var(--panel);color:var(--muted);cursor:pointer}
.tab.on{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
main{flex:1;display:flex;min-height:0}
#left{width:44%;min-width:330px;overflow-y:auto;padding:12px 14px;
      border-right:1px solid var(--line)}
#right{flex:1;display:flex;flex-direction:column;background:var(--chip);min-width:0}
#viewer{flex:1;border:0;width:100%;background:var(--chip)}
#vbar{padding:8px 13px;border-bottom:1px solid var(--line);background:var(--panel);
      font-size:12.5px;color:var(--muted);display:flex;gap:9px;align-items:center}
#vbar b{color:var(--accent);font-variant-numeric:tabular-nums}
#vbar a{margin-left:auto;color:var(--muted)}
.doc{background:var(--panel);border:1px solid var(--line);border-radius:10px;
     padding:11px 13px;margin-bottom:8px;cursor:pointer}
.doc:hover{border-color:var(--accent)}
.doc h2{margin:0 0 4px;font-size:13.5px;font-weight:600;line-height:1.35}
.meta{color:var(--muted);font-size:11.5px;display:flex;gap:6px;flex-wrap:wrap}
.meta b{color:var(--accent)}
.sum{font-size:12.5px;color:var(--muted);margin:6px 0 0}
.pg{margin-top:7px;padding-left:9px;border-left:2px solid var(--line);
    font-size:12px;color:var(--muted)}
.pg em{color:var(--accent);font-style:normal;font-weight:600;cursor:pointer}
.pg em:hover{text-decoration:underline}
#answer{padding:13px 15px;background:var(--panel);border:1px solid var(--line);
        border-radius:10px;margin-bottom:10px;font-size:14px;white-space:pre-wrap}
#answer .cite{color:var(--accent);font-weight:600;cursor:pointer}
#answer .cite:hover{text-decoration:underline}
.srcs{margin-top:10px;padding-top:9px;border-top:1px solid var(--line);font-size:12px}
.srcs a{display:inline-block;margin:3px 5px 0 0;padding:2px 8px;background:var(--soft);
        color:var(--accent);border-radius:12px;text-decoration:none;font-weight:600}
.hint{color:var(--muted);font-size:13px;padding:22px 4px;line-height:1.7}
.hint code{background:var(--chip);padding:1px 6px;border-radius:4px;font-size:12px}
.spin{color:var(--accent);font-size:13px;padding:14px 2px}
@media(max-width:820px){main{flex-direction:column}
  #left{width:100%;border-right:0;border-bottom:1px solid var(--line);max-height:48vh}}
</style></head><body>
<header>
  <h1>Rockwell Library<span id="stats"></span></h1>
  <input id="q" placeholder="Search, or ask a question…" autocomplete="off">
  <div class="tabs">
    <button class="tab on" id="tSearch">Search</button>
    <button class="tab" id="tAsk">Ask</button>
  </div>
</header>
<main>
  <div id="left"><div class="hint">
    <b>Search</b> finds documents — keyword and meaning together, so
    <code>vfd safe stop</code> works even though the manuals say
    “PowerFlex” and “Safe Torque Off”.<br><br>
    <b>Ask</b> answers from the documents and cites the page, e.g.
    <code>how do I wire safe torque off on a PowerFlex 525?</code><br><br>
    Click any result or citation to open the PDF at that page.
  </div></div>
  <div id="right">
    <div id="vbar"><span id="vtitle">No document open</span>
      <a id="vopen" href="#" target="_blank" rel="noopener"></a></div>
    <iframe id="viewer" title="PDF viewer"></iframe>
  </div>
</main>
<script>
const $=s=>document.querySelector(s);
let mode='search';

fetch('/api/stats').then(r=>r.json()).then(s=>{
  $('#stats').textContent =
    `${s.documents.toLocaleString()} docs · ${(s.pages||0).toLocaleString()} pages · `+
    `${s.vectors.toLocaleString()} vectors`;
});

function setMode(m){
  mode=m;
  $('#tSearch').classList.toggle('on',m==='search');
  $('#tAsk').classList.toggle('on',m==='ask');
  $('#q').placeholder = m==='ask'
    ? 'Ask a question about the library…' : 'Search documents…';
  $('#q').focus();
}
$('#tSearch').onclick=()=>setMode('search');
$('#tAsk').onclick=()=>setMode('ask');

function open_pdf(path,page,label){
  const url='/pdf/'+path.split('/').map(encodeURIComponent).join('/')
            +(page?('#page='+page):'');
  $('#viewer').src=url;
  $('#vtitle').innerHTML=(label||path.split('/').pop())+(page?' — <b>p.'+page+'</b>':'');
  const a=$('#vopen'); a.href=url; a.textContent='open in tab';
}

const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

async function doSearch(q){
  $('#left').innerHTML='<div class="spin">Searching…</div>';
  const r=await fetch('/api/search?q='+encodeURIComponent(q));
  const {hits}=await r.json();
  if(!hits.length){$('#left').innerHTML='<div class="hint">Nothing matched.</div>';return;}
  $('#left').innerHTML=hits.map((h,i)=>`
    <div class="doc" data-i="${i}">
      <h2>${esc(h.title||h.path.split('/').pop())}</h2>
      <div class="meta"><b>${esc(h.publication||'')}${esc(h.revision||'')}</b>
        ${h.pubdate?'<span>'+esc(h.pubdate)+'</span>':''}
        ${h.doc_type?'<span>· '+esc(h.doc_type)+'</span>':''}
        ${h.family?'<span>· '+esc(h.family)+'</span>':''}</div>
      ${h.summary?`<p class="sum">${esc(h.summary)}</p>`:''}
      ${h.passages.map(p=>`<div class="pg"><em data-p="${p.page}">p.${p.page}</em>
         ${esc(p.text.slice(0,230))}…</div>`).join('')}
    </div>`).join('');
  [...document.querySelectorAll('.doc')].forEach(el=>{
    const h=hits[+el.dataset.i];
    el.onclick=e=>{
      const pg=e.target.dataset.p;
      open_pdf(h.path, pg?+pg:1, esc(h.publication||''));
    };
  });
}

async function doAsk(question){
  $('#left').innerHTML='<div class="spin">Reading the library… this takes a few seconds.</div>';
  const r=await fetch('/api/ask',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify({question})});
  const d=await r.json();
  if(d.error){$('#left').innerHTML='<div class="hint">'+esc(d.error)+'</div>';return;}
  const byPub={};
  (d.sources||[]).forEach(s=>{byPub[s.publication+(s.revision||'')]=s;});
  // Turn [PUB p.N] citations into clickable links into the viewer.
  let body=esc(d.answer).replace(/\[([A-Z0-9\-]+[A-Z]?)\s+p\.(\d+)\]/g,
    (m,pub,pg)=>`<span class="cite" data-pub="${pub}" data-pg="${pg}">[${pub} p.${pg}]</span>`);
  $('#left').innerHTML=`<div id="answer">${body}
    <div class="srcs">${(d.sources||[]).map(s=>
      `<a href="#" data-path="${esc(s.path)}" data-pg="${s.page}"
        >${esc(s.publication||'')}${esc(s.revision||'')} p.${s.page}</a>`).join('')}
    </div></div>
    <div class="hint" style="padding:6px 2px;font-size:11.5px">
      ${esc(d.meta.model)} · ${d.meta.seconds}s · ${d.meta.chunks} passages ·
      ${(d.meta.prompt_tokens||0).toLocaleString()} in / ${(d.meta.eval_tokens||0).toLocaleString()} out
    </div>`;
  const jump=(pub,pg)=>{
    const s=byPub[pub]||(d.sources||[]).find(x=>x.publication===pub);
    if(s) open_pdf(s.path,+pg,esc(pub));
  };
  document.querySelectorAll('#answer .cite').forEach(c=>{
    c.onclick=()=>jump(c.dataset.pub,c.dataset.pg);});
  document.querySelectorAll('.srcs a').forEach(a=>{
    a.onclick=e=>{e.preventDefault();open_pdf(a.dataset.path,+a.dataset.pg,a.textContent);};});
}

$('#q').addEventListener('keydown',e=>{
  if(e.key!=='Enter')return;
  const v=$('#q').value.trim(); if(!v)return;
  (mode==='ask'?doAsk:doSearch)(v);
});
$('#q').focus();
</script></body></html>
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8467)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    if not DB.exists():
        print(f"{DB.name} missing — run tools/build_fulltext.py first",
              file=sys.stderr)
        return 1

    threading.Thread(target=load_vectors, daemon=True).start()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"Rockwell library on http://{args.host}:{args.port}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
