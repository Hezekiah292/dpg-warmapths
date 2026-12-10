"""Step 1 for a buyer list: the decision makers at the companies that could buy the client's
product, read from a .json, .csv or .xlsx file. Each row needs the person's name (or first and
last name), the company and the person's LinkedIn link; a role or job title is used when it is
there; every other column is kept as it is and comes out again next to the person's warm paths
in the final file."""
import csv
import json
import os
import re

from . import names

FIELDS = {
    "name": ("name", "full name", "decision maker", "decision maker name", "person", "contact",
             "contact name", "lead name", "prospect", "prospect name"),
    "first": ("first name", "firstname", "first", "given name"),
    "last": ("last name", "lastname", "last", "surname", "family name"),
    "firm": ("company", "firm", "company name", "account", "account name", "organization",
             "organisation", "employer", "buyer", "buyer company", "current company"),
    "role": ("role", "title", "job title", "position", "designation", "current title", "current role"),
    "linkedin": ("linkedin", "linkedin url", "linkedin link", "linkedin profile", "linkedin profile url",
                 "profile url", "person linkedin url", "li url", "linkedin profile link"),
}


def header_key(header):
    """A column name in one form: lower case, words only."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", str(header or "").lower()).split())


def read_rows(path):
    """Every row of the file as a dict by its own column names."""
    ending = os.path.splitext(path)[1].lower()
    if ending == ".json":
        with open(path, encoding="utf-8") as f:
            rows = json.load(f)
        return [r for r in rows if isinstance(r, dict)]
    if ending in (".csv", ".tsv", ".txt"):
        with open(path, encoding="utf-8-sig", newline="") as f:
            text = f.read()
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t") if text.strip() else csv.excel
        return list(csv.DictReader(text.splitlines(), dialect=dialect))
    if ending in (".xlsx", ".xlsm"):
        from openpyxl import load_workbook
        sheet = load_workbook(path, read_only=True, data_only=True).worksheets[0]
        lines = [list(r) for r in sheet.iter_rows(values_only=True)]
        if not lines:
            return []
        heads = [str(h).strip() if h is not None else "" for h in lines[0]]
        return [{h: ("" if v is None else v) for h, v in zip(heads, line) if h}
                for line in lines[1:] if any(v not in (None, "") for v in line)]
    raise ValueError("the buyer list must be a .json, .csv or .xlsx file: %s" % path)


def mapped(row):
    """The row as the engine reads it: name, firm (the company), linkedin, role, and "extra"
    (every other column, by its own name)."""
    found, used = {}, set()
    by_key = {header_key(h): h for h in row}
    for field, aliases in FIELDS.items():
        for alias in aliases:
            if alias in by_key and str(row[by_key[alias]] or "").strip():
                found[field] = str(row[by_key[alias]]).strip()
                used.add(by_key[alias])
                break
    if "name" not in found and ("first" in found or "last" in found):
        found["name"] = " ".join(found.get(k, "") for k in ("first", "last")).strip()
    for alias in sum(FIELDS.values(), ()):          # a known column, even empty, is not an extra
        if alias in by_key:
            used.add(by_key[alias])
    extra = {str(h): ("" if v is None else v) for h, v in row.items() if h not in used and str(h).strip()}
    return {"name": found.get("name", ""), "firm": found.get("firm", ""), "linkedin": found.get("linkedin", ""),
            "role": found.get("role", ""), "extra": extra}


def load(path):
    """Step 1: (clean rows, refused rows). A row is tidied first (a title or credential off the
    name, https:// on the link); then it is refused only when its name, company or LinkedIn
    profile link is missing or wrong, or when its LinkedIn link came earlier in the list."""
    clean, refused, seen = [], [], set()
    for row in read_rows(path):
        target = names.tidy_row(mapped(row))
        problem = names.input_problem(target)
        slug = target["linkedin"].rstrip("/").lower().split("/in/")[-1]
        if not problem and slug in seen:
            problem = "the same LinkedIn link is earlier in the list"
        if problem:
            refused.append({"row": dict(row, name=target["name"] or row.get("name", "")), "refused": problem})
            continue
        seen.add(slug)
        clean.append({"name": target["name"], "firm": target["firm"].strip(), "linkedin": target["linkedin"],
                      "role": target["role"], "extra": target["extra"]})
    return clean, refused
