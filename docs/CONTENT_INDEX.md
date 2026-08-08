# Content index — searching by what's *inside* the documents

`catalog.json` indexes what the filename tells you: publication number, product,
document type. That is enough to find `1769-IN014` if you already know the
publication number, and useless if what you actually have is a catalog number
off a module in a panel.

The content index fixes that. Every PDF's front matter is read by a model, which
pulls out the things the filename cannot carry:

| Field | What it gives you |
|---|---|
| `catalog_numbers` | **every** catalog number the document covers, not just the one in the filename |
| `catalog_numbers_unverified` | the subset of those that could not be found in the pages we read — shown dashed with a `?` in the search page |
| `answers` | 2–4 concrete questions the document answers, phrased the way you'd ask them |
| `topics` | search keywords |
| `product_family` | normalised line name (`PowerFlex 750`, `CompactLogix / Compact I/O`) |
| `firmware_revisions` | revisions named in the Summary of Changes |
| `summary` | 2–3 sentences on what it covers and when to reach for it |
| `revision`, `publication_date` | read off the cover with a regex, not inferred |

The worked example: `1769-CRR1` (a Compact I/O expansion cable) appears in no
filename anywhere in the library. It is covered by `1769-IN014`, whose filename
only names `1769-CRR1` as part of a longer product phrase. Searching the content
index for `1769-CRR1` finds it; searching filenames does not.

## Using it

Open **`search.html`** in any browser — it is one self-contained file with the
whole index embedded, no server and no network. It works from the iPad mirror
too. Search matches catalog numbers, questions, topics, and summaries at once;
exact catalog-number hits sort to the top. The three dropdowns filter by
category, product family, and document type.

**`catalog_enriched.json`** is the same data for scripts and agents — it is
`catalog.json` with the fields above added per document.

## How much to trust the catalog numbers

Measured against the extracted source text, **96.8% of the ~4,900 catalog
numbers appear verbatim** in the document they are attached to. Of the rest:

- Some are correct expansions of Rockwell's shorthand. A cover that reads
  `(Catalog Numbers 1785-LT1, -LT2, -LT3, -LT4)` yields four searchable
  numbers instead of one. This is the feature working.
- Some are real but live deeper in the document than the six pages we read —
  `1769-L33ERMOS` is in `1769-UM022`, on a later page.
- Some are wrong. `2090-IN003` came back with `1398-DDM-010X` and friends,
  which appear nowhere in that PDF; the model knows the Ultra 200 servo line
  and filled in plausible part numbers.

Anything not grounded in the extracted text is kept but drawn dashed with a
`?`, and `catalog_enriched.json` lists it under `catalog_numbers_unverified`.
Keeping them is deliberate: when you are hunting for a part number, a document
you cannot find costs you more than a document you open and reject. Treat a
dashed chip as a lead, not a fact.

## The full library server

`search.html` indexes the *front matter*. The server indexes **every page** and
adds a reader and a question box:

```bash
.venv/bin/python3 tools/server.py --port 8791
```

Running as `com.sephwa.rockwell-library` (launchd), fronted by Tailscale Serve
at **https://joshs-macbook-pro.tailac5379.ts.net:8467** — tailnet only, no
Funnel. Registered in Ariadne (`mac-rockwell-library`) and Panoptes.

- **Search** is hybrid: FTS5 keyword and nomic-embed vectors, fused by
  reciprocal rank. Neither alone is enough — keyword misses "how do I stop a
  drive safely" because the manual says *Safe Torque Off*, and vectors are poor
  at exact strings like `1769-IQ16`.
- **Ask** retrieves the best dozen passages and hands them to
  `qwen3.5:397b-cloud`, which must cite every claim as `[PUB p.N]`. Citations
  are clickable and open the PDF at that page.
- **Read** serves the PDFs inline. The path is resolved and then checked to be
  under the library root, so a crafted URL cannot walk out of the folder.

Everything lives in `library.db` (SQLite, gitignored, rebuildable): `docs`,
`chunks` with page numbers, an FTS5 index, and `vecs` holding 768-dimension
float32 embeddings. Vectors load into memory at startup — a query is one matrix
multiply.

## Rebuilding

```bash
./tools/run_pipeline.sh            # incremental — picks up newly added PDFs
./tools/run_pipeline.sh --force    # start over from scratch
```

Five stages, each resumable, so a killed run only loses what was in flight:

1. **`tools/extract_text.py`** — first six pages plus the Summary of Changes
   page of every PDF into `.index_cache/text.jsonl`. Local.
2. **`tools/enrich_catalog.py`** — asks an Ollama model what each document
   covers, one JSON line into `.index_cache/enriched.jsonl`. Cloud.
3. **`tools/build_search_page.py`** — joins onto `catalog.json`, writes
   `catalog_enriched.json` + `search.html`.
4. **`tools/build_fulltext.py`** — every page of every PDF, chunked with page
   numbers, into `library.db` + FTS5. Local.
5. **`tools/build_embeddings.py`** — embeds each chunk with local
   `nomic-embed-text`. Local, so it costs no cloud allowance.

`.index_cache/` and `library.db` are gitignored; `catalog_enriched.json` and
`search.html` are committed.

Run `tools/update_catalog.py` first if you have added PDFs, since stage 1 walks
`catalog.json` rather than the filesystem.

## When the library grows

Adding documents is the normal case, and every stage is incremental — rerunning
`run_pipeline.sh` only touches what changed. Stage 4 also handles the two less
obvious cases:

- **A document replaced by a newer revision at the same path.** Each row stores
  a size+mtime fingerprint; when it changes, that document's chunks and vectors
  are dropped and it is re-read.
- **A document removed from the catalog.** Its rows, chunks, and vectors go
  with it, so the index cannot drift ahead of the library.

Restart the service afterwards so it reloads the vectors:

```bash
launchctl kickstart -k gui/$(id -u)/com.sephwa.rockwell-library
```

## Things worth knowing before you re-run

- **Stage 2 sends document text to Ollama's cloud API.** That is fine for this
  library — it is public vendor literature. Do not point these scripts at
  anything that isn't. Set `PRIMARY`/`FALLBACK` in `enrich_catalog.py` to local
  models (drop the `:cloud` suffix) if you would rather keep it on the machine.
- **A JSON-schema `format` object is silently ignored by the cloud proxy** — the
  model answers in prose and you get nothing parseable. `format: "json"` plus an
  explicit list of keys in the prompt does hold. That is why the prompt spells
  out every field instead of passing a schema.
- **Extraction writes results as they land, not in catalog order.** An earlier
  version used `pool.map`, which returns in order — a single 81 MB PowerFlex
  manual stalled every finished document queued behind it. The Summary of
  Changes scan is also skipped above 20 MB, where it costs minutes per file.
- **Do not add a "is this text any good?" gate.** The first version had one and
  it threw away 79 documents including `1756-UM543` and `5069-UM001`. There is
  no cheap local signal here: the letter-spaced manuals score *worse* on every
  ratio test (`1756-UM543` = 0.21 alphabetic) than the genuinely broken ones
  (`1794-UM009` = 0.70), because the spacing inflates the denominator. And the
  broken ones are only broken in their *headings* — the body still carries the
  catalog numbers, which is what we came for. Extraction now screens out only
  empty or image-only PDFs and lets the model judge the rest.
- **Letter-spaced text is fine, leave it alone.** Older publications extract as
  `C o n tro lL o g ix 5 5 8 0`, and neither `extraction_mode="layout"` nor any
  regex rejoins it reliably without a lexicon. The model reads it correctly as
  it stands — verified against `1756-UM543`, which produced a clean summary,
  the right family, and a December 2025 publication date.
- Cost of a full rebuild: about 3M input tokens and 350k output tokens across
  1,095 documents.
