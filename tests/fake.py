"""Fakes for the tests: no network, no real agents."""
import glob
import json
import os

from wpe3 import agents
from wpe3.monid import RateLimited, Refused, Unanswered


class FakeMonid:
    """Each route is (endpoint, text in the input) -> output."""

    def __init__(self, routes=(), charges=None, rate_limited=(), limited_once=(), records=None, refused=None,
                 unanswered=(), runs=(), list_fails=False):
        self.routes = list(routes)
        self.charges = charges or {}             # endpoint -> real charge in dollars
        self.rate_limited = set(rate_limited)    # (endpoint, text in the input)
        self.limited_once = list(limited_once)   # (endpoint, text in the input, seconds to wait)
        self.records = records or {}             # run id -> the run's record
        self.refused = dict(refused or {})       # endpoint -> the HTTP status it is refused with, or (status, code)
        self.unanswered = set(unanswered)        # endpoints whose request gets a 502/504: sent, no run id
        self.runs = list(runs)                   # Monid's run list: (endpoint, text in the input, run id)
        self.list_fails = list_fails             # the run list cannot be asked
        self.looked_up = []                      # (endpoint, input) for every run-list lookup
        self.sent = []                           # (endpoint, input) for every call sent
        self.asked_records = []

    def send(self, provider, endpoint, tool_input, on_run=lambda run_id: None):
        text = json.dumps(tool_input)
        self.sent.append((endpoint, tool_input))
        if endpoint in self.refused:
            status, code = (tuple(self.refused[endpoint]) + (None,))[:2] if isinstance(
                self.refused[endpoint], tuple) else (self.refused[endpoint], None)
            raise Refused(("refused: HTTP %d %s" % (status, code or "")).strip(), status, code)
        if endpoint in self.unanswered:
            raise Unanswered("HTTP 504 with no Monid error code")
        if any(e == endpoint and t in text for e, t in self.rate_limited):
            raise RateLimited("rate limited")
        for once in self.limited_once:
            if once[0] == endpoint and once[1] in text:
                self.limited_once.remove(once)
                raise RateLimited("rate limited", once[2])
        run_id = "r%d" % len(self.sent)
        on_run(run_id)
        output = next((out for e, t, out in self.routes if e == endpoint and t in text), None)
        micro = round(self.charges.get(endpoint, 0) * 1_000_000)
        return {"runId": run_id, "status": "COMPLETED", "output": output,
                "billing": {"reportedCost": {"value": micro, "unit": "MICRO_DOLLAR"}}}

    def run_list_shape(self):
        self.shape_reads = getattr(self, "shape_reads", 0) + 1
        return getattr(self, "shape_wrong", None)

    def find_run(self, provider, endpoint, tool_input, since=None):
        self.looked_up.append((endpoint, tool_input))
        self.since = since
        if self.list_fails:
            raise OSError("the run list did not answer")
        text = json.dumps(tool_input)
        return next((run for e, t, run in self.runs if e == endpoint and t in text), None)

    def record(self, run_id):
        self.asked_records.append(run_id)
        return self.records[run_id]

    def count(self, endpoint):
        return sum(1 for e, _ in self.sent if e == endpoint)


def answers(**by_word):
    """An ask() that answers by a word in the question, and keeps the questions."""
    asked = []

    def ask(question):
        asked.append(question)
        return next((a for word, a in by_word.items() if word.lower() in question.lower()), "")
    ask.asked = asked
    return ask


class FakeAgents:
    """Writes a verdict file for every batch file, as the agents would."""

    def __init__(self, names=None, searches=None, check1=None, check2=None, pulled=None, deep=None, authoring=None,
                 missed=None, found_links=None, az=None, agent_ids=None):
        self.names = names or {}                 # name as found -> full name, or ("delete", why)
        self.searches = searches or {}           # target -> [search, ...]
        self.removes = {"step9_check1": check1 or {}, "step9_check2": check2 or {}}   # name -> why
        self.pulled = pulled or {}               # text in a reply -> the names an agent pulls from it
        self.deep = deep or {}                   # name -> (deep-check verdict, quote)
        self.authoring = authoring or {}         # name as found -> the authoring facts an agent adds
        self.missed = missed or {}               # text in a reply -> the people the deep search adds
        self.found_links = found_links or {}     # text in a reply -> the links the deep search reads
        self.az = az or {}                       # name -> what the A-Z agent says differently
        self.agent_ids = agent_ids or {}         # step -> the agent_id in its verdict files
        self.items = {}                          # step -> every item written for it
        self.redo = False                        # also answer the batches that have a verdict file

    def __call__(self, step, folder):
        for path in sorted(glob.glob(os.path.join(folder, "batch_*.json"))):
            if path.endswith(".verdict.json"):
                continue
            if os.path.exists(path[:-len(".json")] + ".verdict.json") and not self.redo:
                continue                         # answered before: an agent does not do it twice
            with open(path, encoding="utf-8") as f:
                batch = json.load(f)
            self.items.setdefault(step, []).extend(batch["items"])
            verdicts = [dict(self.verdict(step, item), id=item["id"]) for item in batch["items"]]
            with open(path[:-len(".json")] + ".verdict.json", "w", encoding="utf-8") as f:
                json.dump({"agent_id": self.agent_ids.get(step, "agent of " + step), "verdicts": verdicts}, f)

    def verdict(self, step, item):
        if step.startswith("step7_searches"):
            return {"searches": self.searches.get(item["target"], [])}
        if step == agents.DEEP_STEP:
            return {key: [dict({"file": item["file"], "target": item["targets"][0]["target"]}, **said)
                          for text, listed in told.items() if text in agents.file_words(item["file"])
                          for said in listed]
                    for key, told in (("missed", self.missed), ("links", self.found_links))}
        if step == agents.AZ_STEP:
            return self.az_verdict(item)
        if step == "step9_deep_check":
            return dict(zip(("verdict", "quote"), self.deep.get(item["name"], ("DROP_ROW", item["target"]))))
        if item.get("kind") == "reply":
            return {"names": [n for text, names in self.pulled.items() if text in item["reply_text"]
                              for n in names]}
        if step.startswith("step9"):
            why = self.removes[step].get(item["name"])
            return {"verdict": "remove", "reason": why} if why else {"verdict": "keep"}
        said = self.names.get(item["name_as_found"], item["name_as_found"])
        if isinstance(said, tuple):
            return {"verdict": "delete", "reason": said[1]}
        return dict(self.authoring.get(item["name_as_found"], {}),
                    verdict="keep", name=said, quote=item["name_as_found"])

    def az_verdict(self, item):
        """TRUE, with a quote of the person's name from the row's raw files, and the row's
        link verified when a raw file holds it; then what this test says differently."""
        quote, evidence = in_files(item, [item["name"], item["name_as_found"], item["target"]])
        link, link_file = in_files(item, [item["link"]] + item["candidate_links"])
        verdict = {"verdict": "TRUE", "reason": "", "evidence_quote": quote, "evidence_file": evidence,
                   "link": link or "", "link_status": "verified" if link else "none",
                   "link_reason": "the link is in the raw file" if link else "",
                   "link_quote": link or "", "link_file": link_file or "",
                   "tie": item["tie"] or item["source_type"], "personal_relationship": "",
                   "project": item["engine_facts"].get("title", ""), "hook": "hook of " + item["name"],
                   "opener": "I saw %s with %s." % (item["name"], item["target"]), "strength": "Strong"}
        return dict(verdict, **self.az.get(item["name"], {}))


def in_files(item, texts):
    """(the first of the texts that is in one of the item's raw files, that file)."""
    for text in texts:
        for path in item["reply_files"]:
            if text and agents.squash(text) in agents.file_words(path):
                return text, path
    return None, None
