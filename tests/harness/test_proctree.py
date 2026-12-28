"""Collecting a process's descendants and ending them all, with real processes in groups of their own.

Every process a test starts carries the test's folder in its arguments, and ends by itself after a while:
the fixture ends what is left by PID and then checks that no process with that argument remains.
"""
import os
import signal
import subprocess
import sys
import time

import pytest

from evaluator.procgroup import Terminated
from harness.runtime import proctree
from harness.runtime.proctree import Descendants, Process, end, note_survivors, process_table, read_survivors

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
        return [pid for pid, (_, _, state, command) in process_table().items()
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


def row(parent: int, started: str = "start", state: str = "S", command: str = "made up"):
    return (parent, started, state, command)


def test_the_process_table_names_parent_start_state_and_command(tree):
    process = tree.start(LEAF)
    parent, started, state, command = process_table()[process.pid]
    assert parent == os.getpid()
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
    assert (left, interruption) == ([], None)


def test_req292_a_reaped_process_is_not_reported_when_the_table_turns_unreadable(tree, monkeypatch):
    monkeypatch.setattr(proctree, "KILL_WAIT_S", 0.2)
    process = tree.start(LEAF)
    child = NO_PID + 1
    table = FakeTable({process.pid: row(os.getpid()), child: row(process.pid)})
    found = Descendants(process.pid, table)
    table.error = OSError("no ps")
    left, _ = stop(process, found, grace_s=0.2)
    assert [one.pid for one in left] == [child]


def test_survivors_accumulate_and_a_missing_file_reads_as_empty(tmp_path):
    state_dir = tmp_path / "state"
    assert read_survivors(state_dir) == []
    note_survivors(state_dir, [])
    assert read_survivors(state_dir) == []
    note_survivors(state_dir, [Process(11, "start", "first\ncommand")])
    note_survivors(state_dir, [Process(12, "start", "x" * 500), Process(13, "start", "third")])
    assert read_survivors(state_dir) == ["11 first command", "12 " + "x" * 100, "13 third"]
