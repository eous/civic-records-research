# Platform cheatsheet (maintainer + model reference)

Civic records are fragmented across vendor platforms. Each adapter normalizes to the
`Record` shape in `scripts/sources.py`. Recall is bounded by how many of these we
reach — when one is unreachable, say so in the coverage manifest; never let a gap
read as "nothing happened."

## Runtime / dependencies
The bundle ships no `requirements.txt`: the turnstone importer only pulls `SKILL.md` +
`scripts/` + `references/` (+ `assets/`), so a top-level manifest isn't fetched — and the
host already provides the deps in-process:
- **PDF text**: `pypdfium2` (+ `pillow`) — core deps. `sources.extract_pdf_pages`
  mirrors `core/pdf.py`. Run with the project venv (`.venv/bin/python`); the base
  interpreter may lack it.
- **HTTP**: `httpx` (transitive), with a stdlib `urllib` fallback.
- **Parsing**: stdlib `json` + `html.parser` (PyYAML/bs4/lxml are NOT declared).
Scripts under `scripts/` are on `PATH` at runtime; resources live under
`$SKILL_RESOURCES_DIR`.

### Map rendering (optional)
The final, optional `scripts/map.py` stage renders the dossier as a county choropleth.
- **Viz**: `vl-convert-python` (Vega-Lite → SVG, a bundled Rust renderer — no browser, no
  GDAL) renders the map; `altair` ships alongside as the standard Vega-Lite authoring API
  (the map emits raw Vega-Lite JSON, so it doesn't import altair yet). Both in-host for
  turnstone, `pip install` for standalone. Without vl-convert, `map.py` emits the Vega-Lite
  JSON spec instead of SVG (still usable in an interactive `ui://` panel). Licensing of that
  stack is fully permissive (BSD-3 + the OFL font + MIT/ISC JS) — clean for Apache-2.0 and
  commercial use.
- **Geometry**: county/state boundaries are fetched (and cached under `/tmp`) from the
  canonical us-atlas counties topojson — a versioned redistribution of the US Census
  Bureau's **public-domain** cartographic boundaries. Never bundled: it exceeds the
  per-file resource cap and would not scale past one state. To cover a new county/state,
  add the body to `nc_jurisdictions.json` with its `fips`/`state_fips`; the same code
  draws it (only the states your bodies cover are fetched).

## Per platform
| platform | how to reach | adapter | gotchas |
|---|---|---|---|
| **CivicPlus AgendaCenter** | fetch the category page; meeting **date+kind+id are in the ViewFile URL** (`/AgendaCenter/ViewFile/{Agenda\|Minutes\|Packet}/_{MMDDYYYY}-{id}`) | `civicplus_agendacenter` (**built**) | Agenda *packets* can exceed 10 MB; a jurisdiction may also run a stale Granicus archive — trust AgendaCenter as canonical. |
| **Granicus Legistar** | **Web API** (`webapi.legistar.com/v1/{client}/events`, OData) | `legistar` (**built**) | `client` = the legistar **subdomain prefix** (e.g. `charlottenc`) and MUST come from the official site's outbound link — a name guess can hit a dead tenant that 500s with `Invalid parameters!`. HTML `Calendar.aspx` is only a fallback view. |
| **Open States** | API v3 JSON, `X-API-KEY` from the `OPENSTATES_API_KEY` env (never bundled) | `openstates` (**built**) | State legislatures (NCGA bills). Needs a `--query` (the corpus is large). **Confirm each bill against its own PDF title/body** — search ranking surfaces off-topic bills. Exercised against the documented v3 schema; confirm live with a key. |
| **Diligent BoardDocs** | POST `Board.nsf/BD-GetMeetingsList?open` (form `current_committee_id=<id>`) | `boarddocs` (**built, lead-only**) | Per-site `committee_id` comes from one browser inspection (no discovery endpoint). The agenda body is POST-only HTML, so records are **leads** — not GET-span-confirmable. |
| **Curated standing docs** | a configured `doc_urls` list (sources with no per-meeting feed) | `curated` (**built**) | E.g. NC Commerce / JDIG. Emits the docs as primary; **not** date-windowed — the model reads dates from within the doc. |
| **NCUC STARW1** | ASP.NET docket portal | **none — HITL** | Portal + ViewFile.aspx both 403 to automation; no public API. Most important state body for Duke large-load/IRP. Always a coverage gap until a human or browser session pulls it. |

## Fetch posture (accuracy + ethics)
Public records, honest `User-Agent`, follow redirects, honor robots/ToS, rate-limit.
Where a site hard-blocks automation, mark it unreachable — do **not** escalate to
evasion. Text always comes from the deterministic extractor, never a model's read of
the bytes (WebFetch-style extraction proved non-deterministic on compressed gov PDFs).
