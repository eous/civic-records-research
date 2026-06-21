# Civic Records Research

An accuracy-first **Agent Skill** (`SKILL.md` bundle) that turns a *topic + place + time
window* into a **verifiable, cited dossier** of government-meeting activity — what local,
regional, and state bodies have **done** (records) or are **scheduled to do** (upcoming
agendas) on a subject. Built for newsroom use, where attribution has to be exactly right.

First instance: **North Carolina data centers**.

## Use it

This is a standard `SKILL.md` bundle (Anthropic Agent Skills format). With
[turnstone](https://github.com/turnstonelabs/turnstone), import it straight from GitHub:

```
https://github.com/eous/civic-records-research
```

turnstone resolves `SKILL.md` at the repo root and pulls the `scripts/` + `references/`
resources; `tests/` and this README are ignored by the importer.

## How it works — accuracy is the only priority

The cardinal failure for a reporter is a confident, wrong, or unattributable claim. The
design is a firewall against exactly that:

- **The model never authors a fact or a citation.** Every URL, date, id, and vote count
  comes from a script; the model only *classifies* records and *points at* the exact span
  that proves each claim. Prose does judgment; scripts do everything deterministic.
- **Text comes from a deterministic extractor** (`pypdfium2`), never a model's read of the
  raw bytes.
- **Span-confirm:** `verify` independently re-fetches the primary document, re-extracts,
  and confirms the exact quote is present (whitespace/ligature/dash-normalized). Only a
  primary document whose span is confirmed becomes **VERIFIED**; everything else is a
  **LEAD**. The two are never blended.
- **Never infers a vote or its outcome**, and a first-class coverage manifest reports what
  couldn't be reached (absence = "not checked," not "nothing happened").

## Sources (NC seed)

| Platform | Adapter | Bodies |
|---|---|---|
| CivicPlus AgendaCenter | `civicplus_agendacenter` | Orange County |
| Granicus Legistar (Web API) | `legistar` | Charlotte, Mecklenburg, Chatham |
| Open States v3 | `openstates` | NC General Assembly (bills) |
| Curated standing docs | `curated` | NC Commerce / JDIG incentives |
| Diligent BoardDocs | `boarddocs` | Raleigh\* |

Person County (Laserfiche) and the NC Utilities Commission (no public API) are mapped but
not yet adapted. Adding a body already on a supported platform is usually a one-entry change
in `references/nc_jurisdictions.json` — no code.

## Pipeline

The model drives deterministic stages (JSON in/out):

```
enumerate → harvest → fetch → prescreen → [classify] → verify → dedup → format
```

**Prospective / monitor mode:** run with a future window and `dedup --state <file>` to
surface only new or changed upcoming agendas across repeated (scheduled) runs.

## Configuration

- `OPENSTATES_API_KEY` (environment) — free key from openstates.org, for the `openstates`
  adapter. Never commit it.
- BoardDocs bodies need a per-site `committee_id` (from one browser inspection) set in the
  source map.

## Development

The bundle ships **no third-party dependencies** — turnstone provides `pypdfium2` + `httpx`
in-process. For standalone development/testing:

```
pip install -r requirements-dev.txt
python -m pytest tests/
```

## Limits (read these)

- Recall is bounded by source coverage; civic platforms are a long tail.
- **BoardDocs records are leads only** — agenda bodies are POST-only HTML the GET verify
  chain can't span-confirm.
- The Open States adapter is exercised against the documented v3 schema; confirm behavior
  with a live key.
- The prospective monitor flags new items and changed agendas via a content hash; lead-only
  sources (e.g. BoardDocs) have no hash, so they surface as new but won't flag a later
  amendment. Long-lived monitor state files grow (rotate if needed).
- A reporter still owns publication — **VERIFIED means "the document says this," not a
  guarantee that it is true.** Confirm with the body before publishing.

## License

Apache-2.0 — see [`LICENSE`](LICENSE). Copyright 2026 eous.
