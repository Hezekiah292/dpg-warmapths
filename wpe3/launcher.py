"""The engine starts its own agents (user, 10 Dec: no one has to start them by hand).

AgentTasks writes a step's task files under <out>/agent_tasks/<step>/ and calls on_written;
the Launcher is that on_written. For every task file with no complete verdict file it starts
one `claude -p` agent, at most `most` at once; the rest wait their turn. When an agent stops
(or runs past TIMEOUT), its verdict file is checked with the engine's own checks: complete,
the task is done; not complete, the agent is started again on the same task file, keeping the
valid verdicts already written, up to TRIES times. After that, AgentTasks' own replacement
(a new task file after STALL_SECONDS with no progress) is the last fallback, and it comes back
here as a new task file.

The agents may only read and write files and run `python3 -m wpe3 check <task file>`, the
same checks the engine applies, until it says OK."""
import glob
import json
import os
import subprocess
import threading
import time
import uuid

from . import agents

ENGINE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TRIES = 3                # an agent that stops with its verdicts not complete is started again up to 3 times
TIMEOUT = 2400           # seconds an agent may run before it is stopped and checked
LOOK_EVERY = 5           # seconds between looks at the running agents
ALLOWED = "Read,Write,Glob,Grep,Bash(python3 -m wpe3 check:*)"
REFUSED_TOOLS = "WebFetch,WebSearch,Edit,NotebookEdit,Agent,Task"

PROMPT = (
    "You are agent {agent_id}, one of the warm path engine's agents. Read the task file {task}. "
    "It holds \"instructions\" and \"items\". Do exactly what the instructions say for EVERY item, "
    "reading only the files the items point to. Write your verdicts to {verdict} as JSON: "
    '{{"agent_id": "{agent_id}", "verdicts": [...]}}, one verdict per item with that item\'s "id". '
    "Write the whole file again after each item, not only at the end. {keep}"
    "Copy every quote and every link exactly as the file writes it, character for character. "
    "When every item has a verdict, run this command: `python3 -m wpe3 check {task}` It lists every item "
    "whose verdict the engine refuses and why. Fix those items and run it again, until it prints OK. "
    "Then stop.")
KEEP = ("The verdict file already exists from an earlier agent: keep every verdict in it that the "
        "check accepts, use your own agent_id for the file, and finish the rest. ")


def out_of(task):
    """The --out folder of a task file at <out>/agent_tasks/<step>/batch_NN_X.json."""
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(task))))


def verdict_path(task):
    return task[:-len(".json")] + ".verdict.json"


def checks_for(step, out):
    """The engine's own check for one item's verdict at this step, and the agents it refuses."""
    if step.startswith(("step4_names", "step8_names")):
        return agents.review_verdict, None
    if step.startswith("step7_searches"):
        return agents.searches_verdict, None
    if step == "step9_deep_check":
        return agents.deep_verdict, None
    if step.startswith("step9_check"):
        return agents.check_verdict, None
    if step == agents.DEEP_STEP:
        return agents.deep_search_verdict, set()
    if step == agents.AZ_STEP:
        return agents.az_verdict, agents.AgentTasks(out, lambda line: None).agent_ids(agents.DEEP_STEP)
    raise ValueError("unknown step %r" % step)


HINTS = {
    agents.AZ_STEP: ("evidence_quote must be copied exactly from evidence_file (at most 300 characters); "
                     "a verified link must be the row's link or one of its candidate_links, written exactly "
                     "as in link_file, with a link_quote from link_file that holds the /in/ slug or the "
                     "person's name; opener starts with \"I saw \"; strength is strong, medium or weak"),
    agents.DEEP_STEP: ("every quote and link must be copied exactly from the item's file; \"investor\" must "
                       "be one of the item's investors; links only for current warm paths with no link"),
}


def check_task(task):
    """What the engine refuses in the verdict file of this task file: one line per problem;
    an empty list when every item has a valid verdict."""
    with open(task, encoding="utf-8") as f:
        batch = json.load(f)
    items = batch["items"]
    valid, refused = checks_for(batch["step"], out_of(task))
    path = verdict_path(task)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return ["no verdict file yet: %s" % path]
    except (OSError, ValueError):
        return ["%s is not valid JSON" % path]
    listed = data.get("verdicts") if isinstance(data, dict) else None
    if not isinstance(listed, list) or not all(isinstance(v, dict) for v in listed):
        return ['%s has no "verdicts" list of objects' % path]
    problem = agents.agent_problem(data.get("agent_id"), refused)
    if problem:
        return ["%s: %s" % (path, problem)]
    by_id = {v.get("id"): v for v in listed}
    hint = HINTS.get(batch["step"], "follow the instructions' verdict form exactly; quotes as in the file")
    problems = []
    for item in items:
        if item["id"] not in by_id:
            problems.append("item %s: no verdict" % item["id"])
        else:
            try:
                ok = valid(by_id[item["id"]], item)
            except Exception as error:            # a verdict of the wrong shape is refused, not a crash
                ok = False
                hint = "%s (%s)" % (hint, type(error).__name__)
            if not ok:
                problems.append("item %s: refused (%s)" % (item["id"], hint))
    return problems


class Launcher:
    """Starts and watches the agents. Called as on_written(step, folder) by AgentTasks."""

    def __init__(self, out, calls, say=print, model="opus", most=20, command="claude",
                 timeout=TIMEOUT, popen=subprocess.Popen, now=time.time, log=None, check=check_task):
        self.out, self.calls, self.say = os.path.abspath(out), os.path.abspath(calls), say
        self.model, self.most, self.command, self.timeout = model, max(1, most), command, timeout
        self.popen, self.now, self.check = popen, now, check
        self.log = log or (lambda event, **facts: None)
        self.waiting, self.running, self.tries, self.finished = [], {}, {}, set()
        self.lock = threading.RLock()
        self.halt = threading.Event()
        self.watcher = None

    # ---- what AgentTasks calls ------------------------------------------------------------

    def __call__(self, step, folder):
        """Queue every task file of the folder that has no complete verdict file yet."""
        for task in sorted(glob.glob(os.path.join(folder, "batch_*.json"))):
            if task.endswith(".verdict.json"):
                continue
            with self.lock:
                if task in self.running or task in self.waiting or task in self.finished:
                    continue
                if not self.problems(task):
                    self.finished.add(task)       # answered before: no agent needed
                    continue
                self.waiting.append(task)
        self.pump()
        with self.lock:
            if self.watcher is None:
                self.watcher = threading.Thread(target=self.watch, daemon=True)
                self.watcher.start()

    def busy(self, task):
        """Is this task file waiting for its agent, or is its agent running? While it is, the
        batch is not stalled (AgentTasks does not replace it)."""
        with self.lock:
            return task in self.waiting or task in self.running

    def status(self):
        with self.lock:
            return "%d running, %d waiting, %d done" % (len(self.running), len(self.waiting), len(self.finished))

    def stop(self):
        """The run is over: stop the watcher and any agent still running."""
        self.halt.set()
        with self.lock:
            for agent in self.running.values():
                if agent["process"].poll() is None:
                    agent["process"].terminate()

    # ---- starting and watching -----------------------------------------------------------

    def problems(self, task):
        try:
            return self.check(task)
        except Exception as error:               # a task file that cannot be read: an agent tries
            return ["the check failed: %s" % error]

    def pump(self):
        """Start waiting tasks while fewer than `most` agents run."""
        with self.lock:
            while self.waiting and len(self.running) < self.most and not self.halt.is_set():
                self.start(self.waiting.pop(0))

    def start(self, task):
        agent_id = "agent-%s-%s" % (os.path.basename(task)[:-len(".json")], uuid.uuid4().hex[:8])
        verdict = verdict_path(task)
        prompt = PROMPT.format(agent_id=agent_id, task=task, verdict=verdict,
                               keep=KEEP if os.path.exists(verdict) else "")
        command = [self.command, "-p", prompt, "--model", self.model, "--allowedTools", ALLOWED,
                   "--disallowedTools", REFUSED_TOOLS, "--permission-mode", "acceptEdits",
                   "--add-dir", self.out, "--add-dir", self.calls]
        env = {k: v for k, v in os.environ.items() if k != "MONID_API_KEY"}   # agents never call Monid
        env["PYTHONPATH"] = ENGINE_DIR + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        logs = os.path.join(self.out, "agent_logs")
        os.makedirs(logs, exist_ok=True)
        with open(os.path.join(logs, agent_id + ".log"), "w", encoding="utf-8") as output:
            process = self.popen(command, cwd=ENGINE_DIR, env=env, stdout=output,
                                 stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        self.running[task] = {"process": process, "since": self.now(), "agent_id": agent_id}
        self.tries[task] = self.tries.get(task, 0) + 1
        self.log("agent started", task=task, agent_id=agent_id, start=self.tries[task])

    def watch(self):
        while not self.halt.wait(LOOK_EVERY):
            self.look()

    def look(self):
        """Check the agents that stopped or ran too long; start the next ones."""
        with self.lock:
            ended = [task for task, agent in self.running.items()
                     if agent["process"].poll() is not None or self.now() - agent["since"] > self.timeout]
            for task in ended:
                agent = self.running.pop(task)
                if agent["process"].poll() is None:
                    agent["process"].kill()
                    self.log("agent stopped: ran too long", task=task, agent_id=agent["agent_id"])
                left = self.problems(task)
                if not left:
                    self.finished.add(task)
                    self.log("agent finished", task=task, agent_id=agent["agent_id"])
                elif self.tries[task] < TRIES:
                    self.waiting.insert(0, task)
                    self.say("Agent for %s stopped with %d items not complete: started again (%d of %d)."
                             % (os.path.basename(task), len(left), self.tries[task] + 1, TRIES))
                    self.log("agent started again", task=task, left=left[:20])
                else:
                    self.finished.add(task)       # AgentTasks replaces the batch after its stall time
                    self.say("Agent for %s stopped %d times with %d items not complete: the engine "
                             "issues a replacement task file." % (os.path.basename(task), TRIES, len(left)))
                    self.log("agent gave up", task=task, left=left[:20])
        self.pump()
