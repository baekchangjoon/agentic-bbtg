"""Collecting a process's descendants and ending them all, with real processes in groups of their own.

Every process a test starts carries the test's folder in its arguments, and ends by itself after a while:
the fixture ends what is left by PID and then checks that no process with that argument remains.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from evaluator.procgroup import Terminated
from harness.runtime import proctree
from harness.runtime.proctree import (Descendants, Process, end, note_survivors, process_table, read_survivors,
                                      signals_noted)

NO_PID = 10_000_000
"""Above the largest PID of macOS and Linux: signalling such a number reaches nothing."""

PRELUDE = """
import os, signal, subprocess, sys, time
folder = sys.argv[1]
def note(name, value):
    with open(os.path.join(folder, name + ".part"), "w") as out:
        out.write(str(value))
    os.replace(os.path.join(folder, name + ".part"), os.path.join(folder, name))
def spawn(name, code):
    child = subprocess.Popen([sys.executable, "-c", code, folder], start_new_session=True)
    note(name, child.pid)
    return child
"""
LEAF = "import time; time.sleep(30)"


def script(body: str) -> str:
    return PRELUDE + body


PARENT_OF_A_LEAF = script(f"spawn('child', {LEAF!r}); time.sleep(30)")


class Tree:
    """The processes of one test."""

    def __init__(self, folder):
        self.folder = folder
        self.roots: list[subprocess.Popen] = []

    def start(self, code: str) -> subprocess.Popen:
        process = subprocess.Popen([sys.executable, "-c", code, str(self.folder)], start_new_session=True)
        self.roots.append(process)
        return process

    def pid(self, name: str) -> int:
        return int(self.value(name))

    def value(self, name: str) -> str:
        path = self.folder / name
        wait_until(path.exists, f"{name} was not written")
        return path.read_text()

    def marked(self) -> list[int]:
        """PIDs of the running processes that carry this test's folder in their arguments."""
        return [pid for pid, (_, _, state, command, _) in process_table().items()
                if str(self.folder) in command and not state.startswith("Z")]


def wait_until(condition, message: str, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, message
        time.sleep(0.02)


def running(pid: int) -> bool:
    row = process_table().get(pid)
    return row is not None and not row[2].startswith("Z")


@pytest.fixture
def tree(tmp_path):
    started = Tree(tmp_path)
    try:
        yield started
    finally:
        for pid in started.marked():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        for process in started.roots:
            process.kill()
            process.wait()
        wait_until(lambda: not started.marked(), "processes of this test are still running")


@pytest.fixture
def finished(tree) -> subprocess.Popen:
    """A process that has already been reaped, for the tests whose table is made up."""
    process = tree.start("pass")
    process.wait()
    return process


def nothing() -> None:
    pass


def stop(process, found, **options):
    values = {"close_input": nothing, "interrupted": True, "grace_s": 2.0}
    values.update(options)
    return end(process, found, **values)


class FakeTable:
    def __init__(self, rows):
        self.rows = rows
        self.error: BaseException | None = None

    def __call__(self):
        if self.error is not None:
            raise self.error
        return dict(self.rows)


def row(parent: int, started: str = "start", state: str = "S", command: str = "made up", group: int = 0):
    return (parent, started, state, command, group)


def test_the_process_table_names_parent_start_state_and_command(tree):
    process = tree.start(LEAF)
    parent, started, state, command, group = process_table()[process.pid]
    assert parent == os.getpid()
    assert group == process.pid
    assert started == process_table()[process.pid][1]
    assert len(started.split()) == 5
    assert not state.startswith("Z")
    assert str(tree.folder) in command


def test_req292_a_child_in_its_own_group_is_ended_after_its_parent_died(tree):
    parent = tree.start(PARENT_OF_A_LEAF)
    found = Descendants(parent.pid)
    child = tree.pid("child")
    found.update()
    parent.kill()
    assert stop(parent, found) == ([], None)
    assert not running(child)
    assert parent.returncode is not None


def test_req292_a_process_that_starts_a_child_and_dies_at_once(tree):
    parent = tree.start(script(f"spawn('child', {LEAF!r}); time.sleep(1)"))
    found = Descendants(parent.pid)
    for _ in range(5):
        time.sleep(0.2)
        found.update()
    assert stop(parent, found, interrupted=False, wait_s=0.3) == ([], None)
    assert not running(tree.pid("child"))


def test_req292_an_orphans_later_child_is_found(tree):
    orphan = script(f"""
while not os.path.exists(os.path.join(folder, "go")):
    time.sleep(0.02)
spawn("grandchild", {LEAF!r})
time.sleep(30)
""")
    middle = script(f"spawn('orphan', {orphan!r}); time.sleep(30)")
    parent = tree.start(script(f"spawn('middle', {middle!r}); time.sleep(30)"))
    found = Descendants(parent.pid)
    middle_pid, orphan_pid = tree.pid("middle"), tree.pid("orphan")
    found.update()
    os.kill(middle_pid, signal.SIGKILL)
    wait_until(lambda: process_table()[orphan_pid][0] != middle_pid, "the orphan was not adopted")
    (tree.folder / "go").touch()
    grandchild = tree.pid("grandchild")
    assert stop(parent, found) == ([], None)
    assert not running(orphan_pid)
    assert not running(grandchild)


def test_req292_the_input_is_closed_and_what_ends_by_itself_gets_no_signal(tree):
    code = script("""
signal.signal(signal.SIGTERM, lambda *_: note("termed", 1))
note("ready", 1)
while not os.path.exists(os.path.join(folder, "closed")):
    time.sleep(0.02)
""")
    process = tree.start(code)
    found = Descendants(process.pid)
    tree.value("ready")
    result = stop(process, found, interrupted=False, wait_s=10, close_input=(tree.folder / "closed").touch)
    assert result == ([], None)
    assert process.returncode == 0
    assert not (tree.folder / "termed").exists()


def test_req293_the_children_of_a_reused_pid_are_not_taken():
    root, child, late = NO_PID + 1, NO_PID + 2, NO_PID + 3
    table = FakeTable({root: row(1), child: row(root, "first")})
    found = Descendants(root, table)
    table.rows = {root: row(1), child: row(1, "second"), late: row(child)}
    found.update()
    assert [process.pid for process in found.alive()] == [root]


def test_req292_a_member_of_a_descendants_group_is_found_after_its_parent_died():
    """Born and orphaned between two looks: the group is all that still tells whose it is. Its own children and
    groups are followed like any others."""
    root, leader, orphan, grandchild, member = (NO_PID + number for number in range(1, 6))
    table = FakeTable({root: row(1, group=root), leader: row(root, group=leader)})
    found = Descendants(root, table)
    table.rows = {orphan: row(1, group=leader), grandchild: row(orphan, group=grandchild), member: row(1, group=grandchild)}
    assert [process.pid for process in found.alive()] == [orphan, grandchild, member]
    table.rows[member + 1] = row(1, group=leader)   # and as long as the group has members
    assert member + 1 in [process.pid for process in found.alive()]


@pytest.mark.parametrize("between", [[], [(NO_PID + 2, "second")]], ids=["emptied", "led by another"])
def test_req293_a_group_whose_number_was_reused_is_not_taken(between):
    root, leader, stranger = NO_PID + 1, NO_PID + 2, NO_PID + 3
    table = FakeTable({root: row(1), leader: row(root, "first", group=leader)})
    found = Descendants(root, table)
    table.rows = {root: row(1), **{pid: row(1, started, group=leader) for pid, started in between}}
    found.update()
    table.rows = {root: row(1), stranger: row(1, group=leader)}
    assert [process.pid for process in found.alive()] == [root]


@pytest.mark.parametrize("leader_lives, seconds, taken", [(False, 9, True), (False, 11, False), (True, 11, True)])
def test_req293_a_group_not_looked_at_for_long_is_followed_only_with_its_leader(leader_lives, seconds, taken):
    """Its number may have gone to another group meanwhile, whose leader has ended too. A look that failed is none."""
    root, leader, member = NO_PID + 1, NO_PID + 2, NO_PID + 3
    now = [100.0]
    table = FakeTable({root: row(1), leader: row(root, group=leader)})
    found = Descendants(root, table, lambda: now[0])
    now[0] += seconds - 1
    table.error = OSError()
    found.update()
    now[0] += 1
    table.error = None
    table.rows = {root: row(1), member: row(1, group=leader), **({leader: row(1, group=leader)} if leader_lives else {})}
    assert (member in [process.pid for process in found.alive()]) == taken


def test_req293_the_group_the_root_was_born_into_is_not_taken():
    """The kiro-cli of a delegated session shares the group of the main session's engine and tool server."""
    root, engine, server = NO_PID + 1, NO_PID + 2, NO_PID + 3
    found = Descendants(root, FakeTable({engine: row(1, group=engine), server: row(engine, group=engine),
                                         root: row(server, group=engine)}))
    assert [process.pid for process in found.alive()] == [root]


def test_req293_a_reused_root_pid_is_not_taken():
    root, child = NO_PID + 1, NO_PID + 2
    table = FakeTable({root: row(os.getpid(), "first")})
    found = Descendants(root, table)
    table.rows = {root: row(os.getpid(), "second"), child: row(root)}
    found.update()
    assert found.alive() == []


def test_req293_a_root_that_was_gone_from_the_start_is_not_taken_later():
    root = NO_PID + 1
    table = FakeTable({})
    found = Descendants(root, table)
    table.rows = {root: row(os.getpid())}
    found.update()
    assert found.alive() == []


def test_req292_a_zombie_counts_as_ended():
    root = NO_PID + 1
    found = Descendants(root, FakeTable({root: row(1, state="Z+")}))
    assert found.alive() == []


def test_req292_a_close_input_that_fails_does_not_stop_the_cleanup(tree):
    def broken():
        raise BrokenPipeError

    parent = tree.start(PARENT_OF_A_LEAF)
    found = Descendants(parent.pid)
    child = tree.pid("child")
    assert stop(parent, found, close_input=broken, interrupted=False, wait_s=0.2) == ([], None)
    assert not running(child)
    assert parent.returncode is not None


def test_req292_a_child_born_during_the_grace_is_ended_too(tree):
    stubborn = script(f"""
def on_term(*_):
    spawn("born", {LEAF!r})
    time.sleep(1)
    os._exit(0)
signal.signal(signal.SIGTERM, on_term)
note("ready", 1)
time.sleep(30)
""")
    parent = tree.start(script(f"spawn('child', {stubborn!r}); time.sleep(30)"))
    found = Descendants(parent.pid)
    tree.value("ready")
    assert stop(parent, found, grace_s=5) == ([], None)
    assert not running(tree.pid("born"))
    assert not running(tree.pid("child"))


IGNORES_SIGTERM = script("""
signal.signal(signal.SIGTERM, lambda *_: note("termed", 1))
note("ready", 1)
time.sleep(30)
""")


def test_req292_what_ignores_sigterm_is_killed(tree):
    process = tree.start(IGNORES_SIGTERM)
    found = Descendants(process.pid)
    tree.value("ready")
    begun = time.monotonic()
    assert stop(process, found, grace_s=0.5) == ([], None)
    assert time.monotonic() - begun >= 0.5
    assert process.returncode == -signal.SIGKILL


def test_req292_a_second_signal_skips_the_grace(tree):
    first, second = KeyboardInterrupt("first"), Terminated("second")
    pending = [first, second]

    def table():
        if pending and (tree.folder / "termed").exists():
            raise pending.pop(0)
        return process_table()

    process = tree.start(IGNORES_SIGTERM)
    found = Descendants(process.pid, table)
    tree.value("ready")
    begun = time.monotonic()
    left, interruption = stop(process, found, grace_s=30)
    assert time.monotonic() - begun < 5
    assert left == []
    assert interruption is first
    assert not pending
    assert process.returncode == -signal.SIGKILL


def test_req292_a_signal_during_the_first_wait_goes_straight_to_the_kill(tree):
    def on_alarm(*_):
        raise Terminated("SIGTERM")

    process = tree.start(IGNORES_SIGTERM)
    found = Descendants(process.pid)
    tree.value("ready")
    previous = signal.signal(signal.SIGALRM, on_alarm)
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.5)
        begun = time.monotonic()
        left, interruption = stop(process, found, interrupted=False, wait_s=30, grace_s=30)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    assert time.monotonic() - begun < 5
    assert left == []
    assert isinstance(interruption, Terminated)
    assert process.returncode == -signal.SIGKILL
    assert not (tree.folder / "termed").exists()


def driver(setup: str) -> str:
    """A process that calls `end` on the main thread for a descendant that ignores SIGTERM, and reports."""
    return script(f"""
import json
sys.path.insert(0, {str(Path(__file__).resolve().parents[2])!r})
from evaluator.procgroup import Terminated
from harness.runtime.proctree import Descendants, end

def raises(number, frame):
    raise Terminated(signal.Signals(number).name)

signal.signal(signal.SIGINT, signal.default_int_handler)
signal.signal(signal.SIGTERM, raises)
signal.signal(signal.SIGHUP, signal.SIG_DFL)
{setup}
held = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
before = [signal.getsignal(number) for number in held]
process = spawn("child", {IGNORES_SIGTERM!r})
while not os.path.exists(os.path.join(folder, "ready")):
    time.sleep(0.02)
found = Descendants(process.pid)
try:
    left, interruption = end(process, found, close_input=lambda: note("begun", 1), interrupted=False,
                             wait_s=0.6, grace_s=0.6)
    report = dict(left=len(left), interruption=None if interruption is None else repr(interruption),
                  restored=[signal.getsignal(number) for number in held] == before,
                  reaped=process.returncode is not None)
except BaseException as error:
    report = dict(escaped=repr(error))
note("report", json.dumps(report))
""")


def signal_during_end(tree, setup: str, offset: float, numbers) -> dict:
    """The signals arrive together, `offset` seconds after `end` has closed the input."""
    for name in ("ready", "begun", "report", "child"):
        (tree.folder / name).unlink(missing_ok=True)
    caller = tree.start(driver(setup))
    tree.value("begun")
    time.sleep(offset)
    os.kill(caller.pid, signal.SIGSTOP)   # so that all of them are pending at once when it goes on
    for number in numbers:
        os.kill(caller.pid, number)
    os.kill(caller.pid, signal.SIGCONT)
    report = json.loads(tree.value("report"))
    caller.wait(timeout=10)
    assert not running(tree.pid("child")), report
    return report


@pytest.mark.parametrize("offset", [0.0, 0.1, 0.3, 0.5, 0.7, 0.9, 1.1])
def test_req292_two_signals_at_once_do_not_cut_the_cleanup_short(tree, offset):
    report = signal_during_end(tree, "", offset, [signal.SIGINT, signal.SIGTERM])
    assert report == {"left": 0, "interruption": "KeyboardInterrupt()", "restored": True, "reaped": True}


def test_req292_a_hangup_is_noted_and_returned(tree):
    report = signal_during_end(tree, "", 0.2, [signal.SIGHUP])
    assert report == {"left": 0, "interruption": "Terminated('SIGHUP')", "restored": True, "reaped": True}


def test_req292_an_ignored_signal_stays_ignored(tree):
    ignore = "signal.signal(signal.SIGINT, signal.SIG_IGN)"
    report = signal_during_end(tree, ignore, 0.2, [signal.SIGINT])
    assert report == {"left": 0, "interruption": None, "restored": True, "reaped": True}


def test_req292_end_works_on_a_worker_thread(tree):
    process = tree.start(LEAF)
    found = Descendants(process.pid)
    results = []
    worker = threading.Thread(target=lambda: results.append(stop(process, found)))
    worker.start()
    worker.join(timeout=10)
    assert results == [([], None)]


def test_req292_noting_signals_around_end_keeps_the_outer_notes(tree):
    """The adapter notes signals for the whole session, and end does so again inside it."""
    handlers = [signal.getsignal(number) for number in proctree.HELD]
    process = tree.start(LEAF)
    noted = signals_noted()
    try:
        noted.install()
        os.kill(os.getpid(), signal.SIGTERM)
        os.kill(os.getpid(), signal.SIGHUP)
        left, inner = stop(process, Descendants(process.pid),
                           close_input=lambda: os.kill(os.getpid(), signal.SIGINT))
        assert left == [] and isinstance(inner, KeyboardInterrupt)
        first = noted.first
        assert isinstance(first, Terminated)
        os.kill(os.getpid(), signal.SIGINT)   # the outer one notes again
    finally:
        noted.restore()
    assert noted.first is first
    assert [signal.getsignal(number) for number in proctree.HELD] == handlers


def test_req292_noting_installs_nothing_on_a_worker_thread():
    handlers = [signal.getsignal(number) for number in proctree.HELD]
    seen = []

    def work():
        noted = signals_noted()
        noted.install()
        seen.append([signal.getsignal(number) for number in proctree.HELD])
        noted.restore()

    worker = threading.Thread(target=work)
    worker.start()
    worker.join(timeout=10)
    assert seen == [handlers]


def test_req292_a_close_input_that_raises_anything_does_not_stop_the_cleanup(tree):
    def broken():
        raise ValueError("I/O operation on closed file")

    process = tree.start(LEAF)
    found = Descendants(process.pid)
    assert stop(process, found, close_input=broken) == ([], None)
    assert process.returncode is not None


class Unreapable:
    """Stands for a process that SIGKILL does not end."""

    pid = NO_PID
    returncode = None

    def poll(self):
        return None

    def send_signal(self, _number):
        pass


class EndsLate(Unreapable):
    """Ends right after it was looked at for the last time."""

    def __init__(self, table):
        self.table = table

    def poll(self):
        if self.table.looks > 3:
            self.returncode = 0
        return self.returncode


def test_req292_a_process_that_has_just_ended_is_not_reported(monkeypatch):
    monkeypatch.setattr(proctree, "KILL_WAIT_S", 0.0)

    class Counting(FakeTable):
        looks = 0

        def __call__(self):
            self.looks += 1
            return super().__call__()

    table = Counting({NO_PID: row(os.getpid())})
    process, found = EndsLate(table), Descendants(NO_PID, table)   # looks once; end does at its start and in each of its two waits
    left, _ = stop(process, found, grace_s=0.0)
    assert table.looks == 4 and left == []


@pytest.mark.parametrize("readable", [True, False])
def test_req292_an_unreaped_process_is_always_reported(monkeypatch, readable):
    monkeypatch.setattr(proctree, "KILL_WAIT_S", 0.1)
    table = FakeTable({})
    table.error = None if readable else OSError("no ps")
    left, _ = stop(Unreapable(), Descendants(NO_PID, table), grace_s=0.1)
    assert [one.pid for one in left if one != proctree.UNREADABLE] == [NO_PID]
    assert (proctree.UNREADABLE in left) is not readable


def test_req293_a_pid_with_another_start_time_is_left_alone(tree, finished):
    bystander = tree.start(LEAF)
    table = FakeTable({finished.pid: row(os.getpid()), bystander.pid: row(finished.pid, "first")})
    found = Descendants(finished.pid, table)
    table.rows = {bystander.pid: row(1, "second")}
    assert stop(finished, found) == ([], None)
    assert bystander.poll() is None


def test_req292_what_could_not_be_ended_is_returned(finished, monkeypatch):
    monkeypatch.setattr(proctree, "KILL_WAIT_S", 0.2)
    root, child = NO_PID + 1, NO_PID + 2
    found = Descendants(root, FakeTable({root: row(1), child: row(root, command="stuck")}))
    left, interruption = stop(finished, found, grace_s=0.2)
    assert sorted(left, key=lambda one: one.pid) == [Process(root, "start", "made up"),
                                                    Process(child, "start", "stuck")]
    assert interruption is None


def test_the_process_itself_is_never_in_the_list(tree):
    child = tree.start(LEAF)
    found = Descendants(os.getpid())
    pids = [process.pid for process in found.alive()]
    assert child.pid in pids
    assert os.getpid() not in pids


def test_the_process_itself_is_not_taken_as_a_descendant():
    root, sibling = NO_PID + 1, NO_PID + 2
    found = Descendants(root, FakeTable({root: row(1), os.getpid(): row(root), sibling: row(os.getpid())}))
    assert [process.pid for process in found.alive()] == [root]


@pytest.mark.parametrize("error", [OSError("no ps"), subprocess.TimeoutExpired("ps", 10),
                                   subprocess.CalledProcessError(1, "ps")])
def test_an_unreadable_table_keeps_what_was_found(error):
    root, child = NO_PID + 1, NO_PID + 2
    table = FakeTable({root: row(1), child: row(root)})
    found = Descendants(root, table)
    table.error = error
    found.update()
    assert sorted(process.pid for process in found.alive()) == [root, child]


def test_a_root_missed_by_an_unreadable_table_is_taken_later_when_it_is_our_own_child():
    ours, other = NO_PID + 1, NO_PID + 2
    for root, parent, expected in [(ours, os.getpid(), [ours]), (other, 1, [])]:
        table = FakeTable({root: row(parent)})
        table.error = OSError("no ps")
        found = Descendants(root, table)
        table.error = None
        assert [process.pid for process in found.alive()] == expected


def test_req292_the_process_itself_is_ended_when_the_table_stays_unreadable(tree, monkeypatch):
    monkeypatch.setattr(proctree, "KILL_WAIT_S", 0.5)
    table = FakeTable({})
    table.error = OSError("no ps")
    process = tree.start(LEAF)
    found = Descendants(process.pid, table)
    left, interruption = stop(process, found, grace_s=0.5)
    assert process.returncode == -signal.SIGTERM
    assert (left, interruption) == ([proctree.UNREADABLE], None)


def test_req292_a_reaped_process_is_not_reported_when_the_table_turns_unreadable(tree, monkeypatch):
    monkeypatch.setattr(proctree, "KILL_WAIT_S", 0.2)
    process = tree.start(LEAF)
    child = NO_PID + 1
    table = FakeTable({process.pid: row(os.getpid()), child: row(process.pid)})
    found = Descendants(process.pid, table)
    table.error = OSError("no ps")
    left, _ = stop(process, found, grace_s=0.2)
    assert [one.pid for one in left] == [child, proctree.UNREADABLE.pid]


@pytest.mark.parametrize("command, told", [
    ("/usr/local/bin/prog --token=v4lue", "7 prog"), ("prog", "7 prog"), ("", "7")])
def test_req292_of_a_survivor_only_the_program_is_noted(command, told, tmp_path):
    note_survivors(tmp_path, [Process(7, "start", command)])
    assert read_survivors(tmp_path) == [told]


class Failing(FakeTable):
    """Fails at the looks with these numbers, the first being 1."""

    def __init__(self, rows, fails):
        super().__init__(rows)
        self.fails, self.looks = fails, 0

    def __call__(self):
        self.looks += 1
        if self.fails(self.looks):
            raise OSError("no ps")
        return super().__call__()


def test_req292_a_table_that_fails_is_read_once_a_pass(monkeypatch):
    """A `ps` that hangs takes its whole time limit each time."""
    monkeypatch.setattr(proctree, "KILL_WAIT_S", 0.0)
    table = Failing({}, lambda look: True)
    found = Descendants(NO_PID, table)
    left, _ = stop(Unreapable(), found, grace_s=0.0)
    assert table.looks == 4   # one when it is made, one when end begins, one in each of the two waits
    assert proctree.UNREADABLE in left


@pytest.mark.parametrize("fails", [lambda look: look == 3, lambda look: look % 2], ids=["once", "every other time"])
def test_req292_a_table_that_answers_again_is_used(fails, tree, finished, monkeypatch):
    """look 3 is the first of the first wait."""
    monkeypatch.setattr(proctree, "KILL_WAIT_S", 1.0)
    child = tree.start(LEAF)
    started = process_table()[child.pid][1]

    class Real(Failing):
        def __call__(self):
            super().__call__()
            return {finished.pid: row(os.getpid()), child.pid: row(finished.pid, started)} if child.poll() is None else {}

    table = Real({}, lambda look: look > 1 and fails(look))
    found = Descendants(finished.pid, table)
    left, _ = stop(finished, found, grace_s=1.0)
    assert child.returncode == -signal.SIGTERM and proctree.UNREADABLE not in left


def test_survivors_accumulate_and_a_missing_file_reads_as_empty(tmp_path):
    state_dir = tmp_path / "state"
    assert read_survivors(state_dir) == []
    note_survivors(state_dir, [])
    assert read_survivors(state_dir) == []
    note_survivors(state_dir, [Process(11, "start", "first\ncommand")])
    note_survivors(state_dir, [Process(12, "start", "x" * 500), Process(13, "start", "third")])
    note_survivors(state_dir, [proctree.UNREADABLE])
    assert read_survivors(state_dir) == ["11 first", "12 " + "x" * 100, "13 third",
                                         "? (process table unreadable)"]
