"""One command runs steps 1-11 by itself, with no question at any point:
python -m wpe3 run --buyers FILE --budget N --bell ISO --out DIR --calls DIR
--buyers is the list of decision makers at the companies that could buy the client's product
(.json, .csv or .xlsx: name, company, LinkedIn link, and a role and any other columns, which
come out again next to the warm paths). --budget is the one cap on real Monid spend for the --out folder, across every start of the
run: a run started again carries on its spend (<out>/spent.jsonl) and never counts from $0.
Reaching the cap stops paid calls only; the run finishes with what it has and writes its file.
--calls is the one folder of saved replies, the same for every run, so a saved reply is
reused free and never sent twice whatever --out is. The bell ends new calls only: agent work
goes on after it.

The engine starts its own agents (launcher.Launcher: one `claude -p` agent per task file, up
to --agents at once, re-started when it stops with its verdicts not complete). With
--agents-outside it starts none and only writes the task files, for agents started elsewhere.

python -m wpe3 supervise <the same arguments> starts that run and, when its process dies
without finishing, starts it again with the same arguments, also after the bell (the engine
makes no call after the bell, so the run can still finish its file). It stops when the run
finishes (exit 0), when there is nothing to run (exit 3), when Monid refuses every call
(exit 4: a dead key or an empty balance, said in the log), and after 3 deaths in a row with
no new saved reply in between. A run started again reuses the saved replies, the agent
verdicts (<out>/agent_verdicts/) and the spend.

start_supervise.sh (next to this package) is the start-up command for a reboot or a new
session: it runs START_LINE below (also printed by "python -m wpe3 supervise --help"), once
per --out folder. Its head holds the exact crontab "@reboot" line (CRON_LINE below). This code
installs nothing."""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime

from . import buyers, output
from .engine import CONTINUE_BY_DEFAULT, Engine
from .agents import AgentTasks
from .links import LinkIndex
from .monid import Budget, Client, Fatal, Monid, Stops, Store

ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))   # the folder that holds wpe3/
START_LINE = ("cd %s && MONID_API_KEY=<key> nohup python3 -m wpe3 supervise --buyers FILE "
              "--budget 50 --bell ISO --out DIR --calls DIR "
              ">> DIR/supervise.log 2>&1 < /dev/null &" % ENGINE_DIR)
CRON_LINE = "@reboot MONID_API_KEY=<key> %s/start_supervise.sh FILE 50 ISO DIR DIR" % ENGINE_DIR

FINISHED, NOTHING_TO_RUN, MONID_REFUSES = 0, 3, 4     # exit codes the supervisor does not restart on
PROGRESS_EVERY = 300     # seconds between two progress lines


def one_at_a_time(speak, lock):
    def locked(text):
        with lock:
            return speak(text)
    return locked


def load_targets(path):
    """Step 1: the buyer list's decision makers (buyers.load): (clean rows, refused rows)."""
    return buyers.load(path)


def code_fingerprint():
    """A fingerprint of the engine's code on disk."""
    folder = os.path.dirname(os.path.abspath(__file__))
    digest = hashlib.sha256()
    for name in sorted(n for n in os.listdir(folder) if n.endswith(".py")):
        with open(os.path.join(folder, name), "rb") as f:
            digest.update(name.encode() + b"\0" + f.read())
    return digest.hexdigest()


def lines_of(path):
    """The whole JSON lines of a file; a half-written last line is left out."""
    found = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    found.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return found


def progress(say, client, spend, store, hook, stop):
    """A progress line every PROGRESS_EVERY seconds until the run ends, so nobody has to ask."""
    while not stop.wait(PROGRESS_EVERY):
        _, calls_out = client.at_stake()
        agents_now = hook.status() if hasattr(hook, "status") else ""
        say("Progress %s: spent $%.2f of $%.2f; %d calls out; %d saved replies%s."
            % (datetime.now().astimezone().strftime("%H:%M"), spend.spent, spend.cap, calls_out,
               store.count(), "; agents: " + agents_now if agents_now else ""))


def run(targets_file, budget, bell, out, calls, monid=None, now=time.time, say=print,
        sleep=time.sleep, agents_hook=None, fingerprint=code_fingerprint, sites=None, pitch=""):
    """Steps 1-11, with no question. Returns the path of the final file, or None when there is
    nothing to run. Raises Fatal when Monid refuses every call (a dead key or an empty balance)."""
    os.makedirs(out, exist_ok=True)
    say = one_at_a_time(say, threading.Lock())   # whole lines
    targets, refused = load_targets(targets_file)                       # step 1
    for r in refused:
        say("Refused: %s (%s)" % (r["row"].get("name") or "no name", r["refused"]))
    if not targets:
        say("No clean decision-maker rows: nothing to run.")
        return None
    store = Store(calls)
    log_lock = threading.Lock()

    def log(event, **facts):
        with log_lock, open(os.path.join(out, "log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(dict(facts, event=event), ensure_ascii=False) + "\n")

    spent_file = os.path.join(out, "spent.jsonl")

    def charged(charge):                         # every real charge, so a restart knows the spend
        with open(spent_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(charge) + "\n")

    spend = Budget(budget, sum(c for c in lines_of(spent_file) if isinstance(c, (int, float))), charged, say)
    started = {"at": now(), "budget": float(budget), "bell": float(bell), "code": fingerprint()}
    with open(os.path.join(out, "started.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(started) + "\n")
    say("%d decision makers at %d companies, %d rows refused. Saved replies: %d in %s. Budget $%.2f is the cap for %s; $%.2f "
        "spent by earlier starts. Bell: %s. No question is asked: the run goes on by itself."
        % (len(targets), len({t["firm"].lower() for t in targets}), len(refused), store.count(),
           store.folder, budget, out, spend.spent,
           datetime.fromtimestamp(bell).astimezone()))
    client = Client(store, spend, Stops(log, CONTINUE_BY_DEFAULT), bell, monid or Monid(), now, log, sleep)
    client.check_run_list(say)                   # one free read: is Monid's run list as the lookup expects
    tasks = AgentTasks(out, say, sleep, agents_hook, now, log)     # the bell does not end agent work
    stop = threading.Event()
    threading.Thread(target=progress, args=(say, client, spend, store, agents_hook, stop), daemon=True).start()
    try:
        engine = Engine(client, store, LinkIndex(), tasks, log, sleep, say=say, sites=sites)
        engine.run(targets)                                                     # steps 2-8
        people = engine.deep_search()                                             # step 8b
        kept, removed = output.final_check(people, tasks, store)                  # step 9
        dropped = engine.dropped + [
            output.dropped_row(p, p["removed"] + ("; " + p["link_note"] if p.get("link_note") else ""))
            for p in removed]
        passed, failed = output.az_check(kept, tasks, store, pitch)               # the final A-Z check
    finally:
        stop.set()
    warm, extras, duplicates = output.route(passed)
    dropped += [output.dropped_row(p, p["removed"]) for p in failed + duplicates]
    stopped = engine.errors()
    for s in stopped:
        say("decision maker %s stopped by an error: %s" % (s["target"], s["error"]))
    dropped += [output.error_row(s) for s in stopped]
    say("%d warm paths and %d extras (no link) for %d decision makers; %d rows dropped (listed in the "
        "Dropped sheet); %d links removed by the deep check; %d decision makers with no profile; %d "
        "decision makers stopped by an error (listed in the Dropped sheet); %d calls sent again "
        "(Monid's record showed no charge, or its run list had no such run). Spent $%.2f of $%.2f "
        "(overspend of $5 or less: %s)."
        % (len(warm), len(extras), len({p["target"] for p in warm + extras}), len(dropped),
           sum(1 for p in warm + extras if p.get("link_removed")), len(engine.no_profile),
           len(stopped), client.resent, spend.spent, spend.cap,
           "TRUE" if spend.spent - spend.cap <= 5 else "FALSE"))
    path = os.path.join(out, "warm_paths.xlsx")
    output.write_sheet(path, warm, extras, dropped, targets)                   # step 11
    say("Final file: " + path)
    return path


RESTART_PAUSE = 5        # seconds between the death of the run's process and its restart


def start_run(arguments):
    """Start the run as its own process and wait for it; its exit code (0: it finished)."""
    return subprocess.call([sys.executable, "-m", "wpe3", "run"] + list(arguments), stdin=subprocess.DEVNULL)


DEATHS = 3               # deaths in a row with no new saved reply in between end the supervisor


def saved_replies(calls):
    """How many replies are saved in the --calls folder."""
    try:
        return sum(1 for name in os.listdir(calls) if name.endswith(".json"))
    except OSError:
        return 0


def supervise(arguments, calls, start=start_run, sleep=time.sleep, say=print, saved=saved_replies):
    """Start the run; when its process dies without finishing, start it again with the same
    arguments, after a pause, also after the bell: the engine makes no call after the bell, so
    the run can still finish its file. The bell stays the one given. It stops on the exit codes
    that a restart cannot change (finished, nothing to run, Monid refuses every call), and after
    3 deaths in a row with no new saved reply in between. Returns the last exit code."""
    deaths, before = 0, saved(calls)
    while True:
        code = start(arguments)
        if code == FINISHED:
            return code
        if code in (NOTHING_TO_RUN, MONID_REFUSES):
            say("The run stopped with exit code %s (%s): not started again." % (
                code, "nothing to run" if code == NOTHING_TO_RUN else "Monid refuses every call"))
            return code
        now_saved = saved(calls)
        deaths = 1 if now_saved > before else deaths + 1
        before = now_saved
        if deaths >= DEATHS:
            say("The run's process died %d times in a row (exit code %s) with no new saved reply "
                "in between: not started again." % (deaths, code))
            return code
        say("The run's process died (exit code %s) without finishing: starting it again." % code)
        sleep(RESTART_PAUSE)


def bell_time(text):
    """The bell as given, in ISO form with its time zone."""
    when = datetime.fromisoformat(text)
    if when.tzinfo is None:
        raise argparse.ArgumentTypeError("give the bell with its time zone, e.g. 2026-12-08T16:00:00+00:00")
    return when.timestamp()


def launcher_for(args, say=print):
    """The agent launcher the run uses, or None with --agents-outside. No `claude` command: the
    run cannot start its agents, so it stops before any call (exit 3)."""
    if args.agents_outside:
        return None
    from .launcher import Launcher
    if not shutil.which(args.claude):
        say("The `%s` command is not on this machine, so the run cannot start its agents. Install "
            "Claude Code, or pass --agents-outside to start them elsewhere." % args.claude)
        sys.exit(NOTHING_TO_RUN)
    return Launcher(args.out, args.calls, say, model=args.agent_model, most=args.agents, command=args.claude)


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = argparse.ArgumentParser(prog="python -m wpe3")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "supervise"):
        command = commands.add_parser(name, epilog=None if name == "run" else (
            "To start it by itself when the machine or the session starts, start_supervise.sh runs: "
            + START_LINE + " The crontab line: " + CRON_LINE))
        command.add_argument("--buyers", "--targets", "--investors", dest="targets", required=True,
                             help="the decision makers: .json, .csv or .xlsx with name, company, LinkedIn link")
        command.add_argument("--budget", required=True, type=float)
        command.add_argument("--bell", required=True, type=bell_time)
        command.add_argument("--out", required=True)
        command.add_argument("--calls", required=True)
        command.add_argument("--agents", type=int, default=20, help="agents at once (default 20)")
        command.add_argument("--agent-model", default="opus", help="model of the agents (default opus)")
        command.add_argument("--claude", default="claude", help="the Claude Code command (default claude)")
        command.add_argument("--pitch", default="", help="one line on what the client offers, for the openers")
        command.add_argument("--sites", help="step 7 site searches, comma separated (default: press "
                             "releases, podcasts and speaker pages)")
        command.add_argument("--agents-outside", action="store_true",
                             help="start no agent: only write the task files, for agents started elsewhere")
    check = commands.add_parser("check", help="check an agent's verdict file against its task file")
    check.add_argument("task")
    args = parser.parse_args(argv)
    if args.command == "check":
        from .launcher import check_task
        problems = check_task(args.task)
        print("\n".join(problems) if problems else "OK: every item has a valid verdict.")
        sys.exit(1 if problems else 0)
    if not os.environ.get("MONID_API_KEY"):
        sys.exit("MONID_API_KEY is not set.")
    if args.command == "supervise":
        sys.exit(supervise(argv[1:], args.calls))
    hook = launcher_for(args)
    try:
        sites = [s.strip() for s in args.sites.split(",") if s.strip()] if args.sites else None
        path = run(args.targets, args.budget, args.bell, args.out, args.calls, agents_hook=hook, sites=sites,
                   pitch=args.pitch)
    except Fatal as why:
        print("STOPPED: %s" % why, flush=True)
        sys.exit(MONID_REFUSES)
    finally:
        if hook is not None:
            hook.stop()
    sys.exit(FINISHED if path else NOTHING_TO_RUN)


if __name__ == "__main__":
    main()
