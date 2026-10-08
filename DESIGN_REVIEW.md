# Rockwell Library design review

- Base: `e26d08b76bbd5ee4027f94c9b63a20286d91e083` (`main`).
- Review branch: `codex/house-style-rockwell-library-2026-10-07`.
- Direction: Lookbook house style at `448ca32`. Review only; no merge, installation, service changes or provider calls.

## Changed surfaces and assumptions

The offline catalog and server search/Ask/PDF reader share embedded CSS and appearance code. Search remains the primary task; result cards retain publication, revision, date, family, size, topics, questions and verification warnings. The split reader stays intact. No dashboard or sidebar was added.

Green-black is the manual default. Pure black, neutral light and warm light remain explicit alternatives. Pure black sets page, cards, answer panel, reader frame, toolbar and empty states to `#000000`; there are no shadows, glow or broad tinted slabs. Borders, text and focus distinguish regions. Browser-owned PDF rendering and PDF page content remain outside the app's palette.

Assumptions: native selects suit the existing category/family/type workflow and short appearance list; stacked metadata and cards suit document discovery better than a comparison table. Preserve both light alternatives instead of choosing a universal light palette. No number animation: these values identify documents and search counts. Keep native scrolling and respect reduced motion. The offline header scrolls normally so filters do not consume the viewport on narrow screens.

Persistent labels, strong input borders, `/` search focus, clear-filter recovery, announced counts, pagination focus, keyboard links for results/pages/citations and explicit request busy/error states improve access. Original initial search focus, whole-card reader clicks, query contracts and document paths are preserved. Appearance uses only `rockwell-library.appearance.v1`, with a storage-failure fallback. Catalog and service semantics are unchanged.

## Validation and review

Passed: Python source compilation; JavaScript syntax/execution; deterministic regeneration of `search.html` from the existing enriched catalog; equality of every embedded document value against the committed base; `git diff --check`. Non-rendering Node fixture tests passed for all four appearances, invalid/blocked storage, slash typing exclusion, exact-part/synonym search, combined filters, empty/reset/pagination focus, mode semantics, API payloads, citation/result markup, encoded PDF page URLs and request busy/error recovery. Pure-black surface tokens were checked statically. The repository has no UI test/build gate; the manual multi-GB PDF integrity workflow is unrelated and was not run.

Evidence directory: `/Users/sephwa/Documents/Codex/2026-10-07/div/outputs/ecosystem/rockwell-library/`.

Open `offline-preview.html` and `reader-preview.html` manually in a browser. The `offline-pure-black-preview.html` and `reader-pure-black-preview.html` variants start in Pure black. All use synthetic records, in-memory appearance, mocked requests, blocked network and disabled file opening; they do not access production storage. `prepare_evidence.py` recreates them; `smoke.cjs` exercises extracted application scripts.

Inspect at desktop width and 390px: switch appearances; Tab through controls; use `/`, filters, Clear filters and Show more. In the reader, submit any query, then Ask and activate a citation. Search `empty` and `error` for recovery states. Check black backgrounds, readable text/focus, wrapping and scrolling. Preview PDF selection shows a synthetic placeholder.

Visual rendering, screen-reader behavior, real PDFs, live API/provider acceptance and OLED hardware are **unverified**. Automated file previews are prohibited by the assigned browser policy; no workaround, listener or screenshot was used.

Rollback: discard this review branch. Main, the source checkout, installed services and the Syncthing replica remain untouched.

House-style candidate, pending Josh's approval: document the browser-owned PDF canvas exception and require an app-owned empty reader state so Pure black does not expose an unthemed blank iframe.
