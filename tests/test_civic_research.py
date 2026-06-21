"""Hermetic tests for the civic-research bundle.

No network: the extractor is exercised with a synthetic PDF, adapters with recorded
HTML, and the verify gate with a monkeypatched fetch. The real Orange County document
is the e2e verification step, not a committed fixture (2.85 MB binary, and .pdf is not
an allowed bundle resource).

Run with the project venv (pypdfium2): .venv/bin/python -m pytest tests/
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

BUNDLE = Path(__file__).resolve().parent.parent
SCRIPTS = BUNDLE / "scripts"
REFS = BUNDLE / "references"
sys.path.insert(0, str(SCRIPTS))

import pipeline  # noqa: E402, I001
import sources  # noqa: E402
import map as civic_map  # noqa: E402  (sibling script; aliased so it doesn't shadow builtin map)


# --------------------------------------------------------------------- synthetic PDF


def build_pdf(lines: list[str]) -> bytes:
    """A minimal valid one-page PDF showing each line via its own Tj (so extraction
    yields line breaks — exercises whitespace normalization)."""
    ops = "BT /F1 12 Tf 72 720 Td " + " ".join(f"({ln}) Tj 0 -16 Td" for ln in lines) + " ET"
    objs = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        "/Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    body = "%PDF-1.4\n"
    offsets = []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(body))
        body += f"{i} 0 obj\n{o}\nendobj\n"
    xref_pos = len(body)
    n = len(objs) + 1
    xref = f"xref\n0 {n}\n0000000000 65535 f \n" + "".join(
        f"{off:010d} 00000 n \n" for off in offsets
    )
    trailer = f"trailer\n<< /Size {n} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
    return (body + xref + trailer).encode("latin-1")


# golden-shaped motion, deliberately wrapped across two lines
MOTION = [
    "A motion was made by Vice-Chair Fowler, seconded by",
    "Commissioner Carter, to approve the Ordinance to Apply a One-Year",
    "Moratorium on Data Centers as a Land Use in Orange County. VOTE: UNANIMOUS",
]
MOTION_SPAN = (
    "A motion was made by Vice-Chair Fowler, seconded by Commissioner Carter, "
    "to approve the Ordinance to Apply a One-Year Moratorium on Data Centers "
    "as a Land Use in Orange County. VOTE: UNANIMOUS"
)


def test_pdf_extract_and_span_confirm_normalizes_wrap():
    pages = sources.extract_pdf_pages(build_pdf(MOTION))
    assert pages and "Fowler" in pages[0]
    found, page = sources.span_confirm(MOTION_SPAN, pages)
    assert found is True and page == 1  # line-wrapped span still matches


def test_span_confirm_rejects_absent_text():
    pages = sources.extract_pdf_pages(build_pdf(MOTION))
    found, page = sources.span_confirm(
        "the Board voted unanimously to deny the rezoning application in full", pages
    )
    assert found is False and page is None


def test_span_confirm_rejects_short_needle():
    # bug-4: a too-short/common excerpt must not certify, even when present verbatim
    pages = sources.extract_pdf_pages(build_pdf(["the motion was approved by the board today"]))
    found, page = sources.span_confirm("approved", pages)
    assert found is False and page is None


def test_span_confirm_folds_ligatures_and_dashes():
    # bug-5: an ASCII excerpt matches pypdfium2's ligature/dash output (compared via fold)
    page = "the planning office certified a one–year moratorium on data center uses today"
    needle = "the planning oﬃce certiﬁed a one-year moratorium on data center uses today"
    found, p = sources.span_confirm(needle, [page])
    assert found is True and p == 1


def test_extract_empty_on_garbage():
    assert sources.extract_pdf_pages(b"not a pdf") == []


def test_normalize_ws():
    assert sources.normalize_ws("a\n  b\t c ") == "a b c"


def test_extract_pdf_pages_from_path(tmp_path):
    # large-doc fix: pypdfium2 extracts from a file PATH (memory-safe), not only bytes
    p = tmp_path / "doc.pdf"
    p.write_bytes(build_pdf(MOTION))
    pages = sources.extract_pdf_pages(str(p))
    assert pages and "Fowler" in pages[0]


def test_stream_to_temp_rejects_unsafe_url():
    # the higher-ceiling streaming doc fetch still enforces the scheme/SSRF guard
    path, ctype, status, sha = sources._stream_to_temp("file:///etc/hostname")
    assert path is None and status == 0 and "scheme" in ctype and sha == ""


# ------------------------------------------------------------------- CivicPlus adapter

OC_CFG = {
    "jurisdiction": "Orange County, North Carolina",
    "body": "Board of County Commissioners",
    "level": "county",
    "base_url": "https://www.orangecountync.gov",
    "canonical_url": "https://www.orangecountync.gov/AgendaCenter/Board-of-County-Commissioners-28",
}
OC_HTML = """
<a href="/AgendaCenter/ViewFile/Minutes/_04212026-2586">Minutes</a>
<a href="/AgendaCenter/ViewFile/Agenda/_04212026-2586">Agenda</a>
<a href="/AgendaCenter/ViewFile/Agenda/_01162026-2488">Old Agenda</a>
"""


def test_civicplus_parse_window_and_doc_url():
    recs = sources.CivicPlusAgendaCenter().parse_listing(
        OC_HTML, OC_CFG, dt.date(2026, 4, 1), dt.date(2026, 4, 30)
    )
    by_id = {r.raw_id: r for r in recs}
    assert set(by_id) == {"Minutes:2586", "Agenda:2586"}  # Jan link out of window
    m = by_id["Minutes:2586"]
    assert m.record_type == "minutes"
    assert m.meeting_date == "2026-04-21"
    assert m.source_tier == "primary"
    assert (
        m.doc_url == "https://www.orangecountync.gov/AgendaCenter/ViewFile/Minutes/_04212026-2586"
    )


# ------------------------------------------------------------------- Legistar adapter

LEGISTAR_EVENTS = [
    {
        "EventId": 1909,
        "EventBodyName": "City Council",
        "EventDate": "2026-05-18T00:00:00",
        "EventAgendaFile": "https://legistar1.granicus.com/charlotte/x/agenda.pdf",
        "EventMinutesFile": "https://legistar1.granicus.com/charlotte/x/minutes.pdf",
        "EventInSiteURL": "https://charlottenc.legistar.com/MeetingDetail.aspx?LEGID=1909",
    },
    {
        "EventId": 2000,
        "EventBodyName": "Zoning Committee",
        "EventDate": "2026-05-20T00:00:00",
        "EventAgendaFile": "https://legistar1.granicus.com/charlotte/x/zoning.pdf",
        "EventMinutesFile": None,
        "EventInSiteURL": "https://charlottenc.legistar.com/MeetingDetail.aspx?LEGID=2000",
    },
]
LEG_CFG = {
    "jurisdiction": "City of Charlotte, North Carolina",
    "body": "City Council + committees (Legistar)",
    "level": "municipal",
    "client": "charlottenc",
    "canonical_url": "https://charlottenc.legistar.com/Calendar.aspx",
}


def test_legistar_parse_events():
    recs = sources.LegistarAPI().parse_events(
        LEGISTAR_EVENTS, LEG_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31)
    )
    by_id = {r.raw_id: r for r in recs}
    # 1909 has both minutes + agenda; 2000 (no minutes) yields agenda only
    assert set(by_id) == {"minutes:1909", "agenda:1909", "agenda:2000"}
    m = by_id["minutes:1909"]
    assert m.record_type == "minutes" and m.meeting_date == "2026-05-18"
    assert m.source_tier == "primary" and m.body == "City Council"
    assert m.doc_url.endswith("minutes.pdf")
    assert by_id["agenda:2000"].body == "Zoning Committee"  # per-event body, not cfg default


def test_legistar_harvest_builds_filter(monkeypatch):
    captured = {}

    def fake_get(url):
        captured["url"] = url
        return json.dumps(LEGISTAR_EVENTS).encode(), "application/json", 200

    monkeypatch.setattr(sources, "http_get", fake_get)
    recs = sources.LegistarAPI().harvest(LEG_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31))
    assert len(recs) == 3
    assert "/v1/charlottenc/events" in captured["url"]
    assert "EventDate%20ge%20datetime" in captured["url"]
    assert "$top=1000" in captured["url"]  # paginated


def test_legistar_harvest_raises_on_api_error(monkeypatch):
    monkeypatch.setattr(
        sources, "http_get", lambda url: (b'{"Message":"err"}', "application/json", 500)
    )
    with pytest.raises(RuntimeError):
        sources.LegistarAPI().harvest(LEG_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31))


def test_legistar_harvest_raises_on_non_list(monkeypatch):
    # q-1: a 200 with a non-list body (a Legistar error object) must raise, not pass silently
    monkeypatch.setattr(
        sources, "http_get", lambda url: (b'{"Message":"nope"}', "application/json", 200)
    )
    with pytest.raises(RuntimeError):
        sources.LegistarAPI().harvest(LEG_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31))


def test_legistar_harvest_paginates(monkeypatch):
    # bug-2: accumulate across pages so a busy window isn't truncated at the API cap
    monkeypatch.setattr(sources, "_LEGISTAR_PAGE", 2)
    pages = [
        [LEGISTAR_EVENTS[0], LEGISTAR_EVENTS[1]],  # full page (== _LEGISTAR_PAGE) → fetch again
        [
            {
                "EventId": 3000,
                "EventBodyName": "Council",
                "EventDate": "2026-05-22T00:00:00",
                "EventAgendaFile": "https://legistar1.granicus.com/charlotte/x/c.pdf",
                "EventMinutesFile": None,
                "EventInSiteURL": "https://charlottenc.legistar.com/x",
            }
        ],
    ]
    calls = {"n": 0}

    def fake_get(url):
        page = pages[calls["n"]]
        calls["n"] += 1
        return json.dumps(page).encode(), "application/json", 200

    monkeypatch.setattr(sources, "http_get", fake_get)
    recs = sources.LegistarAPI().harvest(LEG_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31))
    assert calls["n"] == 2  # paged twice (page 1 full, page 2 short)
    assert "agenda:3000" in {r.raw_id for r in recs}  # 2nd-page event not dropped


def test_legistar_window_excludes_out_of_range():
    # bug-3: parse_events filters client-side, mirroring CivicPlus
    events = [
        *LEGISTAR_EVENTS,
        {
            "EventId": 99,
            "EventBodyName": "Old",
            "EventDate": "2026-01-01T00:00:00",
            "EventAgendaFile": "https://legistar1.granicus.com/charlotte/x/old.pdf",
            "EventMinutesFile": None,
            "EventInSiteURL": "https://x",
        },
    ]
    recs = sources.LegistarAPI().parse_events(
        events, LEG_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31)
    )
    assert "agenda:99" not in {r.raw_id for r in recs}  # Jan event excluded


def test_legistar_null_eventid_no_collision():
    # bug-1/q-2: a missing EventId must not collapse distinct docs into "agenda:None"
    events = [
        {
            "EventId": None,
            "EventBodyName": "B",
            "EventDate": "2026-05-10T00:00:00",
            "EventAgendaFile": "https://legistar1.granicus.com/x/a1.pdf",
            "EventMinutesFile": None,
            "EventInSiteURL": "https://x/1",
        },
        {
            "EventId": None,
            "EventBodyName": "B",
            "EventDate": "2026-05-11T00:00:00",
            "EventAgendaFile": "https://legistar1.granicus.com/x/a2.pdf",
            "EventMinutesFile": None,
            "EventInSiteURL": "https://x/2",
        },
    ]
    recs = sources.LegistarAPI().parse_events(
        events, LEG_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31)
    )
    ids = {r.raw_id for r in recs}
    assert len(recs) == 2 and len(ids) == 2  # distinct ids (fall back to doc url), no collapse


# ------------------------------------------------------------------- Open States adapter

OPENSTATES_PAYLOAD = {
    "results": [
        {
            "id": "ocd-bill/abc",
            "identifier": "H 755",
            "title": "Data Center Sales Tax Modernization",
            "latest_action_date": "2026-05-15",
            "openstates_url": "https://openstates.org/nc/bills/2025/HB755/",
            "sources": [{"url": "https://www.ncleg.gov/BillLookUp/2025/H755"}],
            "versions": [
                {
                    "links": [
                        {"url": "https://www.ncleg.gov/Sessions/2025/Bills/House/PDF/H755v1.pdf"}
                    ]
                }
            ],
        },
        {
            "id": "ocd-bill/def",
            "identifier": "S 100",
            "title": "Old Bill",
            "latest_action_date": "2026-01-02",  # out of window
            "openstates_url": "https://openstates.org/nc/bills/2025/SB100/",
            "sources": [],
            "versions": [],
        },
    ],
    "pagination": {"page": 1, "max_page": 1},
}
OS_CFG = {
    "jurisdiction": "North Carolina (state)",
    "jurisdiction_query": "North Carolina",
    "body": "General Assembly",
}


def test_openstates_parse_bills():
    recs = sources.OpenStatesAPI().parse_bills(
        OPENSTATES_PAYLOAD["results"], OS_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31)
    )
    assert len(recs) == 1  # S 100 (Jan) out of window
    r = recs[0]
    assert r.record_type == "bill" and r.level == "state"
    assert r.title.startswith("H 755:")
    assert r.doc_url.endswith("H755v1.pdf")  # primary = the bill TEXT pdf, not the openstates page
    assert r.source_tier == "primary" and r.raw_id == "bill:ocd-bill/abc"


def test_openstates_harvest_requires_key(monkeypatch):
    monkeypatch.delenv("OPENSTATES_API_KEY", raising=False)
    with pytest.raises(RuntimeError):
        sources.OpenStatesAPI().harvest(
            OS_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31), "data center"
        )


def test_openstates_harvest_requires_query(monkeypatch):
    monkeypatch.setenv("OPENSTATES_API_KEY", "k")
    with pytest.raises(ValueError):
        sources.OpenStatesAPI().harvest(OS_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31), None)


def test_openstates_harvest_sends_key_in_header_not_url(monkeypatch):
    monkeypatch.setenv("OPENSTATES_API_KEY", "secret-key")
    captured = {}

    def fake_get(url, headers=None):
        captured["url"] = url
        captured["headers"] = headers
        return json.dumps(OPENSTATES_PAYLOAD).encode(), "application/json", 200

    monkeypatch.setattr(sources, "http_get", fake_get)
    recs = sources.OpenStatesAPI().harvest(
        OS_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31), "data center"
    )
    assert len(recs) == 1
    assert captured["headers"]["X-API-KEY"] == "secret-key"
    assert "jurisdiction=North+Carolina" in captured["url"]
    assert "secret-key" not in captured["url"]  # key never in the URL


# ------------------------------------------------------------------- Curated-docs adapter


def test_curated_docs_emits_records():
    cfg = {
        "jurisdiction": "North Carolina (state)",
        "body": "EIC (JDIG)",
        "level": "state",
        "canonical_url": "https://www.commerce.nc.gov/x",
        "doc_urls": [
            {
                "url": "https://www.commerce.nc.gov/a",
                "title": "Program",
                "record_type": "program_page",
            },
            "https://www.commerce.nc.gov/b",  # bare-string form also accepted
        ],
    }
    recs = sources.CuratedDocs().harvest(cfg, dt.date(2026, 1, 1), dt.date(2026, 12, 31))
    assert len(recs) == 2
    assert recs[0].title == "Program" and recs[0].record_type == "program_page"
    assert recs[0].source_tier == "primary" and recs[0].doc_url == "https://www.commerce.nc.gov/a"
    assert recs[1].doc_url == "https://www.commerce.nc.gov/b"
    assert all(r.raw_id.startswith("curated:") for r in recs)
    assert all(r.meeting_date == "" for r in recs)  # standing docs, not date-windowed


def test_curated_docs_empty_without_doc_urls():
    assert (
        sources.CuratedDocs().harvest(
            {"jurisdiction": "X"}, dt.date(2026, 1, 1), dt.date(2026, 2, 1)
        )
        == []
    )


# ------------------------------------------------------------------- BoardDocs adapter

# Recorded BD-GetMeetingsList?open JSON shape (fields confirmed against the public
# BoardDocs scraper corpus: numberdate=YYYYMMDD, unique=meeting id, unid=Notes UNID, name).
BOARDDOCS_MEETINGS = [
    {
        "unique": "D9ABCD123456",
        "unid": "0123456789ABCDEF0123456789ABCDEF",
        "numberdate": "20260518",
        "name": "City Council - Regular Meeting",
    },
    {
        "unique": "D9EFGH789012",
        "unid": "FEDCBA9876543210FEDCBA9876543210",
        "numberdate": "20260601",
        "name": "City Council - Work Session",
    },
    {
        "unique": "D9OLD0000000",
        "numberdate": "20260101",  # out of window
        "name": "City Council - Old Meeting",
    },
    {},  # blank slot — the live feed emits these
]
BD_CFG = {
    "jurisdiction": "City of Raleigh, North Carolina",
    "body": "City Council",
    "level": "municipal",
    "client": "raleigh",
    "state": "nc",
    "committee_id": "AA6H9Z477333",
    "canonical_url": "https://go.boarddocs.com/nc/raleigh/Board.nsf/Public",
}


def test_boarddocs_parse_meetings_window_and_lead():
    recs = sources.BoardDocsAdapter().parse_meetings(
        BOARDDOCS_MEETINGS, BD_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31)
    )
    by_id = {r.raw_id: r for r in recs}
    # only the May meeting is in window; June + Jan + the blank slot are excluded
    assert set(by_id) == {"boarddocs:D9ABCD123456"}
    r = by_id["boarddocs:D9ABCD123456"]
    assert r.meeting_date == "2026-05-18"
    assert r.record_type == "agenda" and r.source_tier == "primary"
    assert r.body == "City Council - Regular Meeting"  # per-meeting name, not cfg default
    # doc_url is the GET-stable deep link; agenda body is POST-only so it lands as a lead
    assert r.doc_url == "https://go.boarddocs.com/nc/raleigh/Board.nsf/goto?open&id=D9ABCD123456"
    assert r.url == r.doc_url
    assert r.verify_status == "lead"
    assert "POST-only" in r.notes


def test_boarddocs_harvest_posts_committee_id(monkeypatch):
    captured = {}

    def fake_post(url, data, headers=None):
        captured["url"] = url
        captured["data"] = data
        return json.dumps(BOARDDOCS_MEETINGS).encode(), "application/json", 200

    monkeypatch.setattr(sources, "http_post", fake_post)
    recs = sources.BoardDocsAdapter().harvest(BD_CFG, dt.date(2026, 5, 1), dt.date(2026, 6, 30))
    assert {r.raw_id for r in recs} == {"boarddocs:D9ABCD123456", "boarddocs:D9EFGH789012"}
    assert (
        captured["url"] == "https://go.boarddocs.com/nc/raleigh/Board.nsf/BD-GetMeetingsList?open"
    )
    assert captured["data"] == "current_committee_id=AA6H9Z477333"  # form-encoded POST body


def test_boarddocs_harvest_requires_committee_id():
    cfg = {**BD_CFG}
    cfg.pop("committee_id")
    # no public discovery endpoint => fail loudly (surfaces as coverage status=error)
    with pytest.raises(ValueError):
        sources.BoardDocsAdapter().harvest(cfg, dt.date(2026, 5, 1), dt.date(2026, 5, 31))


def test_boarddocs_harvest_requires_client():
    cfg = {k: v for k, v in BD_CFG.items() if k != "client"}
    with pytest.raises(ValueError):
        sources.BoardDocsAdapter().harvest(cfg, dt.date(2026, 5, 1), dt.date(2026, 5, 31))


def test_boarddocs_harvest_raises_on_api_error(monkeypatch):
    monkeypatch.setattr(
        sources, "http_post", lambda url, data, headers=None: (b"403 Forbidden", "text/html", 403)
    )
    with pytest.raises(RuntimeError):
        sources.BoardDocsAdapter().harvest(BD_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31))


def test_boarddocs_harvest_raises_on_non_list(monkeypatch):
    # a 200 carrying an error object (not a list) must raise, not pass silently
    monkeypatch.setattr(
        sources,
        "http_post",
        lambda url, data, headers=None: (b'{"error":"nope"}', "application/json", 200),
    )
    with pytest.raises(RuntimeError):
        sources.BoardDocsAdapter().harvest(BD_CFG, dt.date(2026, 5, 1), dt.date(2026, 5, 31))


def test_http_post_rejects_internal_hosts():
    # the POST seam reuses the same SSRF/scheme guards as http_get
    body, ctype, status = sources.http_post("http://169.254.169.254/x", "a=b")
    assert body == b"" and status == 0 and "address" in ctype
    body, ctype, status = sources.http_post("file:///etc/hostname", "a=b")
    assert body == b"" and status == 0 and "scheme" in ctype


# ------------------------------------------------------------------- Laserfiche adapter

# Recorded GetFolderListing2 JSON shapes (confirmed live against Person County): the root
# folder lists YEAR subfolders (type=0, isEdoc=false); a year folder lists documents
# (isEdoc=true, name = 'MM-DD-YYYY ...'). type for a doc is -2 live, but isEdoc is the
# discriminator the adapter keys on.
LF_ROOT_LISTING = {
    "data": {
        "results": [
            {"name": "2025", "entryId": 39000, "type": 0, "isEdoc": False, "extension": ""},
            {"name": "2026", "entryId": 40623, "type": 0, "isEdoc": False, "extension": ""},
            {"name": "2027", "entryId": 41000, "type": 0, "isEdoc": False, "extension": ""},
            # a stray non-year folder + a stray loose doc at the root are ignored
            {"name": "Reference", "entryId": 999, "type": 0, "isEdoc": False, "extension": ""},
            {"name": "readme.txt", "entryId": 998, "type": -2, "isEdoc": True, "extension": "txt"},
        ],
        "totalEntries": 5,
        "failed": False,
    }
}
LF_YEAR_2026 = {
    "data": {
        "results": [
            {
                "name": "01-20-2026 Agenda Packet BOC",
                "entryId": 40750,
                "type": -2,
                "isEdoc": True,
                "extension": "pdf",
            },
            {
                "name": "01-20-2026 Meeting Minutes BOC",
                "entryId": 40824,
                "type": -2,
                "isEdoc": True,
                "extension": "pdf",
            },
            {
                "name": "02-17-2026 Agenda BOC",
                "entryId": 40814,
                "type": -2,
                "isEdoc": True,
                "extension": "pdf",
            },
            {
                "name": "12-15-2026 Meeting Minutes BOC",  # in the year, past the window
                "entryId": 40999,
                "type": -2,
                "isEdoc": True,
                "extension": "pdf",
            },
        ],
        "totalEntries": 4,
        "failed": False,
    }
}
LF_CFG = {
    "jurisdiction": "Person County, North Carolina",
    "body": "Board of Commissioners",
    "level": "county",
    "base_url": "https://laserfiche.personcountync.gov",
    "repo": "PersonCounty",
    "dbid": 0,
    "folder_id": 38335,
}


class _FakeLFSession:
    """Stands in for GuardedSession: a 200 session prime + GetFolderListing2 payloads keyed
    by the folderId in the POST body (no network)."""

    def __init__(self, by_folder):
        self.by_folder = by_folder
        self.primed = False
        self.posted = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def get(self, url, headers=None):
        self.primed = True
        return b"<html>ok</html>", "text/html", 200

    def post_json(self, url, payload):
        self.posted.append(payload)
        listing = self.by_folder.get(
            payload["folderId"], {"data": {"results": [], "failed": False}}
        )
        return json.dumps(listing).encode(), "application/json; charset=utf-8", 200


def _patch_lf_session(monkeypatch, by_folder):
    holder = {}

    def factory():
        holder["sess"] = _FakeLFSession(by_folder)
        return holder["sess"]

    monkeypatch.setattr(sources, "GuardedSession", factory)
    return holder


def test_laserfiche_parse_listing_window_and_record_type():
    recs = sources.LaserficheWebLink().parse_listing(
        LF_YEAR_2026, LF_CFG, dt.date(2026, 1, 1), dt.date(2026, 2, 28)
    )
    by_id = {r.raw_id: r for r in recs}
    # the Dec doc is in the folder's year but past the until date -> filtered on parsed date
    assert set(by_id) == {"laserfiche:40750", "laserfiche:40824", "laserfiche:40814"}
    packet = by_id["laserfiche:40750"]
    assert packet.record_type == "agenda_packet"  # "Packet" keyword
    assert packet.meeting_date == "2026-01-20"  # MM-DD-YYYY name prefix
    assert packet.source_tier == "primary"
    assert by_id["laserfiche:40824"].record_type == "minutes"
    assert by_id["laserfiche:40814"].record_type == "agenda"  # no Packet/Minutes keyword


def test_laserfiche_doc_url_is_cookieless_pdf_endpoint():
    # doc_url is the GET-fetchable ElectronicFile PDF (no cookie) so verify can span-confirm;
    # url is the human DocView landing page. Both carry id/dbid/repo.
    recs = sources.LaserficheWebLink().parse_listing(
        LF_YEAR_2026, LF_CFG, dt.date(2026, 1, 1), dt.date(2026, 1, 31)
    )
    r = next(x for x in recs if x.raw_id == "laserfiche:40824")
    assert r.doc_url == (
        "https://laserfiche.personcountync.gov/WebLink/ElectronicFile.aspx"
        "?docid=40824&dbid=0&repo=PersonCounty"
    )
    assert r.url == (
        "https://laserfiche.personcountync.gov/WebLink/DocView.aspx"
        "?id=40824&dbid=0&repo=PersonCounty"
    )


def test_laserfiche_year_folders_filters_to_window():
    # only year subfolders whose year overlaps [since.year, until.year] are recursed into
    yf = sources.LaserficheWebLink().year_folders(
        LF_ROOT_LISTING, dt.date(2026, 3, 1), dt.date(2026, 9, 30)
    )
    assert yf == [(2026, 40623)]  # 2025 + 2027 out of range; non-year folder + loose doc ignored


def test_laserfiche_harvest_primes_recurses_in_window_years(monkeypatch):
    holder = _patch_lf_session(monkeypatch, {38335: LF_ROOT_LISTING, 40623: LF_YEAR_2026})
    recs = sources.LaserficheWebLink().harvest(LF_CFG, dt.date(2026, 1, 1), dt.date(2026, 2, 28))
    sess = holder["sess"]
    assert sess.primed is True  # session cookie primed before the listing POSTs
    listed = [p["folderId"] for p in sess.posted]
    # root listed once, then ONLY the in-window 2026 year folder (not 2025/2027)
    assert listed == [38335, 40623]
    assert {r.raw_id for r in recs} == {
        "laserfiche:40750",
        "laserfiche:40824",
        "laserfiche:40814",
    }
    assert all(r.source_platform == "laserfiche" and r.source_tier == "primary" for r in recs)


def test_laserfiche_harvest_paginates_a_folder(monkeypatch):
    # a folder whose first page fills to totalEntries spread over two pages must accumulate
    monkeypatch.setattr(sources, "_LF_PAGE", 1)
    page_doc = lambda eid, name: {  # noqa: E731 - tiny test row builder
        "name": name,
        "entryId": eid,
        "type": -2,
        "isEdoc": True,
        "extension": "pdf",
    }
    two_doc_year = {
        "data": {
            "results": [
                page_doc(50001, "03-10-2026 Meeting Minutes BOC"),
                page_doc(50002, "03-24-2026 Agenda Packet BOC"),
            ],
            "totalEntries": 2,
            "failed": False,
        }
    }

    class _PagedSession(_FakeLFSession):
        def post_json(self, url, payload):
            self.posted.append(payload)
            if payload["folderId"] == 38335:
                return json.dumps(LF_ROOT_LISTING).encode(), "application/json", 200
            # year folder: serve one row per page based on the start offset
            rows = two_doc_year["data"]["results"]
            i = payload["start"]
            sliced = rows[i : i + 1]
            body = {"data": {"results": sliced, "totalEntries": 2, "failed": False}}
            return json.dumps(body).encode(), "application/json", 200

    holder = {}
    monkeypatch.setattr(
        sources, "GuardedSession", lambda: holder.setdefault("s", _PagedSession({}))
    )
    recs = sources.LaserficheWebLink().harvest(LF_CFG, dt.date(2026, 3, 1), dt.date(2026, 3, 31))
    assert {r.raw_id for r in recs} == {"laserfiche:50001", "laserfiche:50002"}  # both pages kept


def test_laserfiche_harvest_requires_folder_id():
    cfg = {k: v for k, v in LF_CFG.items() if k != "folder_id"}
    with pytest.raises(ValueError):
        sources.LaserficheWebLink().harvest(cfg, dt.date(2026, 1, 1), dt.date(2026, 2, 28))


def test_laserfiche_harvest_raises_on_listing_error(monkeypatch):
    class _ErrSession(_FakeLFSession):
        def post_json(self, url, payload):
            return b'{"Message":"err"}', "application/json", 500

    monkeypatch.setattr(sources, "GuardedSession", lambda: _ErrSession({}))
    with pytest.raises(RuntimeError):
        sources.LaserficheWebLink().harvest(LF_CFG, dt.date(2026, 1, 1), dt.date(2026, 2, 28))


def test_laserfiche_rows_raises_on_failed_payload():
    # a GetFolderListing2 body with data.failed=true must raise, not silently yield nothing
    with pytest.raises(RuntimeError):
        sources.LaserficheWebLink._rows({"data": {"results": [], "failed": True}})


def test_laserfiche_meeting_date_rejects_bad_date():
    # a name without a valid MM-DD-YYYY prefix yields no date (doc is skipped, not crashed)
    assert sources.LaserficheWebLink._meeting_date("Agenda BOC no date") is None
    assert sources.LaserficheWebLink._meeting_date("13-99-2026 Agenda BOC") is None
    assert sources.LaserficheWebLink._meeting_date("02-02-2026 **CANCELED** BOC") == dt.date(
        2026, 2, 2
    )


# ------------------------------------------------------------------- pipeline stages

PY = sys.executable
PIPE = str(SCRIPTS / "pipeline.py")


def _run(args: list[str], stdin: str = "") -> dict | list:
    p = subprocess.run([PY, PIPE, *args], input=stdin, capture_output=True, text=True, check=True)
    return json.loads(p.stdout)


def test_prescreen_keeps_topic_drops_offtopic(tmp_path):
    recs = [
        {"title": "rezoning", "text": "public hearing on a data center rezoning request"},
        {"title": "budget", "text": "annual library budget discussion"},
    ]
    res = _run(
        ["prescreen", "--taxonomy", str(REFS / "datacenter_taxonomy.json")], json.dumps(recs)
    )
    assert res["near_miss"] == 1
    assert len(res["narrowed"]) == 1
    assert "data center" in res["narrowed"][0]["matched_terms"]


def test_dedup_prefers_verified():
    recs = [
        {"source_platform": "p", "raw_id": "X", "verify_status": "unverified"},
        {"source_platform": "p", "raw_id": "X", "verify_status": "verified"},
        {"source_platform": "p", "raw_id": "Y", "verify_status": "lead"},
    ]
    out = _run(["dedup"], json.dumps(recs))
    assert len(out) == 2
    x = [r for r in out if r["raw_id"] == "X"][0]
    assert x["verify_status"] == "verified"


def test_format_two_tier_and_disclaimer():
    recs = [
        {
            "body": "BOCC",
            "jurisdiction": "Orange County",
            "meeting_date": "2026-04-21",
            "action_type": "approved",
            "verbatim_excerpt": MOTION_SPAN,
            "source_tier": "primary",
            "doc_url": "http://x/min",
            "verify_status": "verified",
            "excerpt_page": 14,
        },
        {
            "body": "NCGA",
            "jurisdiction": "NC",
            "verify_status": "lead",
            "verbatim_excerpt": "bill mentions data centers",
            "source_tier": "secondary",
        },
    ]
    p = subprocess.run(
        [PY, PIPE, "format"], input=json.dumps(recs), capture_output=True, text=True, check=True
    )
    md = p.stdout
    assert "## Verified (1)" in md and "## Leads — unconfirmed (1)" in md
    assert "VERIFIED = the cited primary document says this" in md
    assert "VOTE: UNANIMOUS" in md and "p.14" in md


# ------------------------------------------------------------------- verify gate (monkeypatched fetch)


def _verify(record: dict, fake_result: dict, monkeypatch) -> dict:
    monkeypatch.setattr(sources, "fetch_and_extract", lambda url: fake_result)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(record)))
    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    pipeline.cmd_verify(argparse.Namespace())
    return json.loads(out.getvalue())


def _fake(pages: list[str], ok: bool = True) -> dict:
    return {
        "retrieved_at": "2026-06-20T00:00:00Z",
        "content_sha256": "deadbeef",
        "pages": pages,
        "text": "\n".join(pages),
        "extract_ok": ok,
        "note": "" if ok else "no text layer",
    }


def test_verify_primary_with_span_is_verified(monkeypatch):
    rec = {"doc_url": "http://x", "source_tier": "primary", "verbatim_excerpt": MOTION_SPAN}
    out = _verify(rec, _fake(["preamble page one", "\n".join(MOTION)]), monkeypatch)
    assert out["verify_status"] == "verified"
    assert out["excerpt_page"] == 2  # found on page 2, not the preamble
    assert out["content_sha256"] == "deadbeef"


def test_verify_primary_without_span_fails(monkeypatch):
    rec = {
        "doc_url": "http://x",
        "source_tier": "primary",
        "excerpt_page": 14,  # stale page from a prior pass
        "verbatim_excerpt": "the Board voted to reject the data center moratorium ordinance in full",
    }
    out = _verify(rec, _fake(["entirely unrelated minutes text about a parks budget"]), monkeypatch)
    assert out["verify_status"] == "failed"
    assert out["excerpt_page"] is None  # bug-2: stale page cleared on failure


def test_verify_secondary_is_lead(monkeypatch):
    rec = {"doc_url": "http://x", "source_tier": "secondary", "verbatim_excerpt": MOTION_SPAN}
    out = _verify(rec, _fake(["\n".join(MOTION)]), monkeypatch)
    assert out["verify_status"] == "lead"


def test_verify_scanned_pdf_is_lead(monkeypatch):
    rec = {"doc_url": "http://x", "source_tier": "primary", "verbatim_excerpt": MOTION_SPAN}
    out = _verify(rec, _fake([], ok=False), monkeypatch)
    assert out["verify_status"] == "lead"


# ------------------------------------------------------------------- data files + map


def test_reference_json_valid_and_orange_built():
    tax = json.loads((REFS / "datacenter_taxonomy.json").read_text())
    assert "data center" in tax["keywords"]
    bodies = {
        b["id"]: b for b in json.loads((REFS / "nc_jurisdictions.json").read_text())["bodies"]
    }
    assert bodies["orange-county-bocc"]["platform"] == "civicplus_agendacenter"
    assert bodies["nc-utilities-commission"]["access"] == "hitl"


def test_harvest_hitl_body_is_skipped_not_fabricated(tmp_path):
    out = _run(["harvest", "--body-id", "nc-utilities-commission", "--since", "2026-05-01"])
    assert out["records"] == []
    assert out["coverage"]["status"] == "skipped"


def test_enumerate_filters_by_signal():
    out = _run(["enumerate", "--signal", "high"])
    ids = {b["id"] for b in out}
    assert "orange-county-bocc" in ids and "charlotte-city-council" not in ids


def test_verify_cross_page_is_lead(monkeypatch):
    # bug-1: a span that only matches across a page boundary must NOT verify
    rec = {
        "doc_url": "http://x",
        "source_tier": "primary",
        "verbatim_excerpt": "moratorium on data centers as a land use in Orange County",
    }
    pages = [
        "the Board approved the one-year moratorium on data centers as a",
        "land use in Orange County effective immediately and directed staff",
    ]
    out = _verify(rec, _fake(pages), monkeypatch)
    assert out["verify_status"] == "lead"
    assert out["excerpt_page"] is None


def test_dedup_distinguishes_jurisdictions():
    # bug-3: same platform + raw_id but different jurisdictions must NOT collapse
    recs = [
        {
            "source_platform": "civicplus_agendacenter",
            "jurisdiction": "Orange County",
            "body": "BOCC",
            "raw_id": "Minutes:2586",
            "verify_status": "verified",
        },
        {
            "source_platform": "civicplus_agendacenter",
            "jurisdiction": "Durham County",
            "body": "BOCC",
            "raw_id": "Minutes:2586",
            "verify_status": "lead",
        },
    ]
    out = _run(["dedup"], json.dumps(recs))
    assert len(out) == 2


def test_extract_html_text_strips_tags():
    html = b"<html><head><style>.x{}</style></head><body>Hello <script>bad()</script> world</body></html>"
    assert sources.extract_html_text(html) == "Hello world"


def test_http_get_rejects_file_scheme():
    # sec-1: no file:// (arbitrary local read)
    body, ctype, status = sources.http_get("file:///etc/hostname")
    assert body == b"" and status == 0 and "scheme" in ctype


def test_http_get_rejects_internal_hosts():
    # sec-2: SSRF guard — loopback + link-local (cloud metadata) rejected pre-fetch
    for url in ("http://127.0.0.1/x", "http://169.254.169.254/latest/meta-data/"):
        body, ctype, status = sources.http_get(url)
        assert body == b"" and status == 0 and "address" in ctype


def test_read_capped_enforces_ceiling(monkeypatch):
    # sec-3: download size ceiling
    monkeypatch.setattr(sources, "_MAX_BYTES", 8)
    assert sources._read_capped([b"abc", b"de"]) == b"abcde"
    assert sources._read_capped([b"abcde", b"fgh", b"i"]) is None


def test_dedup_state_new_seen_changed(tmp_path):
    # prospective monitor: new -> emitted; seen-unchanged -> dropped; changed-sha -> re-surfaced
    state = str(tmp_path / "seen.json")
    rec = {
        "source_platform": "p",
        "jurisdiction": "J",
        "body": "B",
        "raw_id": "X",
        "content_sha256": "aaa",
        "verify_status": "lead",
    }
    out1 = _run(["dedup", "--state", state], json.dumps([rec]))
    assert len(out1) == 1  # first run: new
    out2 = _run(["dedup", "--state", state], json.dumps([rec]))
    assert out2 == []  # second run: seen, unchanged -> dropped
    out3 = _run(["dedup", "--state", state], json.dumps([{**rec, "content_sha256": "bbb"}]))
    assert len(out3) == 1  # agenda changed -> re-surfaced


# ------------------------------------------------------------------- map (choropleth)

MAP = str(SCRIPTS / "map.py")
MAP_TODAY = dt.date(2026, 6, 21)


def _geo() -> "civic_map.GeoIndex":
    return civic_map.GeoIndex(civic_map._load_map(None))


def _fake_topo() -> dict:
    """Minimal NC-range topojson (one county + the state) so albersUsa doesn't clip it."""
    return {
        "type": "Topology",
        "objects": {
            "counties": {
                "type": "GeometryCollection",
                "geometries": [{"type": "Polygon", "id": "37135", "arcs": [[0]]}],
            },
            "states": {
                "type": "GeometryCollection",
                "geometries": [{"type": "Polygon", "id": "37", "arcs": [[0]]}],
            },
        },
        "arcs": [[[-79.2, 36.0], [-79.2, 36.3], [-78.9, 36.3], [-78.9, 36.0], [-79.2, 36.0]]],
    }


def _map_args(**kw) -> argparse.Namespace:
    base = dict(
        coverage=None,
        title=None,
        mode="auto",
        format="vega",
        out=None,
        map=None,
        geo_url="http://test.local/geo.json",
        no_cache=True,
    )
    base.update(kw)
    return argparse.Namespace(**base)


def _fake_get(_topo: dict):
    return lambda url, headers=None: (json.dumps(_topo).encode(), "application/json", 200)


def test_map_county_tier_record_beats_coverage():
    geo = _geo()
    records = [
        {"jurisdiction": "Orange County, North Carolina", "verify_status": "verified"},
        {"jurisdiction": "Chatham County, North Carolina", "verify_status": "lead"},
    ]
    coverage = [
        {"body_id": "orange-county-bocc", "status": "reached"},  # record (verified) wins
        {"body_id": "person-county-bocc", "status": "reached"},  # no record -> checked-empty
        {"body_id": "raleigh-city-council", "status": "error"},  # -> blocked (Wake 37183)
    ]
    res = civic_map.resolve_counties(records, coverage, geo, "retrospective", MAP_TODAY)
    assert res["37135"]["tier"] == "verified"
    assert res["37037"]["tier"] == "lead"
    assert res["37145"]["tier"] == "checked-empty"
    assert res["37183"]["tier"] == "blocked"
    assert "37001" not in res  # untouched county -> not in table (renders not-checked)


def test_map_county_takes_strongest_tier():
    # Charlotte (city) + Mecklenburg (county) both map to 37119; verified must win over lead
    geo = _geo()
    records = [
        {"jurisdiction": "City of Charlotte, North Carolina", "verify_status": "lead"},
        {"jurisdiction": "Mecklenburg County, North Carolina", "verify_status": "verified"},
    ]
    res = civic_map.resolve_counties(records, [], geo, "retrospective", MAP_TODAY)
    assert res["37119"]["tier"] == "verified"


def test_map_failed_record_paints_nothing():
    geo = _geo()
    records = [{"jurisdiction": "Orange County, North Carolina", "verify_status": "failed"}]
    assert civic_map.resolve_counties(records, [], geo, "retrospective", MAP_TODAY) == {}


def test_map_statewide_panel_status():
    geo = _geo()
    records = [
        {
            "jurisdiction": "North Carolina (state)",
            "body": "General Assembly",
            "verify_status": "verified",
        },
        {
            "jurisdiction": "North Carolina (state)",
            "body": "Economic Investment Committee / EDPNC (JDIG)",
            "verify_status": "lead",
        },
    ]
    coverage = [{"body_id": "nc-utilities-commission", "status": "skipped"}]
    rows = civic_map.resolve_statewide(records, coverage, geo, "retrospective", MAP_TODAY)
    by = {r["body"]: r["tier"] for r in rows}
    assert by["NCGA"] == "verified"
    assert by["JDIG"] == "lead"
    assert by["NCUC"] == "blocked"


def test_map_mode_autodetect():
    future = [{"jurisdiction": "x", "meeting_date": "2026-08-01"}]
    past = [{"jurisdiction": "x", "meeting_date": "2026-01-01"}]
    assert civic_map._detect_mode(future, MAP_TODAY, "auto") == "monitor"
    assert civic_map._detect_mode(past, MAP_TODAY, "auto") == "retrospective"
    assert civic_map._detect_mode(past, MAP_TODAY, "monitor") == "monitor"  # explicit wins


def test_map_upcoming_sorted_and_soonest_per_place():
    geo = _geo()
    records = [
        {
            "jurisdiction": "Orange County, North Carolina",
            "meeting_date": "2026-08-10",
            "action_type": "hearing_scheduled",
            "relevance": "unsure",
        },
        {
            "jurisdiction": "Orange County, North Carolina",
            "meeting_date": "2026-07-20",
            "action_type": "hearing_scheduled",
            "relevance": "unsure",
        },
        {
            "jurisdiction": "City of Raleigh, North Carolina",
            "meeting_date": "2026-07-15",
            "action_type": "hearing_scheduled",
            "relevance": "relevant",
        },
    ]
    rows = civic_map.resolve_upcoming(records, geo, MAP_TODAY)
    assert [r["place"] for r in rows] == [
        "City of Raleigh, North Carolina",
        "Orange County, North Carolina",
    ]  # date ascending
    assert rows[1]["date"] == "2026-07-20"  # soonest kept per (place, body)
    assert rows[0]["relevance"] == "relevant"


def test_map_upcoming_distinct_bodies_in_one_county_all_show():
    # Person County's real case: 3 distinct bodies, same county, different date + relevance.
    # The HIGH-relevance EDC (June 23) must NOT be buried behind the sooner low-relevance
    # Board of Health (June 22) — each body is its own row, keeping its own relevance.
    geo = _geo()
    juris = "Person County, North Carolina"
    records = [
        {
            "jurisdiction": juris,
            "body": "Economic Development Commission",
            "meeting_date": "2026-06-23",
            "action_type": "hearing_scheduled",
            "relevance": "relevant",
        },
        {
            "jurisdiction": juris,
            "body": "Board of Health",
            "meeting_date": "2026-06-22",
            "action_type": "hearing_scheduled",
            "relevance": "off_topic",
        },
        {
            "jurisdiction": juris,
            "body": "Board of Adjustment",
            "meeting_date": "2026-06-25",
            "action_type": "hearing_scheduled",
            "relevance": "unsure",
        },
    ]
    rows = civic_map.resolve_upcoming(records, geo, MAP_TODAY)
    assert len(rows) == 3  # distinct bodies each get a row
    assert rows[0]["date"] == "2026-06-22"  # date-sorted
    edc = next(r for r in rows if "Economic Development" in r["body"])
    assert edc["relevance"] == "relevant"  # HIGH relevance preserved, not collapsed away
    assert "Economic Development Commission" in edc["label"] and "Person County" in edc["label"]


def test_map_upcoming_real_date_beats_and_outsorts_tbd():
    # A scheduled meeting with no meeting_date must not displace nor outrank a real-dated
    # one (the "(date TBD)" display sentinel must stay out of the compare/sort key).
    geo = _geo()
    juris = "Orange County, North Carolina"
    same_body = [
        {
            "jurisdiction": juris,
            "body": "BOCC",
            "action_type": "hearing_scheduled",
            "relevance": "relevant",
        },  # no date, seen first
        {
            "jurisdiction": juris,
            "body": "BOCC",
            "meeting_date": "2026-07-20",
            "action_type": "hearing_scheduled",
            "relevance": "off_topic",
        },
    ]
    rows = civic_map.resolve_upcoming(same_body, geo, MAP_TODAY)
    assert len(rows) == 1
    assert rows[0]["date"] == "2026-07-20" and rows[0]["relevance"] == "off_topic"  # real date won

    mixed = [
        {"jurisdiction": juris, "body": "Planning", "action_type": "hearing_scheduled"},  # no date
        {
            "jurisdiction": juris,
            "body": "BOCC",
            "meeting_date": "2026-07-01",
            "action_type": "hearing_scheduled",
        },
    ]
    out = civic_map.resolve_upcoming(mixed, geo, MAP_TODAY)
    assert out[0]["date"] == "2026-07-01"  # real date sorts first
    assert out[-1]["date"] == "" and "(date TBD)" in out[-1]["summary"]  # undated sorts last


def test_map_coverage_unknown_status_blocked_in_both_resolvers():
    # 'unknown' coverage status must color counties and statewide bodies identically.
    geo = _geo()
    res = civic_map.resolve_counties(
        [],
        [{"body_id": "person-county-bocc", "status": "unknown"}],
        geo,
        "retrospective",
        MAP_TODAY,
    )
    assert res["37145"]["tier"] == "blocked"
    rows = civic_map.resolve_statewide(
        [],
        [{"body_id": "nc-general-assembly", "status": "unknown"}],
        geo,
        "retrospective",
        MAP_TODAY,
    )
    assert next(r for r in rows if r["body"] == "NCGA")["tier"] == "blocked"


def test_map_parse_input_variants():
    recs, cov, title, _ = civic_map._parse_input([{"jurisdiction": "x", "verify_status": "lead"}])
    assert len(recs) == 1 and cov == [] and title == ""
    recs, cov, title, as_of = civic_map._parse_input(
        {
            "verified": [{"a": 1}],
            "leads": [{"b": 2}],
            "coverage": [{"c": 3}],
            "title": "T",
            "as_of": "Z",
        }
    )
    assert len(recs) == 2 and cov == [{"c": 3}] and title == "T" and as_of == "Z"
    recs, cov, _, _ = civic_map._parse_input(
        {"records": [{"x": 1}], "coverage": {"body_id": "b", "status": "reached"}}
    )
    assert len(recs) == 1 and cov == [{"body_id": "b", "status": "reached"}]


def test_map_spec_retro_is_hconcat_with_limited_legend(monkeypatch):
    dossier = {
        "verified": [
            {"jurisdiction": "Orange County, North Carolina", "verify_status": "verified"}
        ],
        "leads": [],
        "coverage": [],
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(dossier)))
    payload, kind = civic_map.render(_map_args(format="vega"))
    spec = json.loads(payload)
    assert kind == "vega" and "hconcat" in spec and "vconcat" not in spec
    dom = spec["hconcat"][0]["layer"][0]["encoding"]["color"]["scale"]["domain"]
    assert "verified" in dom and "not-checked" in dom and "lead" not in dom  # only present tiers


def test_map_spec_monitor_is_vconcat_with_table(monkeypatch):
    dossier = {
        "verified": [
            {
                "jurisdiction": "City of Raleigh, North Carolina",
                "meeting_date": "2026-07-15",
                "action_type": "hearing_scheduled",
                "verify_status": "verified",
                "relevance": "relevant",
            }
        ],
        "leads": [],
        "coverage": [],
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(dossier)))
    payload, _ = civic_map.render(_map_args(format="vega", mode="monitor"))
    spec = json.loads(payload)
    assert "vconcat" in spec  # map row + upcoming-meetings table


def test_map_vega_does_not_fetch_geometry(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("--format vega must reference geometry by URL, not fetch it")

    monkeypatch.setattr(sources, "http_get", boom)
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"verified": [], "leads": [], "coverage": []}))
    )
    payload, _ = civic_map.render(_map_args(format="vega"))
    spec = json.loads(payload)
    assert spec["hconcat"][0]["layer"][0]["data"]["url"] == "http://test.local/geo.json"


def test_map_fetch_topojson_caches(monkeypatch, tmp_path):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    calls: list[str] = []

    def counting_get(url, headers=None):
        calls.append(url)
        return json.dumps(_fake_topo()).encode(), "application/json", 200

    monkeypatch.setattr(sources, "http_get", counting_get)
    url = "http://test.local/geo.json"
    assert civic_map.fetch_topojson(url, use_cache=True)["objects"]["counties"]
    civic_map.fetch_topojson(url, use_cache=True)  # served from cache
    assert len(calls) == 1


def test_map_fetch_topojson_raises_on_failure(monkeypatch):
    monkeypatch.setattr(sources, "http_get", lambda url, headers=None: (b"", "error", 0))
    with pytest.raises(RuntimeError):
        civic_map.fetch_topojson("http://test.local/x.json", use_cache=False)


def test_map_degrades_to_spec_without_vlconvert(monkeypatch):
    monkeypatch.setattr(civic_map, "vlc", None)
    monkeypatch.setattr(sources, "http_get", _fake_get(_fake_topo()))
    monkeypatch.setattr(
        sys, "stdin", io.StringIO(json.dumps({"verified": [], "leads": [], "coverage": []}))
    )
    payload, kind = civic_map.render(_map_args(format="svg"))
    assert kind == "vega"  # no renderer -> emit the spec instead of SVG
    json.loads(payload)  # still valid JSON


@pytest.mark.skipif(civic_map.vlc is None, reason="vl-convert-python not installed")
def test_map_svg_render_hermetic(monkeypatch):
    monkeypatch.setattr(sources, "http_get", _fake_get(_fake_topo()))
    dossier = {
        "title": "T",
        "verified": [
            {"jurisdiction": "Orange County, North Carolina", "verify_status": "verified"}
        ],
        "leads": [],
        "coverage": [],
    }
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(dossier)))
    payload, kind = civic_map.render(_map_args(format="svg"))
    assert kind == "svg"
    assert payload.lstrip().startswith("<svg") and "</svg>" in payload


def test_map_cli_vega_smoke():
    dossier = {
        "verified": [
            {"jurisdiction": "Orange County, North Carolina", "verify_status": "verified"}
        ],
        "leads": [],
        "coverage": [],
    }
    p = subprocess.run(
        [PY, MAP, "--format", "vega"],
        input=json.dumps(dossier),
        capture_output=True,
        text=True,
        check=True,
    )
    spec = json.loads(p.stdout)
    assert "$schema" in spec and "hconcat" in spec


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
