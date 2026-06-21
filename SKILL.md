---
name: civic-research
description: Research what local, regional, and state government bodies (city councils, county commissioners, planning/zoning boards, town halls, legislative committees, utility/docket bodies) have done — or are scheduled to do — on a topic, and produce a CITED, INDEPENDENTLY VERIFIABLE dossier suitable for a reporter. Built accuracy-first: it never authors a fact or a URL, confirms every claim against the primary document's own text via a deterministic re-fetch, and splits findings into VERIFIED (citable) vs LEADS (chase before publishing). Use for questions like "what did the county commission do about data centers in the last 30 days", "which NC bodies have rezoning/moratorium/incentive items on the topic", or any request to track meeting agendas, minutes, public hearings, votes, or economic-development grants on a subject. Triggers: meeting records, agendas, minutes, rezoning, moratorium, public hearing, town hall, what did [body] decide about [topic], data center tracking.
when_to_use: A reporter or researcher needs a fact-checked, source-linked summary of government meeting activity (records or upcoming agendas) on a topic, where getting attribution exactly right matters more than breadth.
license: Apache-2.0
version: 1.0.0
compatibility: Python 3.11+ with pypdfium2 + httpx (both in-host for turnstone). The optional map step renders via vl-convert-python, with altair alongside as the standard viz stack (in-host for turnstone; pip-install for standalone). Run scripts with the host/venv interpreter.
---

# Civic records research

You turn a topic + place + time window into a **verifiable evidence dossier**. The
client publishes, so accuracy outranks everything. Deterministic work is done by the
bundle's scripts; your job is the three things only judgment can do: **expand the
topic, classify what a primary document says, and select the exact span that proves
it.** Read `$SKILL_RESOURCES_DIR/references/verify_rubric.md` before classifying.

## Iron rules
1. **Never author a fact or a citation.** URLs, dates, ids, vote counts come only
   from script output. You select records and point at spans — you never type a URL
   or date from memory.
2. **Confirm against the primary document, not the snippet.** A news article or
   search result is a *lead*, never a citation.
3. **VERIFIED vs LEADS, never blended.** Only a primary document whose span the
   verifier re-confirmed is citable. Everything else is a lead to chase.
4. **Never infer a vote or its outcome.** Use the `action_type` vocabulary; a vote
   with no recorded result is `voted_outcome_unknown`.
5. **Absence ≠ nothing happened.** Every body you couldn't reach goes in the
   coverage manifest.

## Paths (read first)
Your shell's working directory is **not** the bundle, and every command runs in a fresh
shell, so **never use a bare relative path** like `references/...` — it will not resolve.
All bundle files live under `$SKILL_RESOURCES_DIR` (set by the host). Throughout the steps:
- **`pipeline.py <cmd>` means** `python3 "$SKILL_RESOURCES_DIR/scripts/pipeline.py" <cmd>` —
  write it out in full on every call.
- read a bundle file by full path, e.g. `cat "$SKILL_RESOURCES_DIR/references/verify_rubric.md"`.
- write your own scratch files under `/tmp/` (e.g. `/tmp/taxonomy.json`).

## Workflow
Scripts read/write JSON on stdin/stdout (pipe the stages together).

1. **Parse** the request → topic, NC scope, date window (e.g. last 30 days),
   direction (retrospective).
2. **Expand the taxonomy** (judgment). Start from
   `$SKILL_RESOURCES_DIR/references/datacenter_taxonomy.json`; extend keywords + proxies
   for the topic and save to `/tmp/taxonomy.json`. Proxies (rezoning,
   moratorium, JDIG, large-load docket…) are how the topic actually surfaces.
3. **Enumerate** bodies: `pipeline.py enumerate [--level county] [--signal high]`.
   Keep every `skipped`/HITL body for the coverage manifest.
4. **Harvest** each body with an adapter:
   `pipeline.py harvest --body-id ID --since YYYY-MM-DD --until YYYY-MM-DD`.
   Collect `records` and the `coverage` entry from each. For `openstates` bodies
   (state legislature) also pass `--query "<taxonomy terms>"` and set
   `OPENSTATES_API_KEY` in the env — the bill corpus is too large to fetch wholesale;
   verify still confirms each bill against its primary text PDF.
5. **Fetch + read** each candidate document: `pipeline.py fetch DOC_URL`. Read the
   returned `text` (it is the deterministic extraction — trust it, not your guess of
   the bytes). A PDF with `extract_ok:false` is a scanned doc → a LEAD (needs OCR),
   not a negative.
6. **Prescreen** to narrow: pipe the **fetched** records (each with the `text` field
   from step 5) through `pipeline.py prescreen --taxonomy /tmp/taxonomy.json`. It
   matches on text, not titles — minutes/agenda titles are generic, so prescreening
   before fetching would wrongly drop everything. It narrows the *fetched* set.
7. **Classify** each narrowed record (judgment, per `$SKILL_RESOURCES_DIR/references/verify_rubric.md`): set
   `relevance`, `action_type`, `source_tier`, and copy the **exact** proving
   sentence(s) into `verbatim_excerpt`.
8. **Verify**: `echo '<record json>' | pipeline.py verify`. It re-fetches,
   span-confirms (normalized for ligatures/dashes/whitespace), and sets
   `verify_status`. A span that only matches across a page boundary, or is too short
   to be specific, becomes a LEAD — pick a contiguous, substantive sentence. Trust the
   verdict — `failed` means the span wasn't in the doc; drop it and re-read.
9. **Dedup**: pipe all records through `pipeline.py dedup`.
10. **Format**: write the collected coverage entries to `/tmp/coverage.json` and the
    records to `/tmp/records.json`, then
    `cat /tmp/records.json | pipeline.py format --coverage /tmp/coverage.json --title "..."`.
    Present the dossier verbatim; lead with the disclaimer it emits.
11. **Map (optional)**: render a county choropleth of where activity was found, piped
    straight from the dossier JSON —
    `cat /tmp/records.json | pipeline.py format --json --coverage /tmp/coverage.json --title "..." | python3 "$SKILL_RESOURCES_DIR/scripts/map.py" --out /tmp/map.svg`.
    Counties are shaded **verified** vs **lead**; statewide bodies (NCGA, NCUC, JDIG) appear
    in a side panel; counties checked-but-empty and not-checked are distinct shades (absence
    ≠ nothing). In monitor mode it also lists upcoming meetings with date + how relevant each
    looks. Add `--format vega` to emit the Vega-Lite spec (for an interactive `ui://` panel)
    instead of SVG. The map authors no facts — every color/date comes from the dossier;
    county geometry is fetched from public-domain Census/us-atlas data and cached under `/tmp`.

## Output
A two-tier dossier: **Verified** (citable, with quote + page + source URL + sha256),
**Leads** (unconfirmed), and a **Coverage** manifest. Tell the user plainly what was
unreachable (e.g. NCUC is HITL) and that VERIFIED means "the document says this," not
that you vouch it is true — they confirm with the body before publishing.

Optionally (step 11) a **color-coded county map** shows where verified vs lead activity
clusters — and in monitor mode where upcoming meetings are, when, and how relevant they
look. It is a visual companion to the dossier, never a substitute for the cited records.

## Prospective / monitor mode
To track **upcoming** gatherings that plan to discuss/vote/act (not past records), run the
same pipeline with two changes:
- **Future window:** `--since <today> --until <today+horizon>` (e.g. +30d). Focus on
  agendas; classify scheduled items as `hearing_scheduled` (the published agenda is the
  primary doc, so it can still be VERIFIED — but the outcome is future, never approved/denied).
- **State, for repeated runs:** pipe the final records through
  `pipeline.py dedup --state /path/to/monitor.state.json`. It emits only items not seen
  before, and **re-surfaces an item whose agenda changed** (its `content_sha256` differs —
  an amended agenda is itself newsworthy). Use the same `*.state.json` file each run.
- **Map it:** pipe the monitor dossier (`format --json`) through `map.py` (step 11) for the
  upcoming-meetings map + table; it auto-detects monitor mode from the future meeting dates.
The skill doesn't self-schedule; the operator runs it periodically (turnstone cron / `/loop`).

**Monitor limits:** change-detection needs a `content_sha256`, so **lead-only sources that
are never fetched (e.g. BoardDocs) surface as new but won't re-flag a later amendment**; and
the state file grows over a long-lived monitor (rotate it if needed).
