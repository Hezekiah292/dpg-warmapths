"""Steps 2-8. Every target goes through the steps on its own, all targets at once, and all
its calls go out at once: nothing waits for another target but step 5, which reads every
target's replies and so waits for them. An target pauses only for the agents' name review
and searches; its names are approved by default. Then step 8b, the raw-file deep search."""
import threading
import time
from collections import namedtuple

from . import agents, links, names, output, people
from .monid import NoCall, RateLimited, Refused, Tool, tool_id

Called = namedtuple("Called", "key output sent tool")     # a reply, with the tool really used

PROFILE = Tool("anyapi", "/linkedin.profile", 0.0013)
HARVEST = Tool("apify", "/harvestapi/linkedin-profile-search-by-name", 0.008)
GOOGLE = Tool("mrscraper", "/serp/google", 0.001)
AI_OVERVIEW = Tool("anyapi", "/google.ai_overview_preview", 0.0007)
AI_MODE = Tool("litescrape", "/google/ai-mode", 0.00015)
DUCKDUCKGO = Tool("litescrape", "/duckduckgo/search", 0.00015)
APOLLO = Tool("apollo", "/people/match", 0.026)
SALES_NAVIGATOR = Tool("anyapi", "/linkedin.search_leads", 0.06)
PERSON_PROFILE = Tool("everyinfra", "/linkedin/person_profile", 0.000778)
YOUTUBE = Tool("litescrape", "/youtube/search", 0.00015)
PAGE = Tool("litescrape", "/web/fetch", 0.00015)
PAGE_2 = Tool("dataforseo", "/onpage/content-parsing", 0.00015)   # page reads when PAGE is refused
# Step 7 site searches: press releases, podcasts and conference speaker pages, where a buyer's
# decision makers appear with the people they work with. A run gives its own list with --sites
# (the client's industry press).
INDUSTRY_SITES = ["prnewswire.com", "businesswire.com", "globenewswire.com", "podcasts.apple.com",
                  "open.spotify.com", "sessionize.com"]

# Every tool continues by default when its call-type stop trips: the stop is logged, its count
# goes back to 0 and the tool goes on. No tool stays stopped for the rest of a run (user, 10 Dec:
# the run restarts its own tools).
CONTINUE_BY_DEFAULT = {tool_id(t) for t in (PROFILE, HARVEST, GOOGLE, AI_OVERVIEW, AI_MODE, DUCKDUCKGO,
                                            APOLLO, SALES_NAVIGATOR, PERSON_PROFILE, YOUTUBE, PAGE, PAGE_2)}

LINKED_STOP = 30         # 30 linked per target stops link-finding for that target
FEW_WARM_PATHS = 9       # targets with 9 or fewer warm paths get the other sources
ENTRY_WORD = {"paper": "publication", "patent": "patent", "project": "project", "award": "award"}
AI_MODE_QUESTION = ('Who are the people involved in the {kind} {title} with {name}? List '
                    "co-authors, co-inventors, collaborators, the people it is about or dedicated to, who "
                    "published it, who gave, judged or funded the award, with full names.{about}")
SOURCE_TYPE = {"author": "paper", "inventor": "patent", "cofounder": "company", "team": "company"}
ROLE = {"cofounder": "Co-founder", "team": "Team member"}


def at_once(jobs):
    """Run every job in its own thread and return their results in order."""
    results, errors = [None] * len(jobs), []

    def work(i, job):
        try:
            results[i] = job()
        except BaseException as error:      # shown again in the caller's thread
            errors.append(error)

    threads = [threading.Thread(target=work, args=(i, job)) for i, job in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        raise errors[0]
    return results


def together(finds):
    """Several finds as one: their people, their replies and their pages to read."""
    return {part: [x for f in finds for x in f[part]] for part in ("people", "replies", "pages")}


class Engine:
    def __init__(self, client, store, index, tasks, log, sleep=time.sleep,
                 between_steps=lambda: None, say=lambda line: None, sites=None):
        self.client, self.store, self.index, self.tasks = client, store, index, tasks
        self.log, self.sleep = log, sleep
        self.between_steps = between_steps       # where a mid-run code change may be applied
        self.no_profile = []                     # targets whose own profile was not found
        self.dropped = []                        # every removed row, with the reason
        self.approved = 0                        # names approved (by default) so far
        self.indexed = set()                     # the replies step 5 has read
        self.asked_for = {}                      # reply key -> the targets it was asked for
        self.entry_of = {}                       # (reply key, target) -> the entry searched
        self.lock = threading.Lock()
        self.say = say
        self.agents = agents.AGENTS              # the agents one target's step is split over
        self.sites = list(INDUSTRY_SITES if sites is None else sites)    # step 7 site searches

    def run(self, rows):
        """Steps 2-8, every target at once; returns the approved people of every target
        that was not stopped by an error. An target stopped by an error is run again once,
        by itself, after the others finish: its saved replies and agent verdicts are reused.
        Stopped again, it stays in errors()."""
        targets = [dict(row, seen=set(), linked=0, people=[], error=None,
                          profiled=threading.Event(), searched=threading.Event()) for row in rows]
        self.targets = targets
        self.agents = max(1, agents.AGENTS // len(targets))    # 20 in all, the targets at once
        at_once([lambda n=n, inv=inv: self.logged_steps(inv, n) for n, inv in enumerate(targets, 1)])
        again = [(n, inv) for n, inv in enumerate(targets, 1) if inv["error"]]
        if again:                                # the same batches: their verdicts are reused
            for n, inv in again:
                self.start_again(inv)
            at_once([lambda n=n, inv=inv: self.logged_steps(inv, n) for n, inv in again])
        self.late_links()
        return self.people()

    def late_links(self):
        """Step 5 again, free, once every target is done: a person still with no link gets
        the one the other targets' later replies gave. No step waits for those replies
        (user, 9 Dec), so this read comes at the end instead."""
        for inv in self.targets:
            if inv["error"]:
                continue
            for p in inv["people"]:
                if inv["linked"] >= LINKED_STOP:
                    break
                if p["link"]:
                    continue
                link, key = self.index.one_link_with_reply(p["name"])
                if link:
                    self.linked(inv, p, link, "step 5", [key])
                    self.log("step 5 late link", target=inv["name"], name=p["name"], link=link)

    def people(self):
        return [p for inv in self.targets if not inv["error"] for p in inv["people"]]

    def errors(self):
        """The targets stopped by an error (also on their second run), each with the error."""
        return [{"target": inv["name"], "firm": inv["firm"], "target_linkedin": inv["linkedin"],
                 "target_role": inv.get("role", ""), "error": inv["error"]} for inv in self.targets if inv["error"]]

    def start_again(self, inv):
        """Forget what the stopped run of this target found; its saved replies stay."""
        self.log("target run again after an error", target=inv["name"], error=inv["error"])
        self.say("target %s is run again once after its error" % inv["name"])
        with self.lock:
            self.approved -= len(inv["people"])
            self.dropped = [d for d in self.dropped if d["target"] != inv["name"]]
            self.no_profile = [name for name in self.no_profile if name != inv["name"]]
        inv.update(seen=set(), linked=0, people=[], error=None)

    def logged_steps(self, inv, n):
        """An target's error is logged and printed at once; the other targets finish.
        Only an error stops just the target: a restart or an interrupt stops the run."""
        try:
            self.steps(inv, n)
        except Exception as error:
            inv["error"] = repr(error)
            self.log("target stopped by an error", target=inv["name"], error=repr(error))
            self.say("target %s stopped by an error: %r" % (inv["name"], error))
        finally:                                  # no more replies from this target to wait for
            inv["profiled"].set()
            inv["searched"].set()

    def steps(self, inv, n):
        """Steps 2-8 for one target, the n-th: each step starts as soon as this target's
        own step before it is done. Its agent tasks have their own folders, named with n."""
        found = self.profile_people(inv)                                          # 2, 3
        inv["profiled"].set()
        self.between_steps()
        self.review(inv, found, "step4_names_%d" % n)                             # 4
        self.between_steps()
        self.find_links(inv, inv["people"], "profiled")                           # 5, 6
        self.between_steps()
        if len(inv["people"]) > FEW_WARM_PATHS:
            return
        found = self.other_sources(inv, self.searches_for(inv, "step7_searches_%d" % n))   # 7
        inv["searched"].set()
        self.between_steps()
        new = self.review(inv, found, "step8_names_%d" % n)                       # 8
        self.between_steps()
        self.find_links(inv, new, "searched")

    # ---- calls ---------------------------------------------------------------------------

    def call(self, inv, tool, tool_input, source=True):
        """One call; None when it was not made (logged with the reason). A rate-limited source
        call (steps 2, 3, 7) waits and is sent again, until the bell. A rate-limited link call
        (step 6) waits and is sent again up to 3 times, then the person goes on to the next tool."""
        tries = limited = 0
        while True:
            try:
                reply = self.client.call(tool, tool_input)
            except RateLimited as limit:
                # A rate-limited source call is never dropped (user, 9 Dec): it waits (Monid's
                # seconds, or PAGE_WAIT when Monid names none) and is sent again; after 3 waits
                # it goes to the other tool where there is one, else it keeps waiting, until
                # the bell (at most RATE_LIMIT_MAX waits).
                wait = max(1, limit.wait if limit.wait is not None else PAGE_WAIT)
                keep_on = limited < RATE_LIMIT_TRIES or (
                    source and not switch_to(tool, tool_input) and limited < RATE_LIMIT_MAX)
                if keep_on and self.client.now() + wait < self.client.bell:
                    limited += 1                                   # at most 3 waits for one call
                    self.sleep(wait)
                    continue
                other = source and limited >= RATE_LIMIT_TRIES and switch_to(tool, tool_input)
                if other:                                          # still rate limited: the other tool
                    self.log("tool switched", target=inv["name"], tool=tool.endpoint,
                             to=other[0].endpoint, why=str(limit))
                    return self.call(inv, other[0], other[1], source)
                self.log("call not made", target=inv["name"], tool=tool.endpoint, why=str(limit))
                return None
            except NoCall as why:
                # Tried again, then switched, on a refusal while busy: any 5xx, a 408 or a 425.
                # Any other 4xx never is. (A 502 or 504 with no Monid code is no refusal: sent,
                # no run id.)
                if str(why) == "the same call gave no reply" and tries < SAME_CALL_TRIES:
                    tries += 1                                     # its twin got no reply: put it back
                    continue
                busy = isinstance(why, Refused) and (why.status in (408, 425) or why.status >= 500)
                if busy and tries < REFUSED_TRIES and self.client.now() + 5 * (tries + 1) < self.client.bell:
                    tries += 1                                     # refused while busy: try again
                    self.sleep(5 * tries)
                    continue
                # A Google search that went out and is not sent again (no answer, and Monid's run
                # list could not be asked) is asked of Google AI Overview instead (user, 9 Dec).
                dropped = tool == GOOGLE and "not sent again" in str(why)
                other = (busy or dropped) and switch_to(tool, tool_input)
                if other:                                          # still refused: the other tool
                    self.log("tool switched", target=inv["name"], tool=tool.endpoint,
                             to=other[0].endpoint, why=str(why))
                    return self.call(inv, other[0], other[1], source)
                self.log("call not made", target=inv["name"], tool=tool.endpoint, why=str(why))
                return None
            self.raw_file(reply.key, inv)
            return Called(reply.key, reply.output, reply.sent, tool)

    def raw_file(self, key, inv):
        """Step 5 reads links from all the saved replies of this run, whoever they were asked
        for; step 8b needs to know for which targets each reply was asked."""
        with self.lock:
            new = key not in self.indexed
            self.indexed.add(key)
            asked = self.asked_for.setdefault(key, [])
            if inv["name"] not in asked:
                asked.append(inv["name"])
        if new:
            self.index.add(self.store.text(key), key)

    def counted(self, reply, found, repeats=0):
        """Count a sent call for the call-type stop, under the tool really used (after a
        switch, the other tool); a reused saved reply is not a call."""
        if reply.sent:
            self.client.stops.count(reply.tool, found, repeats)

    def drop(self, p, reason):
        with self.lock:
            self.dropped.append(output.dropped_row(p, reason))

    # ---- steps 2 and 3 -------------------------------------------------------------------

    def profile_people(self, inv):
        profile, reply = self.own_profile(inv)
        inv["work_history"] = people.work_history(profile)    # for the step 7 search agent
        if not profile:
            self.log("no profile", target=inv["name"])
            with self.lock:
                self.no_profile.append(inv["name"])
            return together([])
        found = []
        for rec in people.recommendations(profile):
            p = self.person(inv, rec["name"], reply.key, rec["around"])
            p.update(type="recommendation", tie="recommendation", quote=rec["quote"], wrote=rec["wrote"])
            if links.LINK.search(rec["link"]):    # the reply's own link, kept as is
                p.update(link=rec["link"], link_from="recommendation", link_sources=[reply.key])
            found.append(p)
        self.counted(reply, 1 + len(found), self.repeats(inv, found))
        searched = at_once([lambda e=e: self.entry_people(inv, e) for e in people.entries(profile)])
        return together([{"people": found, "replies": [], "pages": []}] + searched)

    def own_profile(self, inv):
        """Step 2: anyapi /linkedin.profile, then harvestapi by name with company filter."""
        reply = self.call(inv, PROFILE, {"body": {"url": inv["linkedin"]}})
        who = people.first_last_companies(reply.output) if reply else None
        if reply:
            self.counted(reply, 1 if who else 0)
        if not who:
            return None, None
        first, last, companies = who
        body = {"profileScraperMode": "Full", "firstName": first, "lastName": last,
                "strictSearch": True, "maxItems": 5}
        if companies:
            body["currentCompanies"] = companies
        reply = self.call(inv, HARVEST, {"body": body})
        profile = people.own_profile(reply.output, inv["linkedin"]) if reply else None
        # The full company filter found no one: try only the target's own firm, then the name
        # alone; the given link still decides which result is the target.
        word = (inv.get("firm") or "").split()[0].lower() if (inv.get("firm") or "").split() else ""
        firm_only = [c for c in companies if word and word in c.lower()]
        retries = ([firm_only] if firm_only and firm_only != companies else []) + ([None] if companies else [])
        for only in retries:
            if not reply or profile:
                break
            self.counted(reply, 0)
            body = {k: v for k, v in body.items() if k != "currentCompanies"}
            if only:
                body["currentCompanies"] = only
            reply = self.call(inv, HARVEST, {"body": body})
            profile = people.own_profile(reply.output, inv["linkedin"]) if reply else None
        if reply and not profile:
            self.counted(reply, 0)
        return profile, reply

    def entry_people(self, inv, entry):
        """The people behind one paper, patent, project or award: four searches at once."""
        title, name = no_quotes(entry["title"]), inv["name"]      # searches are never in quotes
        about = no_quotes(entry.get("about", ""))
        about = about if len(about) <= 200 else about[:200].rsplit(" ", 1)[0]
        question = AI_MODE_QUESTION.format(kind=ENTRY_WORD[entry["kind"]], title=title, name=name,
                                           about=" " + about if about else "")
        searches = [(GOOGLE, {"body": {"query": title + " " + name}}),
                    (AI_OVERVIEW, {"body": {"prompt": title + " " + name}}),
                    (AI_MODE, {"queryParams": {"q": question}}),
                    (DUCKDUCKGO, {"queryParams": {"q": title, "m": 20}})]
        finds = at_once([lambda s=s: self.search(inv, s[0], s[1], entry) for s in searches])
        pages = sorted({link for f in finds for link in f["pages"]})
        read = at_once([lambda link=link: self.search(inv, PAGE, {"body": {"url": link}}, entry)
                        for link in pages])
        for f in finds + read:
            f["pages"] = []                      # step 3 pages are read here, once
        return together(finds + read)

    def search(self, inv, tool, tool_input, entry=None):
        """One search or page read. Its find: the people code reads from the reply's author,
        inventor and team lists and "co-founded with"; the reply itself, whose full text goes
        to the name-review agents; and the links of its hits that name the target."""
        reply = self.call(inv, tool, tool_input)
        if not reply:
            return together([])
        with self.lock:
            self.entry_of[(reply.key, inv["name"])] = entry
        found = []
        for hit in people.listed_names(reply.output, inv["name"]):
            p = self.person(inv, hit["found"], reply.key, hit["around"])
            facts, why_not = self.facts(hit, entry)
            if facts:
                found.append(dict(p, domain=hit["domain"], **facts))
            else:
                self.drop(p, why_not)
        self.counted(reply, len(found), self.repeats(inv, found))
        return {"people": found, "replies": [(reply.key, entry)],
                "pages": people.page_links(reply.output, inv["name"],
                                           entry["title"] if entry and tool != PAGE else "")
                         if tool != PAGE else []}

    def facts(self, hit, entry, whatever=False):
        """(what the outreach template for this source type needs, None), or (None, why) when
        the reply does not give it. Nothing is filled in from elsewhere. With `whatever`
        (step 8b) a missing field is left empty and the row is never dropped for it."""
        if hit["field"] == "recommendation":
            return {"type": "recommendation", "tie": "recommendation"}, None
        if hit["field"] in ("subject", "award"):
            if not entry and not whatever:
                return None, "a %s tie with no profile entry for the outreach template" % hit["field"]
            known = entry or {"kind": "", "title": ""}
            return {"type": "entry", "entry_kind": known["kind"], "title": known["title"],
                    "tie": hit["field"]}, None
        kind = SOURCE_TYPE[hit["field"]]
        if kind == "company":
            if not hit["company"] and not whatever:
                return None, "the reply gives no company for the outreach template"
            return {"type": "company", "tie": hit["field"], "role": ROLE[hit["field"]],
                    "company": hit["company"]}, None
        if entry and entry["kind"] != kind and whatever:
            entry = None
        if entry and entry["kind"] != kind:
            return None, "a %s list that is not for a %s entry: no title for the template" % (
                hit["field"], kind)
        known = entry or {"title": "", "journal": "", "year": "", "number": ""}   # step 7: the agents give it
        return {"type": kind, "tie": hit["field"], "title": known["title"], "authors": hit["size"],
                "journal": known["journal"], "year": known["year"], "number": known["number"]}, None

    def person(self, inv, found_as, reply_key, around):
        return {"target": inv["name"], "firm": inv["firm"], "target_linkedin": inv["linkedin"],
                "target_role": inv.get("role", ""), "name": found_as, "found_as": found_as, "sources": [reply_key], "around": around,
                "link": "", "link_from": "", "link_sources": [], "source_part": "engine"}

    def repeats(self, inv, found):
        """How many of these names were already found for this target in this run."""
        with self.lock:
            keys = [names.norm(p["found_as"]) for p in found]
            again = sum(1 for k in keys if k in inv["seen"])
            inv["seen"].update(keys)
        return again

    # ---- steps 4 and 8: the agents' name review; the names are approved by default --------

    def review(self, inv, found, step):
        """Agents review the names code read for one target and pull more names from the
        full replies; the names are approved by default and join the target. Returns the
        newly approved people."""
        group = merge(found["people"], inv["people"])
        pulled = self.agent_review(inv, group, found["replies"], step)
        new = merge([p for p in group if not p.get("deleted")] + pulled, inv["people"])
        self.approve_by_default(inv, new)
        return new

    def approve_by_default(self, inv, listed):
        """Default (user, 9 Dec): every name list is approved. The list is still printed and
        logged."""
        if listed:
            lines = ["Names for %s:" % inv["name"]]
            lines += ["%3d. %s, for %s (%s)" % (i, p["name"], p["target"], p["type"])
                      for i, p in enumerate(listed, 1)]
            self.say("\n".join(lines + ["Approved by default."]))
            self.log("names approved by default", target=inv["name"], names=[p["name"] for p in listed])
        inv["people"] += listed
        with self.lock:
            self.approved += len(listed)

    def agent_review(self, inv, group, replies, step):
        """A recommendation with its own link is kept as is; every other name code read goes
        to the agents, and so does the full text of every reply of steps 3 and 7. Returns the
        people the agents pulled from the replies themselves."""
        to_review = [p for p in group if p["link_from"] != "recommendation"]
        items = [{"id": "n%d" % i, "kind": "name", "target": p["target"],
                  "target_linkedin": p["target_linkedin"], "name_as_found": p["found_as"],
                  "source_type": p["type"], "title": p.get("title", ""), "reply_text": p["around"],
                  "reply_file": self.store.path(p["sources"][0])} for i, p in enumerate(to_review, 1)]
        texts = list(dict(reversed(replies)).items())
        full = [{"id": "f%d" % i, "kind": "reply", "target": inv["name"],
                 "target_linkedin": inv["linkedin"],
                 "entry": entry["title"] if entry else "", "reply_text": self.store.text(key),
                 "reply_file": self.store.path(key)} for i, (key, entry) in enumerate(texts, 1)]
        verdicts = self.tasks.ask(step, agents.NAME_REVIEW, items + full, agents.review_verdict,
                                  self.agents, missing=agents.no_review)
        for item, p in zip(items, to_review):
            verdict = verdicts[item["id"]]
            if verdict.get("not_checked"):        # no agent reviewed it: kept as found, marked
                p["not_checked"] = [step]
            elif verdict["verdict"] == "delete":
                p["deleted"] = True
                self.drop(p, "name review (agent): " + verdict["reason"])
            else:
                p.update(name=" ".join(verdict["name"].split()), tie_quote=verdict["quote"])
                if not self.authoring(p, verdict):
                    p["deleted"] = True
        pulled = []
        for item, (key, entry) in zip(full, texts):
            for said in verdicts[item["id"]]["names"]:
                p = self.person(inv, " ".join(said["name"].split()), key, said["quote"])
                hit = {"field": said["tie"], "company": said.get("company", "").strip(), "size": 0}
                facts, why_not = self.facts(hit, entry)
                if not facts:
                    self.drop(p, why_not)
                    continue
                p.update(facts, domain="", tie_quote=said["quote"], quote=said["quote"])
                if self.authoring(p, said):
                    pulled.append(p)
        return pulled

    def authoring(self, p, verdict):
        """A co-author or co-inventor takes the authoring the agent read in the reply: title,
        journal, year or number, and the person's part. With no title at all (step 7, and the
        agent gave none) the row is dropped: False."""
        if p["type"] not in ("paper", "patent"):
            return True
        for fact in agents.AUTHORING:
            if verdict.get(fact, "").strip():
                p[fact] = " ".join(verdict[fact].split())
        if not p["title"]:
            self.drop(p, "a co-%s with no title in the reply for the outreach template"
                      % ("author" if p["type"] == "paper" else "inventor"))
        return bool(p["title"])

    # ---- steps 5, 6 and 8: links ---------------------------------------------------------

    def find_links(self, inv, found, replies_in):
        """Step 5 reads the replies of every target saved so far and goes on at once: it
        does not wait for the other targets' replies (user, 9 Dec: no step waits; what is
        ready goes on to the next step)."""
        with self.lock:                                   # links the replies gave themselves
            inv["linked"] += sum(1 for p in found if p["link"])
            read = len(self.indexed)
        self.log("step 5 read saved replies", target=inv["name"], replies=read)
        for p in found:                                   # step 5: the raw files, free
            if inv["linked"] >= LINKED_STOP:
                break
            link, key = (None, None) if p["link"] else self.index.one_link_with_reply(p["name"])
            if link:
                self.linked(inv, p, link, "step 5", [key])
        for p in found:                                   # a name no agent reviewed: no paid lookup
            if not p["link"] and p.get("not_checked"):
                self.log("step 6 skipped: the name is not checked", target=inv["name"], name=p["name"])
        at_once([lambda p=p: self.paid_link(inv, p) for p in found
                 if not p["link"] and not p.get("not_checked")])

    def paid_link(self, inv, p):
        """Step 6: harvestapi by name -> Apollo (domain known) -> Sales Navigator last.
        This order is fixed; price never decides it."""
        evidence = " ".join(self.store.text(key) for key in p["sources"])
        first, last = p["name"].split()[0], p["name"].split()[-1]
        lookups = [(HARVEST, {"body": {"profileScraperMode": "Full", "firstName": first,
                                       "lastName": last, "strictSearch": True, "maxItems": 5}})]
        if p.get("domain"):
            lookups.append((APOLLO, {"queryParams": {"name": p["name"], "domain": p["domain"]}}))
        lookups.append((SALES_NAVIGATOR, {"body": {"query": p["name"]}}))
        for tool, tool_input in lookups:
            if inv["linked"] >= LINKED_STOP:
                self.log("link-finding stopped at 30 linked", target=inv["name"], name=p["name"])
                return
            reply = self.call(inv, tool, tool_input, source=False)   # rate limit: the next tool
            if not reply:
                continue
            link = links.counted_link(p["name"], evidence, reply.output)
            self.counted(reply, 1 if link else 0)
            same = self.right_person(inv, p, link, evidence) if link else False
            if same is None:                  # not checked: the link does not count
                p["link_note"] = "step 6 found a link but it could not be checked, so it does not count"
                return
            if same:
                self.linked(inv, p, link, "step 6", [reply.key])
                return

    def right_person(self, inv, p, link, evidence):
        """After step 6 finds a link: everyinfra gets the profile, and code compares its
        employer, school and field with the person's source evidence. A mismatch is a
        namesake: the link is removed, and kept on the row as rejected (rejected_links), so
        that no later step brings it back. None when the profile could not be fetched."""
        reply = self.call(inv, PERSON_PROFILE, {"body": {"username": link}}, source=False)
        if not reply:
            self.log("link not checked", target=inv["name"], name=p["name"], link=link)
            return None
        same = links.same_person(evidence, reply.output)
        self.counted(reply, 1 if same else 0)
        if not same:
            with self.lock:
                p.setdefault("rejected_links", []).append(link)
            self.log("link removed: a namesake", target=inv["name"], name=p["name"], link=link)
        return same

    def linked(self, inv, p, link, step, reply_keys):
        """The link, the step it came from, and the replies it was read in."""
        with self.lock:
            p["link"], p["link_from"] = link, step
            p["link_sources"] = [key for key in reply_keys if key]
            inv["linked"] += 1

    # ---- step 7: other sources -----------------------------------------------------------

    def searches_for(self, inv, step):
        """An agent writes what to search for the target. Searches are never in quotes."""
        item = {"id": "i1", "target": inv["name"], "company": inv["firm"], "role": inv.get("role", ""),
                "linkedin": inv["linkedin"], "work_history": inv.get("work_history", [])}
        verdicts = self.tasks.ask(step, agents.SEARCHES, [item], agents.searches_verdict,
                                  missing=agents.no_searches)
        bare = [no_quotes(q) for q in verdicts["i1"]["searches"]]
        return [q for q in bare if q]

    def other_sources(self, inv, searches):
        """Step 7: the agent's searches on Google, AI Overview, AI Mode and DuckDuckGo, a
        YouTube search, the industry site searches, then a read of every page those web and
        industry hits link to when the hit names the target."""
        name = no_quotes(inv["name"])
        calls = []
        for q in searches:
            calls += [(GOOGLE, {"body": {"query": q}}), (AI_OVERVIEW, {"body": {"prompt": q}}),
                      (AI_MODE, {"queryParams": {"q": q}}),
                      (DUCKDUCKGO, {"queryParams": {"q": q, "m": 20}})]
        for site in self.sites:
            q = "site:%s %s" % (site, name)
            calls += [(DUCKDUCKGO, {"queryParams": {"q": q, "m": 20}}),
                      (GOOGLE, {"body": {"query": q}}), (AI_OVERVIEW, {"body": {"prompt": q}})]
        youtube = (YOUTUBE, {"queryParams": {"q": no_quotes(inv["name"] + " " + inv["firm"])}})
        finds = at_once([lambda c=c: self.search(inv, c[0], c[1]) for c in calls + [youtube]])
        pages = sorted({link for find in finds[:-1] for link in find["pages"]})   # not YouTube's
        read = at_once([lambda link=link: self.search(inv, PAGE, {"body": {"url": link}})
                        for link in pages])
        return together(finds + read)


    # ---- step 8b: the raw-file deep search -----------------------------------------------

    def deep_search(self):
        """After step 8, before the final checks: up to 20 agents read every saved reply of
        this run (its file, not its text, is in the batch), each with the targets it was
        asked for and their current warm paths, for missed people and for LinkedIn links. A
        missed person goes through facts() with whatever fields the verdict carries and joins
        its target, approved by default, unless the target has that name already. Step 8b
        makes no call (user, 9 Dec: as in an earlier client run): links come only from the raw files,
        as the agents quote them. A quoted link for a row without a link is a candidate for
        the final A-Z check, which verifies it; a name with no quoted link gets no link
        search and goes to Extras. Returns all the people."""
        good = {inv["name"]: inv for inv in self.targets if not inv["error"]}
        items, keys = [], {}
        for key in sorted(self.asked_for):
            asked = [good[name] for name in good if name in self.asked_for[key]]
            if not asked:
                continue
            item = {"id": "d%d" % (len(items) + 1), "kind": "deep", "file": self.store.path(key),
                    "key": "deep %s for %s" % (key, "; ".join(inv["name"] for inv in asked)),
                    "targets": [{"target": inv["name"], "target_linkedin": inv["linkedin"],
                                   "company": inv["firm"],
                                   "entry": (self.entry_of.get((key, inv["name"])) or {}).get("title", ""),
                                   "warm_paths": [{"name": p["name"], "linkedin": p["link"]}
                                                  for p in inv["people"]]} for inv in asked]}
            keys[item["id"]] = key
            items.append(item)
        verdicts = self.tasks.ask(agents.DEEP_STEP, agents.DEEP_SEARCH, items, agents.deep_search_verdict,
                                  agents.AGENTS, refused_agents=set(), missing=agents.no_finding)
        missed = {name: [] for name in good}
        candidates = {}                          # (target, name) -> [(link, reply key)]
        for item in items:
            key, verdict = keys[item["id"]], verdicts[item["id"]]
            for said in verdict["missed"]:
                inv = good[said["target"]]
                p = self.person(inv, " ".join(said["name"].split()), key, said["quote"])
                hit = {"field": said["tie"], "company": " ".join(said.get("company", "").split()), "size": 0}
                facts, _ = self.facts(hit, self.entry_of.get((key, inv["name"])), whatever=True)
                p.update(facts, domain="", quote=said["quote"], tie_quote=said["quote"],
                         source_part="raw_search")
                for fact in agents.AUTHORING:    # whatever the verdict carries; nothing is dropped
                    if p["type"] in ("paper", "patent") and said.get(fact, "").strip():
                        p[fact] = " ".join(said[fact].split())
                missed[inv["name"]].append(p)
            for said in verdict["missed"] + verdict["links"]:
                if said.get("link"):
                    link = links.canonical_of(said["link"])
                    candidates.setdefault((said["target"], names.norm(" ".join(said["name"].split()))),
                                          []).append((link, key))
        for name, inv in good.items():
            was_dropped = {names.norm(d["name"]): d["reason"] for d in reversed(self.dropped)
                           if d["target"] == name}
            new = merge(missed[name], inv["people"])
            for p in new:
                if names.norm(p["name"]) in was_dropped:
                    p["note"] = "previously dropped: " + was_dropped[names.norm(p["name"])]
            self.approve_by_default(inv, new)
            for p in inv["people"]:
                found = candidates.get((name, names.norm(p["name"])))
                if found and not p["link"]:
                    self.deep_link(inv, p, found)
        return self.people()

    def deep_link(self, inv, p, found):
        """The links the agents quoted from the raw files for a row without a link. No call is
        made and none counts as the row's link here: they go to the final A-Z check as
        candidates, with the raw files they were quoted from, and that check verifies one.
        A link the same-person check already rejected as a namesake's is no candidate."""
        rejected = {people.slug_of(link) for link in p.get("rejected_links", [])}
        found = [(link, key) for link, key in found if people.slug_of(link) not in rejected]
        p["candidate_links"] = sorted({link.lower(): link for link, _ in found}.values())
        p["link_sources"] = sorted({key for _, key in found})
        self.log("step 8b: quoted links are candidates for the A-Z check", target=inv["name"],
                 name=p["name"], links=p["candidate_links"])


REFUSED_TRIES = 5        # a call refused while busy (5xx, 408, 425) is sent again up to 5 times
RATE_LIMIT_TRIES = 3     # a rate-limited call waits and is sent again up to 3 times
PAGE_WAIT = 5            # seconds a rate-limited source call waits when Monid names none
RATE_LIMIT_MAX = 200     # a rate-limited source call with no other tool waits at most this often
SAME_CALL_TRIES = 3      # a call whose twin (the same call, already out) gave no reply is sent again


def switch_to(tool, tool_input):
    """The other tool for the same search when Monid keeps refusing one: DuckDuckGo -> Google,
    AI Mode -> AI Overview, Google -> AI Overview (user, 9 Dec), a page read -> DataForSEO's
    page read. None for the rest."""
    if tool == GOOGLE:
        return AI_OVERVIEW, {"body": {"prompt": tool_input["body"]["query"][:400]}}
    if tool == DUCKDUCKGO:
        return GOOGLE, {"body": {"query": tool_input["queryParams"]["q"]}}
    if tool == AI_MODE:
        return AI_OVERVIEW, {"body": {"prompt": tool_input["queryParams"]["q"][:400]}}
    if tool == PAGE:
        return PAGE_2, {"body": {"url": tool_input["body"]["url"], "markdown_view": True}}
    return None


NO_QUOTES = {ord(c): None for c in "\"“”„«»"}


def no_quotes(search):
    return " ".join(search.translate(NO_QUOTES).split())


def merge(found, already=()):
    """One row per person and target: the first find wins, later finds add their source
    replies. A name the target already has is not listed again."""
    by_name = {names.norm(p["name"]): p for p in already}
    new = []
    for p in found:
        first = by_name.get(names.norm(p["name"]))
        if first:
            first["sources"] += [s for s in p["sources"] if s not in first["sources"]]
        else:
            by_name[names.norm(p["name"])] = p
            new.append(p)
    return new
