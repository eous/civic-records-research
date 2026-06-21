#!/usr/bin/env python3
"""Civic-records map: turn a finished dossier into a color-coded choropleth.

This is the last, optional stage. It reads the dossier emitted by
``pipeline.py format --json`` (or a raw record list) on stdin and renders a
county-level choropleth of where activity was found:

  verified  (a primary doc, span-confirmed)   -> green
  lead      (unconfirmed)                      -> amber
  upcoming  (a scheduled future meeting)       -> blue   [monitor mode]
  checked   (a body was reached, nothing found)-> light grey
  blocked   (a body we could not reach, HITL)  -> red-grey
  not checked (no adapter / not enumerated)    -> faint

Statewide bodies (NCGA, NCUC, JDIG, ...) have no single county, so they render
as status chips in a side panel. In monitor mode an "Upcoming meetings" table
lists each scheduled meeting's date and how relevant it looks.

The output is a Vega-Lite spec rendered to SVG (``--format svg``, the default,
via vl-convert) or the spec itself (``--format vega``) for an interactive
``ui://`` panel. Geometry is the canonical us-atlas counties topojson (Census
public-domain boundaries), fetched + cached, never bundled — so the same code
scales from NC to the whole US by adding bodies to the source map.

The map authors no facts: every county's color and every date comes from the
script-verified dossier, joined to geography through the FIPS codes in
``references/nc_jurisdictions.json``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sources  # noqa: E402  (sibling module; scripts/ dir is on sys.path[0])
from pipeline import _as_records, _load_json_file, _load_map  # noqa: E402

try:  # the renderer half of the standard viz stack; provided in-host by turnstone
    import vl_convert as vlc
except Exception:  # pragma: no cover - exercised via the degraded-path test
    vlc = None  # type: ignore[assignment]

# Default geometry: the canonical us-atlas counties topojson (a versioned, CDN-pinned
# redistribution of the Census Bureau's public-domain cartographic boundaries). One file
# covers every US county; the spec filters it to the covered states. Override with --geo-url.
DEFAULT_GEO_URL = "https://cdn.jsdelivr.net/npm/us-atlas@3/counties-10m.json"

# tier -> (legend label, fill). Order is the legend order + the precedence rank (high first).
_TIERS: list[tuple[str, str, str]] = [
    ("upcoming", "Upcoming meeting", "#1565c0"),
    ("verified", "Verified", "#2e7d32"),
    ("lead", "Lead (unconfirmed)", "#f9a825"),
    ("checked-empty", "Checked — nothing found", "#cfd8dc"),
    ("blocked", "Could not reach", "#ef9a9a"),
    ("not-checked", "Not checked", "#f3f3f3"),
]
# Precedence when a county/body has several signals. "upcoming" ranks highest but is only
# ever produced in monitor mode (see _record_tier), so it never applies retrospectively.
_TIER_RANK = {t: len(_TIERS) - i for i, (t, _, _) in enumerate(_TIERS)}
_TIER_LABEL = {t: lbl for t, lbl, _ in _TIERS}
_TIER_COLOR = {t: col for t, _, col in _TIERS}


# --------------------------------------------------------------------- input + dates


def _parse_input(
    obj: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str, str]:
    """Normalize stdin into (records, coverage, title, as_of). Accepts the
    ``format --json`` dossier, a harvest ``{records, coverage}`` object, or a bare
    record list."""
    title, as_of = "", ""
    coverage: list[dict[str, Any]] = []
    if isinstance(obj, dict) and ("verified" in obj or "leads" in obj):
        records = (
            list(obj.get("verified") or [])
            + list(obj.get("leads") or [])
            + list(obj.get("failed") or [])
        )
        cov = obj.get("coverage")
        coverage = cov if isinstance(cov, list) else []
        title = str(obj.get("title") or "")
        as_of = str(obj.get("as_of") or "")
    else:
        records = _as_records(obj)
        if isinstance(obj, dict):
            cov = obj.get("coverage")
            if isinstance(cov, list):
                coverage = cov
            elif isinstance(cov, dict):
                coverage = [cov]
    return records, coverage, title, as_of


def _as_date(value: str) -> dt.date | None:
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _today(as_of: str) -> dt.date:
    return _as_date(as_of) or dt.date.fromisoformat(sources.utcnow()[:10])


def _detect_mode(records: list[dict[str, Any]], today: dt.date, requested: str) -> str:
    """auto -> monitor if any record points at a future/scheduled meeting, else
    retrospective."""
    if requested in ("retrospective", "monitor"):
        return requested
    for rec in records:
        if rec.get("action_type") == "hearing_scheduled":
            return "monitor"
        d = _as_date(rec.get("meeting_date", ""))
        if d and d > today:
            return "monitor"
    return "retrospective"


# --------------------------------------------------------------------- geo join index


def _abbr(jurisdiction: str, body: str) -> str:
    """A short label for a statewide body: prefer a parenthetical acronym
    (``... (NCUC)`` -> ``NCUC``), else NC-prefixed initials (``General Assembly`` ->
    ``NCGA``)."""
    if "(" in body and body.rstrip().endswith(")"):
        inside = body[body.rfind("(") + 1 : body.rfind(")")].strip()
        if inside:
            return inside
    stop = {"of", "the", "and", "for", "committee", "commission", "department"}
    initials = "".join(w[0] for w in body.split() if w.lower() not in stop and w[0].isalpha())
    prefix = "NC" if jurisdiction.lower().startswith("north carolina") else ""
    return (prefix + initials).upper()[:6] or body[:6]


class GeoIndex:
    """Join keys built once from the source map.

    A record carries only a ``jurisdiction`` string (always set verbatim from the
    body's config), so that is the reliable key to a county FIPS. Statewide bodies
    share the jurisdiction ``"North Carolina (state)"``; their adapters preserve the
    config ``body`` name, so they are keyed by ``(jurisdiction, body)``. Coverage
    entries are keyed by ``body_id``.
    """

    def __init__(self, source_map: dict[str, Any]) -> None:
        self.juris_to_fips: dict[str, str] = {}
        self.fips_to_signal: dict[str, str] = {}
        self.bodyid_to_fips: dict[str, str | None] = {}
        self.statewide: list[dict[str, str]] = []
        self.covered_states: set[int] = set()
        self._statewide_key: dict[tuple[str, str], str] = {}  # (juris, body) -> abbr
        for b in source_map.get("bodies", []):
            sfips = str(b.get("state_fips") or "")
            if sfips.isdigit():
                self.covered_states.add(int(sfips))
            fips = str(b.get("fips") or "")
            juris = str(b.get("jurisdiction") or "")
            body = str(b.get("body") or "")
            bid = str(b.get("id") or "")
            signal = str(b.get("datacenter_signal") or "")
            if fips:
                self.juris_to_fips.setdefault(juris, fips)
                self.fips_to_signal[fips] = signal
                self.bodyid_to_fips[bid] = fips
            else:
                self.bodyid_to_fips[bid] = None
                abbr = _abbr(juris, body)
                self.statewide.append({"id": bid, "body": body, "abbr": abbr, "signal": signal})
                self._statewide_key[(juris, body)] = abbr

    def statewide_abbr(self, jurisdiction: str, body: str) -> str | None:
        return self._statewide_key.get((jurisdiction, body))


# --------------------------------------------------------------------- tier resolution


def _record_tier(rec: dict[str, Any], mode: str, today: dt.date) -> str | None:
    """The tier a single record contributes, or None if it shouldn't paint anything
    (e.g. a ``failed`` re-fetch). In monitor mode a scheduled/future meeting is
    ``upcoming`` regardless of its verification status (the headline is *when*)."""
    vs = rec.get("verify_status")
    if vs == "failed":
        return None
    if mode == "monitor":
        d = _as_date(rec.get("meeting_date", ""))
        if rec.get("action_type") == "hearing_scheduled" or (d and d > today):
            return "upcoming"
    if vs == "verified":
        return "verified"
    if vs in ("lead", "unverified"):
        return "lead"
    return None


def _better(rank: dict[str, int], a: str | None, b: str | None) -> str | None:
    if a is None:
        return b
    if b is None:
        return a
    return a if rank.get(a, 0) >= rank.get(b, 0) else b


def _coverage_tier(status: str) -> str:
    """Coverage-manifest status -> tier for a body that produced no records. One mapping
    for both counties and statewide bodies, so the same status never colors them
    differently. 'unknown' (body not in the source map) counts as 'could not reach'."""
    if status in ("reached", "reached_empty"):
        return "checked-empty"
    if status in ("skipped", "error", "unknown"):
        return "blocked"
    return "not-checked"


def resolve_counties(
    records: list[dict[str, Any]],
    coverage: list[dict[str, Any]],
    geo: GeoIndex,
    mode: str,
    today: dt.date,
) -> dict[str, dict[str, str]]:
    """Strongest tier per county FIPS, plus a human place label. Records win over the
    coverage fallback (reached -> checked-empty, skipped/error/unknown -> blocked)."""
    out: dict[str, dict[str, str]] = {}

    def bump(fips: str, tier: str, place: str) -> None:
        cur = out.get(fips)
        if cur is None:
            out[fips] = {"fips": fips, "tier": tier, "place": place}
        else:
            cur["tier"] = _better(_TIER_RANK, cur["tier"], tier) or cur["tier"]
            if place and not cur.get("place"):
                cur["place"] = place

    for rec in records:
        fips = geo.juris_to_fips.get(str(rec.get("jurisdiction") or ""))
        if not fips:
            continue  # statewide or unknown -> handled elsewhere
        tier = _record_tier(rec, mode, today)
        if tier:
            bump(fips, tier, str(rec.get("jurisdiction") or ""))
    for cov in coverage:
        fips = geo.bodyid_to_fips.get(str(cov.get("body_id") or ""))
        if not fips:
            continue
        tier = _coverage_tier(str(cov.get("status") or ""))
        if tier != "not-checked":
            bump(fips, tier, str(cov.get("body") or ""))
    return out


def resolve_statewide(
    records: list[dict[str, Any]],
    coverage: list[dict[str, Any]],
    geo: GeoIndex,
    mode: str,
    today: dt.date,
) -> list[dict[str, str]]:
    """One status row per statewide body, in source-map order. Status comes from its
    records (attributed by jurisdiction+body) and falls back to the coverage manifest
    (via _coverage_tier — identical mapping to the county path)."""
    by_abbr: dict[str, str | None] = {s["abbr"]: None for s in geo.statewide}
    for rec in records:
        abbr = geo.statewide_abbr(str(rec.get("jurisdiction") or ""), str(rec.get("body") or ""))
        if abbr is None:
            continue
        by_abbr[abbr] = _better(_TIER_RANK, by_abbr.get(abbr), _record_tier(rec, mode, today))
    cov_by_id = {str(c.get("body_id") or ""): c for c in coverage}
    rows: list[dict[str, str]] = []
    for s in geo.statewide:
        tier = by_abbr.get(s["abbr"]) or _coverage_tier(
            str(cov_by_id.get(s["id"], {}).get("status") or "")
        )
        rows.append({"body": s["abbr"], "tier": tier})
    return rows


def _short_place(jurisdiction: str) -> str:
    """A compact place label for the upcoming table (drop the state suffix)."""
    return (
        jurisdiction.replace(", North Carolina", "")
        .replace("North Carolina (state)", "NC (state)")
        .strip()
    )


def resolve_upcoming(
    records: list[dict[str, Any]], geo: GeoIndex, today: dt.date
) -> list[dict[str, str]]:
    """One row per scheduled meeting, keyed by (place, body): distinct bodies in the same
    county each show, so a relevant body isn't hidden behind a sooner low-relevance body.
    Within a single body the SOONEST meeting is kept (a body that meets repeatedly doesn't
    double-list — note a later-but-more-relevant meeting of that same body is not listed
    separately). Sorted soonest-first; a missing date sorts last and never displaces a
    real-dated meeting (the display sentinel is kept out of the comparison key)."""
    soonest: dict[tuple[str, str], dict[str, str]] = {}
    for rec in records:
        if _record_tier(rec, "monitor", today) != "upcoming":
            continue
        place = str(rec.get("jurisdiction") or "?")
        body = str(rec.get("body") or "")
        date = str(rec.get("meeting_date") or "")  # raw (may be "")
        sortdate = date or "9999-99-99"  # compare/sort key: missing dates sort last
        relevance = str(rec.get("relevance") or "unsure") or "unsure"
        fips = geo.juris_to_fips.get(place, "")
        signal = geo.fips_to_signal.get(fips, "")
        key = (place, body)
        cur = soonest.get(key)
        if cur is None or sortdate < cur["sortdate"]:
            label = f"{body} — {_short_place(place)}" if body else _short_place(place)
            soonest[key] = {
                "place": place,
                "body": body,
                "label": label,
                "date": date,  # raw date (tests + downstream); "" when unknown
                "sortdate": sortdate,
                "relevance": relevance,
                "signal": signal,
                "summary": f"{date or '(date TBD)'} · {relevance}"
                + (f" · {signal} signal" if signal else ""),
            }
    return sorted(soonest.values(), key=lambda r: (r["sortdate"], r["label"]))


# --------------------------------------------------------------------- spec assembly


def _state_filter(states: set[int], field: str, *, county: bool) -> str:
    """A Vega-Lite predicate expression keeping only the covered states. County ids are
    5-digit (``37135``), state ids 2-digit (``37``)."""
    if not states:
        return "true"
    if county:
        return " || ".join(
            f"(datum.{field}>={s * 1000} && datum.{field}<{(s + 1) * 1000})" for s in sorted(states)
        )
    return " || ".join(f"datum.{field}=={s}" for s in sorted(states))


def _geo_data(geo_url: str, topo: dict[str, Any] | None, feature: str) -> dict[str, Any]:
    """Topojson data source: inlined values for SVG (vl-convert renders offline) or a
    URL for the interactive vega spec. Each layer carries its own data block — a single
    named dataset can't be referenced twice with different ``format.feature`` values
    (vega rejects the duplicate pipeline name)."""
    fmt = {"type": "topojson", "feature": feature}
    if topo is not None:
        return {"values": topo, "format": fmt}
    return {"url": geo_url, "format": fmt}


def _present_tiers(*tier_groups: list[dict[str, str]]) -> tuple[list[str], list[str]]:
    """Legend domain/range limited to tiers actually on the map (keeps the legend honest)."""
    present = {row["tier"] for group in tier_groups for row in group}
    present.add("not-checked")
    domain = [t for t, _, _ in _TIERS if t in present]
    return domain, [_TIER_COLOR[t] for t in domain]


def build_spec(
    *,
    counties: dict[str, dict[str, str]],
    statewide: list[dict[str, str]],
    upcoming: list[dict[str, str]],
    geo: GeoIndex,
    mode: str,
    title: str,
    as_of: str,
    geo_url: str,
    topo: dict[str, Any] | None,
) -> dict[str, Any]:
    """Assemble the Vega-Lite spec: county choropleth + state borders, a statewide
    panel, and (monitor) an upcoming-meetings table."""
    findings = list(counties.values())
    domain, drange = _present_tiers(findings, statewide)
    # readable legend labels without leaking the internal tier keys
    label_expr = "{" + ", ".join(f"'{t}': '{_TIER_LABEL[t]}'" for t in domain) + "}[datum.value]"
    color_def: dict[str, Any] = {
        "field": "tierc",
        "type": "nominal",
        "scale": {"domain": domain, "range": drange},
        "legend": {
            "title": "Finding",
            "orient": "bottom",
            "columns": 3,
            "symbolType": "square",
            "labelExpr": label_expr,
        },
    }

    county_filter = _state_filter(geo.covered_states, "fipsn", county=True)
    state_filter = _state_filter(geo.covered_states, "sfipsn", county=False)

    county_layer = {
        "data": _geo_data(geo_url, topo, "counties"),
        "transform": [
            {"calculate": "toNumber(datum.id)", "as": "fipsn"},
            {"filter": county_filter},
            {
                "lookup": "id",
                "from": {
                    "data": {"values": findings},
                    "key": "fips",
                    "fields": ["tier", "place"],
                },
            },
            {"calculate": "datum.tier ? datum.tier : 'not-checked'", "as": "tierc"},
        ],
        "mark": {"type": "geoshape", "stroke": "#ffffff", "strokeWidth": 0.4},
        "encoding": {
            "color": color_def,
            "tooltip": [
                {"field": "place", "title": "Jurisdiction"},
                {"field": "tierc", "title": "Finding"},
            ],
        },
    }
    state_layer = {
        "data": _geo_data(geo_url, topo, "states"),
        "transform": [
            {"calculate": "toNumber(datum.id)", "as": "sfipsn"},
            {"filter": state_filter},
        ],
        "mark": {
            "type": "geoshape",
            "fill": None,
            "stroke": "#607d8b",
            "strokeWidth": 1.0,
        },
    }
    map_view = {
        "width": 640,
        "height": 420,
        "projection": {"type": "albersUsa"},
        "layer": [county_layer, state_layer],
    }

    panel = {
        "width": 150,
        "title": {"text": "Statewide bodies", "fontSize": 12, "anchor": "start"},
        "data": {"values": [{**r, "tierc": r["tier"]} for r in statewide]},
        "mark": {"type": "square", "size": 260},
        "encoding": {
            "y": {
                "field": "body",
                "type": "nominal",
                "sort": [r["body"] for r in statewide],
                "axis": {
                    "title": None,
                    "domain": False,
                    "ticks": False,
                    "labelFontSize": 11,
                },
            },
            "x": {"value": 14, "axis": None},
            "color": {**color_def, "legend": None},
            "tooltip": [
                {"field": "body", "title": "Body"},
                {"field": "tier", "title": "Status"},
            ],
        },
    }

    # share the tier color scale across map<->panel ONLY (one legend); the upcoming
    # table's relevance scale must stay independent (different field + colors).
    top = {
        "hconcat": [map_view, panel],
        "spacing": 10,
        "resolve": {"scale": {"color": "shared"}},
    }
    subtitle = [
        s
        for s in (
            f"As of {as_of[:10]}." if as_of else "",
            "Verified = a primary document says this (script-confirmed); leads are unconfirmed.",
        )
        if s
    ]
    spec: dict[str, Any] = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "title": {
            "text": title or "Civic records map",
            "subtitle": subtitle,
            "anchor": "start",
            "fontSize": 16,
            "subtitleFontSize": 11,
            "subtitleColor": "#555",
        },
        "config": {"view": {"stroke": None}, "font": "Liberation Sans"},
        # vconcat defaults color to shared; force independent so the upcoming table's
        # relevance scale doesn't merge with the map/panel tier scale (inner hconcat
        # re-shares tier across map<->panel).
        "resolve": {"scale": {"color": "independent"}},
    }

    if mode == "monitor" and upcoming:
        table = {
            "title": {"text": "Upcoming meetings", "fontSize": 12, "anchor": "start"},
            "data": {"values": upcoming},
            "mark": {"type": "text", "align": "left", "dx": 6, "fontSize": 11},
            "encoding": {
                "y": {
                    "field": "label",
                    "type": "nominal",
                    "sort": {"field": "sortdate"},
                    "axis": {
                        "title": None,
                        "domain": False,
                        "ticks": False,
                        "labelFontSize": 11,
                        "labelLimit": 420,
                    },
                },
                "x": {"value": 0, "axis": None},
                "text": {"field": "summary"},
                "color": {
                    "field": "relevance",
                    "type": "nominal",
                    "scale": {
                        "domain": ["relevant", "unsure", "off_topic"],
                        "range": ["#2e7d32", "#9e9e9e", "#bdbdbd"],
                    },
                    "legend": None,
                },
            },
        }
        spec["vconcat"] = [top, table]
    else:
        spec.update(top)

    return spec


# --------------------------------------------------------------------- geometry fetch


def _cache_path(geo_url: str) -> Path:
    digest = hashlib.sha256(geo_url.encode("utf-8")).hexdigest()[:16]
    return Path(os.environ.get("TMPDIR", "/tmp")) / f"civic-geo-{digest}.json"


def fetch_topojson(geo_url: str, *, use_cache: bool = True) -> dict[str, Any]:
    """Fetch (and cache) the topojson basemap with the bundle's hardened http_get.
    Cached so repeated renders / monitor runs don't re-fetch. Raises on failure."""
    cache = _cache_path(geo_url)
    if use_cache and cache.exists():
        cached = _load_json_file(cache)
        if isinstance(cached, dict) and cached.get("objects"):
            return cached
    body, ctype, status = sources.http_get(geo_url)
    if status != 200 or not body:
        raise RuntimeError(f"geometry fetch failed ({geo_url}): status {status}, type {ctype[:60]}")
    topo = json.loads(body)
    if not isinstance(topo, dict) or "objects" not in topo:
        raise RuntimeError("unexpected geometry payload (not a topojson object)")
    if use_cache:
        try:
            cache.write_text(json.dumps(topo), encoding="utf-8")
        except OSError:  # pragma: no cover - cache is best-effort
            pass
    return topo


# --------------------------------------------------------------------- CLI


def render(args: argparse.Namespace) -> tuple[str, str]:
    """Returns (payload, content_kind). content_kind is 'svg' or 'vega'."""
    # Validate the geometry URL for BOTH output paths: the SVG path fetches it (http_get
    # also re-checks the host), but the vega path embeds it in the spec for a ui:// panel
    # to fetch, so reject a non-http(s) scheme (file:/data:/javascript:) up front.
    if urlsplit(args.geo_url).scheme not in ("http", "https"):
        raise ValueError("--geo-url must be an http(s) URL")
    records, coverage, in_title, as_of = _parse_input(_read_stdin_json())
    if args.coverage:
        cov = _load_json_file(args.coverage)
        if isinstance(cov, list):
            coverage = cov
    geo = GeoIndex(_load_map(args.map))
    today = _today(as_of)
    mode = _detect_mode(records, today, args.mode)
    title = args.title or in_title

    counties = resolve_counties(records, coverage, geo, mode, today)
    statewide = resolve_statewide(records, coverage, geo, mode, today)
    upcoming = resolve_upcoming(records, geo, today) if mode == "monitor" else []

    want_svg = args.format == "svg"
    # SVG inlines the geometry (vl-convert renders offline); the vega spec references it
    # by URL so an interactive ui:// panel fetches the CDN-cached file itself.
    topo = fetch_topojson(args.geo_url, use_cache=not args.no_cache) if want_svg else None
    spec = build_spec(
        counties=counties,
        statewide=statewide,
        upcoming=upcoming,
        geo=geo,
        mode=mode,
        title=title,
        as_of=as_of,
        geo_url=args.geo_url,
        topo=topo,
    )

    if not want_svg:
        return json.dumps(spec, indent=2, ensure_ascii=False), "vega"
    if vlc is None:
        sys.stderr.write(
            "vl-convert-python not installed; emitting the Vega-Lite spec instead of SVG. "
            "Install altair + vl-convert-python (in-host for turnstone) for SVG output.\n"
        )
        return json.dumps(spec, indent=2, ensure_ascii=False), "vega"
    return vlc.vegalite_to_svg(vl_spec=json.dumps(spec)), "svg"


def _read_stdin_json() -> Any:
    raw = sys.stdin.read().strip()
    return json.loads(raw) if raw else []


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Render a civic-records dossier as a choropleth map")
    p.add_argument("--coverage", help="coverage manifest JSON (if stdin is a bare record list)")
    p.add_argument("--title", help="override the map title (else taken from the dossier)")
    p.add_argument(
        "--mode",
        choices=["auto", "retrospective", "monitor"],
        default="auto",
        help="auto = monitor if any record is a future/scheduled meeting",
    )
    p.add_argument("--format", choices=["svg", "vega"], default="svg")
    p.add_argument("--out", help="write to this path instead of stdout")
    p.add_argument("--map", help="override the source map path")
    p.add_argument("--geo-url", default=DEFAULT_GEO_URL, dest="geo_url")
    p.add_argument("--no-cache", action="store_true", help="bypass the geometry cache")
    args = p.parse_args(argv)

    payload, _kind = render(args)
    if args.out:
        Path(args.out).write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload + ("\n" if not payload.endswith("\n") else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
