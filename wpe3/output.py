"""Step 9 (two agent checks, the deep check, then the final A-Z check), step 10 (outreach
templates) and step 11 (the final file, filled by the rules of the earlier final files)."""
import os
import re

from openpyxl import Workbook

from . import agents
from .names import norm
from .people import slug_of

COLUMNS = ["investor_name", "firm", "rank", "person", "linkedin", "warm_no_screen", "evidence_count",
           "sources", "flags", "reason", "raw_keys", "linkedin_status", "linkedin_reason",
           "source_part", "part_rank", "investor_key", "tie", "personal_relationship", "project",
           "hook", "opener", "strength"]
SHEETS = ("Warm paths", "Extras", "Dropped")
AZ_WRITES = ("tie", "personal_relationship", "project", "hook", "opener")
STRENGTH_ORDER = {"strong": 0, "medium": 1, "weak": 2}
ENGINE_FACTS = ("title", "journal", "year", "number", "part", "role", "company", "quote")
NAME_TITLES = {"lord", "sir", "dr"}


# ---- step 9 ------------------------------------------------------------------------------

def final_check(people, tasks, store):
    """Two separate agent checks over all rows. A row both checks fail is dropped. A row only
    one check fails goes to the deep check, one more agent batch: DROP_ROW drops the row,
    REMOVE_LINK keeps the row without its link, KEEP keeps it. Code removes nothing by itself.
    A row a check's agents never checked (stalled, replaced 3 times) is kept and marked not
    checked; a row marked not checked is never removed here.
    Returns (kept, removed); each removed row has its reason in "removed"."""
    items = [{"id": "r%d" % i, "investor": p["investor"], "investor_linkedin": p["investor_linkedin"],
              "name": p["name"], "name_as_found": p["found_as"], "link": p["link"],
              "link_from": p["link_from"], "link_note": p.get("link_note", ""), "source_type": p["type"],
              "tie_quote": p.get("tie_quote") or p.get("quote") or "",
              "tie": p.get("tie", ""), "entry_title": p.get("title", "") if p["type"] == "entry" else "",
              "reply_files": [store.path(key) for key in p["sources"]]}
             for i, p in enumerate(people, 1)]
    begun = [tasks.begin("step9_check%d" % n, agents.FINAL_CHECK % n, items, valid=agents.check_verdict)
             for n in (1, 2)]                    # both checks are out at once
    checks = [tasks.end(b, agents.check_verdict, missing=agents.no_check) for b in begun]
    unchecked = {item["id"]: ["step9_check%d" % n for n, check in enumerate(checks, 1)
                              if check[item["id"]].get("not_checked")] for item in items}
    failed = {item["id"]: ["check %d: %s" % (n, check[item["id"]]["reason"])
                           for n, check in enumerate(checks, 1)
                           if check[item["id"]]["verdict"] == "remove"] for item in items}
    deep = tasks.ask("step9_deep_check", agents.DEEP_CHECK,
                     [dict(item, failed_check=failed[item["id"]][0]) for item in items
                      if len(failed[item["id"]]) == 1], agents.deep_verdict, agents=1,
                     missing=agents.no_deep_check)
    kept, removed = [], []
    for item, p in zip(items, people):
        why, verdict = "; ".join(failed[item["id"]]), deep.get(item["id"])
        if verdict and verdict.get("not_checked"):
            unchecked[item["id"]].append("step9_deep_check")
        elif verdict:
            why += "; deep check %s: %s" % (verdict["verdict"], verdict["quote"])
        if unchecked[item["id"]] or p.get("not_checked"):        # never removed; its place is Extras
            p = dict(p, not_checked=list(p.get("not_checked", [])) + unchecked[item["id"]])
            kept.append(dict(p, check_failed="final check (agents), " + why) if why else p)
        elif len(failed[item["id"]]) == 2 or (verdict and verdict["verdict"] == "DROP_ROW"):
            removed.append(dict(p, removed="final check (agents), " + why))
        elif verdict and verdict["verdict"] == "REMOVE_LINK":
            kept.append(dict(p, link="", link_from="", link_removed=why))
        else:
            kept.append(p)
    return kept, removed


def az_check(people, tasks, store):
    """The final A-Z check, after the two final checks and the deep check: up to 20 agents,
    TRUE or FALSE per row with an exact quote from the raw files. The verdict files must carry
    an "agent_id", and one that is in a deep-search (step 8b) verdict file is refused.
    Returns (passed, failed): a passed row has the agent's verdict in "az"; a failed row has
    its reason in "removed". A row no A-Z agent checked (stalled, replaced 3 times), and a
    row an earlier step marked not checked, is never failed: it is passed on, marked not
    checked, with the columns only the A-Z agent writes left empty."""
    items = [{"id": "z%d" % i, "investor": p["investor"], "investor_linkedin": p["investor_linkedin"],
              "firm": p.get("firm", ""), "name": p["name"], "name_as_found": p["found_as"],
              "link": p["link"], "link_from": p["link_from"], "link_note": p.get("link_note", ""),
              "candidate_links": p.get("candidate_links", []),
              "rejected_links": p.get("rejected_links", []), "source_type": p["type"],
              "source_part": p.get("source_part", "engine"), "tie": p.get("tie", ""),
              "entry_title": p.get("title", "") if p["type"] == "entry" else "",
              "tie_quote": p.get("tie_quote") or p.get("quote") or "",
              "engine_facts": {k: p[k] for k in ENGINE_FACTS if p.get(k)},
              "reply_files": [store.path(key) for key in dict.fromkeys(
                  list(p["sources"]) + list(p.get("link_sources", [])))],
              "raw_folder": store.folder} for i, p in enumerate(people, 1)]
    verdicts = tasks.ask(agents.AZ_STEP, agents.AZ_CHECK, items, agents.az_verdict, agents.AGENTS,
                         refused_agents=tasks.agent_ids(agents.DEEP_STEP), missing=agents.no_az)
    passed, failed = [], []
    for item, p in zip(items, people):
        v = verdicts[item["id"]]
        if v.get("not_checked") or (p.get("not_checked") and v["verdict"] == "FALSE"):
            said = "" if v.get("not_checked") else "final check FALSE: " + v["reason"].strip()
            steps = list(p.get("not_checked", [])) + ([agents.AZ_STEP] if v.get("not_checked") else [])
            az = dict({k: "" for k in AZ_WRITES + ("link_reason", "strength", "link")},
                      reason=said, link_status="none", files=[])
            passed.append(dict(p, az=az, not_checked=steps))
            continue
        if v["verdict"] == "FALSE":
            failed.append(dict(p, removed="final check FALSE: " + v["reason"].strip()))
            continue
        verified = v["link_status"] == "verified"
        files = [agents.az_file(v.get(k), item) for k in ("evidence_file", "link_file")]
        az = {k: " ".join(v.get(k, "").split()) for k in AZ_WRITES + ("reason", "link_reason")}
        az.update(strength=v["strength"].strip().lower(), link_status=v["link_status"],
                  link=v["link"].strip() if verified else "",
                  files=[os.path.basename(f)[:-len(".json")] for f in files if f])
        passed.append(dict(p, az=az))
    return passed, failed


def files_of(p):
    """The keys of the distinct raw files behind a row: its reply files, and the A-Z check's
    evidence file and link file."""
    keys = list(p.get("sources", [])) + list(p.get("az", {}).get("files", []))
    return list(dict.fromkeys(keys))


# ---- step 10 -----------------------------------------------------------------------------

def first_sentence(quote):
    m = re.match(r"\s*(.+?[.!?])(\s|$)", quote, re.S)
    return (m.group(1) if m else quote).strip()


def _brackets(*parts):
    """" (<journal>, <year>)" from the parts the reply gave; a missing part is left out."""
    known = [part for part in parts if part]
    return " (%s)" % ", ".join(known) if known else ""


def _part(p):
    """", <the person's part>" in the reply's own words, when the agents read one there."""
    return ", " + p["part"] if p.get("part") else ""


def hook(p):
    if p["type"] == "recommendation":
        return first_sentence(p["quote"])
    if p["type"] == "paper":
        return "Co-authored '%s'%s%s" % (p["title"], _brackets(p["journal"], p["year"]), _part(p))
    if p["type"] == "patent":
        return "Co-inventor on '%s'%s%s" % (p["title"], _brackets(p["number"]), _part(p))
    if p["type"] == "entry":
        return " ".join(p["quote"].split())
    return "%s at %s with %s" % (p["role"], p["company"], p["investor"])


def opener(p):
    """The first line to the warm path, written so that it reads naturally."""
    investor = p["investor"]
    if p["type"] == "recommendation" and p.get("wrote") == "investor":
        return "I saw %s wrote on your LinkedIn that %s" % (investor, hook(p))
    if p["type"] == "recommendation":
        return "I saw you wrote on %s's LinkedIn that %s" % (investor, hook(p))
    if p["type"] == "paper":
        return "I saw you co-authored '%s'%s with %s" % (
            p["title"], _brackets(p["journal"], p["year"]), investor)
    if p["type"] == "patent":
        return "I saw you are a co-inventor on '%s'%s with %s" % (
            p["title"], _brackets(p["number"]), investor)
    if p["type"] == "entry":
        return "I saw your tie to %s's %s '%s'" % (investor, p["entry_kind"], p["title"])
    if p["role"] == "Co-founder":
        return "I saw you co-founded %s with %s" % (p["company"], investor)
    return "I saw you were on the team at %s with %s" % (p["company"], investor)


def strength(p):
    if p["type"] in ("recommendation", "paper", "entry") or p.get("role") == "Co-founder":
        return "strong"                       # co-authors are always strong
    if p["type"] == "patent" and 0 < p.get("authors", 0) <= 6:
        return "medium"
    return "weak"


# ---- step 11 ----------------------------------------------------------------------------

def name_words(name):
    """A name's words: accents removed, "Last, First" flipped, Lord/Sir/Dr removed."""
    text = norm(name)
    if "," in text:
        last, first = text.split(",", 1)
        text = first + " " + last
    found = [w.strip(".,") for w in text.split()]
    return [w for w in found if w and w not in NAME_TITLES]


def same_person(a, b):
    """Two rows of one investor are the same person if the first name's first 3 letters and the
    surname match; or a surname alone matches a full name; or one name's words are a subset of
    the other's; or they have the same LinkedIn /in/ slug."""
    slug = slug_of(a["az"]["link"])
    if slug and slug == slug_of(b["az"]["link"]):
        return True
    x, y = name_words(a["name"]), name_words(b["name"])
    if not x or not y:
        return False
    if len(x) > 1 and len(y) > 1 and x[0][:3] == y[0][:3] and x[-1] == y[-1]:
        return True
    if (len(x) == 1 and len(y) > 1 and x[0] == y[-1]) or (len(y) == 1 and len(x) > 1 and y[0] == x[-1]):
        return True
    return set(x) <= set(y) or set(y) <= set(x)


def order(p):
    """Strength (strong, medium, weak), then more evidence files, then the person's name."""
    return STRENGTH_ORDER.get(p["az"]["strength"], len(STRENGTH_ORDER)), -len(files_of(p)), p["name"]


def route(passed):
    """Sheet routing for the rows the A-Z check passed. Duplicates per investor, across both
    sheets, are removed; kept is the row with a link, then the stronger, then the one with more
    evidence files. A row marked not checked always goes to Extras and is never removed as a
    duplicate. Returns (warm paths: with a verified link, extras: no link or not checked,
    duplicates: each with "removed")."""
    unchecked = [p for p in passed if p.get("not_checked")]
    best_first = sorted([p for p in passed if not p.get("not_checked")],
                        key=lambda p: (not p["az"]["link"], STRENGTH_ORDER[p["az"]["strength"]],
                                       -len(files_of(p))))
    kept, duplicates = [], []
    for p in best_first:
        twin = next((k for k in kept if k["investor"] == p["investor"] and same_person(k, p)), None)
        if twin:
            duplicates.append(dict(p, removed="duplicate of " + twin["name"]))
        else:
            kept.append(p)
    kept = [p for p in passed if any(p is k for k in kept + unchecked)]      # in the run's order again
    return ([p for p in kept if p["az"]["link"] and not p.get("not_checked")],
            [p for p in kept if not p["az"]["link"] or p.get("not_checked")], duplicates)


def ranks(rows, group):
    """id(row) -> its rank 1..n within its group, in the order of order()."""
    found, counts = {}, {}
    for p in sorted(rows, key=order):
        counts[group(p)] = counts.get(group(p), 0) + 1
        found[id(p)] = counts[group(p)]
    return found


def flags(p):
    said = ["%s: %s" % (agents.NOT_CHECKED, ", ".join(p["not_checked"]))] if p.get("not_checked") else []
    said += [p["check_failed"]] if p.get("check_failed") else []
    said += ["new from raw-file search"] if p.get("source_part") == "raw_search" else []
    said += [p[k] for k in ("note", "link_note") if p.get(k)]
    if p.get("link_removed"):
        said.append("link removed by the deep check: " + p["link_removed"])
    if p["az"]["link"] and slug_of(p["az"]["link"]) != slug_of(p["link"]):
        said.append("link added/changed")
    if p["link"] and not p["az"]["link"]:        # the A-Z check did not verify the engine's link
        said.append("engine link not verified: " + p["link"])
    if p["az"]["strength"] == "weak":
        said.append("weak tie")
    return "; ".join(said)


def sheet_rows(rows, part_rank):
    """The rows of the Warm paths or the Extras sheet, every column filled by its rule."""
    rank = ranks(rows, lambda p: p["investor"])
    filled = []
    for p in sorted(rows, key=lambda p: rank[id(p)]):       # stable: the investors' order stays
        az, keys = p["az"], files_of(p)
        filled.append({
            "investor_name": p["investor"], "firm": p.get("firm", ""), "rank": rank[id(p)],
            "person": p["name"], "linkedin": az["link"], "warm_no_screen": True,
            "evidence_count": len(keys),
            "sources": p.get("tie") or p["type"] if p.get("source_part") == "raw_search" else p["type"],
            "flags": flags(p), "reason": az["reason"],
            "raw_keys": ",".join(key[:16] for key in keys), "linkedin_status": az["link_status"],
            "linkedin_reason": az["link_reason"], "source_part": p.get("source_part", "engine"),
            "part_rank": part_rank[id(p)], "investor_key": slug_of(p["investor_linkedin"]),
            "tie": az["tie"], "personal_relationship": az["personal_relationship"],
            "project": az["project"], "hook": az["hook"], "opener": az["opener"],
            "strength": az["strength"]})
    investors = list(dict.fromkeys(p["investor"] for p in rows))
    return sorted(filled, key=lambda row: investors.index(row["investor_name"]))


def dropped_row(p, reason):
    """A removed row for the Dropped sheet: what the row had, and the reason."""
    keys = files_of(p)
    return {"investor_name": p["investor"], "firm": p.get("firm", ""), "person": p["name"],
            "evidence_count": len(keys) if keys else "", "sources": p.get("type", ""), "reason": reason,
            "raw_keys": ",".join(key[:16] for key in keys),
            "source_part": p.get("source_part", "engine"),
            "investor_key": slug_of(p.get("investor_linkedin", "")),
            "investor": p["investor"], "name": p["name"]}


def error_row(stopped):
    """An investor stopped by an error, listed on the Dropped sheet."""
    return dropped_row({"investor": stopped["investor"], "firm": stopped["firm"], "name": "",
                        "investor_linkedin": stopped["investor_linkedin"]},
                       "investor stopped by an error: " + stopped["error"])


def write_sheet(path, warm, extras, dropped):
    """One spreadsheet, the same columns on each sheet: "Warm paths" (passed, with a verified
    link), "Extras" (passed, no link) and "Dropped" (every removed row and the reason)."""
    part_rank = ranks(warm + extras, lambda p: (p["investor"], p.get("source_part", "engine")))
    book = Workbook()
    book.remove(book.active)
    for title, filled in zip(SHEETS, (sheet_rows(warm, part_rank), sheet_rows(extras, part_rank), dropped)):
        sheet = book.create_sheet(title)
        sheet.append(COLUMNS)
        for row in filled:
            sheet.append([row.get(column, "") for column in COLUMNS])
    book.save(path)
