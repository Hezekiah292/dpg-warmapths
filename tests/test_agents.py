import glob
import json
import os
import tempfile
import unittest

from tests.fake import FakeAgents
from wpe3 import agents


def items(count):
    return [{"id": "n%d" % i, "target": "Paul Kudlow", "name_as_found": "Name %d" % i,
             "reply_text": "Paper X by Jane Doe and Name %d" % i} for i in range(1, count + 1)]


class AgentTaskFiles(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp()
        self.said, self.slept = [], []

    def tasks(self, hook=None):
        return agents.AgentTasks(self.out, self.said.append, self.slept.append, hook)

    def test_batch_files_are_written_under_out_agent_tasks_step(self):
        self.tasks().write("step4_names", "do it", items(3))
        folder = os.path.join(self.out, "agent_tasks", "step4_names")
        files = sorted(os.listdir(folder))
        self.assertEqual(len(files), 3)
        with open(os.path.join(folder, files[0])) as f:
            batch = json.load(f)
        self.assertEqual((batch["step"], batch["items"]), ("step4_names", items(3)[:1]))
        self.assertEqual(batch["instructions"], "do it Write your verdict file after each item, not only at the end.")

    def test_a_step_is_split_over_at_most_20_agents_and_every_item_is_in_one_batch(self):
        waiting = self.tasks().write("step4_names", "do it", items(45))
        self.assertEqual(len(waiting), 20)
        ids = sorted(item["id"] for batch in waiting for item in batch["items"])
        self.assertEqual(ids, sorted(item["id"] for item in items(45)))

    def test_the_engine_pauses_until_every_batch_has_its_verdict_file(self):
        tasks = self.tasks()
        waiting = tasks.write("step4_names", "do it", items(2))
        agent = FakeAgents()

        def one_more_file_per_look(seconds):
            self.slept.append(seconds)
            missing = [b["paths"][0] for b in waiting if not os.path.exists(b["paths"][0])]
            batch = missing[0][:-len(".verdict.json")] + ".json"
            only = tempfile.mkdtemp()
            os.link(batch, os.path.join(only, os.path.basename(batch)))
            agent("step4_names", only)
            os.rename(os.path.join(only, os.path.basename(missing[0])), missing[0])
        tasks.sleep = one_more_file_per_look
        verdicts = tasks.verdicts(waiting, agents.name_verdict)
        self.assertEqual(sorted(verdicts), ["n1", "n2"])
        self.assertEqual(self.slept, [agents.LOOK_EVERY] * 2)

    def test_an_incomplete_verdict_file_is_said_and_waited_for(self):
        tasks = self.tasks()
        waiting = tasks.write("step4_names", "do it", items(1))
        path = waiting[0]["paths"][0]
        with open(path, "w") as f:
            json.dump({"verdicts": [{"id": "n1", "verdict": "keep", "name": "Name 1"}]}, f)       # no quote

        def corrected(seconds):
            with open(path, "w") as f:
                json.dump({"verdicts": [{"id": "n1", "verdict": "keep", "name": "Name 1", "quote": "by Jane Doe"}]}, f)
        tasks.sleep = corrected
        self.assertEqual(tasks.verdicts(waiting, agents.name_verdict)["n1"]["name"], "Name 1")
        self.assertTrue(any("the verdict for item n1 is not complete" in line for line in self.said))

    def test_what_is_wrong_with_a_verdict_file(self):
        path = os.path.join(self.out, "v.json")
        self.assertIsNone(agents.read_verdicts(path, items(1), agents.name_verdict))
        for text, wrong in (("{", "not valid JSON"), ("[]", 'no "verdicts" list'),
                            ('{"verdicts": []}', "no verdict for item n1")):
            with open(path, "w") as f:
                f.write(text)
            self.assertEqual(agents.read_verdicts(path, items(1), agents.name_verdict), wrong)

    def test_verdicts_already_there_are_used_at_once_on_the_next_run(self):
        self.tasks(FakeAgents()).ask("step4_names", "do it", items(3), agents.name_verdict)
        again = self.tasks().ask("step4_names", "do it", items(3), agents.name_verdict)     # no agents this time
        self.assertEqual((sorted(again), self.slept), (["n1", "n2", "n3"], []))
        self.assertEqual(len(glob.glob(os.path.join(self.out, "agent_tasks", "step4_names", "*.verdict.json"))), 3)

    def test_what_a_complete_verdict_is(self):
        item = items(1)[0]
        self.assertTrue(agents.name_verdict({"verdict": "keep", "name": "Name 1", "quote": "by Jane Doe"}, item))
        self.assertFalse(agents.name_verdict({"verdict": "keep", "name": "Name 1", "quote": " "}, item))
        self.assertTrue(agents.name_verdict({"verdict": "delete", "reason": "a journal"}, item))
        self.assertFalse(agents.name_verdict({"verdict": "delete"}, item))
        self.assertTrue(agents.searches_verdict({"searches": ["a", "b"]}, item))
        self.assertFalse(agents.searches_verdict({"searches": "a"}, item))
        self.assertTrue(agents.check_verdict({"verdict": "keep"}, item))
        self.assertTrue(agents.check_verdict({"verdict": "remove", "reason": "namesake"}, item))
        self.assertFalse(agents.check_verdict({"verdict": "remove"}, item))

    def test_the_quote_and_an_expanded_name_must_really_be_in_the_reply(self):
        reply_file = os.path.join(self.out, "reply.json")
        with open(reply_file, "w") as f:
            json.dump({"reply": {"output": {"snippet": "Authors: Roger S. McIntyre,\n Paul Kudlow"}}}, f)
        item = {"id": "n1", "name_as_found": "RS McIntyre", "reply_file": reply_file,
                "reply_text": json.dumps({"authors": ["RS McIntyre", "Paul Kudlow"]})}
        keep = {"verdict": "keep", "name": "Roger S. McIntyre", "quote": "roger s. mcintyre,  paul kudlow"}
        self.assertTrue(agents.name_verdict(keep, item))                      # whitespace and case aside
        self.assertTrue(agents.name_verdict(dict(keep, name="RS McIntyre", quote="RS McIntyre"), item))
        self.assertFalse(agents.name_verdict(dict(keep, quote="they worked together for years"), item))
        self.assertFalse(agents.name_verdict(dict(keep, name="Robert S. McIntyre"), item))

    def test_a_name_an_agent_pulls_from_a_full_reply_needs_its_quote_in_that_reply(self):
        text = json.dumps({"snippet": "Paul Kudlow co-founded TrendMD with Alan Turing in 2014."})
        item = {"id": "f1", "kind": "reply", "target": "Paul Kudlow", "reply_text": text, "reply_file": "none"}
        alan = {"name": "Alan Turing", "quote": "co-founded TrendMD with Alan Turing", "tie": "cofounder",
                "company": "TrendMD"}
        ok = lambda *names: agents.review_verdict({"names": list(names)}, item)
        self.assertTrue(ok(alan))
        self.assertTrue(ok())                                                 # the reply names nobody
        self.assertFalse(ok(dict(alan, quote="they built TrendMD together")))  # a quote that is not there
        self.assertFalse(ok(dict(alan, name="Alan M. Turing")))               # a name that is not there
        self.assertFalse(ok(dict(alan, company="Turing Labs")))               # a company that is not there
        self.assertFalse(ok(dict(alan, tie="friend")))
        self.assertFalse(ok({"name": "Alan Turing", "tie": "cofounder"}))     # no quote
        self.assertFalse(agents.review_verdict({"verdict": "keep"}, item))

    # ---- a stalled agent is replaced; no wait is endless ---------------------------------

    def timed(self, hook=None):
        """Tasks whose clock every pause moves on."""
        self.clock, self.logged = [0], []

        def sleep(seconds):
            self.slept.append(seconds)
            self.clock[0] += seconds
            if len(self.slept) > 2000:
                raise AssertionError("the wait never ends")
        return agents.AgentTasks(self.out, self.said.append, sleep, hook, lambda: self.clock[0],
                                 lambda event, **facts: self.logged.append(dict(facts, event=event)))

    def folder(self, step="step4_names"):
        return os.path.join(self.out, "agent_tasks", step)

    def task_files(self, step="step4_names"):
        return sorted(n for n in os.listdir(self.folder(step)) if not n.endswith(".verdict.json"))

    def test_the_timing_of_the_stall_watch(self):
        self.assertEqual((agents.STALL_SECONDS, agents.REPLACEMENTS), (1200, 3))

    def test_the_wait_for_agents_has_no_bell_and_no_batch_time_limit(self):
        import inspect
        wanted = set(inspect.signature(agents.AgentTasks.__init__).parameters)
        self.assertEqual(wanted, {"self", "out", "say", "sleep", "on_written", "now", "log"})

    def test_a_batch_with_no_verdict_file_for_20_minutes_is_issued_again_for_a_fresh_agent(self):
        launched = []

        def hook(step, folder):                              # whoever starts the agents is told again
            launched.append(self.task_files())
            if len(launched) == 2:                           # the fresh agent answers
                FakeAgents()(step, folder)
        tasks = self.timed(hook)
        verdicts = tasks.ask("step4_names", "do it", items(2), agents.name_verdict, agents=1, missing=agents.no_review)
        self.assertEqual({k: v["verdict"] for k, v in verdicts.items()}, {"n1": "keep", "n2": "keep"})
        self.assertEqual(self.clock[0], 1205)                # replaced at 20 minutes, read at the next look
        first, new = launched[1]
        self.assertEqual((launched[0], new), ([first], first[:-len(".json")] + "_r1.json"))
        with open(os.path.join(self.folder(), new)) as f:
            task = json.load(f)
        self.assertEqual((task["step"], task["instructions"], task["items"], task["replaces"], task["replacement"]),
                         ("step4_names", "do it " + agents.AS_YOU_GO, items(2), first, 1))
        self.assertEqual([(e["event"], e["step"], e["replacement"], e["task"]) for e in self.logged],
                         [("agent stalled, replaced", "step4_names", 1, os.path.join(self.folder(), new))])
        self.assertTrue(any(line.startswith("agent stalled, replaced") and new in line for line in self.said))

    def test_verdicts_already_written_are_kept_and_only_the_rest_goes_to_the_fresh_agent(self):
        def hook(step, folder):
            for path in glob.glob(os.path.join(folder, "batch_*.json")):
                if path.endswith(".verdict.json") or os.path.exists(path[:-len(".json")] + ".verdict.json"):
                    continue
                with open(path) as f:
                    ids = [i["id"] for i in json.load(f)["items"]]
                with open(path[:-len(".json")] + ".verdict.json", "w") as f:        # the first item only, then stalls
                    json.dump({"verdicts": [{"id": ids[0], "verdict": "keep", "name": "Name %s" % ids[0][1:],
                                             "quote": "by Jane Doe"}]}, f)
        tasks = self.timed(hook)
        verdicts = tasks.ask("step4_names", "do it", items(3), agents.name_verdict, agents=1, missing=agents.no_review)
        self.assertEqual([verdicts[k].get("not_checked", False) for k in ("n1", "n2", "n3")], [False] * 3)
        asked = []
        for name in self.task_files():
            with open(os.path.join(self.folder(), name)) as f:
                asked.append([i["id"] for i in json.load(f)["items"]])
        self.assertEqual(asked, [["n1", "n2", "n3"], ["n2", "n3"], ["n3"]])
        self.assertEqual(len(os.listdir(os.path.join(self.out, "agent_verdicts", "step4_names"))), 3)

    def test_a_verdict_file_that_grows_is_no_stall(self):
        tasks = self.timed()
        waiting = tasks.write("step4_names", "do it", items(1))
        path, text = waiting[0]["paths"][0], [""]
        sleep = tasks.sleep

        def growing(seconds):                                # the agent writes on, a little every 15 minutes
            sleep(seconds)
            if self.clock[0] % 900 == 0 and self.clock[0] <= 6300:
                text[0] += " "
                done = self.clock[0] == 6300
                with open(path, "w") as f:
                    f.write(json.dumps({"verdicts": [{"id": "n1", "verdict": "keep", "name": "Name 1",
                                                      "quote": "by Jane Doe"}]}) if done else "{" + text[0])
        tasks.sleep = growing
        self.assertEqual(tasks.verdicts(waiting, agents.name_verdict, missing=agents.no_review)["n1"]["verdict"], "keep")
        self.assertEqual((self.clock[0], self.logged), (6300, []))       # 105 minutes, and never replaced

    def test_after_3_replacements_the_items_are_not_checked_and_no_wait_is_endless(self):
        tasks = self.timed()
        verdicts = tasks.ask("step9_check1", "do it", items(2), agents.check_verdict, agents=1, missing=agents.no_check)
        self.assertEqual(verdicts, {"n1": {"id": "n1", "verdict": "keep", "not_checked": True},
                                    "n2": {"id": "n2", "verdict": "keep", "not_checked": True}})
        self.assertEqual(self.clock[0], 4 * 1200)            # the first agent and 3 fresh ones, 20 minutes each
        self.assertEqual([e["event"] for e in self.logged],
                         ["agent stalled, replaced"] * 3 + ["agent verdict missing: not checked"] * 2)
        self.assertEqual([e.get("replacement") for e in self.logged[:3]], [1, 2, 3])
        self.assertEqual(self.logged[-1]["why"], "no verdict file after 3 replacements of a stalled agent")
        self.assertEqual(len(self.task_files("step9_check1")), 4)
        self.assertFalse(os.path.exists(os.path.join(self.out, "agent_verdicts")))      # a default is not kept

    def test_a_verdict_file_that_stays_wrong_is_a_stall_too(self):
        def wrong(step, folder):
            for path in glob.glob(os.path.join(folder, "batch_*.json")):
                if not path.endswith(".verdict.json"):
                    with open(path[:-len(".json")] + ".verdict.json", "w") as f:
                        f.write('{"verdicts": []}')
        tasks = self.timed(wrong)
        verdicts = tasks.ask("step7_searches", "do it", items(1), agents.searches_verdict, missing=agents.no_searches)
        self.assertEqual((verdicts["n1"]["searches"], self.clock[0]), ([], 4815))    # each new wrong file: one look
        self.assertEqual(self.logged[-1]["why"], "no verdict for item n1 after 3 replacements of a stalled agent")

    def test_a_replaced_agents_late_verdict_file_still_counts(self):
        tasks = self.timed()
        waiting = tasks.write("step4_names", "do it", items(1))
        sleep = tasks.sleep

        def late(seconds):
            sleep(seconds)
            if self.clock[0] == 1500:                        # the first agent, replaced at 1200, answers after all
                with open(waiting[0]["paths"][0], "w") as f:
                    json.dump({"verdicts": [{"id": "n1", "verdict": "keep", "name": "Name 1", "quote": "by Jane Doe"}]}, f)
        tasks.sleep = late
        self.assertEqual(tasks.verdicts(waiting, agents.name_verdict, missing=agents.no_review)["n1"]["name"], "Name 1")
        self.assertEqual(self.clock[0], 1500)

    def test_what_a_step_does_with_an_item_no_agent_checked(self):
        self.assertEqual(agents.NOT_CHECKED, "not checked")
        self.assertEqual(agents.no_review({"kind": "reply"}), {"names": [], "not_checked": True})
        self.assertEqual(agents.no_review({"kind": "name"}), {"verdict": "keep", "not_checked": True})
        self.assertEqual(agents.no_searches({}), {"searches": [], "not_checked": True})
        self.assertEqual(agents.no_finding({}), {"missed": [], "links": [], "not_checked": True})
        self.assertEqual(agents.no_check({}), {"verdict": "keep", "not_checked": True})      # never remove
        self.assertEqual(agents.no_deep_check({}), {"verdict": "KEEP", "quote": "", "not_checked": True})
        self.assertEqual(agents.no_az({}), {"not_checked": True})                             # never FALSE
        with self.assertRaises(TimeoutError):                # a step with no default still ends
            self.timed().ask("step4_names", "do it", items(1), agents.name_verdict)

    # ---- verdicts kept per item ----------------------------------------------------------

    def batches(self, step="step4_names"):
        folder = os.path.join(self.out, "agent_tasks", step)
        found = []
        for path in sorted(glob.glob(os.path.join(folder, "batch_*.json"))):
            if not path.endswith(".verdict.json"):
                with open(path) as f:
                    found.append([i["name_as_found"] for i in json.load(f)["items"]])
        return found

    def test_one_new_item_does_not_redo_the_others_even_when_they_are_renumbered(self):
        first = FakeAgents()
        self.tasks(first).ask("step4_names", "do it", items(3), agents.name_verdict, agents=1)
        more = [{"id": "n1", "target": "Paul Kudlow", "name_as_found": "New Name", "reply_text": "New Name"}] + [
            dict(item, id="n%d" % n) for n, item in enumerate(items(3), 2)]          # every old item has a new id
        second = FakeAgents()
        verdicts = self.tasks(second).ask("step4_names", "do it", more, agents.name_verdict, agents=1)
        self.assertEqual([i["name_as_found"] for i in second.items["step4_names"]], ["New Name"])   # only it is asked
        self.assertEqual({k: v["name"] for k, v in verdicts.items()},
                         {"n1": "New Name", "n2": "Name 1", "n3": "Name 2", "n4": "Name 3"})
        self.assertEqual(sorted(self.batches()), [["Name 1", "Name 2", "Name 3"], ["New Name"]])
        self.assertEqual(len(os.listdir(os.path.join(self.out, "agent_verdicts", "step4_names"))), 4)

    def test_a_changed_item_is_asked_again(self):
        self.tasks(FakeAgents()).ask("step4_names", "do it", items(2), agents.name_verdict)
        changed = items(2)
        changed[1]["reply_text"] = "Another reply with Name 2"
        again = FakeAgents()
        self.tasks(again).ask("step4_names", "do it", changed, agents.name_verdict)
        self.assertEqual([i["id"] for i in again.items["step4_names"]], ["n2"])

    def test_an_items_own_key_keeps_its_verdict_whatever_else_changes_while_the_verdict_is_still_valid(self):
        keyed = [dict(item, key="reply k%d" % n) for n, item in enumerate(items(2))]
        self.tasks(FakeAgents()).ask("step4_names", "do it", keyed, agents.name_verdict)
        keyed[0]["target"] = "Somebody Else"               # not what the verdict is checked against
        keyed[1]["reply_text"] = "the quote is gone"         # the kept verdict's quote is no longer in the reply
        again = FakeAgents({"Name 2": ("delete", "gone")})
        self.tasks(again).ask("step4_names", "do it", keyed, agents.name_verdict)
        self.assertEqual([i["id"] for i in again.items["step4_names"]], ["n2"])

    def test_verdict_files_an_earlier_process_never_read_are_used_when_the_batches_are_cut_anew(self):
        tasks = self.tasks()
        tasks.write("step4_names", "do it", items(4), 2)
        FakeAgents()("step4_names", os.path.join(self.out, "agent_tasks", "step4_names"))   # the agents answered,
        again = FakeAgents()                                                                  # the engine had died
        verdicts = self.tasks(again).ask("step4_names", "do it", items(5), agents.name_verdict, agents=1)
        self.assertEqual([i["id"] for i in again.items["step4_names"]], ["n5"])
        self.assertEqual(sorted(verdicts), ["n1", "n2", "n3", "n4", "n5"])

    def test_a_kept_verdict_of_a_refused_agent_is_not_used(self):
        one = lambda agent: FakeAgents(agent_ids={"step4_names": agent})
        self.tasks(one("agent-7")).ask("step4_names", "do it", items(1), agents.name_verdict, refused_agents=set())
        self.assertEqual(self.tasks().agent_ids("step4_names"), {"agent-7"})
        other = one("agent-8")
        other.redo = True
        verdicts = self.tasks(other).ask("step4_names", "do it", items(1), agents.name_verdict, refused_agents={"agent-7"})
        self.assertEqual(len(other.items["step4_names"]), 1)             # agent-7's kept verdict is not used
        self.assertEqual(sorted(verdicts), ["n1"])
        self.assertEqual(self.tasks().agent_ids("step4_names"), {"agent-8"})

    def test_a_step_can_be_one_batch(self):
        self.assertEqual(len(self.tasks().write("step9_deep_check", "do it", items(45), agents=1)), 1)

    def test_no_items_means_no_files_and_no_pause(self):
        self.assertEqual(self.tasks().ask("step4_names", "do it", [], agents.name_verdict), {})
        self.assertEqual(self.said, [])


if __name__ == "__main__":
    unittest.main()
