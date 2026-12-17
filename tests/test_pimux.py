"""Integration tests using temporary Git repositories and an isolated tmux server.

Run with: python3 -m unittest discover -s tests -v
Only pi, fzf, and client switching are stubbed; no real agent is started.
Each test works in its own temporary directory: its cwd, its panes and Git's
discovery stay there, so it never sees the repository the suite runs from.
"""

import fcntl
import json
import os
import re
import select
import shlex
from pathlib import Path
import shutil
import signal
import struct
import subprocess
import tempfile
import termios
import time
import unittest


PLUGIN = Path(__file__).resolve().parents[1]
# run.py builds it once for all the processes it starts.
BINARY = Path(os.environ.get("PIMUX_TEST_BINARY") or PLUGIN / "bin" / "pimux")
TMUX = shutil.which("tmux")
SEP = "\x1f"


def build():
    if not os.environ.get("PIMUX_TEST_BINARY"):
        subprocess.run(["make", "build"], cwd=PLUGIN, check=True,
                       env=dict(os.environ, GOFLAGS="-buildvcs=false"))


@unittest.skipUnless(TMUX and shutil.which("git"), "requires tmux and git")
class AgentsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pimux-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()  # macOS: /var is a symlink to /private/var
        # Commands run here unless a test says otherwise, so a tmux pane made
        # without -c is not in the repository the suite runs from.
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.repo = self.root / "repo with 'quotes'"
        self.repo.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.bin / "pimux").symlink_to(BINARY)
        self.socket = str(self.root / "tmux.sock")
        # The user's Git config may sign commits with a hardware key; tests never read it.
        # Test-side Git keeps the original PATH, so stubs in bin only affect pimux.
        # Git looks for repositories no higher than the temporary root, and no
        # GIT_DIR or the like points it elsewhere.
        self.git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        # Git ignores a ceiling equal to its starting directory. Include
        # the parent too for commands started at self.root (e.g. inside a checkout).
        self.git_env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                            GIT_CEILING_DIRECTORIES=os.pathsep.join((str(self.root), str(self.root.parent))))
        # tmux without -S never reaches the user's server either.
        self.env = dict(self.git_env, PATH=f"{self.bin}:{os.environ['PATH']}", HOME=str(self.root),
                        TMPDIR=str(self.root), TMUX_TMPDIR=str(self.root), TEST_DIR=str(self.root),
                        TEST_SOCKET=self.socket, REAL_TMUX=TMUX, XDG_STATE_HOME=str(self.root / "state"),
                        XDG_CONFIG_HOME=str(self.root / "config"))
        self.registry = self.root / "state" / "pimux" / "sessions.json"
        # Pi's settings come from HOME, the temporary root, not the user's.
        for key in ("TMUX", "TMUX_PANE", "PI_CODING_AGENT_DIR"):
            self.env.pop(key, None)
        # Stubs write what tests poll for whole, by renaming, so that a test
        # never reads a file half written. pimux calls tmux often, so its
        # stub is a shell script, which starts far faster than Python.
        self.executable("tmux", '''#!/bin/sh
case "$1" in
switch-client)
    exec python3 -c 'import json, os, sys
partial = os.path.join(os.environ["TEST_DIR"], "switch.json.%d" % os.getpid())
with open(partial, "w") as f:
    json.dump(sys.argv[1:], f)
os.replace(partial, os.path.join(os.environ["TEST_DIR"], "switch.json"))' "$@" ;;
new-session) [ -n "$FAIL_NEW" ] && exit 1 ;;
display-popup)
    # No client attaches; record what the popup would show.
    printf '%s\\037' "$@" > "$TEST_DIR/$1.args"
    exit 0 ;;
list-panes) [ -n "$FAIL_LIST_PANES" ] && exit 1 ;;
esac
exec "$REAL_TMUX" -S "$TEST_SOCKET" "$@"
''')
        # The dashboard asks for Pi's version once. Its naming call (pi --print)
        # records its arguments and answers with naming-reply when a test
        # writes one; otherwise it fails.
        # The stub publishes Pi's ID before protect, like session_start. An
        # empty next-id lets a test delay publication until the pane is live.
        (self.root / "next-id").write_text(self.first_id)
        self.executable("pi", '''#!/usr/bin/env python3
import json, os, signal, subprocess, sys, time, uuid
from pathlib import Path
root = Path(os.environ["TEST_DIR"])
if sys.argv[1:] == ["--version"]:
    print("1.2.3")
    sys.exit(0)
if "--print" in sys.argv:
    (root / "naming.json").write_text(json.dumps(sys.argv[1:]))
    time.sleep(1)
    if not (root / "naming-reply").exists():
        sys.exit(1)
    print((root / "naming-reply").read_text())
    sys.exit(0)
pane = os.environ["TMUX_PANE"]
if "--session" in sys.argv:
    pi_id = sys.argv[sys.argv.index("--session") + 1]
else:
    try:
        pi_id = (root / "next-id").read_text()
        (root / "next-id").unlink()
    except FileNotFoundError:
        pi_id = str(uuid.uuid4())
# Like the extension, a rename request (pimux rename) is a pane option and
# SIGUSR2, to the process ID published with the session's identity.
def rename(signum, frame):
    name = subprocess.run(["tmux", "show-option", "-pqv", "-t", pane, "@pimux_rename", ";",
                           "set-option", "-pu", "-t", pane, "@pimux_rename"], capture_output=True, text=True).stdout.strip()
    if name:
        subprocess.check_call(["tmux", "set-option", "-p", "-t", pane, "@agent_session", name])
        subprocess.call(["pimux", "protect", pane])
        with open(root / "renamed", "a") as f:
            f.write(name + "\\n")
signal.signal(signal.SIGUSR2, rename)
args = ["tmux", "set-option", "-p", "-t", pane, "@agent_name", "pi", ";",
        "set-option", "-p", "-t", pane, "@agent_pid", str(os.getpid())]
if pi_id:
    args += [";", "set-option", "-p", "-t", pane, "@agent_session_id", pi_id]
    if "--name" in sys.argv:
        args += [";", "set-option", "-p", "-t", pane, "@agent_session", sys.argv[sys.argv.index("--name") + 1]]
subprocess.check_call(args)
if pi_id:
    subprocess.check_call(["pimux", "protect", pane])
(root / f"pi.json.{os.getpid()}").write_text(json.dumps({"args": sys.argv[1:], "cwd": os.getcwd()}))
os.replace(root / f"pi.json.{os.getpid()}", root / "pi.json")
time.sleep(600)
''')
        # Never the real gh: pull requests come from gh.json when a test writes one.
        self.executable("gh", '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(os.environ["TEST_DIR"])
with open(root / "gh.log", "a") as f:
    f.write(json.dumps({"args": sys.argv[1:], "cwd": os.getcwd()}) + "\\n")
if not (root / "gh.json").exists():
    sys.exit("To get started with GitHub CLI, please run:  gh auth login")
print((root / "gh.json").read_text())
''')
        # Never the real worktrunk: wt -C <dir> switch|remove, mapped onto plain git worktrees.
        self.executable("wt", '''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
with open(Path(os.environ["TEST_DIR"]) / "wt.log", "a") as f:
    f.write(json.dumps(args) + "\\n")
directory, command, name = args[1], args[2], args[-1]
if command == "switch":
    base, path = args[args.index("--base") + 1], args[args.index("--path") + 1]
    subprocess.check_call(["git", "-C", directory, "worktree", "add", "-q", "-b", name, path, base])
elif command == "remove":
    force = ["--force"] if "--force" in args else []
    subprocess.check_call(["git", "-C", directory, "worktree", "remove", *force,
                           str(Path(directory) / ".worktrees" / name)])
''')
        # Never the real clove: a clone is a worktree at clones/<name>/<repo>, locked as clove does.
        self.executable("clove", '''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ["TEST_DIR"])
with open(root / "clove.log", "a") as f:
    f.write(json.dumps(args) + "\\n")
if args[0] == "-C":
    os.chdir(args[1])
    args = args[2:]
if args[:2] == ["hook", "check"]:
    print(json.dumps({"managed": bool(os.environ.get("CLOVE_MANAGED"))}))
    sys.exit(0)
common = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True)
main = Path(common.strip()).parent
registry = root / "clove.json"
clones = json.loads(registry.read_text()) if registry.exists() else []
if args == ["list", "--fast", "--json"]:
    print(json.dumps(clones))
    sys.exit(0)
name = args[-1]
if args[0] == "new":
    path = Path(os.environ.get("CLOVE_ROOT", root / "clones")) / name / main.name
    base = args[args.index("--base") + 1]
    subprocess.check_call(["git", "-C", str(main), "worktree", "add", "-q", "-b", name, str(path), base])
    subprocess.check_call(["git", "-C", str(main), "worktree", "lock", "--reason",
                           f"clove clone: remove it with `clove rm {name}` (git can't unmount or delete its disk image)", str(path)])
    clone = {"name": name, "path": str(path), "branch": name, "mounted": True, "id": "clone-" + name}
    registry.write_text(json.dumps([*clones, clone]))
    print(json.dumps(clone))
elif args[0] == "rm":
    clone, = [c for c in clones if c["name"] == name]
    path = clone["path"]
    force = ["--force"] if "--force" in args else []
    subprocess.check_call(["git", "-C", str(main), "worktree", "unlock", path])
    subprocess.check_call(["git", "-C", str(main), "worktree", "remove", *force, path])
    clones.remove(clone)
    registry.write_text(json.dumps(clones))
''')
        self.executable("fzf", '''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
root = Path(os.environ["TEST_DIR"])
if "--disabled" in sys.argv:
    # A line prompt (session name, stop/remove confirmation), not the list.
    (root / "name-fzf.json").write_text(json.dumps(sys.argv[1:]))
    def opt(name):  # the error pause has a footer but no prompt
        return next((a[len(name):] for a in sys.argv if a.startswith(name)), "")
    # The question lives in --header (folded to width); --prompt is just "> ".
    with open(root / "prompts", "a") as f:
        f.write(" ".join(opt("--header=").split()) + "\\n")
    with open(root / "footers", "a") as f:
        f.write(opt("--footer=") + "\\n")
    if os.environ.get("NEW_CANCEL"):
        sys.exit(130)
    print(os.environ["NEW_NAME"])
    # Like real fzf, an --expect key follows the query and returns 1 on the empty list.
    key = os.environ.get("PROMPT_KEY")
    if key and "--expect=" + key in sys.argv:
        print(key)
        sys.exit(1)
    sys.exit(0)
rows = sys.stdin.read()
(root / "rows").write_text(rows)
(root / "fzf.json").write_text(json.dumps(sys.argv[1:]))
count_file = root / "picker-count"
count = int(count_file.read_text()) + 1 if count_file.exists() else 1
count_file.write_text(str(count))
if os.environ.get("KEY_ONCE") and count > 1:
    sys.exit(130)
for row in rows.splitlines():
    if row.split("\x1f")[1] == os.environ.get("PICK"):
        print(os.environ.get("KEY", ""))
        print(row)
        sys.exit(0)
if "KEY" in os.environ:
    print(os.environ["KEY"])
    sys.exit(1)
sys.exit(130)
''')
        self.git("init", "-q", "-b", "main")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-qm", "initial", "--allow-empty")
        self.addCleanup(self.stop_tmux, self.socket)
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "origin",
                  "-c", str(self.repo), "sleep", "600")
        self.env["TMUX"] = f"{self.socket},0,0"
        self.env["TMUX_PANE"] = "%0"

    def stop_tmux(self, socket):
        """Kills a test's tmux server and every process under it, and waits
        for them, so that none writes in the temporary directory, as a Pi stub
        or a hook may, while it is removed. kill-server alone returns before
        the server has closed its panes."""
        result = subprocess.run([TMUX, "-S", socket, "display-message", "-p", "#{pid}"],
                                capture_output=True, text=True)
        if result.returncode != 0:
            return
        # Stopped first, a process can neither fork nor leave the tree while
        # it is collected.
        tree, found = set(), {int(result.stdout)}
        while found:
            for pid in found:
                try:
                    os.kill(pid, signal.SIGSTOP)
                except ProcessLookupError:
                    pass
            tree |= found
            listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=True)
            parents = dict(map(int, line.split()) for line in listing.stdout.splitlines())
            found = {pid for pid, ppid in parents.items() if ppid in tree} - tree
        for pid in tree:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        def alive(pid):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return True
        deadline = time.monotonic() + 10
        while any(alive(pid) for pid in tree):
            self.assertLess(time.monotonic(), deadline, "test processes did not exit")
            time.sleep(0.01)

    def executable(self, name, text):
        path = self.bin / name
        path.write_text(text)
        path.chmod(0o755)

    def git(self, *args, cwd=None):
        return subprocess.check_output(["git", "-C", str(cwd or self.repo), *args],
                                       env=self.git_env, text=True, stderr=subprocess.STDOUT).strip()

    def commit(self, message, cwd=None, date=None):
        when = ["--date=" + date] if date else []
        env = dict(self.git_env, GIT_COMMITTER_DATE=date) if date else self.git_env
        return subprocess.check_output(["git", "-C", str(cwd or self.repo),
                                        "-c", "user.name=Test", "-c", "user.email=test@example.com",
                                        "commit", "-qm", message, "--allow-empty", *when],
                                       env=env, text=True, stderr=subprocess.STDOUT).strip()

    def tmux(self, *args):
        return subprocess.check_output([TMUX, "-S", self.socket, *args], env=self.env,
                                       text=True, stderr=subprocess.STDOUT).strip()

    def run_script(self, script, name="", cwd=None, args=(), **env):
        # Keep the historical entrypoint names in the behaviour tests; only
        # this adapter changes while the implementation migrates to Go.
        commands = {
            "pimux.tmux": [str(PLUGIN / "tmux" / "pimux.tmux")],
            "pimux-list.sh": [str(BINARY), "list"],
            "pimux-new.sh": [str(BINARY), "new"],
            "pimux-action.sh": [str(BINARY), "action"],
            "pimux-status.sh": [str(BINARY), "status"],
        }
        return subprocess.run([*commands[script], *args], input=name + "\n",
                              cwd=cwd or self.repo, env=dict(self.env, NEW_NAME=name, **env),
                              text=True, capture_output=True, timeout=10)

    def worktree(self, name):
        return self.repo / ".worktrees" / name

    def action(self, action, target, answer="", **kwargs):
        return self.run_script("pimux-action.sh", answer, args=(action, str(target)), **kwargs)

    def create_task(self):
        result = self.run_script("pimux-new.sh", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        return self.tmux("list-panes", "-t", "=task", "-F", "#{pane_id}")

    def wait_for_pi(self):
        self.wait_until(lambda: (self.root / "pi.json").exists(), "Pi did not start")
        return json.loads((self.root / "pi.json").read_text())

    def stopped_task(self):
        pane = self.create_task()
        self.tmux("kill-pane", "-t", pane)
        (self.root / "pi.json").unlink()
        self.listed_ids()  # Reconcile the lock after closing a session externally.
        return self.worktree("task")

    def listed_ids(self, cwd=None):
        result = self.run_script("pimux-list.sh", cwd=cwd, args=("--rows",))
        self.assertEqual(result.returncode, 0, result.stderr)
        return [row.split(SEP)[1] for row in result.stdout.splitlines()]

    def assert_unchanged(self):
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(list((self.repo / ".worktrees").glob("*")), [])
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "origin")
        self.assertEqual(list(self.root.glob("pimux-list.*")), [])

    def test_create_from_subdirectory_and_current_head(self):
        nested = self.repo / "nested"
        nested.mkdir()
        (nested / "dirty").write_text("uncommitted")
        self.git("checkout", "-qb", "source")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-qm", "source commit", "--allow-empty")
        result = self.run_script("pimux-new.sh", "task-1@", cwd=nested)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("branch", "--show-current", cwd=self.worktree("task-1")), "task-1")
        self.assertEqual(self.git("rev-parse", "task-1"), self.git("rev-parse", "source"))
        self.assertTrue((nested / "dirty").exists())
        self.assertFalse((self.worktree("task-1") / "nested" / "dirty").exists())
        launched = self.wait_for_pi()
        self.assertEqual(launched, {"args": ["--name", "task-1"], "cwd": str(self.worktree("task-1"))})
        self.assertEqual(json.loads((self.root / "switch.json").read_text()),
                         ["switch-client", "-t", "=task-1"])

    def test_create_from_an_explicit_base_revision(self):
        first = self.git("rev-parse", "HEAD")
        self.commit("second")
        result = self.run_script("pimux-new.sh", "task@HEAD~1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "task"), first)
        # The base is not part of the name shared by branch, worktree, tmux
        # session and pi session.
        self.assertEqual(self.git("branch", "--show-current", cwd=self.worktree("task")), "task")
        self.assertEqual(self.wait_for_pi()["args"], ["--name", "task"])
        self.assertEqual(json.loads((self.root / "switch.json").read_text()),
                         ["switch-client", "-t", "=task"])

    def test_empty_base_revision_still_uses_head(self):
        self.commit("second")
        result = self.run_script("pimux-new.sh", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "task"), self.git("rev-parse", "HEAD"))

    def test_unknown_base_revision_does_not_mutate(self):
        for query in ("task@nope", "task@HEAD~9", "task@refs/heads/missing", "task@$(touch bad)"):
            with self.subTest(query=query):
                result = self.run_script("pimux-new.sh", query)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("unknown base revision", result.stderr)
                self.assertFalse((self.repo / "bad").exists())
                self.assert_unchanged()

    def exclude_file(self, repo=None):
        return Path(repo or self.repo, ".git", "info", "exclude")

    def test_worktrees_live_inside_the_repository_and_are_excluded(self):
        result = self.run_script("pimux-new.sh", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.worktree("task"), self.repo / ".worktrees" / "task")
        self.assertTrue((self.worktree("task") / ".git").exists())
        # Git would list the nested worktree as untracked without the exclude.
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")
        self.assertIn("!! .worktrees/task/",
                      self.git("status", "--porcelain", "--untracked-files=all", "--ignored"))
        self.assertIn("pimux: excluded /.worktrees/", result.stdout)
        self.assertEqual(self.exclude_file().read_text().count("/.worktrees/"), 1)

        # A second session finds the pattern already there.
        result = self.run_script("pimux-new.sh", "other@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.exclude_file().read_text().count("/.worktrees/"), 1)
        self.assertNotIn("excluded", result.stdout)
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")

    def test_exclude_keeps_existing_patterns(self):
        self.exclude_file().write_text("# custom\nbuild/")  # no trailing newline
        result = self.run_script("pimux-new.sh", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.exclude_file().read_text().splitlines(),
                         ["# custom", "build/", "/.worktrees/"])

    def test_exclude_from_a_linked_worktree_lands_in_the_main_repository(self):
        linked = self.root / "linked"
        self.git("worktree", "add", "-qb", "source", str(linked))
        result = self.run_script("pimux-new.sh", "task@", cwd=linked)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.worktree("task"), self.repo / ".worktrees" / "task")
        self.assertIn("/.worktrees/", self.exclude_file().read_text())
        self.assertEqual(self.git("status", "--porcelain", "--untracked-files=all"), "")

    def test_create_without_the_popup_from_an_argument(self):
        first = self.git("rev-parse", "HEAD")
        self.commit("second")
        result = self.run_script("pimux-new.sh", args=("task@HEAD~1",))
        self.assertEqual(result.returncode, 0, result.stderr)
        # No prompt: the name came from the command line.
        self.assertFalse((self.root / "name-fzf.json").exists())
        self.assertEqual(self.git("rev-parse", "task"), first)
        self.assertEqual(self.wait_for_pi()["args"], ["--name", "task"])
        self.assertEqual(json.loads((self.root / "switch.json").read_text()),
                         ["switch-client", "-t", "=task"])

    def test_create_outside_tmux_leaves_the_client_alone(self):
        result = self.run_script("pimux-new.sh", args=("task@",), TMUX="", TMUX_PANE="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "switch.json").exists())
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}").split("\n"),
                         ["origin", "task"])

    def test_creation_with_no_tmux_server_owns_the_default_socket_lock(self):
        # Use a real default socket in an isolated TMUX_TMPDIR, not the wrapper.
        (self.bin / "tmux").unlink()
        (self.bin / "tmux").symlink_to(TMUX)
        tmp = self.root / "default-tmux"
        tmp.mkdir()
        socket = tmp / f"tmux-{os.getuid()}" / "default"
        self.addCleanup(self.stop_tmux, str(socket))
        result = self.run_script("pimux-new.sh", args=("task@",), TMUX="", TMUX_PANE="", TMUX_TMPDIR=str(tmp))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        self.assertTrue((self.root / ".pi/agent/extensions/pimux/index.ts").is_file())
        self.assertIn("pimux", subprocess.check_output([TMUX, "-S", str(socket), "list-keys",
                                                       "-T", "prefix", "Left"], text=True))
        self.assertIn("locked pimux: " + str(socket), self.git("worktree", "list", "--porcelain"))
        pane = subprocess.check_output([TMUX, "-S", str(socket), "list-panes", "-a", "-F", "#{pane_id}"], text=True).strip()
        subprocess.check_call([TMUX, "-S", str(socket), "set-option", "-p", "-t", pane, "@agent_state", "done"])
        result = self.action("remove", pane, "task", TMUX=f"{socket},0,0", TMUX_PANE=pane)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(self.worktree("task").exists())

    def test_create_rejects_extra_arguments(self):
        result = self.run_script("pimux-new.sh", args=("task", "extra"))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("usage:", result.stderr)
        self.assert_unchanged()

    def test_create_from_linked_worktree_uses_same_parent(self):
        linked = self.root / "linked"
        self.git("worktree", "add", "-qb", "source", str(linked))
        result = self.run_script("pimux-new.sh", "task@", cwd=linked)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.worktree("task") / ".git").is_file())

    def test_invalid_names_do_not_mutate(self):
        # HEAD is a valid session name, but not a branch's.
        names = ("", "bad name", "../escape", "topic/task", "-option", "a.b", "a:b", "$(touch bad)")
        for query in (*names, *(name + "@" for name in names), "HEAD@"):
            with self.subTest(query=query):
                result = self.run_script("pimux-new.sh", query)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assert_unchanged()
                self.assertFalse((self.root / "pi.json").exists())

    def test_non_repository_does_not_mutate(self):
        result = self.run_script("pimux-new.sh", "task@", cwd=self.root)
        self.assertNotEqual(result.returncode, 0)
        self.assert_unchanged()

    def test_existing_branch_is_not_reused(self):
        self.git("branch", "task")
        result = self.run_script("pimux-new.sh", "task@")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.worktree("task").exists())
        self.assertFalse((self.root / "pi.json").exists())
        self.assertIn("branch already exists", result.stderr)

    def test_existing_directory_is_not_overwritten(self):
        self.worktree("task").mkdir(parents=True)
        marker = self.worktree("task") / "keep"
        marker.write_text("keep")
        result = self.run_script("pimux-new.sh", "task@")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(marker.read_text(), "keep")
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")

    def test_dangling_symlink_is_not_overwritten(self):
        self.worktree("task").parent.mkdir()
        self.worktree("task").symlink_to(self.root / "missing")
        result = self.run_script("pimux-new.sh", "task@")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.worktree("task").is_symlink())
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")

    def test_tmux_name_prefix_is_not_a_collision(self):
        self.tmux("new-session", "-d", "-s", "task-long", "sleep", "600")
        result = self.run_script("pimux-new.sh", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.worktree("task").exists())
        self.wait_for_pi()

    def test_existing_tmux_session_is_not_reused(self):
        result = self.run_script("pimux-new.sh", "origin@")
        self.assertNotEqual(result.returncode, 0)
        self.assert_unchanged()

    def assert_no_worktree(self):
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertFalse((self.repo / ".worktrees").exists())

    def test_a_bare_name_starts_pi_in_the_main_checkout_without_a_worktree(self):
        nested = self.repo / "nested"
        nested.mkdir()
        linked = self.root / "linked"
        self.git("worktree", "add", "-qb", "source", str(linked))
        for cwd, name, pi_id in ((nested, "notes", self.first_id), (linked, "more", self.second_id)):
            with self.subTest(cwd=cwd):
                (self.root / "next-id").write_text(pi_id)
                (self.root / "pi.json").unlink(missing_ok=True)
                result = self.run_script("pimux-new.sh", args=(name,), cwd=cwd)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("(no worktree)", result.stdout)
                self.assertEqual(self.wait_for_pi(), {"args": ["--name", name], "cwd": str(self.repo)})
                self.assertEqual(self.switched(), ["switch-client", "-t", "=" + name])
                self.assertEqual(self.tmux("display-message", "-p", "-t", "=" + name + ":", "#{pane_current_path}"),
                                 str(self.repo))
                self.assertEqual(self.tmux("show-option", "-qv", "-t", "=" + name + ":", "@pimux_workspace"), "")
                entry = self.registered()["pi:" + pi_id]
                self.assertEqual({key: entry.get(key) for key in ("path", "main", "manual", "pi_name", "tmux_name", "owner")},
                                 {"path": str(self.repo), "main": str(self.repo), "manual": True, "pi_name": name,
                                  "tmux_name": name, "owner": None})
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main\nsource")
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 2)
        self.assertFalse((self.repo / ".worktrees").exists())
        # Two sessions in one checkout stay two rows, by Pi ID.
        panes = {self.tmux("list-panes", "-t", "=" + name, "-F", "#{pane_id}") for name in ("notes", "more")}
        self.assertCountEqual(self.listed_ids(), panes)

    def test_a_bare_name_works_outside_git(self):
        plain = self.root / "plain dir"
        plain.mkdir()
        result = self.run_script("pimux-new.sh", args=("notes",), cwd=plain)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--name", "notes"], "cwd": str(plain)})
        entry = self.registered()["pi:" + self.first_id]
        self.assertEqual((entry["path"], entry["main"], entry["manual"]), (str(plain), str(plain), True))

    def test_a_bare_name_refuses_a_taken_name(self):
        result = self.run_script("pimux-new.sh", args=("origin",))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tmux session already exists: origin", result.stderr)
        self.assert_unchanged()
        self.assertFalse((self.root / "pi.json").exists())
        # A stopped session would take its name back on resume.
        result = self.run_script("pimux-new.sh", args=("notes",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        self.tmux("kill-session", "-t", "=notes")
        (self.root / "pi.json").unlink()
        result = self.run_script("pimux-new.sh", args=("notes",))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("a saved session already uses the tmux name notes", result.stderr)
        self.assertFalse((self.root / "pi.json").exists())

    def test_a_session_without_a_worktree_is_forgotten_and_its_files_kept(self):
        (self.repo / "keep").write_text("keep")
        result = self.run_script("pimux-new.sh", args=("notes",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        pane = self.tmux("list-panes", "-t", "=notes", "-F", "#{pane_id}")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        result = self.action("remove", pane, "y")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.registered(), {})
        self.assertNotIn("notes", self.tmux("list-sessions", "-F", "#{session_name}").split())
        self.assertEqual((self.repo / "keep").read_text(), "keep")
        self.assert_no_worktree()
        self.assertEqual(self.listed_ids(), [])

    def test_list_ctrl_n_takes_a_bare_name(self):
        result = self.run_script("pimux-list.sh", "notes", KEY="ctrl-n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--ghost=name (no worktree), name@ or name@base (worktree)",
                      json.loads((self.root / "name-fzf.json").read_text()))
        self.assertEqual(self.wait_for_pi(), {"args": ["--name", "notes"], "cwd": str(self.repo)})
        self.assert_no_worktree()

    def write_hook(self, body, executable=True):
        hook = self.repo / ".pi" / "worktree-setup"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/usr/bin/env bash\n" + body)
        if executable:
            hook.chmod(0o755)
        return hook

    def test_setup_hook_runs_in_new_worktree_with_source_argument(self):
        (self.repo / ".env").write_text("SECRET=1")
        self.write_hook('printf "%s\\n%s\\n" "$PWD" "$1" > hook-ran; cp "$1/.env" .env\n')
        # From a linked worktree too: the hook and its argument use the main worktree.
        linked = self.root / "linked"
        self.git("worktree", "add", "-qb", "source", str(linked))
        result = self.run_script("pimux-new.sh", "task@", cwd=linked)
        self.assertEqual(result.returncode, 0, result.stderr)
        workspace = self.worktree("task")
        self.assertEqual((workspace / "hook-ran").read_text().splitlines(), [str(workspace), str(self.repo)])
        self.assertEqual((workspace / ".env").read_text(), "SECRET=1")
        # Ran before pi so the session starts in a usable tree.
        self.assertEqual(self.wait_for_pi()["cwd"], str(workspace))

    def test_setup_hook_preserves_stdin_and_shebangless_bash_support(self):
        hook = self.write_hook("")
        hook.write_text('read -r answer\nprintf "%s\\n%s\\n" "$answer" "$1" > hook-input\n')
        result = self.run_script("pimux-new.sh", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.worktree("task") / "hook-input").read_text().splitlines(),
                         ["task@", str(self.repo)])

    def test_setup_hook_failure_keeps_worktree_and_is_reported(self):
        self.write_hook("echo 'npm install exploded' >&2; exit 1\n")
        result = self.run_script("pimux-new.sh", "task@")
        self.assertEqual(result.returncode, 2)
        self.assertIn("npm install exploded", result.stderr)
        self.assertIn("setup hook failed", result.stderr)
        self.assertTrue(self.worktree("task").exists())
        self.assertIn("task", self.git("branch", "--format=%(refname:short)"))
        # Still starts pi and switches: the code is intact, only setup needs attention.
        self.assertEqual(self.wait_for_pi()["args"], ["--name", "task"])
        self.assertTrue((self.root / "switch.json").exists())

    def test_setup_hook_failure_pauses_then_closes_not_back_to_list(self):
        # You already switched to the new session, so the popup must not
        # reappear over it: show the message, then close (exit 0).
        self.write_hook("exit 1\n")
        result = self.run_script("pimux-list.sh", "task@", KEY="ctrl-n", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "picker-count").read_text(), "1")
        self.assertTrue(self.worktree("task").exists())
        # The pause is an fzf prompt so Esc works, and its footer says close.
        self.assertEqual(self.footers()[-1], "enter/esc close")

    def test_non_executable_or_missing_hook_is_ignored(self):
        self.write_hook("touch hook-ran\n", executable=False)
        result = self.run_script("pimux-new.sh", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.worktree("task") / "hook-ran").exists())

    def test_tmux_creation_failure_rolls_back_worktree_and_branch(self):
        result = self.run_script("pimux-new.sh", "task@", FAIL_NEW="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.worktree("task").exists())
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)

    def test_creation_rollback_keeps_a_workspace_used_by_a_setup_hook(self):
        self.write_hook('pane=$(tmux new-window -d -P -F "#{pane_id}" -c "$PWD" sleep 600)\n'
                        'tmux set-option -p -t "$pane" @agent_name pi\n')
        result = self.run_script("pimux-new.sh", "task@", FAIL_NEW="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(self.worktree("task").exists())
        self.assertIn("task", self.git("branch", "--format=%(refname:short)"))
        self.assert_git_removal_blocked(self.worktree("task"))

    def leave_task_as_shell(self):
        pane = self.create_task()
        session = self.tmux("display-message", "-p", "-t", pane, "#{session_id}")
        self.tmux("respawn-pane", "-k", "-t", pane, "-c", str(self.root), "sleep", "600")
        for option in ("@agent_name", "@agent_state", "@agent_session", "@agent_since", "@agent_session_id", "@pimux_agent_workspace"):
            self.tmux("set-option", "-pu", "-t", pane, option)
        return session, pane

    def assert_git_removal_blocked(self, workspace):
        result = subprocess.run(["git", "-C", str(self.repo), "worktree", "remove", str(workspace)],
                                env=self.git_env, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("locked", result.stderr)
        self.assertTrue(workspace.exists())

    def test_shell_only_sessions_stay_listed_after_changing_directory_and_name(self):
        session, pane = self.leave_task_as_shell()
        # Neither pane's cwd points at the project any more.
        self.tmux("respawn-pane", "-k", "-t", "%0", "-c", str(self.root), "sleep", "600")
        self.tmux("rename-session", "-t", session, "renamed")
        self.assertCountEqual(self.listed_ids(cwd=self.root), [session, "pi:" + self.first_id])
        row, = [row for row in self.rows_text() if "session" in row]
        self.assertIn("renamed", row)
        self.assertIn("session", row)
        self.assertIn("repo with", row)
        self.assertEqual(self.tmux("show-option", "-qv", "-t", session, "@pimux_workspace"),
                         str(self.worktree("task")))

        (self.root / "pi.json").unlink()
        (self.root / "switch.json").unlink()
        result = self.run_script("pimux-list.sh", cwd=self.root, PICK=session)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.root / "switch.json").read_text()), ["switch-client", "-t", session])
        self.assertFalse((self.root / "pi.json").exists(), "Enter started another Pi")
        self.assertEqual(self.tmux("list-panes", "-s", "-t", session, "-F", "#{pane_id}"), pane)

    def test_shell_session_shortcuts_use_the_recorded_workspace(self):
        session, _ = self.leave_task_as_shell()
        result = self.run_script("pimux-list.sh", PICK=session, KEY="ctrl-o")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux("display-message", "-p", "-t", session + ":", "#{pane_current_path}"),
                         str(self.worktree("task")))
        self.assertCountEqual(self.listed_ids(), [session, "pi:" + self.first_id])  # One session row, not one per shell.
        result = self.action("stop", session, "y")
        self.assertIn("close the tmux session", result.stderr)

    def test_resume_reuses_an_associated_session_after_rename_and_cd(self):
        session, _ = self.leave_task_as_shell()
        self.tmux("rename-session", "-t", session, "renamed")
        (self.root / "pi.json").unlink()
        result = self.action("resume", self.session_target(self.worktree("task")))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi()["args"], ["--session", self.first_id, "--name", "task"])
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}").splitlines(), ["origin", "renamed"])

    def test_existing_shell_sessions_are_adopted_from_the_managed_convention(self):
        workspace = self.stopped_task()
        self.tmux("new-session", "-d", "-s", "task", "-c", str(workspace), "sleep", "600")
        session = self.tmux("display-message", "-p", "-t", "=task:", "#{session_id}")
        self.assertCountEqual(self.listed_ids(), [session, "pi:" + self.first_id])
        self.assertEqual(self.tmux("show-option", "-qv", "-t", session, "@pimux_workspace"), str(workspace))
        self.assert_git_removal_blocked(workspace)

    def test_session_association_blocks_removal_even_when_all_panes_move_away(self):
        session, _ = self.leave_task_as_shell()
        workspace = self.worktree("task")
        self.assert_git_removal_blocked(workspace)
        for target in (session, workspace):
            with self.subTest(target=target):
                result = self.action("remove", target, "task")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("in use", result.stderr)
        # The recorded project also participates in scope, not just pane cwds.
        scope = self.root / "scope"
        scope.write_text(str(self.repo))
        result = self.run_script("pimux-list.sh", args=("--rows",), PIMUX_SCOPE_FILE=str(scope))
        self.assertCountEqual([r.split(SEP)[1] for r in result.stdout.splitlines()], [session, "pi:" + self.first_id])

    def test_git_worktree_remove_is_blocked_while_pi_is_running_or_done(self):
        pane = self.create_task()
        self.assert_git_removal_blocked(self.worktree("task"))
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        self.assert_git_removal_blocked(self.worktree("task"))
        # The approved Ctrl-D flow can release its own lock and finish cleanup.
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(self.worktree("task").exists())

    def test_list_refresh_releases_locks_after_external_session_closure(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        self.tmux("kill-pane", "-t", pane)
        self.assert_git_removal_blocked(workspace)  # Conservative until reconciled.
        self.assertEqual(self.listed_ids(), [self.session_target(workspace)])
        self.git("worktree", "remove", str(workspace))
        self.assertFalse(workspace.exists())

    def test_refresh_restores_protection_if_a_live_worktree_is_unlocked(self):
        session, _ = self.leave_task_as_shell()
        self.git("worktree", "unlock", str(self.worktree("task")))
        self.assertCountEqual(self.listed_ids(), [session, "pi:" + self.first_id])
        self.assert_git_removal_blocked(self.worktree("task"))

    def test_another_tmux_servers_lock_is_never_cleared(self):
        workspace = self.stopped_task()
        self.git("worktree", "lock", "--reason", "pimux: /other/socket", str(workspace))
        self.assertEqual(self.listed_ids(), [self.session_target(workspace)])
        self.assertIn("locked", self.rows_text()[0])
        self.assertIn("locked pimux: /other/socket", self.git("worktree", "list", "--porcelain"))
        result = self.action("remove", workspace, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("locked", result.stderr)

    def test_existing_manual_pi_is_protected_when_discovered(self):
        workspace = self.root / "existing-manual"
        self.git("worktree", "add", "-qb", "manual", str(workspace))
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c", str(workspace), "sleep", "600")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.assertEqual(self.listed_ids(), [pane])
        self.assert_git_removal_blocked(workspace)

    def test_cancelled_removal_restores_the_lock(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        real_git = shutil.which("git")
        self.executable("git", f'''#!/usr/bin/env python3
import os, signal, sys, time
if "worktree" in sys.argv and "remove" in sys.argv:
    os.kill(os.getppid(), signal.SIGTERM)
    time.sleep(600)
os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])
''')
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assert_git_removal_blocked(self.worktree("task"))
        session = self.tmux("display-message", "-p", "-t", pane, "#{session_id}")
        self.assertCountEqual(self.listed_ids(), [session, "pi:" + self.first_id])

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_embedded_extension_saves_manual_pi_on_session_start_without_a_list(self):
        if subprocess.check_output(["node", "-p", "process.features.typescript"], text=True).strip() not in ("strip", "transform"):
            self.skipTest("requires Node.js with TypeScript support")
        result = self.pimux("init")  # extract the binary's extension into the isolated HOME
        self.assertEqual(result.returncode, 0, result.stderr)
        pane = self.tmux("new-session", "-d", "-s", "review", "-P", "-F", "#{pane_id}", "-c", str(self.repo), "sleep", "600")
        session = self.tmux("display-message", "-p", "-t", pane, "#{session_id}")
        script = '''
import extension from "./.pi/agent/extensions/pimux/index.ts";
const handlers = {};
extension({on: (event, fn) => handlers[event] = fn, events: {on() {}}});
await handlers.session_start({}, {sessionManager: {getSessionName: () => "Main review", getSessionId: () => "pi-main"}});
'''
        for attempt in range(2):
            result = subprocess.run(["node", "--input-type=module", "-e", script], cwd=self.root,
                                    env=dict(self.env, TMUX_PANE=pane), capture_output=True, text=True, timeout=10)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(self.registered(), {"pi:pi-main": {
                "path": str(self.repo), "main": str(self.repo), "branch": "main", "manual": True, "name": "", "clone": False,
                "pane": self.handle(pane), "tmux_name": "review", "tmux_id": session, "pi_name": "Main review", "pi_id": "pi-main"}})
            if attempt == 0:
                modified = self.registry.stat().st_mtime_ns
        self.assertEqual(self.registry.stat().st_mtime_ns, modified)
        self.assertEqual(self.tmux("show-option", "-qv", "-t", session, "@pimux_workspace"), "")
        self.tmux("kill-pane", "-t", pane)
        self.assertEqual(self.listed_ids(), ["pi:pi-main"])
        self.assertEqual(self.action("resume", "pi:pi-main").returncode, 0)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", "pi-main", "--name", "Main review"], "cwd": str(self.repo)})

    def test_protect_outside_git_remembers_only_pi_and_release_keeps_the_session(self):
        self.assertEqual(self.pimux("protect", "%0").returncode, 0)
        self.assertEqual(self.registered(), {})  # an ordinary shell
        pane = self.tmux("new-session", "-d", "-s", "notes", "-P", "-F", "#{pane_id}", "-c", str(self.root), "sleep", "600")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", "pi-notes")
        self.assertEqual(self.pimux("protect", pane).returncode, 0)
        self.assertEqual(self.registered()["pi:pi-notes"]["pi_id"], "pi-notes")
        self.tmux("set-option", "-pu", "-t", pane, "@agent_name")
        self.assertEqual(self.pimux("release", pane).returncode, 0)
        self.assertEqual(self.listed_ids(), ["pi:pi-notes"])

    def test_startup_protects_despite_a_broken_registry(self):
        workspace = self.root / "manual"
        self.git("worktree", "add", "-qb", "manual", str(workspace))
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c", str(workspace), "sleep", "600")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.registry.parent.mkdir(parents=True)
        self.registry.write_text("{broken")
        result = self.pimux("protect", pane)
        self.assertIn("sessions.json", result.stderr)
        self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, "@pimux_agent_workspace"), str(workspace))
        self.assert_git_removal_blocked(workspace)

    def test_startup_saves_despite_a_failed_worktree_lock(self):
        workspace = self.root / "manual"
        self.git("worktree", "add", "-qb", "manual", str(workspace))
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c", str(workspace), "sleep", "600")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", "pi-manual")
        self.executable("git", f'''#!/bin/sh
if [ "$3 $4" = "worktree lock" ]; then echo 'lock failed' >&2; exit 1; fi
exec {shlex.quote(shutil.which("git"))} "$@"
''')
        result = self.pimux("protect", pane)
        self.assertIn("lock failed", result.stderr)
        self.assertEqual(self.registered()["pi:pi-manual"]["pi_id"], "pi-manual")

    def test_manually_started_pi_protects_an_unmanaged_linked_worktree(self):
        workspace = self.root / "manual"
        self.git("worktree", "add", "-qb", "manual", str(workspace))
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c", str(workspace), "sleep", "600")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", self.first_id)
        result = subprocess.run([str(BINARY), "protect", pane], cwd=self.repo, env=self.env,
                                text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, "@pimux_agent_workspace"), str(workspace))
        self.assert_git_removal_blocked(workspace)
        self.assertEqual(self.registered()[self.session_target(workspace)]["main"], str(self.repo))
        self.tmux("kill-pane", "-t", pane)
        self.assertEqual(self.listed_ids(), [self.session_target(workspace)])
        self.git("worktree", "remove", str(workspace))
        self.assertEqual(self.listed_ids(), [])

    def test_manual_pi_release_keeps_other_users_protected_and_is_idempotent(self):
        workspace = self.root / "manual"
        self.git("worktree", "add", "-qb", "manual", str(workspace))
        panes = [self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c", str(workspace), "sleep", "600")
                 for _ in range(2)]
        for pane in panes:
            self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
            result = subprocess.run([str(BINARY), "protect", pane], cwd=self.repo, env=self.env,
                                    text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        for i, pane in enumerate(panes):
            self.tmux("respawn-pane", "-k", "-t", pane, "-c", str(self.root), "sleep", "600")
            self.tmux("set-option", "-pu", "-t", pane, "@agent_name")
            for _ in range(2):
                result = subprocess.run([str(BINARY), "release", pane], cwd=self.repo, env=self.env,
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, "@pimux_agent_workspace"), "")
            if i == 0:
                self.assert_git_removal_blocked(workspace)
        self.git("worktree", "remove", str(workspace))

    def test_remove_done_refuses_other_session_panes_even_outside_the_workspace(self):
        pane = self.create_task()
        session = self.tmux("display-message", "-p", "-t", pane, "#{session_id}")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        self.tmux("new-window", "-d", "-t", session + ":", "-c", str(self.root), "sleep", "600")
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("in use", result.stderr)
        self.assertIn(pane, self.listed_ids())
        self.assert_git_removal_blocked(self.worktree("task"))

    def test_remove_done_rechecks_session_associations_after_confirmation(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        self.executable("fzf", '''#!/usr/bin/env python3
import os, subprocess
subprocess.check_call(["tmux", "new-window", "-d", "-t", "=task:", "-c", os.environ["TEST_DIR"], "sleep", "600"])
print("task")
''')
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("in use", result.stderr)
        self.assertIn(pane, self.listed_ids())

    def wait_until(self, predicate, message, timeout=5):
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                self.fail(message)
            time.sleep(0.02)

    def test_setup_hook_pwd_tracks_its_worktree_with_filtered_environment(self):
        hook = self.repo / ".pi" / "worktree-setup"
        hook.parent.mkdir()
        hook.write_text('''#!/usr/bin/env python3
import json, os
from pathlib import Path
Path(os.environ["TEST_DIR"], "hook-context.json").write_text(json.dumps({"cwd": os.getcwd(), "pwd": os.environ["PWD"]}))
''')
        hook.chmod(0o755)
        result = self.run_script("pimux-new.sh", "plain@")
        self.assertEqual(result.returncode, 0, result.stderr)
        context = json.loads((self.root / "hook-context.json").read_text())
        self.assertEqual(context, {"cwd": str(self.worktree("plain")), "pwd": str(self.worktree("plain"))})

    def test_init_binds_the_popup_and_no_sidebar(self):
        result = self.run_script("pimux.tmux")
        self.assertEqual(result.returncode, 0, result.stderr)
        bindings = self.tmux("list-keys", "-T", "prefix").splitlines()
        self.assertTrue(any(line.split()[3] == "a" and "display-popup" in line for line in bindings))
        self.assertFalse(any("sidebar" in line for line in bindings))
        result = self.pimux("sidebar")
        self.assertEqual(result.returncode, 1)
        self.assertIn("usage:", result.stderr)

    def test_list_only_pi_and_jump_to_selected_pane(self):
        self.tmux("set-option", "-p", "-t", "%0", "@agent_state", "wait")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "claude")
        pi_pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "sleep", "600")
        self.tmux("set-option", "-p", "-t", pi_pane, "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", pi_pane, "@agent_session", "my task")
        result = self.run_script("pimux-list.sh", PICK=pi_pane)
        self.assertEqual(result.returncode, 0, result.stderr)
        rows = (self.root / "rows").read_text().splitlines()
        self.assertEqual([r.split(SEP)[1] for r in rows], [pi_pane])
        self.assertIn("my task", rows[0])
        self.assertTrue((self.root / "switch.json").exists())
        self.assertEqual(self.tmux("display-message", "-p", "#{pane_id}"), pi_pane)

    def test_empty_list_can_create(self):
        result = self.run_script("pimux-list.sh", "task@", KEY="ctrl-n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "rows").read_text(), "")
        self.assertTrue(self.worktree("task").exists())

    def test_ctrl_n_ignores_the_selected_row(self):
        pane = self.create_task()
        result = self.run_script("pimux-list.sh", "another@", PICK=pane, KEY="ctrl-n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.worktree("another").exists())
        self.assertTrue(self.worktree("task").exists())

    def test_escape_from_name_prompt_returns_to_list(self):
        result = self.run_script("pimux-list.sh", KEY="ctrl-n", KEY_ONCE="1", NEW_CANCEL="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "picker-count").read_text(), "2")
        self.assert_unchanged()

    def test_name_prompt_uses_escape_to_cancel(self):
        result = self.run_script("pimux-new.sh", "unfinished@", NEW_CANCEL="1")
        self.assertEqual(result.returncode, 130, result.stderr)
        args = json.loads((self.root / "name-fzf.json").read_text())
        self.assertIn("--footer=enter create · esc back", args)
        self.assertIn("--bind=enter:transform:if [ -n {q} ]; then echo accept-or-print-query; fi", args)
        self.assertFalse(any("blank to cancel" in arg for arg in args))
        self.assert_unchanged()

    def test_other_shortcuts_without_selection_do_not_mutate(self):
        for key in ("", "ctrl-o", "ctrl-x", "ctrl-d"):
            with self.subTest(key=key):
                result = self.run_script("pimux-list.sh", KEY=key)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assert_unchanged()

    def test_cancel_list_does_not_mutate(self):
        result = self.run_script("pimux-list.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assert_unchanged()

    def test_binding_opens_in_current_directory_without_empty_guard(self):
        result = self.run_script("pimux.tmux")
        self.assertEqual(result.returncode, 0, result.stderr)
        binding = next(line for line in self.tmux("list-keys", "-T", "prefix").splitlines()
                       if line.split()[3] == "a")
        self.assertIn("display-popup", binding)
        self.assertIn('-d "#{pane_current_path}"', binding)
        self.assertNotIn("if-shell", binding)

    def test_status_icons_match_list(self):
        options = ("window-status-format", "window-status-current-format")
        for option in options:
            self.tmux("set-option", "-g", option, "#{pimux}")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        self.run_script("pimux.tmux")
        for state, icon, ansi, style in (
            ("wait", "◆", "1;38;2;234;105;98", "#[fg=#FB4934]#[bold]"),
            ("busy", "◌", "38;2;216;166;87", "#[fg=#FABD2F]"),
            ("done", "✤", "38;2;169;182;101", "#[fg=#B8BB26]"),
            ("", "▢", "38;2;169;182;101", "#[fg=#B8BB26]"),
        ):
            with self.subTest(state=state):
                self.tmux("set-option", "-p", "-t", "%0", "@agent_state", state)
                result = self.run_script("pimux-list.sh")
                self.assertEqual(result.returncode, 0, result.stderr)
                rows = (self.root / "rows").read_text().splitlines()
                self.assertIn(f"\x1b[{ansi}m{icon}\x1b[0m ", rows[0])
                self.assertNotIn(f"({icon})", rows[0])
                self.assertEqual(len(rows), 1)
                for option in options:
                    with self.subTest(option=option):
                        status = self.tmux("display-message", "-p", f"#{{E:{option}}}tab")
                        self.assertNotIn(f"({icon})", status)
                        self.assertEqual(status, f"{style}{icon}#[default] tab")

    def test_fresh_pi_session_shows_idle_but_shells_and_dead_panes_do_not(self):
        options = ("window-status-format", "window-status-current-format")
        for option in options:
            self.tmux("set-option", "-g", option, "#{pimux}tab")
        self.tmux("set-option", "-w", "remain-on-exit", "on")
        self.run_script("pimux.tmux")
        for agent, dead, expected in (("", False, "tab"), ("claude", False, "tab"),
                                      ("pi", False, "#[fg=#B8BB26]▢#[default] tab"),
                                      ("pi", True, "tab")):
            with self.subTest(agent=agent, dead=dead):
                self.tmux("set-option", "-p", "-t", "%0", "@agent_name", agent)
                if dead:
                    self.tmux("respawn-pane", "-k", "-t", "%0", "false")
                    for _ in range(100):
                        if self.tmux("display-message", "-p", "-t", "%0", "#{pane_dead}") == "1":
                            break
                        time.sleep(0.02)
                    self.assertEqual(self.tmux("display-message", "-p", "#{pane_dead}"), "1")
                for option in options:
                    self.assertEqual(self.tmux("display-message", "-p", f"#{{E:{option}}}"), expected)

    def test_list_sets_up_stock_tmux_once_without_markers(self):
        options = ("window-status-format", "window-status-current-format", "status-right")
        before = {key: self.tmux("show-option", "-gqv", key) for key in options}
        self.tmux("rename-window", "pi")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_state", "busy")
        result = self.pimux("list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("run-shell", self.tmux("list-keys", "-T", "prefix", "Left"))
        self.assertIn("display-popup", self.tmux("list-keys", "-T", "prefix", "a"))
        self.assertTrue((self.root / ".pi/agent/extensions/pimux/index.ts").is_file())
        self.assertFalse((self.root / ".tmux.conf").exists())
        after = {key: self.tmux("show-option", "-gqv", key) for key in options}
        for option in options:
            self.assertTrue(after[option].endswith(before[option]))
        self.assertEqual(after["status-right"].count(" status)"), 1)
        result = self.pimux("init")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(after, {key: self.tmux("show-option", "-gqv", key) for key in options})
        for option in options[:2]:
            status = self.tmux("display-message", "-p", f"#{{E:{option}}}")
            self.assertTrue(status.startswith("#[fg=#FABD2F]◌#[default] 0:pi"), status)

    def test_init_upgrades_note_less_bindings_from_older_builds(self):
        # Older builds bound these without a note; a bare pimux is the user's own.
        old = f"'{BINARY}'"
        self.tmux("bind-key", "Left", "run-shell", "-b", f"TMUX_PANE='#{{pane_id}}' {old}")
        self.tmux("bind-key", "a", "display-popup", "-E", f"{old} list")
        self.tmux("bind-key", "b", "run-shell", "pimux")
        result = self.pimux("init")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(" toggle", self.tmux("list-keys", "-T", "prefix", "Left"))
        self.assertIn("pimux", self.tmux("list-keys", "-N", "-T", "prefix", "a"))
        self.tmux("unbind-key", "Left")
        self.tmux("bind-key", "Left", "run-shell", "pimux")
        result = self.pimux("init")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("toggle", self.tmux("list-keys", "-T", "prefix", "Left"))

    def test_setup_fast_path_and_binary_change_preserve_user_formats(self):
        binary = self.root / "standalone"
        shutil.copy2(BINARY, binary)
        self.tmux("rename-window", "title")
        self.tmux("set-option", "-g", "window-status-format", "before #{pimux}#W")
        self.tmux("set-option", "-g", "window-status-current-format", "#I:#W no marker")
        self.tmux("set-option", "-g", "status-right", "L#{pimux_blocked}R")
        self.tmux("set-option", "-p", "@agent_name", "pi")
        self.tmux("bind-key", "Left", "display-message", "mine")

        def launch():
            result = subprocess.run([str(binary), "--fzf"], cwd=self.repo, env=self.env,
                                    capture_output=True, text=True, timeout=10)
            self.assertEqual((result.returncode, result.stderr), (0, ""))

        launch()
        # Emulate a change in tmux.conf. An unchanged binary skips reinitialization.
        self.tmux("set-option", "-g", "@pimux-idle-icon", "X")
        self.tmux("set-option", "-ag", "window-status-format", " after")
        launch()
        self.assertIn("▢", self.tmux("display-message", "-p", "#{E:window-status-format}"))
        os.utime(binary, (1, 1))
        launch()
        self.assertEqual(self.tmux("display-message", "-p", "#{E:window-status-format}"),
                         "before #[fg=#B8BB26]X#[default] title after")
        self.assertEqual(self.tmux("show-option", "-gqv", "window-status-current-format"), "#I:#W no marker")
        self.assertIn("mine", self.tmux("list-keys", "-T", "prefix", "Left"))
        # Moving the binary also updates existing commands without a config reload.
        binary = binary.rename(self.root / "moved")
        launch()
        self.assertEqual(self.tmux("show-option", "-gqv", "status-right"), f"L#('{binary}' status)R")
        self.assertIn(str(binary), self.tmux("list-keys", "-T", "prefix", "a"))
        self.assertEqual(self.tmux("show-option", "-gqv", "@pimux_binary"), str(binary))

    def test_setup_repairs_only_changed_pi_files_in_custom_dir(self):
        agent = self.root / "my agent"
        extensions = agent / "extensions"
        target = extensions / "pimux"
        target.mkdir(parents=True)
        (target / "index.ts").write_text("old version")
        unrelated = extensions / "tmux.ts"
        unrelated.write_text("// unrelated extension")
        files = ("index.ts", "lib/notify.ts", "lib/tmux-agent-state.ts")
        result = self.pimux("init", PI_CODING_AGENT_DIR=str(agent))
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in files:
            self.assertEqual((target / name).read_bytes(), (PLUGIN / "pi" / name).read_bytes())
            os.utime(target / name, (1, 1))
        stale = target / "lib/notify.ts"
        stale.write_text("old version")
        (target / "lib/tmux-agent-state.ts").unlink()
        with stale.open() as original:
            result = self.pimux("list", PI_CODING_AGENT_DIR=str(agent))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(original.read(), "old version")  # replaced, not overwritten in place
        for name in files:
            self.assertEqual((target / name).read_bytes(), (PLUGIN / "pi" / name).read_bytes())
        self.assertCountEqual((str(p.relative_to(target)) for p in target.rglob("*") if p.is_file()), files)
        self.assertEqual((target / "index.ts").stat().st_mtime, 1)
        self.assertEqual(unrelated.read_text(), "// unrelated extension")
        self.assertFalse((self.root / ".pi").exists())

    def test_hot_commands_do_not_run_setup(self):
        snapshot, scope = self.root / "snapshot", self.root / "scope"
        snapshot.touch()
        scope.touch()
        for args in (("status",), ("list", "--rows"), ("list", "--refresh"), ("list", "--scope"),
                     ("protect", "%0"), ("release", "%0"), ("back",)):
            result = self.pimux(*args, PIMUX_ROWS_FILE=str(snapshot), PIMUX_SCOPE_FILE=str(scope))
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / ".pi").exists())
        self.assertEqual(self.tmux("show-option", "-gqv", "@pimux_init"), "")

    def test_failed_setup_does_not_mark_server_as_current(self):
        self.tmux("set-option", "-g", "@pimux-key", "not-a-key")
        self.assertNotEqual(self.pimux("init").returncode, 0)
        self.assertEqual(self.tmux("show-option", "-gqv", "@pimux_init"), "")
        self.tmux("set-option", "-gu", "@pimux-key")
        result = self.pimux("list")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("display-popup", self.tmux("list-keys", "-T", "prefix", "a"))
        self.assertTrue(self.tmux("show-option", "-gqv", "@pimux_init"))

    def test_tmux_config_can_run_init_before_first_launch(self):
        config = self.root / ".tmux.conf"
        settings = 'setw -g window-status-format "left #{pimux}right"\n' + "run-shell 'pimux init'\n"
        config.write_text(settings)
        self.tmux("source-file", str(config))
        self.assertIn("run-shell", self.tmux("list-keys", "-T", "prefix", "Left"))
        self.tmux("set-option", "-p", "@agent_name", "pi")
        self.tmux("set-option", "-g", "@pimux-idle-icon", "ready")
        self.tmux("source-file", str(config))
        self.assertEqual(self.tmux("display-message", "-p", "#{E:window-status-format}"),
                         "left #[fg=#B8BB26]ready#[default] right")
        self.assertEqual(config.read_text(), settings)

    def test_status_ignores_non_pi_state(self):
        self.tmux("set-option", "-g", "window-status-format", "#{pimux}")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_state", "wait")
        self.run_script("pimux.tmux")
        self.assertEqual(self.tmux("display-message", "-p", "#{E:window-status-format}"), "")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        self.assertIn("◆", self.tmux("display-message", "-p", "#{E:window-status-format}"))

    def test_current_status_includes_active_pi_pane(self):
        self.tmux("set-option", "-g", "window-status-current-format", "#{pimux}")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        self.run_script("pimux.tmux")
        other = self.tmux("split-window", "-h", "-P", "-F", "#{pane_id}", "sleep", "600")
        for state, expected in (("wait", "#[fg=#FB4934]#[bold]◆#[default]"),
                                 ("", "#[fg=#B8BB26]▢#[default]")):
            self.tmux("set-option", "-p", "-t", "%0", "@agent_state", state)
            for active in ("%0", other):
                with self.subTest(state=state, active=active):
                    self.tmux("select-pane", "-t", active)
                    self.assertEqual(self.tmux("display-message", "-p", "#{E:window-status-current-format}"), expected)

    def test_go_indicators_keep_state_priority_across_panes(self):
        options = ("window-status-format", "window-status-current-format")
        for option in options:
            self.tmux("set-option", "-g", option, "#{pimux}")
        other = self.tmux("split-window", "-h", "-P", "-F", "#{pane_id}", "sleep", "600")
        for pane in ("%0", other):
            self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.run_script("pimux.tmux")
        for first, second, icon in (("busy", "done", "✤"), ("wait", "done", "◆"),
                                    ("busy", "wait", "◆"), ("busy", "", "◌"),
                                    ("", "done", "✤"), ("wait", "", "◆"), ("", "", "▢")):
            with self.subTest(states=(first, second)):
                self.tmux("set-option", "-p", "-t", "%0", "@agent_state", first)
                self.tmux("set-option", "-p", "-t", other, "@agent_state", second)
                for active in ("%0", other):
                    self.tmux("select-pane", "-t", active)
                    for option in options:
                        self.assertIn(icon, self.tmux("display-message", "-p", f"#{{E:{option}}}"))

    def test_rows_sort_by_state_then_freshest_state_change(self):
        stopped = self.stopped_task()
        now = int(time.time())
        ids = {}
        for name, state, since in (("a-old", "wait", now - 300), ("z-new", "wait", now - 1),
                                   ("b-tie", "wait", now - 1), ("a-unknown", "wait", ""),
                                   ("b-invalid", "wait", "invalid"), ("a-busy-old", "busy", now - 50),
                                   ("z-busy-new", "busy", now), ("done", "done", now), ("idle", "", now)):
            pane = self.tmux("new-session", "-d", "-s", name, "-c", str(self.repo),
                             "-P", "-F", "#{pane_id}", "sleep", "600")
            ids[name] = pane
            self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
            self.tmux("set-option", "-p", "-t", pane, "@agent_state", state)
            self.tmux("set-option", "-p", "-t", pane, "@agent_since", str(since))
        expected = [ids[name] for name in ("b-tie", "z-new", "a-old", "a-unknown", "b-invalid",
                                           "z-busy-new", "a-busy-old", "done", "idle")]
        self.assertEqual(self.listed_ids(), [*expected, self.session_target(stopped)])

    def test_stopped_rows_are_dated_by_their_last_commit(self):
        workspace = self.stopped_task()
        [row] = self.rows_text()
        self.assertRegex(row, r"merged\s+\d+s\b")
        old = int(time.time()) - 3 * 86400
        self.commit("stale", cwd=workspace, date=f"@{old} +0000")
        [row] = self.rows_text()
        self.assertRegex(row, r"unmerged\s+3d\b")
        # The freshest branch leads the stopped group, like live sessions.
        self.git("worktree", "add", "-qb", "fresh", str(self.worktree("fresh")))
        self.assertEqual(self.listed_ids(), [str(self.worktree("fresh")), self.session_target(workspace)])

    def test_stopped_rows_say_whether_they_can_be_removed(self):
        workspace = self.stopped_task()
        [row] = self.rows_text()
        self.assertRegex(row, r"merged\s")
        # Exactly the conditions ctrl-d enforces, in the same order.
        (workspace / "untracked").write_text("work")
        self.assertRegex(self.rows_text()[0], r"changes\s")
        (workspace / "untracked").unlink()
        self.assertRegex(self.rows_text()[0], r"merged\s")
        self.commit("unmerged work", cwd=workspace)
        self.assertRegex(self.rows_text()[0], r"unmerged\s")
        shell = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c",
                          str(workspace / ""), "sleep", "600")
        self.assertRegex(self.rows_text()[0], r"in use\s")
        self.tmux("kill-pane", "-t", shell)
        # A merged workspace is one ctrl-d can really remove.
        self.git("merge", "-q", "task")
        self.assertRegex(self.rows_text()[0], r"merged\s")
        result = self.action("remove", workspace, "task")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.rows_text(), [])

    def test_scope_narrows_the_list_to_the_invoking_project(self):
        pane = self.create_task()
        other = self.root / "other"
        other.mkdir()
        self.git("init", "-q", "-b", "main", cwd=other)
        self.commit("initial", cwd=other)
        self.git("worktree", "add", "-qb", "side", f"{other}/.worktrees/side", cwd=other)
        # Discovery reaches the other project through a pane sitting in it.
        self.tmux("new-session", "-d", "-s", "other", "-c", str(other), "sleep", "600")
        side = f"{other}/.worktrees/side"
        self.assertEqual(sorted(self.listed_ids()), sorted([pane, side]))

        rows, scope = self.root / "rows-file", self.root / "scope-file"
        rows.write_text("")
        scope.write_text("")
        files = {"PIMUX_ROWS_FILE": str(rows), "PIMUX_SCOPE_FILE": str(scope)}
        result = self.run_script("pimux-list.sh", args=("--scope",), **files)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(scope.read_text(), str(self.repo))
        self.assertEqual(result.stdout, 'reload-sync(cat "$PIMUX_ROWS_FILE")'
                                        f"+change-prompt(pimux/{self.repo.name} > )\n")
        self.assertEqual([row.split(SEP)[1] for row in rows.read_text().splitlines()], [pane])
        # Both the snapshot and later refreshes follow the scope file.
        result = self.run_script("pimux-list.sh", args=("--rows",), **files)
        self.assertEqual([row.split(SEP)[1] for row in result.stdout.splitlines()], [pane])

        result = self.run_script("pimux-list.sh", args=("--scope",), **files)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(scope.read_text(), "")
        self.assertIn("+change-prompt(pimux > )", result.stdout)
        self.assertEqual(sorted(row.split(SEP)[1] for row in rows.read_text().splitlines()),
                         sorted([pane, side]))

    def test_scope_toggle_is_ignored_outside_a_repository(self):
        rows, scope = self.root / "rows-file", self.root / "scope-file"
        rows.write_text("")
        scope.write_text("")
        result = self.run_script("pimux-list.sh", args=("--scope",), cwd=self.root,
                                 PIMUX_ROWS_FILE=str(rows), PIMUX_SCOPE_FILE=str(scope))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(scope.read_text(), "")

    def test_stopped_workspaces_are_found_without_a_registry(self):
        workspace = self.stopped_task()
        self.registry.unlink()
        # The source repo remains open in tmux, so another cwd still finds it.
        self.assertEqual(self.listed_ids(cwd=self.root), [str(workspace)])
        self.git("worktree", "add", "-qb", "unmanaged", str(self.root / "unmanaged"))
        self.assertEqual(self.listed_ids(), [str(workspace)])

    def handle(self, pane):
        return self.tmux("display-message", "-p", "-t", pane, "#{pid}") + "-" + pane[1:]

    def session_target(self, path):
        (key, entry), = [(k, e) for k, e in self.registered().items() if e["path"] == str(path)]
        self.assertEqual(key, "pi:" + entry["pi_id"])
        return key

    def registered(self):
        return json.loads(self.registry.read_text()) if self.registry.exists() else {}

    first_id = "12345678-abcd-4321-a123-0123456789ab"
    second_id = "12345678-abcd-4321-a123-0123456789ac"

    def publish_pi(self, pane, pi_id, name="Review"):
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi", ";",
                  "set-option", "-p", "-t", pane, "@agent_session_id", pi_id, ";",
                  "set-option", "-p", "-t", pane, "@agent_session", name)
        result = self.pimux("protect", pane)
        self.assertEqual(result.returncode, 0, result.stderr)

    def shared_sessions(self, managed):
        if managed:
            first, path = self.create_task(), self.worktree("task")
            (self.root / "pi.json").unlink()
        else:
            path = self.repo
            first = self.tmux("new-session", "-d", "-s", "shared", "-c", str(path),
                              "-P", "-F", "#{pane_id}", "sleep", "600")
        session = self.tmux("display-message", "-p", "-t", first, "#{session_id}")
        second = self.tmux("new-window", "-d", "-t", session + ":", "-c", str(path),
                           "-P", "-F", "#{pane_id}", "sleep", "600")
        self.publish_pi(first, self.first_id)
        self.publish_pi(second, self.second_id)
        a, b = "pi:" + self.first_id, "pi:" + self.second_id
        self.assertCountEqual(self.registered(), [a, b])
        self.assertCountEqual(self.listed_ids(), [first, second])
        self.tmux("rename-session", "-t", session, "renamed")
        self.tmux("set-option", "-p", "-t", first, "@agent_session", "First review")
        self.assertCountEqual(self.listed_ids(), [first, second])
        self.assertEqual(self.registered()[a]["pi_name"], "First review")
        self.assertEqual(self.registered()[b]["pi_name"], "Review")
        for entry in self.registered().values():
            self.assertEqual((entry["tmux_id"], entry["tmux_name"], entry["path"]), (session, "renamed", str(path)))
        self.assertEqual(self.action("stop", first, "y").returncode, 130)
        self.assertEqual(self.listed_ids(), [second, a])
        return path, session, second, a, b

    def test_manual_siblings_resume_exact_session_while_other_is_live(self):
        path, session, second, a, b = self.shared_sessions(False)
        self.assertIn("not a managed workspace", self.action("remove", path, PROMPT_KEY="ctrl-d").stderr)
        self.assertEqual(self.action("remove", a, NEW_CANCEL="1").returncode, 130)
        self.assertTrue(path.exists())
        self.assertIn(a, self.registered())
        result = self.run_script("pimux-list.sh", PICK=a)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "First review"], "cwd": str(path)})
        resumed = self.tmux("display-message", "-p", "-t", session + ":", "#{pane_id}")
        self.assertNotEqual(resumed, second)
        self.assertCountEqual(self.listed_ids(), [resumed, second])
        (self.root / "pi.json").unlink()
        self.assertEqual(self.action("resume", a).returncode, 0)
        self.assertFalse((self.root / "pi.json").exists())
        self.assertEqual(self.action("stop", second, "y").returncode, 130)
        self.assertEqual(self.listed_ids(), [resumed, b])
        self.tmux("kill-session", "-t", session)
        self.assertCountEqual(self.listed_ids(cwd=self.root), [a, b])
        self.assertEqual(self.action("resume", b).returncode, 0)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.second_id, "--name", "Review"], "cwd": str(path)})
        live_b = self.tmux("list-panes", "-a", "-F", "#{pane_id} #{@agent_session_id}").splitlines()
        b_pane = next(line.split()[0] for line in live_b if line.endswith(" " + self.second_id))
        self.assertEqual(self.action("remove", a, "y").returncode, 130)
        self.assertTrue(path.exists())
        self.assertEqual(self.listed_ids(), [b_pane])
        self.assertEqual(list(self.registered()), [b])

    def test_dashboard_resumes_last_manual_pi_in_its_own_session(self):
        other = self.root / "other"
        self.git("clone", "-q", str(self.repo), str(other))
        dashboard = self.open_dashboard()
        session = self.tmux("display-message", "-p", "-t", dashboard, "#{session_id}")
        pid = self.tmux("display-message", "-p", "-t", dashboard, "#{pane_pid}")
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", session + ":",
                         "-c", str(other), str(self.bin / "pi"))
        self.wait_for_pi()
        (self.root / "pi.json").unlink()
        self.publish_pi(pane, self.first_id, "standalone-pimux")
        self.until_refreshed(dashboard, lambda: "▢ standalone-pimux" in self.screen(dashboard), "manual Pi missing")
        self.keys(dashboard, "C-x")
        self.wait_until(lambda: "Stop Pi in pimux" in self.screen(dashboard), "stop confirmation missing")
        self.keys(dashboard, "y", "Enter")
        self.wait_until(lambda: "○ standalone-pimux" in self.screen(dashboard), "stopped Pi missing")
        self.assertEqual(self.tmux("list-panes", "-s", "-t", session, "-F", "#{pane_id}"), dashboard)
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: self.switched() or "Could not resume" in self.screen(dashboard), "resume did not finish")
        self.assertEqual(self.switched(), ["switch-client", "-t", session], self.screen(dashboard))
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "standalone-pimux"],
                                              "cwd": str(other)})
        resumed = self.tmux("display-message", "-p", "-t", session + ":", "#{pane_id}")
        self.assertCountEqual(self.tmux("list-panes", "-s", "-t", session, "-F", "#{pane_id}").split(), [dashboard, resumed])
        self.assertEqual(self.listed_ids(), [resumed])
        self.assertEqual(list(self.registered()), ["pi:" + self.first_id])
        self.assertEqual(self.tmux("display-message", "-p", "-t", dashboard,
                                   "#{pane_pid}:#{@pimux_native}:#{@agent_session_id}:#{@pimux_workspace}"), pid + ":1::")

    def test_manual_pi_leaves_dashboard_name_free_and_reuses_restarted_dashboard(self):
        dashboard = self.open_dashboard()
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=pimux:",
                         "-c", str(self.root), "sleep", "600")
        self.publish_pi(pane, self.first_id)
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        self.tmux("kill-pane", "-t", dashboard)
        target = "pi:" + self.first_id
        result = self.action("shell", target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("pimux", self.tmux("list-sessions", "-F", "#{session_name}").split())
        dashboard = self.open_dashboard()
        session = self.tmux("display-message", "-p", "-t", dashboard, "#{session_id}")
        self.assertNotEqual(session, self.registered()[target]["tmux_id"])
        result = self.action("resume", target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi()["args"], ["--session", self.first_id, "--name", "Review"])
        self.assertEqual(self.registered()[target]["tmux_id"], session)

    def test_manual_shell_reuses_original_session_but_resume_avoids_recycled_id(self):
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=origin:",
                         "-c", str(self.root), "sleep", "600")
        self.publish_pi(pane, self.first_id)
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        target = "pi:" + self.first_id
        session = self.registered()[target]["tmux_id"]
        # The remaining window is in self.repo, not Pi's directory.
        result = self.action("shell", target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.switched(), ["switch-client", "-t", session])
        self.assertEqual(self.tmux("display-message", "-p", "-t", session + ":", "#{pane_current_path}"), str(self.root))
        self.assertEqual(self.tmux("show-option", "-qv", "-t", session, "@pimux_workspace"), "")

        # A new server reuses both the name and the numeric session ID.
        self.stop_tmux(self.socket)
        self.tmux("-f", "/dev/null", "new-session", "-d", "-s", "origin", "-c", str(self.repo), "sleep", "600")
        self.assertEqual(self.tmux("display-message", "-p", "-t", "=origin:", "#{session_id}"), session)
        result = self.action("resume", target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "Review"], "cwd": str(self.root)})
        fresh = self.registered()[target]["tmux_id"]
        self.assertNotEqual(fresh, session)
        self.assertEqual(self.switched(), ["switch-client", "-t", fresh])
        self.assertEqual(self.tmux("list-panes", "-s", "-t", session, "-F", "#{pane_id}"), "%0")
        self.assertEqual(self.tmux("show-option", "-qv", "-t", fresh, "@pimux_workspace"), "")

    def test_manual_resume_does_not_follow_a_reassigned_name_in_the_same_directory(self):
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=origin:",
                         "-c", str(self.repo), "sleep", "600")
        self.publish_pi(pane, self.first_id)
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        self.tmux("rename-session", "-t", "=origin", "renamed")
        self.tmux("new-session", "-d", "-s", "origin", "-c", str(self.repo), "sleep", "600")
        result = self.action("resume", "pi:" + self.first_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi()["args"], ["--session", self.first_id, "--name", "Review"])
        self.assertNotIn(self.registered()["pi:" + self.first_id]["tmux_name"], ("origin", "renamed"))

    def test_managed_siblings_survive_release_shell_restart_and_cleanup(self):
        path, session, second, a, b = self.shared_sessions(True)
        self.assert_git_removal_blocked(path)
        self.assertIn("in use", self.action("remove", a, "task").stderr)
        self.assertEqual(self.action("shell", a).returncode, 0)
        self.assertEqual(self.tmux("display-message", "-p", "-t", session + ":", "#{pane_current_path}"), str(path))
        self.assertEqual(self.listed_ids(), [second, a])
        for option in ("@agent_session_id", "@agent_name", "@agent_session"):
            self.tmux("set-option", "-pu", "-t", second, option)
        self.assertEqual(self.pimux("release", second).returncode, 0)
        self.assertCountEqual(self.listed_ids(), [session, a, b])
        self.assert_git_removal_blocked(path)
        result = self.run_script("pimux-list.sh", PICK=a)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi()["args"], ["--session", self.first_id, "--name", "First review"])
        self.tmux("kill-session", "-t", session)
        self.tmux("respawn-pane", "-k", "-t", "%0", "-c", str(self.root), "sleep", "600")
        self.assertCountEqual(self.listed_ids(cwd=self.root), [a, b])
        self.assertCountEqual(self.registered(), [a, b])
        self.assertEqual(self.action("remove", b, "task").returncode, 130)
        self.assertFalse(path.exists())
        self.assertEqual(self.registered(), {})

    def test_new_pi_in_same_pane_and_stale_targets(self):
        pane = self.create_task()
        (self.root / "pi.json").unlink()
        self.publish_pi(pane, self.first_id)
        self.publish_pi(pane, self.second_id)
        a, b = "pi:" + self.first_id, "pi:" + self.second_id
        self.assertEqual(self.listed_ids(), [pane, a])
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        self.assertCountEqual(self.listed_ids(), [a, b])
        saved = self.registered()
        self.registry.write_text(json.dumps({b: saved[b]}))
        for action in ("resume", "shell", "remove"):
            result = self.action(action, a, PROMPT_KEY="ctrl-d")
            self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(self.worktree("task").is_dir())
        self.assertFalse((self.root / "pi.json").exists())
        self.assertEqual(self.listed_ids(), [b])

    def test_rename_persisted_before_release_without_refresh(self):
        if not shutil.which("node") or subprocess.check_output(
                ["node", "-p", "process.features.typescript"], text=True).strip() not in ("strip", "transform"):
            self.skipTest("requires Node.js with TypeScript support")
        self.assertEqual(self.pimux("init").returncode, 0)
        script = """
import extension from "./.pi/agent/extensions/pimux/index.ts";
const handlers = {};
extension({on: (event, fn) => handlers[event] = fn, events: {on() {}}});
for (const id of ["one", "two"]) {
    const ctx = {sessionManager: {getSessionName: () => "Shared", getSessionId: () => id}};
    await handlers.session_start({}, ctx);
    await handlers.session_info_changed({name: "Renamed " + id}, ctx);
    await handlers.session_shutdown({}, ctx);
}
"""
        result = subprocess.run(["node", "--input-type=module", "-e", script], cwd=self.root,
                                env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual({k: s["pi_name"] for k, s in self.registered().items()},
                         {"pi:one": "Renamed one", "pi:two": "Renamed two"})
        self.assertCountEqual(self.listed_ids(), ["pi:one", "pi:two"])

    def test_extension_takes_a_rename_from_pimux_without_keystrokes(self):
        if not shutil.which("node") or subprocess.check_output(
                ["node", "-p", "process.features.typescript"], text=True).strip() not in ("strip", "transform"):
            self.skipTest("requires Node.js with TypeScript support")
        self.assertEqual(self.pimux("init").returncode, 0)
        script = """
import { execFileSync } from "node:child_process";
import extension from "./.pi/agent/extensions/pimux/index.ts";
const pane = process.env.TMUX_PANE;
const tmux = (...args) => execFileSync("tmux", args, {encoding: "utf8"}).trim();
const settle = () => new Promise((resolve) => setTimeout(resolve, 300));
const ask = async (name) => {
    tmux("set-option", "-p", "-t", pane, "@pimux_rename", name);
    process.kill(process.pid, "SIGUSR2");
    await settle();
};
const named = [];
let handlers = {};
const load = () => {
    handlers = {};
    extension({on: (event, fn) => handlers[event] = fn, events: {on() {}}, setSessionName: (name) => named.push(name)});
};
const ctx = {sessionManager: {getSessionName: () => "task", getSessionId: () => "one"}};
load();
await handlers.session_start({}, ctx);
console.log(tmux("show-option", "-pqv", "-t", pane, "@agent_pid") === String(process.pid));
await ask("first");
console.log(JSON.stringify(named), JSON.stringify(tmux("show-option", "-pqv", "-t", pane, "@pimux_rename")));
// Through /reload the signal finds a listener, and only the new instance acts.
await handlers.session_shutdown({}, ctx);
console.log(JSON.stringify(tmux("show-option", "-pqv", "-t", pane, "@agent_pid")));
await ask("between");
load();
await handlers.session_start({}, ctx);
await ask("second");
console.log(JSON.stringify(named), process.listenerCount("SIGUSR2"));
"""
        result = subprocess.run(["node", "--input-type=module", "-e", script], cwd=self.root,
                                env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(result.stdout.splitlines(),
                         ["true", '["first"] ""', '""', '["first","second"] 1'])

    def test_managed_pi_in_unassociated_tmux_session_does_not_adopt_other_windows(self):
        path = self.worktree("task")
        self.git("worktree", "add", "-qb", "task", str(path))
        panes = [self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=origin:",
                           "-c", str(path), "sleep", "600") for _ in range(2)]
        for pane, pi_id in zip(panes, [self.first_id, self.second_id]):
            self.publish_pi(pane, pi_id)
        self.assertEqual(self.action("stop", panes[0], "y").returncode, 130)
        self.assertEqual(self.listed_ids(), [panes[1], "pi:" + self.first_id])
        result = self.action("resume", "pi:" + self.first_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi()["args"], ["--session", self.first_id, "--name", "Review"])
        self.assertEqual(self.tmux("show-option", "-qv", "-t", "=origin:", "@pimux_workspace"), "")

    def test_new_waits_for_pi_id_and_discovery_does_not_confuse_a_sibling(self):
        (self.root / "next-id").write_text("")  # The extension hasn't started.
        pane = self.create_task()
        path = self.worktree("task")
        self.assertEqual(self.registered(), {})
        self.assertEqual(self.listed_ids(), [pane])
        self.assertEqual(self.pimux("protect", pane).returncode, 0)
        self.assert_git_removal_blocked(path)
        self.assertEqual(self.registered(), {})
        self.assertEqual(self.action("jump", pane).returncode, 0)
        self.assertIn("/reload", self.action("stop", pane, "y").stderr)
        self.assertIn("/reload", self.action("remove", pane, PROMPT_KEY="ctrl-d").stderr)
        self.assertIn("/reload", self.action("resume", path).stderr)
        self.assertEqual(self.listed_ids(), [pane])
        other = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=task:",
                          "-c", str(path), "sleep", "600")
        self.publish_pi(other, self.first_id)
        self.assertCountEqual(self.listed_ids(), [pane, other])
        self.assertEqual(list(self.registered()), ["pi:" + self.first_id])
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", self.second_id)
        self.assertCountEqual(self.listed_ids(), [pane, other])
        self.assertCountEqual(self.registered(), ["pi:" + self.first_id, "pi:" + self.second_id])
        modified = self.registry.stat().st_mtime_ns
        self.assertEqual(self.pimux("protect", pane).returncode, 0)
        self.assertCountEqual(self.listed_ids(), [pane, other])
        self.assertEqual(self.registry.stat().st_mtime_ns, modified)

    def test_manual_pi_waits_for_publication_and_reload_does_not_lose_the_id(self):
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        self.assertEqual(self.pimux("protect", "%0").returncode, 0)
        self.assertEqual(self.listed_ids(), ["%0"])
        self.assertEqual(self.registered(), {})
        self.publish_pi("%0", self.first_id)
        target = "pi:" + self.first_id
        saved = self.registered()
        self.assertEqual(list(saved), [target])
        self.tmux("set-option", "-pu", "-t", "%0", "@agent_session_id")
        self.assertEqual(self.pimux("protect", "%0").returncode, 0)
        self.assertEqual(self.listed_ids(), ["%0"])
        self.assertIn("/reload", self.action("stop", "%0", "y").stderr)
        self.assertIn("/reload", self.action("resume", target).stderr)
        self.assertEqual(self.registered(), saved)
        self.assertFalse((self.root / "pi.json").exists())
        self.publish_pi("%0", self.first_id)
        self.assertEqual(self.listed_ids(), ["%0"])
        self.assertEqual(self.registered(), saved)

    def test_legacy_local_clone_keeps_workspace_not_a_session_until_pi_publishes(self):
        (self.root / "next-id").write_text("")
        pane, clone = self.switched_clone()
        tree = {"path": str(clone), "main": str(self.repo), "name": "task", "clone": True,
                "branch": "prefix/different-description"}
        entry = dict(tree, tmux_name="task", tmux_id="$29", pane="2548-131", pi_name="Legacy")
        self.registry.parent.mkdir(parents=True, exist_ok=True)
        self.registry.write_text(json.dumps({"local:2548-131": entry}))
        self.assertEqual(self.listed_ids(), [pane])
        self.assertEqual(self.registered(), {str(clone): tree})
        modified = self.registry.stat().st_mtime_ns
        self.assertEqual(self.listed_ids(), [pane])
        self.assertEqual(self.registry.stat().st_mtime_ns, modified)
        self.assertIn("/reload", self.action("resume", "local:2548-131").stderr)
        self.assertIn("/reload", self.action("stop", pane, "y").stderr)
        self.publish_pi(pane, self.first_id, "Current")
        self.assertEqual(self.listed_ids(), [pane])
        target = "pi:" + self.first_id
        self.assertEqual(list(self.registered()), [target])
        self.assertEqual(self.registered()[target]["pi_name"], "Current")
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        self.assertEqual(self.listed_ids(), [target])
        self.assertEqual(self.action("resume", target).returncode, 0)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "Current"], "cwd": str(clone)})
        self.assertEqual(list(self.registered()), [target])

    def test_legacy_manual_entry_without_id_is_not_a_session_or_a_sibling_label(self):
        entry = {"path": str(self.repo), "main": str(self.repo), "tmux_name": "origin",
                 "manual": True, "pi_name": "Legacy"}
        self.registry.parent.mkdir(parents=True)
        self.registry.write_text(json.dumps({str(self.repo): entry,
                                             "local:2548-131": dict(entry, pi_id=self.first_id, pi_name="Saved")}))
        self.assertEqual(self.listed_ids(), ["pi:" + self.first_id])
        self.assertEqual(list(self.registered()), ["pi:" + self.first_id])
        self.assertEqual(self.action("resume", self.repo).returncode, 1)
        self.assertFalse((self.root / "pi.json").exists())
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi", ";",
                  "set-option", "-p", "-t", "%0", "@agent_session_id", self.second_id)
        self.assertEqual(self.listed_ids(), ["%0", "pi:" + self.first_id])
        self.assertNotIn("pi_name", self.registered()["pi:" + self.second_id])

    def test_refresh_recovers_published_manual_ids_without_protect(self):
        panes = []
        for pi_id in (self.first_id, self.second_id):
            pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c", str(self.repo), "sleep", "600")
            panes.append(pane)
            self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi", ";",
                      "set-option", "-p", "-t", pane, "@agent_session_id", pi_id, ";",
                      "set-option", "-p", "-t", pane, "@agent_session", "Same label")
        self.assertCountEqual(self.listed_ids(), panes)
        for pane in panes:
            self.tmux("kill-pane", "-t", pane)
        self.assertCountEqual(self.listed_ids(), ["pi:" + self.first_id, "pi:" + self.second_id])
        self.assertTrue(all(entry["manual"] for entry in self.registered().values()))

    def test_confirmation_does_not_stop_replacement_pi_in_the_same_pane(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        for action, answer in (("stop", "y"), ("remove", "task")):
            self.publish_pi(pane, self.first_id)
            self.executable("fzf", f"""#!/bin/sh
tmux set-option -p -t {pane} @agent_session_id {self.second_id}
echo {answer}
""")
            result = self.action(action, pane)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertTrue(self.worktree("task").is_dir())
            self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, "@agent_session_id"), self.second_id)

    def test_dashboard_resumes_pinned_session_beside_a_live_sibling(self):
        path, _, second, a, b = self.shared_sessions(True)
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "○ First review" in self.screen(dashboard), "missing stopped sibling")
        self.keys(dashboard, "/", "first", "C-t")
        pins = self.registry.with_name("pins.json")
        self.wait_until(lambda: pins.exists() and pins.read_text() == json.dumps([a], indent=2) + "\n",
                        "the individual Pi session was not pinned")
        self.keys(dashboard, "Enter")
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "First review"], "cwd": str(path)})
        self.assertIn(second, self.listed_ids())
        self.assertCountEqual(self.registered(), [a, b])

    def test_session_removal_rechecks_identity_after_confirmation(self):
        pane = self.create_task()
        self.publish_pi(pane, self.first_id)
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        self.executable("fzf", f"""#!/bin/sh
echo '{{}}' > {shlex.quote(str(self.registry))}
echo task
""")
        result = self.action("remove", "pi:" + self.first_id, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.registered(), {})  # The prompt ran before the recheck.
        self.assertTrue(self.worktree("task").is_dir())

    def test_migrate_path_key_without_losing_a_sibling_or_rewriting(self):
        path = str(self.stopped_task())
        entry, = self.registered().values()
        first = dict(entry, pi_id=self.first_id, pi_name="legacy")
        second = dict(entry, pi_id=self.second_id, pi_name="sibling")
        a, b = "pi:" + self.first_id, "pi:" + self.second_id
        self.registry.write_text(json.dumps({path: first, b: second}))
        self.assertCountEqual(self.listed_ids(), [a, b])
        self.assertEqual(self.registered(), {a: first, b: second})
        modified = self.registry.stat().st_mtime_ns
        self.assertCountEqual(self.listed_ids(), [a, b])
        self.assertEqual(self.registry.stat().st_mtime_ns, modified)
        entry.pop("pi_id")
        for invalid in ({a: second}, {a: entry}, {a: first, path: dict(first, pi_name="conflict")}):
            data = json.dumps(invalid)
            self.registry.write_text(data)
            self.assertEqual(self.listed_ids(), [path])
            self.assertEqual(self.action("resume", a).returncode, 1)
            self.assertEqual(self.registry.read_text(), data)

    def test_startup_wins_over_the_launchers_earlier_pane_snapshot(self):
        # Pause the launcher after it read the pane, until protect has saved
        # Pi's identity. It must not overwrite that record with its defaults.
        (self.bin / "tmux").rename(self.bin / "tmux-base")
        self.executable("tmux", '''#!/bin/sh
set -e
if [ "$1" = set-option ] && [ "$4" = @pimux_workspace ]; then
    snapshot=$(tmux-base "$@")
    pane=$(tmux-base display-message -p -t "$3" '#{pane_id}')
    tmux-base set-option -p -t "$pane" @agent_name pi
    tmux-base set-option -p -t "$pane" @agent_session 'Started Pi'
    tmux-base set-option -p -t "$pane" @agent_session_id pi-started
    pimux protect "$pane"
    printf '%s\\n' "$snapshot"
else
    exec tmux-base "$@"
fi
''')
        (self.root / "next-id").write_text("")
        self.create_task()
        self.assertEqual(list(self.registered()), ["pi:pi-started"])
        entry = self.registered()["pi:pi-started"]
        self.assertEqual((entry["pi_name"], entry["pi_id"]), ("Started Pi", "pi-started"))

    def test_registry_lists_stopped_workspaces_after_tmux_forgets_the_project(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        session = self.tmux("display-message", "-p", "-t", pane, "#{session_id}")
        key = "pi:" + self.first_id
        self.assertEqual(self.registered(), {key: {
            "path": str(workspace), "main": str(self.repo), "name": "task", "clone": False,
            "branch": "task", "pane": self.handle(pane), "tmux_name": "task", "tmux_id": session, "pi_name": "task", "pi_id": self.first_id}})
        # A running Pi still has only its live row.
        self.assertEqual(self.listed_ids(cwd=self.root), [pane])
        # As after a tmux restart: nothing open in tmux reaches the repository.
        self.tmux("kill-session", "-t", "=task")
        self.tmux("respawn-pane", "-k", "-t", "%0", "-c", str(self.root), "sleep", "600")
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        result = self.run_script("pimux-list.sh", cwd=unrelated, args=("--rows",))
        self.assertEqual(result.returncode, 0, result.stderr)
        [row] = result.stdout.splitlines()
        self.assertEqual(row.split(SEP)[1], key)
        self.assertTrue(row.split(SEP)[2].startswith("\x1b[38;5;245m○\x1b[0m task "), row)
        self.assertIn("merged", row)
        # A registered repository that has gone does not fail the list.
        missing = self.root / "missing"
        entries = self.registered()
        entries[str(missing / ".worktrees" / "x")] = {"path": str(missing / ".worktrees" / "x"),
                                                      "main": str(missing), "name": "x", "clone": False}
        self.registry.write_text(json.dumps(entries))
        self.assertEqual(self.listed_ids(cwd=unrelated), [key])
        self.assertEqual(list(self.registered()), [key])

    def test_registry_entry_is_dropped_by_removal(self):
        workspace = self.stopped_task()
        self.assertIn(self.session_target(workspace), self.registered())
        result = self.action("remove", workspace, "task")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(workspace.exists())
        self.assertEqual(self.registered(), {})

    def test_registry_prunes_removed_workspaces_but_tracks_branch_renames(self):
        workspace = self.stopped_task()
        self.git("worktree", "add", "-qb", "other", str(self.worktree("other")))
        self.tmux("new-session", "-d", "-s", "other", "-c", str(self.worktree("other")),
                  "-P", "-F", "#{pane_id}", "sleep", "600")
        # Unregistered workspaces with a live Pi pane get registered.
        pane = self.tmux("list-panes", "-t", "=other", "-F", "#{pane_id}")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", self.second_id)
        self.listed_ids()
        self.assertCountEqual(self.registered(), ["pi:" + self.first_id, "pi:" + self.second_id])
        self.git("worktree", "remove", str(workspace))
        self.git("branch", "-m", "other", "renamed", cwd=self.worktree("other"))
        self.assertEqual(self.listed_ids(cwd=self.root), [pane])
        self.assertEqual(list(self.registered()), [self.session_target(self.worktree("other"))])
        self.assertEqual(self.registered()[self.session_target(self.worktree("other"))]["branch"], "renamed")

    def test_registry_tracks_renames_and_resumes_exact_pi_without_trusting_old_tmux_ids(self):
        pane = self.create_task()
        path = str(self.worktree("task"))
        session = self.tmux("display-message", "-p", "-t", pane, "#{session_id}")
        # A pre-upgrade registry has no live IDs or separate tmux and branch names.
        self.registry.write_text(json.dumps({path: {"path": path, "main": str(self.repo), "name": "task", "clone": False}}))
        self.tmux("rename-session", "-t", session, "review")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "task")
        key = "pi:" + self.first_id
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", self.first_id)
        self.assertEqual(self.listed_ids(), [pane])
        entry = self.registered()[key]
        self.assertEqual((entry["tmux_name"], entry["tmux_id"], entry["pi_name"]), ("review", session, "task"))
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "First review")
        self.assertEqual(self.listed_ids(), [pane])
        self.assertEqual(self.registered()[key]["pi_name"], "First review")
        modified = self.registry.stat().st_mtime_ns
        self.assertEqual(self.listed_ids(), [pane])
        self.assertEqual(self.registry.stat().st_mtime_ns, modified)
        # Rename again after discovery. Confirmation reads the pane one last time.
        self.tmux("rename-session", "-t", session, "final-review")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Final review")
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        self.assertEqual(self.listed_ids(), [key])
        entry = self.registered()[key]
        self.assertEqual((entry["tmux_name"], entry["tmux_id"], entry["pi_name"]), ("final-review", session, "Final review"))
        self.assertEqual((entry["name"], entry["branch"], entry["pi_id"]), ("task", "task", "12345678-abcd-4321-a123-0123456789ab"))
        (self.root / "pi.json").unlink()
        # As after a server restart, the last known id belongs to somebody else.
        entry["tmux_id"] = self.tmux("display-message", "-p", "-t", "%0", "#{session_id}")
        self.registry.write_text(json.dumps({path: entry}))
        self.tmux("new-session", "-d", "-s", "final-review", "-c", str(self.root), "sleep", "600")
        result = self.action("resume", key)
        self.assertIn("another directory", result.stderr)
        self.assertFalse((self.root / "pi.json").exists())
        self.tmux("kill-session", "-t", "=final-review")
        result = self.action("resume", key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", entry["pi_id"], "--name", "Final review"], "cwd": path})
        resumed = self.tmux("display-message", "-p", "-t", "=final-review:", "#{session_id}")
        self.assertEqual(self.registered()[key]["tmux_id"], resumed)
        self.assertEqual(self.listed_ids(), [self.tmux("list-panes", "-t", resumed, "-F", "#{pane_id}")])

    def identity(self, pane):
        return self.tmux("display-message", "-p", "-t", pane,
                         "#{session_name}|#{@agent_session}|#{@pimux_workspace}|#{@pimux_owner}|#{@pimux_rename}")

    def test_rename_live_managed_session_through_the_extension(self):
        result = self.pimux("--name", "foo", "new", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        pane = self.tmux("list-panes", "-t", "=task", "-F", "#{pane_id}")
        session = self.tmux("display-message", "-p", "-t", pane, "#{session_id}")
        key = "pi:" + self.first_id
        workspace = str(self.worktree("task"))
        # Invalid and taken names change nothing; nor does the current name.
        for name, error in (("bad name", "use letters"), ("origin", "tmux session already exists: origin"),
                            ("pimux", "dashboard")):
            result = self.pimux("rename", pane, name)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(error, result.stderr)
        result = self.pimux("rename", pane, "task")
        self.assertEqual((result.returncode, result.stdout), (0, "pimux: already named task\n"), result.stderr)
        self.assertFalse((self.root / "renamed").exists())
        self.assertEqual(self.identity(pane), f"task|task|{workspace}|foo|")
        # Pi takes the name through the extension's channel, never keystrokes.
        result = self.pimux("rename", pane, "auth-fix")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "pimux: renamed task to auth-fix\n")
        self.assertEqual((self.root / "renamed").read_text(), "auth-fix\n")
        self.assertEqual(self.identity(pane), f"auth-fix|auth-fix|{workspace}|foo|")
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{session_id}"), session)
        entry = self.registered()[key]
        self.assertEqual((entry["pi_name"], entry["tmux_name"], entry["name"], entry["branch"], entry["owner"]),
                         ("auth-fix", "auth-fix", "task", "task", "foo"))
        self.assertEqual(self.git("branch", "--show-current", cwd=self.worktree("task")), "task")
        # Discovery shows the new name and keeps it.
        self.assertEqual(self.listed_ids(), [pane])
        self.assertIn("auth-fix", self.rows_text()[0])
        self.assertEqual(self.registered()[key]["pi_name"], "auth-fix")
        self.assertEqual(self.registered()[key]["tmux_name"], "auth-fix")
        # An extension too old for the channel: nothing changes, and Pi is
        # asked to reload rather than signalled.
        self.tmux("set-option", "-pu", "-t", pane, "@agent_pid")
        result = self.pimux("rename", pane, "other")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("run /reload in Pi", result.stderr)
        self.assertEqual(self.identity(pane), f"auth-fix|auth-fix|{workspace}|foo|")
        self.assertEqual(self.registered()[key]["pi_name"], "auth-fix")

    def test_rename_stopped_session_then_resume_under_the_new_names(self):
        pane = self.create_task()
        key = "pi:" + self.first_id
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        (self.root / "pi.json").unlink()
        self.assertEqual(self.listed_ids(), [key])
        self.tmux("new-session", "-d", "-s", "taken", "-c", str(self.root), "sleep", "600")
        self.assertIn("tmux session already exists: taken", self.pimux("rename", key, "taken").stderr)
        self.assertIn("no Pi session to rename", self.pimux("rename", str(self.worktree("task")), "x").stderr)
        result = self.pimux("rename", key, "auth-fix")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "pimux: renamed task to auth-fix\n")
        entry = self.registered()[key]
        self.assertEqual((entry["pi_name"], entry["tmux_name"], entry["name"], entry["branch"]),
                         ("auth-fix", "auth-fix", "task", "task"))
        # Discovery lists it by the new name, without reverting it.
        self.assertEqual(self.listed_ids(), [key])
        self.assertIn("auth-fix", self.rows_text()[0])
        self.assertEqual(self.registered()[key], entry)
        result = self.action("resume", key)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "auth-fix"],
                                              "cwd": str(self.worktree("task"))})
        resumed = self.tmux("list-panes", "-t", "=auth-fix", "-F", "#{pane_id}")
        self.assertEqual(self.identity(resumed), f"auth-fix|auth-fix|{self.worktree('task')}||")
        self.assertEqual(self.listed_ids(), [resumed])
        self.assertEqual(self.registered()[key]["tmux_name"], "auth-fix")

    def test_rename_in_a_shared_tmux_session_renames_only_pi(self):
        first = self.tmux("new-session", "-d", "-s", "shared", "-c", str(self.repo), "-P", "-F", "#{pane_id}",
                          str(self.bin / "pi"), "--session", self.first_id, "--name", "one")
        self.wait_for_pi()
        (self.root / "pi.json").unlink()
        session = self.tmux("display-message", "-p", "-t", first, "#{session_id}")
        second = self.tmux("new-window", "-d", "-t", session + ":", "-c", str(self.repo), "-P", "-F", "#{pane_id}",
                           str(self.bin / "pi"), "--session", self.second_id, "--name", "two")
        self.wait_for_pi()
        (self.root / "pi.json").unlink()
        a, b = "pi:" + self.first_id, "pi:" + self.second_id
        self.assertCountEqual(self.registered(), [a, b])
        result = self.pimux("rename", first, "solo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "pimux: renamed Pi session one to solo; "
                         "tmux session shared is shared with other Pi sessions and keeps its name\n")
        self.assertEqual(self.tmux("display-message", "-p", "-t", first, "#{session_name}|#{@agent_session}"), "shared|solo")
        self.assertEqual(self.tmux("display-message", "-p", "-t", second, "#{session_name}|#{@agent_session}"), "shared|two")
        self.assertCountEqual(self.listed_ids(), [first, second])
        self.assertEqual({k: (e["pi_name"], e["tmux_name"]) for k, e in self.registered().items()},
                         {a: ("solo", "shared"), b: ("two", "shared")})
        # Stopped, it still resumes into the shared session, which keeps its name.
        self.assertEqual(self.action("stop", first, "y").returncode, 130)
        result = self.pimux("rename", a, "again")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("keeps its name", result.stdout)
        self.assertEqual((self.registered()[a]["pi_name"], self.registered()[a]["tmux_name"]), ("again", "shared"))
        result = self.action("resume", a)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi()["args"], ["--session", self.first_id, "--name", "again"])
        self.assertEqual(len(self.tmux("list-panes", "-s", "-t", session, "-F", "#{pane_id}").split()), 2)
        self.assertEqual(self.tmux("display-message", "-p", "-t", session, "#{session_name}"), "shared")

    def test_list_ctrl_r_renames_with_the_current_name_filled_in(self):
        pane = self.create_task()
        result = self.run_script("pimux-list.sh", "via-list", PICK=pane, KEY="ctrl-r", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--query=task", json.loads((self.root / "name-fzf.json").read_text()))
        self.assertIn("Rename task", self.prompts()[-1])
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{session_name}|#{@agent_session}"),
                         "via-list|via-list")

    def test_dashboard_ctrl_r_renames_the_selected_session(self):
        pane = self.create_task()
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "❯ ▢ task" in self.screen(dashboard), "rows did not load")
        self.keys(dashboard, "C-r")
        self.wait_until(lambda: "Rename task" in self.screen(dashboard) and "enter rename · esc cancel" in self.screen(dashboard),
                        "no rename prompt")
        self.keys(dashboard, "C-u", "dash-name", "Enter")
        self.wait_until(lambda: "✓ renamed task to dash-name" in self.screen(dashboard), "rename did not finish")
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{session_name}|#{@agent_session}"),
                         "dash-name|dash-name")
        self.until_refreshed(dashboard, lambda: "❯ ▢ dash-name" in self.screen(dashboard), "the row kept its name")

    def open_vim_dashboard(self):
        """The dashboard with the Vim keymap, opened in NORMAL."""
        self.tmux("set-option", "-g", "@pimux-keys", "vim")
        result = self.pimux()
        self.assertEqual(result.returncode, 0, result.stderr)
        dashboard = self.tmux("show-option", "-gqv", "@pimux_native_pane")
        self.wait_until(lambda: "NORMAL · i task · o name · / search · ? keys" in self.screen(dashboard)
                        and "Pi v1.2.3" in self.screen(dashboard), "vim dashboard did not start")
        (self.root / "switch.json").unlink()
        return dashboard

    def test_dashboard_vim_insert_creates_a_session(self):
        (self.root / "naming-reply").write_text("vim-task\n")
        dashboard = self.open_vim_dashboard()
        self.assertIn("❯ i to describe a task · o name · / search", self.screen(dashboard))
        # NORMAL keys never type.
        self.keys(dashboard, "jkqw")
        time.sleep(0.3)
        self.assertIn("❯ i to describe a task", self.screen(dashboard))
        self.keys(dashboard, "i")
        self.wait_until(lambda: "  INSERT · esc normal" in self.screen(dashboard), "i did not enter INSERT")
        self.keys(dashboard, "a vim task")
        self.wait_until(lambda: "❯ a vim task" in self.screen(dashboard), "the task did not show")
        # Esc keeps the task, back in NORMAL; i resumes it.
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "  NORMAL · i task" in self.screen(dashboard), "esc did not go back to NORMAL")
        self.assertIn("❯ a vim task", self.screen(dashboard))
        self.keys(dashboard, "i", "!")
        self.wait_until(lambda: "❯ a vim task!" in self.screen(dashboard), "i did not resume the task")
        self.keys(dashboard, "Enter")
        self.assertEqual(self.wait_for_pi(), {"args": ["--name", "vim-task", "--", "a vim task!"],
                                              "cwd": str(self.worktree("vim-task"))})
        self.wait_until(lambda: "✓ created vim-task" in self.screen(dashboard), "no status line after creation")
        self.keys(dashboard, "j")
        self.wait_until(lambda: "  NORMAL · i task" in self.screen(dashboard), "not back in NORMAL after creating")
        self.assertIsNone(self.switched())

    def test_dashboard_vim_keys_move_remove_and_rename(self):
        pane = self.create_task()
        dashboard = self.open_vim_dashboard()
        self.wait_until(lambda: "❯ ▢ task" in self.screen(dashboard), "rows did not load")
        # k selects the heading above, j the row again.
        self.keys(dashboard, "k")
        self.wait_until(lambda: "❯ ▢ task" not in self.screen(dashboard), "k did not move")
        self.keys(dashboard, "j")
        self.wait_until(lambda: "❯ ▢ task" in self.screen(dashboard), "j did not move")
        # d, alone, opens the remove prompt; esc cancels it.
        self.keys(dashboard, "d")
        self.wait_until(lambda: "remove task" in self.screen(dashboard).lower() and "esc cancel" in self.screen(dashboard),
                        "d did not ask to remove")
        self.assertNotIn("FORCE", self.screen(dashboard))
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "  NORMAL · i task" in self.screen(dashboard), "esc did not cancel")
        # dd opens the force prompt, which wants an answer too.
        self.keys(dashboard, "dd")
        self.wait_until(lambda: "FORCE · y/yes or task · enter force remove · esc cancel" in self.screen(dashboard),
                        "dd did not ask to force")
        self.assertIn("Force: ", self.screen(dashboard))
        self.assertIn("⚠ forced, without the safety checks", self.screen(dashboard))
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "  NORMAL · i task" in self.screen(dashboard), "esc did not cancel the force prompt")
        self.assertTrue(self.worktree("task").exists())
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{session_name}"), "task")
        # r renames.
        self.keys(dashboard, "r")
        self.wait_until(lambda: "Rename task" in self.screen(dashboard), "no rename prompt")
        self.keys(dashboard, "C-u", "vim-name", "Enter")
        self.wait_until(lambda: "✓ renamed task to vim-name" in self.screen(dashboard), "rename did not finish")
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{session_name}"), "vim-name")

    def test_dashboard_vim_command_line(self):
        pane = self.create_task()
        dashboard = self.open_vim_dashboard()
        self.wait_until(lambda: "❯ ▢ task" in self.screen(dashboard), "rows did not load")
        # : opens the command line; an unknown command is a notice.
        self.keys(dashboard, ":")
        self.wait_until(lambda: "COMMAND · enter run" in self.screen(dashboard), ": did not open the command line")
        self.keys(dashboard, "foo")
        self.wait_until(lambda: "❯ :foo" in self.screen(dashboard), "the command did not show")
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: "  NORMAL · not a command: foo" in self.screen(dashboard), "no notice")
        # :rename renames the selected session, without a prompt.
        self.keys(dashboard, ":ren cmd-name", "Enter")
        self.wait_until(lambda: "✓ renamed task to cmd-name" in self.screen(dashboard), "rename did not finish")
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{session_name}"), "cmd-name")
        # :new name creates a session without a worktree.
        (self.root / "pi.json").unlink(missing_ok=True)
        self.keys(dashboard, ":new notes", "Enter")
        self.assertEqual(self.wait_for_pi(), {"args": ["--name", "notes"], "cwd": str(self.repo)})
        self.wait_until(lambda: "✓ created notes" in self.screen(dashboard), "no status line after creation")
        self.assertFalse(self.worktree("notes").exists())
        self.assertIsNone(self.switched())
        # :q switches the client back, and the dashboard keeps running.
        self.keys(dashboard, ":q", "Enter")
        self.wait_until(lambda: self.switched() == ["switch-client", "-l"], ":q did not go back")
        self.assertIn("NORMAL", self.screen(dashboard))

    def test_dashboard_vim_command_line_completions(self):
        self.create_task()
        (self.root / "pi.json").unlink()
        result = self.run_script("pimux-new.sh", "task2@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        dashboard = self.open_vim_dashboard()
        self.until_refreshed(dashboard, lambda: "▢ task2" in self.screen(dashboard), "rows did not load")
        # Tab lists the sessions the prefix begins, above the input, the first picked.
        self.keys(dashboard, ":o ta", "Tab")
        self.wait_until(lambda: "COMMAND · ←/→ select · enter accept · esc back" in self.screen(dashboard),
                        "no completions")
        screen = self.screen(dashboard)
        listed = re.search(r"\n  (\S+)  (\S+)\n─+\n❯ :o (\S+)", screen)
        self.assertIsNotNone(listed, screen)
        self.assertEqual(sorted(listed.group(1, 2)), ["task", "task2"])
        self.assertEqual(listed.group(3), listed.group(1))
        # Right picks the next; enter takes it without running, a second enter opens it.
        second = listed.group(2)
        self.keys(dashboard, "Right")
        self.wait_until(lambda: "❯ :o " + second + "\n" in self.screen(dashboard), "right did not pick the next")
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: "COMMAND · enter run" in self.screen(dashboard), "enter did not take it")
        self.assertIsNone(self.switched())
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: self.switched() is not None, "enter did not open it")
        target = self.switched()[-1]
        self.assertEqual(self.tmux("display-message", "-p", "-t", target, "#{session_name}"), second)

    def test_running_workspace_is_not_listed_twice(self):
        pane = self.create_task()
        self.assertEqual(self.listed_ids(), [pane])

    def rows_text(self, cwd=None):
        result = self.run_script("pimux-list.sh", cwd=cwd, args=("--rows",))
        self.assertEqual(result.returncode, 0, result.stderr)
        return [line.split(SEP)[2] for line in result.stdout.splitlines()]

    def test_row_does_not_repeat_the_session_name(self):
        # A managed session uses one name for branch, worktree, tmux session and
        # pi session; the row should say it once and name the project instead.
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "task")
        # The project column is the main repo (truncated to fit), not the
        # worktree dir, whose basename would just be "task" again.
        project = self.repo.name[:13] + "…"
        [row] = self.rows_text()
        self.assertEqual(row.count("task"), 1, row)
        self.assertIn(project, row)
        self.assertNotIn("pi ", row.split("task")[0])
        # The stopped row follows the same shape.
        self.tmux("kill-pane", "-t", pane)
        [row] = self.rows_text()
        self.assertEqual(row.count("task"), 1, row)
        self.assertIn(project, row)
        self.assertIn("merged", row)
        self.assertTrue(row.startswith("\x1b[38;5;245m○\x1b[0m "), row)

    def test_row_prefers_pi_session_name_to_tmux(self):
        pane = self.create_task()
        self.tmux("set-option", "-pu", "-t", pane, "@agent_session")
        self.tmux("rename-session", "-t", "=task", "renamed")
        self.assertIn("renamed", self.rows_text()[0])
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Refactor auth")
        [row] = self.rows_text()
        self.assertTrue(row.startswith("\x1b[38;2;169;182;101m▢\x1b[0m Refactor auth "), row)
        self.assertEqual(row.count("Refactor auth"), 1)
        self.assertNotIn("renamed", row)
        modified = self.registry.stat().st_mtime_ns
        self.assertEqual(self.listed_ids(), [pane])
        self.assertEqual(self.registry.stat().st_mtime_ns, modified)
        self.tmux("kill-pane", "-t", pane)
        self.assertIn("Refactor auth", self.rows_text()[0])
        self.assertEqual(self.registered()[self.session_target(self.worktree("task"))]["name"], "task")

    def test_row_shows_how_long_the_state_has_held(self):
        pane = self.create_task()
        for delta, unit, divisor in ((5, "s", 1), (2700, "m", 60), (7200, "h", 3600), (3 * 86400, "d", 86400)):
            with self.subTest(age=delta):
                since = int(time.time()) - delta
                self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
                self.tmux("set-option", "-p", "-t", pane, "@agent_since", str(since))
                [row] = self.rows_text()
                # The real clock can tick while the subprocess runs. Exact
                # boundary formatting is covered with a fixed clock in Go.
                match = re.search(rf"done\s+(\d+){unit}\b", row)
                self.assertIsNotNone(match, row)
                self.assertGreaterEqual(int(match[1]), delta // divisor)
                self.assertLessEqual(int(match[1]), (int(time.time()) - since) // divisor)
        # No stamp (pi predates it, or idle since start): no age, no error.
        self.tmux("set-option", "-pu", "-t", pane, "@agent_since")
        [row] = self.rows_text()
        plain = re.sub(r"\x1b\[[0-9;]*m", "", row)  # colour codes contain digits+m
        self.assertNotRegex(plain, r"\d+[smhd]\b")

    def paint_pi_screen(self, pane, *box):
        """Make a pane look like pi while a prompt is up: conversation, then the
        prompt widget in the box between two rules (question, choices, key
        hints), then the footer. The stub pi just sleeps, so we draw it."""
        screen = self.root / "screen"
        screen.write_text("I will push the branch now.\n\n──────────\n\n" + "\n".join(box) +
                          "\n\n──────────\n~/repo (task) • task\n↑430k ↓197k $82 50.9%/1.0M (auto)\n")
        return self.tmux("respawn-pane", "-k", "-t", pane, "bash", "-c", f"clear; cat {screen}; sleep 600")

    def test_blocked_row_shows_the_question_the_agent_is_waiting_on(self):
        pane = self.create_task()
        self.paint_pi_screen(pane, " Allow git push to origin?", "", " → Yes", "   No", "",
                             " ↑↓ navigate  enter select  escape/ctrl+c cancel")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Refactor auth")
        time.sleep(0.3)
        # The question goes alongside the name, not in its place.
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "wait")
        [row] = self.rows_text()
        self.assertIn("Allow git push to origin?", row)
        self.assertEqual(row.count("Refactor auth"), 1)
        # Never the key hints, the choices, the conversation above, or the footer.
        for noise in ("navigate", "Yes", "push the branch", "430k", "~/repo"):
            self.assertNotIn(noise, row)
        # Not blocked: the question goes away.
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        [row] = self.rows_text()
        self.assertIn("Refactor auth", row)
        self.assertNotIn("Allow git push", row)

    def test_action_output_streams_to_the_screen(self):
        # git's "Preparing worktree" progress goes to stderr; it must reach the
        # terminal live, not be swallowed into the error capture.
        result = self.run_script("pimux-list.sh", "task@", KEY="ctrl-n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Preparing worktree", result.stderr)
        self.assertEqual(list(self.root.glob("pimux-errors.*")), [], "capture file leaked")

    def test_resume_stopped_workspace_from_picker(self):
        workspace = self.stopped_task()
        result = self.run_script("pimux-list.sh", PICK=self.session_target(workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "task"], "cwd": str(workspace)})
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 2)

    def test_invalid_registry_neither_hides_rows_nor_starts_pi_with_the_wrong_name(self):
        workspace = self.stopped_task()
        for invalid in ("null", "{broken"):
            with self.subTest(registry=invalid):
                self.registry.write_text(invalid)
                self.assertEqual(self.listed_ids(), [str(workspace)])
                result = self.action("resume", workspace)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("sessions.json", result.stderr)
                self.assertEqual(self.registry.read_text(), invalid)
                self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "origin")

    def test_resume_running_workspace_jumps_without_duplicate(self):
        pane = self.create_task()
        result = self.action("resume", self.session_target(self.worktree("task")))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux("list-panes", "-s", "-t", "=task", "-F", "#{pane_id}"), pane)

    def test_shell_shortcut_opens_at_worktree_root(self):
        pane = self.create_task()
        result = self.run_script("pimux-list.sh", PICK=pane, KEY="ctrl-o")
        self.assertEqual(result.returncode, 0, result.stderr)
        windows = self.tmux("list-windows", "-t", "=task", "-F", "#{window_id}").splitlines()
        self.assertEqual(len(windows), 2)
        self.assertEqual(self.tmux("display-message", "-p", "-t", windows[-1], "#{pane_current_path}"),
                         str(self.worktree("task")))
        self.assertIn(pane, self.listed_ids())

    def test_shell_then_resume_reuses_workspace_session(self):
        workspace = self.stopped_task()
        result = self.action("shell", self.session_target(workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.action("resume", self.session_target(workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi()["args"], ["--session", self.first_id, "--name", "task"])
        self.assertEqual(len(self.tmux("list-windows", "-t", "=task").splitlines()), 2)

    def test_resume_and_shell_refuse_unrelated_session_name_collision(self):
        workspace = self.stopped_task()
        self.tmux("new-session", "-d", "-s", "task", "-c", str(self.root), "sleep", "600")
        for action in ("resume", "shell"):
            with self.subTest(action=action):
                result = self.action(action, self.session_target(workspace))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("another directory", result.stderr)
        self.assertFalse((self.root / "pi.json").exists())

    def test_stop_preserves_shell_window_and_workspace(self):
        pane = self.create_task()
        self.action("shell", pane)
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Refactor auth")
        marker = self.worktree("task") / "keep"
        marker.write_text("unfinished")
        result = self.run_script("pimux-list.sh", "y", PICK=pane, KEY="ctrl-x")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.tmux("list-panes", "-s", "-t", "=task").splitlines()), 1)
        self.assertEqual(marker.read_text(), "unfinished")
        self.assertIn("task", self.git("branch", "--format=%(refname:short)"))
        session = self.tmux("display-message", "-p", "-t", "=task:", "#{session_id}")
        self.assertCountEqual(self.listed_ids(), [session, "pi:" + self.first_id])
        self.assertIn("Refactor auth", " ".join(self.rows_text()))

    def prompts(self):
        path = self.root / "prompts"
        return path.read_text().splitlines() if path.exists() else []

    def footers(self):
        path = self.root / "footers"
        return path.read_text().splitlines() if path.exists() else []

    def test_prompt_question_is_folded_to_the_terminal_width(self):
        # fzf truncates a long --prompt at the popup edge, so the question goes
        # in --header, folded by the real terminal width read from /dev/tty
        # (stdout is captured and stderr tee'd, so tput would otherwise say 80).
        workspace = self.stopped_task()
        # Record the raw --header so we can see the fold, not the re-joined text.
        self.executable("fzf", '''#!/usr/bin/env python3
import os, sys
from pathlib import Path
for a in sys.argv:
    if a.startswith("--header="):
        Path(os.environ["TEST_DIR"], "raw-header").write_text(a[len("--header="):])
    if a.startswith("--prompt="):
        Path(os.environ["TEST_DIR"], "raw-prompt").write_text(a[len("--prompt="):])
sys.exit(130)
''')
        self.action("remove", workspace, COLUMNS="40")
        lines = (self.root / "raw-header").read_text().rstrip("\n").split("\n")
        self.assertGreater(len(lines), 1, "long question was not folded")
        self.assertLessEqual(max(len(l) for l in lines), 40 - 4)
        # Wrapping keeps spaces and may split a long temporary path mid-word.
        self.assertEqual("".join(lines[:-1]), f"Remove {workspace} and branch task? Type y, yes or task to confirm:")
        self.assertEqual(lines[-1], "ctrl-d to force")
        # The input row has its own short prompt, so typing is on a new line.
        self.assertEqual((self.root / "raw-prompt").read_text(), "> ")

    def test_stop_prompt_names_the_session_not_the_pane_id(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "task")
        self.action("stop", pane)
        prompt = self.prompts()[-1]
        self.assertIn("Stop Pi in task?", prompt)
        self.assertNotIn(pane, prompt)
        self.assertNotIn("$", prompt)
        # A distinct pi session label is shown alongside the tmux session.
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Refactor auth")
        self.action("stop", pane)
        self.assertIn("Stop Pi in task (Refactor auth)?", self.prompts()[-1])
        # Declining left everything running.
        self.assertIn(pane, self.listed_ids())

    def test_stop_declined_or_escaped_returns_to_list(self):
        pane = self.create_task()
        for how in ({"answer": ""}, {"answer": "n"}, {"NEW_CANCEL": "1"}):
            with self.subTest(how=how):
                result = self.action("stop", pane, **how)
                self.assertEqual(result.returncode, 130, result.stderr)
                self.assertIn(pane, self.listed_ids())

    def test_stop_confirmed_returns_to_list_without_the_row(self):
        pane = self.create_task()
        result = self.run_script("pimux-list.sh", "y", PICK=pane, KEY="ctrl-x", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(pane, self.listed_ids())
        # The list was shown again after the stop, then Esc closed it.
        self.assertEqual((self.root / "picker-count").read_text(), "2")

    def test_stop_remembers_switched_git_workspace_and_does_not_make_it_removable(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        self.git("switch", "-qc", "prefix/different-description", cwd=workspace)
        self.registry.write_text("{}")  # A live association identifies a previously pruned worktree.
        self.assertEqual(self.listed_ids(), [pane])
        self.assertEqual(self.registered()[self.session_target(workspace)]["branch"], "prefix/different-description")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Review fixes")
        result = self.action("stop", pane, "y")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.listed_ids(), [self.session_target(workspace)])
        self.assertIn("Review fixes", self.rows_text()[0])
        self.assertNotIn("merged", self.rows_text()[0])
        result = self.action("remove", workspace, PROMPT_KEY="ctrl-d")
        self.assertIn("branch has changed", result.stderr)
        (self.root / "pi.json").unlink()
        result = self.action("resume", self.session_target(workspace))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "Review fixes"], "cwd": str(workspace)})
        self.assertEqual(self.listed_ids(), [self.tmux("list-panes", "-t", "=task", "-F", "#{pane_id}")])

    def test_explicit_stop_remembers_manual_pi_but_not_other_panes_or_nested_worktrees(self):
        task = self.create_task()
        (self.root / "pi.json").unlink()
        self.git("worktree", "add", "-qb", "manual", str(self.root / "elsewhere"))
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=origin:", "-c", str(self.repo), "sleep", "600")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", self.second_id)
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Main review")
        result = self.action("stop", pane, "y")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.listed_ids(), [task, self.session_target(self.repo)])
        self.assertIn("Main review", self.rows_text()[1])
        result = self.action("remove", self.repo, PROMPT_KEY="ctrl-d")
        self.assertIn("not a managed workspace", result.stderr)
        result = self.action("resume", self.session_target(self.repo))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.second_id, "--name", "Main review"], "cwd": str(self.repo)})
        self.assertEqual(len(self.listed_ids()), 2)
        self.assertEqual(self.tmux("show-option", "-qv", "-t", "=origin:", "@pimux_workspace"), "")

    def test_manual_stop_and_resume_leave_a_user_locked_worktree_alone(self):
        path = self.root / "manual"
        self.git("worktree", "add", "-qb", "users/topic", str(path))
        self.git("worktree", "lock", "--reason", "personal", str(path))
        pane = self.tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "manual", "-c", str(path), "sleep", "600")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", self.first_id)
        self.tmux("set-option", "-p", "-t", pane, "@pimux_agent_workspace", str(path))
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        self.assertEqual(self.listed_ids(), [self.session_target(path)])
        self.assertIn("not a managed workspace", self.action("remove", path, PROMPT_KEY="ctrl-d").stderr)
        self.assertEqual(self.action("resume", self.session_target(path)).returncode, 0)
        self.assertEqual(self.wait_for_pi()["cwd"], str(path))
        self.assertIn("locked personal", self.git("worktree", "list", "--porcelain"))

    def test_stop_outside_git_is_explicit_and_pruned_when_directory_goes_away(self):
        directory = self.root / "notes"
        directory.mkdir()
        pane = self.tmux("new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "notes", "-c", str(directory), "sleep", "600")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.assertEqual(self.listed_ids(), [pane])
        self.assertEqual(self.registered(), {})
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", self.first_id)
        self.action("stop", pane, "y")
        self.assertEqual(self.listed_ids(), [self.session_target(directory)])
        scope = self.root / "scope"
        scope.write_text(str(self.repo))
        self.assertEqual(self.run_script("pimux-list.sh", args=("--rows",), PIMUX_SCOPE_FILE=str(scope)).stdout, "")
        result = self.action("resume", self.session_target(directory))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "notes"], "cwd": str(directory)})
        self.tmux("kill-session", "-t", "=notes")
        directory.rmdir()
        self.assertEqual(self.listed_ids(), [])
        self.assertEqual(self.registered(), {})

    def test_stop_leaves_pi_running_if_the_registry_cannot_be_saved(self):
        pane = self.create_task()
        self.registry.write_text("{broken")
        result = self.action("stop", pane, "y")
        self.assertIn("sessions.json", result.stderr)
        self.assertEqual(self.listed_ids(), [pane])
        self.assertEqual(self.registry.read_text(), "{broken")

    def test_stop_rejects_non_pi_panes(self):
        result = self.action("stop", "%0", "y")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("no longer running", result.stderr)
        self.tmux("display-message", "-p", "-t", "%0", "#{pane_id}")

    def test_remove_requires_confirmation_then_removes_only_workspace(self):
        workspace = self.stopped_task()
        for how in ({"answer": ""}, {"answer": "wrong"}, {"NEW_CANCEL": "1"}):
            with self.subTest(how=how):
                result = self.action("remove", workspace, **how)
                self.assertEqual(result.returncode, 130, result.stderr)
                self.assertTrue(workspace.exists())
        self.assertIn("--ghost=type y or yes, then Enter to remove", json.loads((self.root / "name-fzf.json").read_text()))
        result = self.run_script("pimux-list.sh", "YeS", PICK=self.session_target(workspace), KEY="ctrl-d", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(workspace.exists())
        self.assertTrue(self.repo.exists())
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.listed_ids(), [])
        # Back to the (now empty) list after removal, then Esc closed it.
        self.assertEqual((self.root / "picker-count").read_text(), "2")

    def clove_calls(self):
        path = self.root / "clove.log"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_worktree_setting_defaults_to_git_and_refuses_unknown_tools(self):
        for value in (None, "git"):
            with self.subTest(value=value):
                if value:
                    self.tmux("set-option", "-g", "@pimux-worktree", value)
                name = f"task-{value}"
                result = self.run_script("pimux-new.sh", name + "@", CLOVE_MANAGED="1")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.worktree(name).is_dir())
        self.tmux("set-option", "-g", "@pimux-worktree", "clvoe")
        result = self.run_script("pimux-new.sh", "typo@", CLOVE_MANAGED="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unknown @pimux-worktree", result.stderr)
        self.assertFalse(self.worktree("typo").exists())
        self.assertEqual(self.clove_calls(), [])

    def test_clove_repo_creates_a_clone_instead_of_a_worktree(self):
        self.tmux("set-option", "-g", "@pimux-worktree", "clove")
        hook = self.repo / ".pi" / "worktree-setup"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\ntouch hook-ran\n")
        hook.chmod(0o755)
        head = self.git("rev-parse", "HEAD")
        result = self.run_script("pimux-new.sh", "task@", CLOVE_MANAGED="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        clone = self.root / "clones" / "task" / self.repo.name
        self.assertEqual(self.wait_for_pi(), {"args": ["--name", "task"], "cwd": str(clone)})
        self.assertIn(["-C", str(self.repo), "new", "--json", "--no-cd", "--no-fetch", "--base", head, "--", "task"],
                      self.clove_calls())
        self.assertFalse((clone / "hook-ran").exists())  # clove runs the repo's setup steps
        self.assertFalse((self.repo / ".worktrees").exists())

    def switched_clone(self):
        self.tmux("set-option", "-g", "@pimux-worktree", "clove")
        result = self.run_script("pimux-new.sh", "task@", CLOVE_MANAGED="1", CLOVE_ROOT=str(self.repo / ".worktrees"))
        self.assertEqual(result.returncode, 0, result.stderr)
        clone = self.worktree("task") / self.repo.name
        self.assertEqual(self.wait_for_pi()["cwd"], str(clone))
        (self.root / "pi.json").unlink()
        pane = self.tmux("list-panes", "-t", "=task", "-F", "#{pane_id}")
        self.tmux("set-option", "-p", "-t", pane, "@pimux_agent_workspace", str(clone))
        self.git("switch", "-qc", "prefix/different-description", cwd=clone)
        return pane, clone

    def test_protect_records_clove_identity_before_discovery(self):
        pane, clone = self.switched_clone()
        self.registry.write_text("{}")
        self.tmux("rename-session", "-t", "=task", "review")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Review clone")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session_id", "pi-clone")
        self.assertEqual(self.pimux("protect", pane).returncode, 0)
        self.assertEqual(self.registered()["pi:pi-clone"], {
            "path": str(clone), "main": str(self.repo), "branch": "prefix/different-description", "name": "task", "clone": True,
            "tmux_name": "review", "tmux_id": self.tmux("display-message", "-p", "-t", pane, "#{session_id}"),
            "pane": self.handle(pane), "pi_name": "Review clone", "pi_id": "pi-clone"})
        self.tmux("kill-pane", "-t", pane)
        self.assertEqual(self.action("resume", "pi:pi-clone").returncode, 0)
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", "pi-clone", "--name", "Review clone"], "cwd": str(clone)})

    def test_recovers_stopped_clove_clone_by_clone_name_without_registry(self):
        pane, clone = self.switched_clone()
        self.tmux("kill-pane", "-t", pane)
        self.registry.write_text("{}")
        self.git("branch", "-m", "task", "original")  # No branch named after the clone.
        calls = self.clove_calls()
        self.assertEqual(self.listed_ids(), [str(clone)])
        self.assertIn("task", self.rows_text()[0])
        self.assertIn("changed", self.rows_text()[0])
        self.assertEqual(self.clove_calls(), calls)
        result = self.action("remove", clone, "prefix/different-description")  # Not the clone name.
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertIn("Type y, yes or task to confirm", self.prompts()[-1])
        self.assertIn("locked clove clone:", self.git("worktree", "list", "--porcelain"))
        # A Git-only clone can still open a shell, but its path cannot identify a Pi session.
        self.assertIn("/reload", self.action("resume", clone).stderr)
        self.assertFalse((self.root / "pi.json").exists())
        result = self.action("shell", clone)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux("display-message", "-p", "-t", "=task:", "#{pane_current_path}"), str(clone))
        self.assertEqual(self.listed_ids(), [self.tmux("display-message", "-p", "-t", "=task:", "#{session_id}")])

    def test_picker_removes_switched_clone_but_keeps_both_unmerged_branches(self):
        pane, clone = self.switched_clone()
        self.tmux("kill-pane", "-t", pane)
        self.commit("one", cwd=clone)
        self.git("branch", "-f", "task", "prefix/different-description")
        self.commit("two", cwd=clone)
        self.git("tag", "prefix/different-description", "main")  # Git may shorten the branch to heads/...
        refs = self.git("show-ref")
        result = self.run_script("pimux-list.sh", "task", PICK=self.session_target(clone), KEY="ctrl-d", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(clone.exists())
        prompt = self.prompts()[-1]
        self.assertIn("branch prefix/different-description", prompt)
        self.assertIn("all branches kept", prompt)
        self.assertIn("Type y, yes or task to confirm", prompt)
        self.assertNotIn("and branch task", prompt)
        self.assertNotIn("unmerged", prompt)
        check = ["-C", str(self.repo), "list", "--fast", "--json"]
        self.assertEqual(self.clove_calls()[-3:], [check, check, ["-C", str(self.repo), "rm", "--keep-branch", "--", "task"]])
        self.assertEqual(self.git("show-ref"), refs)
        self.assertEqual(self.registered(), {})

    def test_switched_clone_requires_unique_mounted_clove_identity_and_attached_head(self):
        pane, clone = self.switched_clone()
        registry = self.root / "clove.json"
        entry, = json.loads(registry.read_text())
        prompts = self.prompts()
        for entries in ([], [dict(entry, mounted=False)], [dict(entry, name="other")],
                        [dict(entry, path=str(self.root))], [entry, entry], [entry, dict(entry, name="alias")]):
            with self.subTest(entries=entries):
                registry.write_text(json.dumps(entries))
                result = self.action("remove", pane, PROMPT_KEY="ctrl-d")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("clove clone", result.stderr.lower())
        registry.write_text(json.dumps([entry]))
        self.git("switch", "-q", "--detach", cwd=clone)
        result = self.action("remove", pane, PROMPT_KEY="ctrl-d")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self.prompts(), prompts)
        self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, "@agent_name"), "pi")
        self.assertFalse(any("rm" in call for call in self.clove_calls()))

    def test_force_rechecks_switched_clone_and_branch_before_stopping_pi(self):
        pane, clone = self.switched_clone()
        for change in (f"git -C {shlex.quote(str(clone))} switch -qc another",
                       f"git -C {shlex.quote(str(clone))} switch -q task",
                       'echo "[]" > "$TEST_DIR/clove.json"'):
            with self.subTest(change=change):
                self.git("switch", "-q", "prefix/different-description", cwd=clone)
                self.executable("fzf", f"""#!/bin/sh
set -e
{change}
printf '\\nctrl-d\\n'
""")
                calls = len(self.clove_calls())
                result = self.action("remove", pane)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(self.clove_calls()[calls:], [["-C", str(self.repo), "list", "--fast", "--json"]] * 2)
                self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, "@agent_name"), "pi")
                self.assertTrue(clone.exists())

    def test_worktrunk_creates_and_removes_workspaces(self):
        self.tmux("set-option", "-g", "@pimux-worktree", "worktrunk")
        hook = self.repo / ".pi" / "worktree-setup"
        hook.parent.mkdir()
        hook.write_text("#!/bin/sh\ntouch hook-ran\n")
        hook.chmod(0o755)
        head = self.git("rev-parse", "HEAD")
        pane = self.create_task()
        workspace = self.worktree("task")
        self.assertFalse((workspace / "hook-ran").exists())  # worktrunk runs its own hooks
        self.tmux("kill-pane", "-t", pane)
        self.assertEqual(self.listed_ids(), [self.session_target(workspace)])
        result = self.run_script("pimux-list.sh", "task", PICK=self.session_target(workspace), KEY="ctrl-d", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in (self.root / "wt.log").read_text().splitlines()]
        self.assertEqual(calls, [
            ["-C", str(self.repo), "switch", "--create", "--base", head, "--path", str(workspace),
             "--no-cd", "task"],
            ["-C", str(self.repo), "remove", "--foreground", "--no-delete-branch", "task"]])
        self.assertFalse(workspace.exists())
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")

    def test_stopped_clone_with_ignored_deps_is_removed_through_clove(self):
        self.tmux("set-option", "-g", "@pimux-worktree", "clove")
        result = self.run_script("pimux-new.sh", "task@", CLOVE_MANAGED="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        self.tmux("kill-pane", "-t", self.tmux("list-panes", "-t", "=task", "-F", "#{pane_id}"))
        clone = self.root / "clones" / "task" / self.repo.name
        with open(self.repo / ".git" / "info" / "exclude", "a") as f:
            f.write("deps/\n")
        (clone / "deps").mkdir()
        (clone / "deps" / "lib").write_text("")
        self.assertEqual(self.listed_ids(), [self.session_target(clone)])
        self.assertRegex(self.rows_text()[0], r"merged\s")
        result = self.run_script("pimux-list.sh", "task", PICK=self.session_target(clone), KEY="ctrl-d", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["-C", str(self.repo), "rm", "--keep-branch", "--", "task"], self.clove_calls())
        self.assertFalse(clone.exists())
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.listed_ids(), [])

    def test_remove_done_requires_confirmation_then_stops_and_removes(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        for how in ({"answer": ""}, {"answer": "wrong"}, {"NEW_CANCEL": "1"}):
            with self.subTest(how=how):
                result = self.action("remove", pane, **how)
                self.assertEqual(result.returncode, 130, result.stderr)
                self.assertTrue(workspace.exists())
                self.assertIn(pane, self.listed_ids())
        self.assertIn("Stop Pi in task", self.prompts()[-1])
        self.assertIn(f"remove {workspace} and branch task", self.prompts()[-1])
        result = self.run_script("pimux-list.sh", "y", PICK=pane, KEY="ctrl-d", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(workspace.exists())
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id}"), "%0")
        self.assertEqual((self.root / "picker-count").read_text(), "2")

    def test_remove_live_pi_requires_done_state(self):
        pane = self.create_task()
        for state in ("", "busy", "wait", "unknown"):
            with self.subTest(state=state):
                self.tmux("set-option", "-p", "-t", pane, "@agent_state", state)
                result = self.action("remove", pane, "task")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("not done", result.stderr)
                self.assertTrue(self.worktree("task").exists())
                self.assertIn(pane, self.listed_ids())

    def test_remove_done_refuses_other_panes_in_workspace(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        nested = self.worktree("task") / "nested"
        nested.mkdir()
        for directory in (self.worktree("task"), nested):
            with self.subTest(directory=directory):
                other = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}",
                                  "-c", str(directory), "sleep", "600")
                result = self.action("remove", pane, "task")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("in use", result.stderr)
                self.assertIn(pane, self.listed_ids())
                self.assertIn(other, self.tmux("list-panes", "-a", "-F", "#{pane_id}").splitlines())
                self.tmux("kill-pane", "-t", other)

    def test_remove_done_keeps_pi_running_if_workspace_is_unsafe(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        marker = workspace / "keep"
        marker.write_text("unfinished")
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("files", result.stderr)
        self.assertEqual(marker.read_text(), "unfinished")
        self.assertIn(pane, self.listed_ids())
        marker.unlink()
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-qm", "unfinished", "--allow-empty", cwd=workspace)
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("not merged", result.stderr)
        self.assertTrue(workspace.exists())
        self.assertIn(pane, self.listed_ids())

    def test_remove_done_rechecks_state_after_confirmation(self):
        pane = self.create_task()
        for state in ("busy", "wait", ""):
            with self.subTest(state=state):
                self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
                self.executable("fzf", f'''#!/usr/bin/env bash
tmux set-option -p -t {pane} @agent_state '{state}'
printf '%s\\n' task
''')
                result = self.action("remove", pane, "task")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("not done", result.stderr)
                self.assertTrue(self.worktree("task").exists())
                self.assertIn(pane, self.listed_ids())

    def test_remove_done_rechecks_files_after_confirmation(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        self.executable("fzf", f'''#!/usr/bin/env python3
from pathlib import Path
Path({str(workspace / "new-work")!r}).write_text("keep")
print("task")
''')
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("files", result.stderr)
        self.assertEqual((workspace / "new-work").read_text(), "keep")
        self.assertIn(pane, self.listed_ids())

    def test_remove_done_rechecks_other_panes_after_confirmation(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        self.executable("fzf", f'''#!/usr/bin/env python3
import subprocess
subprocess.check_call(["tmux", "new-window", "-d", "-c", {str(workspace)!r}, "sleep", "600"])
print("task")
''')
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("in use", result.stderr)
        self.assertTrue(workspace.exists())
        self.assertIn(pane, self.listed_ids())
        self.assertEqual(len(self.tmux("list-panes", "-a", "-F", "#{pane_id}").splitlines()), 3)

    def test_remove_done_rechecks_pane_location_after_confirmation(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        self.executable("fzf", f'''#!/usr/bin/env bash
tmux respawn-pane -k -t {pane} -c "$TEST_DIR" -- sleep 600
printf '%s\\n' task
''')
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("moved", result.stderr)
        self.assertTrue(self.worktree("task").exists())
        self.assertIn(pane, self.listed_ids())

    def test_remove_done_git_failure_leaves_a_shell_and_workspace(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        real_git = shutil.which("git")
        self.executable("git", f'''#!/usr/bin/env python3
import os, sys
if "worktree" in sys.argv and "remove" in sys.argv:
    print("simulated removal failure", file=sys.stderr)
    sys.exit(1)
os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])
''')
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("simulated removal failure", result.stderr)
        self.assertTrue(self.worktree("task").exists())
        self.assertIn("task", self.git("branch", "--format=%(refname:short)"))
        self.assertEqual(self.tmux("display-message", "-p", "-t", pane, "#{pane_current_path}"), str(self.repo))
        for option in ("@agent_name", "@agent_state", "@agent_session", "@agent_since"):
            self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, option), "")
        self.assertIn(self.tmux("display-message", "-p", "-t", "=task:", "#{session_id}"), self.listed_ids())
        self.assertIn("locked pimux:", self.git("worktree", "list", "--porcelain"))

    def test_remove_done_from_its_own_popup_finishes_before_session_closes(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        self.remove_from_own_popup(KEY="ctrl-d", PICK=pane, NEW_NAME="task", KEY_ONCE="1")

    def test_force_remove_from_its_own_popup_finishes_before_session_closes(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        self.make_unsafe(self.worktree("task"))
        # Closed after the popup's own session, in the same tmux command list.
        self.tmux("new-session", "-d", "-s", "unrelated", "-c", str(self.worktree("task")), "sleep", "600")
        self.remove_from_own_popup(KEY="ctrl-d", PICK=pane, NEW_NAME="", PROMPT_KEY="ctrl-d", KEY_ONCE="1")
        self.assertNotEqual(subprocess.run([TMUX, "-S", self.socket, "has-session", "-t", "=unrelated"],
                                           capture_output=True).returncode, 0)
        self.assertEqual(self.registered(), {})

    def remove_from_own_popup(self, **keys):
        workspace = self.worktree("task")
        # Exercise even the last session on the server. A plain kill-pane
        # would close the popup and terminate the action before Git cleanup.
        self.tmux("kill-session", "-t", "origin")
        for key, value in keys.items():
            self.tmux("set-environment", "-g", key, value)
        master, slave = os.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        env = dict(self.env, TERM="xterm-256color")
        env.pop("TMUX", None)
        client = popup = None
        try:
            client = subprocess.Popen([TMUX, "-S", self.socket, "attach-session", "-t", "task"],
                                      stdin=slave, stdout=slave, stderr=slave, env=env)
            for _ in range(100):
                if self.tmux("list-clients"):
                    break
                time.sleep(0.02)
            self.assertTrue(self.tmux("list-clients"), "test client did not attach")
            popup = subprocess.Popen([TMUX, "-S", self.socket, "display-popup", "-E",
                                      "-d", str(workspace), str(BINARY), "list"],
                                     env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and client.poll() is None:
                if select.select([master], [], [], 0.05)[0]:
                    os.read(master, 65536)
            self.assertIsNotNone(client.poll(), "removal did not close the session")
            popup.communicate(timeout=3)
            self.assertFalse(workspace.exists())
            self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
            for _ in range(100):
                if not list(self.root.glob("pimux-errors.*")):
                    break
                time.sleep(0.02)
            self.assertEqual(list(self.root.glob("pimux-errors.*")), [], "error capture leaked")
        finally:
            for process in (popup, client):
                if process is not None:
                    if process.poll() is None:
                        process.terminate()
                    process.communicate(timeout=3)
            os.close(master)
            os.close(slave)

    def test_action_error_pauses_then_returns_to_list(self):
        workspace = self.stopped_task()
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-qm", "unfinished", "--allow-empty", cwd=workspace)
        result = self.run_script("pimux-list.sh", "task", PICK=self.session_target(workspace), KEY="ctrl-d", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "picker-count").read_text(), "2")
        self.assertTrue(workspace.exists())
        # The error streams live to the screen (stderr) as it happens, and is
        # re-shown once on a cleared screen before an fzf pause (so Esc works,
        # unlike read -p) leads back to the list.
        self.assertEqual(result.stderr.count("not merged"), 1)
        self.assertEqual(result.stdout.count("not merged"), 1)
        self.assertNotIn("Press Enter", result.stdout)
        self.assertEqual(self.footers()[-1], "enter/esc back to list")
        self.assertEqual(list(self.root.glob("pimux-errors.*")), [], "error capture file leaked")

    def test_remove_refuses_unmerged_commits_then_allows_merged(self):
        workspace = self.stopped_task()
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                 "commit", "-qm", "unfinished", "--allow-empty", cwd=workspace)
        result = self.action("remove", workspace, "task")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not merged", result.stderr)
        self.assertTrue(workspace.exists())
        self.git("merge", "--ff-only", "task")
        result = self.action("remove", workspace, "task")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(workspace.exists())

    def test_remove_refuses_untracked_staged_and_ignored_files(self):
        workspace = self.stopped_task()
        marker = workspace / "keep"
        for state in ("untracked", "staged", "ignored"):
            with self.subTest(state=state):
                marker.write_text("keep")
                if state == "staged":
                    self.git("add", "keep", cwd=workspace)
                elif state == "ignored":
                    (self.repo / ".git" / "info" / "exclude").write_text("keep\n")
                result = self.action("remove", workspace, "task")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("files", result.stderr)
                self.assertEqual(marker.read_text(), "keep")
                self.git("reset", "--quiet", cwd=workspace)
                marker.unlink()

    def test_remove_refuses_active_agents_and_shells_in_subdirectories(self):
        pane = self.create_task()
        result = self.action("remove", self.worktree("task"), "task")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("in use", result.stderr)
        self.tmux("kill-pane", "-t", pane)
        nested = self.worktree("task") / "nested"
        nested.mkdir()
        self.tmux("new-window", "-d", "-c", str(nested), "sleep", "600")
        result = self.action("remove", self.worktree("task"), "task")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("in use", result.stderr)

    def test_remove_fails_closed_if_tmux_pane_check_fails(self):
        workspace = self.stopped_task()
        result = self.action("remove", workspace, "task", FAIL_LIST_PANES="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not check active tmux panes", result.stderr)
        self.assertTrue(workspace.exists())
        self.assertIn("task", self.git("branch", "--format=%(refname:short)"))

    def test_remove_respects_git_worktree_lock(self):
        workspace = self.stopped_task()
        self.git("worktree", "lock", str(workspace))
        result = self.action("remove", workspace, "task")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(workspace.exists())
        self.assertIn("task", self.git("branch", "--format=%(refname:short)"))

    def test_remove_rechecks_for_changes_after_confirmation(self):
        workspace = self.stopped_task()
        real_git = shutil.which("git")
        self.executable("git", f'''#!/usr/bin/env python3
import os, sys
from pathlib import Path
root = Path(os.environ["TEST_DIR"])
if "status" in sys.argv:
    checked = root / "checked"
    if checked.exists():
        (Path(sys.argv[2]) / "new-work").write_text("keep")
    checked.touch()
os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])
''')
        result = self.action("remove", workspace, "task")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((workspace / "new-work").read_text(), "keep")

    def test_resume_failure_preserves_existing_workspace(self):
        workspace = self.stopped_task()
        result = self.action("resume", self.session_target(workspace), FAIL_NEW="1")
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(workspace.exists())
        self.assertIn("task", self.git("branch", "--format=%(refname:short)"))

    def test_remove_refuses_unmanaged_or_changed_branches(self):
        result = self.action("remove", self.repo, "main")
        self.assertNotEqual(result.returncode, 0)
        workspace = self.stopped_task()
        self.git("checkout", "-qb", "other", cwd=workspace)
        result = self.action("remove", workspace, "task")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("branch has changed", result.stderr)
        self.assertTrue(workspace.exists())

    def make_unsafe(self, workspace):
        """Two unmerged commits, then a modified, an untracked and an ignored file."""
        (workspace / "tracked").write_text("committed")
        self.git("add", "tracked", cwd=workspace)
        self.commit("one", cwd=workspace)
        self.commit("two", cwd=workspace)
        (workspace / "tracked").write_text("modified")
        (workspace / "untracked").write_text("new")
        with open(self.exclude_file(), "a") as f:
            f.write("*.log\n")
        (workspace / "debug.log").write_text("ignored")

    def test_force_remove_closes_every_pane_and_discards_work(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        self.make_unsafe(workspace)
        # A shell window of the task session elsewhere, and an unrelated
        # session's pane cd'd into the workspace.
        self.tmux("new-window", "-d", "-t", "=task:", "-c", str(self.root), "sleep", "600")
        (workspace / "nested").mkdir()
        self.tmux("new-window", "-d", "-t", "origin:", "-c", str(workspace / "nested"), "sleep", "600")
        result = self.run_script("pimux-list.sh", PICK=pane, KEY="ctrl-d", KEY_ONCE="1", PROMPT_KEY="ctrl-d")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ctrl-d to force: stops Pi (busy), closes 2 panes, "
                      "discards 2 unmerged commits and 3 changed files", self.prompts()[-1])
        self.assertFalse(workspace.exists())
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.git("worktree", "list", "--porcelain").count("worktree "), 1)
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "origin")
        self.assertEqual(self.tmux("list-panes", "-a", "-F", "#{pane_id}"), "%0")
        self.assertEqual(self.registered(), {})
        # Back to the (now empty) list after removal, then Esc closed it.
        self.assertEqual((self.root / "picker-count").read_text(), "2")

    def test_force_line_appears_when_safe_removal_is_refused(self):
        workspace = self.stopped_task()
        self.commit("unfinished", cwd=workspace)
        result = self.action("remove", workspace, NEW_CANCEL="1")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.prompts()[-1], f"Remove {workspace} and branch task? Safe removal is refused: "
                         "workspace has commits not merged into the main checkout's HEAD. "
                         "ctrl-d to force: discards 1 unmerged commit")
        self.assertEqual(self.footers()[-1], "ctrl-d force · esc back")
        self.assertNotIn("yes", (self.root / "name-fzf.json").read_text())
        self.assertEqual(self.action("remove", workspace, "yes").returncode, 130)
        self.assertTrue(workspace.exists())
        # A removable workspace keeps the typed confirmation; ctrl-d skips it.
        self.git("merge", "-q", "task")
        self.action("remove", workspace, NEW_CANCEL="1")
        self.assertEqual(self.prompts()[-1], f"Remove {workspace} and branch task? Type y, yes or task to confirm: "
                                             "ctrl-d to force")
        self.assertEqual(self.footers()[-1], "enter remove · ctrl-d force · esc back")
        result = self.action("remove", workspace, PROMPT_KEY="ctrl-d")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(workspace.exists())

    def test_typing_the_name_never_forces(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        self.make_unsafe(workspace)
        shell = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=task:", "sleep", "600")
        for state, reason in (("busy", "not done"), ("done", "in use")):
            with self.subTest(state=state):
                self.tmux("set-option", "-p", "-t", pane, "@agent_state", state)
                result = self.action("remove", pane, "task")
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertIn("ctrl-d to force", self.prompts()[-1])
                self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, "@agent_name"), "pi")
                self.assertIn(shell, self.tmux("list-panes", "-a", "-F", "#{pane_id}").splitlines())
                self.assertEqual((workspace / "untracked").read_text(), "new")
                self.assertEqual((workspace / "debug.log").read_text(), "ignored")
                self.assertIn("task", self.git("branch", "--format=%(refname:short)"))
                self.assertIn(self.session_target(workspace), self.registered())
                self.assert_git_removal_blocked(workspace)

    def test_force_refuses_a_pane_in_another_workspace(self):
        pane = self.create_task()
        other = self.worktree("other")
        self.git("worktree", "add", "-qb", "other", str(other))
        self.tmux("respawn-pane", "-k", "-t", pane, "-c", str(other), "sleep", "600")
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        prompts = self.prompts()
        result = self.action("remove", pane, PROMPT_KEY="ctrl-d")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("moved", result.stderr)
        self.assertEqual(self.prompts(), prompts)
        self.assertTrue(other.exists())
        self.assertTrue(self.worktree("task").exists())

    def test_force_rechecks_the_pi_pane_after_confirmation(self):
        pane = self.create_task()
        self.executable("fzf", f'''#!/usr/bin/env bash
tmux respawn-pane -k -t {pane} -c "$TEST_DIR" -- sleep 600
tmux set-option -p -t {pane} @agent_name pi
printf '\\nctrl-d\\n'
''')
        result = self.action("remove", pane)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("moved", result.stderr)
        self.assertIn(pane, self.listed_ids())
        self.assertTrue(self.worktree("task").exists())
        self.assert_git_removal_blocked(self.worktree("task"))

    def test_force_rechecks_the_associated_session_after_confirmation(self):
        session, _ = self.leave_task_as_shell()
        self.executable("fzf", f'''#!/usr/bin/env bash
tmux set-option -t '{session}' @pimux_workspace "$TEST_DIR"
printf '\\nctrl-d\\n'
''')
        result = self.action("remove", session)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("moved", result.stderr)
        self.assertTrue(self.worktree("task").exists())

    def test_force_never_clears_a_lock_pimux_does_not_own(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        self.commit("unfinished", cwd=workspace)
        self.git("worktree", "unlock", str(workspace))
        prompts = len(self.prompts())
        for lock in ((), ("--reason", "pimux: /other/socket")):  # a user's, another server's
            with self.subTest(lock=lock):
                self.git("worktree", "lock", *lock, str(workspace))
                result = self.action("remove", pane, PROMPT_KEY="ctrl-d")
                self.git("worktree", "unlock", str(workspace))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("locked", result.stderr)
                self.assertEqual(len(self.prompts()), prompts)  # Force could not override it either.
        # A foreign lock taken while the prompt is open stops force before it acts.
        self.executable("fzf", f'''#!/usr/bin/env python3
import subprocess, sys
subprocess.check_call(["git", "-C", {str(self.repo)!r}, "worktree", "lock", "--reason", "pimux: /other/socket",
                       {str(workspace)!r}])
print()
print("ctrl-d")
sys.exit(1)
''')
        result = self.action("remove", pane)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("locked", result.stderr)
        self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, "@agent_state"), "busy")
        self.assertIn(pane, self.listed_ids())
        self.assertIn("task", self.git("branch", "--format=%(refname:short)"))
        self.assertIn("locked pimux: /other/socket", self.git("worktree", "list", "--porcelain"))

    def test_force_remove_through_worktrunk(self):
        self.tmux("set-option", "-g", "@pimux-worktree", "worktrunk")
        pane = self.create_task()
        workspace = self.worktree("task")
        self.make_unsafe(workspace)
        result = self.action("remove", pane, PROMPT_KEY="ctrl-d")
        self.assertEqual(result.returncode, 130, result.stderr)
        calls = [json.loads(line) for line in (self.root / "wt.log").read_text().splitlines()]
        self.assertEqual(calls[-1], ["-C", str(self.repo), "remove", "--foreground", "--no-delete-branch",
                                     "--force", "task"])
        self.assertFalse(workspace.exists())
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "origin")

    def test_force_remove_through_clove(self):
        self.tmux("set-option", "-g", "@pimux-worktree", "clove")
        result = self.run_script("pimux-new.sh", "task@", CLOVE_MANAGED="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        pane = self.tmux("list-panes", "-t", "=task", "-F", "#{pane_id}")
        clone = self.root / "clones" / "task" / self.repo.name
        self.make_unsafe(clone)
        result = self.action("remove", pane, PROMPT_KEY="ctrl-d")
        self.assertEqual(result.returncode, 130, result.stderr)
        # The clone's ignored files are its dependencies, kept in clove's trash.
        self.assertIn("discards 2 unmerged commits and 2 changed files", self.prompts()[-1])
        self.assertEqual(self.clove_calls()[-1], ["-C", str(self.repo), "rm", "--force", "--keep-branch", "--", "task"])
        self.assertFalse(clone.exists())
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "origin")

    def test_picker_refreshes_and_tracks_stable_row_ids(self):
        self.run_script("pimux-list.sh")
        args = json.loads((self.root / "fzf.json").read_text())
        self.assertIn("--track", args)
        self.assertIn("--id-nth=2", args)
        self.assertIn("--prompt=pimux > ", args)
        self.assertTrue(any(arg.startswith("--bind=every(1):bg-transform(") and arg.endswith(" list --refresh)") for arg in args))
        self.assertFalse(any("ctrl-r:" in arg for arg in args))
        self.assertTrue(any(arg.startswith("--bind=ctrl-p:bg-transform(") and "--scope" in arg for arg in args))
        self.assertFalse(any("every(1),ctrl-r:reload-sync" in arg for arg in args))
        self.assertEqual(list(self.root.glob("pimux-list.*")), [])
        self.assertIn("--expect=ctrl-n,ctrl-o,ctrl-r,ctrl-x,ctrl-d", args)
        # The footer's hints fold onto more lines where the popup is narrow.
        self.assertIn("--footer=enter jump/resume · ctrl-n new · ctrl-p project · "
                      "ctrl-o shell · ctrl-r rename · ctrl-x stop · ctrl-d remove",
                      [arg.replace("\n", " · ") for arg in args])
        # fzf is themed as the dashboard is: its marker, and no colours of fzf's own.
        self.assertIn("--pointer=❯", args)
        self.assertTrue(any(arg.startswith("--color=dark,fg:-1,bg:-1,") for arg in args), args)
        self.assertFalse(any(arg.startswith("--header") for arg in args))

    def test_refresh_is_silent_until_rows_change(self):
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        snapshot = self.root / "snapshot"
        snapshot.write_text(self.run_script("pimux-list.sh", args=("--rows",)).stdout)
        before = snapshot.stat().st_mtime_ns
        result = self.run_script("pimux-list.sh", args=("--refresh",), PIMUX_ROWS_FILE=str(snapshot))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(snapshot.stat().st_mtime_ns, before)

        self.tmux("set-option", "-p", "-t", "%0", "@agent_state", "wait")
        result = self.run_script("pimux-list.sh", args=("--refresh",), PIMUX_ROWS_FILE=str(snapshot))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, 'reload-sync(cat "$PIMUX_ROWS_FILE")\n')
        self.assertIn("blocked", snapshot.read_text())
        result = self.run_script("pimux-list.sh", args=("--refresh",), PIMUX_ROWS_FILE=str(snapshot))
        self.assertEqual(result.stdout, "")
        self.assertEqual(list(self.root.glob("snapshot.*")), [])

    def test_refresh_handles_empty_list_transitions(self):
        snapshot = self.root / "snapshot"
        snapshot.write_text("")
        result = self.run_script("pimux-list.sh", args=("--refresh",), PIMUX_ROWS_FILE=str(snapshot))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        result = self.run_script("pimux-list.sh", args=("--refresh",), PIMUX_ROWS_FILE=str(snapshot))
        self.assertIn("reload-sync", result.stdout)
        self.assertIn("%0", snapshot.read_text())
        self.tmux("set-option", "-pu", "-t", "%0", "@agent_name")
        result = self.run_script("pimux-list.sh", args=("--refresh",), PIMUX_ROWS_FILE=str(snapshot))
        self.assertIn("reload-sync", result.stdout)
        self.assertEqual(snapshot.read_text(), "")

    def test_global_blocked_notice_counts_all_pi_sessions(self):
        self.assertEqual(self.run_script("pimux-status.sh").stdout, "")
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "wait")
        # A stale non-Pi state must not count.
        self.tmux("set-option", "-p", "-t", "%0", "@agent_state", "wait")
        result = self.run_script("pimux-status.sh")
        self.assertEqual(result.stdout, "#[fg=#FB4934]#[bold]◆ 1 blocked#[default] ")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        self.assertIn("◆ 2 blocked", self.run_script("pimux-status.sh").stdout)
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_state", "done")
        self.assertEqual(self.run_script("pimux-status.sh").stdout, "")

    def test_dead_pi_panes_do_not_count_as_running_or_blocked(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "wait")
        self.tmux("set-option", "-w", "-t", pane, "remain-on-exit", "on")
        pid = self.tmux("display-message", "-p", "-t", pane, "#{pane_pid}")
        os.kill(int(pid), 15)
        for _ in range(100):
            if self.tmux("display-message", "-p", "-t", pane, "#{pane_dead}") == "1":
                break
            time.sleep(0.02)
        self.assertEqual(self.run_script("pimux-status.sh").stdout, "")
        self.assertNotIn(pane, self.listed_ids())
        self.assertIn(self.tmux("display-message", "-p", "-t", "=task:", "#{session_id}"), self.listed_ids())

    def test_cancelled_go_picker_cleans_up_snapshot_and_child(self):
        self.executable("fzf", '''#!/usr/bin/env python3
import os, time
from pathlib import Path
Path(os.environ["TEST_DIR"], "fzf-pid").write_text(str(os.getpid()))
time.sleep(600)
''')
        process = subprocess.Popen([str(BINARY), "list"], cwd=self.repo, env=self.env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            for _ in range(100):
                if (self.root / "fzf-pid").exists():
                    break
                time.sleep(0.02)
            self.assertTrue((self.root / "fzf-pid").exists(), "picker did not start")
            child = int((self.root / "fzf-pid").read_text())
            process.terminate()
            process.communicate(timeout=5)
            self.assertEqual(process.returncode, 130)
            self.assertEqual(list(self.root.glob("pimux-list.*")), [])
            with self.assertRaises(ProcessLookupError):
                os.kill(child, 0)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)

    def test_launcher_reports_missing_installed_binary(self):
        (self.bin / "pimux").unlink()
        self.executable("tmux", '#!/bin/sh\nprintf "%s\\n" "$*"\n')
        result = subprocess.run(["/bin/sh", str(PLUGIN / "tmux/pimux.tmux")],
                                env=dict(self.env, PATH=str(self.bin)), capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not found on PATH", result.stdout)
        self.assertIn("make install", result.stdout)

    def test_installed_binary_callbacks_work_from_a_path_with_spaces_and_quotes(self):
        install = self.root / "plugin with 'quotes'"
        binary = install / "pimux"
        result = subprocess.run(["make", "install"], cwd=PLUGIN,
                                env=dict(os.environ, GOBIN=str(install), GOFLAGS="-buildvcs=false"),
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.access(binary, os.X_OK))
        self.tmux("set-option", "-g", "status-right", "#{pimux_blocked}")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_state", "wait")
        result = subprocess.run([str(binary), "init"], env=self.env, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        status = self.tmux("show-option", "-gqv", "status-right")
        self.assertIn("plugin with", status)
        result = subprocess.run(["sh", "-c", status[2:-1]], env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("◆ 1 blocked", result.stdout)
        result = subprocess.run([str(binary), "list"], cwd=self.repo, env=self.env,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        args = json.loads((self.root / "fzf.json").read_text())
        binding = next(arg for arg in args if arg.startswith("--bind=every"))
        callback = binding.split("bg-transform(", 1)[1][:-1]
        snapshot = self.root / "snapshot"
        snapshot.write_text("")
        result = subprocess.run(["sh", "-c", callback], cwd=self.repo,
                                env=dict(self.env, PIMUX_ROWS_FILE=str(snapshot)), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("reload-sync", result.stdout)
        self.assertIn("blocked", snapshot.read_text())

    def test_tmux_options_are_preserved_by_go_initializer(self):
        self.tmux("set-option", "-g", "window-status-format", "#{pimux}tab")
        for key, value in (("busy-icon", "B"), ("busy-style", "#[fg=yellow]"),
                           ("key", "g"), ("width", "70%"), ("height", "40%")):
            self.tmux("set-option", "-g", "@pimux-" + key, value)
        self.tmux("set-option", "-p", "-t", "%0", "@agent_name", "pi")
        self.tmux("set-option", "-p", "-t", "%0", "@agent_state", "busy")
        result = self.run_script("pimux.tmux")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.tmux("display-message", "-p", "#{E:window-status-format}"),
                         "#[fg=yellow]B#[default] tab")
        binding = next(line for line in self.tmux("list-keys", "-T", "prefix").splitlines()
                       if line.split()[3] == "g")
        self.assertRegex(binding, r'-w "?70%"?')
        self.assertRegex(binding, r'-h "?40%"?')

    def test_global_notice_placeholder_is_installed(self):
        self.tmux("set-option", "-g", "status-right", "#{pimux_blocked}clock")
        self.run_script("pimux.tmux")
        status = self.tmux("show-option", "-gqv", "status-right")
        self.assertIn("pimux' status)", status)
        self.assertNotIn("#{pimux_blocked}", status)
        self.assertTrue(status.endswith("clock"))

    def pimux(self, *args, **env):
        return subprocess.run([str(BINARY), *args], cwd=self.repo, env=dict(self.env, **env),
                              text=True, capture_output=True, timeout=10)

    def switched(self):
        path = self.root / "switch.json"
        return json.loads(path.read_text()) if path.exists() else None

    def screen(self, pane):
        return self.tmux("capture-pane", "-p", "-t", pane)

    def open_dashboard(self, **env):
        result = self.pimux(**env)
        self.assertEqual(result.returncode, 0, result.stderr)
        dashboard = self.tmux("show-option", "-gqv", "@pimux_native_pane")
        # Pi's version, asked apart from the rows, is in the header too.
        self.wait_until(lambda: "? for shortcuts" in self.screen(dashboard) and "Pi v1.2.3" in self.screen(dashboard),
                        "dashboard did not start")
        self.assertEqual(self.switched(), ["switch-client", "-t", dashboard])
        (self.root / "switch.json").unlink()
        return dashboard

    def row(self, pane, start, end, width):
        """Whether a screen line starts with start and ends with end at the window's right edge."""
        return any(line.lstrip().startswith(start) and line.endswith(end) and len(line) == width
                   for line in self.screen(pane).splitlines())

    def until_refreshed(self, dashboard, predicate, message):
        """Waits for what a discovery shows. A new session's Pi may register
        after the discovery its creation brings, and with no client showing
        the dashboard only Ctrl-Y brings another."""
        def refreshed():
            if not predicate():
                # A second Ctrl-Y invalidates discovery in progress. Give the
                # first one time to finish even under parallel test load.
                self.keys(dashboard, "C-y")
                time.sleep(0.5)
            return predicate()
        self.wait_until(refreshed, message)

    def keys(self, pane, *keys):
        # Escape followed at once by another key reads as Alt, so the next
        # key waits.
        for key in keys:
            self.tmux("send-keys", "-t", pane, key)
            if key == "Escape":
                time.sleep(0.1)

    def test_dashboard_lists_agents_by_state_and_enter_switches_to_one(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        dashboard = self.open_dashboard()
        self.assertEqual(self.tmux("display-message", "-p", "-t", dashboard, "#{session_name}"), "pimux")
        self.wait_until(lambda: "✤ task" in self.screen(dashboard), "rows did not load")
        screen = self.screen(dashboard)
        # The header, indented like the headings, then the first three groups
        # in their place, a note in place of rows where they have none, and
        # only the other groups that have rows, then the input line and its
        # hint. Without settings, new sessions get Pi's default effort.
        # screen() strips the blank line above the header and its first indent.
        self.assertTrue(screen.startswith("▀▀█   Pi v1.2.3\n"
                                          "  █▀ █  New sessions: medium effort · ~/repo with 'quotes'\n"
                                          "        1 completed\n\n\n"
                                          "    Needs input\n      Agents with a question or waiting on your decision land here\n\n"
                                          "    Working\n      Agents at work\n\n    Completed\n  ❯ ✤ task\n\n"), screen)
        self.assertTrue(screen.rstrip().endswith("❯ describe a task for a new session · ctrl-n name · / search\n" + "─" * 80 + "\n"
                                                 "  ? for shortcuts"), screen)
        for text in ("Idle", "Not running"):
            self.assertNotIn(text, screen)
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: self.switched() is not None, "enter did not switch")
        self.assertEqual(self.switched(), ["switch-client", "-t", self.tmux("display-message", "-p", "-t", pane, "#{session_id}")])
        # The dashboard stays, back at its list.
        self.wait_until(lambda: "❯ ✤ task" in self.screen(dashboard), "dashboard did not return to its list")
        self.assertEqual(self.tmux("show-option", "-pqv", "-t", dashboard, "@pimux_native"), "1")
        # / searches the list, and Enter opens the match.
        (self.root / "switch.json").unlink()
        self.keys(dashboard, "/", "tas")
        self.wait_until(lambda: "❯ /tas" in self.screen(dashboard), "search did not start")
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: self.switched() is not None, "enter in a search did not switch")

    def test_dashboard_creates_a_session(self):
        settings = self.root / ".pi" / "agent" / "settings.json"
        settings.parent.mkdir(parents=True)
        settings.write_text('{"defaultModel": "test-model", "defaultThinkingLevel": "high"}')
        dashboard = self.open_dashboard()
        # With no agent running, the first three groups say what lands in them.
        self.wait_until(lambda: "Agents with a question or waiting on your decision land here" in self.screen(dashboard),
                        "empty list did not say so")
        screen = self.screen(dashboard)
        self.assertIn("\n  █▀ █  New sessions: test-model · high effort · ~/repo with 'quotes'\n        nothing running\n", screen)
        self.assertIn("    Working\n      Agents at work\n\n    Completed\n      Finished turns wait here for you to review\n", screen)
        for text in ("Idle", "Not running"):
            self.assertNotIn(text, screen)
        # Pi's settings are read again with the list, here on Ctrl-Y since no
        # client shows the dashboard to refresh it every second.
        settings.write_text('{"defaultThinkingLevel": "off"}')
        self.keys(dashboard, "C-y")
        self.wait_until(lambda: "New sessions: thinking off · ~/repo with 'quotes'\n" in self.screen(dashboard),
                        "the header did not follow Pi's settings")
        self.keys(dashboard, "/", "zz")
        self.wait_until(lambda: "No matches" in self.screen(dashboard), "search did not say it matched nothing")
        self.keys(dashboard, "Escape")
        # Ctrl-N names the session instead of describing a task; a refused
        # name fails in a short block above the input.
        self.keys(dashboard, "C-n")
        self.wait_until(lambda: "❯ session name (no worktree), name@ or name@base (worktree)" in self.screen(dashboard), "name mode did not start")
        self.assertIn("  enter create · esc back to the task", self.screen(dashboard))
        self.keys(dashboard, "bad.name", "Enter")
        self.wait_until(lambda: "✗ Could not create bad.name" in self.screen(dashboard), "failure did not show")
        self.assertIn("  use letters, digits, _ or -, starting with a letter or digit\n", self.screen(dashboard))
        self.keys(dashboard, "Enter", "C-n", "fresh@", "Enter")
        self.assertEqual(self.wait_for_pi(), {"args": ["--name", "fresh"], "cwd": str(self.worktree("fresh"))})
        self.wait_until(lambda: "✓ created fresh" in self.screen(dashboard), "no status line after creation")
        self.assertIn("❯ describe a task for a new session", self.screen(dashboard))
        self.assertFalse((self.root / "naming.json").exists())
        # The new session waits in the list; the client stays on the dashboard.
        self.until_refreshed(dashboard, lambda: re.search(r"[❯ ] ▢ fresh\n", self.screen(dashboard)),
                             "the new session is not listed")
        self.assertIsNone(self.switched())

    def test_dashboard_names_a_task_and_starts_pi_on_it(self):
        (self.root / "naming-reply").write_text("Fix Login Redirect\n")
        self.git("branch", "fix-login-redirect")  # taken, so the name gets -2
        dashboard = self.open_dashboard()
        self.keys(dashboard, "the login page loops", "Enter")
        self.wait_until(lambda: "naming · the login page loops" in self.screen(dashboard), "naming did not show")
        self.assertRegex(self.screen(dashboard), r"    Working\n  [❯ ] . naming… +the login page loops\n")
        self.assertEqual(self.wait_for_pi(), {"args": ["--name", "fix-login-redirect-2", "--", "the login page loops"],
                                              "cwd": str(self.worktree("fix-login-redirect-2"))})
        # Pi's default model, in one shot without tools, extensions or context.
        naming = json.loads((self.root / "naming.json").read_text())
        self.assertEqual(naming[:-1], ["--print", "--no-session", "--no-tools", "--no-extensions", "--no-skills",
                                       "--no-prompt-templates", "--no-context-files", "--no-approve",
                                       "--thinking", "off", "--"])
        self.assertTrue(naming[-1].endswith(" Task: the login page loops"), naming[-1])
        self.wait_until(lambda: "✓ created fix-login-redirect-2" in self.screen(dashboard), "no status line after creation")
        self.assertIsNone(self.switched())

    def test_dashboard_names_a_pasted_task_from_its_words_when_naming_fails(self):
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "describe a task" in self.screen(dashboard), "dashboard did not show its input")
        # A paste keeps its newlines, and a task starting with @ is not a file for Pi.
        self.tmux("set-buffer", "@notes.md first line\nsecond line")
        self.tmux("paste-buffer", "-p", "-t", dashboard)
        self.wait_until(lambda: "❯ @notes.md first line\n  second line" in self.screen(dashboard), "paste did not show")
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: (self.root / "pi.json").exists(), "creation did not start Pi", timeout=10)
        self.assertEqual(self.wait_for_pi()["args"], ["--name", "notes-md-first-line-second", "--",
                                                      " @notes.md first line\nsecond line"])

    def test_dashboard_task_takes_new_lines_and_the_editor(self):
        # tmux sends Shift-Enter apart from Enter only to a
        # pane that asks for it, as the dashboard does.
        self.tmux("set-option", "-g", "extended-keys", "on")
        self.tmux("set-option", "-g", "extended-keys-format", "csi-u")
        # The editor notes its arguments and adds a line to the task.
        self.executable("editor", '#!/bin/sh\nprintf "%s\\n" "$@" > "$TEST_DIR/editor.args"\n'
                                  'printf "\\nfrom the editor\\n" >> "$2"\n')
        self.tmux("set-environment", "-g", "VISUAL", f"{self.bin / 'editor'} -f")
        (self.root / "naming-reply").write_text("Fix Login\n")
        dashboard = self.open_dashboard()
        self.keys(dashboard, "fix the login", "S-Enter", "and the logout")
        self.wait_until(lambda: "❯ fix the login\n  and the logout" in self.screen(dashboard), "Shift-Enter did not start a line")
        # Ctrl-G hands the terminal to the editor, and the dashboard comes back
        # with what it saved, for Enter.
        self.keys(dashboard, "C-g")
        self.wait_until(lambda: "  from the editor" in self.screen(dashboard), "the editor's text did not come back")
        screen = self.screen(dashboard)
        self.assertTrue(screen.startswith("▀▀█   Pi v1.2.3\n"), screen)
        self.assertRegex(screen, "❯ fix the login\n  and the logout\n  from the editor *\n" + "─" * 80 + "\n  enter worktree · alt-enter no worktree\n*$")
        args = (self.root / "editor.args").read_text().splitlines()
        self.assertEqual(args[0], "-f")
        self.assertFalse(Path(args[1]).exists())
        self.keys(dashboard, "Enter")
        self.assertEqual(self.wait_for_pi()["args"], ["--name", "fix-login", "--", "fix the login\nand the logout\nfrom the editor"])

    def test_dashboard_rows_show_activity_changes_and_pull_request(self):
        (self.repo / "base.txt").write_text("x\ny\n")
        self.git("add", "base.txt")
        self.commit("base")
        pane = self.create_task()
        workspace = self.worktree("task")
        (workspace / "new.txt").write_text("1\n2\n")
        self.git("add", "new.txt", cwd=workspace)
        self.commit("new", cwd=workspace)
        (workspace / "base.txt").write_text("x\nz\n")
        self.tmux("set-option", "-p", "-t", pane, "@agent_activity", "edit sub/base.txt")
        (self.root / "gh.json").write_text(json.dumps([
            {"number": 7, "headRefName": "task", "state": "OPEN", "isDraft": False,
             "statusCheckRollup": [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}]}]))
        dashboard = self.open_dashboard()
        # An idle agent's action, its file's name only, then against the right
        # edge its changes, commits ahead and pull request, on one line.
        self.wait_until(lambda: self.row(dashboard, "❯ ▢ task  edit base.txt  ", "  +3 −1  ↑1  #7 ✓", 80)
                        and "#7 ✓\n\n" in self.screen(dashboard), "details did not show")
        # Narrow, the right block takes a line of its own.
        self.tmux("resize-window", "-t", dashboard, "-x", "36")
        self.wait_until(lambda: "  ❯ ▢ task  edit base.txt\n" + " " * 21 + "+3 −1  ↑1  #7 ✓\n\n"
                        in self.screen(dashboard), "the right block did not wrap")
        self.tmux("resize-window", "-t", dashboard, "-x", "80")
        calls = [json.loads(line) for line in (self.root / "gh.log").read_text().splitlines()]
        self.assertEqual(calls[0], {"args": ["pr", "list", "--state", "all", "--limit", "100", "--json",
                                             "number,headRefName,headRefOid,state,isDraft,statusCheckRollup"],
                                    "cwd": str(self.repo)})
        # Ctrl-Y fetches pull requests again. A squash merge looks unmerged to
        # Git, so the removal prompt says the pull request was merged.
        (self.root / "gh.json").write_text(json.dumps([
            {"number": 7, "headRefName": "task", "state": "MERGED", "isDraft": False, "statusCheckRollup": []}]))
        self.keys(dashboard, "C-y")
        self.wait_until(lambda: self.row(dashboard, "❯ ▢ task  edit base.txt  ", "  +3 −1  ↑1  #7 merged", 80),
                        "ctrl-y did not fetch the pull request")
        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "  ✓ PR #7 merged\n" in self.screen(dashboard), "removal prompt did not say it was merged")

    def test_dashboard_rows_without_gh_show_no_pull_request(self):
        pane = self.create_task()
        (self.worktree("task") / "new.txt").write_text("1\n")
        self.tmux("set-option", "-p", "-t", pane, "@agent_activity", "bash: make test")
        # The dashboard's PATH has the stubs, Git and Python, but no gh at all.
        (self.bin / "gh").unlink()
        tools = self.root / "tools"
        tools.mkdir()
        for tool in ("git", "python3"):
            (tools / tool).symlink_to(shutil.which(tool))
        self.tmux("set-environment", "-g", "PATH", f"{self.bin}:{tools}")
        dashboard = self.open_dashboard()
        # Untracked files are not changes; the command shows, and nothing else.
        self.wait_until(lambda: "❯ ▢ task  $ make test\n" in self.screen(dashboard), "details did not show")
        (self.worktree("task") / "README").write_text("tracked\n")
        self.git("add", "README", cwd=self.worktree("task"))
        # Ctrl-R during the first details fetch waits for the next discovery,
        # which only runs while a client shows the dashboard: press it until
        # the changes show.
        self.until_refreshed(dashboard, lambda: self.row(dashboard, "❯ ▢ task  $ make test  ", "  +1 −0", 80),
                             "changes did not show")
        time.sleep(1)
        self.assertNotIn("#", self.screen(dashboard))
        self.assertIn("? for shortcuts", self.screen(dashboard))

    def test_dashboard_lists_open_pull_requests(self):
        # Ctrl-E needs a session: one in the main checkout lists the project's.
        dashboard = self.open_session_dashboard()
        self.keys(dashboard, "C-e")
        # Without gh.json the stub fails as gh does when not logged in.
        self.wait_until(lambda: "  gh is not authenticated: run gh auth login\n" in self.screen(dashboard),
                        "the gh error did not show")
        screen = self.screen(dashboard)
        self.assertIn("── pull requests · repo with 'quotes' ─", screen)
        self.assertIn("  enter open in browser · esc back · ctrl-y reload", screen)
        # Ctrl-Y asks again; the panel lists them under the list, newest first.
        (self.root / "gh.json").write_text(json.dumps([
            {"number": 7, "title": "Fix auth token refresh", "isDraft": False, "reviewDecision": "APPROVED",
             "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}], "url": "https://x/7"},
            {"number": 12, "title": "Draft the docs", "isDraft": True, "reviewDecision": "REVIEW_REQUIRED",
             "statusCheckRollup": [{"state": "FAILURE"}], "url": "https://x/12"}]))
        self.keys(dashboard, "C-y")
        self.wait_until(lambda: "── pull requests · repo with 'quotes' · 2 open ─" in self.screen(dashboard), "the list did not load")
        self.assertTrue(self.row(dashboard, "❯ #12  Draft the docs", "✗ draft", 80), self.screen(dashboard))
        self.assertTrue(self.row(dashboard, "#7   Fix auth token refresh", "✓ approved", 80), self.screen(dashboard))
        list_call = {"args": ["pr", "list", "--state", "open", "--limit", "32", "--json",
                              "number,title,isDraft,reviewDecision,statusCheckRollup,url"], "cwd": str(self.repo)}
        calls = [json.loads(line) for line in (self.root / "gh.log").read_text().splitlines()]
        self.assertIn(list_call, calls)
        # Typing filters; Enter opens the selected one in the browser, in the project.
        self.keys(dashboard, "auth")
        self.wait_until(lambda: "· 1 of 2 open" in self.screen(dashboard), "the filter did not apply")
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: "✓ opened #7 in the browser" in self.screen(dashboard), "enter did not open the browser")
        calls = [json.loads(line) for line in (self.root / "gh.log").read_text().splitlines()]
        self.assertIn({"args": ["pr", "view", "7", "--web"], "cwd": str(self.repo)}, calls)
        # Esc clears the filter, then closes the panel; Ctrl-E toggles it too.
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "· 2 open" in self.screen(dashboard), "esc did not clear the filter")
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "pull requests" not in self.screen(dashboard), "esc did not close the panel")
        self.keys(dashboard, "C-e")
        self.wait_until(lambda: "· 2 open" in self.screen(dashboard), "ctrl-e did not open the panel")
        self.keys(dashboard, "C-e")
        self.wait_until(lambda: "pull requests" not in self.screen(dashboard), "ctrl-e did not close the panel")

    def open_session_dashboard(self, **env):
        """A dashboard with a session in the main checkout, selected."""
        result = self.pimux("new", "notes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        dashboard = self.open_dashboard(**env)
        self.until_refreshed(dashboard, lambda: "❯ ▢ notes" in self.screen(dashboard), "the session did not show")
        return dashboard

    def test_dashboard_pull_requests_without_a_session_do_nothing(self):
        dashboard = self.open_dashboard()
        self.keys(dashboard, "C-e")
        self.wait_until(lambda: "select a session for its pull requests" in self.screen(dashboard),
                        "ctrl-e without a session did not say why")
        self.assertNotIn("pull requests ·", self.screen(dashboard))

    def test_dashboard_pull_requests_follow_the_selected_worktree(self):
        # A worktree on branch task, and a session in the main checkout.
        self.create_task()
        (self.root / "pi.json").unlink()
        result = self.run_script("pimux-new.sh", "notes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        (self.root / "gh.json").write_text(json.dumps([
            {"number": 3, "title": "Task work", "state": "MERGED", "isDraft": False, "reviewDecision": "",
             "statusCheckRollup": [], "url": "https://x/3"}]))
        dashboard = self.open_dashboard()
        self.until_refreshed(dashboard, lambda: "▢ task" in self.screen(dashboard) and "▢ notes" in self.screen(dashboard),
                             "the sessions did not show")
        fields = "number,title,state,isDraft,reviewDecision,statusCheckRollup,url"
        branch_call = {"args": ["pr", "list", "--head", "task", "--state", "all", "--limit", "32", "--json", fields],
                       "cwd": str(self.repo)}
        open_call = {"args": ["pr", "list", "--state", "open", "--limit", "32", "--json",
                              "number,title,isDraft,reviewDecision,statusCheckRollup,url"], "cwd": str(self.repo)}

        def calls():
            return [json.loads(line) for line in (self.root / "gh.log").read_text().splitlines()]
        # The worktree's row: its branch's pull requests, whatever their state.
        self.keys(dashboard, "/", "task")
        self.wait_until(lambda: "❯ ▢ task" in self.screen(dashboard), "the search did not select task")
        self.keys(dashboard, "C-e")
        self.wait_until(lambda: "── pull requests · repo with 'quotes' · task · 1 ─" in self.screen(dashboard),
                        "the branch's pull requests did not load")
        self.assertTrue(self.row(dashboard, "❯ #3  Task work", "merged", 80), self.screen(dashboard))
        self.assertIn(branch_call, calls())
        self.assertNotIn(open_call, calls())
        # The main checkout's row: the project's open ones.
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "pull requests" not in self.screen(dashboard), "esc did not close the panel")
        self.keys(dashboard, "C-u", "notes")
        self.wait_until(lambda: "❯ ▢ notes" in self.screen(dashboard), "the search did not select notes")
        self.keys(dashboard, "C-e")
        self.wait_until(lambda: "── pull requests · repo with 'quotes' · 1 open ─" in self.screen(dashboard),
                        "the project's pull requests did not load")
        self.assertIn(open_call, calls())

    def test_dashboard_pull_requests_without_gh(self):
        # Neither the dashboard's PATH nor tmux's has gh: only the stubs, Git and Python.
        (self.bin / "gh").unlink()
        tools = self.root / "tools"
        tools.mkdir()
        for tool in ("git", "python3"):
            (tools / tool).symlink_to(shutil.which(tool))
        path = f"{self.bin}:{tools}"
        self.tmux("set-environment", "-g", "PATH", path)
        dashboard = self.open_session_dashboard(PATH=path)
        self.keys(dashboard, "C-e")
        self.wait_until(lambda: "  gh not found: install the GitHub CLI to list pull requests\n" in self.screen(dashboard),
                        "the missing gh did not show")

    def test_dashboard_stays_drawn_while_an_action_runs(self):
        # A slow setup hook: the action runs in the background, under the list.
        self.write_hook('echo "installing deps"; while [ ! -e "$1/../go" ]; do sleep 0.1; done\n')
        dashboard = self.open_dashboard()
        self.keys(dashboard, "C-n", "slow@", "Enter")
        self.wait_until(lambda: "creating slow · installing deps" in self.screen(dashboard), "no progress line")
        screen = self.screen(dashboard)
        self.assertTrue(screen.startswith("▀▀█   Pi v1.2.3\n"), screen)
        self.assertRegex(screen, r"    Working\n  [❯ ] [⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏] slow +creating…\n")
        # The dashboard still takes keys: the shortcuts open and close.
        self.keys(dashboard, "?")
        self.wait_until(lambda: "ctrl-c    quit the dashboard" in self.screen(dashboard), "shortcuts did not open")
        self.keys(dashboard, "Escape")
        # Ctrl-C asks first while an action runs.
        self.keys(dashboard, "C-c")
        self.wait_until(lambda: "Quit the dashboard?" in self.screen(dashboard), "ctrl-c did not ask")
        self.assertIn("  cancels creating slow\n", self.screen(dashboard))
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "Quit the dashboard?" not in self.screen(dashboard), "escape did not cancel")
        (self.repo.parent / "go").touch()
        self.wait_until(lambda: "✓ created slow" in self.screen(dashboard), "creation did not finish")
        self.assertEqual(self.wait_for_pi()["args"], ["--name", "slow"])
        self.assertIsNone(self.switched())

    def test_dashboard_queues_tasks_typed_back_to_back(self):
        (self.root / "naming-reply").write_text("Fix Login Redirect\n")
        dashboard = self.open_dashboard()
        self.keys(dashboard, "first task", "Enter", "second task", "Enter")
        # The first is named while the second waits.
        self.wait_until(lambda: re.search(r"    Working\n  [❯ ] . naming… +first task\n  [❯ ] · queued +second task\n", self.screen(dashboard)),
                        "the second task did not queue")
        self.assertIn("naming · first task · +1 queued", self.screen(dashboard))
        # One at a time, so the second is named after the first exists.
        self.wait_until(lambda: "✓ created fix-login-redirect-2" in self.screen(dashboard), "the second was not created",
                        timeout=10)
        sessions = self.tmux("list-sessions", "-F", "#{session_name}").split()
        self.assertIn("fix-login-redirect", sessions)
        self.assertIn("fix-login-redirect-2", sessions)
        self.wait_until(lambda: self.wait_for_pi()["args"] == ["--name", "fix-login-redirect-2", "--", "second task"],
                        "Pi did not start on the second task")
        self.assertIsNone(self.switched())

    def test_dashboard_failure_does_not_stop_the_queue(self):
        self.write_hook('while [ ! -e "$1/../go" ]; do sleep 0.1; done\n')
        dashboard = self.open_dashboard()
        self.keys(dashboard, "C-n", "first@", "Enter")
        self.wait_until(lambda: "creating first" in self.screen(dashboard), "the first did not start")
        self.keys(dashboard, "C-n", "bad.name", "Enter", "C-n", "good@", "Enter")
        self.wait_until(lambda: "+2 queued" in self.screen(dashboard), "the others did not queue")
        (self.repo.parent / "go").touch()
        # The refused name fails, and the next one is created behind its failure.
        self.wait_until(lambda: "✗ Could not create bad.name" in self.screen(dashboard), "the failure did not show")
        self.wait_until(lambda: subprocess.run([TMUX, "-S", self.socket, "has-session", "-t", "=good"],
                                               capture_output=True).returncode == 0, "the queue stopped at the failure")
        self.assertIn("  use letters, digits, _ or -, starting with a letter or digit\n", self.screen(dashboard))
        self.assertIn("any key to dismiss", self.screen(dashboard))
        self.keys(dashboard, "C-c")  # Dismiss without quitting.
        self.until_refreshed(dashboard, lambda: re.search(r"[❯ ] ▢ good\n", self.screen(dashboard)),
                             "the new session is not listed")
        self.assertNotIn("Could not", self.screen(dashboard))
        self.assertTrue(self.worktree("first").exists())

    def test_dashboard_hooks_get_no_input(self):
        # Background actions have no stdin and no terminal to open.
        self.write_hook('if read -r line; then echo "read $line"; else echo eof; fi > stdin\n'
                        'if (: </dev/tty) 2>/dev/null; then echo tty; else echo no-tty; fi >> stdin\n')
        dashboard = self.open_dashboard()
        self.keys(dashboard, "C-n", "task@", "Enter")
        self.wait_until(lambda: "✓ created task" in self.screen(dashboard), "creation did not finish")
        self.assertEqual((self.worktree("task") / "stdin").read_text().split(), ["eof", "no-tty"])

    def test_dashboard_stops_after_confirmation(self):
        pane = self.create_task()
        workspace = self.worktree("task")
        marker = workspace / "unfinished"
        marker.write_text("keep")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Refactor auth")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        self.tmux("set-option", "-p", "-t", pane, "@agent_activity", "bash: make test")
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "◌ Refactor auth  $ make test" in self.screen(dashboard), "rows did not load")
        self.assertEqual(self.screen(dashboard).count("Refactor auth"), 1)
        self.keys(dashboard, "/", "auth")
        self.wait_until(lambda: "❯ /auth" in self.screen(dashboard), "search did not start")
        self.keys(dashboard, "C-x")
        self.wait_until(lambda: "Stop Pi in task" in self.screen(dashboard), "stop confirmation did not open")
        self.assertIn("❯ type y or yes, then Enter to stop Pi", self.screen(dashboard))
        self.assertIn("  y/yes to stop · esc cancel", self.screen(dashboard))
        self.keys(dashboard, "Yes", "Enter")
        self.wait_until(lambda: pane not in self.tmux("list-panes", "-a", "-F", "#{pane_id}").split(), "Pi was not stopped")
        self.wait_until(lambda: "○ Refactor auth  changes" in self.screen(dashboard), "stopped workspace missing")
        self.assertIn("Not running", self.screen(dashboard))
        self.assertIn("✓ stopped Refactor auth", self.screen(dashboard))
        self.assertEqual(self.listed_ids(), [self.session_target(workspace)])
        self.assertEqual(self.registered()[self.session_target(workspace)]["name"], "task")
        self.assertEqual(self.git("branch", "--show-current", cwd=workspace), "task")
        self.assertEqual(marker.read_text(), "keep")
        self.assertIsNone(self.switched())
        (self.root / "pi.json").unlink()
        self.keys(dashboard, "Enter")
        resumed = self.wait_for_pi()
        self.assertEqual(resumed, {"args": ["--session", self.first_id, "--name", "Refactor auth"], "cwd": str(workspace)})
        self.assertEqual(marker.read_text(), "keep")
        # Publish the resumed name like Pi's extension would, in the original tmux session name.
        self.tmux("set-option", "-p", "-t", "=task:", "@agent_session", resumed["args"][-1])
        self.until_refreshed(dashboard, lambda: "▢ Refactor auth" in self.screen(dashboard), "resumed row missing")

    def test_dashboard_stops_and_resumes_switched_clone_as_last_link_to_project(self):
        pane, clone = self.switched_clone()
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "Refactor auth")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        self.tmux("respawn-pane", "-k", "-t", "%0", "-c", str(self.root), "sleep", "600")
        self.registry.write_text("{}")
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "◌ Refactor auth" in self.screen(dashboard), "rows did not load")
        self.keys(dashboard, "/", "auth", "C-x")
        self.wait_until(lambda: "Stop Pi in task" in self.screen(dashboard), "stop confirmation did not open")
        self.keys(dashboard, "y", "Enter")
        self.wait_until(lambda: "○ Refactor auth" in self.screen(dashboard), "stopped clone missing")
        self.assertIn("Not running", self.screen(dashboard))
        self.assertEqual(self.listed_ids(cwd=self.root), [self.session_target(clone)])
        self.assertEqual(self.registered()[self.session_target(clone)]["name"], "task")
        self.assertEqual(self.registered()[self.session_target(clone)]["branch"], "prefix/different-description")
        self.assertEqual(self.registered()[self.session_target(clone)]["pi_name"], "Refactor auth")
        self.keys(dashboard, "C-l")
        self.wait_until(lambda: "no merged workspaces" in self.screen(dashboard), "clone considered removable")
        self.keys(dashboard, "Enter")
        self.assertEqual(self.wait_for_pi(), {"args": ["--session", self.first_id, "--name", "Refactor auth"], "cwd": str(clone)})
        self.assertEqual(self.git("branch", "--show-current", cwd=clone), "prefix/different-description")
        self.assertEqual(self.listed_ids(), [self.tmux("list-panes", "-t", "=task", "-F", "#{pane_id}")])

    def test_dashboard_groups_by_directory_folds_and_keeps_pins(self):
        self.create_task()
        workspace = self.worktree("task")
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "❯ ▢ task\n" in self.screen(dashboard), "rows did not load")
        # Enter on a status group's heading folds the group, and again unfolds it.
        self.keys(dashboard, "Up", "Enter")
        self.wait_until(lambda: "  ❯ Idle (1)\n" in self.screen(dashboard), "enter did not fold the group")
        self.assertNotIn("▢ task", self.screen(dashboard))
        self.keys(dashboard, "Enter", "Down")
        self.wait_until(lambda: "    Idle\n  ❯ ▢ task\n" in self.screen(dashboard), "enter did not unfold the group")
        # Ctrl-S groups by directory, the row's status in its second column.
        self.keys(dashboard, "C-s")
        self.wait_until(lambda: "    ~/repo with 'quotes'\n  ❯ ▢ task  idle\n" in self.screen(dashboard),
                        "ctrl-s did not group by directory")
        # Enter on the heading folds the directory, and again unfolds it.
        self.keys(dashboard, "Up", "Enter")
        self.wait_until(lambda: "  ❯ ~/repo with 'quotes' (1)\n\n" in self.screen(dashboard), "enter did not fold")
        self.assertNotIn("▢ task", self.screen(dashboard))
        self.keys(dashboard, "Enter", "Down", "C-t")
        # Ctrl-T pins the session, at the top, and saves the pin.
        self.wait_until(lambda: "    Pinned\n  ❯ ▢ task  idle\n" in self.screen(dashboard), "ctrl-t did not pin")
        pins = self.root / "state" / "pimux" / "pins.json"
        saved = json.dumps([self.session_target(workspace)], indent=2) + "\n"  # whole, not half written
        self.wait_until(lambda: pins.exists() and pins.read_text() == saved, "the pin was not saved")
        # The pin outlasts the dashboard, which starts again grouped by status.
        self.keys(dashboard, "C-c")
        self.wait_until(lambda: subprocess.run([TMUX, "-S", self.socket, "has-session", "-t", "=pimux"],
                                               capture_output=True).returncode != 0, "ctrl-c did not end the dashboard")
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "    Pinned\n  ❯ ▢ task\n\n    Needs input\n" in self.screen(dashboard), "the pin was lost")

    def test_dashboard_ctrl_l_never_removes_a_clone_switched_after_the_prompt(self):
        pane, clone = self.switched_clone()
        self.tmux("kill-pane", "-t", pane)
        self.git("switch", "-q", "task", cwd=clone)
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "○ task" in self.screen(dashboard), "clone missing")
        self.keys(dashboard, "C-l")
        self.wait_until(lambda: "Remove 1 merged: task" in self.screen(dashboard), "ctrl-l did not ask")
        self.git("switch", "-q", "prefix/different-description", cwd=clone)
        self.keys(dashboard, "y", "Enter")
        self.wait_until(lambda: "Could not remove task" in self.screen(dashboard), "switched clone not protected")
        self.assertTrue(clone.exists())
        self.assertFalse(any("rm" in call for call in self.clove_calls()))

    def test_dashboard_ctrl_l_removes_every_finished_workspace(self):
        now = int(time.time())
        self.stopped_task()  # merged: safe removal takes it

        def workspace(name, days):
            path = self.worktree(name)
            self.git("worktree", "add", "-qb", name, str(path))
            self.commit(f"{name} work", cwd=path, date=f"@{now - days * 86400} +0000")
            return self.git("rev-parse", "HEAD", cwd=path)

        # Pull requests merged by squashing look unmerged to Git: taken while
        # the branch is at the pull request's head and the worktree is clean.
        pulls = {name: workspace(name, days) for name, days in
                 (("squashed", 2), ("late", 3), ("moved", 4), ("dirty", 5))}
        pulls["moved"] = self.git("rev-parse", "HEAD~1", cwd=self.worktree("moved"))
        (self.worktree("dirty") / "notes").write_text("keep")
        workspace("unmerged", 6)
        held = self.worktree("held")
        self.git("worktree", "add", "-qb", "held", str(held))
        self.git("worktree", "lock", str(held))
        (self.root / "gh.json").write_text(json.dumps([
            {"number": n, "headRefName": name, "headRefOid": head, "state": "MERGED", "isDraft": False, "statusCheckRollup": []}
            for n, (name, head) in enumerate(pulls.items(), 1)]))
        # A running agent, and another project reached through a pane, with a
        # merged workspace of its own.
        result = self.run_script("pimux-new.sh", "running@")
        self.assertEqual(result.returncode, 0, result.stderr)
        other = self.root / "other"
        other.mkdir()
        self.git("init", "-q", "-b", "main", cwd=other)
        self.commit("initial", cwd=other, date=f"@{now - 86400} +0000")
        self.git("worktree", "add", "-qb", "side", str(other / ".worktrees" / "side"), cwd=other)
        self.tmux("new-session", "-d", "-s", "other", "-c", str(other), "sleep", "600")
        dashboard = self.open_dashboard()
        self.tmux("resize-window", "-t", dashboard, "-y", "40")
        self.wait_until(lambda: "#1 merged" in self.screen(dashboard) and "▢ running" in self.screen(dashboard),
                        "pull requests did not load")
        # One prompt names them all; Ctrl-P narrows it to the project.
        self.keys(dashboard, "C-l")
        self.wait_until(lambda: "Remove 4 merged: task, side, squashed, late? y/N" in self.screen(dashboard),
                        "ctrl-l did not ask")
        self.assertIn("  y/yes to remove all · esc cancel", self.screen(dashboard))
        self.keys(dashboard, "Escape", "C-p")
        self.wait_until(lambda: "○ side" not in self.screen(dashboard), "ctrl-p did not narrow the list")
        self.keys(dashboard, "C-l")
        self.wait_until(lambda: "Remove 3 merged: task, squashed, late? y/N" in self.screen(dashboard),
                        "ctrl-l did not keep to the project")
        # Each removal checks again as it runs: a branch moved meanwhile stays.
        self.commit("more", cwd=self.worktree("late"))
        self.keys(dashboard, "yes", "Enter")
        self.wait_until(lambda: "✗ Could not remove late" in self.screen(dashboard), "the moved branch was removed")
        self.assertIn("  workspace branch has moved since its pull request was merged\n", self.screen(dashboard))
        for name in ("task", "squashed"):
            self.assertFalse(self.worktree(name).exists(), name)
        self.assertEqual(sorted(self.git("branch", "--format=%(refname:short)").split()),
                         ["dirty", "held", "late", "main", "moved", "running", "unmerged"])
        self.assertEqual((self.worktree("dirty") / "notes").read_text(), "keep")
        self.assertTrue((other / ".worktrees" / "side").exists())
        # Once the details show the moved branch, nothing is left to remove.
        self.keys(dashboard, "Enter")
        self.until_refreshed(dashboard, lambda: re.search(r"○ late .*↑2", self.screen(dashboard)),
                             "the details did not follow the branch")
        self.keys(dashboard, "C-l")
        self.wait_until(lambda: "  no merged workspaces to remove" in self.screen(dashboard), "ctrl-l found more")

    def test_dashboard_peeks_at_an_agent(self):
        # Two stub agents print known lines; the first draws Pi's editor and
        # footer below them, which the peek leaves out.
        for name, extra in (("first", "────\\n typed in the editor\\n────\\n~/footer\\n"), ("second", "")):
            script = self.root / f"{name}.sh"
            script.write_text(f'printf "{name} line 1\\n{name} line 2\\n{extra}"; exec sleep 600\n')
            pane = self.tmux("new-session", "-d", "-s", name, "-c", str(self.root), "-P", "-F", "#{pane_id}",
                             "sh", str(script))
            self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        dashboard = self.open_dashboard()
        self.tmux("resize-window", "-t", dashboard, "-y", "40")
        self.wait_until(lambda: "❯ ▢ first\n    ▢ second\n" in self.screen(dashboard), "rows did not load")
        # On a heading, → does nothing.
        self.keys(dashboard, "Up", "Right", "Down")
        self.wait_until(lambda: "❯ ▢ first\n" in self.screen(dashboard), "the selection did not come back")
        self.assertNotIn("── first", self.screen(dashboard))
        self.keys(dashboard, "Right")
        self.wait_until(lambda: "── first · 0.0 ─" in self.screen(dashboard)
                        and "\n  first line 1\n  first line 2\n" in self.screen(dashboard), "→ did not peek")
        self.assertNotIn("typed in the editor", self.screen(dashboard))
        self.assertNotIn("~/footer", self.screen(dashboard))
        # On a heading the panel keeps the agent; on a row it follows, and
        # Esc closes it.
        self.keys(dashboard, "Up")
        self.wait_until(lambda: "  ❯ Idle\n" in self.screen(dashboard), "up did not select the heading")
        self.assertIn("── first · 0.0 ─", self.screen(dashboard))
        self.assertIn("\n  first line 1\n  first line 2\n", self.screen(dashboard))
        self.keys(dashboard, "Down", "Down")
        self.wait_until(lambda: "── second · 0.0 ─" in self.screen(dashboard)
                        and "\n  second line 1\n  second line 2\n" in self.screen(dashboard), "↓ did not follow")
        self.assertNotIn("first line", self.screen(dashboard))
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "second line" not in self.screen(dashboard), "esc did not close the panel")
        self.assertIn("❯ ▢ second\n", self.screen(dashboard))
        self.assertIsNone(self.switched())

    def recorder(self, name, received):
        """A stub agent that asks for bracketed paste, as Pi does, and records
        every byte it gets in received."""
        script = self.root / "recorder.py"
        script.write_text('''import os, sys, tty
from pathlib import Path
tty.setraw(0)
os.write(1, b"\\x1b[?2004hrecording\\r\\n")
Path(sys.argv[1] + ".ready").touch()
while data := os.read(0, 4096):
    with open(sys.argv[1], "ab") as f:
        f.write(data)
''')
        pane = self.tmux("new-session", "-d", "-s", name, "-c", str(self.root), "-P", "-F", "#{pane_id}",
                         "python3", str(script), str(received))
        self.tmux("set-option", "-p", "-t", pane, "@agent_name", "pi")
        self.wait_until(lambda: Path(str(received) + ".ready").exists(), "the recorder did not start")
        return pane

    def test_dashboard_replies_to_the_peeked_agent(self):
        received = self.root / "received"
        pane = self.recorder("agent", received)
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "❯ ▢ agent\n" in self.screen(dashboard), "rows did not load")
        # With the panel open on it, the input is a reply to the agent: a
        # bracketed paste, then Enter.
        self.keys(dashboard, "Right")
        self.wait_until(lambda: "❯ reply to agent · enter send · esc close" in self.screen(dashboard), "no reply placeholder")
        self.keys(dashboard, "hello agent", "Enter")
        self.wait_until(lambda: received.exists() and received.read_bytes() == b"\x1b[200~hello agent\x1b[201~\r",
                        "the reply did not arrive")
        self.wait_until(lambda: "✓ sent to agent" in self.screen(dashboard)
                        and "❯ reply to agent · enter send" in self.screen(dashboard), "no status after sending")
        self.assertIn("── agent · 0.0 ─", self.screen(dashboard))
        # Lines arrive in one paste.
        received.unlink()
        self.tmux("set-buffer", "first line\nsecond line")
        self.tmux("paste-buffer", "-p", "-t", dashboard)
        self.wait_until(lambda: "❯ first line\n  second line" in self.screen(dashboard), "the paste did not show")
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: received.exists()
                        and received.read_bytes() == b"\x1b[200~first line\rsecond line\x1b[201~\r",
                        "the lines did not arrive in one paste")
        # Empty, Enter still opens the row.
        self.wait_until(lambda: "❯ reply to agent" in self.screen(dashboard), "the input was not cleared")
        self.keys(dashboard, "Enter")
        session = self.tmux("display-message", "-p", "-t", pane, "#{session_id}")
        self.wait_until(lambda: self.switched() == ["switch-client", "-t", session], "enter did not open the agent")
        # A pane that is no longer Pi's gets nothing, and the reply stays.
        received.unlink()
        self.tmux("set-option", "-pu", "-t", pane, "@agent_name")
        self.keys(dashboard, "not for you", "Enter")
        self.wait_until(lambda: "✗ Could not send to agent" in self.screen(dashboard), "the failure did not show")
        self.assertIn("Pi is no longer running in pane " + pane, self.screen(dashboard))
        self.assertFalse(received.exists())
        self.keys(dashboard, "x")
        self.wait_until(lambda: "Could not" not in self.screen(dashboard), "typing did not dismiss the error")
        self.assertNotIn("not for youx", self.screen(dashboard))
        self.wait_until(lambda: "❯ not for you" in self.screen(dashboard), "the reply was not kept")
        # Closed, Enter makes a new session of the text, as before.
        self.keys(dashboard, "Escape", "Enter")
        self.assertEqual(self.wait_for_pi()["args"], ["--name", "not-for-you", "--", "not for you"])
        self.assertFalse(received.exists())

    def test_dashboard_reply_is_edited_at_the_cursor(self):
        received = self.root / "received"
        self.recorder("agent", received)
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "❯ ▢ agent\n" in self.screen(dashboard), "rows did not load")
        self.keys(dashboard, "Right")
        self.wait_until(lambda: "❯ reply to agent" in self.screen(dashboard), "no reply placeholder")
        self.keys(dashboard, "abcd", "Left", "Left", "X")
        self.wait_until(lambda: "❯ abXcd" in self.screen(dashboard), "the character did not go in at the cursor")
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: received.exists() and received.read_bytes() == b"\x1b[200~abXcd\x1b[201~\r",
                        "the edited reply did not arrive")

    def test_dashboard_keeps_a_reply_to_a_row_without_an_agent(self):
        received = self.root / "received"
        self.recorder("agent", received)
        self.stopped_task()
        dashboard = self.open_dashboard()
        self.tmux("resize-window", "-t", dashboard, "-y", "40")
        self.wait_until(lambda: "○ task" in self.screen(dashboard), "rows did not load")
        self.keys(dashboard, "Down", "Down", "Right")
        self.wait_until(lambda: "❯ not running · enter resumes · esc close" in self.screen(dashboard), "no placeholder")
        # Text there is no reply and no new session: it stays, and says why.
        self.keys(dashboard, "hello", "Enter")
        self.wait_until(lambda: "not running: ctrl-u clears, esc closes the peek for a new session" in self.screen(dashboard),
                        "no hint")
        self.assertIn("❯ hello", self.screen(dashboard))
        self.assertNotIn("naming", self.screen(dashboard))
        self.assertFalse(received.exists())
        self.assertFalse((self.root / "pi.json").exists())
        # Empty, Enter still resumes the row.
        self.keys(dashboard, "C-u", "Enter")
        self.assertEqual(self.wait_for_pi()["args"], ["--session", self.first_id, "--name", "task"])
        self.assertFalse(received.exists())

    def test_dashboard_safe_removal_accepts_yes_only_after_enter(self):
        workspace = self.stopped_task()
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "○ task" in self.screen(dashboard), "stopped session missing")
        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "❯ type y or yes, then Enter to remove" in self.screen(dashboard), "no confirmation hint")
        self.keys(dashboard, "YeS")
        self.wait_until(lambda: "❯ YeS" in self.screen(dashboard), "confirmation text did not show")
        self.assertTrue(workspace.exists())
        self.keys(dashboard, "Enter")
        self.wait_until(lambda: "✓ removed task" in self.screen(dashboard), "yes did not remove task")
        self.assertFalse(workspace.exists())


    def test_dashboard_double_ctrl_d_forces_removal(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        self.commit("unfinished", cwd=self.worktree("task"))
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "◌ task" in self.screen(dashboard), "rows did not load")
        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "⚠ force:" in self.screen(dashboard), "force line did not appear")
        prompt = " ".join(self.screen(dashboard).split())
        self.assertIn("Stop Pi and remove task ~/repo with 'quotes'/.worktrees/task · branch task", prompt)
        self.assertIn("✗ safe removal refused: Pi is not done", prompt)
        self.assertIn("⚠ force: stops Pi (busy) · discards 1 unmerged commit", prompt)
        self.assertIn("ctrl-d force · esc cancel", prompt)
        self.assertNotIn("type y or yes", prompt)
        self.assertTrue(self.worktree("task").exists())
        self.assertEqual(self.tmux("show-option", "-pqv", "-t", pane, "@agent_state"), "busy")
        self.assertIn(self.session_target(self.worktree("task")), self.registered())
        self.keys(dashboard, "C-d")
        self.wait_until(lambda: not self.worktree("task").exists(), "forced removal did not run")
        self.wait_until(lambda: "nothing running" in self.screen(dashboard), "dashboard did not return to its list")
        self.assertIn("✓ removed task", self.screen(dashboard))
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}").split(), ["origin", "pimux"])

    def test_dashboard_forces_dirty_switched_clone_removal_without_discarding_commits(self):
        pane, clone = self.switched_clone()
        self.make_unsafe(clone)
        refs = self.git("show-ref", "--heads")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        result = self.action("remove", pane, "task")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("files", result.stderr)
        self.assertTrue((clone / "untracked").exists())
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "◌ task" in self.screen(dashboard), "rows did not load")
        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "⚠ force:" in self.screen(dashboard), "force line did not appear")
        prompt = " ".join(self.screen(dashboard).split())
        self.assertIn("branch prefix/different-description", prompt)
        self.assertIn("all branches kept", prompt)
        self.assertIn("stops Pi (busy) · discards 2 changed files", prompt)
        self.assertNotIn("unmerged", prompt)
        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "✓ removed task" in self.screen(dashboard), "clone not removed")
        self.assertFalse(clone.exists())
        self.assertNotIn(pane, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())
        self.assertEqual(self.clove_calls()[-1], ["-C", str(self.repo), "rm", "--force", "--keep-branch", "--", "task"])
        self.assertEqual(self.git("show-ref", "--heads"), refs)

    def test_dashboard_rapid_double_ctrl_d_forces_only_the_selected_workspace(self):
        pane = self.create_task()
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "busy")
        self.tmux("set-option", "-p", "-t", pane, "@agent_session", "other")
        (self.worktree("task") / "unfinished").write_text("discard")
        self.git("worktree", "add", "-qb", "other", str(self.worktree("other")))
        dashboard = self.open_dashboard()
        self.wait_until(lambda: "❯ ◌ other" in self.screen(dashboard), "rows did not load")
        self.tmux("send-keys", "-t", dashboard, "C-d", "C-d")
        self.wait_until(lambda: "✓ removed task" in self.screen(dashboard), "rapid Ctrl-D did not remove task")
        self.assertNotIn("ctrl-d force", self.screen(dashboard))
        self.assertNotIn(pane, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())
        self.assertFalse(self.worktree("task").exists())
        self.assertTrue(self.worktree("other").exists())
        self.assertEqual(self.git("branch", "--format=%(refname:short)").split(), ["main", "other"])
        self.assertEqual(self.registered(), {})

    def test_dashboard_escape_goes_back_and_ctrl_c_ends_it(self):
        dashboard = self.open_dashboard()
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: self.switched() == ["switch-client", "-l"], "escape did not go back")
        (self.root / "switch.json").unlink()
        # From a search, Escape only goes back to the list.
        self.keys(dashboard, "/")
        self.wait_until(lambda: "❯ /search" in self.screen(dashboard), "search did not start")
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "❯ describe a task" in self.screen(dashboard), "escape did not end the search")
        self.assertIsNone(self.switched())
        self.keys(dashboard, "C-c")
        self.wait_until(lambda: subprocess.run([TMUX, "-S", self.socket, "has-session", "-t", "=pimux"],
                                               capture_output=True).returncode != 0, "ctrl-c did not end the dashboard")
        self.assertEqual(self.tmux("list-sessions", "-F", "#{session_name}"), "origin")

    def test_dashboard_is_reused_and_its_key_toggles_back(self):
        dashboard = self.open_dashboard()
        result = self.pimux()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.switched(), ["switch-client", "-t", dashboard])
        self.assertEqual(self.tmux("list-panes", "-s", "-t", "=pimux", "-F", "#{pane_id}"), dashboard)
        # From the dashboard itself it goes back.
        result = self.pimux(TMUX_PANE=dashboard)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.switched(), ["switch-client", "-l"])
        (self.root / "switch.json").unlink()
        result = self.pimux("back", TMUX_PANE=dashboard)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.switched(), ["switch-client", "-l"])
        # prefix + Left there offers the dashboards, even this one alone.
        (self.root / "switch.json").unlink()
        result = self.pimux("toggle", TMUX_PANE=dashboard)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.switched())
        self.assertIn("dashboards --pick", self.recorded("display-popup")[-1])

    def test_dashboard_key_recovers_legacy_session_without_touching_siblings(self):
        old = self.open_dashboard()
        session = self.tmux("display-message", "-p", "-t", old, "#{session_id}")
        agent = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", session + ":",
                          "-c", str(self.repo), "sleep", "600")
        self.publish_pi(agent, self.first_id)
        shell = self.tmux("split-window", "-d", "-P", "-F", "#{pane_id}", "-t", agent, "sleep", "600")
        self.tmux("set-option", "-p", "-t", shell, "remain-on-exit", "on")
        # Older dashboards left only their stale pointer and detach-on-destroy setting.
        self.tmux("set-option", "-qu", "-t", session, "@pimux_dashboard")
        self.tmux("kill-pane", "-t", old)
        self.assertEqual(self.tmux("show-option", "-gqv", "@pimux_native_pane"), old)
        fmt = "#{pane_id}:#{pane_pid}:#{window_id}:#{@agent_session_id}:#{@pimux_native}:#{remain-on-exit}"
        before = self.tmux("list-panes", "-t", agent, "-F", fmt)
        self.assertEqual(self.pimux("back", TMUX_PANE=shell).returncode, 0)
        self.assertIsNone(self.switched())
        self.assertIn("not the pimux dashboard", self.pimux().stderr)  # Outside the unmarked session.

        binding = self.tmux("list-keys", "-T", "prefix", "Left")
        self.tmux("run-shell", "-t", shell, shlex.split(binding)[-1])
        dashboard = self.tmux("show-option", "-gqv", "@pimux_native_pane")
        self.assertNotEqual(dashboard, old)
        self.assertEqual(self.switched(), ["switch-client", "-t", dashboard])
        self.assertEqual(self.tmux("display-message", "-p", "-t", dashboard,
                                   "#{session_id}:#{@pimux_native}:#{remain-on-exit}"), session + ":1:off")
        self.assertEqual(self.open_dashboard(TMUX_PANE=shell), dashboard)
        self.assertEqual(self.tmux("list-panes", "-t", agent, "-F", fmt), before)
        self.assertCountEqual(self.tmux("list-panes", "-s", "-t", session, "-F", "#{pane_id}").split(),
                              [agent, shell, dashboard])
        self.assertEqual(self.listed_ids(), [agent])

    def test_dashboard_recovers_from_another_session_and_repairs_a_missing_pointer(self):
        old = self.open_dashboard()
        session = self.tmux("display-message", "-p", "-t", old, "#{session_id}")
        self.assertEqual(self.tmux("show-option", "-qv", "-t", session, "@pimux_dashboard"), "1")
        shell = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", session + ":", "sleep", "600")
        self.tmux("kill-pane", "-t", old)
        dashboard = self.open_dashboard()
        self.assertNotEqual(dashboard, old)
        self.tmux("set-option", "-gu", "@pimux_native_pane")
        self.assertEqual(self.open_dashboard(), dashboard)
        self.assertCountEqual(self.tmux("list-panes", "-s", "-t", session, "-F", "#{pane_id}").split(), [shell, dashboard])

    def test_dashboard_refuses_an_unrelated_pimux_session(self):
        self.tmux("new-session", "-d", "-s", "pimux", "sleep", "600")
        result = self.pimux()
        self.assertEqual(result.returncode, 1)
        self.assertIn('"pimux" already exists and is not the pimux dashboard', result.stderr)
        shell = self.tmux("list-panes", "-t", "=pimux", "-F", "#{pane_id}")
        self.tmux("set-option", "-g", "@pimux_native_pane", "%9999")
        self.assertIn("not the pimux dashboard", self.pimux(TMUX_PANE=shell).stderr)
        self.tmux("set-option", "-t", "=pimux:", "detach-on-destroy", "off")
        self.tmux("set-option", "-g", "@pimux_native_pane", shell)
        self.assertIn("not the pimux dashboard", self.pimux(TMUX_PANE=shell).stderr)
        self.assertEqual(self.tmux("list-panes", "-s", "-t", "=pimux", "-F", "#{pane_id}"), shell)
        self.assertIsNone(self.switched())

    def test_back_returns_to_the_dashboard_and_never_creates_one(self):
        pane = self.create_task()
        (self.root / "switch.json").unlink()
        result = self.pimux("back", TMUX_PANE=pane)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        self.assertIsNone(self.switched())
        self.assertNotIn("pimux", self.tmux("list-sessions", "-F", "#{session_name}").split())
        dashboard = self.open_dashboard()
        result = self.pimux("back", TMUX_PANE=pane)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.switched(), ["switch-client", "-t", dashboard])
        (self.root / "switch.json").unlink()
        self.tmux("kill-pane", "-t", dashboard)
        result = self.pimux("back", TMUX_PANE=pane)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.switched())

    def test_dashboard_pane_is_not_an_agent_or_a_workspace_user(self):
        workspace = self.stopped_task()
        shell = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "origin:", "-c", str(workspace), "sleep", "600")
        self.assertIn(" in use ", self.rows_text()[0])
        # A pane marked as the dashboard is a UI pane.
        self.tmux("set-option", "-p", "-t", shell, "@pimux_native", "1")
        self.assertIn(" merged ", self.rows_text()[0])
        dashboard = self.open_dashboard()
        self.assertNotIn(dashboard, self.listed_ids())
        self.assertEqual(self.tmux("show-option", "-pqv", "-t", dashboard, "@pimux_native"), "1")
        result = self.action("remove", workspace, "task")
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertFalse(workspace.exists())
        self.assertIn(shell, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())

    def test_plain_pimux_bootstraps_a_new_server_before_attaching(self):
        self.stop_tmux(self.socket)
        env = dict(self.env, TERM="xterm-256color")
        env.pop("TMUX")
        env.pop("TMUX_PANE")
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        client = subprocess.Popen([str(BINARY)], cwd=self.repo, env=env,
                                  stdin=slave, stdout=slave, stderr=slave)
        try:
            def attached():
                return subprocess.run([TMUX, "-S", self.socket, "list-clients"], env=env,
                                      capture_output=True).stdout
            self.wait_until(attached, "plain pimux did not start and attach to a new server")
            self.assertIn("run-shell", self.tmux("list-keys", "-T", "prefix", "Left"))
            self.assertIn("display-popup", self.tmux("list-keys", "-T", "prefix", "a"))
            self.assertTrue((self.root / ".pi/agent/extensions/pimux/index.ts").is_file())
            self.tmux("detach-client")
            self.assertEqual(client.wait(timeout=5), 0)
        finally:
            if client.poll() is None:
                client.terminate()
                client.wait(timeout=5)

    def test_dashboard_key_is_bound_by_init(self):
        result = self.run_script("pimux.tmux")
        self.assertEqual(result.returncode, 0, result.stderr)
        binding = next(line for line in self.tmux("list-keys", "-T", "prefix").splitlines()
                       if line.split()[3] == "Left")
        self.assertIn("run-shell -b", binding)
        # run-shell has no TMUX_PANE, so the binding sets it for pimux, which
        # opens the dashboard and from the dashboard offers the dashboards.
        command = shlex.split(binding)[-1]
        self.assertTrue(command.startswith("TMUX_PANE='#{pane_id}' "), command)
        dashboard = self.open_dashboard()
        self.tmux("run-shell", "-t", dashboard, command)
        self.wait_until(lambda: self.recorded("display-popup") is not None, "the key did not offer the dashboards")
        self.assertIn("dashboards --pick", self.recorded("display-popup")[-1])
        self.assertIsNone(self.switched())
        self.tmux("run-shell", "-t", "%0", command)
        self.wait_until(lambda: self.switched() == ["switch-client", "-t", dashboard], "the key did not switch to it")
        self.tmux("set-option", "-g", "@pimux-native-key", "N")
        self.run_script("pimux.tmux")
        self.assertTrue(any(line.split()[3] == "N" and "TMUX_PANE=" in line
                            for line in self.tmux("list-keys", "-T", "prefix").splitlines()))

    def test_dashboard_ctrl_d_removes_stopped_manual_main_checkout_session_only(self):
        pi_id = "01a27fb1-aaaa-4321-a123-0123456789ab"
        target = "pi:" + pi_id
        marker = self.repo / "dirty.txt"
        marker.write_text("keep my work")
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=origin:",
                         "-c", str(self.repo), "sleep", "600")
        self.publish_pi(pane, pi_id, "01a27fb1")
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)
        self.assertTrue(self.registered()[target]["manual"])
        self.assertEqual(self.registered()[target]["path"], str(self.repo))
        self.assertEqual(self.registered()[target]["main"], str(self.repo))

        dashboard = self.open_dashboard()
        self.wait_until(lambda: "○ 01a27fb1" in self.screen(dashboard), "stopped manual session missing")
        self.keys(dashboard, "C-t")
        pins = self.registry.with_name("pins.json")
        self.wait_until(lambda: pins.exists() and json.loads(pins.read_text()) == [target], "pin not saved")

        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "only from pimux" in self.screen(dashboard), "session-only prompt did not appear")
        prompt = " ".join(self.screen(dashboard).split())
        self.assertNotIn("Could not remove", prompt)
        self.assertNotIn("not a managed workspace", prompt)
        self.assertNotIn("y/yes or  ·", prompt)
        self.assertIn("Remove session 01a27fb1 only from pimux", prompt)
        self.assertIn(target, prompt)
        self.assertIn("files and branches kept", prompt)
        self.assertIn("y/yes · enter remove · ctrl-d force · esc cancel", prompt)

        # Cancel leaves everything untouched.
        self.keys(dashboard, "Escape")
        self.wait_until(lambda: "only from pimux" not in self.screen(dashboard), "prompt did not cancel")
        self.assertIn(target, self.registered())
        self.assertEqual(json.loads(pins.read_text()), [target])

        # Confirm removes only the session record from pimux and clears the stale pin.
        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "only from pimux" in self.screen(dashboard), "prompt did not reopen")
        self.keys(dashboard, "yes", "Enter")
        self.wait_until(lambda: "✓ removed 01a27fb1" in self.screen(dashboard), "manual session not removed")
        self.assertEqual(self.registered(), {})
        self.assertEqual(self.listed_ids(), [])
        self.keys(dashboard, "C-y")
        self.wait_until(lambda: json.loads(pins.read_text()) == [], "stale per-ID pin not cleared")
        self.assertEqual(self.registered(), {})
        self.assertEqual(marker.read_text(), "keep my work")
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main")

    def test_manual_session_removal_in_picker_and_non_git_preserves_files_and_siblings(self):
        notes = self.root / "notes"
        notes.mkdir()
        keep = notes / "keep.txt"
        keep.write_text("important notes")
        first = self.tmux("new-session", "-d", "-s", "notes", "-c", str(notes),
                          "-P", "-F", "#{pane_id}", "sleep", "600")
        session = self.tmux("display-message", "-p", "-t", first, "#{session_id}")
        second = self.tmux("new-window", "-d", "-t", session + ":", "-c", str(notes),
                           "-P", "-F", "#{pane_id}", "sleep", "600")
        shell = self.tmux("new-window", "-d", "-t", session + ":", "-c", str(notes),
                          "-P", "-F", "#{pane_id}", "sleep", "600")
        self.publish_pi(first, self.first_id, "Same label")
        self.publish_pi(second, self.second_id, "Same label")
        a, b = "pi:" + self.first_id, "pi:" + self.second_id
        self.assertEqual(self.action("stop", first, "y").returncode, 130)

        for how in ({"answer": ""}, {"answer": "n"}, {"NEW_CANCEL": "1"}):
            with self.subTest(how=how):
                result = self.action("remove", a, **how)
                self.assertEqual(result.returncode, 130, result.stderr)
                self.assertCountEqual(self.registered(), [a, b])

        result = self.run_script("pimux-list.sh", "y", PICK=a, KEY="ctrl-d", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        prompt = self.prompts()[-1]
        self.assertIn("Remove session Same label (" + a + ") only from pimux?", prompt)
        self.assertIn("files and branches kept.", prompt)
        self.assertIn("Type y or yes to confirm:", prompt)
        self.assertNotIn("or  to confirm", prompt)
        self.assertEqual(self.listed_ids(), [second])
        self.assertEqual(list(self.registered()), [b])
        self.assertEqual(keep.read_text(), "important notes")
        self.assertIn(shell, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())

        # Live done manual session can be safely removed with y in picker, keeping sibling shell and files.
        (self.root / "picker-count").unlink()
        self.tmux("set-option", "-p", "-t", second, "@agent_state", "done")
        result = self.run_script("pimux-list.sh", "yes", PICK=second, KEY="ctrl-d", KEY_ONCE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        prompt = self.prompts()[-1]
        self.assertIn("only from pimux?", prompt)
        self.assertIn(b, prompt)
        self.assertIn("files and branches kept.", prompt)
        self.assertIn("stops Pi (done)", prompt)
        self.assertEqual(self.listed_ids(), [])
        self.assertEqual(self.registered(), {})
        self.assertEqual(keep.read_text(), "important notes")
        self.assertIn(shell, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())
        self.assertNotIn(second, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())

    def test_manual_live_forced_removal_preserves_user_locked_worktree_files_and_siblings(self):
        manual = self.root / "manual"
        self.git("worktree", "add", "-qb", "users/topic", str(manual))
        self.git("worktree", "lock", "--reason", "personal", str(manual))
        self.commit("keep commit", cwd=manual)
        dirty = manual / "dirty.txt"
        dirty.write_text("uncommitted")

        first = self.tmux("new-session", "-d", "-s", "manual", "-c", str(manual),
                          "-P", "-F", "#{pane_id}", "sleep", "600")
        session = self.tmux("display-message", "-p", "-t", first, "#{session_id}")
        second = self.tmux("new-window", "-d", "-t", session + ":", "-c", str(manual),
                           "-P", "-F", "#{pane_id}", "sleep", "600")
        shell = self.tmux("new-window", "-d", "-t", session + ":", "-c", str(manual),
                          "-P", "-F", "#{pane_id}", "sleep", "600")
        self.publish_pi(first, self.first_id, "Same label")
        self.publish_pi(second, self.second_id, "Same label")
        self.tmux("set-option", "-p", "-t", first, "@agent_state", "busy")
        self.tmux("set-option", "-p", "-t", second, "@agent_state", "done")
        a, b = "pi:" + self.first_id, "pi:" + self.second_id

        dashboard = self.open_dashboard()
        self.wait_until(lambda: "◌ Same label" in self.screen(dashboard) and "✤ Same label" in self.screen(dashboard),
                        "manual siblings missing")
        # Pin both siblings; busy row is selected first.
        self.keys(dashboard, "C-t")
        pins = self.registry.with_name("pins.json")
        self.wait_until(lambda: pins.exists() and json.loads(pins.read_text()) == [a], "first sibling not pinned")
        self.keys(dashboard, "Down", "Down", "Down", "Down", "C-t")
        self.wait_until(lambda: sorted(json.loads(pins.read_text())) == sorted([a, b]), "second sibling not pinned")
        self.keys(dashboard, "Up")  # back to first pinned (busy) sibling

        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "safe removal refused" in self.screen(dashboard), "refusal missing for busy manual Pi")
        prompt = " ".join(self.screen(dashboard).split())
        self.assertIn("Stop Pi and remove session Same label only from pimux", prompt)
        self.assertIn(a, prompt)
        self.assertIn("files and branches kept", prompt)
        self.assertIn("Pi is not done", prompt)
        self.assertIn("⚠ force: stops Pi (busy)", prompt)
        self.assertIn("ctrl-d force · esc cancel", prompt)

        # Typing y + Enter must not force a busy manual Pi.
        self.keys(dashboard, "y", "Enter")
        self.wait_until(lambda: "safe removal refused" not in self.screen(dashboard), "prompt did not close")
        self.assertIn(first, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())
        self.assertCountEqual(self.registered(), [a, b])

        # Second Ctrl-D forces stopping ONLY the selected Pi pane and forgetting ONLY its Pi ID.
        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "ctrl-d force · esc cancel" in self.screen(dashboard), "prompt did not reopen")
        self.keys(dashboard, "C-d")
        self.wait_until(lambda: "✓ removed Same label" in self.screen(dashboard), "forced manual removal did not run")
        self.wait_until(lambda: json.loads(pins.read_text()) == [b], "stale pin not cleared or sibling pin dropped")
        panes = self.tmux("list-panes", "-a", "-F", "#{pane_id}").split()
        self.assertNotIn(first, panes)
        self.assertIn(second, panes)
        self.assertIn(shell, panes)
        self.assertEqual(self.listed_ids(), [second])
        self.assertEqual(list(self.registered()), [b])
        self.assertEqual(dirty.read_text(), "uncommitted")
        self.assertIn("users/topic", self.git("branch", "--format=%(refname:short)"))
        self.assertIn("locked personal", self.git("worktree", "list", "--porcelain"))

    def test_manual_live_removal_releases_pimux_owned_lock_only_when_unused(self):
        manual = self.root / "manual-owned"
        self.git("worktree", "add", "-qb", "users/owned", str(manual))
        pane = self.tmux("new-session", "-d", "-s", "owned", "-c", str(manual),
                         "-P", "-F", "#{pane_id}", "sleep", "600")
        self.publish_pi(pane, self.first_id, "Owned lock")
        self.assert_git_removal_blocked(manual)
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "done")
        # Run from self.root so no other pane or registry entry references self.repo.
        result = self.action("remove", pane, "y", cwd=self.root)
        self.assertEqual(result.returncode, 130, result.stderr)
        self.assertEqual(self.registered(), {})
        self.assertTrue(manual.is_dir())
        self.assertIn("users/owned", self.git("branch", "--format=%(refname:short)"))
        self.assertNotIn("locked", self.git("worktree", "list", "--porcelain"))

    def test_manual_removal_stale_targets_live_transition_and_managed_refusals(self):
        orig_fzf = (self.bin / "fzf").read_text()
        # Stopped manual session that goes live before confirmation is refused (safe and forced).
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=origin:",
                         "-c", str(self.repo), "sleep", "600")
        self.publish_pi(pane, self.first_id, "Manual")
        a = "pi:" + self.first_id
        self.assertEqual(self.action("stop", pane, "y").returncode, 130)

        for key_script in ("echo y", "printf '\\nctrl-d\\n'"):
            with self.subTest(transition=key_script):
                self.executable("fzf", f"""#!/bin/sh
live=$(tmux new-window -d -P -F '#{{pane_id}}' -t '=origin:' -c {shlex.quote(str(self.repo))} sleep 600)
tmux set-option -p -t "$live" @agent_name pi \\; set-option -p -t "$live" @agent_session_id {self.first_id}
{key_script}
""")
                result = self.action("remove", a)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("running", result.stderr)
                live_panes = [line.split()[0] for line in
                              self.tmux("list-panes", "-a", "-F", "#{pane_id} #{@agent_session_id}").splitlines()
                              if line.endswith(" " + self.first_id)]
                self.assertEqual(len(live_panes), 1)
                self.assertIn(a, self.registered())
                # Also refused before prompting while already live.
                self.assertEqual(self.action("remove", a, PROMPT_KEY="ctrl-d").returncode, 1)
                self.tmux("kill-pane", "-t", live_panes[0])

        # Stopped manual session removed from registry before confirmation is refused.
        self.executable("fzf", f"""#!/bin/sh
echo '{{}}' > {shlex.quote(str(self.registry))}
echo y
""")
        result = self.action("remove", a)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("not a known session", result.stderr)

        # Live manual pane: replacement Pi ID, directory move, done->busy transition, corrupt registry.
        live = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=origin:",
                         "-c", str(self.repo), "sleep", "600")
        self.publish_pi(live, self.first_id, "Manual")
        self.tmux("set-option", "-p", "-t", live, "@agent_state", "done")
        for key_script in ("echo y", "printf '\\nctrl-d\\n'"):
            with self.subTest(replacement=key_script):
                self.publish_pi(live, self.first_id, "Manual")
                self.executable("fzf", f"""#!/bin/sh
tmux set-option -p -t {live} @agent_session_id {self.second_id}
{key_script}
""")
                result = self.action("remove", live)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("changed", result.stderr)
                self.assertEqual(self.tmux("show-option", "-pqv", "-t", live, "@agent_session_id"), self.second_id)

        self.publish_pi(live, self.first_id, "Manual")
        self.tmux("set-option", "-p", "-t", live, "@agent_state", "done")
        self.executable("fzf", f"""#!/bin/sh
tmux set-option -p -t {live} @agent_state busy
echo y
""")
        result = self.action("remove", live)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("not done", result.stderr)
        self.assertIn(live, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())

        self.tmux("set-option", "-p", "-t", live, "@agent_state", "done")
        self.executable("fzf", f"""#!/bin/sh
tmux respawn-pane -k -t {live} -c {shlex.quote(str(self.root))} -- sleep 600
tmux set-option -p -t {live} @agent_name pi \\; set-option -p -t {live} @agent_session_id {self.first_id} \\; set-option -p -t {live} @agent_state done
printf '\\nctrl-d\\n'
""")
        result = self.action("remove", live)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("moved", result.stderr)
        self.assertIn(live, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())

        self.tmux("respawn-pane", "-k", "-t", live, "-c", str(self.repo), "sleep", "600")
        self.publish_pi(live, self.first_id, "Manual")
        self.tmux("set-option", "-p", "-t", live, "@agent_state", "done")
        self.executable("fzf", f"""#!/bin/sh
printf '{{broken' > {shlex.quote(str(self.registry))}
echo y
""")
        result = self.action("remove", live)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("sessions.json", result.stderr)
        self.assertEqual(self.registry.read_text(), "{broken")
        self.assertIn(live, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())
        self.registry.write_text("{}")
        self.tmux("kill-pane", "-t", live)
        self.executable("fzf", orig_fzf)

        # Managed worktree on a changed branch (live and stopped) is never downgraded to manual removal.
        managed = self.create_task()
        workspace = self.worktree("task")
        self.git("switch", "-qc", "other-branch", cwd=workspace)
        self.assertIn("branch has changed", self.action("remove", managed, PROMPT_KEY="ctrl-d").stderr)
        self.assertIn(managed, self.tmux("list-panes", "-a", "-F", "#{pane_id}").split())
        self.assertEqual(self.action("stop", managed, "y").returncode, 130)
        self.assertIn("branch has changed", self.action("remove", self.session_target(workspace), PROMPT_KEY="ctrl-d").stderr)
        self.assertTrue(workspace.is_dir())
        # Raw paths outside the managed layout remain refused.
        self.assertIn("not a managed workspace", self.action("remove", self.repo, PROMPT_KEY="ctrl-d").stderr)
        self.assertIn("worktree not found", self.action("remove", self.root, PROMPT_KEY="ctrl-d").stderr)

    def test_dashboard_rapid_double_ctrl_d_on_manual_sibling_removes_only_selected(self):
        first = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=origin:",
                          "-c", str(self.repo), "sleep", "600")
        second = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=origin:",
                           "-c", str(self.repo), "sleep", "600")
        self.publish_pi(first, self.first_id, "Same label")
        self.publish_pi(second, self.second_id, "Same label")
        a, b = "pi:" + self.first_id, "pi:" + self.second_id
        self.assertEqual(self.action("stop", first, "y").returncode, 130)
        self.assertEqual(self.action("stop", second, "y").returncode, 130)
        dashboard = self.open_dashboard()
        self.wait_until(lambda: self.screen(dashboard).count("○ Same label") == 2, "siblings missing")
        self.tmux("send-keys", "-t", dashboard, "C-d", "C-d")
        self.wait_until(lambda: "✓ removed Same label" in self.screen(dashboard), "rapid Ctrl-D did not remove")
        self.assertEqual(list(self.registered()), [b])
        self.assertEqual(self.listed_ids(), [b])
        self.assertTrue(self.repo.is_dir())

    def test_plain_pimux_is_the_dashboard_and_fzf_flag_the_list(self):
        result = self.pimux("--fzf")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "picker-count").read_text(), "1")
        self.assertIsNone(self.switched())
        result = self.pimux("--native")
        self.assertEqual(result.returncode, 1)
        self.assertIn("usage: pimux [--fzf | list", result.stderr)
        self.open_dashboard()


    def open_named(self, name, **env):
        result = self.pimux("--name", name, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        dashboard = self.tmux("show-option", "-gqv", "@pimux_native_pane_" + name)
        self.assertEqual(self.tmux("display-message", "-p", "-t", dashboard, "#{session_name}"), name + "@pimux")
        self.wait_until(lambda: f"Pi v1.2.3 · {name}@pimux" in self.screen(dashboard), "named dashboard did not start")
        self.assertEqual(self.switched(), ["switch-client", "-t", dashboard])
        (self.root / "switch.json").unlink()
        return dashboard

    def recorded(self, command):
        path = self.root / (command + ".args")
        return path.read_text().split(SEP)[:-1] if path.exists() else None

    def test_named_dashboard_lists_only_the_sessions_it_created(self):
        self.assertIn("invalid dashboard name", self.pimux("--name", "a b").stderr)
        self.assertIn("usage:", self.pimux("--name", "foo", "list").stderr)
        dashboard = self.open_named("foo")
        # Reopening reuses it.
        self.assertEqual(self.open_named("foo"), dashboard)
        self.keys(dashboard, "C-n", "fresh@", "Enter")
        self.assertEqual(self.wait_for_pi()["args"], ["--name", "fresh"])
        (self.root / "pi.json").unlink()
        self.assertEqual(self.tmux("show-option", "-qv", "-t", "=fresh:", "@pimux_owner"), "foo")
        (self.root / "next-id").write_text(self.second_id)
        result = self.pimux("--name", "foo", "new", "other@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        (self.root / "pi.json").unlink()
        self.assertEqual(self.tmux("show-option", "-qv", "-t", "=other:", "@pimux_owner"), "foo")
        self.assertEqual(self.registered()["pi:" + self.second_id]["owner"], "foo")
        result = self.pimux("new", "plain@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        self.assertEqual(self.tmux("show-option", "-qv", "-t", "=plain:", "@pimux_owner"), "")
        self.until_refreshed(dashboard, lambda: "▢ fresh" in self.screen(dashboard) and "▢ other" in self.screen(dashboard),
                             "owned sessions are not listed")
        self.assertNotIn("plain", self.screen(dashboard))
        self.assertNotIn(" @foo", self.screen(dashboard))
        # The unnamed dashboard and the list show every session, tagged with its owner.
        result = self.run_script("pimux-list.sh", args=("--rows",))
        rows = {row.split(SEP)[1]: row for row in result.stdout.splitlines()}
        self.assertEqual(len(rows), 3)
        self.assertEqual(sum("\x1b[2m@foo\x1b[0m" in row for row in rows.values()), 2)
        unnamed = self.open_dashboard()
        self.until_refreshed(unnamed, lambda: "plain" in self.screen(unnamed), "the unnamed dashboard misses a session")
        self.wait_until(lambda: "▢ fresh @foo\n" in self.screen(unnamed), "no owner tag")
        self.assertIn("▢ other @foo\n    ▢ plain\n", self.screen(unnamed))

    def test_left_key_goes_to_the_owner_dashboard_or_offers_the_running_ones(self):
        # With no dashboards running, explicit pimux dashboards reports it and
        # never opens a popup or empty picker (including outside tmux with no server).
        for env in ({}, {"TMUX": "", "TEST_SOCKET": str(self.root / "absent.sock")}):
            with self.subTest(empty_env=env):
                result = self.pimux("dashboards", **env)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertIn("no running dashboards", result.stdout)
                self.assertIsNone(self.recorded("display-popup"))
                self.assertFalse((self.root / "fzf.json").exists())
        result = self.pimux("dashboards", "--pick")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIn("no running dashboards", result.stdout)
        self.assertFalse((self.root / "fzf.json").exists())

        named = self.open_named("foo")
        result = self.pimux("--name", "foo", "new", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        pane = self.tmux("list-panes", "-t", "=task", "-F", "#{pane_id}")
        binding = self.tmux("list-keys", "-T", "prefix", "Left")
        self.assertTrue(binding, self.tmux("list-keys"))
        binding = shlex.split(binding)[-1]
        self.assertIn("PIMUX_CLIENT=", binding)
        for command in (("toggle",), ("back",)):
            with self.subTest(command=command):
                (self.root / "switch.json").unlink(missing_ok=True)
                result = self.pimux(*command, TMUX_PANE=pane)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.switched(), ["switch-client", "-t", named])
        # From inside a dashboard the key offers the running dashboards, even if only one runs.
        (self.root / "switch.json").unlink()
        self.assertEqual(self.pimux("toggle", TMUX_PANE=named).returncode, 0)
        self.assertIsNone(self.switched())
        self.assertIn("dashboards --pick", self.recorded("display-popup")[-1])
        (self.root / "display-popup.args").unlink()
        # From an ownerless pane, prefix+Left jumps directly to the sole running
        # named dashboard without a popup or creating the plain one.
        self.tmux("run-shell", "-t", "%0", binding)
        self.assertIsNone(self.recorded("display-popup"))
        self.assertEqual(self.switched(), ["switch-client", "-t", named])
        self.assertEqual(self.tmux("show-option", "-gqv", "@pimux_native_pane"), "")
        self.assertNotIn("pimux", self.tmux("list-sessions", "-F", "#{session_name}").splitlines())
        # Explicit pimux dashboards still opens the picker for a sole running
        # dashboard, listing only running ones (no placeholder for the stopped default).
        (self.root / "switch.json").unlink()
        result = self.pimux("dashboards", TMUX_PANE="%0")
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        popup = self.recorded("display-popup")
        self.assertIsNotNone(popup)
        self.assertIsNone(self.switched())
        command = popup[-1]
        self.assertIn("dashboards --pick", command)
        # The same size as the agent list's popup, whichever picker runs in it.
        self.assertEqual(popup[popup.index("-w"):popup.index("-w") + 4], ["-w", "40%", "-h", "30%"])
        subprocess.run(["sh", "-c", command], cwd=self.repo, env=dict(self.env, PICK="foo@pimux"),
                       check=True, timeout=10)
        self.assertEqual(self.switched(), ["switch-client", "-t", named])
        rows = (self.root / "rows").read_text().splitlines()
        self.assertEqual([row.split(SEP)[1] for row in rows], ["foo@pimux"])
        self.assertNotIn("not running", "\n".join(rows))
        # Ownerless Pi on Pi's ← falls back to the unnamed dashboard, never creating it.
        (self.root / "switch.json").unlink()
        self.assertEqual(self.pimux("back", TMUX_PANE="%0").returncode, 0)
        self.assertIsNone(self.switched())
        # With zero dashboards running, the key starts and opens the unnamed one.
        self.tmux("kill-session", "-t", "=foo@pimux")
        (self.root / "display-popup.args").unlink()
        self.tmux("run-shell", "-t", "%0", binding)
        unnamed = self.tmux("show-option", "-gqv", "@pimux_native_pane")
        self.assertTrue(unnamed)
        self.assertEqual(self.switched(), ["switch-client", "-t", unnamed])
        self.assertIsNone(self.recorded("display-popup"))
        # Already running as the sole dashboard, it switches directly too.
        (self.root / "switch.json").unlink()
        self.tmux("run-shell", "-t", "%0", binding)
        self.assertEqual(self.switched(), ["switch-client", "-t", unnamed])
        self.assertIsNone(self.recorded("display-popup"))
        # An owner dashboard that is not running is created.
        (self.root / "switch.json").unlink()
        self.assertEqual(self.pimux("back", TMUX_PANE=pane).returncode, 0)
        self.assertEqual(self.switched(), ["switch-client", "-t", unnamed])
        (self.root / "switch.json").unlink()
        self.tmux("run-shell", "-t", pane, binding)
        named = self.tmux("show-option", "-gqv", "@pimux_native_pane_foo")
        self.assertEqual(self.tmux("display-message", "-p", "-t", named, "#{session_name}"), "foo@pimux")
        self.assertEqual(self.switched(), ["switch-client", "-t", named])
        # With multiple dashboards running, prefix+Left offers the picker with default first.
        (self.root / "switch.json").unlink()
        self.tmux("run-shell", "-t", "%0", binding)
        popup = self.recorded("display-popup")
        self.assertIsNotNone(popup)
        subprocess.run(["sh", "-c", popup[-1]], cwd=self.repo, env=dict(self.env, PICK="pimux"),
                       check=True, timeout=10)
        self.assertEqual(self.switched(), ["switch-client", "-t", unnamed])
        rows = (self.root / "rows").read_text().splitlines()
        self.assertEqual([row.split(SEP)[1] for row in rows], ["pimux", "foo@pimux"])
        self.assertNotIn("not running", "\n".join(rows))

    def without_fzf(self):
        """A PATH with the stubs but no fzf, even where fzf is installed."""
        (self.bin / "fzf").unlink()
        tools = self.root / "tools"
        tools.mkdir()
        for tool in ("git", "python3"):
            (tools / tool).symlink_to(shutil.which(tool))
        return f"{self.bin}:{tools}"

    def picker_pane(self, path, *args):
        # tmux sets a pane's PATH itself, whatever -e says.
        pane = self.tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-c", str(self.repo),
                         shutil.which("env"), f"PATH={path}", "TMUX_PANE=%0", str(BINARY), *args)
        self.tmux("set-option", "-p", "-t", pane, "remain-on-exit", "on")
        return pane

    def test_pickers_without_fzf_run_built_in_in_the_same_popup(self):
        result = self.pimux("--name", "foo", "new", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        pane = self.tmux("list-panes", "-t", "=task", "-F", "#{pane_id}")
        session = self.tmux("display-message", "-p", "-t", pane, "#{session_id}")
        self.tmux("set-option", "-p", "-t", pane, "@agent_state", "wait")
        path = self.without_fzf()
        result = self.pimux("init", PATH=path)
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        binding = self.tmux("list-keys", "-T", "prefix", "a")
        self.assertIn('display-popup -E -d "#{pane_current_path}" -h "30%" -w "40%" ', binding)
        self.assertTrue(binding.endswith("/pimux' list\""), binding)
        # The agent list: every agent with its owner tag; typing filters, Enter jumps.
        picker = self.picker_pane(path, "list")
        self.wait_until(lambda: "@foo" in self.screen(picker), self.screen(picker))
        screen = self.screen(picker)
        self.assertTrue(screen.startswith("pimux >"), screen)
        self.assertRegex(screen, r"1/1\n─+\n❯ ◆ task @foo +0\.0   repo with 'qu… blocked\n")
        self.assertTrue(screen.endswith("\n  enter jump/resume · ctrl-n new · ctrl-o shell · ctrl-r rename · esc close"), screen)
        self.keys(picker, "zz")
        self.wait_until(lambda: "0/1" in self.screen(picker), "the filter did not apply")
        self.keys(picker, "BSpace", "BSpace", "TAS")
        self.wait_until(lambda: "pimux > TAS" in self.screen(picker) and "1/1" in self.screen(picker),
                        "the filter is not case-insensitive")
        self.keys(picker, "Enter")
        self.wait_until(lambda: self.switched() == ["switch-client", "-t", session], "enter did not jump")
        self.wait_until(lambda: self.tmux("display-message", "-p", "-t", picker, "#{pane_dead}") == "1",
                        "the list did not close")
        # Esc closes it without acting.
        (self.root / "switch.json").unlink()
        picker = self.picker_pane(path, "list")
        self.wait_until(lambda: "task" in self.screen(picker), "the list did not show")
        self.keys(picker, "Escape")
        self.wait_until(lambda: self.tmux("display-message", "-p", "-t", picker, "#{pane_dead_status}") == "0",
                        "esc did not close the list")
        self.assertIsNone(self.switched())
        # Ctrl-O opens a shell in the agent's session.
        windows = self.tmux("list-windows", "-t", session, "-F", "#{window_id}").split()
        picker = self.picker_pane(path, "list")
        self.wait_until(lambda: "task" in self.screen(picker), "the list did not show")
        self.keys(picker, "C-o")
        self.wait_until(lambda: self.switched() == ["switch-client", "-t", session], "ctrl-o did not switch")
        self.assertEqual(len(self.tmux("list-windows", "-t", session, "-F", "#{window_id}").split()), len(windows) + 1)
        # Ctrl-R renames, in a prompt of its own that starts with the name.
        picker = self.picker_pane(path, "list")
        self.wait_until(lambda: "task" in self.screen(picker), "the list did not show")
        self.keys(picker, "C-r")
        self.wait_until(lambda: "Rename task" in self.screen(picker) and "> task" in self.screen(picker), self.screen(picker))
        self.keys(picker, "BSpace", "BSpace", "BSpace", "BSpace", "picked", "Enter")
        self.wait_until(lambda: self.tmux("display-message", "-p", "-t", pane, "#{session_name}|#{@agent_session}")
                        == "picked|picked", "ctrl-r did not rename")
        self.wait_until(lambda: "◆ picked" in self.screen(picker), "the list did not come back")
        self.keys(picker, "Escape")
        # The dashboard picker: empty without running dashboards, then named alone,
        # then default first once running too.
        for args in (("dashboards",), ("dashboards", "--pick")):
            with self.subTest(args=args):
                result = self.pimux(*args, PATH=path)
                self.assertEqual((result.returncode, result.stderr), (0, ""))
                self.assertIn("no running dashboards", result.stdout)
                self.assertIsNone(self.recorded("display-popup"))
        named = self.open_named("foo")
        picker = self.picker_pane(path, "dashboards", "--pick")
        self.wait_until(lambda: "foo@pimux" in self.screen(picker), "the dashboards did not show")
        screen = self.screen(picker)
        self.assertIn("1/1\n", screen)
        self.assertIn("❯ foo@pimux            1 blocked\n", screen)
        self.assertNotIn("not running", screen)
        self.keys(picker, "Enter")
        self.wait_until(lambda: self.switched() == ["switch-client", "-t", named], "enter did not open the dashboard")
        self.open_dashboard()
        picker = self.picker_pane(path, "dashboards", "--pick")
        self.wait_until(lambda: "foo@pimux" in self.screen(picker), "the dashboards did not show")
        screen = self.screen(picker)
        self.assertIn("2/2\n", screen)
        self.assertIn("❯ pimux                1 blocked\n  foo@pimux            1 blocked\n", screen)
        self.assertNotIn("not running", screen)
        self.keys(picker, "C-j", "Enter")
        self.wait_until(lambda: self.switched() == ["switch-client", "-t", named], "enter did not open the dashboard")

    def test_named_dashboard_owns_and_lists_a_session_without_a_worktree(self):
        dashboard = self.open_named("foo")
        result = self.pimux("--name", "foo", "new", "notes")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi(), {"args": ["--name", "notes"], "cwd": str(self.repo)})
        self.assertEqual(self.tmux("show-option", "-qv", "-t", "=notes:", "@pimux_owner"), "foo")
        entry = self.registered()["pi:" + self.first_id]
        self.assertEqual((entry["owner"], entry["manual"], entry["path"]), ("foo", True, str(self.repo)))
        self.assertFalse((self.repo / ".worktrees").exists())
        self.until_refreshed(dashboard, lambda: "▢ notes" in self.screen(dashboard), "the session is not listed")
        # Alt-Enter on a task starts one too, named for the task.
        (self.root / "pi.json").unlink()
        (self.root / "naming-reply").write_text("jot ideas")
        self.keys(dashboard, "jot down ideas")
        self.wait_until(lambda: "enter worktree · alt-enter no worktree" in self.screen(dashboard), "no hint for the task")
        self.keys(dashboard, "M-Enter")
        self.assertEqual(self.wait_for_pi(), {"args": ["--name", "jot-ideas", "--", "jot down ideas"], "cwd": str(self.repo)})
        self.wait_until(lambda: "✓ created jot-ideas (no worktree)" in self.screen(dashboard), "no status line")
        self.assertEqual(self.tmux("show-option", "-qv", "-t", "=jot-ideas:", "@pimux_owner"), "foo")
        self.assertFalse((self.repo / ".worktrees").exists())
        self.until_refreshed(dashboard, lambda: "▢ jot-ideas" in self.screen(dashboard), "the task's session is not listed")

    def test_built_in_picker_ctrl_n_asks_for_a_name(self):
        path = self.without_fzf()
        for query, cwd in (("notes", self.repo), ("task@", self.worktree("task"))):
            with self.subTest(query=query):
                (self.root / "pi.json").unlink(missing_ok=True)
                picker = self.picker_pane(path, "list")
                self.wait_until(lambda: "ctrl-n new" in self.screen(picker), self.screen(picker))
                self.keys(picker, "C-n")
                self.wait_until(lambda: "Session name >" in self.screen(picker), self.screen(picker))
                self.assertIn("name (no worktree), name@ or name@base (worktree)", self.screen(picker))
                self.keys(picker, query, "Enter")
                self.assertEqual(self.wait_for_pi()["cwd"], str(cwd))
        self.assertEqual(self.git("branch", "--format=%(refname:short)"), "main\ntask")

    def test_resume_restores_the_owner(self):
        result = self.pimux("--name", "foo", "new", "task@")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.wait_for_pi()
        self.assertEqual(self.registered()["pi:" + self.first_id]["owner"], "foo")
        self.tmux("kill-session", "-t", "=task")
        (self.root / "pi.json").unlink()
        self.assertIn("pi:" + self.first_id, self.listed_ids())
        result = self.action("resume", "pi:" + self.first_id)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.wait_for_pi()["args"], ["--session", self.first_id, "--name", "task"])
        self.assertEqual(self.tmux("show-option", "-qv", "-t", "=task:", "@pimux_owner"), "foo")
        self.assertEqual(self.registered()["pi:" + self.first_id]["owner"], "foo")

if __name__ == "__main__":
    unittest.main()
