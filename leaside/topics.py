"""The topic tabs: building permits, restaurant inspections, Committee of Adjustment.

Each has its own page, built from one template (templates/topic.html). The
page draws everything in the browser from a list of rows, so the cards, the
list and the year table follow the same filters. A row:

    t    the date that orders it, YYYY-MM-DD
    c    its group, an index into the page's groups
    a    our area key
    h    headline;  s  one line under it;  x  longer text
    f    [[label, value], ...] details, shown when opened
    g    small tags, e.g. "Appealed"
    lat, lon, u   map point and link, when the record has them
    l    [[label, address], ...] links shown under the record, e.g. the City's file

These records are kept in the log and the downloads as before; they are left
out of the News list because each has a page of its own.
"""
from __future__ import annotations

import json
import re

from . import db, mapdata
from .fetchers import ckan, coa

TOPIC_CATEGORIES = ("permit", "inspection", "coa", "police_call")
CLIP = 320


def _rows(conn, category: str):
    for r in conn.execute(
            f"SELECT * FROM items WHERE category = ? AND {db.SHOWN}"
            " ORDER BY COALESCE(published_at, first_seen_at) DESC", (category,)):
        try:
            raw = json.loads(r["raw"]) if r["raw"] else {}
        except ValueError:
            raw = {}
        yield r, raw


def _clip(text, n: int = CLIP) -> str:
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


def _fields(*pairs) -> list[list[str]]:
    return [[k, str(v)] for k, v in pairs if v not in (None, "", "None", " ")]


def _base(key, title, areas, groups, rows, **extra) -> dict:
    rows.sort(key=lambda r: r["t"] or "", reverse=True)
    used = {r["a"] for r in rows}
    return {
        "key": key, "title": title, "groups": groups, "rows": rows,
        "areas": [{"key": k, "name": areas.name(k)} for k in areas.keys() if k in used],
        "first": min((r["t"] for r in rows if r["t"]), default=None),
        "generated": db.utcnow(), **extra,
    }


# ---------------------------------------------------------------- permits

PERMIT_GROUPS = ["New buildings", "Demolitions", "Additions and renovations",
                 "Plumbing, heating and drains", "Other"]


def permit_group(raw: dict) -> int:
    kind = str(raw.get("PERMIT_TYPE") or "").lower()
    work = str(raw.get("WORK") or "").lower()
    if "new house" in kind or kind == "new building" or work.startswith("new building"):
        return 0
    if "demolition" in kind or work.startswith("demolition"):
        return 1
    if any(k in kind for k in ("small residential", "additions/alterations", "residential building",
                               "non-residential building", "multiple use")):
        return 2
    if any(k in kind for k in ("plumbing", "mechanical", "drain")):
        return 3
    return 4


def _money(value) -> str | None:
    try:
        n = float(str(value).replace(",", "").replace("$", ""))
    except ValueError:
        return None
    return f"${n:,.0f}" if n > 0 else None


# The City's permit status search. Its open data carries no link to a single
# application, and this page takes no address that opens one: the reader types
# the number in. Each row hands them the number to type.
PERMIT_STATUS = "https://secure.toronto.ca/ApplicationStatus/setup.do?action=init"

# The third part of a City permit number says which permit of the project it is.
PERMIT_PARTS = {"BLD": "Building", "PLB": "Plumbing", "HVA": "Heating", "DRN": "Drains",
                "DEM": "Demolition", "FSU": "Fire and security upgrade"}
# Which permit speaks for the project: the building work first, plumbing last.
_LEAD_ORDER = {0: 0, 1: 1, 2: 2, 4: 3, 3: 4}


def permit_project(raw: dict, fallback: str) -> str:
    """The City's own project number: the first two parts of the permit number.

    "26 258117 BLD 00" and "26 258117 PLB 00" are the building and plumbing
    permits of one renovation. In the collected records one such number never
    spans two addresses."""
    parts = str(raw.get("PERMIT_NUM") or "").split()
    return " ".join(parts[:2]) if len(parts) >= 2 else fallback


def _permit_part(raw: dict) -> str:
    parts = str(raw.get("PERMIT_NUM") or "").split()
    code = parts[2] if len(parts) > 2 else ""
    return PERMIT_PARTS.get(code) or re.sub(r"\s*\(.*?\)\s*$", "", str(raw.get("PERMIT_TYPE") or "Permit"))


def permit_projects(conn) -> list[dict]:
    """One entry per project, with every permit of the project listed inside it.

    A renovation is filed as a building permit plus plumbing, heating and drain
    permits, each a record of its own. Shown one by one they made a street look
    three times as busy. Every permit is still stored, still in the downloads
    and still named here, under its project."""
    projects: dict[str, list] = {}
    for r, raw in _rows(conn, "permit"):
        projects.setdefault(permit_project(raw, f"item {r['id']}"), []).append((r, raw))

    def day(r):
        return (r["published_at"] or r["first_seen_at"] or "")[:10]

    def number(raw):
        return " ".join(x for x in (raw.get("PERMIT_NUM"), f"rev {raw['REVISION_NUM']}"
                                    if raw.get("REVISION_NUM") not in (None, "", "0", "00") else "") if x)

    rows = []
    for members in projects.values():
        r, raw = min(members, key=lambda m: (_LEAD_ORDER[permit_group(m[1])],
                                             str(m[1].get("REVISION_NUM") or ""), day(m[0])))
        address = ckan.permit_address(raw) or r["title"].split(": ", 1)[-1]
        use_from, use_to = raw.get("CURRENT_USE"), raw.get("PROPOSED_USE")
        uses = (f"{use_from} to {use_to}" if use_from and use_to and use_from != use_to
                else use_to or use_from)
        units = ", ".join(x for x in (
            f"{raw['DWELLING_UNITS_CREATED']} created" if raw.get("DWELLING_UNITS_CREATED") else "",
            f"{raw['DWELLING_UNITS_LOST']} lost" if raw.get("DWELLING_UNITS_LOST") else "") if x)
        days = sorted({day(m[0]) for m in members if day(m[0])}, reverse=True)
        row = {
            "t": days[0] if days else "",
            "c": permit_group(raw), "a": r["area"],
            "n": permit_project(raw, ""),
            "w": _LEAD_ORDER[permit_group(raw)],
            "h": address, "s": " · ".join(x for x in (str(raw.get("WORK") or "").strip(),
                                                    str(raw.get("STATUS") or "").strip()) if x),
            "x": _clip(raw.get("DESCRIPTION") or r["summary"]),
            "f": _fields(("Permit", number(raw)), ("Type", raw.get("PERMIT_TYPE")),
                         ("Building", raw.get("STRUCTURE_TYPE")), ("Use", uses), ("Units", units),
                         ("Applied", raw.get("APPLICATION_DATE")), ("Issued", raw.get("ISSUED_DATE")),
                         ("Completed", raw.get("COMPLETED_DATE")), ("Builder", raw.get("BUILDER_NAME")),
                         ("Estimated cost", _money(raw.get("EST_CONST_COST")))),
        }
        if len(members) > 1:
            # Every day a permit of this project is dated, so the 30-day cards
            # count the project in each period it was active.
            row["d"] = days
            row["p"] = [[_permit_part(m_raw), str(m_raw.get("STATUS") or "").strip(), day(m), number(m_raw)]
                        for m, m_raw in sorted(members, key=lambda m: day(m[0]), reverse=True)]
        rows.append(row)
    return rows


def address_key(address: str) -> str:
    """"57 St Edmund'S Dr" and "57 ST EDMUND'S DR" are one house."""
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", "", str(address or "").lower())).strip()


ADDRESS_GROUPS = PERMIT_GROUPS + ["Variance file only"]
MAX_INSIDE = 10          # projects or files listed inside one address


def permits(conn, areas) -> dict:
    """One row per address: its building projects and its Committee of Adjustment files.

    A house being rebuilt shows up as a variance file, then a demolition, then a
    new building, each with plumbing and drain permits. Read as separate rows
    that is five things; it is one house. The row is dated by its newest permit
    and filed under its most significant recent project. An address with a
    variance file and no permit yet is listed too: the file is the first sign
    of a build. Every record stays in the log; this only changes what sits
    together on the page."""
    from datetime import date, timedelta
    today = db.utcnow()[:10]
    houses: dict[str, dict] = {}
    for pr in permit_projects(conn):
        houses.setdefault(address_key(pr["h"]), {"k": [], "v": []})["k"].append(pr)
    for f in coa_files(conn, areas)["rows"]:
        houses.setdefault(address_key(f["h"]), {"k": [], "v": []})["v"].append(f)

    rows = []
    for house in houses.values():
        projects = sorted(house["k"], key=lambda x: x["t"], reverse=True)
        files = sorted(house["v"], key=lambda x: x["t"], reverse=True)
        row = {"g": []}
        if projects:
            newest = projects[0]["t"]
            try:
                recent = (date.fromisoformat(newest) - timedelta(days=365)).isoformat()
            except ValueError:
                recent = ""
            lead = min((x for x in projects if x["t"] >= recent), key=lambda x: (x["w"], x["t"]))
            # Dated by the newest thing at the address, so a fresh variance file
            # lifts a house whose last permit is years old. Hearings still to
            # come count as today, not as a future date at the top of the list.
            dated = max([newest] + [min(f["t"], today) for f in files if f["t"]])
            row.update(t=dated, c=lead["c"], a=lead["a"], h=re.sub(r"'S\b", "'s", lead["h"]),
                       s=lead["s"], x=lead["x"],
                       d=sorted({d for x in projects for d in x.get("d", [x["t"]]) if d}, reverse=True))
        else:
            f = files[0]
            # A hearing next month must not sort above today's permits.
            row.update(t=min(f["t"], today) if f["t"] else "", c=len(PERMIT_GROUPS), a=f["a"], h=f["h"],
                       s=" · ".join(x for x in (f["s"], COA_GROUPS[f["c"]]) if x),
                       x=_clip(f["x"]), d=[])
        if projects:
            # The row already shows the lead project's description in full.
            row["k"] = [{"n": x["n"], "t": x["t"], "s": x["s"],
                         "x": "" if x is lead else _clip(x["x"], 200), "f": x["f"],
                         **({"p": x["p"]} if x.get("p") else {})} for x in projects[:MAX_INSIDE]]
            row["kn"] = len(projects)
            row["pn"] = sum(len(x.get("p") or [1]) for x in projects)
        if files:
            row["g"].append("Variance file")
            row["v"] = [{"t": f["t"], "s": f["s"], "o": COA_GROUPS[f["c"]],
                         "x": "" if not projects and f is files[0] else _clip(f["x"], 300),
                         "l": f["l"], "ref": next((v for k, v in f["f"] if k == "File"), "")}
                        for f in files[:MAX_INSIDE]]
            row["vn"] = len(files)
        rows.append(row)
    return _base("permits", "Building permits", areas, ADDRESS_GROUPS, rows,
                 hero="addresses with a permit in the last 30 days", card_days=30, since=90,
                 intro="One row per address: its building permits and its Committee of Adjustment "
                       "files, newest first.",
                 caveat="Open a row to see each project, its plumbing, heating and drain permits, "
                        "and the links for any variance file. Dated by the newest permit or "
                        "variance hearing at the address. Variance files are "
                        "collected for Leaside and Bennington Heights only.",
                 search="Address, builder, permit or file number",
                 lookup=PERMIT_STATUS)


# ---------------------------------------------------------------- restaurants

INSPECTION_GROUPS = ["Pass", "Conditional pass", "Closed"]


def inspections(conn, areas) -> dict:
    rows, crucial = [], 0
    for r, raw in _rows(conn, "inspection"):
        status = str(raw.get("inspectionStatus") or "").lower()
        group = 2 if "closed" in status else 1 if "conditional" in status else 0
        parts = (r["summary"] or "").split(" · ")
        address = raw.get("address") or (parts[0] if parts else "")
        # The City writes an empty unit number as the word None. Shown without it;
        # the stored record is untouched.
        address = " ".join(w for w in address.split() if w != "None")
        found = " · ".join(parts[1:])
        name = raw.get("estName") or r["title"].split(": ", 1)[-1]
        tags = []
        if "crucial" in found.lower():
            tags.append("Crucial infraction")
        rows.append({
            "t": (r["published_at"] or r["first_seen_at"] or "")[:10],
            "c": group, "a": r["area"],
            "h": " ".join(w.capitalize() if w.isupper() else w for w in str(name).split()),
            "s": address, "x": _clip(found or "No infractions recorded.", 600), "g": tags,
            "f": _fields(("Result", raw.get("inspectionStatus")), ("Inspected", raw.get("inspectionDate")),
                         ("Fine", _money(raw.get("amountFined"))),
                         ("Court outcome", raw.get("OutcomeDesc") if raw.get("OutcomeDesc") != "None" else None)),
            "lat": None if r["lat"] is None else round(r["lat"], 5),
            "lon": None if r["lon"] is None else round(r["lon"], 5),
        })
    return _base("restaurants", "Restaurant inspections", areas, INSPECTION_GROUPS, rows,
                 hero="inspections in the last 30 days", card_days=30, since=90,
                 intro="Toronto Public Health food safety inspections (DineSafe), newest first.",
                 caveat="A conditional pass means the inspector found a significant or crucial "
                        "problem and will come back. A closure means the place had to shut until "
                        "it was fixed.",
                 search="Restaurant or street", near=True)


# ---------------------------------------------------------------- Committee of Adjustment

COA_GROUPS = ["Waiting for a decision", "Approved", "Partly approved", "Refused", "Deferred",
              "Withdrawn or cancelled", "No decision recorded"]


def coa_outcome(n: dict) -> int:
    d, s = (n["decision"] or "").lower(), (n["status"] or "").lower()
    if "withdr" in d or "withdr" in s or s == "cancelled":
        return 5
    if "partial" in d:
        return 2
    if "refus" in d or d.startswith("not "):
        return 3
    if any(w in d for w in ("approv", "grant", "conditional")):
        return 1
    if "defer" in d:
        return 4
    if not d and s not in ("closed", ""):
        return 0
    return 6


CITY_FILE_DAYS = 150      # the City removes a file about 90 days after its final decision
RECORDINGS = "https://www.youtube.com/@TorontoCityPlanning"
APPEALS = "https://www.canlii.org/en/on/ontlab/"


def coa_agendas(conn) -> dict:
    """{file number: its agenda entries, newest hearing first}, from the hearing agendas."""
    out: dict[str, list[dict]] = {}
    for (raw,) in conn.execute(
            "SELECT raw FROM items WHERE category = 'coa_agenda' AND hidden_at IS NULL"
            " AND raw IS NOT NULL"):
        try:
            a = json.loads(raw)
        except ValueError:
            continue
        if a.get("kind") == "file" and a.get("ref"):
            out.setdefault(a["ref"].upper(), []).append(a)
    for entries in out.values():
        entries.sort(key=lambda a: a.get("hearing") or "", reverse=True)
    return out


def coa_links(n: dict, entries: list[dict], today: str, appealed: bool) -> list[list[str]]:
    """What a reader can open for one file: the City's own page for it, the agenda
    it was on, the recording, and appeal decisions. Nothing here is fetched by the
    tracker; each is the publisher's own page."""
    from datetime import date, timedelta
    links = []
    closed = (n["status"] or "").lower() == "closed"
    cutoff = (date.fromisoformat(today) - timedelta(days=CITY_FILE_DAYS)).isoformat()
    city = next((a["city_file_url"] for a in entries if a.get("city_file_url")), None)
    newest = entries[0].get("hearing") if entries else None
    if city and (not closed or (newest or "") >= cutoff):
        links.append(["The City's file: owner, agent, plans, reports, decision", city])
    for a in entries[:3]:
        day = a.get("hearing")
        if day:
            d = date.fromisoformat(day)
            day = f"{d.strftime('%b')} {d.day}, {d.year}"      # no %-d: it fails on Windows
        links.append([", ".join(x for x in ("Hearing agenda", day,
                                            f"item {a['item']}" if a.get("item") else None,
                                            a.get("slot")) if x), a["agenda_url"]])
    if entries:
        links.append(["Recording, with captions a day later" if (newest or "") < today
                      else "Watch the hearing live", RECORDINGS])
    if appealed and (n["hearing"] or n["received"] or "") >= "2022":
        links.append(["Appeal decisions since 2023, search by address", APPEALS])
    return links


def coa_files(conn, areas) -> dict:
    rows = []
    agendas = coa_agendas(conn)
    today = db.utcnow()[:10]
    for r, raw in _rows(conn, "coa"):
        n = coa.normalise(raw)
        outcome = coa_outcome(n)
        tribunal = n["tribunal_decision"] or ("Appealed" if "appeal" in (n["status"] or "").lower() else None)
        tags = []
        if tribunal:
            tags.append("Appealed")
        if (n["objections"] or "").lower() == "yes":
            tags.append("Objections at hearing")
        hearing = " ".join(x for x in (n["hearing"], n["time"]) if x)
        on_agenda = agendas.get(n["ref"] or "", [])
        rows.append({
            "t": n["hearing"] or n["received"] or "",
            "c": outcome, "a": r["area"],
            "h": n["address"] or "No address",
            "s": " · ".join(x for x in (n["kind"], n["work_type"], n["ref"]) if x),
            "x": _clip(n["description"], 900), "g": tags,
            "f": _fields(("File", n["ref"]), ("Application", n["kind"]), ("Work", n["work_type"]),
                         ("Project", n["sub_type"]), ("Zoning", n["zoning"]),
                         ("Received", n["received"]), ("Hearing", hearing), ("Where", n["location"]),
                         ("Decision", n["decision"]), ("Objections at hearing", n["objections"]),
                         ("Appeal deadline", n["appeal_expiry"]),
                         ("Tribunal decision", tribunal), ("Tribunal date", n["tribunal_date"]),
                         ("Lots created", n["lots_created"]),
                         ("Conditions expire", n["condition_expiry"]), ("Status", n["status"]),
                         ("Closed", n["final"])),
            "u": n["url"],
            "l": coa_links(n, on_agenda, today, bool(tribunal)),
        })
    decided = [r for r in rows if r["c"] in (1, 2, 3)]
    approved = sum(1 for r in decided if r["c"] in (1, 2))
    appealed = sum(1 for r in rows if "Appealed" in r["g"])
    years = sorted(r["t"][:4] for r in rows if r["t"])
    facts = []
    if decided:
        facts.append(["Approved", f"{round(100 * approved / len(decided))}%",
                      f"{approved:,} of {len(decided):,} decided since {years[0]}, fully or in part"])
    facts.append(["Appealed to a tribunal", f"{appealed:,}", "Ontario Municipal Board, then the "
                  "Toronto Local Appeal Body"])
    return _base("variances", "Committee of Adjustment", areas, COA_GROUPS, rows,
                 hero="files heard in the last 12 months", card_days=365, since=0,
                 upcoming=True, years=True, facts=facts,
                 intro="Minor variance and consent applications in Leaside and Bennington Heights, "
                       "heard by the North York panel every two weeks. Newest first, with hearings back "
                       "to January 2000.",
                 caveat="Owner, applicant and agent names, the itemised variances, plans, staff "
                        "reports and the written decision are on each file's own page at the "
                        "City, which does not let this tracker read them. Files on a hearing "
                        "agenda since January 2025 link straight to that page; the City takes "
                        "a file down about 90 days after its final decision. After that, ask "
                        "coa.ny@toronto.ca for the decision, quoting the file number. The City "
                        "publishes no transcript: hearings are recorded on its YouTube channel, "
                        "with captions about a day later. For older files, search by file number.",
                 search="Street, house number or file number",
                 aic="https://secure.toronto.ca/AIC/index.do")


BUILDERS = {"permits": permits, "restaurants": inspections, "variances": coa_files}
SOURCES = {"permits": ("permit", "coa", "coa_agenda"), "restaurants": ("inspection",),
           "variances": ("coa", "coa_agenda")}


def payload(data: dict) -> str:
    return mapdata.payload(data)
