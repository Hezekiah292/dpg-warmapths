"""Step 3: read people straight from replies. Names come only from structured fields:
recommendations, author lists, inventor lists, "co-founded with" and team lists."""
import json
import re

from .names import norm

FIELD_KEYS = {
    "author": {"authors", "author", "coauthors", "otherauthors"},
    "inventor": {"inventors", "inventor", "coinventors"},
    "cofounder": {"cofounders", "founders", "cofoundedwith"},
    "team": {"team", "teammembers", "members", "teamlist"},
}
LIST_LIMIT = 300         # a written list is read up to this many characters
CUT = re.compile(r"…|\.\.\.")
SENTENCE_END = re.compile(r"(?<=[^\W\d_]{2})[.!?](?=\s|$)")     # not the dot of an initial
UNCOUNTED = re.compile(r"(?i)\bet al\b|\band others\b")
LABELS = re.compile(
    r"(?i)\b(co-?authors?|authors?|co-?inventors?|inventors?|team members?|team)\s*:\s*"
    r"([^\n]{3,%d})" % LIST_LIMIT)
LABEL_FIELD = {"author": "author", "invent": "inventor", "team": "team"}
COFOUNDED = re.compile(r"(?i)\bco-?founded\s+(?:([^.,;\n]{1,60}?)\s+)?with\s+([^;\n]{3,200})")
CAPITAL_WORDS = re.compile(r"(?:[^\W\d_a-z][\w.'’-]*)(?:\s+[^\W\d_a-z][\w.'’-]*)*")
ABOUT_KEYS = ("issuer", "issuedBy", "associatedWith", "description")   # what an entry says of itself
ENTRY_KINDS = {"publications": "paper", "patents": "patent", "projects": "project",
               "honorsAndAwards": "award"}


def slug_of(link):
    """The profile slug of a LinkedIn link, lower case."""
    m = re.search(r"linkedin\.com/in/([^/?#\s]+)", link or "", re.I)
    return m.group(1).lower() if m else ""


def dicts_in(data):
    """Every dict inside a reply, outermost first."""
    if isinstance(data, dict):
        yield data
        for value in data.values():
            yield from dicts_in(value)
    elif isinstance(data, list):
        for value in data:
            yield from dicts_in(value)


def strings_in(data):
    if isinstance(data, str):
        yield data
    elif isinstance(data, dict):
        for value in data.values():
            yield from strings_in(value)
    elif isinstance(data, list):
        for value in data:
            yield from strings_in(value)


def strings_with_item(data, item=None):
    """Every string in a reply, with the result item (the nearest dict) that holds it."""
    if isinstance(data, str):
        yield data, item
    elif isinstance(data, dict):
        for value in data.values():
            yield from strings_with_item(value, data)
    elif isinstance(data, list):
        for value in data:
            yield from strings_with_item(value, item)


# ---- step 2: the target's profile ------------------------------------------------------

def first_last_companies(output):
    """From the anyapi profile reply: first name, last name, current company links or names."""
    for d in dicts_in(output):
        if isinstance(d.get("firstName"), str) and isinstance(d.get("lastName"), str):
            current = d.get("currentPosition") or d.get("currentPositions") or []
            texts = list(strings_in(current))
            links = [t for t in texts if "linkedin.com/company/" in t]
            names = [c.get("companyName") for c in dicts_in(current)
                     if isinstance(c.get("companyName"), str)]
            return d["firstName"], d["lastName"], links or names
    return None


def own_profile(output, target_link):
    """Only the profile whose link is the target's own is read."""
    for d in dicts_in(output):
        if isinstance(d.get("linkedinUrl"), str) and slug_of(d["linkedinUrl"]) == slug_of(target_link):
            return d
    return None


WORK_HISTORY = 12        # past and current jobs given to the search agent


def work_history(profile):
    """The decision maker's jobs from their own profile, as the reply writes them: company,
    title and dates, newest first; at most WORK_HISTORY. Nothing is filled in."""
    jobs = []
    for job in (profile or {}).get("experience") or []:
        if not isinstance(job, dict):
            continue
        company = job.get("companyName") or job.get("company") or ""
        title = job.get("position") or job.get("title") or ""
        dates = job.get("duration") or job.get("dateRange") or " - ".join(
            str(job[k].get("text") or job[k].get("year") or "") if isinstance(job.get(k), dict) else str(job.get(k) or "")
            for k in ("startDate", "endDate") if job.get(k))
        if isinstance(company, str) and company.strip():
            jobs.append({"company": company.strip(), "title": title.strip() if isinstance(title, str) else "",
                         "dates": dates.strip() if isinstance(dates, str) else ""})
    return jobs[:WORK_HISTORY]


def recommendations(profile):
    """Giver's or receiver's name, link and quote, straight from the reply."""
    found = []
    for key, who in (("receivedRecommendations", "givenBy"), ("givenRecommendations", "givenTo")):
        for rec in profile.get(key) or []:
            if isinstance(rec, dict) and isinstance(rec.get(who), str):
                quote = rec.get("description") or rec.get("text") or ""
                link = rec.get(who + "Link")
                found.append({"name": rec[who].strip(), "link": link if isinstance(link, str) else "",
                              "quote": quote if isinstance(quote, str) else "",
                              "wrote": "person" if who == "givenBy" else "target",
                              "around": json.dumps(rec, ensure_ascii=False)})
    return found


def entries(profile):
    """The profile's papers, patents, projects and awards."""
    found = []
    for key, kind in ENTRY_KINDS.items():
        for item in profile.get(key) or []:
            if not isinstance(item, dict) or not isinstance(item.get("title"), str):
                continue
            published = item.get("publishedAt") if isinstance(item.get("publishedAt"), str) else ""
            date = item.get("publishedDate") if isinstance(item.get("publishedDate"), dict) else {}
            about = [item[k].strip() for k in ABOUT_KEYS if isinstance(item.get(k), str)
                     and item[k].strip() and not item[k].strip().startswith("http")]
            found.append({"kind": kind, "title": item["title"].strip(), "about": " ".join(about),
                          "journal": published.split("·")[0].strip(),
                          "year": str(date.get("year") or ""),
                          "number": str(item.get("number") or "")})
    return found


# ---- names from structured fields --------------------------------------------------------

def listed_names(output, target):
    """Names in author lists, inventor lists, team lists and "co-founded with".
    Returns dicts: found (the name as written), field, size (of its list; 0 when the list is
    cut short or says "et al", so its size is unknown), company, domain, and around (the
    result item the list sits in)."""
    found = []
    for d in dicts_in(output):
        for key, value in d.items():
            field = _field_of(key)
            if field:
                around = json.dumps(d, ensure_ascii=False)
                items, whole = _names_of(value)
                found += [_hit(i["name"], field, len(items) if whole else 0, around,
                               i["company"], i["domain"]) for i in items]
    for text, item in strings_with_item(output):
        around = json.dumps(item, ensure_ascii=False) if item is not None else text
        for m in LABELS.finditer(text):
            field = next(f for start, f in LABEL_FIELD.items() if start in m.group(1).lower())
            listed, whole = _split(m.group(2))
            found += [_hit(n, field, len(listed) if whole else 0, around) for n in listed]
        for m in COFOUNDED.finditer(text):
            if _target_did_it(text, m.start(), target):
                listed, _ = _split(m.group(2))
                found += [_hit(n, "cofounder", 0, around, (m.group(1) or "").strip()) for n in listed]
    return found


def _target_did_it(text, at, target):
    """Is the target's name in the same sentence, before "co-founded"?"""
    sentence = re.split(r"[.!?\n]\s", text[:at])[-1]
    said = set(re.findall(r"[^\W\d_]+", norm(sentence)))
    parts = [w for w in re.findall(r"[^\W\d_]+", norm(target)) if len(w) > 1]
    return bool(parts) and all(w in said for w in parts)


def _hit(found, field, size, around, company="", domain=""):
    return {"found": found, "field": field, "size": size, "around": around, "company": company,
            "domain": domain}


def _field_of(key):
    bare = re.sub(r"[^a-z]", "", str(key).lower())
    return next((field for field, keys in FIELD_KEYS.items() if bare in keys), None)


def _names_of(value):
    """A structured list -> (items, whole). Items are strings, or dicts with a name and maybe
    a company and a domain. `whole` is False when the list is cut short or says "et al"."""
    if isinstance(value, str):
        listed, whole = _split(value)
        return [{"name": n, "company": "", "domain": ""} for n in listed], whole
    items, whole = [], True
    for item in value if isinstance(value, list) else []:
        given = item if isinstance(item, dict) else {"name": item}
        name, company, domain = (given.get(k) if isinstance(given.get(k), str) else ""
                                 for k in ("name", "company", "domain"))
        if not name.strip():
            continue
        if CUT.search(name) or UNCOUNTED.search(name):
            whole = False                     # a cut or "et al" item is not a name
        else:
            items.append({"name": name.strip(), "company": company.strip(), "domain": domain.strip()})
    return items, whole


def _split(text):
    """A written list -> (names, whole). The list ends at the end of its sentence. Each name is
    a piece's leading run of capitalized words. A piece cut by "…" or by the length limit is
    dropped, never completed; `whole` is then False, as it is for "et al"."""
    end = SENTENCE_END.search(text)
    hit_limit = not end and len(text) >= LIST_LIMIT
    text = text[:end.start()] if end else text
    cut = CUT.search(text)
    whole = not (cut or hit_limit or UNCOUNTED.search(text))
    if cut or hit_limit:
        text = text[:cut.start()] if cut else text
        text = text[:max(text.rfind(","), text.rfind(";"), 0)]      # drop the cut last piece
    listed = []
    for piece in re.split(r"[,;&]|\band\b", text):
        m = CAPITAL_WORDS.match(piece.strip())
        if m:
            listed.append(m.group(0))
    return listed, whole


# ---- step 7: the pages to read -----------------------------------------------------------

def page_links(output, target, title=""):
    """The links of the search hits that name the target, or (with a title) the hits whose
    own text holds every word of the profile entry's title."""
    if title:
        words = {w for w in re.findall(r"[^\W\d_]+", norm(title)) if len(w) > 3}
        if len(words) < 3:
            return []                            # too short a title to tell its pages apart
    parts = [w for w in re.findall(r"[^\W\d_]+", norm(target)) if len(w) > 1]
    found = []
    for d in dicts_in(output):
        link = next((d[k] for k in ("link", "url", "href")
                     if isinstance(d.get(k), str) and d[k].startswith("http")), None)
        text = " ".join(v for v in d.values() if isinstance(v, str))
        said = set(re.findall(r"[^\W\d_]+", norm(text.replace(link or "", ""))))
        hit = (len(words & said) * 10 >= len(words) * 7) if title else (parts and all(w in said for w in parts))
        if link and hit and link not in found:
            found.append(link)
    return found
