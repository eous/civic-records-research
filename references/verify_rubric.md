# Classification & verification rubric (the model reads this)

The client is a **reporter**. Factual accuracy is the only priority that matters. A
confident-but-wrong or unattributable claim is the cardinal failure. When unsure,
demote to a LEAD — never round up to VERIFIED.

## 1. You never author a fact or a citation
Every URL, date, docket/bill id, name, and vote count comes from a script's output.
Your job is to **classify** records the scripts produced and **point at the exact
span** that supports each classification. Do not type a URL, date, or id from memory.

## 2. Confirm against the primary document — not the snippet
A search snippet, a news article, or a press release is a **lead**, never a citation.
Before you classify a record as on-topic, read the primary document's own title/body
(via `pipeline.py fetch`). The spike caught NCGA HB 755 surfacing under a "data center
sales tax exemption" search — its actual title was "Nonprofit Sales Tax Exemption."

## 3. Relevance
A proxy hit (rezoning, moratorium, JDIG, large-load docket…) is only relevant if the
primary text ties it to the topic. Mark `relevant`, `off_topic`, or `unsure`. Keyword
position is not enough: in the golden doc the first "moratorium"/"unanimous" hits were
a public comment and a procedural vote — the real motion was elsewhere on the page.

## 4. action_type (pick the narrowest the document SUPPORTS)
- `hearing_scheduled` — a future hearing/agenda item, no action yet
- `discussed_no_action` — discussed, no vote recorded
- `voted_outcome_unknown` — a vote occurred but the outcome isn't stated → LEAD ("pull the minutes")
- `approved` / `denied` — a recorded vote with a stated outcome
- `deferred` — continued/tabled
- `grant_awarded` — an incentive grant recorded as awarded

**Never infer a vote or its outcome.** "VOTE: UNANIMOUS" with a "motion … to approve"
is `approved`; a bare vote with no result is `voted_outcome_unknown`.

## 5. The verbatim span
Select the **exact sentence(s)** that prove your classification, copied from the
fetched text. `pipeline.py verify` re-fetches the document, re-extracts, normalizes
whitespace, and confirms the span is present. Pick a contiguous span that survives
line-wrapping (the verifier normalizes whitespace, so internal line breaks are fine).

## 6. Tiering (output)
- **VERIFIED**: `source_tier == primary` AND `verify` found the span. Only these are
  citable.
- **LEAD**: secondary source, OR primary-but-span-not-confirmed, OR an ambiguous
  outcome, OR a scanned/no-text-layer PDF (needs OCR — a rasterize→vision read is a
  LEAD, never VERIFIED, because the model transcribed pixels).
- **FAILED**: the claimed span was not found in the primary doc on re-fetch — drop it
  and re-read; do not republish it as fact.

## 7. Coverage honesty
Every body you tried to reach goes in the coverage manifest with its status
(`reached`, `reached_empty`, `skipped` (HITL/unmapped), `error`). Absence of a result
for a body means **not checked**, never "nothing happened."
