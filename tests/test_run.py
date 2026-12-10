"""Steps 1-11 end to end through the one command's run(), with a fake Monid and fake agents."""
import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from openpyxl import load_workbook

from tests.fake import FakeAgents, FakeMonid, answers
from wpe3 import __main__ as cli
from wpe3 import engine as engine_module
from wpe3 import output
from wpe3.monid import Tool, call_key

PAUL = {"name": "Paul Kudlow", "firm": "TrendMD", "linkedin": "https://www.linkedin.com/in/paulkudlow"}
BOB = {"name": "Bob Stone", "firm": "Stone Bio", "linkedin": "https://www.linkedin.com/in/bobstone"}
PROFILE, HARVEST = "/linkedin.profile", "/harvestapi/linkedin-profile-search-by-name"
GOOGLE, OVERVIEW, AI_MODE, DDG = "/serp/google", "/google.ai_overview_preview", "/google/ai-mode", "/duckduckgo/search"
APOLLO, SALES_NAV, PERSON = "/people/match", "/linkedin.search_leads", "/linkedin/person_profile"
YOUTUBE, PAGE = "/youtube/search", "/web/fetch"
YES = {"Sign?": "yes", "final file": "yes"}
REVIEW = {"Paul Kudlow": ("delete", "the investor"), "Omega Funds": ("delete", "a firm, not a person"),
          "RS McIntyre": "Roger S. McIntyre"}
SEARCHES = {"Paul Kudlow": ["Paul Kudlow TrendMD", '"Paul Kudlow" co-founded']}
TORONTO = {"experience": [{"companyName": "University of Toronto"}]}


def anyapi_profile(first="Paul", last="Kudlow"):
    return {"data": {"firstName": first, "lastName": last, "currentPosition": [
        {"companyName": "TrendMD", "companyUrl": "https://www.linkedin.com/company/trendmd"}]}}


def full_profile(recommenders=("Marc Chodorow",), papers=("Paper X",), slug="paulkudlow"):
    return [{"linkedinUrl": "https://www.linkedin.com/in/" + slug, "firstName": "Paul", "lastName": "Kudlow",
             "receivedRecommendations": [
                 {"givenBy": name, "givenByLink": "https://www.linkedin.com/in/%s-1" % name.lower().replace(" ", "-"),
                  "description": "Paul is a great builder. He ships."} for name in recommenders],
             "publications": [{"title": t, "publishedAt": "Journal Y · Nov 7, 2019", "publishedDate": {"year": 2019}}
                              for t in papers]}]


def found_profile(first, last, company, slug):
    return [{"firstName": first, "lastName": last, "linkedinUrl": "https://www.linkedin.com/in/" + slug,
             "experience": [{"companyName": company}]}]


def routes():
    return [
        (PROFILE, "paulkudlow", anyapi_profile()),
        (HARVEST, '"firstName": "Paul"', full_profile()),
        (GOOGLE, "Paper X Paul Kudlow", {"results": [{
            "title": "Paper X", "authors": ["Paul Kudlow", "RS McIntyre", "Roger S. McIntyre", "Jane Doe", "Omega Funds"],
            "snippet": "Jane Doe, University of Toronto; Roger S. McIntyre, UHN"}]}),
        (HARVEST, '"firstName": "Jane"', found_profile("Jane", "Doe", "University of Toronto", "jane-doe-7")),
        (PERSON, "jane-doe-7", TORONTO),
        (SALES_NAV, "Roger S. McIntyre", [{"firstName": "Roger S.", "lastName": "McIntyre",
                                           "url": "https://www.linkedin.com/in/ACwAAB",
                                           "currentPositions": [{"companyName": "Nowhere Bio"}]}]),
        (DDG, "Paul Kudlow co-founded", {"organic_results": [{
            "snippet": "Paul Kudlow co-founded TrendMD with Alan Turing in 2014.",
            "link": "https://www.linkedin.com/in/alan-turing-99"}]}),
    ]


class SlowPaul(FakeMonid):
    """Paul's own profile call does not return until it is released (or 5 seconds pass)."""

    def __init__(self, routes, **more):
        super().__init__(routes, **more)
        self.release, self.returned = threading.Event(), []

    def send(self, provider, endpoint, tool_input, on_run=lambda run_id: None):
        reply = super().send(provider, endpoint, tool_input, on_run)
        if endpoint == PROFILE and "paulkudlow" in json.dumps(tool_input):
            self.release.wait(5)
            self.returned.append(1)
        return reply


def two_investors():
    return routes() + [(PROFILE, "bobstone", anyapi_profile("Bob", "Stone")),
                       (HARVEST, '"firstName": "Bob"', full_profile(("Ann Lee",), (), "bobstone"))]


class Run(unittest.TestCase):
    def setUp(self):
        self.out, self.calls, self.old = tempfile.mkdtemp(), tempfile.mkdtemp(), tempfile.mkdtemp()
        self.investors = os.path.join(self.out, "investors.json")
        self.write([PAUL])
        self.said = []

    def write(self, rows):
        with open(self.investors, "w") as f:
            json.dump(rows, f)

    def run_engine(self, fake, ask=None, budget=10, bell=100, now=lambda: 0, agents=None, **more):
        self.ask = ask or answers(**YES)
        self.agents = agents or FakeAgents(REVIEW, SEARCHES)
        self.slept = []

        def sleep(seconds):                                  # a wait that never ends fails the test: no hang
            self.slept.append(seconds)
            if len(self.slept) > 500:
                raise AssertionError("the engine waits and nothing changes")
        more.setdefault("sleep", sleep)
        more.setdefault("fingerprint", lambda: "same code")
        more.setdefault("say", self.said.append)
        return cli.run(self.investors, budget, bell, self.out, self.calls, ask=self.ask, monid=fake, now=now,
                       old_calls=self.old, agents_hook=self.agents, **more)

    def table(self, path, name):
        """One sheet's rows, each a dict by column."""
        rows = [list(r) for r in load_workbook(path)[name].iter_rows(values_only=True)]
        self.assertEqual(rows[0], output.COLUMNS)
        return [dict(zip(rows[0], r)) for r in rows[1:]]

    def sheet(self, path):
        """The passed rows, Warm paths then Extras: investor, firm, person, link, source type, hook, opener,
        strength."""
        return [[r[c] for c in ("investor_name", "firm", "person", "linkedin", "sources", "hook", "opener", "strength")]
                for name in ("Warm paths", "Extras") for r in self.table(path, name)]

    def dropped(self, path):
        return {r["person"]: r["reason"] for r in self.table(path, "Dropped")}

    def names_said(self):
        return [line for line in self.said if line.startswith("Names for ")]

    def written(self, name, investor="Paul Kudlow"):
        """What the fake A-Z agent writes for a row: its link aside."""
        return ["hook of " + name, "I saw %s with %s." % (name, investor), "strong"]

    def log(self):
        with open(os.path.join(self.out, "log.jsonl")) as f:
            return [json.loads(line) for line in f]

    def asked(self, word):
        return [q for q in self.ask.asked if word in q]

    # ---- the whole run -------------------------------------------------------------------

    def test_steps_1_to_11_end_to_end(self):
        fake = FakeMonid(routes(), rate_limited=[(HARVEST, '"firstName": "Roger"')])
        path = self.run_engine(fake, agents=FakeAgents(REVIEW, SEARCHES, check1={"Roger S. McIntyre": "no link"},
                                                       deep={"Roger S. McIntyre": ("DROP_ROW", "Roger S. McIntyre, UHN")}))
        rows = {r[2]: r for r in self.sheet(path)}
        self.assertEqual(set(rows), {"Marc Chodorow", "Jane Doe", "Alan Turing"})
        self.assertEqual(rows["Marc Chodorow"][3:], [
            "https://www.linkedin.com/in/marc-chodorow-1", "recommendation"] + self.written("Marc Chodorow"))
        self.assertEqual(rows["Jane Doe"][3:], ["https://www.linkedin.com/in/jane-doe-7", "paper"] + self.written("Jane Doe"))
        self.assertEqual(rows["Alan Turing"][3:], [
            "https://www.linkedin.com/in/alan-turing-99", "company"] + self.written("Alan Turing"))
        self.assertEqual(rows["Jane Doe"][:2], ["Paul Kudlow", "TrendMD"])      # the firm, from the input
        self.assertEqual([r["person"] for r in self.table(path, "Extras")], [])
        self.assertEqual(self.dropped(path), {
            "Paul Kudlow": "name review (agent): the investor",
            "Omega Funds": "name review (agent): a firm, not a person",
            "Roger S. McIntyre": "final check (agents), check 1: no link; deep check DROP_ROW: Roger S. McIntyre, UHN"})

    def test_a_link_the_deep_check_removes_leaves_the_row_without_its_link(self):
        agents = FakeAgents(REVIEW, SEARCHES, check2={"Jane Doe": "the link is a namesake's"},
                            deep={"Jane Doe": ("REMOVE_LINK", "Jane Doe, University of Toronto")})
        path = self.run_engine(FakeMonid(routes()), agents=agents)
        self.assertEqual({r[2]: r[3] for r in self.sheet(path)}["Jane Doe"], None)
        self.assertNotIn("Jane Doe", self.dropped(path))
        self.assertIn("1 links removed by the deep check", self.asked("final file")[0])
        self.assertIn("0 calls sent again (Monid's record showed no charge, or its run list had no such run)",
                      self.asked("final file")[0])
        self.assertNotIn("Resend", self.asked("final file")[0])
        self.assertEqual([r["person"] for r in self.table(path, "Extras")], ["Jane Doe", "Roger S. McIntyre"])
        jane = self.table(path, "Extras")[0]
        self.assertEqual((jane["linkedin_status"], jane["rank"]), ("none", 1))
        self.assertIn("link removed by the deep check: check 2: the link is a namesake's", jane["flags"])

    def test_the_user_is_asked_only_for_spend_and_at_the_final_gate(self):
        self.run_engine(FakeMonid(routes()))
        self.assertEqual([next(k for k in ("Sign?", "final file") if k in q) for q in self.ask.asked],
                         ["Sign?", "final file"])
        self.assertIn("Budget $10.00 is the cap", self.ask.asked[0])

    def test_step_2_inputs(self):
        fake = FakeMonid(routes())
        self.run_engine(fake)
        self.assertIn((PROFILE, {"body": {"url": PAUL["linkedin"]}}), fake.sent)
        self.assertIn((HARVEST, {"body": {"profileScraperMode": "Full", "firstName": "Paul", "lastName": "Kudlow",
                                          "strictSearch": True, "maxItems": 5,
                                          "currentCompanies": ["https://www.linkedin.com/company/trendmd"]}}), fake.sent)

    def test_step_3_each_entry_goes_to_the_four_search_tools(self):
        fake = FakeMonid(routes())
        self.run_engine(fake)
        self.assertIn((GOOGLE, {"body": {"query": "Paper X Paul Kudlow"}}), fake.sent)
        self.assertIn((OVERVIEW, {"body": {"prompt": "Paper X Paul Kudlow"}}), fake.sent)
        self.assertIn((DDG, {"queryParams": {"q": "Paper X", "m": 20}}), fake.sent)
        self.assertTrue(any(e == AI_MODE and "publication Paper X with Paul Kudlow" in i["queryParams"]["q"]
                            for e, i in fake.sent))

    def test_no_search_is_ever_put_in_quotes(self):
        quoted = [(PROFILE, "paulkudlow", anyapi_profile()),
                  (HARVEST, '"firstName": "Paul"', full_profile(papers=('The "Big" Paper',)))]
        fake = FakeMonid(quoted)
        self.run_engine(fake)
        searches = [json.dumps(i, ensure_ascii=False) for e, i in fake.sent
                    if e in (GOOGLE, OVERVIEW, AI_MODE, DDG, YOUTUBE)]
        self.assertEqual(len(searches), 4 + 8 + 45 + 1)      # the entry, the agent's, industry, YouTube
        for text in searches:
            self.assertNotIn('\\"', text)
        self.assertIn((DDG, {"queryParams": {"q": "The Big Paper", "m": 20}}), fake.sent)
        self.assertIn((GOOGLE, {"body": {"query": "Paul Kudlow co-founded"}}), fake.sent)

    def test_another_persons_profile_is_not_read(self):
        fake = FakeMonid([(PROFILE, "paulkudlow", anyapi_profile()),
                          (HARVEST, '"firstName": "Paul"', full_profile(slug="paul-kudlow-999"))])
        self.assertEqual(self.sheet(self.run_engine(fake)), [])
        self.assertIn({"event": "no profile", "investor": "Paul Kudlow"}, self.log())
        self.assertIn("1 investors with no profile", self.ask.asked[-1])

    # ---- step 1 and spend ----------------------------------------------------------------

    def test_step_1_bad_rows_are_refused_and_never_called(self):
        self.write([PAUL, dict(PAUL, name="Dr. Bad Row", linkedin="https://www.linkedin.com/in/badrow")])
        fake = FakeMonid(routes())
        self.run_engine(fake)
        self.assertIn("Refused: Dr. Bad Row (name has a title or extra characters)", self.said)
        self.assertFalse(any("badrow" in json.dumps(i) for _, i in fake.sent))
        self.assertIn("1 investors, 1 refused", self.ask.asked[0])

    def test_nothing_is_called_until_the_budget_is_signed(self):
        fake = FakeMonid(routes())
        self.assertIsNone(self.run_engine(fake, ask=answers(**dict(YES, **{"Sign?": "no"}))))
        self.assertEqual(fake.sent, [])

    def test_final_gate_no_means_no_file(self):
        self.assertIsNone(self.run_engine(FakeMonid(routes()), ask=answers(**dict(YES, **{"final file": "no"}))))
        self.assertFalse(os.path.exists(os.path.join(self.out, "warm_paths.xlsx")))

    # ---- every investor on its own -------------------------------------------------------

    def test_a_slow_investor_does_not_hold_another_back(self):
        self.write([PAUL, BOB])
        fake, early = SlowPaul(two_investors()), []

        def say(line):
            if line.startswith("Names for Bob Stone"):
                early.append(not fake.returned)              # listed while Paul's profile call is still out
                fake.release.set()
        path = self.run_engine(fake, say=say)
        self.assertEqual(early, [True])                      # Bob's step 4, before Paul's step 2 is done
        self.assertEqual({r[2] for r in self.sheet(path) if r[0] == "Bob Stone"}, {"Ann Lee"})
        self.assertEqual(len([r for r in self.sheet(path) if r[0] == "Paul Kudlow"]), 4)

    def three_investors(self):
        self.write([PAUL, BOB, dict(BOB, name="Cy Young", linkedin="https://www.linkedin.com/in/cyyoung")])
        return FakeMonid(two_investors() + [(PROFILE, "cyyoung", anyapi_profile("Cy", "Young")),
                                            (HARVEST, '"firstName": "Cy"', full_profile(("Di Park",), (), "cyyoung"))])

    def test_an_investors_error_stops_only_that_investor_and_the_final_file_lists_it(self):
        agents = FakeAgents(REVIEW, SEARCHES)

        def hook(step, folder):
            if step in ("step4_names_1", "step7_searches_2"):
                raise RuntimeError("no agents for " + step)
            agents(step, folder)
        path = self.run_engine(self.three_investors(), agents=hook)     # no error is raised: the file is written
        errors = {e["investor"]: e["error"] for e in self.log() if e["event"] == "investor stopped by an error"}
        self.assertEqual(errors, {"Paul Kudlow": "RuntimeError('no agents for step4_names_1')",
                                  "Bob Stone": "RuntimeError('no agents for step7_searches_2')"})
        self.assertIn("step8_names_3", agents.items)         # the third investor went through all its steps
        for investor, error in errors.items():               # printed at once, and again at the end
            self.assertIn("investor %s stopped by an error: %s" % (investor, error), self.said)
        self.assertEqual({r[0] for r in self.sheet(path)}, {"Cy Young"})          # every good investor, only
        self.assertEqual({r[2] for r in self.sheet(path)}, {"Di Park"})
        listed = {r["investor_name"]: r for r in self.table(path, "Dropped") if not r["person"]}
        self.assertEqual({name: r["reason"] for name, r in listed.items()}, {
            "Paul Kudlow": "investor stopped by an error: RuntimeError('no agents for step4_names_1')",
            "Bob Stone": "investor stopped by an error: RuntimeError('no agents for step7_searches_2')"})
        self.assertEqual((listed["Bob Stone"]["firm"], listed["Bob Stone"]["investor_key"]), ("Stone Bio", "bobstone"))
        self.assertIn("2 investors stopped by an error", self.asked("final file")[0])
        self.assertFalse(any(i["investor"] != "Cy Young" for i in agents.items["step9_az_check"]))

    def test_an_investor_stopped_by_an_error_is_run_again_once_and_its_rows_join_the_same_file(self):
        agents, failed = FakeAgents(REVIEW, SEARCHES), []

        def hook(step, folder):
            if step == "step4_names_1" and not failed:
                failed.append(step)
                raise RuntimeError("no agents this once")
            agents(step, folder)
        self.write([PAUL, BOB])
        fake = FakeMonid(two_investors())
        path = self.run_engine(fake, agents=hook)
        events = [(e["event"], e["investor"]) for e in self.log() if "error" in e["event"]]
        self.assertEqual(events, [("investor stopped by an error", "Paul Kudlow"),
                                  ("investor run again after an error", "Paul Kudlow")])     # once, and it went through
        self.assertIn("investor Paul Kudlow is run again once after its error", self.said)
        by_investor = {}
        for r in self.sheet(path):
            by_investor.setdefault(r[0], set()).add(r[2])
        self.assertEqual(by_investor, {"Paul Kudlow": {"Marc Chodorow", "Jane Doe", "Alan Turing", "Roger S. McIntyre"},
                                       "Bob Stone": {"Ann Lee"}})
        self.assertEqual([r for r in self.table(path, "Dropped") if not r["person"]], [])
        self.assertIn("0 investors stopped by an error", self.asked("final file")[0])
        sent = [json.dumps(c, sort_keys=True) for c in fake.sent]
        self.assertEqual(len(sent), len(set(sent)))          # the second run reused the saved replies
        dropped = [r["person"] for r in self.table(path, "Dropped") if r["investor_name"] == "Paul Kudlow"]
        self.assertEqual(len(dropped), len(set(dropped)))    # what the stopped run dropped is not listed twice

    def test_an_investor_stopped_again_on_its_second_run_stays_listed(self):
        agents, tries = FakeAgents(REVIEW, SEARCHES), []

        def hook(step, folder):
            if step == "step4_names_1":
                tries.append(step)
                raise RuntimeError("no agents")
            agents(step, folder)
        path = self.run_engine(self.three_investors(), agents=hook)
        self.assertEqual(len(tries), 2)                      # run again once, not more
        self.assertEqual([r["reason"] for r in self.table(path, "Dropped") if not r["person"]],
                         ["investor stopped by an error: RuntimeError('no agents')"])
        self.assertEqual({r[0] for r in self.sheet(path)}, {"Bob Stone", "Cy Young"})

    def test_the_agents_of_a_step_are_20_in_all_over_the_investors_running_at_once(self):
        many = routes()
        many[2] = (GOOGLE, "Paper X Paul Kudlow", {"title": "Paper X", "authors": ["Ada %d Byron" % n for n in range(30)]})
        batches = lambda: len([n for n in os.listdir(os.path.join(self.out, "agent_tasks", "step4_names_1"))
                               if not n.endswith(".verdict.json")])
        self.run_engine(FakeMonid(many))
        self.assertEqual(batches(), 20)                      # one investor: 20 agents
        self.out, self.calls = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.investors = os.path.join(self.out, "investors.json")
        self.write([PAUL, BOB, dict(BOB, name="Cy Young", linkedin="https://www.linkedin.com/in/cyyoung")])
        self.run_engine(FakeMonid(many))
        self.assertEqual(batches(), 6)                       # three investors: 20 // 3 each

    def test_step_5_does_not_wait_and_a_later_reply_still_gives_the_link(self):
        self.write([PAUL, BOB])
        with_link = routes()                                 # Ann's link sits in a step 3 reply of Paul's
        with_link[2] = (GOOGLE, "Paper X Paul Kudlow", [{"title": "Paper X", "authors": ["Jane Doe"]},
                                                        {"name": "Ann Lee", "linkedinUrl": "https://www.linkedin.com/in/ann-lee-5"}])
        bob = full_profile(("Ann Lee",), (), "bobstone")
        del bob[0]["receivedRecommendations"][0]["givenByLink"]
        fake = SlowPaul(with_link + [(PROFILE, "bobstone", anyapi_profile("Bob", "Stone")),
                                     (HARVEST, '"firstName": "Bob"', bob)])

        def say(line):
            if line.startswith("Names for Bob Stone") and not fake.returned:
                threading.Timer(0.3, fake.release.set).start()   # Paul's replies come after Bob's names
        path = self.run_engine(fake, say=say)
        self.assertEqual({r[2]: r[3] for r in self.sheet(path) if r[0] == "Bob Stone"},
                         {"Ann Lee": "https://www.linkedin.com/in/ann-lee-5"})
        read = next(e for e in self.log() if e["event"] == "step 5 read saved replies" and e["investor"] == "Bob Stone")
        self.assertLess(read["replies"], 2 + 2 + 4)          # Bob went on before Paul's replies were in
        late = [e for e in self.log() if e["event"] == "step 5 late link"]
        self.assertEqual([(e["investor"], e["name"]) for e in late], [("Bob Stone", "Ann Lee")])

    def test_step_5_logs_how_many_saved_replies_it_read(self):
        self.run_engine(FakeMonid(routes()))
        read = [e for e in self.log() if e["event"] == "step 5 read saved replies"]
        self.assertEqual([e["investor"] for e in read], ["Paul Kudlow"] * 2)      # after step 4, after step 8
        self.assertEqual(read[0]["replies"], 2 + 4)          # the two profile replies and the entry's four searches
        self.assertGreater(read[1]["replies"], read[0]["replies"])

    def test_each_investor_has_its_own_agent_folders_and_its_own_approval_questions(self):
        self.write([PAUL, BOB])
        self.run_engine(FakeMonid(two_investors()))
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "agent_tasks"))), [
            "step4_names_1", "step7_searches_1", "step7_searches_2", "step8_names_1", "step8_names_2",
            "step8b_deep_search", "step9_az_check", "step9_check1", "step9_check2"])
        self.assertEqual({i["investor"] for i in self.agents.items["step4_names_1"] + self.agents.items["step8_names_1"]},
                         {"Paul Kudlow"})
        self.assertEqual({i["investor"] for i in self.agents.items["step8_names_2"]}, {"Bob Stone"})
        self.assertEqual(self.agents.items["step7_searches_2"],
                         [{"id": "i1", "investor": "Bob Stone", "firm": "Stone Bio", "linkedin": BOB["linkedin"]}])
        listed = self.names_said()
        self.assertEqual(len(listed), 3)                     # Paul's steps 4 and 8, Bob's step 4
        for names in listed:                                 # one investor's names, approved by default
            investor = names.splitlines()[0][len("Names for "):-1]
            self.assertIn(investor, ("Paul Kudlow", "Bob Stone"))
            self.assertTrue(all(", for %s (" % investor in line for line in names.splitlines()[1:-1]))
            self.assertEqual(names.splitlines()[-1], "Approved by default; wealth and fame exclusions: none.")


    def test_a_recommendations_own_link_is_kept_as_is_with_no_review_and_never_paid_for(self):
        profile = full_profile(recommenders=("Marc Chodorow", "Hing W."), papers=())
        profile[0]["receivedRecommendations"][0]["givenByLink"] = "https://www.linkedin.com/in/wardmediadesign"
        fake = FakeMonid([(PROFILE, "paulkudlow", anyapi_profile()), (HARVEST, '"firstName": "Paul"', profile)])
        rows = {r[2]: r[3] for r in self.sheet(self.run_engine(fake))}
        self.assertEqual(rows, {"Marc Chodorow": "https://www.linkedin.com/in/wardmediadesign",
                                "Hing W.": "https://www.linkedin.com/in/hing-w.-1"})
        self.assertFalse(any(e in (HARVEST, SALES_NAV, PERSON) and ("Marc" in json.dumps(i) or "Hing" in json.dumps(i))
                             for e, i in fake.sent))
        self.assertNotIn("step4_names_1", self.agents.items)               # nothing for the agents to review
        self.assertNotIn("FLAGGED", self.names_said()[0])

    def test_a_recommendation_with_no_link_goes_to_the_name_review(self):
        profile = full_profile(papers=())
        del profile[0]["receivedRecommendations"][0]["givenByLink"]
        fake = FakeMonid([(PROFILE, "paulkudlow", anyapi_profile()), (HARVEST, '"firstName": "Paul"', profile)])
        self.run_engine(fake)
        self.assertEqual([i["name_as_found"] for i in self.agents.items["step4_names_1"]], ["Marc Chodorow"])

    # ---- B: the agents' name review, then the user ---------------------------------------

    def test_names_go_to_the_agents_with_their_reply_text_before_the_user_sees_them(self):
        self.run_engine(FakeMonid(routes()))
        items = {i["name_as_found"]: i for i in self.agents.items["step4_names_1"] if i["kind"] == "name"}
        self.assertEqual(set(items), {"Paul Kudlow", "RS McIntyre", "Roger S. McIntyre", "Jane Doe", "Omega Funds"})
        self.assertIn("University of Toronto", items["Jane Doe"]["reply_text"])
        self.assertTrue(os.path.exists(items["Jane Doe"]["reply_file"]))
        self.assertEqual((items["Jane Doe"]["investor"], items["Jane Doe"]["source_type"]), ("Paul Kudlow", "paper"))
        self.assertTrue(os.path.isdir(os.path.join(self.out, "agent_tasks", "step4_names_1")))
        first = self.names_said()[0]
        self.assertTrue(first.startswith("Names for Paul Kudlow:\n"))
        self.assertIn("Roger S. McIntyre, for Paul Kudlow (paper)", first)
        self.assertEqual(first.count("McIntyre"), 1)                     # expanded, and listed once
        for junk in ("Omega Funds", "RS McIntyre", ". Paul Kudlow,"):
            self.assertNotIn(junk, first)

    def test_code_applies_no_name_rules_of_its_own(self):
        odd = routes()
        odd[2] = (GOOGLE, "Paper X Paul Kudlow", {"title": "Paper X", "authors": ["sonali de Rycker", "Jordan Boston"]})
        self.run_engine(FakeMonid(odd), agents=FakeAgents({}, SEARCHES))
        first = self.names_said()[0]
        self.assertIn("sonali de Rycker", first)
        self.assertIn("Jordan Boston", first)

    def test_every_name_list_is_approved_by_default_with_no_question_and_is_printed_and_logged(self):
        path = self.run_engine(FakeMonid(routes()))
        self.assertEqual([q for q in self.ask.asked if "approve" in q.lower() or "wealth" in q.lower()], [])
        first = self.names_said()[0]
        for name in ("Marc Chodorow", "Jane Doe", "Roger S. McIntyre"):
            self.assertIn("%s, for Paul Kudlow (" % name, first)
        self.assertTrue(first.endswith("Approved by default; wealth and fame exclusions: none."))
        logged = [e for e in self.log() if e["event"] == "names approved by default; wealth and fame exclusions: none"]
        self.assertEqual((logged[0]["investor"], logged[0]["names"]),
                         ("Paul Kudlow", ["Marc Chodorow", "Roger S. McIntyre", "Jane Doe"]))
        self.assertEqual(len(logged), 2)                     # after step 4 and after step 8
        self.assertEqual({r[2] for r in self.sheet(path)}, {"Marc Chodorow", "Jane Doe", "Roger S. McIntyre", "Alan Turing"})
        self.assertFalse(hasattr(engine_module.Engine, "numbers"))       # the question code is gone
        self.assertFalse(hasattr(engine_module.Engine, "user_approval"))

    # ---- steps 5 and 6, H and I ----------------------------------------------------------

    def test_step_5_a_link_from_the_raw_files_is_free(self):
        fake = FakeMonid(routes())
        self.run_engine(fake)
        self.assertFalse(any(e in (HARVEST, PERSON) and "Alan" in json.dumps(i) for e, i in fake.sent))

    def test_step_5_reads_links_from_all_saved_replies_of_this_run_whoever_they_were_asked_for(self):
        other = routes()
        other[3] = (HARVEST, '"firstName": "Jane"', found_profile("Jane", "Doe", "University of Toronto", "jane-doe-7")
                    + [{"name": "Alan Turing", "linkedinUrl": "https://www.linkedin.com/in/alan-turing-99"}])
        other[6] = (DDG, "Paul Kudlow co-founded", {"organic_results": [{
            "snippet": "Paul Kudlow co-founded TrendMD with Alan Turing in 2014."}]})
        fake = FakeMonid(other)
        path = self.run_engine(fake)                         # Alan's link sits in the reply asked for Jane
        self.assertEqual({r[2]: r[3] for r in self.sheet(path)}["Alan Turing"], "https://www.linkedin.com/in/alan-turing-99")
        self.assertFalse(any(e in (HARVEST, SALES_NAV, PERSON) and "Alan" in json.dumps(i) for e, i in fake.sent))

    def test_step_6_order_is_harvestapi_then_sales_navigator_and_apollo_only_with_a_domain(self):
        fake = FakeMonid(routes())
        self.run_engine(fake)
        self.assertEqual([e for e, i in fake.sent if "Roger" in json.dumps(i)], [HARVEST, SALES_NAV])
        self.assertIn((HARVEST, {"body": {"profileScraperMode": "Full", "firstName": "Roger", "lastName": "McIntyre",
                                          "strictSearch": True, "maxItems": 5}}), fake.sent)
        self.assertIn((SALES_NAV, {"body": {"query": "Roger S. McIntyre"}}), fake.sent)
        self.assertEqual(fake.count(APOLLO), 0)

    def with_domain(self):
        changed = routes()
        changed[2] = (GOOGLE, "Paper X Paul Kudlow", {"title": "Paper X", "authors": [{"name": "Ann Lee", "domain": "lee.bio"}]})
        return changed

    def test_step_6_apollo_is_called_when_the_domain_is_known(self):
        fake = FakeMonid(self.with_domain())
        self.run_engine(fake)
        self.assertEqual([e for e, i in fake.sent if "Ann" in json.dumps(i)], [HARVEST, APOLLO, SALES_NAV])
        self.assertIn((APOLLO, {"queryParams": {"name": "Ann Lee", "domain": "lee.bio"}}), fake.sent)

    def test_price_never_decides_the_order_of_calls(self):
        cheap_last = Tool("anyapi", "/linkedin.search_leads", 0.00001)
        dear_first = Tool("apify", "/harvestapi/linkedin-profile-search-by-name", 9.0)
        with mock.patch.object(engine_module, "SALES_NAVIGATOR", cheap_last), \
                mock.patch.object(engine_module, "HARVEST", dear_first):
            fake = FakeMonid(self.with_domain())
            self.run_engine(fake, budget=1000)
        self.assertEqual([e for e, i in fake.sent if "Ann" in json.dumps(i)], [HARVEST, APOLLO, SALES_NAV])

    def test_step_6_a_found_link_stops_before_the_later_tools(self):
        fake = FakeMonid(routes())
        self.run_engine(fake)
        self.assertEqual([e for e, i in fake.sent if "Jane" in json.dumps(i) or "jane" in json.dumps(i)], [HARVEST, PERSON])

    def test_step_6_on_a_rate_limit_the_person_moves_on_to_the_next_tool(self):
        on_next_tool = routes() + [(SALES_NAV, "Jane Doe", found_profile("Jane", "Doe", "University of Toronto", "jane-doe-7"))]
        fake = FakeMonid(on_next_tool, rate_limited=[(HARVEST, '"firstName": "Jane"')])
        rows = {r[2]: r[3] for r in self.sheet(self.run_engine(fake))}
        self.assertEqual(rows["Jane Doe"], "https://www.linkedin.com/in/jane-doe-7")
        self.assertEqual([e for e, i in fake.sent if "Jane" in json.dumps(i)], [HARVEST, SALES_NAV])

    def test_a_step_6_link_is_checked_with_everyinfra_person_profile(self):
        fake = FakeMonid(routes())
        self.run_engine(fake)
        self.assertIn((PERSON, {"body": {"username": "https://www.linkedin.com/in/jane-doe-7"}}), fake.sent)
        self.assertEqual(fake.count(PERSON), 1)              # only step 6 links are checked

    def test_a_namesake_found_by_the_check_loses_the_link(self):
        namesake = [r for r in routes() if r[0] != PERSON] + [
            (PERSON, "jane-doe-7", {"experience": [{"companyName": "Acme Plumbing"}], "industry": "Construction"})]
        fake = FakeMonid(namesake)
        path = self.run_engine(fake)
        self.assertFalse({r[2]: r[3] for r in self.sheet(path)}["Jane Doe"])       # no link any more
        self.assertTrue(any(e["event"] == "link removed: a namesake" for e in self.log()))
        self.assertEqual([e for e, i in fake.sent if "Jane" in json.dumps(i) or "jane" in json.dumps(i)],
                         [HARVEST, PERSON, SALES_NAV])       # on to the next tool

    def test_a_link_that_could_not_be_checked_does_not_count(self):
        fake = FakeMonid(routes(), rate_limited=[(PERSON, "jane-doe-7")])
        path = self.run_engine(fake, agents=FakeAgents(REVIEW, SEARCHES, check2={"Jane Doe": "no link"}))
        self.assertNotIn("Jane Doe", {r[2] for r in self.sheet(path)})
        self.assertEqual(self.dropped(path)["Jane Doe"],
                         "final check (agents), check 2: no link; deep check DROP_ROW: Paul Kudlow; step 6 found a "
                         "link but it could not be checked, so it does not count")

    def test_step_6_stops_at_30_linked(self):
        recommenders = ["%s%sla %s%srton" % (a, b, a, b) for a in "BDFGHK" for b in "aeiou"]    # 30 with their links
        fake = FakeMonid([(PROFILE, "paulkudlow", anyapi_profile()),
                          (HARVEST, '"firstName": "Paul"', full_profile(recommenders)),
                          (GOOGLE, "Paper X Paul Kudlow", {"title": "Paper X", "authors": ["Jane Doe", "John Roe"]})])
        path = self.run_engine(fake)
        self.assertEqual(len([r for r in self.sheet(path) if r[3]]), 30)
        self.assertFalse(any(e in (HARVEST, SALES_NAV) and "Jane" in json.dumps(i) for e, i in fake.sent))
        self.assertTrue(any(e["event"] == "link-finding stopped at 30 linked" for e in self.log()))

    # ---- C and step 7 --------------------------------------------------------------------

    def other_source_calls(self, fake):
        return [(e, i) for e, i in fake.sent if "Paul Kudlow TrendMD" in json.dumps(i)
                or "Paul Kudlow co-founded" in json.dumps(i)]

    def test_step_7_an_agent_writes_the_searches_and_the_four_tools_run_them(self):
        fake = FakeMonid(routes())
        self.run_engine(fake)
        self.assertEqual(self.agents.items["step7_searches_1"],
                         [{"id": "i1", "investor": "Paul Kudlow", "firm": "TrendMD", "linkedin": PAUL["linkedin"]}])
        self.assertEqual(sorted(e for e, _ in self.other_source_calls(fake)),
                         sorted([GOOGLE, OVERVIEW, AI_MODE, DDG] * 2 + [YOUTUBE]))
        self.assertIn("step8_names_1", self.agents.items)      # their names are reviewed by agents too

    def test_step_7_also_runs_youtube_and_the_industry_site_searches(self):
        fake = FakeMonid(routes())
        self.run_engine(fake)
        self.assertIn((YOUTUBE, {"queryParams": {"q": "Paul Kudlow TrendMD"}}), fake.sent)
        for site in engine_module.INDUSTRY_SITES:
            q = "site:%s Paul Kudlow" % site
            self.assertIn((DDG, {"queryParams": {"q": q, "m": 20}}), fake.sent)
            self.assertIn((GOOGLE, {"body": {"query": q}}), fake.sent)
            self.assertIn((OVERVIEW, {"body": {"prompt": q}}), fake.sent)
        self.assertEqual(len(engine_module.INDUSTRY_SITES), 15)
        self.assertFalse(any(e == AI_MODE and "site:" in json.dumps(i) for e, i in fake.sent))

    def page_routes(self):
        return routes() + [
            (GOOGLE, "site:techcrunch.com Paul Kudlow", {"results": [
                {"title": "Paul Kudlow raises a round", "link": "https://techcrunch.com/kudlow"},
                {"title": "Somebody else raises a round", "link": "https://techcrunch.com/other"}]}),
            (YOUTUBE, "Paul Kudlow", {"videos": [{"title": "Paul Kudlow talks", "url": "https://youtube.com/watch?v=1"}]}),
            (PAGE, "techcrunch.com/kudlow", {"text": "Paul Kudlow co-founded TrendMD with Grace Hopper in 2014."})]

    def test_step_7_reads_the_page_of_every_web_or_industry_hit_that_names_the_investor(self):
        fake = FakeMonid(self.page_routes())
        path = self.run_engine(fake)
        self.assertEqual(sorted(i["body"]["url"] for e, i in fake.sent if e == PAGE),      # not the other hit,
                         ["https://techcrunch.com/kudlow", "https://www.linkedin.com/in/alan-turing-99"])   # not YouTube's
        self.assertIn("Grace Hopper", {r[2] for r in self.sheet(path)})       # a name read from the page

    def test_a_rate_limited_page_read_is_never_dropped_before_the_bell(self):
        page_2 = "/onpage/content-parsing"
        limits = [(PAGE, "techcrunch.com/kudlow", None)] * 4 + [(page_2, "techcrunch.com/kudlow", None)] * 5
        fake = FakeMonid(self.page_routes() + [(page_2, "techcrunch.com/kudlow",
                         {"text": "Paul Kudlow co-founded TrendMD with Grace Hopper in 2014."})], limited_once=limits)
        path = self.run_engine(fake)
        self.assertEqual(sum(1 for e, i in fake.sent if e == page_2 and "kudlow" in json.dumps(i)), 6)
        self.assertFalse([e for e in self.log() if e["event"] == "call not made" and e["tool"] in (PAGE, page_2)])
        self.assertIn(engine_module.PAGE_WAIT, self.slept)
        self.assertIn("Grace Hopper", {r[2] for r in self.sheet(path)})       # read from DataForSEO in the end

    # ---- R: the agents pull names from the full replies themselves -----------------------

    def test_the_full_text_of_every_step_3_and_step_7_reply_goes_to_the_name_review_agents(self):
        fake = FakeMonid(self.page_routes())
        self.run_engine(fake)
        step4 = [i for i in self.agents.items["step4_names_1"] if i["kind"] == "reply"]
        self.assertEqual(len(step4), 4)                      # the entry's four searches
        google = next(i for i in step4 if "Jane Doe" in i["reply_text"])
        self.assertEqual((google["investor"], google["entry"]), ("Paul Kudlow", "Paper X"))
        with open(google["reply_file"]) as f:
            self.assertEqual(json.loads(google["reply_text"]), json.load(f)["reply"]["output"])
        step8 = [i for i in self.agents.items["step8_names_1"] if i["kind"] == "reply"]
        self.assertEqual(len(step8), 8 + 45 + 1 + 2)         # the agent's, industry, YouTube, the two page reads
        self.assertTrue(any("Grace Hopper" in i["reply_text"] for i in step8))

    def test_a_name_an_agent_pulls_from_a_reply_with_its_quote_goes_to_the_user_and_the_sheet(self):
        pulled = {"University of Toronto": [
                      {"name": "Jane Doe", "quote": "Jane Doe, University of Toronto", "tie": "author"},
                      {"name": "Omega Funds", "quote": "Omega Funds", "tie": "team"}],
                  "in 2014": [{"name": "Alan Turing", "quote": "co-founded TrendMD with Alan Turing", "tie": "cofounder",
                               "company": "TrendMD"}]}
        bare = routes()
        bare[2] = (GOOGLE, "Paper X Paul Kudlow", {"results": [{
            "title": "Paper X", "snippet": "Jane Doe, University of Toronto; Omega Funds"}]})   # no structured list
        path = self.run_engine(FakeMonid(bare), agents=FakeAgents(REVIEW, SEARCHES, pulled=pulled))
        self.assertIn("Jane Doe, for Paul Kudlow (paper)", self.names_said()[0])
        rows = {r[2]: r for r in self.sheet(path)}
        self.assertEqual(rows["Jane Doe"][3:], ["https://www.linkedin.com/in/jane-doe-7", "paper"] + self.written("Jane Doe"))
        facts = next(i for i in self.agents.items["step9_az_check"] if i["name"] == "Jane Doe")["engine_facts"]
        self.assertEqual(facts, {"title": "Paper X", "journal": "Journal Y", "year": "2019",
                                 "quote": "Jane Doe, University of Toronto"})
        self.assertEqual(len([r for r in self.sheet(path) if r[2] == "Alan Turing"]), 1)   # code read him too: one row
        self.assertEqual(self.dropped(path)["Omega Funds"], "the reply gives no company for the outreach template")

    # ---- S and T: the agents go deep on the authoring ------------------------------------

    def test_the_agents_authoring_facts_go_to_the_row_and_a_co_author_is_always_strong(self):
        deep = routes()
        deep[2] = (GOOGLE, "Paper X Paul Kudlow", {"results": [{
            "title": "Paper X: the full title", "authors": ["Paul Kudlow", "Jane Doe"] + ["Author %d" % n for n in range(9)],
            "snippet": "The Lancet, 2020. Jane Doe, University of Toronto, corresponding author"}]})
        facts = {"title": "Paper X: the full title", "journal": "The Lancet", "year": "2020", "part": "corresponding author"}
        self.run_engine(FakeMonid(deep), agents=FakeAgents(REVIEW, SEARCHES, authoring={"Jane Doe": facts}))
        item = next(i for i in self.agents.items["step4_names_1"] if i.get("name_as_found") == "Jane Doe")
        self.assertEqual((item["source_type"], item["title"]), ("paper", "Paper X"))
        row = next(i for i in self.agents.items["step9_az_check"] if i["name"] == "Jane Doe")    # for the A-Z agent,
        self.assertEqual(row["engine_facts"], facts)                     # who writes the outreach columns
        engine_row = dict(row["engine_facts"], type="paper", investor="Paul Kudlow", authors=11)
        self.assertEqual([output.hook(engine_row), output.opener(engine_row), output.strength(engine_row)], [
            "Co-authored 'Paper X: the full title' (The Lancet, 2020), corresponding author",
            "I saw you co-authored 'Paper X: the full title' (The Lancet, 2020) with Paul Kudlow", "strong"])

    def step_7_lists(self):
        return routes() + [(GOOGLE, "site:pubmed.ncbi.nlm.nih.gov Paul Kudlow", {"results": [{
            "title": "Paper Z", "authors": ["Ada Byron", "Max Born"], "inventors": ["Bo Chen"],
            "snippet": "Paper Z. Nature, 2021. Patent US123 for the method. Lise Meitner was co-first author."}]})]

    def test_step_7_co_authors_and_co_inventors_are_kept_when_the_agents_give_the_title(self):
        authoring = {"Ada Byron": {"title": "Paper Z", "journal": "Nature", "year": "2021"},
                     "Bo Chen": {"title": "the method", "number": "US123"}}
        pulled = {"Lise Meitner": [{"name": "Lise Meitner", "quote": "Lise Meitner was co-first author", "tie": "author",
                                    "title": "Paper Z", "journal": "Nature", "year": "2021", "part": "co-first author"},
                                   {"name": "Patent US", "quote": "Patent US123", "tie": "inventor"}]}
        path = self.run_engine(FakeMonid(self.step_7_lists()),
                               agents=FakeAgents(REVIEW, SEARCHES, authoring=authoring, pulled=pulled))
        rows = {r[2]: r[4] for r in self.sheet(path)}
        self.assertEqual((rows["Ada Byron"], rows["Lise Meitner"], rows["Bo Chen"]), ("paper", "paper", "patent"))
        facts = {i["name"]: i["engine_facts"] for i in self.agents.items["step9_az_check"]}
        self.assertEqual(facts["Ada Byron"], {"title": "Paper Z", "journal": "Nature", "year": "2021"})
        self.assertEqual(facts["Lise Meitner"], {"title": "Paper Z", "journal": "Nature", "year": "2021",
                                                 "part": "co-first author",     # her part, as the reply says it
                                                 "quote": "Lise Meitner was co-first author"})
        self.assertEqual(facts["Bo Chen"], {"title": "the method", "number": "US123"})
        dropped = self.dropped(path)                         # no title from the agents: dropped, as before
        self.assertEqual(dropped["Max Born"], "a co-author with no title in the reply for the outreach template")
        self.assertEqual(dropped["Patent US"], "a co-inventor with no title in the reply for the outreach template")

    def test_an_authoring_fact_that_is_not_in_the_reply_makes_the_verdict_incomplete(self):
        from wpe3 import agents
        item = {"id": "n1", "kind": "name", "name_as_found": "Jane Doe", "reply_file": "none",
                "reply_text": "Paper Z. Nature, 2021. Jane Doe, corresponding author"}
        keep = {"verdict": "keep", "name": "Jane Doe", "quote": "Jane Doe, corresponding author", "title": "Paper Z",
                "journal": "Nature", "year": "2021", "part": "corresponding author"}
        self.assertTrue(agents.review_verdict(keep, item))
        for fact, guess in (("title", "Paper Q"), ("journal", "Science"), ("year", "2019"), ("part", "co-first author"),
                            ("number", "US9"), ("year", 2021)):
            self.assertFalse(agents.review_verdict(dict(keep, **{fact: guess}), item), fact)
        full = dict(item, kind="reply")
        name = {"name": "Jane Doe", "quote": "Jane Doe, corresponding author", "tie": "author", "title": "Paper Z"}
        self.assertTrue(agents.review_verdict({"names": [name]}, full))
        self.assertFalse(agents.review_verdict({"names": [dict(name, title="Paper Q")]}, full))

    def test_step_7_runs_at_exactly_9_and_is_skipped_at_10(self):
        for count, expected in ((9, 9), (10, 0)):
            self.calls = tempfile.mkdtemp()
            self.out = tempfile.mkdtemp()
            recommenders = ["%sala %sarton" % (c, c) for c in "BDFGHKLMNP"[:count]]
            fake = FakeMonid([(PROFILE, "paulkudlow", anyapi_profile()),
                              (HARVEST, '"firstName": "Paul"', full_profile(recommenders, papers=()))])
            self.run_engine(fake)
            self.assertEqual(len(self.other_source_calls(fake)), expected, count)
            self.assertEqual("step7_searches_1" in self.agents.items, count == 9)

    def test_a_list_the_template_cannot_use_is_on_the_dropped_sheet(self):
        other = routes()
        other[2] = (GOOGLE, "Paper X Paul Kudlow", {"title": "Paper X", "inventors": ["Bo Chen"], "team": ["Cy Young"]})
        dropped = self.dropped(self.run_engine(FakeMonid(other)))
        self.assertEqual(dropped["Bo Chen"], "a inventor list that is not for a patent entry: no title for the template")
        self.assertEqual(dropped["Cy Young"], "the reply gives no company for the outreach template")

    # ---- D, E and the run rules ----------------------------------------------------------

    def test_saved_replies_are_reused_under_a_new_out_folder_and_nothing_is_paid_twice(self):
        self.run_engine(FakeMonid(routes(), charges={HARVEST: 0.04}))
        self.out = tempfile.mkdtemp()                        # a new --out, the same --calls
        second = FakeMonid(routes(), charges={HARVEST: 0.04})
        self.assertEqual(len(self.sheet(self.run_engine(second))), 4)
        self.assertEqual(second.sent, [])
        self.assertIn("Spent $0.00 of $10.00", self.ask.asked[-1])
        self.assertNotIn("Saved replies: 0 in", self.ask.asked[0])

    def test_replies_saved_by_the_8_dec_runs_are_reused(self):
        os.mkdir(os.path.join(self.old, "replies"))
        with open(os.path.join(self.old, "ledger.jsonl"), "w") as f:
            f.write(json.dumps({"ev": "asked", "key": "k1", "tool": "anyapi:/linkedin.profile",
                                "input": {"body": {"url": PAUL["linkedin"]}}}) + "\n")
            f.write(json.dumps({"ev": "answered", "key": "k1", "reply": "replies/k1.r.json", "status": "COMPLETED"}) + "\n")
        with open(os.path.join(self.old, "replies", "k1.r.json"), "w") as f:
            json.dump({"status": "COMPLETED", "output": anyapi_profile()}, f)
        fake = FakeMonid(routes())
        self.assertEqual(len(self.sheet(self.run_engine(fake))), 4)
        self.assertEqual(fake.count(PROFILE), 0)
        self.assertIn("1 from the 8 Dec runs", self.ask.asked[0])

    def test_a_rate_limited_source_call_waits_what_monid_names_and_is_sent_again(self):
        fake = FakeMonid(routes(), limited_once=[(PROFILE, "paulkudlow", 5), (PROFILE, "paulkudlow", 7)])
        path = self.run_engine(fake)
        self.assertEqual((fake.count(PROFILE), self.slept), (3, [5, 7]))
        self.assertEqual(len(self.sheet(path)), 4)

    def test_a_rate_limit_wait_of_0_still_pauses(self):
        fake = FakeMonid(routes(), limited_once=[(PROFILE, "paulkudlow", 0)])
        self.run_engine(fake)
        self.assertEqual((fake.count(PROFILE), self.slept), (2, [1]))

    def test_a_rate_limit_wait_past_the_bell_is_not_waited(self):
        fake = FakeMonid(routes(), limited_once=[(PROFILE, "paulkudlow", 39166)])
        self.run_engine(fake, bell=100)
        self.assertEqual((fake.count(PROFILE), self.slept), (1, []))

    def test_after_the_bell_no_new_calls(self):
        fake = FakeMonid(routes())
        path = self.run_engine(fake, bell=100, now=lambda: 100)
        self.assertEqual((fake.sent, self.sheet(path)), ([], []))

    def test_budget_reached_means_no_more_paid_calls(self):
        fake = FakeMonid(routes(), charges={PROFILE: 1.0})
        self.run_engine(fake, budget=1)
        self.assertEqual([e for e, _ in fake.sent], [PROFILE])
        self.assertIn("Spent $1.00 of $1.00 (overspend of $5 or less: TRUE)", self.ask.asked[-1])

    def test_a_call_type_stop_asks_nobody_only_the_default_tools_continue(self):
        papers = ["Paper %d" % n for n in range(25)]
        fake = FakeMonid([(PROFILE, "paulkudlow", anyapi_profile()),
                          (HARVEST, '"firstName": "Paul"', full_profile((), papers))])
        self.run_engine(fake)
        self.assertEqual(len(self.ask.asked), 2)                                  # the budget and the final gate
        events = {(e["event"], e["tool"]) for e in self.log() if "call type" in e["event"]}
        self.assertEqual(events, {("call type stop approved by default", "mrscraper:/serp/google"),
                                  ("call type stopped", "litescrape:/google/ai-mode"),
                                  ("call type stop approved by default", "litescrape:/duckduckgo/search"),
                                  ("call type stop approved by default", "anyapi:/google.ai_overview_preview")})
        self.assertEqual(fake.count(OVERVIEW), 25 + 2 + 15)                       # count reset: every call goes out
        self.assertEqual(fake.count(DDG), 25 + 2 + 15)
        for stopped in (AI_MODE,):
            self.assertLessEqual(fake.count(stopped), 25)                         # stays stopped: step 7 not sent
        self.assertTrue(any(e["event"] == "call not made" and e["why"] == "call type stopped" for e in self.log()))

    # ---- F: a code change during the run -------------------------------------------------

    def changing_code(self):
        looks = []

        def fingerprint():
            looks.append(1)
            return "code at start" if len(looks) < 3 else "changed code"
        return fingerprint

    def test_a_mid_run_code_change_is_applied_only_after_the_user_types_approve(self):
        restarts = []
        ask = answers(**dict({"code changed": "Approve"}, **YES))
        self.run_engine(FakeMonid(routes()), ask=ask, fingerprint=self.changing_code(),
                        restart=lambda: restarts.append(1))
        question = self.asked("code changed")[0]
        self.assertEqual(len(restarts), 1)
        for lost in ("Lost: the budget signature", "spend count ($0.00 spent", "names approved", "call-type stop counts",
                     "no call is in flight", "every saved reply and agent verdict file is kept"):
            self.assertIn(lost, question)

    def test_an_approved_code_change_restarts_the_whole_run(self):
        fake, asks, before = FakeMonid(routes(), charges={GOOGLE: 0.5}), [], []

        def again():
            asks.append(answers(**YES))
            before.append(len(fake.sent))
            raise SystemExit(self.run_engine(fake, ask=asks[-1]))     # as the real restart: the command anew
        first = answers(**dict({"code changed": "Approve"}, **YES))
        with self.assertRaises(SystemExit) as done:
            self.run_engine(fake, ask=first, fingerprint=self.changing_code(), restart=again)
        self.assertIn("restarts the whole run on the new code: the budget is signed again, the spend counts from $0 "
                      "and the saved replies are reused", next(q for q in first.asked if "code changed" in q))
        self.assertEqual(len([q for q in asks[0].asked if "Sign?" in q]), 1)      # the budget is signed again
        sent = [json.dumps(c, sort_keys=True) for c in fake.sent]
        self.assertEqual(len(sent), len(set(sent)))                               # saved replies reused: none paid twice
        self.assertGreater(sum(1 for e, i in fake.sent[:before[0]] if e == GOOGLE), 0)   # spent before the restart
        self.assertIn("Spent $%.2f of" % (sum(1 for e, i in fake.sent[before[0]:] if e == GOOGLE) * 0.5),
                      asks[0].asked[-1])                                           # the spend counts from $0
        self.assertEqual(len(self.sheet(done.exception.code)), 4)

    def test_the_code_change_question_shows_the_other_investors_calls_in_flight(self):
        self.write([PAUL, BOB])
        fake, looks = SlowPaul(two_investors()), []

        def ask(question):
            if "code changed" in question:
                fake.release.set()
            return self.ask_all(question)
        self.ask_all = answers(**dict({"code changed": "later"}, **YES))
        self.run_engine(fake, ask=ask, restart=lambda: self.fail("restarted"),
                        fingerprint=lambda: "changed code" if looks.append(1) or len(looks) > 1 else "code at start")
        asked = [q for q in self.ask_all.asked if "code changed" in q]
        self.assertEqual(len(asked), 1)                      # asked once, whoever looks
        self.assertIn("Not lost: the 1 calls in flight (after the restart Monid is asked for each one's reply by "
                      "its run id", asked[0])                # Paul's profile call, out while Bob is between steps

    def test_what_would_be_lost_is_shown_again_when_it_changed_before_the_restart(self):
        self.write([PAUL, BOB])
        fake, looks, restarts = SlowPaul(two_investors(), charges={PROFILE: 0.5}), [], []

        def ask(question):
            if "code changed" in question and not fake.returned:
                fake.release.set()                           # while the user answers, Paul's call returns
                for _ in range(500):
                    if os.path.exists(pauls_reply):
                        break
                    time.sleep(0.01)
            return self.ask_all(question)
        self.ask_all = answers(**dict({"code changed": "Approve"}, **YES))
        pauls_reply = os.path.join(self.calls, call_key(engine_module.PROFILE, {"body": {"url": PAUL["linkedin"]}}) + ".json")
        self.run_engine(fake, ask=ask, restart=lambda: restarts.append(self.ask_all.asked[-1]),
                        fingerprint=lambda: "changed code" if looks.append(1) or len(looks) > 1 else "code at start")
        asked = [q for q in self.ask_all.asked if "code changed" in q]
        self.assertIn("($0.50 spent)", asked[0])             # Bob's profile call; Paul's is out
        self.assertIn("the 1 calls in flight", asked[0])
        self.assertGreater(len(asked), 1)                    # not restarted on what was shown before
        self.assertIn("($1.00 spent)", asked[1])
        self.assertEqual(len(restarts), 1)
        self.assertEqual(restarts[0], asked[-1])             # restarted on the last thing shown, unchanged

    def test_any_other_answer_keeps_the_code_frozen_and_is_asked_once(self):
        restarts = []
        ask = answers(**dict({"code changed": "approve it later"}, **YES))
        path = self.run_engine(FakeMonid(routes()), ask=ask, fingerprint=self.changing_code(),
                               restart=lambda: restarts.append(1))
        self.assertEqual((restarts, len(self.asked("code changed"))), ([], 1))
        self.assertEqual(len(self.sheet(path)), 4)

    def test_unchanged_code_asks_nothing(self):
        self.run_engine(FakeMonid(routes()))
        self.assertEqual(self.asked("code changed"), [])

    def test_the_code_fingerprint_follows_the_files_on_disk(self):
        self.assertEqual(cli.code_fingerprint(), cli.code_fingerprint())
        self.assertEqual(len(cli.code_fingerprint()), 64)

    # ---- refused calls -------------------------------------------------------------------

    def test_a_5xx_refusal_is_tried_again_then_switched_and_counted_under_the_tool_really_used(self):
        fake = FakeMonid(routes() + [(GOOGLE, "Paper X", {"results": [{"title": "Paper X", "authors": ["Ann Lee"]}]})],
                         refused={DDG: 503})
        counted = []
        with mock.patch("wpe3.monid.Stops.count", autospec=True,
                        side_effect=lambda stops, tool, names, repeats=0: counted.append(tool.endpoint)):
            self.run_engine(fake)
        entry = [i for e, i in fake.sent if e == DDG and i["queryParams"]["q"] == "Paper X"]
        self.assertEqual(len(entry), 1 + engine_module.REFUSED_TRIES)             # sent, then tried again 3 times
        self.assertIn((GOOGLE, {"body": {"query": "Paper X"}}), fake.sent)       # then the other tool
        switched = [e for e in self.log() if e["event"] == "tool switched"]
        self.assertTrue(all((e["tool"], e["to"], e["why"]) == (DDG, GOOGLE, "refused: HTTP 503") for e in switched))
        self.assertNotIn(DDG, counted)                       # no DuckDuckGo call returned: none is counted
        self.assertEqual(counted.count(GOOGLE), fake.count(GOOGLE))              # the switched calls, under Google
        self.assertEqual(self.slept.count(5) + self.slept.count(10) + self.slept.count(15), 3 * len(switched))

    def test_a_4xx_refusal_does_not_switch_the_call_is_not_made_and_logged(self):
        fake = FakeMonid(routes(), refused={DDG: (422, "INVALID_INPUT"), PAGE: 403})
        self.run_engine(fake)
        self.assertEqual([e for e in self.log() if e["event"] == "tool switched"], [])
        self.assertFalse(any(e == "/onpage/content-parsing" for e, _ in fake.sent))
        self.assertNotIn((GOOGLE, {"body": {"query": "Paper X"}}), fake.sent)
        refused = [e for e in self.log() if e["event"] == "call not made" and e["tool"] == DDG]
        self.assertEqual({e["why"] for e in refused}, {"refused: HTTP 422 INVALID_INPUT"})
        self.assertEqual(len(refused), fake.count(DDG))      # each sent once: no second try, no switch

    def entry_ddg(self, fake):
        return [i for e, i in fake.sent if e == DDG and i["queryParams"]["q"] == "Paper X"]

    def test_a_5xx_with_monids_own_error_code_is_tried_again_and_switched_one_without_is_not(self):
        coded = FakeMonid(routes(), refused={DDG: (500, "PROVIDER_ERROR")})
        self.run_engine(coded)
        self.assertEqual(len(self.entry_ddg(coded)), 1 + engine_module.REFUSED_TRIES)
        self.assertIn((GOOGLE, {"body": {"query": "Paper X"}}), coded.sent)
        self.out, self.calls = tempfile.mkdtemp(), tempfile.mkdtemp()
        bare = FakeMonid(routes(), refused={DDG: 500})
        self.run_engine(bare)
        self.assertEqual(len(self.entry_ddg(bare)), 1)
        self.assertNotIn((GOOGLE, {"body": {"query": "Paper X"}}), bare.sent)
        self.assertEqual([e for e in self.log() if e["event"] == "tool switched"], [])

    def test_a_502_or_504_with_no_run_list_is_sent_again_once_never_switched(self):
        fake = FakeMonid(routes(), unanswered=[DDG], list_fails=True)        # Monid's run list cannot be asked
        self.run_engine(fake)
        self.assertEqual(len(self.entry_ddg(fake)), 2)       # put back once (user, 9 Dec), where there were 8
        self.assertNotIn((GOOGLE, {"body": {"query": "Paper X"}}), fake.sent)
        self.assertEqual([e for e in self.log() if e["event"] == "tool switched"], [])
        self.assertTrue(any(e["event"] == "run list lookup failed: sent again once" for e in self.log()))
        self.assertFalse(any(s in (5, 10, 15) for s in self.slept))          # no refusal retries
        self.out, self.calls = tempfile.mkdtemp(), tempfile.mkdtemp()
        listed = FakeMonid(routes(), unanswered=[DDG])       # the run list answers: no such run
        self.run_engine(listed)
        self.assertEqual(len(self.entry_ddg(listed)), 2)     # sent again once, never a second time
        self.assertIn("calls sent again (Monid's record showed no charge, or its run list had no such run)",
                      self.ask.asked[-1])
        self.assertNotIn(" 0 calls sent again", self.ask.asked[-1])

    def test_a_call_that_stays_rate_limited_waits_3_times_then_switches_or_keeps_waiting(self):
        always = [(DDG, "Paper X", 5)] * 50 + [(PROFILE, "bobstone", 7)] * 50
        self.write([PAUL, BOB])
        fake = FakeMonid(two_investors(), limited_once=always)
        self.run_engine(fake)
        self.assertEqual(len(self.entry_ddg(fake)), 1 + engine_module.RATE_LIMIT_TRIES)
        self.assertIn((GOOGLE, {"body": {"query": "Paper X"}}), fake.sent)       # then the other tool
        self.assertEqual(fake.count(PROFILE), 1 + (50 + 1))  # Paul's, and Bob's: no other tool, so it kept waiting
        self.assertEqual((self.slept.count(5), self.slept.count(7)), (3, 50))
        self.assertTrue(any(e["event"] == "tool switched" and e["why"] == "rate limited" for e in self.log()))
        self.assertFalse(any(e["event"] == "call not made" and e["investor"] == "Bob Stone" and e["tool"] == PROFILE
                             for e in self.log()))         # never dropped (user, 9 Dec)

    # ---- step 8b: the raw-file deep search -----------------------------------------------

    def deep_routes(self):
        return routes() + [(OVERVIEW, "Paper X Paul Kudlow", {"text": (
            "Paul Kudlow built TrendMD with his colleague Grace Hopper (https://www.linkedin.com/in/grace-hopper-3). "
            "Roger S. McIntyre of UHN: https://www.linkedin.com/in/rsm-uhn-77")}),
            (PERSON, "grace-hopper-3", {"experience": [{"companyName": "TrendMD"}]}),
            (PERSON, "rsm-uhn-77", {"experience": [{"companyName": "UHN"}]})]

    GRACE = {"name": "Grace Hopper", "tie": "team", "quote": "his colleague Grace Hopper",
             "link": "https://www.linkedin.com/in/grace-hopper-3", "link_quote": "Grace Hopper (https://www.linkedin.com/in/grace-hopper-3)"}
    ROGER = {"name": "Roger S. McIntyre", "link": "https://www.linkedin.com/in/rsm-uhn-77",
             "quote": "Roger S. McIntyre of UHN: https://www.linkedin.com/in/rsm-uhn-77"}

    def test_step_8b_every_saved_reply_goes_to_the_deep_search_with_its_investors_and_their_warm_paths(self):
        self.write([PAUL, BOB])
        self.run_engine(FakeMonid(two_investors()))
        items = self.agents.items["step8b_deep_search"]
        saved = {name for name in os.listdir(self.calls) if name.endswith(".json")}
        self.assertEqual({os.path.basename(i["file"]) for i in items}, saved)    # every saved reply of this run
        self.assertLessEqual(len(os.listdir(os.path.join(self.out, "agent_tasks", "step8b_deep_search"))), 40)   # 20 batches
        self.assertFalse(any("reply_text" in i for i in items))                  # the file's path, not its text
        text = lambda i: open(i["file"]).read()
        google = next(i for i in items if "Jane Doe" in text(i) and "authors" in text(i))
        self.assertEqual(google["key"], "deep %s for Paul Kudlow" % os.path.basename(google["file"])[:-len(".json")])
        self.assertEqual([(v["investor"], v["firm"], v["entry"]) for v in google["investors"]],
                         [("Paul Kudlow", "TrendMD", "Paper X")])
        paths = {w["name"]: w["linkedin"] for w in google["investors"][0]["warm_paths"]}
        self.assertEqual(paths, {"Marc Chodorow": "https://www.linkedin.com/in/marc-chodorow-1",
                                 "Jane Doe": "https://www.linkedin.com/in/jane-doe-7", "Roger S. McIntyre": "",
                                 "Alan Turing": "https://www.linkedin.com/in/alan-turing-99"})
        bobs = next(i for i in items if "bobstone" in text(i) and "Ann Lee" in text(i))
        self.assertEqual([v["investor"] for v in bobs["investors"]], ["Bob Stone"])

    def test_step_8b_runs_after_step_8_and_before_the_final_checks(self):
        order = []
        agents = FakeAgents(REVIEW, SEARCHES)
        self.run_engine(FakeMonid(routes()), agents=lambda step, folder: (order.append(step), agents(step, folder)))
        self.assertEqual(order[-5:], ["step8_names_1", "step8b_deep_search", "step9_check1", "step9_check2", "step9_az_check"])

    def paid_for_links(self, fake):
        """Every link lookup the run sent: step 6 and the same-person check."""
        return [(e, i) for e, i in fake.sent if e in (HARVEST, SALES_NAV, APOLLO, PERSON)
                and "currentCompanies" not in i.get("body", {})]                 # the investor's own profile aside

    def test_step_8b_a_missed_person_joins_the_investor_and_the_a_z_check_verifies_the_quoted_link(self):
        fake, plain = FakeMonid(self.deep_routes()), FakeMonid(self.deep_routes())
        agents = FakeAgents(REVIEW, SEARCHES, missed={"Grace Hopper": [self.GRACE]})
        path = self.run_engine(fake, agents=agents)
        self.assertIn("Names for Paul Kudlow:\n  1. Grace Hopper, for Paul Kudlow (company)\n"
                      "Approved by default; wealth and fame exclusions: none.", self.said)
        item = next(i for i in agents.items["step9_az_check"] if i["name"] == "Grace Hopper")
        self.assertEqual((item["link"], item["candidate_links"]), ("", ["https://www.linkedin.com/in/grace-hopper-3"]))
        row = next(r for r in self.table(path, "Warm paths") if r["person"] == "Grace Hopper")
        self.assertEqual((row["linkedin"], row["linkedin_status"], row["source_part"], row["sources"], row["part_rank"]),
                         ("https://www.linkedin.com/in/grace-hopper-3", "verified", "raw_search", "team", 1))
        self.assertEqual(row["flags"], "new from raw-file search; link added/changed")
        for check in ("step9_check1", "step9_check2", "step9_az_check"):         # she goes through the final checks
            self.assertIn("Grace Hopper", [i["name"] for i in self.agents.items[check]])
        self.assertEqual(len([r for r in self.sheet(path) if r[2] == "Grace Hopper"]), 1)   # two replies: one row
        self.assertFalse(any("grace" in json.dumps(i).lower() for e, i in fake.sent if e != OVERVIEW))
        self.out, self.calls = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.run_engine(plain, agents=FakeAgents(REVIEW, SEARCHES))              # the same run with no 8b finding
        as_sent = lambda monid: sorted(json.dumps(call, sort_keys=True) for call in monid.sent)
        self.assertEqual(as_sent(fake), as_sent(plain))      # step 8b itself sent nothing: links from the raw files only

    def test_step_8b_a_quoted_link_for_a_row_without_one_is_a_candidate_with_no_same_person_call(self):
        fake = FakeMonid(self.deep_routes())
        agents = FakeAgents(REVIEW, SEARCHES, found_links={"rsm-uhn-77": [self.ROGER]})
        path = self.run_engine(fake, agents=agents)
        item = next(i for i in agents.items["step9_az_check"] if i["name"] == "Roger S. McIntyre")
        self.assertEqual((item["link"], item["candidate_links"]), ("", ["https://www.linkedin.com/in/rsm-uhn-77"]))
        row = next(r for r in self.table(path, "Warm paths") if r["person"] == "Roger S. McIntyre")
        self.assertEqual((row["linkedin"], row["source_part"]), ("https://www.linkedin.com/in/rsm-uhn-77", "engine"))
        self.assertFalse(any("rsm-uhn-77" in json.dumps(i) for _, i in fake.sent))        # no everyinfra check
        self.assertTrue(any(e["event"] == "step 8b: quoted links are candidates for the A-Z check"
                            and e["name"] == "Roger S. McIntyre" for e in self.log()))

    def test_step_8b_a_quoted_link_the_a_z_check_does_not_verify_leaves_the_row_in_extras(self):
        agents = FakeAgents(REVIEW, SEARCHES, found_links={"rsm-uhn-77": [self.ROGER]},
                            az={"Roger S. McIntyre": {"link": "", "link_status": "rejected", "link_reason": "a namesake"}})
        path = self.run_engine(FakeMonid(self.deep_routes()), agents=agents)
        row = next(r for r in self.table(path, "Extras") if r["person"] == "Roger S. McIntyre")
        self.assertEqual((row["linkedin"], row["linkedin_status"], row["linkedin_reason"]), (None, "rejected", "a namesake"))

    def test_a_link_the_same_person_check_rejected_as_a_namesakes_is_kept_on_the_row_and_never_comes_back(self):
        link = "https://www.linkedin.com/in/rsm-uhn-77"
        namesake = [r for r in self.deep_routes() if r[0] != PERSON or "rsm-uhn-77" not in r[1]] + [
            (HARVEST, '"firstName": "Roger"', found_profile("Roger S.", "McIntyre", "UHN", "rsm-uhn-77")),
            (PERSON, "rsm-uhn-77", {"experience": [{"companyName": "Acme Plumbing"}]})]     # step 6: a namesake
        fake, plain = FakeMonid(namesake), FakeMonid(namesake)
        agents = FakeAgents(REVIEW, SEARCHES, found_links={"McIntyre of UHN: https": [self.ROGER]})   # 8b quotes that very link
        path = self.run_engine(fake, agents=agents)
        self.assertTrue(any(e["event"] == "link removed: a namesake" and e["link"] == link for e in self.log()))
        item = next(i for i in agents.items["step9_az_check"] if i["name"] == "Roger S. McIntyre")
        self.assertEqual((item["link"], item["candidate_links"], item["rejected_links"]), ("", [], [link]))
        row = next(r for r in self.table(path, "Extras") if r["person"] == "Roger S. McIntyre")
        self.assertEqual((row["linkedin"], row["linkedin_status"]), (None, "none"))
        self.assertNotIn("Roger S. McIntyre", [r["person"] for r in self.table(path, "Warm paths")])
        self.out, self.calls = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.run_engine(plain, agents=FakeAgents(REVIEW, SEARCHES))              # the same run with no 8b finding
        as_sent = lambda monid: sorted(json.dumps(call, sort_keys=True) for call in monid.sent)
        self.assertEqual(as_sent(fake), as_sent(plain))      # no new call

    def test_an_a_z_verdict_that_verifies_a_rejected_link_is_refused(self):
        link = "https://www.linkedin.com/in/rsm-uhn-77"
        namesake = [r for r in self.deep_routes() if r[0] != PERSON or "rsm-uhn-77" not in r[1]] + [
            (HARVEST, '"firstName": "Roger"', found_profile("Roger S.", "McIntyre", "UHN", "rsm-uhn-77")),
            (PERSON, "rsm-uhn-77", {"experience": [{"companyName": "Acme Plumbing"}]})]
        agents, good = FakeAgents(REVIEW, SEARCHES), FakeAgents(REVIEW, SEARCHES)
        good.redo = True

        def hook(step, folder):
            if step == "step9_az_check":                     # an agent that brings the namesake's link back
                file = next(os.path.join(self.calls, n) for n in sorted(os.listdir(self.calls))
                            if n.endswith(".json") and "rsm-uhn-77" in open(os.path.join(self.calls, n)).read())
                agents.az = {"Roger S. McIntyre": {"link": link, "link_status": "verified", "link_quote": link,
                                                   "link_file": file}}
            agents(step, folder)

        def sleep(seconds):                                  # refused: the engine waits for a valid verdict
            self.slept.append(seconds)
            good("step9_az_check", os.path.join(self.out, "agent_tasks", "step9_az_check"))
        path = self.run_engine(FakeMonid(namesake), agents=hook, sleep=sleep)
        self.assertTrue(any("is not complete" in line for line in self.said))
        row = next(r for r in self.table(path, "Extras") if r["person"] == "Roger S. McIntyre")
        self.assertEqual(row["linkedin"], None)

    def test_step_8b_a_name_with_no_quoted_link_gets_no_link_search_and_goes_to_extras(self):
        grace = {k: v for k, v in self.GRACE.items() if k not in ("link", "link_quote")}
        no_link = [r for r in self.deep_routes() if r[0] != OVERVIEW] + [
            (OVERVIEW, "Paper X Paul Kudlow", {"text": "Paul Kudlow built TrendMD with his colleague Grace Hopper."}),
            (HARVEST, '"firstName": "Grace"', found_profile("Grace", "Hopper", "TrendMD", "grace-hopper-3"))]
        fake = FakeMonid(no_link)
        agents = FakeAgents(REVIEW, SEARCHES, missed={"Grace Hopper": [grace]})
        path = self.run_engine(fake, agents=agents)
        self.assertEqual([e for e, i in fake.sent if "grace" in json.dumps(i).lower()], [])     # no step 5/6, no check
        item = next(i for i in agents.items["step9_az_check"] if i["name"] == "Grace Hopper")
        self.assertEqual((item["link"], item["candidate_links"]), ("", []))
        row = next(r for r in self.table(path, "Extras") if r["person"] == "Grace Hopper")
        self.assertEqual((row["linkedin"], row["linkedin_status"], row["source_part"], row["flags"]),
                         (None, "none", "raw_search", "new from raw-file search"))
        self.assertNotIn("Grace Hopper", [r["person"] for r in self.table(path, "Warm paths")])

    def test_step_8b_sends_no_call_whatever_the_agents_find(self):
        calls = []
        real = engine_module.Engine.call

        def call(engine, *args, **more):
            calls.append(args)
            return real(engine, *args, **more)
        agents = FakeAgents(REVIEW, SEARCHES, found_links={"rsm-uhn-77": [self.ROGER]},
                            missed={"Grace Hopper": [self.GRACE, dict(self.GRACE, name="Ada Byron", link="", link_quote="")]})
        deep = engine_module.Engine.deep_search

        def deep_search(engine):
            del calls[:]                                     # only what step 8b itself calls
            found = deep(engine)
            self.during_8b = list(calls)
            return found
        with mock.patch.object(engine_module.Engine, "call", call), \
                mock.patch.object(engine_module.Engine, "deep_search", deep_search):
            self.run_engine(FakeMonid(self.deep_routes()), agents=agents)
        self.assertEqual(self.during_8b, [])

    def test_step_8b_names_go_through_facts_with_whatever_the_verdict_carries_and_none_is_dropped(self):
        said = {"file": None, "quote": "his colleague Grace Hopper"}
        missed = {"Grace Hopper": [
            dict(said, name="Grace Hopper", tie="cofounder", company="TrendMD"),
            dict(said, name="Ada Byron", tie="cofounder"),                       # no company
            dict(said, name="Max Born", tie="author", title="TrendMD"),          # a title the verdict carries
            dict(said, name="Lise Meitner", tie="inventor"),                     # no title, no entry of a patent
            dict(said, name="Bo Chen", tie="award"), dict(said, name="Cy Young", tie="recommendation")]}
        for listed in missed.values():
            for one in listed:
                del one["file"]
        agents = FakeAgents(REVIEW, SEARCHES, missed=missed)
        path = self.run_engine(FakeMonid(self.deep_routes()), agents=agents)
        rows = {r["person"]: r for r in self.table(path, "Warm paths") + self.table(path, "Extras")}
        for name, tie in (("Grace Hopper", "cofounder"), ("Ada Byron", "cofounder"), ("Max Born", "author"),
                          ("Lise Meitner", "inventor"), ("Bo Chen", "award"), ("Cy Young", "recommendation")):
            self.assertEqual((rows[name]["sources"], rows[name]["source_part"]), (tie, "raw_search"), name)
        items = {i["name"]: i for i in agents.items["step9_az_check"]}
        self.assertEqual([items[n]["source_type"] for n in ("Grace Hopper", "Max Born", "Lise Meitner", "Bo Chen", "Cy Young")],
                         ["company", "paper", "patent", "entry", "recommendation"])
        self.assertEqual(items["Grace Hopper"]["engine_facts"], {"role": "Co-founder", "company": "TrendMD",
                                                                 "quote": "his colleague Grace Hopper"})
        self.assertEqual(items["Max Born"]["engine_facts"]["title"], "TrendMD")
        self.assertEqual(items["Bo Chen"]["entry_title"], "Paper X")             # the entry the reply was asked for
        dropped = self.dropped(path)
        self.assertFalse(any(name in dropped for name in rows))

    def test_step_8b_a_person_the_engine_dropped_before_is_noted(self):
        gone = dict(self.GRACE, name="Omega Funds", quote="his colleague Grace Hopper")
        del gone["link"], gone["link_quote"]
        path = self.run_engine(FakeMonid(self.deep_routes()), agents=FakeAgents(REVIEW, SEARCHES, missed={"Grace Hopper": [gone]}))
        row = next(r for r in self.table(path, "Extras") if r["person"] == "Omega Funds")
        self.assertEqual(row["flags"], "new from raw-file search; previously dropped: name review (agent): a firm, not a person")

    # ---- the final A-Z check -------------------------------------------------------------

    def test_the_a_z_check_runs_last_with_20_agents_and_a_false_row_goes_to_dropped_with_the_reason(self):
        agents = FakeAgents(REVIEW, SEARCHES, az={"Jane Doe": {"verdict": "FALSE", "reason": "a journalist"}})
        path = self.run_engine(FakeMonid(routes()), agents=agents)
        self.assertNotIn("Jane Doe", {r[2] for r in self.sheet(path)})
        self.assertEqual(self.dropped(path)["Jane Doe"], "final check FALSE: a journalist")
        item = next(i for i in agents.items["step9_az_check"] if i["name"] == "Jane Doe")
        self.assertEqual(item["raw_folder"], self.calls)
        self.assertTrue(all(os.path.exists(f) for f in item["reply_files"]))
        self.assertEqual(len(item["reply_files"]), 2)        # her reply, and the reply her link was read in

    def test_the_a_z_check_refuses_an_agent_that_did_the_deep_search(self):
        same = FakeAgents(REVIEW, SEARCHES, agent_ids={"step8b_deep_search": "agent-7", "step9_az_check": "agent-7"})
        other = FakeAgents(REVIEW, SEARCHES, agent_ids={"step9_az_check": "agent-8"})
        other.redo = True
        looks = []

        def sleep(seconds):                                  # the engine waits: another agent writes the verdicts
            looks.append(seconds)
            other("step9_az_check", os.path.join(self.out, "agent_tasks", "step9_az_check"))
        path = self.run_engine(FakeMonid(routes()), agents=same, sleep=sleep)
        self.assertEqual(looks, [5])
        self.assertTrue(any("agent_id agent-7 did the raw-file deep search: refused" in line for line in self.said))
        self.assertEqual(len(self.sheet(path)), 4)

    def test_the_final_file_has_the_three_sheets_and_the_columns_filled_by_their_rules(self):
        agents = FakeAgents(REVIEW, SEARCHES, az={"Alan Turing": {"strength": "weak", "reason": "a founder", "project": "TrendMD",
                                                                 "personal_relationship": "co-founders"}})
        path = self.run_engine(FakeMonid(routes()), agents=agents)
        self.assertEqual(load_workbook(path).sheetnames, ["Warm paths", "Extras", "Dropped"])
        warm = {r["person"]: r for r in self.table(path, "Warm paths")}
        self.assertEqual(set(warm), {"Marc Chodorow", "Jane Doe", "Alan Turing"})
        self.assertEqual([r["person"] for r in self.table(path, "Extras")], ["Roger S. McIntyre"])
        alan = warm["Alan Turing"]
        self.assertEqual({k: alan[k] for k in ("investor_name", "firm", "investor_key", "rank", "part_rank", "warm_no_screen",
                                               "sources", "flags", "reason", "linkedin_status", "source_part", "tie",
                                               "personal_relationship", "project", "strength")},
                         {"investor_name": "Paul Kudlow", "firm": "TrendMD", "investor_key": "paulkudlow", "rank": 3,
                          "part_rank": 4, "warm_no_screen": True, "sources": "company", "flags": "weak tie",
                          "reason": "a founder", "linkedin_status": "verified", "source_part": "engine", "tie": "cofounder",
                          "personal_relationship": "co-founders", "project": "TrendMD", "strength": "weak"})
        self.assertEqual([warm[n]["rank"] for n in ("Jane Doe", "Marc Chodorow")], [1, 2])   # strong, 2 files then 1
        jane = warm["Jane Doe"]
        keys = jane["raw_keys"].split(",")
        self.assertEqual((jane["evidence_count"], len(keys), {len(k) for k in keys}), (2, 2, {16}))
        saved = os.listdir(self.calls)
        self.assertTrue(all(any(name.startswith(k) for name in saved) for k in keys))
        self.assertEqual(warm["Marc Chodorow"]["tie"], "recommendation")
        self.assertEqual(self.table(path, "Extras")[0]["rank"], 1)               # ranked within its own sheet

    def test_no_row_is_dropped_for_a_template_part_the_a_z_check_alone_decides(self):
        profile = full_profile(papers=())
        profile[0]["receivedRecommendations"][0]["description"] = ""             # no quote for the old template
        fake = FakeMonid([(PROFILE, "paulkudlow", anyapi_profile()), (HARVEST, '"firstName": "Paul"', profile)])
        path = self.run_engine(fake)
        self.assertEqual([r[2] for r in self.sheet(path)], ["Marc Chodorow"])
        self.assertFalse(any("template cannot be filled" in (r["reason"] or "") for r in self.table(path, "Dropped")))

    def test_an_engine_link_the_a_z_check_does_not_verify_is_flagged_not_dropped_silently(self):
        agents = FakeAgents(REVIEW, SEARCHES, az={"Marc Chodorow": {"link": "", "link_status": "none"}})
        path = self.run_engine(FakeMonid(routes()), agents=agents)
        row = next(r for r in self.table(path, "Extras") if r["person"] == "Marc Chodorow")
        self.assertEqual(row["flags"], "engine link not verified: https://www.linkedin.com/in/marc-chodorow-1")

    def test_a_verified_link_that_is_not_the_rows_own_or_a_candidate_is_not_accepted(self):
        other = {"link": "https://www.linkedin.com/in/alan-turing-99",           # in a raw file of the run, but Alan's
                 "link_quote": "https://www.linkedin.com/in/alan-turing-99"}
        agents, good = FakeAgents(REVIEW, SEARCHES), FakeAgents(REVIEW, SEARCHES)
        good.redo = True
        ddg = lambda item: next(os.path.join(self.calls, n) for n in sorted(os.listdir(self.calls))
                                if n.endswith(".json") and "alan-turing-99" in open(os.path.join(self.calls, n)).read())

        def hook(step, folder):
            if step == "step9_az_check":
                agents.az = {"Roger S. McIntyre": dict(other, link_status="verified", link_file=ddg(None))}
            agents(step, folder)

        def sleep(seconds):                                  # refused: the engine waits for a valid verdict
            self.slept.append(seconds)
            good("step9_az_check", os.path.join(self.out, "agent_tasks", "step9_az_check"))
        path = self.run_engine(FakeMonid(routes()), agents=hook, sleep=sleep)
        self.assertEqual(self.slept, [5])
        self.assertTrue(any("is not complete" in line for line in self.said))
        self.assertEqual([r["person"] for r in self.table(path, "Extras")], ["Roger S. McIntyre"])

    # ---- agents: the bell does not end their work; a stalled one is replaced --------------

    def timed(self):
        """A clock every pause moves on, for a run whose agents do not answer."""
        clock = self.clock = [0]

        def sleep(seconds):
            self.slept.append(seconds)
            clock[0] += seconds
            if len(self.slept) > 20000:
                raise AssertionError("the engine waits and nothing changes")
        return {"now": lambda: clock[0], "sleep": sleep}

    def silent(self, *steps):
        """Agents that never answer the given steps."""
        agents = FakeAgents(REVIEW, SEARCHES)
        return lambda step, folder: None if step.startswith(steps) else agents(step, folder)

    def flags_of(self, path, sheet="Extras"):
        return {r["person"]: r["flags"] for r in self.table(path, sheet)}

    def test_agents_finish_after_the_bell_no_verdict_is_defaulted_because_the_bell_rang(self):
        agents = FakeAgents(REVIEW, SEARCHES)
        timed = self.timed()
        late = lambda step, folder: None if step.startswith("step9") and self.clock[0] < 500 else agents(step, folder)
        tick = timed["sleep"]

        def sleep(seconds):                                  # the step 9 agents answer 400 s after the bell
            tick(seconds)
            if self.clock[0] >= 500:
                for step in ("step9_check1", "step9_check2", "step9_az_check"):
                    folder = os.path.join(self.out, "agent_tasks", step)
                    if os.path.isdir(folder):
                        agents(step, folder)
        path = self.run_engine(FakeMonid(routes()), agents=late, bell=100, now=timed["now"], sleep=sleep)
        self.assertGreater(self.clock[0], 100)
        self.assertEqual(len(self.table(path, "Warm paths")), 3)
        self.assertEqual(self.flags_of(path), {"Roger S. McIntyre": None})
        self.assertFalse(any("not checked" in (r["reason"] or "") for r in self.table(path, "Dropped")))
        self.assertEqual([e for e in self.log() if e["event"].startswith("agent")], [])

    def test_a_stalled_agent_is_replaced_and_the_fresh_agents_verdicts_finish_the_run(self):
        agents = FakeAgents(REVIEW, SEARCHES)

        def hook(step, folder):                              # the first A-Z agents never answer; the fresh ones do
            if step != "step9_az_check" or any("_r1" in name for name in os.listdir(folder)):
                agents(step, folder)
        path = self.run_engine(FakeMonid(routes()), agents=hook, bell=100, **self.timed())
        self.assertEqual((len(self.table(path, "Warm paths")), self.flags_of(path)), (3, {"Roger S. McIntyre": None}))
        replaced = [e for e in self.log() if e["event"] == "agent stalled, replaced"]
        self.assertEqual({(e["step"], e["replacement"]) for e in replaced}, {("step9_az_check", 1)})
        self.assertTrue(all(os.path.isfile(e["task"]) and e["task"].endswith("_r1.json") for e in replaced))
        self.assertEqual(len([line for line in self.said if line.startswith("agent stalled, replaced")]), len(replaced))
        self.assertEqual(self.clock[0], 1205)                # 20 minutes with no verdict file, then one look

    def test_rows_no_a_z_agent_checked_go_to_extras_flagged_not_checked_never_to_dropped(self):
        path = self.run_engine(FakeMonid(routes()), agents=self.silent("step9_az_check"), bell=10 ** 6, **self.timed())
        self.assertEqual(self.table(path, "Warm paths"), [])
        self.assertEqual(self.flags_of(path), {
            "Alan Turing": "not checked: step9_az_check; engine link not verified: https://www.linkedin.com/in/alan-turing-99",
            "Jane Doe": "not checked: step9_az_check; engine link not verified: https://www.linkedin.com/in/jane-doe-7",
            "Marc Chodorow": "not checked: step9_az_check; engine link not verified: "
                             "https://www.linkedin.com/in/marc-chodorow-1",
            "Roger S. McIntyre": "not checked: step9_az_check"})
        self.assertEqual(set(self.dropped(path)), {"Paul Kudlow", "Omega Funds"})        # what the name review deleted
        row = self.table(path, "Extras")[0]
        self.assertEqual([row[k] for k in ("linkedin", "linkedin_status", "strength", "hook", "opener", "reason")],
                         [None, "none", None, None, None, None])     # nothing the A-Z agent writes is made up
        events = [e["event"] for e in self.log() if e["event"].startswith("agent")]
        self.assertEqual((events.count("agent stalled, replaced"), events.count("agent verdict missing: not checked")),
                         (3 * 4, 4))                         # 4 batches, each replaced 3 times
        self.assertEqual(self.clock[0], 4 * 1200)            # 80 minutes: no wait is endless

    def test_rows_a_final_check_never_checked_are_kept_and_go_to_extras_flagged(self):
        path = self.run_engine(FakeMonid(routes()), agents=self.silent("step9_check1"), bell=10 ** 6, **self.timed())
        self.assertEqual(self.table(path, "Warm paths"), [])
        self.assertEqual(self.flags_of(path), dict.fromkeys(
            ("Jane Doe", "Alan Turing", "Marc Chodorow", "Roger S. McIntyre"), "not checked: step9_check1"))
        self.assertEqual(set(self.dropped(path)), {"Paul Kudlow", "Omega Funds"})

    def test_a_row_marked_not_checked_is_never_dropped_by_a_later_check_or_as_a_duplicate(self):
        agents = FakeAgents(REVIEW, SEARCHES, check2={"Jane Doe": "namesake"},
                            az={"Alan Turing": {"verdict": "FALSE", "reason": "only tagged"}})
        hook = lambda step, folder: None if step == "step9_check1" else agents(step, folder)
        path = self.run_engine(FakeMonid(routes()), agents=hook, bell=10 ** 6, **self.timed())
        flags = self.flags_of(path)
        self.assertEqual(flags["Jane Doe"], "not checked: step9_check1; final check (agents), check 2: namesake; "
                                            "deep check DROP_ROW: Paul Kudlow")      # not even then
        self.assertEqual(flags["Alan Turing"], "not checked: step9_check1; engine link not verified: "
                                               "https://www.linkedin.com/in/alan-turing-99")
        alan = next(r for r in self.table(path, "Extras") if r["person"] == "Alan Turing")
        self.assertEqual(alan["reason"], "final check FALSE: only tagged")
        self.assertEqual(set(self.dropped(path)), {"Paul Kudlow", "Omega Funds"})

    def test_names_no_agent_reviewed_are_kept_as_found_and_go_to_extras_flagged(self):
        fake = FakeMonid(routes())
        path = self.run_engine(fake, agents=self.silent("step4_names"), bell=10 ** 6, **self.timed())
        self.assertEqual({r["person"] for r in self.table(path, "Warm paths")}, {"Alan Turing", "Marc Chodorow"})
        skipped = {e["name"] for e in self.log() if e["event"] == "step 6 skipped: the name is not checked"}
        self.assertEqual(skipped, {"Jane Doe", "Omega Funds", "Paul Kudlow", "RS McIntyre", "Roger S. McIntyre"})
        paid = json.dumps([i for e, i in fake.sent if e in (HARVEST, SALES_NAV, APOLLO)
                           and "currentCompanies" not in i.get("body", {})])     # the investor's own profile aside
        for word in ("Omega", "Kudlow", "McIntyre", "Doe"):         # no paid step 6 lookup for an unreviewed name
            self.assertNotIn(word, paid)
        self.assertEqual(self.flags_of(path), dict.fromkeys(
            ("Jane Doe", "Omega Funds", "Paul Kudlow", "RS McIntyre", "Roger S. McIntyre"), "not checked: step4_names_1"))
        self.assertEqual(self.dropped(path), {})

    def test_a_step_that_makes_no_rows_moves_on_with_nothing_when_nobody_answers(self):
        for steps, rows in ((("step8b",), 4), (("step7_searches",), 3)):
            self.out, self.calls, self.slept = tempfile.mkdtemp(), tempfile.mkdtemp(), []
            self.investors = os.path.join(self.out, "investors.json")
            self.write([PAUL])
            path = self.run_engine(FakeMonid(routes()), agents=self.silent(*steps), bell=10 ** 6, **self.timed())
            self.assertEqual(len(self.sheet(path)), rows, steps)
            missing = [e for e in self.log() if e["event"] == "agent verdict missing: not checked"]
            self.assertTrue(missing and all(e["step"].startswith(steps) for e in missing))
            self.assertEqual(self.flags_of(path), {"Roger S. McIntyre": None})

    def test_a_run_started_again_after_the_bell_writes_its_file_from_what_is_kept_with_no_call(self):
        fake = FakeMonid(routes())
        self.run_engine(fake, ask=answers(**{"Sign?": "yes"}))                   # dies before the final gate
        sent, clock = len(fake.sent), [100]
        nobody = lambda step, folder: None                   # no agent is there any more
        path = self.run_engine(fake, agents=nobody, now=lambda: clock[0])        # the bell (100) has rung
        self.assertEqual(len(fake.sent), sent)               # no call after the bell
        self.assertEqual(len(self.sheet(path)), 4)           # every kept agent verdict was reused
        self.assertEqual(self.slept, [])

    def test_one_more_saved_reply_after_a_restart_redoes_only_its_own_agent_items(self):
        first = FakeAgents(REVIEW, SEARCHES)
        self.run_engine(FakeMonid(routes(), refused={YOUTUBE: 422}), agents=first,
                        ask=answers(**{"Sign?": "yes"}))                         # one call gets no reply; dies at the gate
        more = routes() + [(YOUTUBE, "Paul Kudlow", {"videos": [{"title": "A new reply"}]})]
        again = FakeAgents(REVIEW, SEARCHES)
        path = self.run_engine(FakeMonid(more), agents=again)
        self.assertEqual(len(again.items["step8b_deep_search"]), 1)              # the one reply that is new
        self.assertGreater(len(first.items["step8b_deep_search"]), 60)
        self.assertEqual(len(again.items["step8_names_1"]), 1)
        for step in ("step4_names_1", "step9_check1", "step9_check2", "step9_az_check"):
            self.assertNotIn(step, again.items)              # nothing of theirs changed: nothing is asked again
        self.assertEqual(len(self.sheet(path)), 4)

    # ---- item 7: a killed run carries on -------------------------------------------------

    def test_the_budget_signature_is_saved_and_a_restart_with_the_same_budget_bell_and_code_does_not_ask(self):
        fake = FakeMonid(routes(), charges={GOOGLE: 0.5})
        self.run_engine(fake, ask=answers(**{"Sign?": "yes"}))                   # dies before the final gate is answered
        with open(os.path.join(self.out, "signed.json")) as f:
            self.assertEqual(json.load(f), {"budget": 10.0, "bell": 100.0, "code": "same code"})
        spent = self.ask.asked[-1].split("Spent ")[1].split(" ")[0]
        sent = len(fake.sent)
        path = self.run_engine(fake)                         # started again: the same out, budget, bell and code
        self.assertEqual([q for q in self.ask.asked if "Sign?" in q], [])        # not asked again
        self.assertEqual(len(self.ask.asked), 1)             # only the final gate, which had no answer yet
        self.assertEqual(len(fake.sent), sent)               # the saved replies are reused
        self.assertIn("Spent %s of $10.00" % spent, self.ask.asked[0])           # the spend carries on, not from $0
        self.assertNotEqual(spent, "$0.00")
        self.assertEqual(len(self.sheet(path)), 4)
        self.assertTrue(any(line.startswith("Signed before") for line in self.said))

    def test_another_budget_bell_or_code_is_signed_again_and_starts_its_spend_and_answers_anew(self):
        fake = FakeMonid(routes(), charges={GOOGLE: 0.5})
        self.run_engine(fake)
        for change in ({"budget": 11}, {"bell": 101}, {"fingerprint": lambda: "other code"}):
            self.run_engine(fake, **change)
            self.assertEqual(len([q for q in self.ask.asked if "Sign?" in q]), 1, change)
            self.assertIn("Spent $0.00 of", self.ask.asked[-1])
            self.assertEqual(len(self.ask.asked), 2)         # the final gate is asked again too
            self.assertFalse(os.path.exists(os.path.join(self.out, "spent.jsonl")))    # the spend counts from $0

    def test_answers_already_given_are_kept_and_reused_on_a_restart(self):
        fake = FakeMonid(routes())
        path = self.run_engine(fake)
        with open(os.path.join(self.out, "answers.jsonl")) as f:
            kept = [json.loads(line) for line in f]
        self.assertEqual([(k["question"], k["answer"]) for k in kept], [(self.ask.asked[-1], "yes")])
        os.remove(path)
        self.assertEqual(self.run_engine(fake, ask=answers()), path)             # nobody answers: nothing is asked
        self.assertEqual(self.ask.asked, [])
        self.assertTrue(os.path.exists(path))
        self.assertTrue(any(line.startswith('Answered before ("yes"') for line in self.said))    # and said so

    def test_no_answer_is_not_kept_as_an_answer(self):
        self.run_engine(FakeMonid(routes()), ask=answers(**{"Sign?": "yes"}))
        self.assertFalse(os.path.exists(os.path.join(self.out, "answers.jsonl")))

    def test_the_supervisor_starts_the_run_again_with_the_same_arguments_until_it_finishes(self):
        starts, slept, said, codes, saved = [], [], [], [-9, 1, 0], iter([0, 3, 5])
        code = cli.supervise(["--out", "x"], "calls", start=lambda a: starts.append(a) or codes.pop(0),
                             sleep=slept.append, say=said.append, saved=lambda calls: next(saved))
        self.assertEqual((code, starts, slept), (0, [["--out", "x"]] * 3, [cli.RESTART_PAUSE] * 2))
        self.assertIn("died (exit code -9) without finishing: starting it again", said[0])

    def test_the_supervisor_has_no_bell_it_starts_the_run_again_after_the_bell_too(self):
        import inspect
        self.assertNotIn("bell", inspect.signature(cli.supervise).parameters)
        self.assertNotIn("now", inspect.signature(cli.supervise).parameters)

    def test_the_supervisor_stops_after_3_deaths_in_a_row_with_no_new_saved_reply(self):
        starts, said = [], []
        code = cli.supervise([], self.calls, start=lambda a: starts.append(a) or 1, sleep=lambda s: None, say=said.append)
        self.assertEqual((code, len(starts)), (1, 3))
        self.assertIn("died 3 times in a row (exit code 1) with no new saved reply in between: not started again", said[-1])

    def test_a_new_saved_reply_between_deaths_starts_the_count_again(self):
        starts = []

        def start(arguments):
            starts.append(1)
            if len(starts) in (2, 4):                        # the 2nd and the 4th life each save a reply
                with open(os.path.join(self.calls, "%d.json" % len(starts)), "w") as f:
                    f.write("{}")
            return 1
        code = cli.supervise([], self.calls, start=start, sleep=lambda s: None, say=lambda line: None)
        self.assertEqual((code, len(starts)), (1, 6))        # deaths 5 and 6 follow the 4th with nothing new
        self.assertEqual(cli.saved_replies(os.path.join(self.calls, "none")), 0)

    def test_the_supervise_command_starts_the_run_command_with_the_same_arguments(self):
        arguments = ["--investors", self.investors, "--budget", "5", "--bell", "2026-12-08T16:00:00+00:00",
                     "--out", self.out, "--calls", self.calls]
        with mock.patch.dict(os.environ, {"MONID_API_KEY": "k"}), \
                mock.patch.object(cli.subprocess, "call", return_value=0) as call:
            with self.assertRaises(SystemExit) as done:
                cli.main(["supervise"] + arguments)
        self.assertEqual(done.exception.code, 0)
        call.assert_called_once_with([cli.sys.executable, "-m", "wpe3", "run"] + arguments)

    def test_the_line_that_starts_the_supervisor_at_boot_or_session_start_is_documented(self):
        self.assertIn("nohup python -m wpe3 supervise --investors FILE --budget N --bell ISO "
                      "--out DIR --calls DIR", cli.START_LINE)
        self.assertEqual(cli.CRON_LINE, "@reboot MONID_API_KEY=<key> /home/user/wpe3/start_supervise.sh FILE N ISO DIR DIR")
        self.assertIn("START_LINE", cli.__doc__)
        self.assertIn("start_supervise.sh", cli.__doc__)

    SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "start_supervise.sh")

    def test_the_start_file_starts_the_supervisor_with_the_five_values_and_holds_the_crontab_line(self):
        import subprocess
        import time
        with open(self.SCRIPT) as f:
            self.assertIn("#   " + cli.CRON_LINE + "\n", f.read())
        self.assertTrue(os.access(self.SCRIPT, os.X_OK))
        bin_folder, got = tempfile.mkdtemp(), os.path.join(self.out, "got.txt")
        with open(os.path.join(bin_folder, "python"), "w") as f:                 # stands in for the engine
            f.write('#!/bin/sh\nprintf "%%s\\n" "$PWD" "$MONID_API_KEY" "$@" > "%s"\n' % got)
        os.chmod(os.path.join(bin_folder, "python"), 0o755)
        env = dict(os.environ, PATH=bin_folder + os.pathsep + os.environ["PATH"], MONID_API_KEY="k")
        out = os.path.join(self.out, "new out")
        values = [self.investors, "5", "2026-12-08T16:00:00+00:00", out, self.calls]
        self.assertEqual(subprocess.call(["sh", self.SCRIPT] + values, env=env, cwd="/"), 0)
        for _ in range(100):
            if os.path.exists(got) and os.path.getsize(got):
                break
            time.sleep(0.05)
        with open(got) as f:
            self.assertEqual(f.read().split("\n")[:-1], [
                os.path.dirname(self.SCRIPT), "k", "-m", "wpe3", "supervise", "--investors", values[0], "--budget", "5",
                "--bell", values[2], "--out", out, "--calls", self.calls])
        self.assertTrue(os.path.exists(os.path.join(out, "supervise.log")))
        quiet = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        self.assertEqual(subprocess.call(["sh", self.SCRIPT] + values[:4], env=env, **quiet), 2)   # a value is missing
        self.assertEqual(subprocess.call(["sh", self.SCRIPT] + values, env=dict(env, MONID_API_KEY=""), **quiet), 2)

    def test_the_start_file_makes_relative_paths_absolute_before_it_makes_the_folder_or_the_lock(self):
        import subprocess
        import time
        here, bin_folder = tempfile.mkdtemp(), tempfile.mkdtemp()
        got = os.path.join(here, "got.txt")
        with open(os.path.join(bin_folder, "python"), "w") as f:
            f.write('#!/bin/sh\nprintf "%%s\\n" "$@" > "%s"\n' % got)
        os.chmod(os.path.join(bin_folder, "python"), 0o755)
        env = dict(os.environ, PATH=bin_folder + os.pathsep + os.environ["PATH"], MONID_API_KEY="k")
        values = ["investors.json", "5", "2026-12-08T16:00:00+00:00", "runs/out 1", "calls"]
        self.assertEqual(subprocess.call(["sh", self.SCRIPT] + values, env=env, cwd=here), 0)
        for _ in range(100):
            if os.path.exists(got) and os.path.getsize(got):
                break
            time.sleep(0.05)
        out = os.path.join(here, "runs", "out 1")
        with open(got) as f:
            self.assertEqual(f.read().split("\n")[:-1], [
                "-m", "wpe3", "supervise", "--investors", os.path.join(here, "investors.json"), "--budget", "5",
                "--bell", values[2], "--out", out, "--calls", os.path.join(here, "calls")])
        self.assertEqual(sorted(os.listdir(out)), ["supervise.lock", "supervise.log"])     # in the caller's folder
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.SCRIPT), "runs")))

    def test_the_run_list_is_read_once_at_the_start_and_a_wrong_shape_switches_the_lookup_off(self):
        fake = FakeMonid(routes(), unanswered=[DDG])
        fake.shape_wrong = 'no "items" list'
        self.run_engine(fake)
        self.assertEqual((fake.shape_reads, fake.looked_up), (1, []))
        self.assertTrue(any(line.startswith("WARNING: Monid's run list is not as expected (no \"items\" list)")
                            for line in self.said))
        self.assertEqual([e["why"] for e in self.log() if e["event"] == "run list lookup switched off for this run"],
                         ['no "items" list'])
        self.assertEqual(len(self.entry_ddg(fake)), 2)       # the lookup is off: put back, sent again once
        self.out, self.calls = tempfile.mkdtemp(), tempfile.mkdtemp()
        unsigned = FakeMonid(routes())
        self.run_engine(unsigned, ask=answers())             # not signed: nothing is read
        self.assertEqual(getattr(unsigned, "shape_reads", 0), 0)

    def test_there_is_no_batch_time_limit_on_the_command_line(self):
        arguments = ["run", "--investors", self.investors, "--budget", "5", "--bell", "2026-12-08T16:00:00+00:00",
                     "--out", self.out, "--calls", self.calls]
        with mock.patch.dict(os.environ, {"MONID_API_KEY": "k"}), mock.patch.object(cli, "run") as run:
            with self.assertRaises(SystemExit):
                cli.main(arguments + ["--batch-minutes", "30"])
            cli.main(arguments)
        self.assertEqual(run.call_args.kwargs, {})

    # ---- the command line ----------------------------------------------------------------

    def test_the_command_line(self):
        with self.assertRaises(SystemExit):
            cli.main(["run", "--investors", self.investors, "--budget", "5", "--bell", "2026-12-08T16:00:00",
                      "--out", self.out, "--calls", self.calls])          # a bell with no time zone
        with self.assertRaises(SystemExit):
            cli.main(["run", "--investors", self.investors, "--budget", "5", "--bell", "2026-12-08T16:00:00+00:00",
                      "--out", self.out])                                 # no folder of saved replies
        self.assertEqual(cli.bell_time("2026-12-08T16:00:00+00:00"), cli.bell_time("2026-12-08T17:00:00+01:00"))


if __name__ == "__main__":
    unittest.main()
