#!/usr/bin/env python3
"""Civic-records sources: Record spine, deterministic fetch+extract, span-confirm, adapters.

Everything fact-bearing lives here so the model never authors a citation: adapters
return records whose URLs/dates/ids are script-sourced, and text comes from a
deterministic extractor (pypdfium2) — never a model's read of the bytes. The model
only classifies and points at spans.

In-host deps only: pypdfium2 (PDF, mirrors core/pdf.py), httpx (transitive), stdlib.
No network at import time.
"""

from __future__ import annotations

import contextlib
import dataclasses
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import socket
import sys
import unicodedata
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote, urlencode, urljoin, urlsplit

try:  # present in-host via httpx-sse + provider SDKs; stdlib urllib is the fallback
    import httpx
except Exception:  # pragma: no cover - defensive
    httpx = None  # type: ignore[assignment]
import urllib.request

USER_AGENT = "civic-research/0.1 (public-records research)"
HTTP_TIMEOUT = 40.0
_MAX_PDF_PAGES = 100
_MAX_BYTES = 64 * 1024 * 1024  # download ceiling (decompressed); gov PDFs are single-digit MB
_MAX_REDIRECTS = 5
_MIN_NEEDLE_CHARS = 40  # a citable verbatim span; anything shorter can't earn VERIFIED
_LEGISTAR_PAGE = 1000  # Legistar Web API page size; paginate so a busy window isn't truncated
_LEGISTAR_MAX_SKIP = 50_000  # safety cap against an API that ignores $skip

ACTION_TYPES = (
    "hearing_scheduled",
    "discussed_no_action",
    "voted_outcome_unknown",
    "approved",
    "denied",
    "deferred",
    "grant_awarded",
)


@dataclasses.dataclass
class Record:
    """One civic record. Script-set fields are citations; LLM-set are judgments."""

    # script-set (adapter)
    source_platform: str = ""
    jurisdiction: str = ""
    body: str = ""
    level: str = ""  # state | county | municipal
    meeting_date: str = ""  # ISO date, or "" if unknown
    record_type: str = ""
    title: str = ""
    url: str = ""  # citation / landing page
    doc_url: str = ""  # the document itself
    raw_id: str = ""  # platform id, for dedup
    source_tier: str = ""  # primary | secondary
    # script-set (fetch / verify)
    retrieved_at: str = ""
    content_sha256: str = ""
    verbatim_excerpt: str = ""
    excerpt_page: int | None = None
    verify_status: str = "unverified"  # unverified | verified | lead | failed
    # LLM-set
    relevance: str = ""  # relevant | off_topic | unsure
    action_type: str = ""  # one of ACTION_TYPES
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Record:
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in d.items() if k in names})


def utcnow() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_ws(s: str) -> str:
    """Collapse every run of whitespace to a single space (PDF line-wrap safe)."""
    return re.sub(r"\s+", " ", s).strip()


# Dash + quote variants pypdfium2 emits that an ASCII-typed excerpt won't contain.
_FOLD_MAP = {
    0x2010: "-",
    0x2011: "-",
    0x2012: "-",
    0x2013: "-",
    0x2014: "-",
    0x2015: "-",
    0x2212: "-",
    0x2018: "'",
    0x2019: "'",
    0x201C: '"',
    0x201D: '"',
}


def fold_for_match(s: str) -> str:
    """Normalize for span comparison: NFKC (folds ligatures, e.g. ﬁ→fi), unify dash/quote
    variants, collapse whitespace. Applied identically to excerpt and page text so an
    ASCII model excerpt matches pypdfium2's typographic output."""
    return normalize_ws(unicodedata.normalize("NFKC", s).translate(_FOLD_MAP))


# --------------------------------------------------------------------------- text


def extract_pdf_pages(data: bytes) -> list[str]:
    """Best-effort per-page text; never raises. [] on parse failure or no text layer.

    Mirrors turnstone core/pdf.py (pypdfium2, <= _MAX_PDF_PAGES) so a bundle install
    does not depend on an internal module path.
    """
    try:
        import pypdfium2 as pdfium
    except Exception:  # pragma: no cover - declared core dep; defensive
        return []
    doc = None
    try:
        doc = pdfium.PdfDocument(data)
        pages: list[str] = []
        for i, page in enumerate(doc):
            if i >= _MAX_PDF_PAGES:
                page.close()
                break
            tp = page.get_textpage()
            pages.append(tp.get_text_range() or "")
            tp.close()
            page.close()
        return pages
    except Exception:
        return []
    finally:
        if doc is not None:
            with contextlib.suppress(Exception):  # pragma: no cover
                doc.close()


class _HTMLText(HTMLParser):
    _SKIP = {"script", "style", "head", "noscript", "svg"}

    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self.parts.append(data)


def extract_html_text(data: bytes) -> str:
    p = _HTMLText()
    try:
        p.feed(data.decode("utf-8", "replace"))
    except Exception:  # pragma: no cover - malformed markup
        return ""
    return normalize_ws(" ".join(p.parts))


# --------------------------------------------------------------------------- fetch


def _host_is_safe(host: str) -> bool:
    """Reject hosts that resolve to private/loopback/link-local/reserved space (SSRF).

    Residual TOCTOU/DNS-rebinding gap: the OS re-resolves at connect time, so a low-TTL
    host could pass here yet connect elsewhere. Mitigated by the scheme allow-list, the
    per-hop recheck on GET, and no-redirect-follow on POST; full IP-pinning is deferred.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(str(info[4][0]))
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    return bool(infos)


def url_is_safe(url: str) -> tuple[bool, str]:
    """http/https only + non-internal host. The model is steered to URLs surfaced from
    untrusted fetched content, so this is a real entry point."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return False, f"scheme {parts.scheme!r} not allowed (http/https only)"
    if not parts.hostname:
        return False, "no host"
    if not _host_is_safe(parts.hostname):
        return False, "host resolves to a private/loopback/link-local address"
    return True, ""


def _read_capped(chunks: Any) -> bytes | None:
    """Accumulate a byte stream up to _MAX_BYTES; None if it overflows (DoS guard)."""
    buf: list[bytes] = []
    total = 0
    for chunk in chunks:
        total += len(chunk)
        if total > _MAX_BYTES:
            return None
        buf.append(chunk)
    return b"".join(buf)


def http_get(url: str, headers: dict[str, str] | None = None) -> tuple[bytes, str, int]:
    """GET -> (body, content_type, status). Never raises.

    Hardened: http/https only (no file://), per-hop SSRF guard, and a _MAX_BYTES
    download ceiling on the decompressed stream. `headers` adds request headers (e.g. an
    API key) — sent only after the host is validated.
    """
    ok, why = url_is_safe(url)
    if not ok:
        return b"", f"error: {why}", 0
    return _httpx_get(url, headers) if httpx is not None else _urllib_get(url, headers)


def _httpx_get(url: str, headers: dict[str, str] | None = None) -> tuple[bytes, str, int]:
    extra = headers or {}
    orig_host = urlsplit(url).hostname
    try:
        with httpx.Client(
            follow_redirects=False, timeout=HTTP_TIMEOUT, headers={"User-Agent": USER_AGENT}
        ) as c:
            cur = url
            for _ in range(_MAX_REDIRECTS + 1):
                # send caller headers (e.g. an API key) only while on the original host —
                # never replay them across a cross-host redirect.
                send = extra if urlsplit(cur).hostname == orig_host else {}
                with c.stream("GET", cur, headers=send) as r:
                    if r.is_redirect:
                        cur = str(r.url.join(r.headers.get("location", "")))
                        ok, why = url_is_safe(cur)
                        if not ok:
                            return b"", f"error: redirect {why}", 0
                        continue
                    data = _read_capped(r.iter_bytes())
                    if data is None:
                        return b"", f"error: response exceeds {_MAX_BYTES} bytes", 0
                    return data, r.headers.get("content-type", ""), r.status_code
            return b"", "error: too many redirects", 0
    except Exception as e:  # pragma: no cover - network
        return b"", f"error: {e}", 0


def _urllib_get(url: str, headers: dict[str, str] | None = None) -> tuple[bytes, str, int]:
    # Fallback only when httpx is absent. Redirects are NOT followed (fail safe rather
    # than re-implement per-hop validation); the initial URL is already vetted.
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a: Any, **k: Any) -> None:
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    # Accept-Encoding: identity so the wire-byte cap below equals the decompressed size
    # (urllib doesn't auto-inflate; the httpx path caps the decompressed stream instead).
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity", **(headers or {})},
    )
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:  # noqa: S310
            data = resp.read(_MAX_BYTES + 1)
            if len(data) > _MAX_BYTES:
                return b"", f"error: response exceeds {_MAX_BYTES} bytes", 0
            return data, resp.headers.get("Content-Type", ""), int(resp.status)
    except Exception as e:  # pragma: no cover - network
        return b"", f"error: {e}", 0


def http_post(url: str, data: str, headers: dict[str, str] | None = None) -> tuple[bytes, str, int]:
    """POST a form-encoded body -> (body, content_type, status). Never raises.

    Same guards as http_get (http/https only, SSRF host check, _MAX_BYTES ceiling); added
    only because BoardDocs' JSON endpoints are POST-only. `data` is an already-encoded
    application/x-www-form-urlencoded string (e.g. "current_committee_id=ABC123"); the
    content-type header is set unless the caller overrides it. Redirects are NOT followed
    (a POST that 30x's is treated as failure rather than silently re-issued to a new host).
    """
    ok, why = url_is_safe(url)
    if not ok:
        return b"", f"error: {why}", 0
    return (
        _httpx_post(url, data, headers) if httpx is not None else _urllib_post(url, data, headers)
    )


def _httpx_post(
    url: str, data: str, headers: dict[str, str] | None = None
) -> tuple[bytes, str, int]:
    hdrs = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        **(headers or {}),
    }
    try:
        with (
            httpx.Client(follow_redirects=False, timeout=HTTP_TIMEOUT, headers=hdrs) as c,
            c.stream("POST", url, content=data.encode("utf-8")) as r,
        ):
            if r.is_redirect:
                return b"", "error: POST redirected (not followed)", 0
            body = _read_capped(r.iter_bytes())
            if body is None:
                return b"", f"error: response exceeds {_MAX_BYTES} bytes", 0
            return body, r.headers.get("content-type", ""), r.status_code
    except Exception as e:  # pragma: no cover - network
        return b"", f"error: {e}", 0


def _urllib_post(
    url: str, data: str, headers: dict[str, str] | None = None
) -> tuple[bytes, str, int]:
    # Fallback only when httpx is absent. Redirects are NOT followed; the URL is vetted.
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a: Any, **k: Any) -> None:
            return None

    hdrs = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        **(headers or {}),
    }
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=data.encode("utf-8"), headers=hdrs, method="POST")
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT) as resp:  # noqa: S310
            body = resp.read(_MAX_BYTES + 1)
            if len(body) > _MAX_BYTES:
                return b"", f"error: response exceeds {_MAX_BYTES} bytes", 0
            return body, resp.headers.get("Content-Type", ""), int(resp.status)
    except Exception as e:  # pragma: no cover - network
        return b"", f"error: {e}", 0


def fetch_and_extract(url: str) -> dict[str, Any]:
    """Deterministic fetch + text extract with provenance. Never raises.

    Returns retrieved_at, content_sha256, status, content_type, per-page text, joined
    text, and extract_ok. A no-text-layer PDF returns extract_ok=False with a note —
    that is a coverage gap (needs OCR), NOT a "no content" negative.
    """
    body, ctype, status = http_get(url)
    out: dict[str, Any] = {
        "url": url,
        "retrieved_at": utcnow(),
        "status": status,
        "content_type": ctype,
        "bytes": len(body),
        "content_sha256": hashlib.sha256(body).hexdigest() if body else "",
        "pages": [],
        "text": "",
        "extract_ok": False,
        "kind": "",
        "note": "",
    }
    if not body or status == 0 or status >= 400:
        out["note"] = f"fetch failed (status={status}, type={ctype})"
        return out
    is_pdf = "pdf" in ctype.lower() or body[:5] == b"%PDF-"
    if is_pdf:
        out["kind"] = "pdf"
        pages = extract_pdf_pages(body)
        out["pages"] = pages
        out["text"] = "\n\n".join(p for p in pages if p.strip())
        out["extract_ok"] = bool(out["text"].strip())
        if not out["extract_ok"]:
            out["note"] = "no text layer (scanned?) — needs OCR; lead, not a negative"
    else:
        out["kind"] = "html"
        text = extract_html_text(body)
        out["pages"] = [text]
        out["text"] = text
        out["extract_ok"] = bool(text.strip())
    return out


def span_confirm(excerpt: str, pages: list[str]) -> tuple[bool, int | None]:
    """Confirm a verbatim span against extracted page text.

    Compares via fold_for_match (NFKC + dash/quote + whitespace) so an ASCII excerpt
    matches pypdfium2's typographic output. Returns (found, 1-based page); page is None
    when the span only matches across a page boundary (caller treats that as a lead, not
    a verification). A needle shorter than _MIN_NEEDLE_CHARS is rejected as too unspecific.
    """
    needle = fold_for_match(excerpt)
    if len(needle) < _MIN_NEEDLE_CHARS:
        return False, None  # too unspecific to certify (e.g. a bare "approved")
    folded = [fold_for_match(p) for p in pages]
    for i, page in enumerate(folded):
        if needle in page:
            return True, i + 1
    if needle in " ".join(folded):
        return True, None  # cross-page only — caller treats as a lead, not verified
    return False, None


# ------------------------------------------------------------------------ adapters


class Adapter:
    platform = ""

    def harvest(
        self, cfg: dict[str, Any], since: dt.date, until: dt.date, query: str | None = None
    ) -> list[Record]:
        raise NotImplementedError


class CivicPlusAgendaCenter(Adapter):
    """CivicPlus 'AgendaCenter'. The meeting date + kind + id are encoded in the
    ViewFile URL, so we regex the listing rather than walk fragile DOM."""

    platform = "civicplus_agendacenter"
    _LINK = re.compile(
        r"/AgendaCenter/ViewFile/(?P<kind>Agenda|Minutes|Packet)/_(?P<d>\d{8})-(?P<id>\d+)"
    )
    _KIND = {"Agenda": "agenda", "Minutes": "minutes", "Packet": "agenda_packet"}

    def parse_listing(
        self, html_text: str, cfg: dict[str, Any], since: dt.date, until: dt.date
    ) -> list[Record]:
        base = cfg.get("base_url") or cfg["canonical_url"]
        recs: list[Record] = []
        seen: set[str] = set()
        for m in self._LINK.finditer(html_text):
            kind = m.group("kind")
            try:
                d = dt.datetime.strptime(m.group("d"), "%m%d%Y").date()
            except ValueError:
                continue
            if not (since <= d <= until):
                continue
            rid = f"{kind}:{m.group('id')}"
            if rid in seen:
                continue
            seen.add(rid)
            recs.append(
                Record(
                    source_platform=self.platform,
                    jurisdiction=cfg["jurisdiction"],
                    body=cfg["body"],
                    level=cfg.get("level", "county"),
                    meeting_date=d.isoformat(),
                    record_type=self._KIND.get(kind, "agenda"),
                    title=f"{cfg['body']} — {kind} {d.isoformat()}",
                    url=cfg["canonical_url"],
                    doc_url=urljoin(base, m.group(0)),
                    raw_id=rid,
                    source_tier="primary",
                )
            )
        return recs

    def harvest(
        self, cfg: dict[str, Any], since: dt.date, until: dt.date, query: str | None = None
    ) -> list[Record]:
        body, _ctype, status = http_get(cfg["canonical_url"])
        if status >= 400 or status == 0 or not body:
            return []
        return self.parse_listing(body.decode("utf-8", "replace"), cfg, since, until)


class LegistarAPI(Adapter):
    """Granicus Legistar Web API (OData v3) — structured JSON with agenda/minutes file
    URLs, preferred over scraping Calendar.aspx. cfg needs 'client' (the legistar
    subdomain prefix, e.g. 'charlottenc', 'mecklenburg')."""

    platform = "legistar"
    API_BASE = "https://webapi.legistar.com"

    def parse_events(
        self, events: list[dict[str, Any]], cfg: dict[str, Any], since: dt.date, until: dt.date
    ) -> list[Record]:
        """Window is enforced HERE (since <= meeting_date <= until), mirroring
        CivicPlusAgendaCenter.parse_listing — harvest's OData $filter is a server-side
        prefilter, not the source of truth."""
        recs: list[Record] = []
        for ev in events:
            try:
                d = dt.date.fromisoformat(str(ev.get("EventDate") or "")[:10])
            except ValueError:
                continue
            if not (since <= d <= until):
                continue
            body = ev.get("EventBodyName") or cfg.get("body", "")
            eid = ev.get("EventId")
            insite = ev.get("EventInSiteURL") or cfg.get("canonical_url", "")
            for kind, field in (("minutes", "EventMinutesFile"), ("agenda", "EventAgendaFile")):
                doc = ev.get(field)
                if not doc:
                    continue
                # EventId is the per-client PK (effectively always present); fall back to
                # the file URL so a missing id can't collapse distinct docs in dedup.
                rid = f"{kind}:{eid}" if eid is not None else f"{kind}:{doc}"
                recs.append(
                    Record(
                        source_platform=self.platform,
                        jurisdiction=cfg["jurisdiction"],
                        body=body,
                        level=cfg.get("level", "municipal"),
                        meeting_date=d.isoformat(),
                        record_type=kind,
                        title=f"{body} — {kind} {d.isoformat()}",
                        url=insite,
                        doc_url=doc,
                        raw_id=rid,
                        source_tier="primary",
                    )
                )
        return recs

    def harvest(
        self, cfg: dict[str, Any], since: dt.date, until: dt.date, query: str | None = None
    ) -> list[Record]:
        client = cfg.get("client")
        if not client:
            raise ValueError("legistar body needs a 'client' in the source map")
        base = cfg.get("api_base") or self.API_BASE
        # OData v3 typed datetime literal (datetime'...', NOT a bare string). Upper bound is
        # exclusive on the next day so it stays correct if EventDate ever carries a time.
        filt = (
            f"EventDate ge datetime'{since.isoformat()}' "
            f"and EventDate lt datetime'{(until + dt.timedelta(days=1)).isoformat()}'"
        )
        events: list[dict[str, Any]] = []
        skip = 0
        while True:  # page so a busy window isn't silently truncated at the API's cap
            url = (
                f"{base}/v1/{client}/events?$filter={quote(filt)}"
                f"&$orderby={quote('EventId')}&$top={_LEGISTAR_PAGE}&$skip={skip}"
            )
            body, ctype, status = http_get(url)
            if status != 200:
                raise RuntimeError(f"Legistar API status {status}: {ctype[:80]}")
            page = json.loads(body)
            if not isinstance(page, list):
                raise RuntimeError("unexpected Legistar API response (not a list)")
            events.extend(page)
            if len(page) < _LEGISTAR_PAGE:
                break
            skip += _LEGISTAR_PAGE
            if skip >= _LEGISTAR_MAX_SKIP:
                sys.stderr.write(
                    f"legistar: stopped at {_LEGISTAR_MAX_SKIP} events for {client}; "
                    "window may be truncated\n"
                )
                break
        return self.parse_events(events, cfg, since, until)


class OpenStatesAPI(Adapter):
    """Open States API v3 — state-legislature bills (e.g. NCGA). Key-gated: reads
    OPENSTATES_API_KEY from the environment (free key from openstates.org; NEVER bundle
    it). Requires a `query` (the model's expanded topic) — the bill corpus is too large to
    fetch wholesale. The bill TEXT (a version PDF) is the primary doc the verify chain
    confirms against, so an off-topic search hit (e.g. HB 755) is caught at verify."""

    platform = "openstates"
    API_BASE = "https://v3.openstates.org"
    _PER_PAGE = 20  # API maximum
    _MAX_PAGE = 10  # safety: <= 200 bills per harvest

    def parse_bills(
        self, bills: list[dict[str, Any]], cfg: dict[str, Any], since: dt.date, until: dt.date
    ) -> list[Record]:
        recs: list[Record] = []
        for b in bills:
            try:
                d = dt.date.fromisoformat(str(b.get("latest_action_date") or "")[:10])
            except ValueError:
                continue
            if not (since <= d <= until):
                continue
            ident = b.get("identifier", "")
            doc = ""
            for v in b.get("versions") or []:
                for ln in v.get("links") or []:
                    if ln.get("url"):
                        doc = ln["url"]
                        break
                if doc:
                    break
            if not doc:
                srcs = b.get("sources") or []
                doc = (srcs[0].get("url") if srcs else "") or b.get("openstates_url", "")
            rid = b.get("id") or ident
            recs.append(
                Record(
                    source_platform=self.platform,
                    jurisdiction=cfg["jurisdiction"],
                    body=cfg.get("body", "General Assembly"),
                    level="state",
                    meeting_date=d.isoformat(),
                    record_type="bill",
                    title=f"{ident}: {b.get('title', '')}".strip(": ").strip(),
                    url=b.get("openstates_url", ""),
                    doc_url=doc,
                    raw_id=f"bill:{rid}",
                    source_tier="primary",
                )
            )
        return recs

    def harvest(
        self, cfg: dict[str, Any], since: dt.date, until: dt.date, query: str | None = None
    ) -> list[Record]:
        key = os.environ.get("OPENSTATES_API_KEY")
        if not key:
            raise RuntimeError(
                "OPENSTATES_API_KEY not set (free key from openstates.org; never bundle it)"
            )
        if not query:
            raise ValueError(
                "openstates harvest needs a query (the topic); the bill corpus "
                "is too large to fetch wholesale"
            )
        juris = cfg.get("jurisdiction_query") or cfg.get("jurisdiction", "")
        base = cfg.get("api_base") or self.API_BASE
        bills: list[dict[str, Any]] = []
        page = 1
        while page <= self._MAX_PAGE:
            qs = urlencode(
                {
                    "jurisdiction": juris,
                    "q": query,
                    "sort": "latest_action_desc",
                    "per_page": self._PER_PAGE,
                    "page": page,
                }
            )
            url = f"{base}/bills?{qs}&include=versions&include=sources"
            body, ctype, status = http_get(url, headers={"X-API-KEY": key})
            if status != 200:
                raise RuntimeError(f"Open States API status {status}: {ctype[:80]}")
            payload = json.loads(body)
            if not isinstance(payload, dict):
                raise RuntimeError("unexpected Open States response (not an object)")
            bills.extend(payload.get("results") or [])
            maxp = (payload.get("pagination") or {}).get("max_page", page)
            if page >= maxp:
                break
            page += 1
        return self.parse_bills(bills, cfg, since, until)


class CuratedDocs(Adapter):
    """Standing curated documents — for sources with no per-meeting feed (e.g. NC Commerce
    JDIG / incentive program + report pages). cfg['doc_urls'] is a list of {url, title?,
    record_type?} (bare url strings also accepted). Emits one Record per doc (source_tier
    primary); meeting_date is unknown — the model checks dates WITHIN the fetched document.
    NOT date-windowed at harvest, so it's a lead-surface: confirm specific items in the doc."""

    platform = "curated"

    def harvest(
        self, cfg: dict[str, Any], since: dt.date, until: dt.date, query: str | None = None
    ) -> list[Record]:
        recs: list[Record] = []
        for d in cfg.get("doc_urls", []):
            url = d.get("url") if isinstance(d, dict) else d
            if not isinstance(url, str) or not url:
                continue
            extra = d if isinstance(d, dict) else {}
            recs.append(
                Record(
                    source_platform=self.platform,
                    jurisdiction=cfg["jurisdiction"],
                    body=cfg.get("body", ""),
                    level=cfg.get("level", "state"),
                    meeting_date="",  # standing doc; model reads dates from within
                    record_type=extra.get("record_type") or "report",
                    title=extra.get("title") or f"{cfg.get('body', '')} — {url.rsplit('/', 1)[-1]}",
                    url=cfg.get("canonical_url") or url,
                    doc_url=url,
                    raw_id=f"curated:{url}",
                    source_tier="primary",
                )
            )
        return recs


class BoardDocsAdapter(Adapter):
    """Diligent BoardDocs (go.boarddocs.com). Undocumented SPA: the portal root and every
    deep link 403 to anonymous GET, but the internal JSON-RPC endpoints answer a POST. cfg
    needs `client` (the site slug under the two-letter state, e.g. 'raleigh' for
    nc/raleigh) and `committee_id` (the BoardDocs committee/board id — a per-site uppercase
    token obtained by inspecting the POST when the meetings tab is selected; there is no
    public discovery endpoint, so it is config, not derived).

    LEAD-SURFACE, by design: the agenda body is itself POST-only HTML (BD-GetAgenda), not a
    plain GET, so the verify chain — which GETs doc_url via fetch_and_extract — cannot
    span-confirm it. doc_url is therefore the GET-stable public citation (goto?open&id=),
    and items land as LEADS, not span-verified primaries. (The only GET-fetchable BoardDocs
    artifacts are the per-file attachment PDFs under /files/<id>/$file/, but those are only
    discoverable by parsing the POST agenda HTML — out of scope for the list harvest.)"""

    platform = "boarddocs"
    HOST = "https://go.boarddocs.com"
    _STATE = "nc"  # this map is NC-only; the slug lives under /<state>/<client>/

    def _base(self, cfg: dict[str, Any]) -> str:
        client = cfg.get("client")
        if not client:
            raise ValueError("boarddocs body needs a 'client' (site slug) in the source map")
        state = cfg.get("state") or self._STATE
        return f"{self.HOST}/{state}/{client}/Board.nsf"

    def parse_meetings(
        self,
        meetings: list[dict[str, Any]],
        cfg: dict[str, Any],
        since: dt.date,
        until: dt.date,
    ) -> list[Record]:
        """Window is enforced HERE (since <= meeting_date <= until), mirroring the other
        adapters. BoardDocs meeting fields: `numberdate` (YYYYMMDD string), `unique` (the
        meeting id used for the deep link + agenda fetch), `unid` (Notes UNID), `name`."""
        base = self._base(cfg)
        recs: list[Record] = []
        seen: set[str] = set()
        for mtg in meetings:
            if not isinstance(mtg, dict):
                continue  # blank slots appear in the feed
            nd = str(mtg.get("numberdate") or "")
            try:
                d = dt.datetime.strptime(nd, "%Y%m%d").date()
            except ValueError:
                continue
            if not (since <= d <= until):
                continue
            unique = mtg.get("unique")
            if not unique:
                # need the meeting `unique` id for a valid goto link; the Notes `unid`
                # isn't accepted there, so skip rather than emit a broken citation.
                continue
            if unique in seen:
                continue
            seen.add(unique)
            name = mtg.get("name") or cfg.get("body", "")
            recs.append(
                Record(
                    source_platform=self.platform,
                    jurisdiction=cfg["jurisdiction"],
                    body=name,
                    level=cfg.get("level", "municipal"),
                    meeting_date=d.isoformat(),
                    record_type="agenda",
                    title=f"{name} — agenda {d.isoformat()}",
                    # citation + doc both point at the GET-stable deep link; the agenda body
                    # itself is POST-only, so this stays a LEAD (see class docstring).
                    url=f"{base}/goto?open&id={unique}",
                    doc_url=f"{base}/goto?open&id={unique}",
                    raw_id=f"boarddocs:{unique}",
                    source_tier="primary",
                    verify_status="lead",
                    notes="BoardDocs: agenda body is POST-only (SPA); deep link is the "
                    "fetchable citation. Lead, not span-verifiable via GET.",
                )
            )
        return recs

    def harvest(
        self, cfg: dict[str, Any], since: dt.date, until: dt.date, query: str | None = None
    ) -> list[Record]:
        base = self._base(cfg)
        committee = cfg.get("committee_id")
        if not committee:
            # No public committee-discovery endpoint exists; without the id BD-GetMeetingsList
            # returns nothing useful. Fail loudly (surfaces as a coverage 'error') rather
            # than silently return [] or guess an id.
            raise ValueError(
                "boarddocs body needs a 'committee_id' in the source map (per-site BoardDocs "
                "committee token; obtain by inspecting the meetings-tab POST — no public "
                "discovery endpoint)"
            )
        body, ctype, status = http_post(
            f"{base}/BD-GetMeetingsList?open",
            data=urlencode({"current_committee_id": committee}),
        )
        if status != 200:
            raise RuntimeError(f"BoardDocs BD-GetMeetingsList status {status}: {ctype[:80]}")
        meetings = json.loads(body)
        if not isinstance(meetings, list):
            raise RuntimeError("unexpected BoardDocs response (not a list)")
        return self.parse_meetings(meetings, cfg, since, until)


ADAPTERS: dict[str, type[Adapter]] = {
    CivicPlusAgendaCenter.platform: CivicPlusAgendaCenter,
    LegistarAPI.platform: LegistarAPI,
    OpenStatesAPI.platform: OpenStatesAPI,
    CuratedDocs.platform: CuratedDocs,
    BoardDocsAdapter.platform: BoardDocsAdapter,
}


def get_adapter(platform: str) -> Adapter:
    cls = ADAPTERS.get(platform)
    if cls is None:
        raise KeyError(f"no adapter for platform {platform!r}; have {sorted(ADAPTERS)}")
    return cls()
