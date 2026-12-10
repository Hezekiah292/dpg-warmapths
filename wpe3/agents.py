"""Agent tasks: the engine writes batch files under <out>/agent_tasks/<step>/, pauses, and
continues when every batch has its verdict file. The agents are started by launcher.Launcher
(the on_written hook), or elsewhere with --agents-outside; a stalled one is replaced (see
AgentTasks)."""
import hashlib
import json
import os
import time
import urllib.parse

from .links import LINK, canonical_of, links_in
from .names import norm
from .people import slug_of, strings_in

AGENTS = 20              # a step's items are split over up to 20 agents, one batch each
LOOK_EVERY = 5           # seconds between looks for the verdict files
STALL_SECONDS = 1200     # a batch whose verdict file has not appeared or grown for 20 minutes is stalled
AS_YOU_GO = "Write your verdict file after each item, not only at the end."     # in every task text
REPLACEMENTS = 3         # a stalled batch is issued again for a fresh agent up to 3 times

BUYER = ("The target is a decision maker at a company that could buy the client's product (target, "
         "with company and role where given). A warm path is a real person with a real tie to the "
         "target who could introduce the client. ")
NAME_REVIEW = BUYER + (
    'Name review. There are two kinds of item. An item of kind "name" is a name code read from '
    "a structured list: read its reply text (the full reply is in reply_file). Delete junk: "
    "anything that is not one real person tied to the target, and the target's own name. "
    "Expand initials to the full name only from the reply text; never guess. Confirm the tie to "
    "the target with an exact quote copied from one field of the reply. Verdict: "
    '{"id", "verdict": "keep" or "delete", "name": the full name (keep), "quote": the exact '
    'quote (keep), "reason": why (delete)}. An item of kind "reply" is the full text of one '
    "reply: pull from it the names of the real people tied to the target yourself, each as it "
    "is written in the reply and each with an exact quote copied from one field of the reply. "
    "Also pull, for a reply about one of the target's profile entries (entry), the people "
    'the entry is about, dedicated to or published by (tie "subject"), and who gave, judged or '
    'funded the award or fellowship (tie "award"). '
    'Never the target, never a guess. Verdict: {"id", "names": [{"name", "quote", "tie": '
    '"author", "inventor", "cofounder", "team" (a current or former colleague at the same company), '
    '"subject" or "award", "company": the company as the reply writes '
    "it (cofounder or team)}]}; an empty list when the reply names nobody. For a co-author or "
    "co-inventor, in both kinds of item, go deep on the actual authoring and add to the verdict, "
    'each copied from the reply text: "title" (the paper or patent title), "journal" and "year" '
    '(paper) or "number" (patent), and "part" (the person\'s part in it, e.g. co-first author, '
    "corresponding author). Leave out what the reply does not say; never guess. A co-author or "
    "co-inventor from a reply with no entry needs the title, or the row is dropped.")
AUTHORING = ("title", "journal", "year", "number", "part")
SEARCHES = BUYER + (
    "For each target, write what to search to find people tied to them: current and former "
    "colleagues at each company in work_history (the target's past jobs, with their dates: the "
    "people who worked there at the same time), co-founders, board and advisory board colleagues, "
    "people who spoke with them at events, on panels or podcasts, co-authors, and the people "
    "named with them in press releases or case studies. Use the target's name with the company "
    "and role. Write 4 to 12 searches. The engine runs each search on Google, AI Overview, AI "
    "Mode and DuckDuckGo, and adds YouTube search, industry site searches and page reads itself. "
    'Never put a search in quotes. Verdict per item: {"id", "searches": [text, ...]}.')
FINAL_CHECK = BUYER + (
    "Final check %d of 2, by an agent that did not do the other check. Check every row against "
    "its saved replies (reply_files): the name is one real person's full name; it is not the "
    "target; one saved reply contains both the person's and the target's names; the link is "
    "this person's and came from the reply, step 5 or step 6 (link_from); it is not a duplicate "
    'of another row of the same target. An entry-type row (tie "subject" or "award") passes the '
    "both-names-in-one-reply rule when the reply is about that entry: the entry title "
    '(entry_title) is in it. Verdict per item: {"id", "verdict": "keep" or '
    '"remove", "reason": why (remove)}.')
DEEP_CHECK = BUYER + (
    "Deep check, by a Fable agent. Each row failed one of the two final checks (failed_check). "
    "From the raw files (reply_files), decide DROP_ROW (no real tie to the target), "
    "REMOVE_LINK (the tie is real but the link is wrong or unproven) or KEEP, with a quote "
    'copied from the raw files. Verdict per item: {"id", "verdict": "DROP_ROW", "REMOVE_LINK" '
    'or "KEEP", "quote"}.')
TIES = ("author", "inventor", "cofounder", "team", "subject", "award")
QUOTE_LIMIT = 300        # a quote of the deep search or the A-Z check is at most 300 characters
DEEP_STEP, AZ_STEP = "step8b_deep_search", "step9_az_check"
DEEP_TIES = TIES + ("recommendation",)
DEEP_SEARCH = BUYER + (
    "Raw-file deep search. Each item is one saved reply of this run (file: read it; its text is "
    "not in the batch) with the targets it was asked for (targets), each with their current warm "
    "paths (warm_paths: name and linkedin). For each saved reply: (a) MISSED warm paths: real "
    "people tied to the target: current or former colleague at the same company at the same "
    "time, co-founder, board or advisory board colleague, co-author, co-inventor, "
    "wrote/received a LinkedIn recommendation, people a target's profile entry "
    "is about, or who gave the award, not already a warm path for that target "
    '(case/accent-insensitive, middle initials, "Last, First"). The tie is shown by text '
    "mentioning both the person and the target (or the target's own profile/entry). Give an "
    "exact quote (at most 300 characters) and the file. At the moment you find the name, also "
    "find that person's linkedin.com/in/ link in the file and quote it (link, link_quote). "
    "Never the target, "
    "journalists/interviewers, people whose only tie is selling to or pitching the company, guesses. "
    "(b) LINKEDIN LINKS for "
    "warm paths without a link and for missed people: a linkedin.com/in/ URL in the file that "
    "clearly belongs to that person (name fields match, recommendation givenBy/link, or search "
    "result title = name AND right company/context). Quote and file. Never a namesake; skip if "
    'unsure. Verdict per item: {"id", "missed": [{"target", "name", "tie", "quote", "file", '
    '"link", "link_quote"}], "links": [{"target", "name", "link", "quote", "file"}]}; "tie" '
    'is one of "author", "inventor", "cofounder", "team", "recommendation", "subject" (the '
    'entry is about the person) or "award" (the person gave the award); "link" and '
    '"link_quote" of a missed person are left out or empty when the file has no link for '
    'them; a missed person may also carry, each copied from the file and left out when the '
    'file does not say: "company" (cofounder or team), "title", "journal", "year", "number" '
    'and "part" (author or inventor); empty lists when the reply gives nothing. The verdict '
    "file is "
    '{"agent_id": your own id, "verdicts": [...]}. The engine checks: quotes and links are '
    "verbatim (whitespace aside) in the cited file; links only for current warm paths without "
    "a link.")
AZ_CHECK = BUYER + (
    "Final A-Z check, by an agent that did not do the raw-file deep search. For each row check "
    "the raw files (reply_files; every saved reply of the run is in raw_folder): 1. TRUE only "
    "if the person is a real, living, contactable individual (not an organisation, "
    "historical/deceased figure, journalist who merely wrote about the target, someone merely "
    "tagged/thanked, a salesperson or vendor whose only tie is selling to or pitching the company) "
    "AND a raw file shows a "
    "concrete tie (current or former colleague at the same company with overlapping time, "
    "co-founder, board or advisory board colleague, co-author/co-inventor on the same work, "
    "wrote/received a recommendation, spoke together at an event, panel or podcast, "
    "family/close personal relationship stated, gave the target an award); else FALSE with "
    "reason. 2. evidence_quote (at most 300 characters, verbatim) and evidence_file, required "
    "for TRUE. 3. link: the current link (link) or a candidate link (candidate_links) only if a "
    "raw file clearly ties it to THIS person, never any other link; output link, link_status (verified, none or "
    "rejected), link_reason, link_quote, link_file. 4. For TRUE: tie, personal_relationship, "
    'project, hook, opener (one sentence to the warm path, starting "I saw " + a specific thing '
    "from the raw files about them and the target, then that the client would value an intro to "
    "the target at their company, about what the client offers (pitch) when it is given), "
    'strength ("strong" = current or former direct colleague with overlapping time, co-founder, '
    "board colleague, wrote/received a recommendation, family, co-author/co-inventor, entry tie; "
    '"medium" = the same company with overlap unclear, spoke together at an event, panel or '
    'podcast, the same association; "weak" = otherwise). Entry ties (subject/award) are '
    '"strong" per the user. An entry-type row (tie "subject" or '
    '"award") passes the both-names-in-one-reply rule when the reply is about that entry: the '
    "entry title (entry_title) is in it. Verdict per item: "
    '{"id", "verdict": "TRUE" or "FALSE", "reason", "evidence_quote", "evidence_file", "link", '
    '"link_status", "link_reason", "link_quote", "link_file", "tie", "personal_relationship", '
    '"project", "hook", "opener", "strength"}. The verdict file is {"agent_id": your own id, '
    '"verdicts": [...]}; an agent_id that is in a deep-search verdict file is refused. The '
    "engine checks: a TRUE evidence_quote is verbatim (whitespace aside) in evidence_file; "
    "a verified link is the row's link or one of its candidate_links, and never one of its "
    "rejected_links (the same-person check found a namesake); link_quote is verbatim "
    "in link_file and contains the /in/ slug or the person's name.")
LINK_STATUS = ("verified", "none", "rejected")
STRENGTHS = ("strong", "medium", "weak")


def review_verdict(v, item):
    return pulled_verdict(v, item) if item.get("kind") == "reply" else name_verdict(v, item)


def pulled_verdict(v, item):
    """Complete when every name the agent pulled from the reply has its tie, and its name, its
    quote and any company are really in that reply."""
    if not isinstance(v.get("names"), list):
        return False
    reply = reply_words(item)
    for n in v["names"]:
        if not isinstance(n, dict) or n.get("tie") not in TIES or not isinstance(n.get("company", ""), str):
            return False
        if not all(isinstance(n.get(k), str) and n[k].strip() and flat(n[k]) in reply
                   for k in ("name", "quote")):
            return False
        if flat(n.get("company", "")) not in reply or not authoring_in(n, reply):
            return False
    return True


def authoring_in(v, reply):
    """Every authoring fact the agent gives (title, journal, year, number, part) is text that
    is really in the reply."""
    return all(isinstance(v[k], str) and flat(v[k]) in reply for k in AUTHORING if k in v)


def name_verdict(v, item):
    """Complete when a delete has its reason, and a keep has a name and a quote that are really
    in the item's reply: the quote as written, and a changed name (expanded initials) too."""
    if v.get("verdict") == "delete":
        return isinstance(v.get("reason"), str)
    if v.get("verdict") != "keep" or not all(
            isinstance(v.get(k), str) and v[k].strip() for k in ("name", "quote")):
        return False
    reply = reply_words(item)
    changed = flat(v["name"]) != flat(item["name_as_found"])
    return (flat(v["quote"]) in reply and (not changed or flat(v["name"]) in reply)
            and authoring_in(v, reply))


def flat(text):
    """Whitespace and case aside."""
    return " ".join(text.lower().split())


def reply_words(item):
    """The words of the item's replies: its reply text and every string of its reply files."""
    texts = [item.get("reply_text") or ""]
    for path in item.get("reply_files") or [item.get("reply_file")]:
        try:
            with open(path, encoding="utf-8") as f:
                texts += strings_in(json.load(f).get("reply"))
        except (TypeError, OSError, ValueError, AttributeError):
            pass
    texts += [t for text in list(texts) if text[:1] in "{[" for t in decoded(text)]
    return flat(" ".join(texts))


def decoded(text):
    try:
        return list(strings_in(json.loads(text)))
    except ValueError:
        return []


def searches_verdict(v, item):
    return isinstance(v.get("searches"), list) and all(isinstance(q, str) for q in v["searches"])


def check_verdict(v, item):
    return v.get("verdict") == "keep" or (v.get("verdict") == "remove" and isinstance(v.get("reason"), str))


def deep_verdict(v, item):
    """One of the three verdicts, with a quote that is really in the row's raw files."""
    quote = v.get("quote")
    return (v.get("verdict") in ("DROP_ROW", "REMOVE_LINK", "KEEP") and isinstance(quote, str)
            and bool(quote.strip()) and flat(quote) in reply_words(item))


def squash(text):
    """Whitespace aside; case and every other character as written."""
    return " ".join(text.split())


def file_words(path):
    """A raw file as written and as its decoded strings, whitespace aside; "" when unread."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except (TypeError, OSError, ValueError):
        return ""
    texts = [raw]
    try:
        texts += strings_in(json.loads(raw))
    except ValueError:
        pass
    texts += [t for text in list(texts[1:]) if text[:1] in "{[" for t in decoded(text)]
    return squash(" ".join(texts))


def verbatim(quote, path):
    """A quote of at most 300 characters that is in the file as written, whitespace aside."""
    return (isinstance(quote, str) and bool(quote.strip()) and len(quote) <= QUOTE_LIMIT
            and squash(quote) in file_words(path))


def link_verbatim(link, path):
    """A linkedin.com/in/ link that is in the file as written, and whole: not the start of a
    longer link there."""
    if not isinstance(link, str) or not LINK.search(link):
        return False
    words = file_words(path)
    return squash(link) in words and canonical_of(link).lower() in links_in(words)


def deep_search_verdict(v, item):
    """Complete when every quote and link is verbatim in the item's file, every missed person
    has an target of the item and a tie, and every link is for a current warm path of that
    target that has no link."""
    if not all(isinstance(v.get(k), list) and all(isinstance(x, dict) for x in v[k])
               for k in ("missed", "links")):
        return False
    path = item["file"]
    targets = {i["target"]: i for i in item["targets"]}

    def cited(x):
        return (x.get("target") in targets and isinstance(x.get("name"), str)
                and bool(x["name"].strip()) and isinstance(x.get("file"), str)
                and os.path.basename(x["file"]) == os.path.basename(path)
                and verbatim(x.get("quote"), path))
    for m in v["missed"]:
        if not cited(m) or m.get("tie") not in DEEP_TIES or flat(norm(m["name"])) == flat(norm(m["target"])):
            return False
        if m.get("link") and not (link_verbatim(m["link"], path) and verbatim(m.get("link_quote"), path)):
            return False
        if not all(isinstance(m[k], str) and squash(m[k]) in file_words(path)
                   for k in ("company",) + AUTHORING if k in m):
            return False
    for found in v["links"]:
        if not cited(found) or not link_verbatim(found.get("link"), path):
            return False
        open_names = {flat(norm(w["name"])) for w in targets[found["target"]]["warm_paths"]
                      if not w["linkedin"]}
        if flat(norm(found["name"])) not in open_names:
            return False
    return True


def az_file(path, item):
    """The raw file an A-Z verdict cites: one of the row's files or a saved reply in the raw
    folder, given as a path or as its file name; None when it is neither."""
    if not isinstance(path, str) or not path.strip():
        return None
    name = os.path.basename(path)
    for known in item["reply_files"]:
        if path == known or path == os.path.basename(known):
            return known
    inside = os.path.join(item["raw_folder"], name)
    if path in (name, inside) and name.endswith(".json") and os.path.isfile(inside):
        return inside
    return None


def az_verdict(v, item):
    """FALSE needs its reason. TRUE needs an evidence quote that is verbatim in its evidence
    file, the outreach columns, a strength, and a link status; a verified link needs a quote
    that is verbatim in its link file and holds the link's /in/ slug or the person's name, and
    it must be the row's own link or one of its candidates, and never a rejected link."""
    if v.get("verdict") == "FALSE":
        return isinstance(v.get("reason"), str) and bool(v["reason"].strip())
    if v.get("verdict") != "TRUE" or not isinstance(v.get("reason", ""), str):
        return False
    evidence = az_file(v.get("evidence_file"), item)
    if not evidence or not verbatim(v.get("evidence_quote"), evidence):
        return False
    if not all(isinstance(v.get(k), str) and v[k].strip() for k in ("tie", "hook", "opener", "strength")):
        return False
    if not all(isinstance(v.get(k, ""), str) for k in ("personal_relationship", "project", "link_reason")):
        return False
    if not v["opener"].startswith("I saw ") or v["strength"].strip().lower() not in STRENGTHS:
        return False
    if v.get("link_status") not in LINK_STATUS:
        return False
    if v["link_status"] != "verified":
        return True
    own = {slug_of(link) for link in [item.get("link")] + list(item.get("candidate_links", [])) if link}
    own -= {slug_of(link) for link in item.get("rejected_links", [])}    # a namesake's link: never
    if slug_of(v.get("link") if isinstance(v.get("link"), str) else "") not in own:
        return False                          # only the row's own link or one of its candidates
    link_file = az_file(v.get("link_file"), item)
    if not link_file or not link_verbatim(v.get("link"), link_file) or not verbatim(v.get("link_quote"), link_file):
        return False
    quote = flat(norm(urllib.parse.unquote(v["link_quote"])))
    slug = norm(urllib.parse.unquote(slug_of(v["link"])))    # an accented slug matches as written or encoded
    return slug in quote or any(
        flat(norm(item[k])) in quote for k in ("name", "name_as_found") if item.get(k))


NOT_CHECKED = "not checked"


def no_review(item):
    """Name review nobody did: a name code read is kept as it was found, marked not checked;
    an unread reply gives no names (there is no row yet to keep)."""
    if item.get("kind") == "reply":
        return {"names": [], "not_checked": True}
    return {"verdict": "keep", "not_checked": True}


def no_searches(item):
    return {"searches": [], "not_checked": True}


def no_check(item):
    return {"verdict": "keep", "not_checked": True}


def no_deep_check(item):
    return {"verdict": "KEEP", "quote": "", "not_checked": True}


def no_finding(item):
    return {"missed": [], "links": [], "not_checked": True}


def no_az(item):
    return {"not_checked": True}


def as_text(batch):
    return json.dumps(batch, ensure_ascii=False, indent=1, sort_keys=True)


def item_key(item):
    """What an item's verdict is kept under: its own "key", or else its content without its
    id, so a renumbered item keeps its verdict and a changed one is asked again."""
    if item.get("key"):
        return str(item["key"])
    content = {k: v for k, v in item.items() if k != "id"}
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


class AgentTasks:
    """The bell does not end agent work, and there is no time limit for a batch. Instead every
    batch is watched: when its verdict file has not appeared or grown for STALL_SECONDS, the
    agent is taken as stalled and the batch is issued again for a fresh agent (a new task file
    with the items that still have no valid verdict; the verdicts already written are kept).
    After REPLACEMENTS replacements of one batch, its items that still have no valid verdict
    get the step's `missing` verdict ("not checked"), logged; no wait is endless. Every valid
    verdict is kept per item under <out>/agent_verdicts/<step>/, so after a restart only the
    items that are new or changed are asked again.

    How a replacement agent is started: AgentTasks itself starts no agent. It (1) writes the new task
    file batch_NN_X_rK.json next to the stalled one, in the same form (step, instructions,
    items) plus "replaces" and "replacement"; (2) prints and logs "agent stalled, replaced"
    with that file's path; (3) calls `on_written(step, folder)` again, when one is given.
    The launcher (launcher.Launcher, the usual on_written) starts one fresh agent for every
    task file in <out>/agent_tasks/<step>/ that has no complete <task>.verdict.json yet. While
    the launcher says a batch's task file is waiting for its agent or its agent is running
    (on_written.busy), the batch is not stalled."""

    def __init__(self, out, say, sleep=time.sleep, on_written=None, now=time.time, log=None):
        self.folder = os.path.join(out, "agent_tasks")
        self.kept = os.path.join(out, "agent_verdicts")
        self.say, self.sleep, self.now = say, sleep, now
        self.log = log or (lambda event, **facts: None)
        self.on_written = on_written or (lambda step, folder: None)

    def write(self, step, instructions, items, agents=AGENTS):
        """Write the step's batch files; return the batches to wait for. Every task text
        ends with AS_YOU_GO, so a working agent's verdict file grows and is not taken as stalled."""
        instructions = instructions + " " + AS_YOU_GO
        folder = os.path.join(self.folder, step)
        count = min(agents, len(items))
        if count:
            os.makedirs(folder, exist_ok=True)
        waiting = []
        for n in range(count):
            batch = {"step": step, "instructions": instructions, "items": items[n::count]}
            name = "batch_%02d_%s" % (n + 1, hashlib.sha256(as_text(batch).encode()).hexdigest()[:8])
            with open(os.path.join(folder, name + ".json"), "w", encoding="utf-8") as f:
                f.write(as_text(batch))
            waiting.append({"step": step, "instructions": instructions, "items": batch["items"],
                            "name": name, "folder": folder, "replaced": 0, "size": 0,
                            "since": self.now(), "paths": [os.path.join(folder, name + ".verdict.json")]})
        if waiting:
            self.say("Agent task %s: %d batch files in %s. For each batch_NN_X.json write "
                     "batch_NN_X.verdict.json: {\"verdicts\": [...]}." % (step, count, folder))
            self.on_written(step, folder)
        return waiting

    def verdicts(self, waiting, valid, refused_agents=None, missing=None, step=None):
        """Pause until every batch has a valid verdict for each of its items; return the
        verdicts by item id. A stalled batch is issued again for a fresh agent, up to
        REPLACEMENTS times; after that an item with no valid verdict gets `missing(item)`,
        which is logged and not kept. With `refused_agents` (a set, maybe empty) every verdict
        file must carry its "agent_id", and one in the set is refused. With `step`, each
        valid verdict is kept per item."""
        by_id, told = {}, set()
        for batch in waiting:                     # the watch starts with the wait
            batch["since"] = self.now()
        while waiting:
            still = []
            for batch in waiting:
                wrong = None
                for path in batch["paths"]:              # a replaced agent's late work counts too
                    good, bad, agent = read_batch(path, batch["items"], valid, refused_agents)
                    for item in batch["items"]:
                        if item["id"] in good and item["id"] not in by_id:
                            by_id[item["id"]] = good[item["id"]]
                            if step:
                                self.keep(step, item, good[item["id"]], agent)
                    wrong = bad if path == batch["paths"][-1] else wrong
                left = [item for item in batch["items"] if item["id"] not in by_id]
                if not left:
                    continue
                if wrong and batch["paths"][-1] not in told:      # once: the file grows item by item
                    told.add(batch["paths"][-1])
                    self.say("%s: %s. Waiting for the rest." % (batch["paths"][-1], wrong))
                if not self.stalled(batch):
                    still.append(batch)
                elif batch["replaced"] < REPLACEMENTS:
                    self.replace(batch, left)
                    still.append(batch)
                else:
                    for item in left:
                        by_id[item["id"]] = dict(self.missed(missing, item, batch, wrong), id=item["id"])
            waiting = still
            if waiting:
                self.sleep(LOOK_EVERY)
        return by_id

    def stalled(self, batch):
        """Has the batch's verdict file not appeared or grown for STALL_SECONDS? The time
        counts from when the wait for the batch started, it was issued again, or its file
        last grew."""
        size = sum(os.path.getsize(path) + 1 for path in batch["paths"] if os.path.exists(path))
        if size > batch["size"]:
            batch["size"], batch["since"] = size, self.now()
        busy = getattr(self.on_written, "busy", None)
        if busy and busy(batch["paths"][-1][:-len(".verdict.json")] + ".json"):
            batch["since"] = self.now()           # waiting for its agent, or its agent is working
            return False
        return self.now() - batch["since"] >= STALL_SECONDS

    def replace(self, batch, left):
        """Issue the batch again for a fresh agent: a new task file with the items that still
        have no valid verdict. The stalled agent's verdict file stays and is still read."""
        batch["replaced"] += 1
        name = "%s_r%d" % (batch["name"], batch["replaced"])
        task = os.path.join(batch["folder"], name + ".json")
        with open(task, "w", encoding="utf-8") as f:
            f.write(as_text({"step": batch["step"], "instructions": batch["instructions"], "items": left,
                             "replaces": batch["name"] + ".json", "replacement": batch["replaced"]}))
        batch["paths"].append(os.path.join(batch["folder"], name + ".verdict.json"))
        batch["since"] = self.now()
        self.log("agent stalled, replaced", step=batch["step"], batch=batch["name"], task=task,
                 replacement=batch["replaced"], items=[item["id"] for item in left])
        self.say("agent stalled, replaced: no verdict file appeared or grew for %d minutes for %s. "
                 "Replacement %d of %d: a fresh agent takes the task file %s and writes %s."
                 % (STALL_SECONDS // 60, batch["name"], batch["replaced"], REPLACEMENTS, task,
                    batch["paths"][-1]))
        self.on_written(batch["step"], batch["folder"])

    def missed(self, missing, item, batch, wrong):
        """The verdict of an item no agent checked, after every replacement; logged and said."""
        why = "%s after %d replacements of a stalled agent" % (wrong or "no verdict file", REPLACEMENTS)
        if missing is None:
            raise TimeoutError("%s: no valid verdict for item %s: %s" % (batch["name"], item["id"], why))
        self.log("agent verdict missing: not checked", step=batch["step"], item=item["id"],
                 batch=batch["name"], why=why)
        self.say("%s %s: item %s is not checked (%s). The run moves on."
                 % (batch["step"], batch["name"], item["id"], why))
        return missing(item)

    # ---- verdicts kept per item ----------------------------------------------------------

    def kept_path(self, step, item):
        name = hashlib.sha256(item_key(item).encode()).hexdigest()[:32]
        return os.path.join(self.kept, step, name + ".json")

    def keep(self, step, item, verdict, agent):
        path = self.kept_path(step, item)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"key": item_key(item), "agent_id": agent, "verdict": verdict}, f, ensure_ascii=False)
        os.replace(path + ".tmp", path)

    def known(self, step, items, valid, refused_agents=None):
        """The verdicts these items already have, by item id: the kept ones, after the verdict
        files of earlier batches are read for them. Each must still be valid for the item as
        it is now, and its agent must not be refused."""
        self.read_earlier(step, items, valid, refused_agents)
        found = {}
        for item in items:
            try:
                with open(self.kept_path(step, item), encoding="utf-8") as f:
                    saved = json.load(f)
            except (OSError, ValueError):
                continue
            verdict = saved.get("verdict") if isinstance(saved, dict) else None
            if not isinstance(verdict, dict) or agent_problem(saved.get("agent_id"), refused_agents):
                continue
            verdict = dict(verdict, id=item["id"])
            if valid(verdict, item):
                found[item["id"]] = verdict
        return found

    def read_earlier(self, step, items, valid, refused_agents):
        """Keep the valid verdicts that earlier batches of this step already have for these
        items: an agent's work on a batch is not lost when the batches are cut anew."""
        folder = os.path.join(self.folder, step)
        current = {item_key(item): item for item in items}
        for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
            if not name.startswith("batch_") or name.endswith(".verdict.json") or not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    old = [i for i in json.load(f)["items"] if item_key(i) in current]
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
            path = os.path.join(folder, name[:-len(".json")] + ".verdict.json")
            good, _, agent = read_batch(path, old, lambda v, i: valid(v, current[item_key(i)]), refused_agents)
            for item in old:
                if item["id"] in good:
                    self.keep(step, current[item_key(item)], good[item["id"]], agent)

    def begin(self, step, instructions, items, agents=AGENTS, valid=None, refused_agents=None):
        """Write batch files for the items that have no kept verdict; returns what end() needs."""
        known = self.known(step, items, valid, refused_agents)
        todo = [item for item in items if item["id"] not in known]
        return step, known, self.write(step, instructions, todo, agents)

    def end(self, begun, valid, refused_agents=None, missing=None):
        step, known, waiting = begun
        return dict(known, **self.verdicts(waiting, valid, refused_agents, missing, step))

    def ask(self, step, instructions, items, valid, agents=AGENTS, refused_agents=None, missing=None):
        return self.end(self.begin(step, instructions, items, agents, valid, refused_agents),
                        valid, refused_agents, missing)

    def agent_ids(self, step):
        """Every agent_id in the step's verdict files, and in its kept verdicts."""
        found = set()
        for folder, ending in ((os.path.join(self.folder, step), ".verdict.json"),
                               (os.path.join(self.kept, step), ".json")):
            for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
                if not name.endswith(ending):
                    continue
                try:
                    with open(os.path.join(folder, name), encoding="utf-8") as f:
                        data = json.load(f)
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and isinstance(data.get("agent_id"), str):
                    found.add(data["agent_id"].strip())
        return found


def agent_problem(agent, refused_agents):
    """What is wrong with a verdict file's agent_id, or None; nothing when none is required."""
    if refused_agents is None:
        return None
    if not isinstance(agent, str) or not agent.strip():
        return 'no "agent_id"'
    if agent.strip() in refused_agents:
        return "agent_id %s did the raw-file deep search: refused" % agent.strip()
    return None


def read_batch(path, items, valid, refused_agents=None):
    """(the valid verdicts by item id, what is wrong or None, the file's agent_id). While the
    file is not there: ({}, None, None). One wrong item does not undo the valid ones."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}, None, None
    except (OSError, ValueError):
        return {}, "not valid JSON", None
    listed = data.get("verdicts") if isinstance(data, dict) else None
    if not isinstance(listed, list) or not all(isinstance(v, dict) for v in listed):
        return {}, 'no "verdicts" list', None
    agent = data.get("agent_id")
    if agent_problem(agent, refused_agents):
        return {}, agent_problem(agent, refused_agents), None
    by_id = {v.get("id"): v for v in listed}
    good, wrong = {}, None
    for item in items:
        if item["id"] not in by_id:
            wrong = wrong or "no verdict for item %s" % item["id"]
        elif not valid(by_id[item["id"]], item):
            wrong = wrong or "the verdict for item %s is not complete" % item["id"]
        else:
            good[item["id"]] = by_id[item["id"]]
    return good, wrong, agent.strip() if isinstance(agent, str) else None


def read_verdicts(path, items, valid, refused_agents=None):
    """The verdicts by id; None while the file is not there; a text saying what is wrong."""
    if not os.path.exists(path):
        return None
    good, wrong, _ = read_batch(path, items, valid, refused_agents)
    return wrong or good
