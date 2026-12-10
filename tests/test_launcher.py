"""The engine starts its own agents (launcher.Launcher), with a fake `claude` process."""
import json
import os
import re
import tempfile
import time
import unittest

from tests.fake import FakeAgents, FakeMonid
from tests.test_run import PAUL, REVIEW, SEARCHES, TEST_SITES, routes
from wpe3 import __main__ as cli
from wpe3 import agents, launcher

TASK = re.compile(r"Read the task file (\S+)\. ")


class Process:
    """A fake agent process: `work` runs when it starts; it has stopped once `done` is set."""

    def __init__(self, work=None):
        self.work, self.code, self.killed, self.terminated = work, None, False, False

    def poll(self):
        return self.code

    def kill(self):
        self.killed, self.code = True, -9

    def terminate(self):
        self.terminated, self.code = True, -15


class Popen:
    """Stands in for subprocess.Popen; keeps every command and starts a Process."""

    def __init__(self, work=None, ends=True):
        self.commands, self.processes, self.work, self.ends = [], [], work, ends

    def __call__(self, command, cwd=None, env=None, stdout=None, stderr=None, stdin=None):
        self.commands.append({"command": command, "cwd": cwd, "env": env})
        task = TASK.search(command[2]).group(1)
        if self.work:
            self.work(task, command)
        process = Process()
        if self.ends:
            process.code = 0
        self.processes.append(process)
        return process


def write_task(folder, name, items, step="step7_searches_1"):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, name + ".json")
    with open(path, "w") as f:
        json.dump({"step": step, "instructions": "x", "items": items}, f)
    return path


def answer(task, verdicts, agent_id="a1"):
    with open(launcher.verdict_path(task), "w") as f:
        json.dump({"agent_id": agent_id, "verdicts": verdicts}, f)


class CheckTask(unittest.TestCase):
    def setUp(self):
        self.out = tempfile.mkdtemp()
        self.folder = os.path.join(self.out, "agent_tasks", "step7_searches_1")
        self.task = write_task(self.folder, "batch_01_ab", [{"id": "i1"}, {"id": "i2"}])

    def test_no_verdict_file_yet(self):
        self.assertEqual(launcher.check_task(self.task), ["no verdict file yet: %s" % launcher.verdict_path(self.task)])

    def test_each_refused_or_missing_item_is_listed(self):
        answer(self.task, [{"id": "i1", "searches": "not a list"}])
        problems = launcher.check_task(self.task)
        self.assertEqual(len(problems), 2)
        self.assertTrue(problems[0].startswith("item i1: refused"))
        self.assertEqual(problems[1], "item i2: no verdict")

    def test_complete(self):
        answer(self.task, [{"id": "i1", "searches": ["a"]}, {"id": "i2", "searches": []}])
        self.assertEqual(launcher.check_task(self.task), [])

    def test_the_a_z_check_refuses_an_agent_of_the_deep_search(self):
        deep = write_task(os.path.join(self.out, "agent_tasks", agents.DEEP_STEP), "batch_01_cd", [], agents.DEEP_STEP)
        answer(deep, [], agent_id="deep-agent")
        az = write_task(os.path.join(self.out, "agent_tasks", agents.AZ_STEP), "batch_01_ef", [], agents.AZ_STEP)
        answer(az, [], agent_id="deep-agent")
        self.assertIn("did the raw-file deep search: refused", launcher.check_task(az)[0])

    def test_the_check_command_prints_ok_or_the_problems(self):
        with self.assertRaises(SystemExit) as done:
            cli.main(["check", self.task])
        self.assertEqual(done.exception.code, 1)
        answer(self.task, [{"id": "i1", "searches": []}, {"id": "i2", "searches": []}])
        with self.assertRaises(SystemExit) as done:
            cli.main(["check", self.task])
        self.assertEqual(done.exception.code, 0)


class LauncherStartsAgents(unittest.TestCase):
    def setUp(self):
        self.out, self.calls = tempfile.mkdtemp(), tempfile.mkdtemp()
        self.folder = os.path.join(self.out, "agent_tasks", "step7_searches_1")
        self.said = []

    def tasks(self, n):
        return [write_task(self.folder, "batch_%02d_x" % i, [{"id": "i1"}]) for i in range(1, n + 1)]

    def launcher(self, popen, **more):
        clock = more.pop("clock", [0])
        return launcher.Launcher(self.out, self.calls, self.said.append, popen=popen, now=lambda: clock[0], **more)

    def test_at_most_most_agents_run_at_once_and_the_rest_wait_their_turn(self):
        tasks = self.tasks(5)
        popen = Popen(work=lambda task, command: answer(task, [{"id": "i1", "searches": []}]), ends=False)
        starter = self.launcher(popen, most=2)
        starter("step7_searches_1", self.folder)
        self.assertEqual(len(popen.commands), 2)
        self.assertTrue(all(starter.busy(t) for t in tasks))           # waiting or running: not stalled
        for process in popen.processes:
            process.code = 0
        starter.look()
        self.assertEqual(len(popen.commands), 4)
        self.assertEqual(starter.status(), "2 running, 1 waiting, 2 done")
        starter.stop()

    def test_an_agent_that_stops_with_its_verdicts_not_complete_is_started_again_up_to_3_times(self):
        task, = self.tasks(1)
        popen = Popen()                                      # the agent writes nothing
        starter = self.launcher(popen)
        starter("step7_searches_1", self.folder)
        for _ in range(launcher.TRIES):
            starter.look()
        self.assertEqual(len(popen.commands), launcher.TRIES)
        self.assertFalse(starter.busy(task))                 # given up: AgentTasks' replacement takes over
        self.assertTrue(any("stopped 3 times" in line for line in self.said))

    def test_a_second_start_keeps_the_verdicts_already_written(self):
        task, = self.tasks(1)
        answer(task, [{"id": "i1", "searches": "half done"}])
        popen = Popen(work=lambda t, c: answer(t, [{"id": "i1", "searches": ["q"]}]))
        starter = self.launcher(popen)
        starter("step7_searches_1", self.folder)
        self.assertIn("The verdict file already exists", popen.commands[0]["command"][2])
        starter.look()
        self.assertEqual(starter.status(), "0 running, 0 waiting, 1 done")

    def test_an_agent_that_runs_too_long_is_stopped_and_checked(self):
        self.tasks(1)
        clock, popen = [0], Popen(ends=False)
        starter = self.launcher(popen, clock=clock, timeout=100)
        starter("step7_searches_1", self.folder)
        clock[0] = 101
        starter.look()
        self.assertTrue(popen.processes[0].killed)
        self.assertEqual(len(popen.commands), 2)             # started again

    def test_a_task_already_answered_starts_no_agent(self):
        task, = self.tasks(1)
        answer(task, [{"id": "i1", "searches": []}])
        popen = Popen()
        self.launcher(popen)("step7_searches_1", self.folder)
        self.assertEqual(popen.commands, [])

    def test_the_agent_command_reads_and_writes_files_only_and_never_gets_the_monid_key(self):
        self.tasks(1)
        popen = Popen()
        os.environ["MONID_API_KEY"] = "secret"
        try:
            self.launcher(popen, model="opus")("step7_searches_1", self.folder)
        finally:
            del os.environ["MONID_API_KEY"]
        started = popen.commands[0]
        command = started["command"]
        self.assertEqual(command[0], "claude")
        self.assertEqual(command[command.index("--model") + 1], "opus")
        self.assertEqual(command[command.index("--allowedTools") + 1], "Read,Write,Glob,Grep,Bash(python3 -m wpe3 check:*)")
        self.assertIn("WebFetch", command[command.index("--disallowedTools") + 1])
        self.assertIn(self.out, command)
        self.assertIn(self.calls, command)
        self.assertNotIn("MONID_API_KEY", started["env"])
        self.assertIn("python3 -m wpe3 check", command[2])
        self.assertEqual(started["cwd"], launcher.ENGINE_DIR)

    def test_stop_ends_the_agents_still_running(self):
        self.tasks(1)
        popen = Popen(ends=False)
        starter = self.launcher(popen)
        starter("step7_searches_1", self.folder)
        starter.stop()
        self.assertTrue(popen.processes[0].terminated)


class WholeRunWithTheLauncher(unittest.TestCase):
    """The run starts its own agents: no one starts them, and the file has its warm paths."""

    def test_the_run_finishes_with_only_the_launchers_agents(self):
        out, calls = tempfile.mkdtemp(), tempfile.mkdtemp()
        investors = os.path.join(out, "investors.json")
        with open(investors, "w") as f:
            json.dump([PAUL], f)
        fake_agents = FakeAgents(REVIEW, SEARCHES)

        def work(task, command):                             # the "agent" answers its folder's tasks
            with open(task) as f:
                fake_agents(json.load(f)["step"], os.path.dirname(task))
        popen, said = Popen(work=work), []
        starter = launcher.Launcher(out, calls, said.append, popen=popen)
        starter_look = launcher.LOOK_EVERY
        launcher.LOOK_EVERY = 0.01
        try:
            path = cli.run(investors, 10, 100, out, calls, monid=FakeMonid(routes()), now=lambda: 0,
                           say=said.append, sleep=lambda s: time.sleep(0.005), agents_hook=starter,
                           fingerprint=lambda: "code", sites=TEST_SITES)
        finally:
            launcher.LOOK_EVERY = starter_look
            starter.stop()
        self.assertTrue(path and os.path.exists(path))
        self.assertGreater(len(popen.commands), 5)          # one agent per task file, every step
        self.assertFalse(any("not checked" in line for line in said))


class Supervisor(unittest.TestCase):
    def test_nothing_to_run_and_monid_refusing_every_call_are_not_restarted(self):
        for code in (cli.NOTHING_TO_RUN, cli.MONID_REFUSES):
            starts, said = [], []
            got = cli.supervise([], "calls", start=lambda a: starts.append(a) or code, sleep=lambda s: None,
                                say=said.append, saved=lambda c: 0)
            self.assertEqual((got, len(starts)), (code, 1))
            self.assertIn("not started again", said[0])

    def test_no_claude_command_stops_before_any_call(self):
        out = tempfile.mkdtemp()
        args = type("Args", (), {"agents_outside": False, "claude": "no-such-claude-command", "out": out,
                                 "calls": out, "agent_model": "opus", "agents": 20})()
        said = []
        with self.assertRaises(SystemExit) as done:
            cli.launcher_for(args, said.append)
        self.assertEqual(done.exception.code, cli.NOTHING_TO_RUN)
        self.assertIn("cannot start its agents", said[0])


if __name__ == "__main__":
    unittest.main()
