"""The only code that calls Monid (https://api.monid.ai), with the run rules around every call:
saved replies, budget, bell and the call-type stop."""
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from datetime import datetime


API = "https://api.monid.ai"
# Monid's run list, for a call that went out and got no run id. Path, paging and field names
# are the ones of an earlier client run's saved requests and replies (user, 9 Dec):
# GET /v1/runs?limit=100[&cursor=<cursor>] answers {"items": [...], "cursor": <the next page's
# cursor, absent on the last page>}; an item has "runId", "provider", "endpoint", "status" and
# "createdAt" and no "input"; a run's input is in its own record, GET /v1/runs/<runId>.
RUN_LIST_PATH = "/v1/runs"
RUN_LIST_PAGE = 100
RUN_LIST_PAGES = 1000    # more pages than this: the lookup fails, so the call is not sent again
PAGE_CACHE = 60          # seconds a page of the run list that was read is used again
SLACK = 120              # seconds this machine's clock may be ahead of Monid's: the window opens that much earlier
LOOKUP_TIMEOUT = 30      # seconds one read of the run list, or of a run's record in a lookup, may take
SHAPE_TRIES = 3          # the read that checks the run list's shape is tried up to 3 times
LOOKUP_WAIT = 30         # seconds between a send with no run id and its lookup in the run list
BELL_GRACE = 120         # seconds after the bell that calls already out are still polled
OVERSPEND_OK = 5.0       # going over the budget is fine if the overspend is $5 or less
STOP_AFTER = 20          # a call type is checked for its stop only after 20 calls
REPEATS_OVER = 0.20      # more than 20% repeats stops the call type
FINAL = {"COMPLETED", "FAILED", "ERROR", "CANCELLED", "TIMED_OUT", "BLOCKED", "REFUSED"}
RECORD_WAIT = 600        # seconds a run's record is asked for before the call counts as not made
FATAL_AFTER = 25         # calls refused in a row for the key or the balance (401/402/403, BLOCKED): the run stops
NO_CHARGE_RETRY = {"FAILED", "ERROR", "CANCELLED", "TIMED_OUT", "REFUSED"}   # sent again once when free
POLL_SECONDS = 2
POLL_TIMES = 300         # then the client says so and goes on asking Monid: never sent twice

Tool = namedtuple("Tool", "provider endpoint price")
Reply = namedtuple("Reply", "key output sent")     # sent: this run sent the call to Monid


class NoCall(Exception):
    """The call was not made, or gave no reply; the message says why."""


class Fatal(BaseException):
    """Monid refuses every call: a dead key or an empty balance. It ends the whole run (not one
    investor), loudly; a restart cannot change it until the key or the balance is fixed."""


class RateLimited(NoCall):
    """Monid refused the call for a rate limit; `wait` is the seconds Monid names, if any."""

    def __init__(self, message, wait=None):
        super().__init__(message)
        self.wait = wait


def tool_id(tool):
    return tool.provider + ":" + tool.endpoint


# ---- the real transport ------------------------------------------------------------------

class Unanswered(OSError):
    """The request went out and no answer of Monid's own came back (a 502 or 504 of the
    gateway, a 5xx with no Monid error code): the call may have been accepted. It is treated
    as sent with no run id, never as not run."""


class Monid:
    """Monid over HTTPS. The key comes from MONID_API_KEY and is never printed."""

    def __init__(self, request=None, sleep=time.sleep):
        self.request, self.sleep = request or _request, sleep
        # a read for a lookup: the same request, with the short timeout when it is the real one
        self.get = ((lambda path: request("GET", path)) if request else
                    (lambda path: _request("GET", path, timeout=LOOKUP_TIMEOUT)))
        self.past_bell = lambda: False        # the client sets it: polling stops after the bell
        self.bell_rung = lambda: False        # the client sets it: no next page after the bell
        self.now = time.time                  # the client sets it: the run's clock
        self.inputs = {}                      # run id -> the input in its record (never changes)
        self.pages = {}                       # path -> (when it was read, the page)
        self.lookup = threading.Lock()        # one run-list lookup at a time

    def send(self, provider, endpoint, tool_input, on_run=lambda run_id: None):
        """Send one call and return its final reply. `on_run` gets the run's id as soon as
        Monid accepts the call. Only a refusal of this first request means it did not run."""
        reply = self.request("POST", "/v1/run",
                             {"provider": provider, "endpoint": endpoint, "input": tool_input})
        if reply.get("runId"):
            on_run(reply["runId"])
        return self._final(reply)

    def record(self, run_id):
        """Ask Monid for a run's record (its final reply, with what it charged)."""
        return self._final({"runId": run_id})

    def page(self, cursor=None, since=None):
        """One page of the run list. A page read less than PAGE_CACHE seconds ago is used
        again, but only when it was read LOOKUP_WAIT seconds or more after `since`: an older
        read could lack the run that is looked for."""
        path = "%s?limit=%d" % (RUN_LIST_PATH, RUN_LIST_PAGE)
        if cursor:                            # encoded once, whether Monid gave it encoded or not
            path += "&cursor=" + urllib.parse.quote(urllib.parse.unquote(cursor), safe="")
        read_at, page = self.pages.get(path, (None, None))
        fresh = read_at is not None and 0 <= self.now() - read_at < PAGE_CACHE
        if not fresh or (since is not None and read_at < since + LOOKUP_WAIT):
            page = self.get(path)
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                raise LookupError("a page of Monid's run list has no \"items\" list")
            self.pages = {k: v for k, v in self.pages.items() if 0 <= self.now() - v[0] < PAGE_CACHE}
            self.pages[path] = (self.now(), page)
        return page

    def run_list_shape(self):
        """One free read of the run list: what is not as the lookup expects, or None."""
        page = self.get("%s?limit=%d" % (RUN_LIST_PATH, RUN_LIST_PAGE))
        if not isinstance(page, dict) or not isinstance(page.get("items"), list):
            return "no \"items\" list"
        if "cursor" in page and page["cursor"] is not None and not isinstance(page["cursor"], str):
            return "\"cursor\" is not text"
        for run in page["items"]:
            if not isinstance(run, dict):
                return "an item is not a run"
            for field in ("runId", "provider", "endpoint", "createdAt"):
                if not isinstance(run.get(field), str) or not run[field]:
                    return "an item has no \"%s\"" % field
            if created_at(run) is None:
                return "\"createdAt\" %r is not a time" % run["createdAt"]
        return None

    def find_run(self, provider, endpoint, tool_input, since=None):
        """Look a call up in Monid's run list: the id of a run with the same provider and
        endpoint, created at or after `since` (when the call went out) less SLACK seconds,
        for a clock of this machine that is ahead of Monid's, whose record has the same input
        (a COMPLETED one first, then the newest); None when there is none. None is said only
        after every page back to that moment was read and every such run's record was
        compared, all with no error; anything else raises: a page or a record that cannot be
        read or is not in the known form, or the bell between two pages or two records. One
        lookup runs at a time.

        The list is in the order of the run ids, newest first, and a run's "createdAt" is
        never before its id was made (an earlier client run's saved pages). So once the last run
        of a page was created before `since`, no later page holds a run made after it, and
        the paging stops there; only while the ids read so far really are in that order."""
        with self.lookup:
            opens = None if since is None else since - SLACK
            runs, cursor, seen, ordered, last_id = [], None, set(), True, None
            while True:
                page = self.page(cursor, since)
                for run in page["items"]:
                    if not isinstance(run, dict) or not isinstance(run.get("runId"), str) or not run["runId"]:
                        raise LookupError("an item of Monid's run list has no \"runId\"")
                    ordered = ordered and (last_id is None or run["runId"] < last_id)
                    last_id = run["runId"]
                    if run.get("provider") != provider or run.get("endpoint") != endpoint:
                        continue
                    if created_at(run) is None:
                        raise LookupError("run %s of Monid's run list states no \"createdAt\"" % run["runId"])
                    if opens is None or created_at(run) >= opens:
                        runs.append(run)
                cursor = page.get("cursor")
                if not cursor:
                    break                     # the last page
                oldest = created_at(page["items"][-1]) if page["items"] else None
                if opens is not None and ordered and oldest is not None and oldest < opens:
                    break                     # every later page is older than the call
                if not isinstance(cursor, str) or cursor in seen or len(seen) >= RUN_LIST_PAGES:
                    raise LookupError("Monid's run list does not end")
                seen.add(cursor)
                if self.bell_rung():
                    raise LookupError("the bell rang between two pages of Monid's run list")
            runs.sort(key=created_at, reverse=True)
            runs.sort(key=lambda run: run.get("status") != "COMPLETED")
            for run in runs:
                if run["runId"] not in self.inputs:
                    if self.bell_rung():
                        raise LookupError("the bell rang between two records of Monid's run list")
                    record = self.get("/v1/runs/" + run["runId"])
                    if not isinstance(record, dict) or not isinstance(record.get("input"), dict):
                        raise LookupError("the record of run %s states no input" % run["runId"])
                    self.inputs[run["runId"]] = record["input"]
                if given(self.inputs[run["runId"]]) == given(tool_input):
                    return run["runId"]
            return None

    def _final(self, reply):
        """Poll until the run is final. Monid is asked at least once; after that the polling
        stops BELL_GRACE seconds after the bell, and after POLL_TIMES polls."""
        polls = 0
        while reply.get("runId") and reply.get("status") not in FINAL:
            if polls == POLL_TIMES:
                raise TimeoutError("the run did not finish")
            if polls:
                if self.past_bell():
                    raise TimeoutError("the run did not finish by %d s after the bell" % BELL_GRACE)
                self.sleep(POLL_SECONDS)
            polls += 1
            try:
                reply = dict(self.request("GET", "/v1/runs/" + reply["runId"]), runId=reply["runId"])
            except (NoCall, OSError):
                pass                          # the run is accepted: keep asking for its reply
        return reply


def created_at(run):
    """A listed run's "createdAt" in seconds; None when it is not a time with its zone."""
    try:
        when = datetime.fromisoformat(str(run.get("createdAt")).replace("Z", "+00:00"))
    except ValueError:
        return None
    return when.timestamp() if when.tzinfo else None


def normal(value):
    """An input in one form: keys sorted, None values dropped, at every depth."""
    if isinstance(value, dict):
        return {k: normal(value[k]) for k in sorted(value) if value[k] is not None}
    return [normal(v) for v in value] if isinstance(value, list) else value


def given(tool_input):
    """A call's input to compare: normal(), and without its empty top-level parts, as Monid
    may list it with them filled in."""
    return json.dumps({k: v for k, v in normal(tool_input).items() if v != {}}, sort_keys=True)


def _request(method, path, payload=None, timeout=300):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(API + path, data=data, method=method, headers={
        "Authorization": "Bearer " + os.environ["MONID_API_KEY"],
        "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            body = json.load(error)
        except ValueError:
            body = {}
        body = body if isinstance(body, dict) else {}
        code = body.get("errorCode")
        if error.code == 429 or code == "RATE_LIMITED":
            raise RateLimited("rate limited", wait_named(body)) from None
        if error.code == 503 or code or 400 <= error.code < 500:
            raise Refused("refused: HTTP %s %s" % (error.code, code or ""), error.code, code) from None
        raise Unanswered("HTTP %s with no Monid error code" % error.code) from None


def wait_named(body):
    """The seconds Monid names in "Rate limited. Retry after Ns."; None when it names none."""
    named = re.search(r"(?i)retry after (\d+)\s*s", json.dumps(body))
    return int(named.group(1)) if named else None


class Refused(NoCall):
    """Monid answered with an error and did not run the call; `status` is the HTTP status
    and `code` Monid's own error code, when it gave one."""

    def __init__(self, message, status=0, code=None):
        super().__init__(message)
        self.status, self.code = status, code


def completed(reply):
    """Only a COMPLETED reply is a reply to save and reuse."""
    return isinstance(reply, dict) and reply.get("status") == "COMPLETED"


# ---- saved replies -----------------------------------------------------------------------

def call_key(tool, tool_input):
    """Tool + exact input = key."""
    exact = tool_id(tool) + "\n" + json.dumps(tool_input, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(exact.encode()).hexdigest()


class Store:
    """Every call is saved (tool + exact input = key) with its reply, across runs."""

    def __init__(self, folder):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)

    def path(self, key, kind="json"):
        return os.path.join(self.folder, key + "." + kind)

    def get(self, key):
        """The saved reply; None when there is none."""
        try:
            with open(self.path(key), encoding="utf-8") as f:
                return json.load(f)["reply"]
        except FileNotFoundError:
            return None

    def save(self, key, tool, tool_input, reply):
        saved = {"tool": tool_id(tool) if tool else None, "input": tool_input, "reply": reply}
        with open(self.path(key, "tmp"), "w", encoding="utf-8") as f:
            json.dump(saved, f, ensure_ascii=False)
        os.replace(self.path(key, "tmp"), self.path(key))

    def mark_sent(self, key, run_id=None, resent=False, sent_at=None):
        """Note that the call went out and when, its run id once Monid gives one, and whether
        this is the one re-send of a call that had no run id."""
        marker = {"runId": run_id, "resent": resent, "sentAt": sent_at}
        with open(self.path(key, "sent.tmp"), "w", encoding="utf-8") as f:
            json.dump(marker, f)
        os.replace(self.path(key, "sent.tmp"), self.path(key, "sent"))   # never a half-written file

    def unmark_sent(self, key):
        os.remove(self.path(key, "sent"))

    def open_run(self, key):
        """The run id of a call that went out and has no saved reply; None when there is none."""
        try:
            with open(self.path(key, "sent"), encoding="utf-8") as f:
                return json.load(f).get("runId")
        except (FileNotFoundError, ValueError):
            return None

    def marker(self, key):
        try:
            with open(self.path(key, "sent"), encoding="utf-8") as f:
                found = json.load(f)
        except (FileNotFoundError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def resent_before(self, key):
        """Was this call already sent again once for having no run id?"""
        return bool(self.marker(key).get("resent"))

    def sent_at(self, key):
        """When the call last went out; None when the marker does not say (a marker of
        before the time was noted: the file's own time is not taken for it)."""
        when = self.marker(key).get("sentAt")
        return when if isinstance(when, (int, float)) and not isinstance(when, bool) else None

    def sent_before(self, key):
        return os.path.exists(self.path(key, "sent"))

    def count(self):
        return sum(1 for n in os.listdir(self.folder) if n.endswith(".json"))

    def text(self, key):
        """The reply's output as text, as the raw file holds it."""
        reply = self.get(key) or {}
        return json.dumps(reply.get("output"), ensure_ascii=False)


# ---- budget ------------------------------------------------------------------------------

class Budget:
    """One total budget, signed once per run; it is the cap. No other spend stop."""

    def __init__(self, cap, spent=0.0, on_charge=None, say=None):
        self.cap = float(cap)
        self.say = say or (lambda line: None)
        self.told = False            # the cap is said once, when it is reached
        self.spent = float(spent)    # real charges only; a restarted run carries its spend on
        self.on_charge = on_charge or (lambda charge: None)      # told every real charge
        self.held = 0.0              # reserved for calls that are out
        self.highest = {}            # tool -> its highest real charge so far
        self.changed = threading.Condition()

    def reserve_for(self, tool):
        """A tool whose real charges are $0 reserves $0; before any charge, its listed price."""
        return self.highest.get(tool_id(tool), tool.price)

    def hold(self, tool):
        """Reserve this call's money. Refused only when the real spend has reached the cap, or
        when the call alone would overspend by more than $5. When only money held for calls
        still out is in the way, wait for their replies and check again."""
        with self.changed:
            while True:
                amount = self.reserve_for(tool)
                if amount == 0:
                    return 0.0
                if self.spent >= self.cap or self.spent + amount > self.cap + OVERSPEND_OK:
                    if not self.told:
                        self.told = True
                        self.say("Budget reached: $%.2f of $%.2f spent. No more paid calls; free and "
                                 "saved ones go on, and the run finishes with what it has." % (self.spent, self.cap))
                    raise NoCall("budget: $%.2f of $%.2f spent" % (self.spent, self.cap))
                used = self.spent + self.held
                if used < self.cap and used + amount <= self.cap + OVERSPEND_OK:
                    self.held += amount
                    return amount
                self.changed.wait()

    def settle(self, tool, held, charge=None):
        """The reply is in: release the held amount and count the real charge. An unknown
        charge (None) is not counted as $0: the tool keeps reserving as before."""
        with self.changed:
            self.held -= held
            if charge is not None:
                self.spent += charge
                if charge:
                    self.on_charge(charge)
                name = tool_id(tool)
                self.highest[name] = max(self.highest.get(name, 0.0), charge)
            self.changed.notify_all()


def charge_of(reply):
    """What Monid really charged for this reply, in dollars; None when the reply does not say."""
    reply = reply or {}
    reported = (reply.get("billing") or {}).get("reportedCost") or {}
    if isinstance(reported.get("value"), (int, float)):
        value = reported["value"]
        return value / 1_000_000 if reported.get("unit") == "MICRO_DOLLAR" else float(value)
    cost = reply.get("cost") or {}
    if isinstance(cost, dict) and isinstance(cost.get("value"), (int, float)):
        return float(cost["value"])
    return None


# ---- call-type stop ----------------------------------------------------------------------

class Stops:
    """A call type stops at whichever comes first: more than 20% repeats (checked only after
    20 calls), or 20 calls with 0 names. Nobody is asked (user, 9 Dec): a tool in `continues`
    is approved by default (its count goes back to 0 and it continues); every other tool
    stays stopped. Both are logged."""

    def __init__(self, log=None, continues=()):
        self.log = log or (lambda event, **facts: None)
        self.continues = set(continues)      # tool ids that continue by default when stopped
        self.counts = {}             # tool -> [calls, names, repeats]
        self.stopped = set()
        self.lock = threading.Lock()

    def count(self, tool, names, repeats=0):
        with self.lock:
            c = self.counts.setdefault(tool_id(tool), [0, 0, 0])
            c[0] += 1
            c[1] += names
            c[2] += repeats

    def reason(self, tool):
        calls, names, repeats = self.counts.get(tool_id(tool), [0, 0, 0])
        if calls < STOP_AFTER:
            return None
        if names == 0:
            return "%d calls with 0 names" % calls
        if repeats > REPEATS_OVER * names:
            return "%d of %d names are repeats after %d calls" % (repeats, names, calls)
        return None

    def allow(self, tool):
        """May this tool be called? Never a question."""
        name = tool_id(tool)
        with self.lock:
            if name in self.stopped:
                return False
            why = self.reason(tool)
            if why is None:
                return True
            go = name in self.continues
            if go:
                self.counts[name] = [0, 0, 0]
            else:
                self.stopped.add(name)
        self.log("call type stop approved by default" if go else "call type stopped",
                 tool=name, why=why)
        return go


# ---- the client --------------------------------------------------------------------------

MAX_OUT = 600    # at most 600 calls out at once; the next goes out when a reply comes back (user, 9 Dec)


class Client:
    def __init__(self, store, budget, stops, bell, monid, now=time.time, log=None, sleep=time.sleep):
        self.store, self.budget, self.stops = store, budget, stops
        self.bell, self.monid, self.now, self.sleep = bell, monid, now, sleep
        self.log = log or (lambda event, **facts: None)
        self.resent = 0              # calls sent again: no charge, or not in Monid's run list
        self.again = set()           # keys sent again once: never a second time
        self.lookup_off = None       # why the run-list lookup is off for this run, if it is
        self.shape_unread = False    # the start's shape read failed: read again at the first lookup
        self.shape_lock = threading.Lock()
        monid.past_bell = lambda: now() >= bell + BELL_GRACE     # calls already out: 120 s more
        monid.bell_rung = lambda: now() >= bell
        monid.now = now
        self.in_flight = {}          # key -> Event, for a call that is out right now
        self.lock = threading.Lock()
        self.refused_in_a_row = 0    # calls refused for the key or the balance, with no reply in between
        self.fatal = None            # why Monid refuses every call: the run stops
        self.slots = threading.BoundedSemaphore(MAX_OUT)

    def call(self, tool, tool_input):
        """Return the reply for this exact call. A saved reply is reused free; a call with the
        same tool and input is never paid twice. Raises NoCall when the call is not made."""
        if self.fatal:
            raise Fatal(self.fatal)
        key = call_key(tool, tool_input)
        with self.lock:
            other = self.in_flight.get(key)
            if other is None:
                self.in_flight[key] = threading.Event()
        if other is not None:
            other.wait()                      # the same call is already out: use its reply
            saved = self.store.get(key)
            if saved is None:
                raise NoCall("the same call gave no reply")
            return Reply(key, saved.get("output"), False)
        try:
            return self._call(key, tool, tool_input)
        finally:
            with self.lock:
                self.in_flight.pop(key).set()

    def at_stake(self):
        """The real spend, and how many calls are really out: sent, with no saved reply yet.
        A call that reuses a saved reply or still waits to be sent is not out."""
        with self.lock:
            out = sum(1 for key in self.in_flight if self.store.sent_before(key)
                      and not os.path.exists(self.store.path(key)))
            return self.budget.spent, out

    def _call(self, key, tool, tool_input):
        saved = self.store.get(key)
        if saved is None and (self.store.sent_before(key) or self.store.open_run(key)):
            try:
                saved = self.earlier_run(key, tool, tool_input)  # None: sent again, below
            except NoCall as why:                 # a charge Monid's record shows is counted
                self.budget.settle(tool, 0.0, getattr(why, "charge", None))
                raise
            if saved is not None:                 # a recovered record: its charge is counted
                self.budget.settle(tool, 0.0, charge_of(saved))
        if saved is not None:
            return Reply(key, saved.get("output"), False)
        if self.now() >= self.bell:
            raise NoCall("bell: no new calls")
        if not self.stops.allow(tool):
            raise NoCall("call type stopped")
        held, settled = self.budget.hold(tool), False
        try:
            while True:
                if self.now() >= self.bell:       # the bell rang while this call waited
                    raise NoCall("bell: no new calls")
                self.take_slot()
                resent, sent_at = key in self.again, self.now()
                self.store.mark_sent(key, resent=resent, sent_at=sent_at)
                try:
                    reply = self.send_in_slot(
                        tool.provider, tool.endpoint, tool_input,
                        on_run=lambda run_id: self.store.mark_sent(key, run_id, resent, sent_at))
                except (RateLimited, Refused) as error:
                    self.store.unmark_sent(key)   # Monid did not run it
                    if isinstance(error, Refused) and error.status in (401, 402, 403):
                        self.key_refused(tool, str(error))
                    raise
                except Exception as error:        # it went out and no reply came back
                    self.log("no reply yet", tool=tool_id(tool), why=type(error).__name__)
                    reply = self.earlier_run(key, tool, tool_input)
                    if reply is None:             # sent again, after a pause
                        self.sleep(POLL_SECONDS)
                        continue
                break
            charge = charge_of(reply)
            if charge is None:
                self.log("reply states no charge", tool=tool_id(tool))
            self.budget.settle(tool, held, charge)
            settled = True
        except NoCall as why:                     # a charge Monid's record shows is counted
            self.budget.settle(tool, held, getattr(why, "charge", None))
            settled = True
            raise
        finally:
            if not settled:                       # any other error: the held money is released
                self.budget.settle(tool, held)
        if reply.get("status") == "BLOCKED":
            self.key_refused(tool, "Monid's reply says BLOCKED")
        if not completed(reply):                  # not a reply to reuse: it is not saved
            if (reply.get("status") in NO_CHARGE_RETRY and charge_of(reply) == 0 and key not in self.again
                    and not self.store.resent_before(key) and self.now() < self.bell):
                self.store.unmark_sent(key)       # free and failed: sent again once, now
                with self.lock:
                    self.again.add(key)
                    self.resent += 1
                self.log("sent again: Monid's reply says %s with no charge" % reply.get("status"),
                         tool=tool_id(tool))
                return self._call(key, tool, tool_input)
            raise NoCall("Monid's reply says %s: not saved" % reply.get("status"))
        with self.lock:
            self.refused_in_a_row = 0
        self.store.save(key, tool, tool_input, reply)
        return Reply(key, reply.get("output"), True)

    def key_refused(self, tool, why):
        """One more call refused for the key or the balance. FATAL_AFTER in a row, with no reply
        in between, stop the whole run, loudly: nothing else can be called either."""
        with self.lock:
            self.refused_in_a_row += 1
            if self.refused_in_a_row < FATAL_AFTER or self.fatal:
                return
            self.fatal = ("Monid refused %d calls in a row for the key or the balance (last: %s, %s). "
                          "Check MONID_API_KEY and the Monid balance, then start the run again: every "
                          "saved reply and agent verdict is reused." % (self.refused_in_a_row, tool_id(tool), why))
        self.log("run stopped: Monid refuses every call", why=self.fatal)
        raise Fatal(self.fatal)

    def take_slot(self):
        """Wait until fewer than MAX_OUT calls are out; the bell ends the wait."""
        while not self.slots.acquire(timeout=1):
            if self.now() >= self.bell:
                raise NoCall("bell: no new calls")

    def send_in_slot(self, provider, endpoint, tool_input, on_run):
        """Send with a slot already taken; the slot frees when the reply (or error) comes back."""
        try:
            return self.monid.send(provider, endpoint, tool_input, on_run=on_run)
        finally:
            self.slots.release()

    def earlier_run(self, key, tool, tool_input):
        """A call that went out and has no saved reply. Nobody is asked (user, 9 Dec). With no
        run id the call is looked up in Monid's run list (listed_run). With a run id, Monid is
        asked for the run's record: a COMPLETED record is the reply; a record that is not
        COMPLETED and shows a charge of 0 means the call is sent again (None), once: this and
        the re-send after the run list had no such run share one mark, kept with the marker,
        so a call is never sent again more than once. With a charge, or with no record
        before the bell, the call is not sent again: NoCall."""
        run_id = self.store.open_run(key) or self.listed_run(key, tool, tool_input)
        if run_id is None:
            return None                           # not in Monid's run list: sent again once
        record = self.record_of(run_id, tool)
        if record is None:
            raise NoCall("Monid gave no record of run %s in time: not sent again" % run_id)
        if completed(record):
            self.store.save(key, tool, tool_input, record)
            return record
        if charge_of(record) != 0:                # a charge, or a record that states none
            why = NoCall("Monid's record of run %s says %s and a charge of %s: not sent again"
                         % (run_id, record.get("status"), charge_of(record)))
            why.charge = charge_of(record)
            raise why
        if key in self.again or self.store.resent_before(key):
            raise NoCall("sent again once already, and Monid's record of run %s says %s with no "
                         "charge: not sent again" % (run_id, record.get("status")))
        if self.now() >= self.bell:
            raise NoCall("bell: no call is sent again after the bell")
        self.store.mark_sent(key, run_id, True, self.store.sent_at(key))     # the mark, before the re-send
        with self.lock:
            self.again.add(key)
            self.resent += 1
        self.log("sent again: Monid's record shows no charge", tool=tool_id(tool), run=run_id,
                 status=record.get("status"))
        return None

    def check_run_list(self, say=lambda line: None):
        """At the start of a run: one free read of Monid's run list, tried up to SHAPE_TRIES
        times. A list that is not in the form the lookup knows switches the lookup off for
        this run (a call with no run id is then not sent again), said and logged. A read that
        fails every time does not: the list is read again at the first lookup."""
        self.say = say
        wrong = failed = None
        for attempt in range(SHAPE_TRIES):
            try:
                wrong, failed = self.monid.run_list_shape(), None
                break
            except Exception as error:
                failed = "%s: %s" % (type(error).__name__, error)
                if attempt + 1 < SHAPE_TRIES:
                    self.sleep(POLL_SECONDS)
        self.shape_unread = failed is not None
        if failed:
            self.log("run list not read: checked again at the first lookup", why=failed)
            say("WARNING: Monid's run list could not be read (%s). It is read again at the first "
                "lookup of a call that went out with no run id." % failed)
        elif wrong:
            self.lookup_off = wrong
            self.log("run list lookup switched off for this run", why=wrong)
            say("WARNING: Monid's run list is not as expected (%s). The run-list lookup is off for "
                "this run: a call that went out with no run id is not sent again." % wrong)
        return wrong or failed

    def lookup_ready(self):
        """Before a lookup: when the start's shape read failed, the shape is read now. Raises
        when the lookup is off for this run, or the list still cannot be read."""
        with self.shape_lock:
            if self.shape_unread:
                failed = self.check_run_list(getattr(self, "say", lambda line: None))
                if self.shape_unread:
                    raise LookupError("Monid's run list still cannot be read: " + failed)
            if self.lookup_off:
                raise LookupError("the lookup is off for this run: " + self.lookup_off)

    def listed_run(self, key, tool, tool_input):
        """A call with a sent marker and no run id is looked up in Monid's run list (user,
        9 Dec), LOOKUP_WAIT seconds after it went out, so that Monid has listed it. Only a
        run created at or after the moment the call went out can match. A matching run: its
        id, kept with the marker. No match, after every page back to that moment was read
        with no error: the call is sent again once (None), never a second time, and never
        after the bell. The lookup fails, is off for this run, or the marker does not say
        when the call went out: the call is not sent again."""
        sent_at = self.store.sent_at(key)
        try:
            if sent_at is None:               # no window to look in: never sent again
                raise LookupError("the marker does not say when the call went out")
            self.lookup_ready()
            wait = sent_at + LOOKUP_WAIT - self.now()
            if wait > 0:
                self.sleep(min(wait, LOOKUP_WAIT))
            run_id = self.monid.find_run(tool.provider, tool.endpoint, tool_input, sent_at)
        except Exception as error:
            # The lookup failed (rate limited, or the list cannot be read): the call is put
            # back, sent again once, never a second time and never after the bell (user, 9 Dec).
            why = "%s: %s" % (type(error).__name__, error)
            if key in self.again or self.store.resent_before(key) or self.now() >= self.bell:
                self.log("run list lookup failed: not sent again", tool=tool_id(tool), why=why)
                raise NoCall("sent before with no run id, Monid's run list could not be asked, and "
                             "it was sent again once already or the bell rang: not sent again") from None
            self.store.mark_sent(key, None, True, sent_at)   # the mark, before the re-send
            with self.lock:
                self.again.add(key)
                self.resent += 1
            self.log("run list lookup failed: sent again once", tool=tool_id(tool), why=why)
            return None
        again = key in self.again or self.store.resent_before(key)
        if run_id:
            self.log("run found in Monid's run list", tool=tool_id(tool), run=run_id)
            self.store.mark_sent(key, run_id, again, sent_at)
            return run_id
        if again:
            raise NoCall("sent again once already, and Monid's run list has no such run: "
                         "not sent again")
        if self.now() >= self.bell:
            raise NoCall("bell: Monid's run list has no such run, and no call is sent again "
                         "after the bell")
        self.store.mark_sent(key, None, True, sent_at)       # the mark, before the re-send
        with self.lock:
            self.again.add(key)
            self.resent += 1
        self.log("sent again once: Monid's run list has no such run", tool=tool_id(tool))
        return None

    def record_of(self, run_id, tool):
        """Keep asking Monid for the run's record, with a pause before each new ask, for
        RECORD_WAIT seconds and never after the bell: then None."""
        told, until = False, min(self.bell, self.now() + RECORD_WAIT)
        while True:
            try:
                return self.monid.record(run_id)
            except Exception as error:
                if not told:
                    self.log("Monid has not given the final record yet", tool=tool_id(tool),
                             run=run_id, why=type(error).__name__)
                    told = True
                if self.now() >= until:
                    self.log("no record in time", tool=tool_id(tool), run=run_id)
                    return None
                self.sleep(POLL_SECONDS)
