import json
import os
import tempfile
import unittest

from openpyxl import load_workbook

from tests.fake import FakeAgents
from wpe3 import output
from wpe3.agents import AgentTasks
from wpe3.monid import Store


def person(name="Jane Doe", link="https://www.linkedin.com/in/jane-doe-1", link_from="step 6", **more):
    base = {"target": "Paul Kudlow", "target_linkedin": "https://www.linkedin.com/in/paulkudlow",
            "name": name, "found_as": name, "sources": ["k1"], "link": link, "link_from": link_from,
            "type": "paper", "title": "Paper X", "journal": "Journal Y", "year": "2019", "number": "", "authors": 3}
    return dict(base, **more)


class Step9TwoAgentChecks(unittest.TestCase):
    def check(self, people, **removes):
        self.out = tempfile.mkdtemp()
        self.agent = FakeAgents(**removes)
        tasks = AgentTasks(self.out, lambda line: None, lambda s: None, self.agent)
        store = Store(tempfile.mkdtemp())
        store.save("k1", None, None, {"output": {"snippet": "Paul Kudlow and Jane Doe wrote Paper X"}})
        self.kept, removed = output.final_check(people, tasks, store)
        return [p["name"] for p in self.kept], {p["name"]: p["removed"] for p in removed}

    def test_both_checks_see_every_row_with_its_link_and_reply_files(self):
        self.check([person(), person("John Roe", link="", link_from="")])
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "agent_tasks"))), ["step9_check1", "step9_check2"])
        for step in ("step9_check1", "step9_check2"):
            self.assertEqual([i["name"] for i in sorted(self.agent.items[step], key=lambda i: i["id"])], ["Jane Doe", "John Roe"])
        item = next(i for i in self.agent.items["step9_check1"] if i["name"] == "Jane Doe")
        self.assertEqual((item["link"], item["link_from"]), ("https://www.linkedin.com/in/jane-doe-1", "step 6"))
        self.assertTrue(item["reply_files"][0].endswith("k1.json"))

    def test_a_row_both_checks_keep_is_kept(self):
        self.assertEqual(self.check([person()]), (["Jane Doe"], {}))

    def test_a_row_both_checks_fail_is_dropped_with_no_deep_check(self):
        kept, removed = self.check([person(), person("John Roe")],
                                   check1={"John Roe": "a namesake's link"}, check2={"John Roe": "no tie"})
        self.assertEqual(kept, ["Jane Doe"])
        self.assertEqual(removed, {"John Roe": "final check (agents), check 1: a namesake's link; check 2: no tie"})
        self.assertNotIn("step9_deep_check", self.agent.items)

    def test_a_row_only_one_check_fails_goes_to_the_deep_check_in_one_batch(self):
        people = [person()] + [person("Person %s" % c) for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"]
        fails = {p["name"]: "unsure" for p in people[1:]}
        self.check(people, check2=fails, deep={name: ("KEEP", "Paul Kudlow and Jane Doe") for name in fails})
        folder = os.path.join(self.out, "agent_tasks", "step9_deep_check")
        self.assertEqual(len(os.listdir(folder)), 2)                 # one batch and its verdict file
        items = self.agent.items["step9_deep_check"]
        self.assertEqual(len(items), 26)
        self.assertEqual((items[0]["failed_check"], items[0]["reply_files"][0][-7:]), ("check 2: unsure", "k1.json"))

    def test_the_deep_check_decides_drop_row_remove_link_or_keep(self):
        quote = "Paul Kudlow and Jane Doe wrote Paper X"
        kept, removed = self.check(
            [person(), person("John Roe"), person("Ann Lee"), person("Bob Poe")],
            check1={"John Roe": "no tie", "Ann Lee": "wrong link"}, check2={"Bob Poe": "duplicate"},
            deep={"John Roe": ("DROP_ROW", quote), "Ann Lee": ("REMOVE_LINK", quote), "Bob Poe": ("KEEP", quote)})
        self.assertEqual(kept, ["Jane Doe", "Ann Lee", "Bob Poe"])
        self.assertEqual(removed, {"John Roe": "final check (agents), check 1: no tie; deep check DROP_ROW: " + quote})
        links = {p["name"]: (p["link"], p["link_from"]) for p in self.kept}
        self.assertEqual(links["Ann Lee"], ("", ""))                 # the row stays, without its link
        self.assertEqual(links["Bob Poe"], ("https://www.linkedin.com/in/jane-doe-1", "step 6"))

    def test_a_deep_check_verdict_needs_a_quote_that_is_in_the_raw_files(self):
        from wpe3.agents import deep_verdict
        self.check([person()])
        item = self.agent.items["step9_check1"][0]
        self.assertTrue(deep_verdict({"verdict": "KEEP", "quote": "paul kudlow and  Jane Doe"}, item))
        self.assertFalse(deep_verdict({"verdict": "KEEP", "quote": "worked closely together"}, item))
        self.assertFalse(deep_verdict({"verdict": "KEEP"}, item))
        self.assertFalse(deep_verdict({"verdict": "remove", "quote": "Paul Kudlow"}, item))

    def test_code_removes_no_row_by_itself(self):
        odd = [person("Omega Funds"), person("Paul Kudlow"), person(link="", link_from=""), person()]
        self.assertEqual(len(self.check(odd)[0]), 4)


class Step10Templates(unittest.TestCase):
    def test_recommendation_hook_is_the_first_sentence_of_the_quote(self):
        p = person(type="recommendation", quote="Paul is a great builder. He ships fast.")
        self.assertEqual(output.hook(p), "Paul is a great builder.")
        self.assertEqual(output.first_sentence("no full stop"), "no full stop")

    def test_paper_patent_and_company_hooks(self):
        self.assertEqual(output.hook(person()), "Co-authored 'Paper X' (Journal Y, 2019)")
        self.assertEqual(output.hook(person(type="patent", title="Method Z", number="US 8600826")),
                         "Co-inventor on 'Method Z' (US 8600826)")
        self.assertEqual(output.hook(person(type="company", role="Co-founder", company="TrendMD")),
                         "Co-founder at TrendMD with Paul Kudlow")

    def test_a_part_the_reply_did_not_give_is_left_out_not_made_up(self):
        self.assertEqual(output.hook(person(journal="")), "Co-authored 'Paper X' (2019)")
        self.assertEqual(output.hook(person(journal="", year="")), "Co-authored 'Paper X'")

    def test_openers_read_naturally(self):
        rec = person(type="recommendation", quote="Paul is a great builder. He ships.", wrote="person")
        self.assertEqual(output.opener(rec), "I saw you wrote on Paul Kudlow's LinkedIn that Paul is a great builder.")
        self.assertEqual(output.opener(dict(rec, wrote="target", quote="Hing leads well.")),
                         "I saw Paul Kudlow wrote on your LinkedIn that Hing leads well.")
        self.assertEqual(output.opener(person()), "I saw you co-authored 'Paper X' (Journal Y, 2019) with Paul Kudlow")
        self.assertEqual(output.opener(person(type="patent", title="Method Z", number="US 8600826")),
                         "I saw you are a co-inventor on 'Method Z' (US 8600826) with Paul Kudlow")
        self.assertEqual(output.opener(person(type="company", role="Co-founder", company="TrendMD")),
                         "I saw you co-founded TrendMD with Paul Kudlow")
        self.assertEqual(output.opener(person(type="company", role="Team member", company="TrendMD")),
                         "I saw you were on the team at TrendMD with Paul Kudlow")
        for p in (rec, person()):
            self.assertNotIn("I saw that you", output.opener(p))

    def test_the_persons_part_is_in_the_hook_only_when_the_reply_gave_one(self):
        self.assertEqual(output.hook(person(part="co-first author")), "Co-authored 'Paper X' (Journal Y, 2019), co-first author")
        self.assertEqual(output.hook(person()), "Co-authored 'Paper X' (Journal Y, 2019)")
        self.assertEqual(output.hook(person(part="")), "Co-authored 'Paper X' (Journal Y, 2019)")
        self.assertEqual(output.hook(person(type="patent", number="US1", part="lead inventor")),
                         "Co-inventor on 'Paper X' (US1), lead inventor")
        self.assertEqual(output.opener(person(part="co-first author")),
                         "I saw you co-authored 'Paper X' (Journal Y, 2019) with Paul Kudlow")

    def test_strength(self):
        self.assertEqual(output.strength(person(type="recommendation", quote="x")), "strong")
        self.assertEqual(output.strength(person(type="company", role="Co-founder", company="X")), "strong")
        for authors in (0, 6, 7, 300):                                        # co-authors are always strong
            self.assertEqual(output.strength(person(authors=authors)), "strong")
        self.assertEqual(output.strength(person(type="patent", authors=6)), "medium")
        self.assertEqual(output.strength(person(type="patent", authors=7)), "weak")
        self.assertEqual(output.strength(person(type="patent", authors=0)), "weak")   # list size unknown
        self.assertEqual(output.strength(person(type="company", role="Team member", company="X")), "weak")

    def test_no_row_is_dropped_for_a_missing_template_part_any_more(self):
        self.assertFalse(hasattr(output, "missing_part"))


def passed(name="Jane Doe", link="https://www.linkedin.com/in/jane-doe-1", strength="strong", files=(), **more):
    """A row the A-Z check passed."""
    az = {"link": link, "link_status": "verified" if link else "none", "link_reason": "", "reason": "", "tie": "author",
          "personal_relationship": "", "project": "Paper X", "hook": "h", "opener": "I saw o", "strength": strength,
          "files": list(files)}
    return dict(person(name, link, **dict({"source_part": "engine", "firm": "TrendMD"}, **more)), az=az)


class Step11FinalFile(unittest.TestCase):
    def table(self, book, name):
        rows = [list(r) for r in book[name].iter_rows(values_only=True)]
        return [dict(zip(rows[0], r)) for r in rows[1:]]

    def test_three_sheets_with_the_same_columns_and_a_dropped_sheet_with_every_removed_row_and_reason(self):
        path = os.path.join(tempfile.mkdtemp(), "warm_paths.xlsx")
        gone = output.dropped_row(dict(person("Omega Funds"), firm="TrendMD"), "a firm")
        output.write_sheet(path, [passed()], [passed("John Roe", link="")], [gone])
        book = load_workbook(path)
        self.assertEqual(book.sheetnames, ["Warm paths", "Extras", "Dropped", "By company"])
        self.assertEqual(output.COLUMNS, [
            "company", "decision_maker", "role", "rank", "person", "linkedin", "warm_no_screen", "evidence_count",
            "sources", "flags", "reason", "raw_keys", "linkedin_status", "linkedin_reason", "source_part", "part_rank",
            "decision_maker_key", "tie", "personal_relationship", "project", "hook", "opener", "strength"])
        for name in output.SHEETS:
            self.assertEqual([c.value for c in book[name][1]], output.COLUMNS)
        self.assertEqual(self.table(book, "Warm paths"), [{
            "company": "TrendMD", "decision_maker": "Paul Kudlow", "role": None, "rank": 1, "person": "Jane Doe",
            "linkedin": "https://www.linkedin.com/in/jane-doe-1", "warm_no_screen": True, "evidence_count": 1,
            "sources": "paper", "flags": None, "reason": None, "raw_keys": "k1", "linkedin_status": "verified",
            "linkedin_reason": None, "source_part": "engine", "part_rank": 1, "decision_maker_key": "paulkudlow",
            "tie": "author", "personal_relationship": None, "project": "Paper X", "hook": "h", "opener": "I saw o",
            "strength": "strong"}])
        extra = self.table(book, "Extras")[0]
        self.assertEqual((extra["person"], extra["linkedin"], extra["linkedin_status"], extra["rank"], extra["part_rank"]),
                         ("John Roe", None, "none", 1, 2))
        dropped = self.table(book, "Dropped")[0]
        self.assertEqual({k: v for k, v in dropped.items() if v is not None}, {
            "company": "TrendMD", "decision_maker": "Paul Kudlow", "person": "Omega Funds", "reason": "a firm",
            "evidence_count": 1, "sources": "paper", "raw_keys": "k1", "source_part": "engine", "decision_maker_key": "paulkudlow"})

    def test_a_row_goes_to_warm_paths_only_with_a_verified_link_else_to_extras(self):
        warm, extras, duplicates = output.route([passed(), passed("John Roe", link=""), passed("Ann Lee", link="")])
        self.assertEqual(([p["name"] for p in warm], [p["name"] for p in extras], duplicates),
                         (["Jane Doe"], ["John Roe", "Ann Lee"], []))

    def test_the_same_person(self):
        same = lambda a, b, **more: output.same_person(passed(a, link=""), passed(b, link="", **more))
        self.assertTrue(same("Jonathan Smith", "Jon Smith"))             # first 3 letters of the first name, surname
        self.assertTrue(same("José Álvarez", "Jose Alvarez"))            # accents removed
        self.assertTrue(same("Smith, Jonathan", "Jonathan Smith"))       # "Last, First" flipped
        self.assertTrue(same("Lord Norman Foster", "Sir Norman Foster")) # titles removed
        self.assertTrue(same("Dr. Jane Doe", "Jane Doe"))
        self.assertTrue(same("McIntyre", "Roger S. McIntyre"))           # a surname alone and a full name
        self.assertTrue(same("Roger McIntyre", "Roger S. McIntyre"))     # one name's words are in the other's
        self.assertFalse(same("Jane Doe", "John Doe"))
        self.assertFalse(same("Jane Doe", "Jane Roe"))
        self.assertFalse(same("Jo Smith", "Jon Smyth"))
        link = "https://www.linkedin.com/in/jd-1"
        self.assertTrue(output.same_person(passed("Jane Doe", link), passed("J. D. Example", link + "/")))   # the same slug
        self.assertFalse(output.same_person(passed("Jane Doe", link), passed("Ann Lee", "https://www.linkedin.com/in/al")))

    def test_a_row_marked_not_checked_goes_to_extras_even_with_a_link_and_is_never_a_duplicate(self):
        twin = dict(passed("Jane Doe"), not_checked=["step9_check1"])
        warm, extras, duplicates = output.route([passed("Jane Doe"), twin, dict(twin)])
        self.assertEqual(([p["name"] for p in warm], [p["name"] for p in extras], duplicates),
                         (["Jane Doe"], ["Jane Doe", "Jane Doe"], []))
        self.assertTrue(output.flags(extras[0]).startswith("not checked: step9_check1"))

    def test_of_duplicates_the_row_with_a_link_then_the_stronger_then_the_one_with_more_files_is_kept(self):
        kept = lambda rows: [(p["name"], p["az"]["strength"]) for part in output.route(rows)[:2] for p in part]
        gone = lambda rows: [(p["name"], p["removed"]) for p in output.route(rows)[2]]
        link = [passed("Jon Smith", link="", strength="strong"), passed("Jonathan Smith", strength="weak")]
        self.assertEqual((kept(link), gone(link)), ([("Jonathan Smith", "weak")], [("Jon Smith", "duplicate of Jonathan Smith")]))
        stronger = [passed("Jon Smith", link="", strength="medium"), passed("Jonathan Smith", link="", strength="strong")]
        self.assertEqual(gone(stronger), [("Jon Smith", "duplicate of Jonathan Smith")])
        files = [passed("Jon Smith", link=""), passed("Jonathan Smith", link="", files=["k2"])]
        self.assertEqual(gone(files), [("Jon Smith", "duplicate of Jonathan Smith")])
        other_target = [passed("Jon Smith"), passed("Jon Smith", target="Bob Stone")]
        self.assertEqual(gone(other_target), [])           # per target

    def test_rank_is_per_target_within_each_sheet_by_strength_then_files_then_name(self):
        rows = [passed("Cy Young", strength="weak"), passed("Bo Chen", files=["k2"]), passed("Ann Lee"), passed("Al Poe"),
                passed("Di Park", strength="medium", source_part="raw_search", type="team"),
                passed("Ed Bow", target="Bob Stone", strength="weak")]
        part = output.ranks(rows, lambda p: (p["target"], p["source_part"]))
        filled = {r["person"]: r for r in output.sheet_rows(rows, part)}
        self.assertEqual({n: r["rank"] for n, r in filled.items()},
                         {"Bo Chen": 1, "Al Poe": 2, "Ann Lee": 3, "Di Park": 4, "Cy Young": 5, "Ed Bow": 1})
        self.assertEqual({n: r["part_rank"] for n, r in filled.items()},
                         {"Bo Chen": 1, "Al Poe": 2, "Ann Lee": 3, "Di Park": 1, "Cy Young": 4, "Ed Bow": 1})
        self.assertEqual([r["person"] for r in output.sheet_rows(rows, part)],
                         ["Bo Chen", "Al Poe", "Ann Lee", "Di Park", "Cy Young", "Ed Bow"])
        self.assertEqual((filled["Di Park"]["sources"], filled["Di Park"]["flags"]), ("team", "new from raw-file search"))
        self.assertEqual((filled["Bo Chen"]["evidence_count"], filled["Bo Chen"]["raw_keys"]), (2, "k1,k2"))

    def test_flags(self):
        self.assertEqual(output.flags(passed()), "")
        self.assertEqual(output.flags(passed(strength="weak")), "weak tie")
        changed = passed()
        changed["az"]["link"] = "https://www.linkedin.com/in/other-9"
        self.assertEqual(output.flags(changed), "link added/changed")
        added = passed(link="")
        added["az"]["link"] = "https://www.linkedin.com/in/jane-doe-1"
        self.assertEqual(output.flags(added), "link added/changed")
        unverified = passed()
        unverified["az"].update(link="", link_status="none")
        self.assertEqual(output.flags(unverified), "engine link not verified: https://www.linkedin.com/in/jane-doe-1")
        self.assertEqual(output.flags(passed(link="")), "")              # the engine had no link either
        noted = passed(source_part="raw_search", note="previously dropped: a firm", strength="weak")
        self.assertEqual(output.flags(noted), "new from raw-file search; previously dropped: a firm; weak tie")

    def test_an_target_stopped_by_an_error_is_a_dropped_row(self):
        row = output.error_row({"target": "Bob Stone", "firm": "Stone Bio", "error": "RuntimeError('x')",
                                "target_linkedin": "https://www.linkedin.com/in/bobstone"})
        self.assertEqual((row["decision_maker"], row["company"], row["person"], row["reason"], row["decision_maker_key"]),
                         ("Bob Stone", "Stone Bio", "", "decision maker stopped by an error: RuntimeError('x')", "bobstone"))


class FinalAZCheck(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp()
        self.store = Store(tempfile.mkdtemp())
        self.store.save("k1", None, None, {"output": {"snippet": "Paul Kudlow and Jane Doe wrote Paper X",
                                                      "url": "https://www.linkedin.com/in/jane-doe-1",
                                                      "others": ["Jane Doe https://www.linkedin.com/in/jane-doe-99",
                                                                 "https://www.linkedin.com/in/jane-doe-cand"]}})
        self.store.save("k2", None, None, {"output": {"text": "An Award, given to Paul Kudlow by Ann Lee"}})

    def tasks(self, agent, said=None):
        return AgentTasks(self.out, (said if said is not None else []).append, lambda s: None, agent)

    def item(self, **more):
        agent = FakeAgents()
        tasks = AgentTasks(tempfile.mkdtemp(), lambda line: None, lambda s: None, agent)
        output.az_check([person(**more)], tasks, self.store)
        return agent.items["step9_az_check"][0]

    def test_up_to_20_agents_check_every_row_true_or_false(self):
        people = [person("Person %d" % n) for n in range(45)]
        agent = FakeAgents(az={"Person 3": {"verdict": "FALSE", "reason": "an organisation"}})
        passed_rows, failed = output.az_check(people, self.tasks(agent), self.store)
        folder = os.path.join(self.out, "agent_tasks", "step9_az_check")
        self.assertEqual(len([n for n in os.listdir(folder) if not n.endswith(".verdict.json")]), 20)
        self.assertEqual((len(passed_rows), [(p["name"], p["removed"]) for p in failed]),
                         (44, [("Person 3", "final check FALSE: an organisation")]))
        az = passed_rows[0]["az"]
        self.assertEqual((az["strength"], az["link"], az["link_status"], az["files"]),
                         ("strong", "https://www.linkedin.com/in/jane-doe-1", "verified", ["k1", "k1"]))
        self.assertEqual(output.files_of(passed_rows[0]), ["k1"])        # distinct files

    def test_what_a_complete_a_z_verdict_is(self):
        from wpe3.agents import az_verdict
        item = self.item()
        true = FakeAgents().az_verdict(item)
        self.assertTrue(az_verdict(true, item))
        self.assertTrue(az_verdict(dict(true, evidence_file="k1.json", link_file="k1.json"), item))     # by file name
        self.assertTrue(az_verdict(dict(true, evidence_quote="Paul Kudlow and  Jane\n Doe"), item))     # whitespace aside
        self.assertTrue(az_verdict(dict(true, evidence_file="k2.json", evidence_quote="given to Paul Kudlow by Ann Lee"),
                                   item))                                # another saved reply of the raw folder
        self.assertTrue(az_verdict({"verdict": "FALSE", "reason": "deceased"}, item))
        self.assertTrue(az_verdict(dict(true, link="", link_status="none", link_quote="", link_file=""), item))
        for wrong in ({"verdict": "FALSE", "reason": " "}, {"verdict": "keep"},
                      dict(true, evidence_quote="worked closely together"),      # not in the file
                      dict(true, evidence_quote="paul kudlow and jane doe"),     # not verbatim
                      dict(true, evidence_quote=""), dict(true, evidence_file="/etc/hostname"),
                      dict(true, evidence_file="k9.json"), dict(true, evidence_quote="x" * 301),
                      dict(true, strength="very strong"), dict(true, opener="You wrote Paper X"), dict(true, hook=""),
                      dict(true, tie=""), dict(true, link_status="maybe"),
                      dict(true, link="https://www.linkedin.com/in/someone-else"),        # not in the link file
                      dict(true, link_quote="wrote Paper X"),                             # no slug and no name in it
                      dict(true, link_quote="https://www.linkedin.com/in/jane-doe-2"),    # not in the link file
                      dict(true, link_file="k2.json")):
            self.assertFalse(az_verdict(wrong, item), wrong)
        self.assertTrue(az_verdict(dict(true, link_quote="Paul Kudlow and Jane Doe"), item))   # the person's name
        namesake = dict(true, link="https://www.linkedin.com/in/jane-doe-99",                  # in the file, with her
                        link_quote="Jane Doe https://www.linkedin.com/in/jane-doe-99")         # name, but not the row's
        self.assertFalse(az_verdict(namesake, item))
        candidate = dict(true, link="https://www.linkedin.com/in/jane-doe-cand",
                         link_quote="https://www.linkedin.com/in/jane-doe-cand")
        self.assertFalse(az_verdict(candidate, item))
        self.assertTrue(az_verdict(candidate, dict(item, candidate_links=["https://www.linkedin.com/in/jane-doe-cand"])))
        rejected = ["https://www.linkedin.com/in/Jane-Doe-Cand/"]            # the same-person check found a namesake
        self.assertFalse(az_verdict(candidate, dict(item, candidate_links=["https://www.linkedin.com/in/jane-doe-cand"],
                                                    rejected_links=rejected)))       # never, candidate or not
        self.assertFalse(az_verdict(candidate, dict(item, link="https://www.linkedin.com/in/jane-doe-cand",
                                                    rejected_links=rejected)))
        from wpe3 import agents as agents_module
        self.assertIn("never one of its rejected_links", agents_module.AZ_CHECK)

    def test_the_verdict_file_must_carry_an_agent_id_and_not_one_of_the_deep_search(self):
        from wpe3 import agents
        deep = os.path.join(self.out, "agent_tasks", "step8b_deep_search")
        os.makedirs(deep)
        with open(os.path.join(deep, "batch_01_abc.verdict.json"), "w") as f:
            json.dump({"agent_id": "agent-7", "verdicts": []}, f)
        tasks = self.tasks(None)
        self.assertEqual(tasks.agent_ids("step8b_deep_search"), {"agent-7"})
        waiting = tasks.write("step9_az_check", "do it", [{"id": "z1"}])
        path, valid = waiting[0]["paths"][0], lambda v, item: True
        for data, wrong in (({"verdicts": [{"id": "z1"}]}, 'no "agent_id"'),
                            ({"agent_id": " ", "verdicts": [{"id": "z1"}]}, 'no "agent_id"'),
                            ({"agent_id": "agent-7", "verdicts": [{"id": "z1"}]},
                             "agent_id agent-7 did the raw-file deep search: refused")):
            with open(path, "w") as f:
                json.dump(data, f)
            self.assertEqual(agents.read_verdicts(path, [{"id": "z1"}], valid, {"agent-7"}), wrong)
        with open(path, "w") as f:
            json.dump({"agent_id": "agent-8", "verdicts": [{"id": "z1"}]}, f)
        self.assertEqual(agents.read_verdicts(path, [{"id": "z1"}], valid, {"agent-7"}), {"z1": {"id": "z1"}})

    def test_an_entry_row_passes_the_both_names_rule_when_the_reply_is_about_its_entry(self):
        from wpe3 import agents
        item = self.item(type="entry", tie="award", title="An Award", entry_kind="award", quote="given by Ann Lee")
        self.assertEqual((item["tie"], item["entry_title"]), ("award", "An Award"))
        self.assertEqual(self.item()["entry_title"], "")     # not for a paper row
        for instructions in (agents.AZ_CHECK, agents.FINAL_CHECK):
            self.assertIn('An entry-type row (tie "subject" or "award") passes the both-names-in-one-reply rule when '
                          "the reply is about that entry: the entry title (entry_title) is in it.", instructions)
        self.assertIn('Entry ties (subject/award) are "strong" per the user.', agents.AZ_CHECK)


class DeepSearchVerdict(unittest.TestCase):
    def setUp(self):
        self.store = Store(tempfile.mkdtemp())
        self.store.save("k1", None, None, {"output": {"text": (
            "Paul Kudlow built TrendMD with his colleague Grace Hopper (https://www.linkedin.com/in/grace-hopper-3). "
            "Roger S. McIntyre: https://www.linkedin.com/in/roger-mcintyre-uhn")}})
        self.item = {"id": "d1", "kind": "deep", "file": self.store.path("k1"), "reply_text": "", "targets": [
            {"target": "Paul Kudlow", "warm_paths": [{"name": "Roger S. McIntyre", "linkedin": ""},
                                                       {"name": "Jane Doe", "linkedin": "https://www.linkedin.com/in/jane-doe-1"}]}]}
        self.missed = {"target": "Paul Kudlow", "name": "Grace Hopper", "tie": "team", "file": self.store.path("k1"),
                       "quote": "his colleague Grace Hopper", "link": "https://www.linkedin.com/in/grace-hopper-3",
                       "link_quote": "Grace Hopper (https://www.linkedin.com/in/grace-hopper-3)"}
        self.link = {"target": "Paul Kudlow", "name": "roger s. mcintyre", "file": "k1.json",
                     "link": "https://www.linkedin.com/in/roger-mcintyre-uhn", "quote": "Roger S. McIntyre: https"}

    def ok(self, missed=(), links=()):
        from wpe3.agents import deep_search_verdict
        return deep_search_verdict({"missed": list(missed), "links": list(links)}, self.item)

    def test_quotes_and_links_must_be_verbatim_in_the_cited_file(self):
        self.assertTrue(self.ok([self.missed], [self.link]))
        self.assertTrue(self.ok())                           # the reply gives nothing
        self.assertTrue(self.ok([dict(self.missed, link="", link_quote="")]))
        self.assertTrue(self.ok([dict(self.missed, quote="his colleague\n  Grace Hopper")]))     # whitespace aside
        self.assertTrue(self.ok([dict(self.missed, company="TrendMD")]))         # a field the verdict may carry
        self.assertFalse(self.ok([dict(self.missed, company="Turing Labs")]))    # not in the file
        self.assertFalse(self.ok([dict(self.missed, title="Paper Q")]))
        for wrong in (dict(self.missed, quote="his friend Grace Hopper"), dict(self.missed, quote="His Colleague Grace Hopper"),
                      dict(self.missed, quote=""), dict(self.missed, file="k2.json"), dict(self.missed, target="Bob Stone"),
                      dict(self.missed, tie="friend"), dict(self.missed, name="Paul Kudlow"), dict(self.missed, name=" "),
                      dict(self.missed, link="https://www.linkedin.com/in/grace-hopper-4"),
                      dict(self.missed, link_quote="Grace Hopper's profile"), dict(self.missed, link="grace-hopper-3")):
            self.assertFalse(self.ok([wrong]), wrong)
        self.assertFalse(self.ok([dict(self.missed, quote="x" * 301)]))
        from wpe3.agents import deep_search_verdict
        self.assertFalse(deep_search_verdict({"missed": []}, self.item))

    def test_links_only_for_current_warm_paths_without_a_link(self):
        self.assertTrue(self.ok(links=[self.link]))
        self.assertFalse(self.ok(links=[dict(self.link, name="Jane Doe")]))          # she has a link
        self.assertFalse(self.ok(links=[dict(self.link, name="Grace Hopper")]))      # not a current warm path
        self.assertFalse(self.ok(links=[dict(self.link, link="https://www.linkedin.com/in/roger-mcintyre")]))
        self.assertFalse(self.ok(links=[dict(self.link, quote="Roger's profile")]))

    def test_the_deep_search_ties_are_those_of_the_name_review_and_the_recommendation(self):
        from wpe3 import agents
        self.assertEqual(agents.DEEP_TIES, agents.TIES + ("recommendation",))
        self.assertIn("subject", agents.DEEP_TIES)
        self.assertIn("award", agents.DEEP_TIES)
        self.assertEqual((agents.DEEP_STEP, agents.AZ_STEP), ("step8b_deep_search", "step9_az_check"))


if __name__ == "__main__":
    unittest.main()
