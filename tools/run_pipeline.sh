#!/bin/bash
# Rebuild the content index: PDF front matter -> model enrichment -> search page.
#
#   ./tools/run_pipeline.sh            # incremental, picks up new documents
#   ./tools/run_pipeline.sh --force    # re-extract and re-enrich everything
#
# Every stage is resumable, so a killed run costs only whatever was in flight.
# Stage 2 sends document text to an Ollama cloud model — public vendor
# literature only. Run tools/update_catalog.py first if you have added PDFs.
set -euo pipefail
cd "$(dirname "$0")/.."

PY=.venv/bin/python3
FORCE=""
[ "${1:-}" = "--force" ] && FORCE="--force"

echo "=== 1/5  extracting PDF front matter ==="
$PY tools/extract_text.py --workers 8 $FORCE

echo
echo "=== 2/5  enriching via Ollama cloud ==="
if [ -n "$FORCE" ]; then rm -f .index_cache/enriched.jsonl; fi
$PY tools/enrich_catalog.py --workers 14
$PY tools/enrich_catalog.py --retry-failed --workers 8

echo
echo "=== 3/5  building catalog_enriched.json + search.html ==="
$PY tools/build_search_page.py

echo
echo "=== 4/5  full text of every page into library.db ==="
$PY tools/build_fulltext.py --workers 8 $FORCE

echo
echo "=== 5/5  embedding chunks (local nomic-embed-text) ==="
$PY tools/build_embeddings.py --workers 4 $FORCE

echo
echo "reloading the service so it picks up the new vectors"
launchctl kickstart -k "gui/$(id -u)/com.sephwa.rockwell-library" 2>/dev/null \
  || echo "  (service not loaded — start it with tools/server.py)"

echo
echo "https://joshs-macbook-pro.tailac5379.ts.net:8467"
