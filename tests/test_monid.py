import json
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from tests.fake import FakeMonid
from wpe3 import monid as monid_module
from wpe3.monid import (Budget, Client, Monid, NoCall, OldCalls, RateLimited, Refused, Stops, Store, Tool,
                        Unanswered, call_key, charge_of)

SLEPT = []
PAID = Tool("apify", "/paid", 1.0)
FREE = Tool("litescrape", "/free", 0.5)


class Sends:
    """A Monid whose send is one function."""

    def __init__(self, send):
        self.send = lambda provider, endpoint, tool_input, on_run=None: send(provider, endpoint, tool_input)


def client(fake, budget=100, bell=10, now=lambda: 0, folder=None, old=None, continues=(), sleep=None):
    store = Store(folder or tempfile.mkdtemp(), old)
    monid = fake if hasattr(fake, "send") else Sends(fake)
    logged = []
    log = lambda event, **facts: logged.append(dict(facts, event=event))
    c = Client(store, Budget(budget), Stops(log, continues), bell, monid, now, log, sleep or SLEPT.append)
    c.logged = logged
    return c


class Clock:
    """A clock that every pause moves on, so a loop with pauses reaches the bell."""

    def __init__(self):
        self.now, self.slept = 0, []

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class SavedReplies(unittest.TestCase):
    def test_a_saved_reply_is_reused_free_and_never_sent_twice(self):
        fake = FakeMonid([("/paid", "a", {"x": 1})], charges={"/paid": 1.0})
        c = client(fake)
        first = c.call(PAID, {"body": {"q": "a"}})
        again = c.call(PAID, {"body": {"q": "a"}})
        self.assertEqual((first.output, first.sent), ({"x": 1}, True))
        self.assertEqual((again.output, again.sent), ({"x": 1}, False))
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(c.budget.spent, 1.0)

    def test_saved_replies_are_reused_across_runs(self):
        folder = tempfile.mkdtemp()
        client(FakeMonid([("/paid", "a", {"x": 1})]), folder=folder).call(PAID, {"body": {"q": "a"}})
        second_run = FakeMonid()
        reply = client(second_run, folder=folder).call(PAID, {"body": {"q": "a"}})
        self.assertEqual((reply.output, reply.sent, second_run.sent), ({"x": 1}, False, []))

    def test_the_key_is_tool_plus_exact_input(self):
        fake = FakeMonid()
        c = client(fake)
        c.call(PAID, {"body": {"q": "a"}})
        c.call(PAID, {"body": {"q": "a "}})
        c.call(FREE, {"body": {"q": "a"}})
        self.assertEqual(len(fake.sent), 3)

    def test_the_sent_note_is_written_whole_or_not_at_all(self):
        store = Store(tempfile.mkdtemp())
        store.mark_sent("k", "run-1")
        with mock.patch("json.dump", side_effect=lambda data, f: f.write('{"runId"') and 1 / 0):
            with self.assertRaises(ZeroDivisionError):
                store.mark_sent("k", "run-2")                # stopped in the middle of the write
        self.assertEqual(store.open_run("k"), "run-1")

    def test_only_calls_really_sent_with_no_reply_yet_are_out(self):
        fake = FakeMonid(charges={"/paid": 1.0})
        c = client(fake)
        c.call(PAID, {"body": {"q": "reused"}})
        for key in ("out", "waiting", call_key(PAID, {"body": {"q": "reused"}})):
            c.in_flight[key] = threading.Event()
        c.store.mark_sent("out", "run-1")
        self.assertEqual(c.at_stake(), (1.0, 1))             # the spend, and the one call that is out

    def out_with_no_reply(self, folder):
        """A call that went out, got its run id, and never got its reply."""
        Store(folder).mark_sent(call_key(PAID, {"body": {}}), "run-7")

    def test_no_saved_reply_and_the_run_was_charged_its_reply_is_used(self):
        folder = tempfile.mkdtemp()
        self.out_with_no_reply(folder)
        fake = FakeMonid(records={"run-7": {"runId": "run-7", "status": "COMPLETED", "output": {"x": 1},
                                            "cost": {"value": 1.0}}})
        c = client(fake, folder=folder)
        reply = c.call(PAID, {"body": {}})
        self.assertEqual((reply.output, reply.sent), ({"x": 1}, False))
        self.assertEqual((fake.asked_records, fake.sent), (["run-7"], []))
        self.assertEqual(c.budget.spent, 1.0)            # a recovered record's charge is counted
        self.assertEqual(client(FakeMonid(), folder=folder).call(PAID, {"body": {}}).output, {"x": 1})

    def test_a_finished_run_with_no_charge_gives_its_reply_too(self):
        folder = tempfile.mkdtemp()
        self.out_with_no_reply(folder)
        fake = FakeMonid(records={"run-7": {"runId": "run-7", "status": "COMPLETED", "output": {"x": 5},
                                            "cost": {"value": 0}}})
        self.assertEqual(client(fake, folder=folder).call(PAID, {"body": {}}).output, {"x": 5})
        self.assertEqual(fake.sent, [])

    NOT_RUN = {"run-7": {"runId": "run-7", "status": "FAILED", "output": None, "cost": {"value": 0}}}

    def test_a_run_monids_record_shows_was_not_charged_is_sent_again_with_no_question(self):
        folder = tempfile.mkdtemp()
        self.out_with_no_reply(folder)
        fake = FakeMonid([("/paid", "", {"x": 2})], records=self.NOT_RUN)
        c = client(fake, folder=folder)
        reply = c.call(PAID, {"body": {}})
        self.assertEqual((reply.output, reply.sent, len(fake.sent), c.resent), ({"x": 2}, True, 1, 1))
        self.assertEqual(fake.asked_records, ["run-7"])
        self.assertEqual(c.logged, [{"event": "sent again: Monid's record shows no charge", "tool": "apify:/paid",
                                     "run": "run-7", "status": "FAILED"}])

    def test_a_charged_run_or_one_whose_record_states_no_charge_is_never_sent_again(self):
        for record in ({"runId": "run-7", "status": "FAILED", "output": None, "cost": {"value": 1.0}},
                       {"runId": "run-7", "status": "FAILED", "output": None}):
            folder = tempfile.mkdtemp()
            self.out_with_no_reply(folder)
            fake = FakeMonid([("/paid", "", {"x": 2})], records={"run-7": record})
            c = client(fake, folder=folder)
            with self.assertRaises(NoCall) as why:
                c.call(PAID, {"body": {}})
            self.assertIn("not sent again", str(why.exception))
            self.assertEqual((fake.sent, c.resent), ([], 0))
            self.assertFalse(os.path.exists(c.store.path(call_key(PAID, {"body": {}}))))   # not a saved reply

    def test_a_recovered_records_charge_reaches_the_budget_and_what_the_budget_tells(self):
        for record, spent in (({"status": "COMPLETED", "output": {"x": 1}, "cost": {"value": 0.06}}, 0.06),
                              ({"status": "FAILED", "output": None, "cost": {"value": 0.25}}, 0.25)):
            folder, told = tempfile.mkdtemp(), []
            self.out_with_no_reply(folder)
            c = client(FakeMonid(records={"run-7": dict(record, runId="run-7")}), folder=folder)
            c.budget.on_charge = told.append             # what the run writes to spent.jsonl
            try:
                c.call(PAID, {"body": {}})
            except NoCall:
                pass
            self.assertEqual((c.budget.spent, told, c.budget.held), (spent, [spent], 0))

    def no_run_id(self, folder):
        """A call that went out and got no run id: its sent marker is all there is."""
        Store(folder).mark_sent(call_key(PAID, {"body": {}}), sent_at=0)

    def test_no_run_id_a_run_found_in_monids_run_list_gives_its_record_and_its_charge_is_counted(self):
        folder = tempfile.mkdtemp()
        self.no_run_id(folder)
        fake = FakeMonid(runs=[("/paid", "", "run-9")], records={"run-9": {
            "runId": "run-9", "status": "COMPLETED", "output": {"x": 9}, "cost": {"value": 0.5}}})
        c = client(fake, folder=folder)
        reply = c.call(PAID, {"body": {}})
        self.assertEqual((reply.output, reply.sent, fake.sent, fake.asked_records), ({"x": 9}, False, [], ["run-9"]))
        self.assertEqual((fake.looked_up, c.budget.spent, c.resent), ([("/paid", {"body": {}})], 0.5, 0))
        self.assertEqual(c.logged[0], {"event": "run found in Monid's run list", "tool": "apify:/paid", "run": "run-9"})

    def test_no_run_id_and_no_such_run_in_the_list_the_call_is_sent_again_once(self):
        folder = tempfile.mkdtemp()
        self.no_run_id(folder)
        fake = FakeMonid([("/paid", "", {"x": 3})])
        c = client(fake, folder=folder)
        reply = c.call(PAID, {"body": {}})
        self.assertEqual((reply.output, reply.sent, len(fake.sent), c.resent), ({"x": 3}, True, 1, 1))
        self.assertEqual(c.logged, [{"event": "sent again once: Monid's run list has no such run", "tool": "apify:/paid"}])

    def test_no_run_id_a_call_sent_again_once_is_never_sent_a_second_time(self):
        folder, tries = tempfile.mkdtemp(), []
        self.no_run_id(folder)

        class NoAnswer(FakeMonid):
            def send(self, provider, endpoint, tool_input, on_run=lambda run_id: None):
                tries.append(endpoint)
                raise OSError("connection lost")
        c = client(NoAnswer(), folder=folder)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertIn("sent again once already", str(why.exception))
        self.assertEqual((len(tries), c.resent, c.budget.held), (1, 1, 0))
        later = client(NoAnswer(), folder=folder)        # the next run: the marker remembers the re-send
        with self.assertRaises(NoCall):
            later.call(PAID, {"body": {}})
        self.assertEqual((len(tries), later.resent), (1, 0))

    def test_no_run_id_and_the_run_list_cannot_be_asked_the_call_is_sent_again_once(self):
        folder = tempfile.mkdtemp()
        self.no_run_id(folder)
        fake = FakeMonid([("/paid", "", {"x": 3})], list_fails=True)
        c = client(fake, folder=folder)
        self.assertEqual(c.call(PAID, {"body": {}}).output, {"x": 3})     # put back (user, 9 Dec)
        self.assertEqual((len(fake.sent), c.resent), (1, 1))
        self.assertEqual(c.logged[0], {"event": "run list lookup failed: sent again once", "tool": "apify:/paid",
                                       "why": "OSError: the run list did not answer"})

    # ---- Monid's run list, as the Meridius run's saved requests and replies show it ----

    T0 = 1796724000                                      # 2026-12-08T10:00:00Z, when the call went out

    def listing(self, pages, records=None, fail=(), clock=None):
        """A Monid whose run list has these pages and whose runs have these inputs."""
        asked = []

        def request(method, path, payload=None):
            asked.append((method, path))
            if path in fail:
                raise OSError("no answer")
            if path.startswith("/v1/runs?"):
                number = int(path.split("&cursor=c")[1]) if "&cursor=" in path else 0
                page = {"items": pages[number]}
                return dict(page, cursor="c%d" % (number + 1)) if number + 1 < len(pages) else page
            return (records or {})[path[len("/v1/runs/"):]]
        real = Monid(request, sleep=lambda s: None)
        real.now = clock or (lambda: self.T0 + 30)
        return real, asked

    def a_run(self, run_id, after=1.0, status="COMPLETED", provider="apify", endpoint="/paid"):
        """A listed run, created `after` seconds after the call went out."""
        from datetime import datetime, timezone
        created = datetime.fromtimestamp(self.T0 + after, timezone.utc).isoformat(timespec="milliseconds")
        return {"runId": run_id, "provider": provider, "endpoint": endpoint, "status": status,
                "createdAt": created.replace("+00:00", "Z")}

    SAME = {"input": {"body": {"q": 1}}}
    WANTED = ("apify", "/paid", {"body": {"q": 1}})

    def test_the_run_list_is_asked_as_the_meridius_run_asked_it(self):
        self.assertEqual((monid_module.RUN_LIST_PATH, monid_module.RUN_LIST_PAGE), ("/v1/runs", 100))
        pages = [[self.a_run("r9", 9)], [], [self.a_run("r7", 7, provider="other"), self.a_run("r6", 6, endpoint="/free")],
                 [self.a_run("r5", 5)]]
        records = {"r9": {"runId": "r9", "input": {"body": {"q": "other"}}},
                   "r5": {"runId": "r5", "input": {"body": {"q": 1}, "queryParams": {}, "pathParams": None}}}
        real, asked = self.listing(pages, records)
        self.assertEqual(real.find_run(*self.WANTED, since=self.T0), "r5")           # on the last page
        self.assertEqual(asked[:4], [("GET", "/v1/runs?limit=100"), ("GET", "/v1/runs?limit=100&cursor=c1"),
                                     ("GET", "/v1/runs?limit=100&cursor=c2"), ("GET", "/v1/runs?limit=100&cursor=c3")])
        self.assertEqual(sorted(asked[4:]), [("GET", "/v1/runs/r5"), ("GET", "/v1/runs/r9")])  # same tool only

    def test_only_a_run_created_after_the_call_went_out_less_120_seconds_of_slack_can_match(self):
        self.assertEqual(monid_module.SLACK, 120)
        old = [self.a_run("r3", -120), self.a_run("r2", -120.5, "FAILED"), self.a_run("r1", -3600, "FAILED")]
        real, asked = self.listing([old], {"r3": self.SAME, "r2": self.SAME, "r1": self.SAME})
        self.assertEqual(real.find_run(*self.WANTED, since=self.T0), "r3")           # 120 s before: still in
        real, asked = self.listing([old[1:]], {"r2": self.SAME, "r1": self.SAME})
        self.assertIsNone(real.find_run(*self.WANTED, since=self.T0))                # the same input, but earlier runs
        self.assertEqual(asked, [("GET", "/v1/runs?limit=100")])                     # their records are not even read

    def test_a_clock_of_this_machine_that_is_ahead_of_monids_still_finds_the_run(self):
        """The guardian's probe: Monid stamps the run 1 s after the send; this machine's clock is ahead."""
        for ahead, found in ((0.5, "r9"), (2, "r9"), (30, "r9"), (119, "r9"), (125, None)):
            real, _ = self.listing([[self.a_run("r9", 1)], [self.a_run("r8", -500)]], {"r9": self.SAME})
            self.assertEqual(real.find_run(*self.WANTED, since=self.T0 + ahead), found, ahead)

    def test_a_completed_run_is_matched_first_then_the_newest(self):
        pages = [[self.a_run("r3", 3, "FAILED"), self.a_run("r2", 2, "FAILED"), self.a_run("r1", 1)]]
        real, _ = self.listing(pages, {"r3": self.SAME, "r2": self.SAME, "r1": self.SAME})
        self.assertEqual(real.find_run(*self.WANTED, since=self.T0), "r1")
        real, _ = self.listing([pages[0][:2]], {"r3": self.SAME, "r2": self.SAME})
        self.assertEqual(real.find_run(*self.WANTED, since=self.T0), "r3")

    def test_paging_stops_once_the_runs_are_older_than_the_call_less_the_slack(self):
        pages = [[self.a_run("r9", 9), self.a_run("r8", 8)], [self.a_run("r7", -60), self.a_run("r6", -121)],
                 [self.a_run("r5", -125)], [self.a_run("r4", -900)]]
        records = {r: {"input": {"body": {"q": "other"}}} for r in ("r9", "r8", "r7")}
        real, asked = self.listing(pages, records)
        self.assertIsNone(real.find_run(*self.WANTED, since=self.T0))
        self.assertEqual([path for _, path in asked if "?" in path],
                         ["/v1/runs?limit=100", "/v1/runs?limit=100&cursor=c1"])     # pages 3 and 4 are not read
        self.assertEqual(sorted(path for _, path in asked if "?" not in path),
                         ["/v1/runs/r7", "/v1/runs/r8", "/v1/runs/r9"])              # r7: inside the slack
        mixed = [[self.a_run("r1", 9), self.a_run("r9", -500)], [self.a_run("r5", 5)]]  # not in the order of the ids:
        real, asked = self.listing(mixed, {"r1": self.SAME, "r5": {"input": {"body": {"q": 1}}}})
        real.inputs["r1"] = {"body": {"q": "other"}}
        self.assertEqual(real.find_run(*self.WANTED, since=self.T0), "r5")           # then every page is read

    def test_the_bell_is_checked_between_two_records_too(self):
        pages = [[self.a_run("r9", 9), self.a_run("r8", 8), self.a_run("r7", 7)]]
        other = {"input": {"body": {"q": "other"}}}
        real, asked = self.listing(pages, {"r9": other, "r8": other, "r7": other})
        real.bell_rung = lambda: len(asked) >= 2             # the bell rings while the first record is read
        with self.assertRaises(LookupError) as why:
            real.find_run(*self.WANTED, since=self.T0)
        self.assertIn("the bell rang between two records", str(why.exception))
        self.assertEqual(asked, [("GET", "/v1/runs?limit=100"), ("GET", "/v1/runs/r9")])

    def test_a_read_for_a_lookup_has_a_30_second_timeout_and_a_call_keeps_its_own(self):
        import io
        self.assertEqual(monid_module.LOOKUP_TIMEOUT, 30)
        timeouts = []

        class Answer(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def urlopen(request, timeout=None):
            timeouts.append((request.get_method(), request.full_url.split("/v1/")[1].split("?")[0], timeout))
            return Answer(json.dumps({"items": [self.a_run("r9", 9)], "input": {"body": {}}, "runId": "x",
                                      "status": "COMPLETED"}).encode())
        with mock.patch.dict(os.environ, {"MONID_API_KEY": "k"}), \
                mock.patch.object(monid_module.urllib.request, "urlopen", urlopen):
            real = Monid(sleep=lambda s: None)
            real.run_list_shape()
            real.find_run("apify", "/paid", {"body": {}}, since=self.T0)
            real.send("apify", "/paid", {"body": {}})
        self.assertEqual(timeouts, [("GET", "runs", 30), ("GET", "runs", 30), ("GET", "runs/r9", 30), ("POST", "run", 300)])

    def test_not_found_is_said_only_when_every_page_and_record_was_read_with_no_error(self):
        pages = [[self.a_run("r9", 9)], [self.a_run("r8", 8)]]
        records = {"r9": {"input": {"body": {"q": "other"}}}, "r8": {"input": {"body": {"q": "another"}}}}
        find = lambda real: real.find_run(*self.WANTED, since=self.T0)
        self.assertIsNone(find(self.listing(pages, records)[0]))
        for fail in ("/v1/runs?limit=100", "/v1/runs?limit=100&cursor=c1", "/v1/runs/r8"):
            with self.assertRaises(OSError):                 # a page or a record that cannot be read
                find(self.listing(pages, records, fail=[fail])[0])
        for broken in ([{"runs": []}], [["not a run"]], [[{"provider": "apify", "endpoint": "/paid"}]],
                       [[dict(self.a_run("r9"), createdAt="yesterday")]]):
            real = Monid(lambda method, path, payload=None, broken=broken:
                         broken[0] if isinstance(broken[0], dict) else {"items": broken[0]}, sleep=lambda s: None)
            with self.assertRaises(LookupError):             # not the known form: no proof
                find(real)
        with self.assertRaises(LookupError):                 # a record that states no input
            find(self.listing(pages, dict(records, r8={"runId": "r8"}))[0])
        endless = Monid(lambda method, path, payload=None: {"items": [], "cursor": "same"}, sleep=lambda s: None)
        with self.assertRaises(LookupError):                 # a list that does not end
            find(endless)

    def test_the_bell_is_checked_between_two_pages_of_the_run_list(self):
        pages = [[self.a_run("r9", 9)], [self.a_run("r8", 8)], [self.a_run("r7", 7)]]
        real, asked = self.listing(pages, {})
        real.bell_rung = lambda: len(asked) >= 2             # the bell rings while page 2 is read
        with self.assertRaises(LookupError) as why:
            real.find_run("other", "/x", {}, since=self.T0)
        self.assertIn("the bell rang", str(why.exception))
        self.assertEqual(len(asked), 2)                      # page 3 is not asked for
        c = client(self.listing(pages, {})[0], bell=10, now=lambda: 11)
        self.assertEqual((c.monid.bell_rung(), c.monid.now()), (True, 11))    # the client gives the bell and the clock

    def test_a_page_of_the_run_list_is_used_again_for_60_seconds_when_it_was_read_late_enough(self):
        self.assertEqual(monid_module.PAGE_CACHE, 60)
        clock = [self.T0 + 30]
        pages = [[self.a_run("r9", 9)], [self.a_run("r8", -800)]]
        real, asked = self.listing(pages, {"r9": {"input": {"body": {"q": "other"}}}}, clock=lambda: clock[0])
        find = lambda since: real.find_run(*self.WANTED, since=since)
        self.assertIsNone(find(self.T0))
        self.assertIsNone(find(self.T0 - 5))                 # read 35 s after this call went out: used again
        self.assertEqual(len(asked), 2 + 1)                  # two pages and one record, once
        self.assertIsNone(find(self.T0 + 1))                 # read only 29 s after this one: it could lack the run
        self.assertEqual(len(asked), 3 + 2)
        clock[0] += 59
        self.assertIsNone(find(self.T0))
        self.assertEqual(len(asked), 5)
        clock[0] += 1                                        # 60 s old: read again
        self.assertIsNone(find(self.T0))
        self.assertEqual(len(asked), 7)

    def test_only_one_lookup_runs_at_a_time(self):
        inside, most = [0], [0]

        def request(method, path, payload=None):
            inside[0] += 1
            most[0] = max(most[0], inside[0])
            time.sleep(0.01)
            inside[0] -= 1
            return {"items": [self.a_run("r9", 9)]}
        real = Monid(request, sleep=lambda s: None)
        real.now = lambda: self.T0                           # nothing is used again: every lookup reads
        threads = [threading.Thread(target=real.find_run, args=("other", "/x", {}, self.T0)) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(most[0], 1)

    def test_the_cursor_is_url_encoded_once_whether_monid_gives_it_encoded_or_not(self):
        for cursor, sent in (("a+b/c==", "a%2Bb%2Fc%3D%3D"), ("eyJ2fX0%3D", "eyJ2fX0%3D")):
            asked = []

            def request(method, path, payload=None, cursor=cursor):
                asked.append(path)
                return {"items": []} if "cursor=" in path else {"items": [], "cursor": cursor}
            Monid(request, sleep=lambda s: None).find_run("other", "/x", {}, since=self.T0)
            self.assertEqual(asked, ["/v1/runs?limit=100", "/v1/runs?limit=100&cursor=" + sent])

    def test_inputs_are_compared_with_keys_sorted_and_none_values_dropped(self):
        same = monid_module.given
        self.assertEqual(same({"body": {"b": 1, "a": {"y": None, "x": [{"k": None, "j": 2}]}}, "queryParams": None}),
                         same({"body": {"a": {"x": [{"j": 2}]}, "b": 1, "c": None}}))
        self.assertEqual(same({"body": {"q": 1}, "queryParams": {}}), same({"body": {"q": 1}}))
        self.assertNotEqual(same({"body": {"q": 1}}), same({"body": {"q": "1"}}))
        self.assertNotEqual(same({"body": {"q": [1, 2]}}), same({"body": {"q": [2, 1]}}))
        real, _ = self.listing([[self.a_run("r9", 9)]], {"r9": {"input": {"body": {"z": None, "q": 1}, "pathParams": None}}})
        self.assertEqual(real.find_run(*self.WANTED, since=self.T0), "r9")

    def test_the_shape_of_the_run_list_is_checked_with_one_free_read(self):
        good = dict(self.a_run("r9"), cost={"value": 0})

        def shape(page):
            asked = []
            real = Monid(lambda method, path, payload=None: asked.append((method, path)) or page, sleep=lambda s: None)
            return real.run_list_shape(), asked
        self.assertEqual(shape({"items": [good], "cursor": "c1"}), (None, [("GET", "/v1/runs?limit=100")]))
        self.assertIsNone(shape({"items": [good]})[0])       # the last page has no cursor
        self.assertEqual(shape({"runs": [good]})[0], 'no "items" list')
        self.assertEqual(shape({"items": [good], "cursor": 7})[0], '"cursor" is not text')
        self.assertEqual(shape({"items": ["r9"]})[0], "an item is not a run")
        for field in ("runId", "provider", "endpoint", "createdAt"):
            self.assertEqual(shape({"items": [good, {k: v for k, v in good.items() if k != field}]})[0],
                             'an item has no "%s"' % field)
        self.assertIn("is not a time", shape({"items": [dict(good, createdAt="yesterday")]})[0])

    def test_a_run_list_that_is_not_as_expected_switches_the_lookup_off_for_the_run(self):
        folder, said = tempfile.mkdtemp(), []
        self.no_run_id(folder)
        fake = FakeMonid([("/paid", "", {"x": 3})])
        fake.shape_wrong = 'an item has no "createdAt"'
        c = client(fake, folder=folder)
        self.assertEqual(c.check_run_list(said.append), 'an item has no "createdAt"')
        self.assertEqual(c.logged, [{"event": "run list lookup switched off for this run",
                                     "why": 'an item has no "createdAt"'}])
        self.assertTrue(said[0].startswith("WARNING: Monid's run list is not as expected (an item has no"))
        del SLEPT[:]
        self.assertEqual(c.call(PAID, {"body": {}}).output, {"x": 3})         # put back: sent again once
        self.assertEqual((fake.looked_up, len(fake.sent), SLEPT), ([], 1, []))   # no lookup, one re-send, no wait
        self.assertTrue(any("the lookup is off for this run" in e.get("why", "") for e in c.logged))
        ok = client(FakeMonid(), folder=folder)
        self.assertEqual((ok.check_run_list(said.append), ok.lookup_off, len(said)), (None, None, 1))

    def test_a_start_read_that_fails_is_tried_3_times_and_then_made_again_at_the_first_lookup(self):
        self.assertEqual(monid_module.SHAPE_TRIES, 3)
        folder, said, slept = tempfile.mkdtemp(), [], []
        self.no_run_id(folder)

        class Down(FakeMonid):
            reads, fails = 0, 2

            def run_list_shape(self):
                self.reads += 1
                if self.reads <= self.fails:
                    raise OSError("HTTP 503")
                return None
        fake = Down([("/paid", "", {"x": 3})])
        c = client(fake, folder=folder, sleep=slept.append)
        self.assertEqual((c.check_run_list(said.append), fake.reads, slept, said), (None, 3, [2, 2], []))    # the 3rd read
        self.assertEqual((c.lookup_off, c.shape_unread), (None, False))

        fake = Down([("/paid", "", {"x": 3})])
        fake.fails = 3                                       # every read of the start fails
        c = client(fake, folder=folder, sleep=slept.append)
        self.assertEqual((c.check_run_list(said.append), fake.reads), ("OSError: HTTP 503", 3))
        self.assertEqual((c.lookup_off, c.shape_unread), (None, True))               # not off for good
        self.assertTrue(said[0].startswith("WARNING: Monid's run list could not be read (OSError: HTTP 503). It is read "
                                           "again at the first lookup"))
        self.assertEqual(c.logged[-1]["event"], "run list not read: checked again at the first lookup")
        reply = c.call(PAID, {"body": {}})                   # the first lookup reads the shape again: fine now
        self.assertEqual((reply.output, fake.reads, len(fake.looked_up), c.shape_unread), ({"x": 3}, 4, 1, False))

        still, folder = Down([("/paid", "", {"x": 3})]), tempfile.mkdtemp()
        self.no_run_id(folder)
        still.fails = 10 ** 6                                # Monid's list stays down
        c = client(still, folder=folder, sleep=slept.append)
        c.check_run_list()
        self.assertEqual(c.call(PAID, {"body": {}}).output, {"x": 3})         # put back: sent again once
        self.assertEqual((len(still.sent), still.looked_up, c.shape_unread), (1, [], True))   # no lookup, one re-send
        self.assertTrue(any("still cannot be read" in e.get("why", "") for e in c.logged))

        wrong, folder = Down([("/paid", "", {"x": 3})]), tempfile.mkdtemp()
        self.no_run_id(folder)
        wrong.fails = 3
        wrong.shape_later = 'no "items" list'
        wrong.run_list_shape = lambda: wrong.shape_later if wrong.__dict__.setdefault("n", 0) >= 3 else self.down(wrong)
        c = client(wrong, folder=folder, sleep=slept.append)
        c.check_run_list()
        c.call(PAID, {"body": {}})                           # read at the first lookup: a wrong shape, so off
        self.assertEqual((c.lookup_off, len(wrong.sent)), ('no "items" list', 1))     # and sent again once

    def down(self, fake):
        fake.n += 1
        raise OSError("HTTP 503")

    def test_the_lookup_is_given_the_moment_the_call_went_out(self):
        folder = tempfile.mkdtemp()
        Store(folder).mark_sent(call_key(PAID, {"body": {}}), sent_at=1234.5)
        fake = FakeMonid([("/paid", "", {"x": 3})])
        client(fake, folder=folder, bell=10 ** 6, now=lambda: 2000).call(PAID, {"body": {}})
        self.assertEqual(fake.since, 1234.5)

    def test_a_marker_that_does_not_say_when_the_call_went_out_is_sent_again_once(self):
        folder, key = tempfile.mkdtemp(), call_key(PAID, {"body": {}})
        with open(os.path.join(folder, key + ".sent"), "w") as f:                # a marker of before the moment was noted
            json.dump({"runId": None}, f)
        self.assertIsNone(Store(folder).sent_at(key))        # the file's own time is not taken for it
        fake = FakeMonid([("/paid", "", {"x": 3})])
        del SLEPT[:]
        c = client(fake, folder=folder, bell=10 ** 6)
        self.assertEqual(c.call(PAID, {"body": {}}).output, {"x": 3})     # put back (user, 9 Dec)
        self.assertEqual((len(fake.sent), fake.looked_up, c.resent, SLEPT), (1, [], 1, []))
        self.assertEqual(c.logged[0], {"event": "run list lookup failed: sent again once", "tool": "apify:/paid",
                                       "why": "LookupError: the marker does not say when the call went out"})

    def test_the_once_only_mark_is_written_to_the_marker_before_the_re_send(self):
        key = call_key(PAID, {"body": {}})
        for record in (None, {"status": "FAILED", "cost": {"value": 0}}):        # no such run; a no-charge record
            folder, at_send = tempfile.mkdtemp(), []
            Store(folder).mark_sent(key, "run-7" if record else None, sent_at=0)

            class Dies(FakeMonid):                           # the process dies in the re-send
                def send(self, provider, endpoint, tool_input, on_run=lambda run_id: None):
                    raise KeyboardInterrupt()
            fake = Dies(records={"run-7": dict(record, runId="run-7")} if record else None)
            c = client(fake, folder=folder, bell=10 ** 6)
            real_mark = c.store.mark_sent
            c.store.mark_sent = lambda *a, **k: at_send.append(Store(folder).resent_before(key)) or real_mark(*a, **k)
            with self.assertRaises(KeyboardInterrupt):
                c.call(PAID, {"body": {}})
            self.assertEqual(at_send, [False, True])         # written by the mark itself, then the send's own marker
            later = client(FakeMonid([("/paid", "", {"x": 3})]), folder=folder, bell=10 ** 6)
            self.assertTrue(later.store.resent_before(key))  # the next life knows: no second re-send
            with self.assertRaises(NoCall):
                later.call(PAID, {"body": {}})
            self.assertEqual(later.monid.sent, [])

    def test_a_failed_lookup_of_the_real_run_list_means_the_call_is_sent_again_once(self):
        folder = tempfile.mkdtemp()
        Store(folder).mark_sent(call_key(PAID, {"body": {}}), sent_at=self.T0)
        real, asked = self.listing([[self.a_run("r9", 9)], [self.a_run("r8", 8)]], {}, fail=["/v1/runs?limit=100&cursor=c1"])
        c = client(real, folder=folder, bell=self.T0 + 1000, now=lambda: self.T0 + 30)
        try:
            c.call(PAID, {"body": {}})
        except NoCall:
            pass
        self.assertEqual([m for m, _ in asked][:3], ["GET", "GET", "POST"])     # the lookup, then one re-send
        self.assertEqual([m for m, _ in asked].count("POST"), 1)
        self.assertEqual(c.logged[0]["event"], "run list lookup failed: sent again once")

    # ---- never more than one re-send per call ----------------------------------------------

    def test_an_old_failed_run_with_the_same_input_does_not_lift_the_one_re_send(self):
        """The guardian's probe: a 504 on every send, and an earlier run of the same call that
        failed with no charge in Monid's list. One re-send, never a loop to the bell."""
        clock, posts = Clock(), []
        clock.now = self.T0
        old = self.a_run("r1", -3600, "FAILED")

        def request(method, path, payload=None):
            if method == "POST":
                posts.append(clock.now)
                raise Unanswered("HTTP 504 with no Monid error code")
            if path.startswith("/v1/runs?"):
                return {"items": [old]}
            return {"runId": "r1", "status": "FAILED", "input": {"body": {}}, "cost": {"value": 0}}
        c = client(Monid(request, sleep=clock.sleep), bell=self.T0 + 3600, now=lambda: clock.now, sleep=clock.sleep)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertIn("sent again once already", str(why.exception))
        self.assertEqual((len(posts), c.resent, c.budget.held), (2, 1, 0))
        self.assertLess(clock.now, self.T0 + 120)            # and it ends at once, not at the bell

    def test_a_re_send_after_a_no_charge_record_counts_toward_the_same_once_only_mark(self):
        not_charged = {"status": "FAILED", "output": None, "cost": {"value": 0}}
        fake = self.LostReplies(10 ** 9, not_charged)
        c = client(fake, bell=10 ** 6)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertIn("sent again once already", str(why.exception))
        self.assertEqual((len(fake.sent), c.resent, c.budget.held), (2, 1, 0))
        key = call_key(PAID, {"body": {}})
        self.assertTrue(c.store.resent_before(key))          # kept with the marker: the next run knows
        later = client(self.LostReplies(10 ** 9, not_charged), folder=c.store.folder, bell=10 ** 6)
        with self.assertRaises(NoCall):
            later.call(PAID, {"body": {}})
        self.assertEqual((later.monid.sent, later.resent), ([], 0))

    def test_a_re_send_the_run_list_allowed_is_not_followed_by_a_no_charge_re_send(self):
        folder, tries = tempfile.mkdtemp(), []
        self.no_run_id(folder)

        class ThenFails(FakeMonid):                          # the one re-send gets a run id and a failed record
            def send(self, provider, endpoint, tool_input, on_run=lambda run_id: None):
                tries.append(endpoint)
                on_run("r2")
                raise OSError("connection lost")

            def record(self, run_id):
                return {"runId": run_id, "status": "FAILED", "cost": {"value": 0}}
        c = client(ThenFails(), folder=folder, bell=10 ** 6)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertIn("sent again once already", str(why.exception))
        self.assertEqual((len(tries), c.resent), (1, 1))

    def test_the_lookup_waits_until_30_seconds_after_the_call_went_out(self):
        self.assertEqual(monid_module.LOOKUP_WAIT, 30)
        for sent_at, now, waited in ((100, 100, [30]), (100, 112, [18]), (100, 130, []), (100, 9000, [])):
            folder, slept = tempfile.mkdtemp(), []
            Store(folder).mark_sent(call_key(PAID, {"body": {}}), sent_at=sent_at)
            fake = FakeMonid(runs=[("/paid", "", "run-9")], records={"run-9": {
                "runId": "run-9", "status": "COMPLETED", "output": {"x": 9}, "cost": {"value": 0.5}}})
            order = []
            fake.find_run = lambda *a, slept=slept, order=order: order.append(list(slept)) or "run-9"
            c = client(fake, folder=folder, now=lambda now=now: now, bell=10 ** 6, sleep=slept.append)
            self.assertEqual(c.call(PAID, {"body": {}}).output, {"x": 9})
            self.assertEqual((slept, order), (waited, [waited]), (sent_at, now))     # the pause is before the lookup

    def test_a_send_with_no_answer_notes_when_it_went_out_and_is_looked_up_30_seconds_later(self):
        clock = Clock()
        fake = FakeMonid([("/paid", "", {"x": 1})], unanswered=["/paid"], list_fails=True)
        c = client(fake, bell=10 ** 6, now=lambda: clock.now, sleep=clock.sleep)
        with self.assertRaises(NoCall):                      # sent again once, unanswered again: given up
            c.call(PAID, {"body": {}})
        self.assertEqual((clock.slept[0], len(fake.sent)), (30, 2))

    def test_no_such_run_in_the_list_after_the_bell_is_not_sent_again(self):
        folder = tempfile.mkdtemp()
        self.no_run_id(folder)
        fake = FakeMonid([("/paid", "", {"x": 3})])
        c = client(fake, folder=folder, bell=10, now=lambda: 11)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertIn("after the bell", str(why.exception))
        self.assertEqual((fake.sent, c.resent, len(fake.looked_up)), ([], 0, 1))

    def test_a_request_with_no_answer_of_monids_own_is_sent_with_no_run_id_never_not_run(self):
        fake = FakeMonid([("/paid", "", {"x": 1})], unanswered=["/paid"], list_fails=True)
        c = client(fake)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertNotIsInstance(why.exception, Refused)
        key = call_key(PAID, {"body": {}})
        self.assertTrue(c.store.sent_before(key))        # the marker stays: it may have been accepted
        self.assertEqual((len(fake.sent), len(fake.looked_up), c.budget.held), (2, 2, 0))   # sent again once

    def test_held_money_is_released_whatever_error_ends_the_call(self):
        for broken in ("mark_sent", "save"):
            c = client(FakeMonid(charges={"/paid": 1.0}), budget=2)
            setattr(c.store, broken, mock.Mock(side_effect=OSError("disk full")))
            with self.assertRaises(OSError):
                c.call(PAID, {"body": {}})
            self.assertEqual(c.budget.held, 0, broken)
            setattr(c.store, broken, getattr(Store, broken).__get__(c.store))
            self.assertTrue(c.call(PAID, {"body": {"q": 2}}).sent)       # other calls are not frozen

    def test_a_call_with_no_reply_and_no_run_id_is_sent_again_once_then_given_up(self):
        tries = []

        def send(provider, endpoint, tool_input):
            tries.append(1)
            raise OSError("connection lost")
        c = client(send)
        with self.assertRaises(NoCall):
            c.call(PAID, {"body": {}})
        self.assertEqual((len(tries), c.resent, c.budget.held), (2, 1, 0))

    class LostReplies(FakeMonid):
        """Every send gets its run id and then loses its reply, `lost` times."""

        def __init__(self, lost, record, **more):
            super().__init__(**more)
            self.lost, self.record_given = lost, record

        def send(self, provider, endpoint, tool_input, on_run=lambda run_id: None):
            if len(self.sent) < self.lost:
                self.sent.append((endpoint, tool_input))
                on_run("r%d" % len(self.sent))
                raise OSError("connection lost")
            return super().send(provider, endpoint, tool_input, on_run)

        def record(self, run_id):
            self.asked_records.append(run_id)
            return dict(self.record_given, runId=run_id)

    def test_a_call_with_no_reply_is_sent_again_only_when_its_record_shows_no_charge(self):
        not_charged = {"status": "FAILED", "output": None, "cost": {"value": 0}}
        fake = self.LostReplies(1, not_charged, routes=[("/paid", "", {"x": 4})], charges={"/paid": 1.0})
        del SLEPT[:]
        c = client(fake)
        reply = c.call(PAID, {"body": {}})
        self.assertEqual((reply.output, len(fake.sent), c.resent, c.budget.spent, c.budget.held),
                         ({"x": 4}, 2, 1, 1.0, 0))
        self.assertEqual((fake.asked_records, SLEPT), (["r1"], [2]))      # a pause before it is sent again
        charged = {"status": "FAILED", "output": None, "cost": {"value": 0.5}}
        fake = self.LostReplies(1, charged, routes=[("/paid", "", {"x": 4})])
        c = client(fake)
        with self.assertRaises(NoCall):
            c.call(PAID, {"body": {}})
        self.assertEqual((len(fake.sent), c.resent, c.budget.held), (1, 0, 0))
        self.assertEqual(c.budget.spent, 0.5)            # the charge Monid's record shows is counted

    def test_a_no_charge_re_send_is_not_made_after_the_bell(self):
        folder = tempfile.mkdtemp()
        self.out_with_no_reply(folder)
        fake = FakeMonid(records={"run-7": {"runId": "run-7", "status": "FAILED", "cost": {"value": 0}}})
        c = client(fake, folder=folder, bell=10, now=lambda: 11)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertIn("bell", str(why.exception))
        self.assertEqual((fake.sent, c.resent), ([], 0))

    def test_while_monid_gives_no_record_the_engine_keeps_asking_monid_with_a_pause_and_no_question(self):
        folder = tempfile.mkdtemp()
        self.out_with_no_reply(folder)

        class Slow(FakeMonid):
            def record(self, run_id):
                self.asked_records.append(run_id)
                if len(self.asked_records) < 4:
                    raise TimeoutError()
                return {"runId": run_id, "status": "COMPLETED", "output": {"x": 6}, "cost": {"value": 1.0}}
        fake = Slow()
        del SLEPT[:]
        c = client(fake, folder=folder)
        self.assertEqual(c.call(PAID, {"body": {}}).output, {"x": 6})
        self.assertEqual(SLEPT, [2, 2, 2])               # a pause before each new ask, never a tight loop
        self.assertEqual((len(fake.asked_records), fake.sent), (4, []))
        self.assertEqual([e["event"] for e in c.logged], ["Monid has not given the final record yet"])   # once

    def test_asking_monid_for_the_record_stops_at_the_bell_and_the_call_is_not_made(self):
        folder = tempfile.mkdtemp()
        self.out_with_no_reply(folder)
        fake, clock = FakeMonid([("/paid", "", {"x": 7})]), Clock()      # asking for run-7 fails every time
        c = client(fake, folder=folder, bell=10, now=lambda: clock.now, sleep=clock.sleep)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertIn("no record of run run-7 before the bell", str(why.exception))
        self.assertEqual((len(fake.asked_records), clock.slept, fake.sent, c.resent), (6, [2] * 5, [], 0))
        self.assertEqual(c.logged[-1]["event"], "no record before the bell")

    def test_a_reply_that_is_not_completed_is_not_saved_as_a_reusable_reply(self):
        failed = lambda provider, endpoint, tool_input: {"runId": "r1", "status": "FAILED", "output": None,
                                                         "cost": {"value": 0.25}}
        c = client(failed)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertIn("FAILED: not saved", str(why.exception))
        self.assertFalse(os.path.exists(c.store.path(call_key(PAID, {"body": {}}))))
        self.assertEqual((c.store.count(), c.budget.spent, c.budget.held), (0, 0.25, 0))

    def test_a_rate_limited_call_was_not_run_and_is_not_charged(self):
        fake = FakeMonid(rate_limited=[("/paid", "a")], charges={"/paid": 1.0})
        c = client(fake)
        with self.assertRaises(RateLimited):
            c.call(PAID, {"body": {"q": "a"}})
        self.assertEqual((c.budget.spent, c.budget.held), (0, 0))
        self.assertIsNone(c.store.open_run(call_key(PAID, {"body": {"q": "a"}})))


class BudgetRule(unittest.TestCase):
    def test_real_charge_is_read_from_the_reply(self):
        self.assertEqual(charge_of({"billing": {"reportedCost": {"value": 40000, "unit": "MICRO_DOLLAR"}}}), 0.04)
        self.assertEqual(charge_of({"cost": {"value": 0.04, "currency": "USD"}}), 0.04)
        self.assertEqual(charge_of({"cost": {"value": 0, "currency": "USD"}}), 0)
        self.assertIsNone(charge_of({}))

    def test_a_reply_that_states_no_charge_is_not_a_known_0(self):
        logged = []
        c = client(lambda provider, endpoint, tool_input: {"status": "COMPLETED", "output": 1})
        c.log = lambda event, **facts: logged.append(event)
        c.call(PAID, {"body": {}})
        self.assertEqual((c.budget.spent, c.budget.reserve_for(PAID)), (0, 1.0))
        self.assertEqual(logged, ["reply states no charge"])

    def test_money_held_for_calls_still_out_never_refuses_a_call(self):
        def slow(provider, endpoint, tool_input):
            time.sleep(0.02)
            return {"status": "COMPLETED", "output": 1, "cost": {"value": 0.1}}
        c = client(slow, budget=2)                       # the listed price holds $1 a call
        made = []

        def one(i):
            made.append(c.call(PAID, {"body": {"q": i}}).sent)
        threads = [threading.Thread(target=one, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(made, [True] * 8)
        self.assertAlmostEqual(c.budget.spent, 0.8)
        self.assertAlmostEqual(c.budget.held, 0)

    def test_the_budget_is_the_cap(self):
        fake = FakeMonid(charges={"/paid": 1.0})
        c = client(fake, budget=3)
        for i in range(3):
            c.call(PAID, {"body": {"q": i}})
        with self.assertRaises(NoCall):
            c.call(PAID, {"body": {"q": 99}})
        self.assertEqual((len(fake.sent), c.budget.spent), (3, 3.0))

    def test_going_over_is_fine_when_the_overspend_is_5_or_less(self):
        five = Tool("apify", "/five", 5.0)
        fake = FakeMonid(charges={"/five": 5.0})
        c = client(fake, budget=3)
        c.call(five, {"body": {}})                       # $0 used, ends $2 over: fine
        self.assertEqual(c.budget.spent, 5.0)

    def test_a_call_that_would_overspend_by_more_than_5_is_not_made(self):
        nine = Tool("apify", "/nine", 9.0)
        fake = FakeMonid(charges={"/nine": 9.0})
        c = client(fake, budget=3)
        with self.assertRaises(NoCall):
            c.call(nine, {"body": {}})
        self.assertEqual(fake.sent, [])

    def test_a_tool_whose_real_charges_are_0_reserves_0(self):
        fake = FakeMonid(charges={"/paid": 1.0})         # /free really charges $0
        c = client(fake, budget=1)
        self.assertEqual(c.budget.reserve_for(FREE), 0.5)   # its listed price before any charge
        c.call(FREE, {"body": {"q": 0}})
        self.assertEqual(c.budget.reserve_for(FREE), 0)
        c.call(PAID, {"body": {}})                       # the cap is now reached
        c.call(FREE, {"body": {"q": 1}})                 # a $0 tool is no spend: still called
        with self.assertRaises(NoCall):
            c.call(PAID, {"body": {"q": 2}})
        self.assertEqual(c.budget.spent, 1.0)

    def test_a_tool_reserves_its_highest_real_charge(self):
        fake = FakeMonid(charges={"/paid": 4.0})
        c = client(fake, budget=100)
        c.call(PAID, {"body": {}})
        self.assertEqual(c.budget.reserve_for(PAID), 4.0)

    def test_held_money_is_released_when_the_reply_arrives(self):
        held = []
        c = client(None)

        def slow(provider, endpoint, tool_input):
            held.append(c.budget.held)
            return {"status": "COMPLETED", "output": None}
        c.monid = Sends(slow)
        c.call(PAID, {"body": {}})
        self.assertEqual((held, c.budget.held), ([1.0], 0))


class OldSavedReplies(unittest.TestCase):
    """The 8 Dec runs' ledger.jsonl plus replies/, read only."""

    def setUp(self):
        self.old = tempfile.mkdtemp()
        os.mkdir(os.path.join(self.old, "replies"))
        events = [
            {"ev": "asked", "key": "k1", "tool": "apify:/paid", "input": {"body": {"q": "a"}}},
            {"ev": "posted", "key": "k1", "run_id": "old-1"},
            {"ev": "answered", "key": "k1", "run_id": "old-1", "reply": "replies/k1.old-1.json", "status": "COMPLETED"},
            {"ev": "asked", "key": "k4", "tool": "apify:/paid", "input": {"body": {"q": "d"}}},
            {"ev": "posted", "key": "k4", "run_id": "old-4"},
            {"ev": "answered", "key": "k4", "run_id": "old-4", "reply": "replies/k4.old-4.json", "status": "REFUSED"},
            {"ev": "asked", "key": "k2", "tool": "apify:/paid", "input": {"body": {"q": "b"}}},
            {"ev": "posted", "key": "k2", "run_id": "old-2"},
            {"ev": "asked", "key": "k3", "tool": "apify:/paid", "input": {"body": {"q": "c"}}},
            {"ev": "unmade", "key": "k3"}]
        with open(os.path.join(self.old, "ledger.jsonl"), "w") as f:
            f.write("".join(json.dumps(e) + "\n" for e in events) + "not json\n")
        with open(os.path.join(self.old, "replies", "k1.old-1.json"), "w") as f:
            json.dump({"runId": "old-1", "status": "COMPLETED", "output": {"old": 1}}, f)
        self.before = self.snapshot()

    def snapshot(self):
        with open(os.path.join(self.old, "ledger.jsonl")) as f:
            return sorted(os.listdir(self.old)), f.read()

    def test_an_8_dec_reply_with_the_same_tool_and_input_is_reused_and_not_paid_again(self):
        fake = FakeMonid(charges={"/paid": 1.0})
        c = client(fake, old=OldCalls(self.old))
        reply = c.call(PAID, {"body": {"q": "a"}})
        self.assertEqual((reply.output, reply.sent, fake.sent, c.budget.spent), ({"old": 1}, False, [], 0))
        self.assertEqual(c.store.text(reply.key), '{"old": 1}')

    def test_an_8_dec_call_with_no_saved_reply_is_asked_for_by_its_run(self):
        fake = FakeMonid(records={"old-2": {"runId": "old-2", "status": "COMPLETED", "output": {"old": 2},
                                            "cost": {"value": 0.04}}})
        reply = client(fake, old=OldCalls(self.old)).call(PAID, {"body": {"q": "b"}})
        self.assertEqual((reply.output, fake.asked_records, fake.sent), ({"old": 2}, ["old-2"], []))

    def test_an_8_dec_reply_that_is_not_completed_is_not_reused_monid_is_asked(self):
        charged = {"old-4": {"runId": "old-4", "status": "REFUSED", "output": None, "cost": {"value": 0.04}}}
        fake = FakeMonid([("/paid", "d", {"new": 4})], records=charged)
        with self.assertRaises(NoCall):                  # Monid charged for it: not sent again
            client(fake, old=OldCalls(self.old)).call(PAID, {"body": {"q": "d"}})
        self.assertEqual((fake.sent, fake.asked_records), ([], ["old-4"]))
        fake = FakeMonid([("/paid", "d", {"new": 4})],   # Monid's record shows no charge: sent again
                         records={"old-4": {"runId": "old-4", "status": "REFUSED", "output": None, "cost": {"value": 0}}})
        reply = client(fake, old=OldCalls(self.old)).call(PAID, {"body": {"q": "d"}})
        self.assertEqual((reply.output, reply.sent, fake.asked_records), ({"new": 4}, True, ["old-4"]))

    def test_a_call_the_8_dec_runs_never_sent_is_sent(self):
        fake = FakeMonid([("/paid", "c", {"new": 3})])
        reply = client(fake, old=OldCalls(self.old)).call(PAID, {"body": {"q": "c"}})
        self.assertEqual((reply.output, reply.sent, fake.asked_records), ({"new": 3}, True, []))

    def test_the_8_dec_folder_is_only_read(self):
        not_run = {"status": "FAILED", "output": None}
        c = client(FakeMonid(records={"old-2": not_run, "old-4": not_run}), old=OldCalls(self.old))
        for q in "abcd":
            try:
                c.call(PAID, {"body": {"q": q}})
            except NoCall:
                pass
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(os.listdir(os.path.join(self.old, "replies")), ["k1.old-1.json"])

    def test_no_8_dec_folder_is_no_saved_replies(self):
        self.assertEqual(OldCalls(os.path.join(self.old, "none")).reply_file, {})


class MonidOverHttps(unittest.TestCase):
    def requests(self, *replies):
        sent, left = [], list(replies)

        def request(method, path, payload=None):
            sent.append((method, path, payload))
            reply = left.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return request, sent

    def send(self, request, on_run=lambda run_id: None):
        return Monid(request, sleep=lambda s: None).send("apify", "/paid", {"body": {"q": 1}}, on_run)

    def test_one_post_to_v1_run_with_provider_endpoint_and_input(self):
        request, sent = self.requests({"runId": "r1", "status": "COMPLETED", "output": 7})
        runs = []
        self.assertEqual(self.send(request, runs.append)["output"], 7)
        self.assertEqual(sent, [("POST", "/v1/run", {"provider": "apify", "endpoint": "/paid",
                                                     "input": {"body": {"q": 1}}})])
        self.assertEqual(runs, ["r1"])

    def test_a_run_that_is_not_final_is_polled_until_it_is(self):
        request, sent = self.requests({"runId": "r1", "status": "SOMETHING_NEW"}, {"runId": "r1"},
                                      {"runId": "r1", "status": "FAILED", "output": None})
        self.assertEqual(self.send(request)["status"], "FAILED")
        self.assertEqual([m for m, _, _ in sent], ["POST", "GET", "GET"])
        self.assertEqual(sent[1][1], "/v1/runs/r1")

    def test_an_error_while_polling_keeps_polling(self):
        request, sent = self.requests({"runId": "r1", "status": "RUNNING"}, RateLimited("rate limited"),
                                      Refused("refused: HTTP 500"), OSError(),
                                      {"runId": "r1", "status": "COMPLETED", "output": 7})
        self.assertEqual(self.send(request)["output"], 7)
        self.assertEqual(len(sent), 5)

    def test_the_wait_monid_names_is_read(self):
        from wpe3.monid import wait_named
        self.assertEqual(wait_named({"errorCode": "RATE_LIMITED", "message": "Rate limited. Retry after 39166s."}), 39166)
        self.assertIsNone(wait_named({"errorCode": "RATE_LIMITED"}))

    def test_a_refused_first_request_is_raised(self):
        request, _ = self.requests(RateLimited("rate limited"))
        with self.assertRaises(RateLimited):
            self.send(request)

    def test_a_runs_record_is_asked_for_by_its_id(self):
        request, sent = self.requests({"status": "COMPLETED", "output": 7, "cost": {"value": 0.04}})
        record = Monid(request, sleep=lambda s: None).record("r9")
        self.assertEqual((sent, record["output"]), ([("GET", "/v1/runs/r9", None)], 7))

    def test_a_run_that_does_not_finish_is_asked_for_again_and_never_sent_twice(self):
        posts = []

        def request(method, path, payload=None):
            posts.append(method)
            done = posts.count("GET") > 700
            return {"runId": "r1", "status": "COMPLETED" if done else "RUNNING", "output": 9}
        c = client(Monid(request, sleep=lambda s: None))
        reply = c.call(PAID, {"body": {}})
        self.assertEqual((reply.output, reply.sent, posts.count("POST"), c.resent), (9, True, 1, 0))
        self.assertEqual(c.logged[1], {"event": "Monid has not given the final record yet", "tool": "apify:/paid",
                                       "run": "r1", "why": "TimeoutError"})

    def test_a_call_that_is_out_is_polled_for_120_seconds_after_the_bell_then_no_more(self):
        self.assertEqual(monid_module.BELL_GRACE, 120)
        clock, calls = Clock(), []

        def request(method, path, payload=None):
            calls.append((method, clock.now))
            return {"runId": "r1", "status": "RUNNING"}
        real = Monid(request, sleep=clock.sleep)
        c = client(real, bell=10, now=lambda: clock.now, sleep=clock.sleep)
        with self.assertRaises(NoCall) as why:
            c.call(PAID, {"body": {}})
        self.assertIn("before the bell", str(why.exception))
        self.assertEqual([m for m, _ in calls].count("POST"), 1)
        polled = [at for m, at in calls if m == "GET"]
        self.assertGreaterEqual(max(polled), 10 + 120 - 2)   # still asked through the grace after the bell
        self.assertLessEqual(max(polled), 10 + 120 + 2)      # and not after it (but for the one ask of the record)
        self.assertEqual(c.budget.held, 0)

    def test_a_reply_that_comes_in_the_grace_after_the_bell_is_saved_and_its_charge_counted(self):
        clock = Clock()

        def request(method, path, payload=None):
            done = clock.now >= 100                          # 90 s after the bell
            return {"runId": "r1", "status": "COMPLETED" if done else "RUNNING", "output": 9, "cost": {"value": 0.25}}
        c = client(Monid(request, sleep=clock.sleep), bell=10, now=lambda: clock.now, sleep=clock.sleep)
        reply = c.call(PAID, {"body": {}})
        self.assertEqual((reply.output, c.budget.spent, c.store.get(reply.key)["output"]), (9, 0.25, 9))

    def test_a_runs_record_is_asked_for_once_even_after_the_bell(self):
        request, sent = self.requests({"status": "COMPLETED", "output": 7})
        real = Monid(request, sleep=lambda s: None)
        real.past_bell = lambda: True
        self.assertEqual(real.record("r9")["output"], 7)
        self.assertEqual(len(sent), 1)

    def http_error(self, status, body):
        import io
        import urllib.error
        return urllib.error.HTTPError("https://api.monid.ai/v1/run", status, "x", {}, io.BytesIO(json.dumps(body).encode()))

    def test_which_http_errors_are_a_refusal_and_which_are_sent_with_no_run_id(self):
        def outcome(status, body):
            with mock.patch.dict(os.environ, {"MONID_API_KEY": "k"}), \
                    mock.patch("urllib.request.urlopen", side_effect=self.http_error(status, body)):
                try:
                    monid_module._request("POST", "/v1/run", {})
                except Exception as error:
                    return type(error), getattr(error, "status", None), getattr(error, "code", None)
        self.assertEqual(outcome(503, {}), (Refused, 503, None))
        self.assertEqual(outcome(500, {"errorCode": "PROVIDER_ERROR"}), (Refused, 500, "PROVIDER_ERROR"))
        self.assertEqual(outcome(422, {"errorCode": "INVALID_INPUT"}), (Refused, 422, "INVALID_INPUT"))
        self.assertEqual(outcome(404, {}), (Refused, 404, None))
        for status in (500, 502, 504):                   # the gateway's, or no code of Monid's own
            self.assertEqual(outcome(status, {})[0], Unanswered, status)
        self.assertEqual(outcome(429, {})[0], RateLimited)
        self.assertEqual(outcome(500, {"errorCode": "RATE_LIMITED"})[0], RateLimited)
        self.assertTrue(issubclass(Unanswered, OSError) and not issubclass(Unanswered, NoCall))

    def test_the_real_transport_goes_to_api_monid_ai_with_the_key_from_the_environment(self):
        import inspect
        import wpe3.monid as monid
        self.assertEqual(monid.API, "https://api.monid.ai")
        self.assertIn('os.environ["MONID_API_KEY"]', inspect.getsource(monid._request))


class Bell(unittest.TestCase):
    def test_no_new_calls_after_the_bell(self):
        fake = FakeMonid([("/paid", "a", {"x": 1})])
        clock = [0]
        c = client(fake, bell=10, now=lambda: clock[0])
        c.call(PAID, {"body": {"q": "a"}})
        clock[0] = 10
        with self.assertRaises(NoCall):
            c.call(PAID, {"body": {"q": "b"}})
        self.assertEqual(len(fake.sent), 1)
        self.assertEqual(c.call(PAID, {"body": {"q": "a"}}).output, {"x": 1})   # saved replies still read


    def test_a_call_that_waited_for_its_money_past_the_bell_is_not_sent(self):
        clock = [0]
        fake = FakeMonid()
        c = client(fake, bell=10, now=lambda: clock[0])
        hold = c.budget.hold

        def slow_hold(tool):
            held = hold(tool)
            clock[0] = 10                                # the bell rings while the call waits
            return held
        c.budget.hold = slow_hold
        with self.assertRaises(NoCall):
            c.call(PAID, {"body": {}})
        self.assertEqual((fake.sent, c.budget.held), ([], 0))


class CallTypeStop(unittest.TestCase):
    """Nobody is asked: a tool that continues by default goes on, every other tool stops."""

    def stops(self, *continues):
        logged = []
        return Stops(lambda event, **facts: logged.append(dict(facts, event=event)),
                     ["%s:%s" % (t.provider, t.endpoint) for t in continues]), logged

    def test_stops_at_20_calls_with_0_names_silently_and_logged(self):
        stops, logged = self.stops()
        for _ in range(19):
            stops.count(PAID, 0)
        self.assertTrue(stops.allow(PAID))
        stops.count(PAID, 0)
        self.assertFalse(stops.allow(PAID))
        self.assertEqual(logged, [{"event": "call type stopped", "tool": "apify:/paid",
                                   "why": "20 calls with 0 names"}])
        self.assertFalse(stops.allow(PAID))              # stays stopped, logged once
        self.assertEqual(len(logged), 1)
        self.assertTrue(stops.allow(FREE))               # only that call type stops

    def test_repeats_are_checked_only_after_20_calls(self):
        stops, _ = self.stops()
        for _ in range(19):
            stops.count(PAID, 8, 8)
        self.assertTrue(stops.allow(PAID))
        stops.count(PAID, 8, 8)
        self.assertFalse(stops.allow(PAID))

    def test_stops_only_at_more_than_20_percent_repeats(self):
        exactly, _ = self.stops()
        over, _ = self.stops()
        for _ in range(20):
            exactly.count(PAID, 5, 1)                    # 20%
            over.count(PAID, 100, 21)                    # 21%
        self.assertTrue(exactly.allow(PAID))
        self.assertFalse(over.allow(PAID))

    def test_a_tool_that_continues_by_default_has_its_count_reset_to_0_and_goes_on(self):
        stops, logged = self.stops(PAID)
        for _ in range(20):
            stops.count(PAID, 0)
        self.assertTrue(stops.allow(PAID))
        self.assertEqual(stops.counts["apify:/paid"], [0, 0, 0])
        self.assertEqual(logged, [{"event": "call type stop approved by default", "tool": "apify:/paid",
                                   "why": "20 calls with 0 names"}])
        for _ in range(19):
            stops.count(PAID, 0)
        self.assertTrue(stops.allow(PAID))
        self.assertEqual(len(logged), 1)
        stops.count(PAID, 0)
        self.assertTrue(stops.allow(PAID))               # tripped and approved by default a second time
        self.assertEqual(len(logged), 2)
        for _ in range(20):
            stops.count(FREE, 0)
        self.assertFalse(stops.allow(FREE))              # not one of the tools that continue

    def test_only_the_six_named_tools_continue_by_default(self):
        from wpe3 import engine
        self.assertEqual(engine.CONTINUE_BY_DEFAULT, {
            "litescrape:/web/fetch", "anyapi:/linkedin.search_leads", "anyapi:/google.ai_overview_preview",
            "litescrape:/duckduckgo/search", "anyapi:/linkedin.profile", "dataforseo:/onpage/content-parsing",
            "mrscraper:/serp/google"})

    def test_stops_has_a_log_and_asks_nobody(self):
        stops = Stops()                                  # no log given: still nothing to call that is missing
        for _ in range(20):
            stops.count(PAID, 0)
        self.assertFalse(stops.allow(PAID))
        self.assertFalse(hasattr(stops, "ask"))

    def test_a_stopped_call_type_sends_no_calls(self):
        fake = FakeMonid()
        c = client(fake)
        for _ in range(20):
            c.stops.count(PAID, 0)
        with self.assertRaises(NoCall):
            c.call(PAID, {"body": {}})
        self.assertEqual(fake.sent, [])

    def test_a_tool_that_continues_by_default_still_sends_its_calls(self):
        fake = FakeMonid()
        c = client(fake, continues=["apify:/paid"])
        for _ in range(20):
            c.stops.count(PAID, 0)
        self.assertTrue(c.call(PAID, {"body": {}}).sent)
        self.assertEqual(len(fake.sent), 1)


if __name__ == "__main__":
    unittest.main()
