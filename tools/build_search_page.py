#!/usr/bin/env python3
"""Merge the enrichment results into catalog_enriched.json and a search page.

Stage 3 of the enrichment pipeline. Joins catalog.json with the model output
from enrich_catalog.py, fills in the fields that are better read directly than
inferred (publication date, revision letter), normalises product-family names,
and writes a single self-contained HTML page you can open offline or from the
iPad mirror.

The publication line on a Rockwell cover is deterministic:

    Rockwell Automation Publication 1769-IN001C-EN-P - February 2013
                                             ^rev              ^date

so the revision letter and date come from a regex, not the model.
"""
from __future__ import annotations

import html
import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / ".index_cache"
TEXT_CACHE = CACHE_DIR / "text.jsonl"
ENRICHED = CACHE_DIR / "enriched.jsonl"
OUT_JSON = ROOT / "catalog_enriched.json"
OUT_HTML = ROOT / "search.html"

PUB_LINE = re.compile(
    r"Publication\s+([A-Z0-9\-]+?)([A-Z]?)-([A-Z]{2})-([A-Z])\s*[-–]\s*"
    r"([A-Z][a-z]+\s+\d{4})",
    re.I,
)
DATE_ONLY = re.compile(
    r"\b((?:January|February|March|April|May|June|July|August|September|"
    r"October|November|December)\s+\d{4})\b"
)

# Collapse spelling variants the model produces for the same line. Longest key
# wins, so "Compact 5000 I/O" is not swallowed by the "compact i/o" rule.
# CompactLogix (controllers) and Compact I/O (1769 modules) stay separate —
# they are different product lines and merging them helps nobody. This is a
# coarse filter anyway; search covers everything, the dropdown just narrows it.
FAMILY_ALIASES = {
    "compact 5000": "Compact 5000 I/O",
    "compact i/o": "Compact I/O",
    "compact io": "Compact I/O",
    "compactlogix": "CompactLogix",
    "controllogix": "ControlLogix",
    "guardlogix": "GuardLogix",
    "powerflex": "PowerFlex",
    "kinetix": "Kinetix",
    "panelview": "PanelView",
    "micrologix": "MicroLogix",
    "stratix": "Stratix",
    "point i/o": "POINT I/O",
    "point io": "POINT I/O",
    "flex i/o": "FLEX I/O",
    "flex io": "FLEX I/O",
}


def normalise_family(raw: str) -> str:
    f = (raw or "").strip()
    if not f:
        return ""
    low = f.lower()
    for key in sorted(FAMILY_ALIASES, key=len, reverse=True):
        canon = FAMILY_ALIASES[key]
        if low.startswith(key):
            # Keep a trailing series number when there is one: "PowerFlex 755".
            tail = f[len(key):].strip()
            series = re.match(r"^[0-9]{2,4}[A-Za-z]?", tail)
            if series and "/" not in canon:
                return f"{canon} {series.group(0)}"
            return canon
    return f


def grounded(cat: str, text: str) -> bool:
    """Did this catalog number actually appear in the pages we read?

    Two ways it can legitimately match. Verbatim is the common case. The other
    is Rockwell's shorthand, where a family is listed once and the rest are
    given as bare suffixes — "(Catalog Numbers 1785-LT1, -LT2, -LT3)". The
    model expands those, correctly, so "-LT2" in the source grounds "1785-LT2".

    Numbers that ground neither way are kept but flagged: a spot check found
    real ones the model pulled from deeper in the document than we extract
    (1769-L33ERMOS) alongside invented ones (1398-DDM-010X). For a parts search
    a false negative costs more than a false positive, so the call is to keep
    them and show the reader which is which.
    """
    if not text:
        return False
    up = text.upper()
    squashed = up.replace(" ", "").replace("-", "")
    key = cat.upper().replace(" ", "").replace("-", "")
    if key and key in squashed:
        return True
    parts = cat.upper().split("-", 1)
    if len(parts) == 2 and parts[1]:
        return ("-" + parts[1].replace(" ", "")) in up.replace(" ", "")
    return False


def read_jsonl(path: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not path.exists():
        return out
    for line in path.read_text().splitlines():
        if line.strip():
            rec = json.loads(line)
            out[rec["path"]] = rec       # later lines win (a retry supersedes)
    return out


def main() -> int:
    catalog = json.loads((ROOT / "catalog.json").read_text())
    texts = {p: r.get("text", "") for p, r in read_jsonl(TEXT_CACHE).items()}
    enriched = read_jsonl(ENRICHED)

    docs, missing, failed = [], 0, 0
    for doc in catalog["documents"]:
        path = doc["path"]
        rec = enriched.get(path)
        merged = dict(doc)

        if not rec:
            missing += 1
        elif rec.get("_failed"):
            failed += 1
            rec = None

        if rec:
            for k in ("summary", "product_family", "doc_type", "publication_date"):
                merged[k] = rec.get(k, "")
            for k in ("catalog_numbers", "firmware_revisions", "topics", "answers"):
                merged[k] = rec.get(k, [])
            merged["product_family"] = normalise_family(merged.get("product_family", ""))
            merged["enriched"] = True
            merged["text_extracted"] = rec.get("_text_ok", True)
        else:
            merged.update({"summary": "", "product_family": "", "doc_type": "",
                           "publication_date": "", "catalog_numbers": [],
                           "firmware_revisions": [], "topics": [], "answers": [],
                           "enriched": False, "text_extracted": bool(texts.get(path))})

        # Revision letter and date read straight off the cover.
        text = texts.get(path, "")
        m = PUB_LINE.search(text)
        if m:
            merged["revision"] = m.group(2) or ""
            merged["publication_date"] = m.group(5)
        else:
            merged.setdefault("revision", "")
            if not merged.get("publication_date"):
                d = DATE_ONLY.search(text[:2500])
                merged["publication_date"] = d.group(1) if d else ""

        cats = sorted({c.strip() for c in merged.get("catalog_numbers", []) if c.strip()})
        merged["catalog_numbers"] = cats
        merged["catalog_numbers_unverified"] = [
            c for c in cats if not grounded(c, text)
        ]

        docs.append(merged)

    enriched_n = sum(d["enriched"] for d in docs)
    payload = {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "count": len(docs),
        "enriched": enriched_n,
        "source_catalog": catalog.get("generated"),
        "documents": docs,
    }
    OUT_JSON.write_text(json.dumps(payload, indent=1))

    OUT_HTML.write_text(render(payload))

    print(f"{len(docs)} documents, {enriched_n} enriched "
          f"({missing} not yet run, {failed} failed)")
    fams = Counter(d["product_family"] for d in docs if d["product_family"])
    print(f"{len(fams)} product families; top: "
          + ", ".join(f"{k} ({v})" for k, v in fams.most_common(6)))
    types = Counter(d["doc_type"] for d in docs if d["doc_type"])
    print("doc types: " + ", ".join(f"{k} ({v})" for k, v in types.most_common(8)))
    cats = Counter(c for d in docs for c in d["catalog_numbers"])
    print(f"{len(cats)} distinct catalog numbers indexed")
    print(f"\n-> {OUT_JSON.name}\n-> {OUT_HTML.name}")
    return 0


def render(payload: dict) -> str:
    """One self-contained page: no network, no build step, opens from a file://."""
    data = json.dumps([
        {
            "p": d["path"],
            "n": d["filename"].rsplit(".pdf", 1)[0],
            "pub": d.get("publication", ""),
            "rev": d.get("revision", ""),
            "c": d.get("category_name", ""),
            "f": d.get("product_family", ""),
            "t": d.get("doc_type", ""),
            "d": d.get("publication_date", ""),
            "s": d.get("summary", ""),
            "cat": d.get("catalog_numbers", []),
            "cu": d.get("catalog_numbers_unverified", []),
            "fw": d.get("firmware_revisions", []),
            "k": d.get("topics", []),
            "q": d.get("answers", []),
            "mb": d.get("size_mb", 0),
        }
        for d in payload["documents"]
    ], separators=(",", ":"))

    return TEMPLATE.replace("__DATA__", data) \
                   .replace("__COUNT__", str(payload["count"])) \
                   .replace("__ENRICHED__", str(payload["enriched"])) \
                   .replace("__GENERATED__", html.escape(payload["generated"]))


TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Rockwell Document Library — Search</title>
<style>
  :root{
    --bg:#faf9f7; --panel:#fff; --ink:#1b1a18; --muted:#6c6863;
    --line:#e3ded7; --accent:#b8410e; --accent-soft:#fdf1ea; --chip:#f1ede7;
  }
  @media (prefers-color-scheme:dark){
    :root{--bg:#16151a; --panel:#1e1d23; --ink:#eceaf0; --muted:#9d98a6;
          --line:#302e38; --accent:#ff8a5c; --accent-soft:#2a1d18; --chip:#2a2832;}
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--ink);
       font:15px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Roboto,sans-serif;
       -webkit-text-size-adjust:100%}
  header{position:sticky;top:0;z-index:10;background:var(--bg);
         border-bottom:1px solid var(--line);padding:14px 18px 12px}
  h1{margin:0 0 2px;font-size:17px;letter-spacing:-.01em}
  .sub{color:var(--muted);font-size:12.5px;margin-bottom:10px}
  #q{width:100%;padding:11px 13px;font-size:16px;border:1px solid var(--line);
     border-radius:9px;background:var(--panel);color:var(--ink)}
  #q:focus{outline:2px solid var(--accent);outline-offset:-1px;border-color:transparent}
  .filters{display:flex;gap:7px;flex-wrap:wrap;margin-top:9px}
  select{padding:6px 9px;font-size:13px;border:1px solid var(--line);
         border-radius:7px;background:var(--panel);color:var(--ink);max-width:47vw}
  .count{color:var(--muted);font-size:12.5px;margin-left:auto;align-self:center;
         white-space:nowrap}
  .synnote{color:var(--accent);font-size:11.5px;margin-top:6px;min-height:0;
           opacity:.85;letter-spacing:.01em}
  .synnote:empty{display:none}
  main{padding:14px 18px 60px;max-width:1000px}
  .doc{background:var(--panel);border:1px solid var(--line);border-radius:11px;
       padding:13px 15px;margin-bottom:9px}
  .doc h2{margin:0 0 5px;font-size:14.5px;font-weight:600;line-height:1.35}
  .doc h2 a{color:var(--ink);text-decoration:none}
  .doc h2 a:hover{color:var(--accent);text-decoration:underline}
  .meta{color:var(--muted);font-size:12px;margin-bottom:7px;
        display:flex;gap:7px;flex-wrap:wrap;align-items:center}
  .meta b{color:var(--accent);font-weight:600}
  .summary{font-size:13.5px;margin:0 0 8px;color:var(--ink)}
  .chips{display:flex;gap:5px;flex-wrap:wrap;margin-bottom:6px}
  .chip{background:var(--chip);border-radius:20px;padding:2px 9px;font-size:11.5px;
        color:var(--muted);white-space:nowrap}
  .chip.cat{background:var(--accent-soft);color:var(--accent);font-weight:600;
            font-variant-numeric:tabular-nums}
  /* Model-supplied, not found in the pages we read — see docs/CONTENT_INDEX.md */
  .chip.cat.unver{background:transparent;border:1px dashed currentColor;
                  opacity:.72;font-weight:500}
  .chip.cat.unver::after{content:"?";margin-left:3px;font-size:10px;vertical-align:top}
  details{margin-top:6px}
  summary{cursor:pointer;font-size:12.5px;color:var(--muted);user-select:none}
  summary:hover{color:var(--accent)}
  details ul{margin:6px 0 0;padding-left:19px;font-size:13px}
  details li{margin:2px 0}
  mark{background:var(--accent-soft);color:var(--accent);
       padding:0 2px;border-radius:3px;font-weight:600}
  .empty{color:var(--muted);text-align:center;padding:48px 0;font-size:14px}
  #more{display:block;margin:16px auto;padding:9px 20px;font-size:14px;
        background:var(--panel);color:var(--ink);border:1px solid var(--line);
        border-radius:8px;cursor:pointer}
  #more:hover{border-color:var(--accent);color:var(--accent)}
  @media(max-width:640px){
    main{padding:12px 12px 60px} header{padding:12px 12px 10px}
    select{max-width:100%;flex:1 1 44%}
  }
</style>
</head>
<body>
<header>
  <h1>Rockwell Document Library</h1>
  <div class="sub">__ENRICHED__ of __COUNT__ documents indexed by content · built __GENERATED__</div>
  <input id="q" type="search" placeholder="Search catalog numbers, questions, topics&nbsp;— try “safe torque off” or “1769-IQ16”" autocomplete="off">
  <div class="filters">
    <select id="fCat"></select>
    <select id="fFam"></select>
    <select id="fType"></select>
    <span class="count" id="count"></span>
  </div>
  <div class="synnote" id="synnote"></div>
</header>
<main><div id="results"></div></main>
<script>
const DOCS = __DATA__;
const PAGE = 40;
let shown = PAGE;

// Vendor literature is written in brand language; engineers search in trade
// vernacular. Rockwell never writes "VFD" — it writes PowerFlex, AC drive, or
// just drive. Each key expands to an OR-group, so one token matching any
// member is a hit while separate query tokens still AND together.
const SYNONYMS = {
  vfd:        ['powerflex','ac drive','variable frequency','variable speed','inverter','drive'],
  vsd:        ['powerflex','ac drive','variable speed','drive'],
  drive:      ['powerflex','kinetix','ac drive'],
  plc:        ['controller','logix','slc','micrologix','programmable'],
  pac:        ['controller','logix','controllogix','compactlogix'],
  hmi:        ['panelview','operator interface','operator terminal','display','factorytalk view'],
  scada:      ['factorytalk','view se','supervisory'],
  estop:      ['emergency stop','e-stop','stop category'],
  'e-stop':   ['emergency stop','stop category'],
  servo:      ['kinetix','motion','servo drive'],
  vfds:       ['powerflex','ac drive','drive'],
  softstart:  ['smc','soft starter','reduced voltage'],
  'soft-start':['smc','soft starter','reduced voltage'],
  starter:    ['smc','contactor','motor starter'],
  mcc:        ['motor control center','centerline'],
  contactor:  ['100-c','iec contactor','motor control'],
  overload:   ['e300','e200','overload relay','193-'],
  safety:     ['guardmaster','guardlogix','safe torque','sil','performance level'],
  'safety relay':['guardmaster','safety relay'],
  lightcurtain:['light curtain','guardshield','safety light'],
  encoder:    ['feedback','resolver'],
  io:         ['i/o','input','output'],
  comms:      ['ethernet','devicenet','controlnet','communication'],
  network:    ['ethernet','devicenet','controlnet','network'],
  ethernet:   ['ethernet/ip','ethernet ip'],
  panel:      ['enclosure','cabinet'],
  vpn:        ['remote access','secure'],
  obsolete:   ['migration','legacy','discontinued','lifecycle','replacement'],
  upgrade:    ['migration','conversion','replacement'],
  firmware:   ['revision','flash','controlflash'],
};

// Which synonym groups fired, so the reader knows why a result appeared.
let lastExpansions = [];

const el = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"]/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));

// Each doc gets one lowercase haystack so filtering stays instant.
DOCS.forEach(d => {
  d._h = [d.n, d.pub, d.c, d.f, d.t, d.s, d.cat.join(' '),
          d.fw.join(' '), d.k.join(' '), d.q.join(' ')].join(' ').toLowerCase();
});

function fill(sel, values, label){
  const s = el(sel);
  s.innerHTML = `<option value="">${label} (all)</option>` +
    values.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
}
const uniq = key => [...new Set(DOCS.map(d => d[key]).filter(Boolean))].sort();
fill('fCat', uniq('c'), 'Category');
fill('fFam', uniq('f'), 'Family');
fill('fType', uniq('t'), 'Doc type');

function highlight(text, terms){
  let out = esc(text);
  terms.forEach(t => {
    if (t.length < 2) return;
    out = out.replace(new RegExp('(' + t.replace(/[.*+?^${}()|[\]\\]/g,'\\$&') + ')','gi'),
                      '<mark>$1</mark>');
  });
  return out;
}

function expand(terms){
  lastExpansions = [];
  return terms.map(t => {
    const syn = SYNONYMS[t];
    if (!syn) return [t];
    lastExpansions.push(t + ' → ' + syn.join(', '));
    return [t, ...syn];
  });
}

function render(){
  const terms = el('q').value.toLowerCase().split(/\s+/).filter(Boolean);
  const groups = expand(terms);
  const flat = groups.flat();
  const fc = el('fCat').value, ff = el('fFam').value, ft = el('fType').value;

  let hits = DOCS.filter(d =>
    (!fc || d.c === fc) && (!ff || d.f === ff) && (!ft || d.t === ft) &&
    groups.every(g => g.some(t => d._h.includes(t))));

  // An exact catalog-number hit should outrank a passing mention.
  if (terms.length){
    const q = terms.join(' ');
    hits.sort((a,b) => score(b,q,flat) - score(a,q,flat));
  }

  el('count').textContent = hits.length + (hits.length === 1 ? ' doc' : ' docs');
  el('synnote').textContent = lastExpansions.length
    ? 'also matching  ' + lastExpansions.join('   ·   ') : '';
  const page = hits.slice(0, shown);

  el('results').innerHTML = page.length ? page.map(d => `
    <div class="doc">
      <h2><a href="${esc(d.p)}">${highlight(d.n, flat)}</a></h2>
      <div class="meta">
        ${d.pub ? `<b>${esc(d.pub)}${esc(d.rev)}</b>` : ''}
        ${d.d ? `<span>${esc(d.d)}</span>` : ''}
        ${d.t ? `<span>· ${esc(d.t)}</span>` : ''}
        ${d.f ? `<span>· ${esc(d.f)}</span>` : ''}
        <span>· ${d.mb} MB</span>
      </div>
      ${d.s ? `<p class="summary">${highlight(d.s, flat)}</p>` : ''}
      ${d.cat.length || d.fw.length ? `<div class="chips">
        ${d.cat.map(c => {
          const unver = d.cu.includes(c);
          return `<span class="chip cat${unver ? ' unver' : ''}"${unver
            ? ' title="Not found in the pages indexed — may come from deeper in the document, or may be wrong. Check the PDF."'
            : ''}>${highlight(c, flat)}</span>`;
        }).join('')}
        ${d.fw.map(f => `<span class="chip">fw ${esc(f)}</span>`).join('')}
      </div>` : ''}
      ${d.k.length ? `<div class="chips">${
        d.k.map(k => `<span class="chip">${esc(k)}</span>`).join('')}</div>` : ''}
      ${d.q.length ? `<details><summary>Answers ${d.q.length} question${
        d.q.length>1?'s':''}</summary><ul>${
        d.q.map(q => `<li>${highlight(q, flat)}</li>`).join('')}</ul></details>` : ''}
    </div>`).join('')
    : `<div class="empty">Nothing matches that.</div>`;

  if (hits.length > shown){
    const b = document.createElement('button');
    b.id = 'more';
    b.textContent = `Show ${Math.min(PAGE, hits.length - shown)} more of ${hits.length}`;
    b.onclick = () => { shown += PAGE; render(); };
    el('results').appendChild(b);
  }
}

function score(d, q, terms){
  let s = 0;
  if (d.cat.some(c => c.toLowerCase() === q)) s += 100;
  if (d.cat.some(c => terms.some(t => c.toLowerCase().includes(t)))) s += 40;
  if (d.pub.toLowerCase().includes(q)) s += 30;
  if (d.n.toLowerCase().includes(q)) s += 20;
  if (d.q.some(x => x.toLowerCase().includes(q))) s += 10;
  return s;
}

['q','fCat','fFam','fType'].forEach(id =>
  el(id).addEventListener('input', () => { shown = PAGE; render(); }));
render();
el('q').focus();
</script>
</body>
</html>
"""


if __name__ == "__main__":
    sys.exit(main())
