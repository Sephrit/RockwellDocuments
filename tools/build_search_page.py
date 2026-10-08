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
<style>__STYLE__</style>
<script>__APPEARANCE__</script>
</head>
<body class="catalog">
<a class="skip" href="#results">Skip to results</a>
<header>
  <div class="heading"><div><h1>Rockwell Library</h1>
  <div class="sub">Offline catalog · __ENRICHED__ of __COUNT__ documents indexed by content<br>Built __GENERATED__</div></div><div class="appearance"><label for="appearance">Appearance</label><select id="appearance"><option value="green-black">Green-black</option><option value="pure-black">Pure black</option><option value="light-neutral">Neutral light</option><option value="light-warm">Warm light</option></select></div></div>
  <div><label for="q">Find a document</label>
  <input id="q" type="search" placeholder="Catalog number, question or topic…" autocomplete="off" aria-describedby="search-help">
  <p class="help" id="search-help">Try “safe torque off” or “1769-IQ16”. Press <kbd>/</kbd> to search.</p></div>
  <div class="filters">
    <div class="field"><label for="fCat">Category</label><select id="fCat"></select></div>
    <div class="field"><label for="fFam">Product family</label><select id="fFam"></select></div>
    <div class="field"><label for="fType">Document type</label><select id="fType"></select></div>
    <button id="clear" type="button">Clear filters</button>
  </div>
  <div class="synnote" id="synnote"></div>
</header>
<main><div class="results-heading"><h2>Documents</h2><span class="count" id="count" role="status" aria-live="polite"></span></div><div id="results" tabindex="-1"></div></main>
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

  el('count').textContent = `Showing ${Math.min(shown, hits.length)} of ${hits.length} documents`;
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
      ${d.cu.length ? `<p class="verification">Unverified catalog numbers are leads. Check the PDF before using them.</p>` : ''}
      ${d.k.length ? `<div class="chips">${
        d.k.map(k => `<span class="chip">${esc(k)}</span>`).join('')}</div>` : ''}
      ${d.q.length ? `<details><summary>Answers ${d.q.length} question${
        d.q.length>1?'s':''}</summary><ul>${
        d.q.map(q => `<li>${highlight(q, flat)}</li>`).join('')}</ul></details>` : ''}
    </div>`).join('')
    : `<div class="empty"><b>No documents found</b><br>Try fewer words or clear the filters above.</div>`;

  if (hits.length > shown){
    const b = document.createElement('button');
    b.id = 'more';
    b.textContent = `Show ${Math.min(PAGE, hits.length - shown)} more of ${hits.length}`;
    b.onclick = () => { const previous = shown; shown += PAGE; render(); const next = el('results').querySelectorAll('.doc h2 a')[previous]; if (next) next.focus({preventScroll:true}); };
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
el('clear').onclick = () => { ['q','fCat','fFam','fType'].forEach(id => el(id).value = ''); shown = PAGE; render(); el('q').focus(); };
render();
el('q').focus();
</script>
</body>
</html>
"""


TEMPLATE = TEMPLATE.replace("__STYLE__", (ROOT / "tools/ui.css").read_text()).replace(
    "__APPEARANCE__", (ROOT / "tools/appearance.js").read_text())

if __name__ == "__main__":
    sys.exit(main())
