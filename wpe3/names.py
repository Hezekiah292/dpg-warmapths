"""Step 1: clean the input. (The step 4 name review is done by agents, not by code rules.)"""
import re
import unicodedata

TITLES = {"dr", "prof", "professor", "mr", "mrs", "ms", "miss", "sir", "dame", "md", "phd", "mba",
          "jd", "dds", "dvm", "cfa", "cpa", "esq", "msc", "bsc", "meng"}
SUFFIXES = {"jr", "sr", "ii", "iii", "iv"}

LINKEDIN_PROFILE = re.compile(r"https?://([a-z]{2,3}\.)?linkedin\.com/in/[^/\s?#]+/?", re.I)


def norm(text):
    """Lower case, accents removed."""
    flat = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in flat if not unicodedata.combining(c)).lower()


def words(name):
    """The words of a name, lower case, without accents or dots."""
    return [w.strip(".,") for w in norm(name).split() if w.strip(".,")]


# ---- step 1: clean the input -------------------------------------------------------------

def input_problem(row):
    """Why a decision-maker row is refused, or None when it is clean. Rows are tidied first
    (tidy_row): a title or a credential is taken off the name, a link gets its https://."""
    name, firm, link = (str(row.get(k) or "").strip() for k in ("name", "firm", "linkedin"))
    if not name or not firm or not link:
        return "empty field"
    if any(w in TITLES for w in words(name)) or re.search(r"[,()\d]", name):
        return "name has a title or extra characters"
    if "http" in name.lower() or "http" in firm.lower() or not LINKEDIN_PROFILE.fullmatch(link):
        return "extra links or not one LinkedIn profile link"
    return None


def tidy_name(name):
    """A name with its titles, credentials and bracketed parts taken off: "Dr. Jane Doe, PhD
    (she/her)" -> "Jane Doe"; "Doe, Jane" -> "Jane Doe". Never a guess: what is left is as written."""
    name = re.sub(r"\([^)]*\)", " ", str(name or ""))
    head, _, tail = name.partition(",")
    tail_words = tail.replace(",", " ").split()
    suffix = [w for w in tail_words if w.strip(".").lower() in SUFFIXES]
    if tail_words and len(head.split()) == 1 and not suffix:
        name = tail.replace(",", " ") + " " + head   # "Doe, Jane" -> "Jane Doe"
    elif tail_words:
        name = " ".join([head] + suffix)             # "Jane Doe, PhD" / "Jane Doe, VP Sales" -> "Jane Doe"
    kept = [w for w in name.split() if w.strip(".").lower() not in TITLES]
    return " ".join(kept).strip()


def tidy_link(link):
    """A LinkedIn profile link in one form: https://, no query, no tracking part."""
    link = str(link or "").strip()
    if link and not link.lower().startswith("http") and "linkedin.com/in/" in link.lower():
        link = "https://" + link.lstrip("/")
    return re.split(r"[?#]", link)[0]


def tidy_row(row):
    """The row with a tidied name and link; the other fields as given."""
    return dict(row, name=tidy_name(row.get("name")), linkedin=tidy_link(row.get("linkedin")))
