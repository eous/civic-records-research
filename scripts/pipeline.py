#!/usr/bin/env python3
"""Civic-records pipeline CLI — the deterministic stages the model drives.

The model expands the topic taxonomy and classifies/selects spans (judgment); every
step here is deterministic and fact-bearing. Stages read/write JSON on stdin/stdout
so the model can pipe them:

  enumerate  -> bodies from the source map (filterable)
  harvest    -> {records, coverage} for one body in a date window (adapter)
  fetch URL  -> deterministic fetch + text extract (the body the model classifies)
  prescreen  -> narrow records to taxonomy hits (high recall)
  verify     -> re-fetch + whitespace-normalized span-confirm -> verified|lead|failed
  dedup      -> collapse duplicate records
  format     -> two-tier dossier (VERIFIED vs LEADS) + coverage manifest

Resolves references/ relative to $SKILL_RESOURCES_DIR (or the bundle dir in tests).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sources  # noqa: E402  (sibling module; scripts/ dir is on sys.path[0])


def _refs_dir() -> Path:
    env = os.environ.get("SKILL_RESOURCES_DIR")
    root = Path(env) if env else Path(__file__).resolve().parent.parent
    return root / "references"


def _load_json_file(path: str | Path) -> Any:
    """Read + parse JSON; on a read/parse error emit a generic stderr note and return {}
    (so a malformed/missing file can't leak its content via a traceback)."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        sys.stderr.write(f"error reading {path}: {type(e).__name__}\n")
        return {}


def _load_map(path: str | None) -> dict[str, Any]:
    p = Path(path) if path else _refs_dir() / "nc_jurisdictions.json"
    data = _load_json_file(p)
    return data if isinstance(data, dict) else {}


def _read_stdin_json() -> Any:
    raw = sys.stdin.read().strip()
    return json.loads(raw) if raw else []


def _as_records(obj: Any) -> list[dict[str, Any]]:
    """Unwrap a harvest {records, coverage} object to its records; pass a list through."""
    if isinstance(obj, dict):
        recs = obj.get("records", [])
        return recs if isinstance(recs, list) else []
    return obj if isinstance(obj, list) else []


def _note(rec: dict[str, Any], msg: str) -> None:
    rec["notes"] = (rec.get("notes", "") + " | " + msg).strip(" |")


def _emit(obj: Any) -> None:
    json.dump(obj, sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")


# --------------------------------------------------------------------------- stages


def cmd_enumerate(args: argparse.Namespace) -> int:
    bodies = _load_map(args.map).get("bodies", [])
    if args.level:
        bodies = [b for b in bodies if b.get("level") == args.level]
    if args.platform:
        bodies = [b for b in bodies if b.get("platform") == args.platform]
    if args.signal:
        bodies = [b for b in bodies if b.get("datacenter_signal") == args.signal]
    _emit(bodies)
    return 0


def cmd_harvest(args: argparse.Namespace) -> int:
    bodies = {b["id"]: b for b in _load_map(args.map).get("bodies", [])}
    cfg = bodies.get(args.body_id)
    if cfg is None:
        _emit(
            {
                "records": [],
                "coverage": {
                    "body_id": args.body_id,
                    "status": "unknown",
                    "reason": "not in source map",
                },
            }
        )
        return 0
    label = f"{cfg.get('jurisdiction', '')} / {cfg.get('body', '')}".strip(" /")
    platform = cfg.get("platform")
    if not platform or platform not in sources.ADAPTERS:
        _emit(
            {
                "records": [],
                "coverage": {
                    "body_id": args.body_id,
                    "body": label,
                    "status": "skipped",
                    "reason": cfg.get("notes")
                    or f"no adapter for platform {platform!r} (HITL/unmapped)",
                },
            }
        )
        return 0
    since = dt.date.fromisoformat(args.since)
    until = (
        dt.date.fromisoformat(args.until)
        if args.until
        else dt.date.fromisoformat(sources.utcnow()[:10])
    )
    try:
        recs = sources.get_adapter(platform).harvest(cfg, since, until, args.query)
    except Exception as e:  # pragma: no cover - network/parse
        _emit(
            {
                "records": [],
                "coverage": {
                    "body_id": args.body_id,
                    "body": label,
                    "status": "error",
                    "reason": str(e),
                },
            }
        )
        return 0
    status = "reached" if recs else "reached_empty"
    _emit(
        {
            "records": [r.to_dict() for r in recs],
            "coverage": {
                "body_id": args.body_id,
                "body": label,
                "status": status,
                "count": len(recs),
                "window": [since.isoformat(), until.isoformat()],
            },
        }
    )
    return 0


def cmd_fetch(args: argparse.Namespace) -> int:
    _emit(sources.fetch_and_extract(args.url))
    return 0


def cmd_prescreen(args: argparse.Namespace) -> int:
    records = _as_records(_read_stdin_json())
    tax = _load_json_file(args.taxonomy)
    terms = [
        t.lower()
        for t in (tax.get("keywords", []) + tax.get("proxies", []) + tax.get("use_classes", []))
        if t
    ]
    narrowed: list[dict[str, Any]] = []
    near_miss = 0
    for rec in records:
        hay = sources.normalize_ws(str(rec.get("text") or rec.get("title") or "")).lower()
        hits = sorted({t for t in terms if t in hay})
        if hits:
            rec = {**rec, "matched_terms": hits}
            narrowed.append(rec)
        else:
            near_miss += 1
    _emit({"narrowed": narrowed, "near_miss": near_miss, "terms_used": len(terms)})
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    rec = _read_stdin_json()
    if not isinstance(rec, dict) or not rec.get("doc_url") or not rec.get("verbatim_excerpt"):
        _emit({"error": "verify needs a record with doc_url and verbatim_excerpt"})
        return 2
    res = sources.fetch_and_extract(rec["doc_url"])
    rec["retrieved_at"] = res["retrieved_at"]
    rec["content_sha256"] = res["content_sha256"]
    if not res["extract_ok"]:
        rec["verify_status"] = "lead"
        rec["excerpt_page"] = None
        _note(rec, res["note"] or "unreadable")
        _emit(rec)
        return 0
    found, page = sources.span_confirm(rec["verbatim_excerpt"], res["pages"])
    if found and page is not None and rec.get("source_tier") == "primary":
        rec["verify_status"] = "verified"
        rec["excerpt_page"] = page
    elif found and page is None:
        rec["verify_status"] = "lead"
        rec["excerpt_page"] = None
        _note(rec, "span matches only across a page boundary; confirm manually")
    elif found:
        rec["verify_status"] = "lead"
        rec["excerpt_page"] = page
        _note(rec, "secondary source: lead only")
    else:
        rec["verify_status"] = "failed"
        rec["excerpt_page"] = None
        _note(rec, "excerpt NOT found in doc on re-fetch")
    _emit(rec)
    return 0


_RANK = {"verified": 3, "lead": 2, "unverified": 1, "failed": 0}


def _dedup_key(rec: dict[str, Any]) -> str:
    if rec.get("raw_id"):
        return ":".join(
            (
                rec.get("source_platform", ""),
                rec.get("jurisdiction", ""),
                rec.get("body", ""),
                rec["raw_id"],
            )
        )
    return str(rec.get("doc_url", ""))


def _filter_against_state(records: list[dict[str, Any]], path: str) -> list[dict[str, Any]]:
    """Stateful de-dup across runs (prospective monitor). Keeps a record whose key is new,
    or whose content_sha256 changed since last seen (an amended agenda for an upcoming vote
    is newsworthy); drops already-seen unchanged ones. Persists {key: sha256} back to path."""
    raw = _load_json_file(path) if Path(path).exists() else {}  # missing on first run is normal
    seen: dict[str, Any] = raw if isinstance(raw, dict) else {}
    fresh: list[dict[str, Any]] = []
    for rec in records:
        key = _dedup_key(rec)
        sha = rec.get("content_sha256", "")
        prev = seen.get(key)
        if prev is None or (sha and prev != sha):
            fresh.append(rec)
            seen[key] = sha
    Path(path).write_text(json.dumps(seen, indent=2), encoding="utf-8")
    return fresh


def cmd_dedup(args: argparse.Namespace) -> int:
    records = _as_records(_read_stdin_json())
    best: dict[str, dict[str, Any]] = {}
    for rec in records:
        key = _dedup_key(rec)
        cur = best.get(key)
        if cur is None or _RANK.get(rec.get("verify_status", "unverified"), 1) > _RANK.get(
            cur.get("verify_status", "unverified"), 1
        ):
            best[key] = rec
    deduped = list(best.values())
    if args.state:  # monitor mode: drop already-reported items, re-surface changed agendas
        deduped = _filter_against_state(deduped, args.state)
    _emit(deduped)
    return 0


_DISCLAIMER = (
    "VERIFIED = the cited primary document says this, script-confirmed on an "
    "independent re-fetch. It is not a guarantee of truth — confirm with the body "
    "before publishing. LEADS are unconfirmed and must be chased to a primary source."
)


def _fmt_record(rec: dict[str, Any]) -> str:
    head = f"- **{rec.get('body', '?')}** ({rec.get('jurisdiction', '?')}) — {rec.get('meeting_date', '?')}"
    at = rec.get("action_type") or "—"
    page = f", p.{rec['excerpt_page']}" if rec.get("excerpt_page") else ""
    lines = [
        head,
        f"  - action: `{at}` · type: {rec.get('record_type', '?')} · tier: {rec.get('source_tier', '?')}",
        f"  - quote: “{sources.normalize_ws(rec.get('verbatim_excerpt', ''))}”{page}",
        f"  - source: {rec.get('doc_url') or rec.get('url', '')}",
        f"  - retrieved: {rec.get('retrieved_at', '?')} · sha256: {str(rec.get('content_sha256', ''))[:16]}",
    ]
    if rec.get("notes"):
        lines.append(f"  - notes: {rec['notes']}")
    return "\n".join(lines)


def cmd_format(args: argparse.Namespace) -> int:
    records = _as_records(_read_stdin_json())
    verified = [r for r in records if r.get("verify_status") == "verified"]
    leads = [r for r in records if r.get("verify_status") in ("lead", "unverified")]
    failed = [r for r in records if r.get("verify_status") == "failed"]
    cov = _load_json_file(args.coverage) if args.coverage else []
    coverage = cov if isinstance(cov, list) else []

    if args.json:
        _emit(
            {
                "title": args.title,
                "as_of": sources.utcnow(),
                "disclaimer": _DISCLAIMER,
                "verified": verified,
                "leads": leads,
                "failed": failed,
                "coverage": coverage,
            }
        )
        return 0

    out: list[str] = [
        f"# {args.title}",
        "",
        f"_As of {sources.utcnow()}._",
        "",
        f"> {_DISCLAIMER}",
        "",
    ]
    out += [f"## Verified ({len(verified)})", ""]
    out += [_fmt_record(r) for r in verified] if verified else ["_None._"]
    out += ["", f"## Leads — unconfirmed ({len(leads)})", ""]
    out += [_fmt_record(r) for r in leads] if leads else ["_None._"]
    if failed:
        out += ["", f"## Dropped — excerpt not found on re-fetch ({len(failed)})", ""]
        out += [_fmt_record(r) for r in failed]
    out += ["", "## Coverage", ""]
    if coverage:
        for c in coverage:
            out.append(
                f"- {c.get('body', c.get('body_id', '?'))}: **{c.get('status', '?')}**"
                + (f" — {c['reason']}" if c.get("reason") else "")
                + (f" ({c['count']} records)" if c.get("count") is not None else "")
            )
    else:
        out.append("_No coverage manifest supplied._")
    out.append("\n> Absence of a result for a body means **not checked**, not “nothing happened.”")
    sys.stdout.write("\n".join(out) + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Civic-records research pipeline")
    sub = p.add_subparsers(dest="cmd", required=True)

    pe = sub.add_parser("enumerate")
    pe.add_argument("--level")
    pe.add_argument("--platform")
    pe.add_argument("--signal")
    pe.add_argument("--map")
    pe.set_defaults(fn=cmd_enumerate)

    ph = sub.add_parser("harvest")
    ph.add_argument("--body-id", required=True, dest="body_id")
    ph.add_argument("--since", required=True)
    ph.add_argument("--until")
    ph.add_argument("--map")
    ph.add_argument("--query", help="topic search; used by query-capable sources (e.g. openstates)")
    ph.set_defaults(fn=cmd_harvest)

    pf = sub.add_parser("fetch")
    pf.add_argument("url")
    pf.set_defaults(fn=cmd_fetch)

    pp = sub.add_parser("prescreen")
    pp.add_argument("--taxonomy", required=True)
    pp.set_defaults(fn=cmd_prescreen)

    sub.add_parser("verify").set_defaults(fn=cmd_verify)
    pd = sub.add_parser("dedup")
    pd.add_argument("--state", help="persist seen records across runs (prospective monitor)")
    pd.set_defaults(fn=cmd_dedup)

    pm = sub.add_parser("format")
    pm.add_argument("--coverage")
    pm.add_argument("--json", action="store_true")
    pm.add_argument("--title", default="Civic records dossier")
    pm.set_defaults(fn=cmd_format)

    args = p.parse_args(argv)
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
