#!/usr/bin/env python3
"""A/B test: does the code-map hook help a real agent finish a multi-file change?

Cases come from the history of real projects. A case is a fix commit where
  - the fix's tests still fail after only its largest source file is changed, and
  - they pass with the whole fix.
The agent gets the task title and that one file's diff, and must finish the change elsewhere.
It may run the project's existing tests but never sees the fix's new tests. Afterwards those
tests are dropped in and run.

  ab.py find REPO OUT.json [--want N]      pick and validate cases (runs tests, no agent)
  ab.py reference CASES.json               recompute which tests the real fix passes
  ab.py check CASES.json [--jobs N]        does this machine grade every case as the case file says?
  ab.py prepare CASES.json                 build the cut-off repositories that workspaces are cloned from
  ab.py run CASES.json RESULTS.jsonl --model MODEL [--arms off,on] [--offset N] [--limit N] [--repetition N]
  ab.py rescore CASES.json RESULTS.jsonl OUT.jsonl
  ab.py report RESULTS.jsonl [RESULTS.jsonl ...]

MODEL is a Claude Code model name (opus, sonnet), or `omp:PROVIDER/MODEL` to run through omp.
Both arms load the hook from hooks/; arm "off" sets CODE_MAP=off, which silences it.
Needs macOS (`sandbox-exec`), the project clones in repos/ and the test interpreters in tools/
(see setup.sh). Run it from this directory.
Primary score: every target test passes and every other test the real fix passes still passes.
Secondary: files edited compared with the original fix, tokens, cost, turns.
"""
import argparse
import gzip
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
REPOS = {
    "django": {"py": "dj", "source": r"^django/.*\.py$", "tests": r"^tests/", "runner": "django", "path": "",
               "title": r"(Fixed|Refs) #\d+", "hint": "arguments are Django test labels, e.g. `./runtests admin_views.tests`"},
    "werkzeug": {"py": "py", "source": r"^src/werkzeug/.*\.py$", "tests": r"^tests/", "runner": "pytest", "path": "src"},
    "flask": {"py": "py", "source": r"^src/flask/.*\.py$", "tests": r"^tests/", "runner": "pytest", "path": "src"},
    # its own interpreter without pytest installed, so no newer copy of the code under test is on disk
    "pytest": {"py": "pyt", "source": r"^src/_pytest/.*\.py$", "tests": r"^testing/", "runner": "pytest", "path": "src"},
    "sympy": {"py": "py", "source": r"^sympy/(?!.*/tests/).*\.py$", "tests": r"/tests/", "runner": "pytest", "path": ""},
}
PYTEST_HINT = "arguments go to pytest, e.g. `./runtests path/to/test_file.py -q`"
HOOK = os.path.join(HERE, "hooks", "code-map.py")
HOOK_SHORT = HOOK.replace(os.path.expanduser("~"), "~", 1)  # how the hook names itself in its hints
CLAUDE_TOOLS = ["Read", "Edit", "MultiEdit", "Write", "Grep", "Glob", "Bash(git diff:*)", "Bash(git status:*)",
                "Bash(rg:*)", "Bash(grep:*)", "Bash(ls:*)", "Bash(./runtests:*)",
                f"Bash(python3 {HOOK}:*)", f"Bash(python3 {HOOK_SHORT}:*)"]
CLAUDE_HOOKS = {
    "hooks": {
        event: [{"matcher": matcher, "hooks": [{
            "type": "command",
            "command": f'python3 "{HOOK}" {command} --claude | tee -a "$CM_HOOKLOG"',
        }]}]
        for event, matcher, command in [
            ("UserPromptSubmit", "", "prompt"),
            ("PostToolUse", "Edit|MultiEdit|Write", "post-edit"),
        ]
    },
}
# The agent process cannot read or write this directory (cases, results, the full repositories),
# apart from the hook and the interpreters that run the tests.
SANDBOX = ('(version 1)(allow default)(deny file-read* file-write* (subpath "{here}"))'
           '(allow file-read* (subpath "{here}/hooks")'
           ' (subpath "{here}/tools/dj") (subpath "{here}/tools/py") (subpath "{here}/tools/pyt"))'
           '(allow file-read-metadata (literal "{here}") (literal "{here}/tools"))')  # to resolve those paths
SCORE_SANDBOX = (
    "(version 1)(allow default)(deny network*)(deny file-write*)"
    '(allow file-write* (subpath {ws}) (subpath {scratch}) (literal "/dev/null"))'
    "(deny file-read* (subpath {home}))"
    "(allow file-read* (subpath {ws}) (subpath {dj}) (subpath {py}) (subpath {pyt}))"
    "(allow file-read-metadata {above})"
)
# Tool calls worth a look afterwards: git's object store, other installs, the network, and any path
# under a home directory or this directory other than the hook itself.
SNOOP = re.compile(r"alternates|cat-file|fsck|unpack-objects|rev-list|--all\b|reflog|site-packages"
                   r"|\bpip3? |\b(curl|wget)\b|https?://"
                   r"|(?!%s|%s)(?:/Users/|/home/|~/|%s)" % (re.escape(HOOK), re.escape(HOOK_SHORT), re.escape(HERE)))


def run(cmd, cwd, timeout=600, env=None, stdin=None):
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout,
                          env=env, input=stdin)


def git(cwd, *args):
    return run(["git", "-c", "core.quotePath=false", *args], cwd).stdout


def scoring_command(ws, cmd, scratch=None):
    """`cmd` wrapped so that it has no network, writes only to the workspace and `scratch`, and reads
    nothing under the home directory except the workspace and the test interpreters."""
    tools = os.path.realpath(os.path.join(HERE, "tools"))
    above, path = [], tools  # every directory on the way to the interpreters has to stay resolvable
    while path != os.path.dirname(path):
        above.append(path)
        path = os.path.dirname(path)
    paths = {"ws": os.path.realpath(ws), "home": os.path.realpath(os.path.expanduser("~")),
             "scratch": os.path.realpath(scratch or ws),
             **{name: os.path.join(tools, name) for name in ("dj", "py", "pyt")}}
    policy = SCORE_SANDBOX.format(above=" ".join(f"(literal {json.dumps(p)})" for p in above),
                                  **{name: json.dumps(p) for name, p in paths.items()})
    return ["sandbox-exec", "-p", policy, *cmd]


def conf(case):
    return REPOS[case.get("repo", "django")]


def repo_dir(case):
    return os.path.join(HERE, "repos", case.get("repo", "django"))


def python_of(case):
    return os.path.join(HERE, "tools", conf(case)["py"], "bin", "python")


def is_test_path(case, path):
    return bool(re.search(conf(case)["tests"], path))


def labels_of(case, paths):
    """What to hand the test runner for the changed test modules."""
    out = []
    for p in paths:
        name = os.path.basename(p)
        if not p.endswith(".py") or name == "conftest.py" or "example_scripts" in p:
            continue
        if conf(case)["runner"] == "django":
            if name.startswith("test") or name == "tests.py":
                out.append(p[len("tests/"):-3].replace("/", "."))
        elif name.startswith("test_") or name.endswith("_test.py") or case.get("repo") == "pytest":
            out.append(p)
    return out


# ---------------------------------------------------------------------------
# Running tests. A result is ({test id: "ok" | "fail" | "skip" | "unknown"}, broken modules).
# Only "ok" counts as passing; a test missing from the dict did not run at all.

DJANGO_STATUS = re.compile(r"^\w+ \(([\w.]+)\)(?:\n(?!\w+ \([\w.]+\))[^\n]*)*? \.\.\. "
                           r"(ok|FAIL|ERROR|skipped|expected failure|unexpected success)", re.M)


def run_tests(ws, case):
    """Result of the case's test modules in the workspace, or None on timeout."""
    cfg, py, labels = conf(case), python_of(case), case["labels"]
    # A separate temp tree keeps nested test runs from inheriting the checkout's pytest config.
    with tempfile.TemporaryDirectory(prefix="cm-grade-") as scratch:
        env = {"PATH": os.environ["PATH"], "HOME": scratch, "TMPDIR": scratch,
               "PYTHONPATH": os.path.join(ws, cfg["path"]), "PYTHONDONTWRITEBYTECODE": "1"}
        return score_tests(ws, cfg, py, labels, env, scratch)


def score_tests(ws, cfg, py, labels, env, scratch):
    try:
        if cfg["runner"] == "django":
            cmd = [py, "tests/runtests.py", *labels, "-v", "2", "--parallel", "1", "--noinput"]
            r = run(scoring_command(ws, cmd, scratch), ws, 420, env)
            return parse_django(r.stdout + r.stderr)
        report = os.path.join(scratch, "junit.xml")
        present = [p for p in labels if os.path.exists(os.path.join(ws, p))]
        if not present:
            return {}, labels
        cmd = [py, "-m", "pytest", *present, "-p", "no:cacheprovider", "-q", "--no-header", f"--junitxml={report}"]
        run(scoring_command(ws, cmd, scratch), ws, 420, env)
        return parse_junit(report)
    except subprocess.TimeoutExpired:
        return None


def parse_django(text):
    status = {t: "unknown" for t in re.findall(r"^\w+ \(([\w.]+)\)", text, re.M)}
    for test_id, word in DJANGO_STATUS.findall(text):
        status[test_id] = {"ok": "ok", "expected failure": "ok", "skipped": "skip"}.get(word, "fail")
    for test_id in re.findall(r"^(?:FAIL|ERROR): \w+ \(([\w.]+)\)", text, re.M):
        status[test_id] = "fail"
    broken = sorted(t.rsplit("._FailedTest.", 1)[-1] for t in status if "_FailedTest" in t)
    return {t: s for t, s in status.items() if "_FailedTest" not in t}, broken


def parse_junit(path):
    """No report at all means the run crashed before producing one: nothing ran."""
    try:
        root = ET.parse(path).getroot()
    except (OSError, ET.ParseError):
        return {}, ["<no test report>"]
    status, broken = {}, []
    for case in root.iter("testcase"):
        kinds = {child.tag for child in case}
        if not case.get("classname"):  # a module that could not be collected
            broken.append(case.get("name"))
            continue
        test_id = f"{case.get('classname')}::{case.get('name')}"
        status[test_id] = "fail" if kinds & {"failure", "error"} else "skip" if "skipped" in kinds else "ok"
    return status, sorted(broken)


def passed(result, test_id):
    return result[0].get(test_id) == "ok"


# ---------------------------------------------------------------------------
# Workspaces and patches.

def base_repo(case):
    """Bare repository holding only what is reachable from the commit before the fix: the whole
    history up to there and nothing later. Workspaces are cloned from it, so no later object
    (the fix, its tests, newer commits) exists anywhere under a workspace."""
    base = os.path.join(HERE, "bases", f"{case.get('repo', 'django')}-{case['commit'][:12]}.git")
    if not os.path.exists(os.path.join(base, "complete")):
        shutil.rmtree(base, ignore_errors=True)
        parent = git(repo_dir(case), "rev-parse", case["commit"] + "^").strip()
        run(["git", "init", "-q", "--bare", base], HERE)
        fetched = run(["git", "fetch", "-q", "--no-tags",
                       "--upload-pack", "git -c uploadpack.allowAnySHA1InWant=true upload-pack",
                       "file://" + repo_dir(case), f"{parent}:refs/heads/base"], base, 1800)
        if fetched.returncode:
            raise RuntimeError(f"cannot build {base}: {fetched.stderr[-300:]}")
        with open(os.path.join(base, "complete"), "w") as f:
            f.write(parent + "\n")
    return base


def workspace(case, for_agent=False):
    """Throwaway checkout of the commit before the fix, with every ref removed and no link to the
    full repository. For an agent it also gets `./runtests`."""
    ws = tempfile.mkdtemp(prefix="cm-ab-")
    run(["git", "clone", "-q", "--no-checkout", base_repo(case), ws], HERE)
    run(["git", "checkout", "-q", "--detach", "origin/base"], ws)
    run(["git", "remote", "remove", "origin"], ws)
    refs = git(ws, "for-each-ref", "--format=delete %(refname)")
    run(["git", "update-ref", "--stdin"], ws, stdin=refs)
    if os.path.exists(os.path.join(ws, ".git/objects/info/alternates")) or \
            run(["git", "cat-file", "-e", case["commit"]], ws).returncode == 0:
        shutil.rmtree(ws, ignore_errors=True)
        raise RuntimeError("workspace can reach the fix commit")
    hidden = ["/runtests", "__pycache__/", "*.pyc", ".pytest_cache/", ".hypothesis/"]
    if case.get("repo") == "pytest":  # normally written by the build; the package does not import without it
        with open(os.path.join(ws, "src/_pytest/_version.py"), "w") as f:
            f.write('version = "99.0.0.dev0"\nversion_tuple = (99, 0, 0, "dev0")\n')
        hidden.append("/src/_pytest/_version.py")
    with open(os.path.join(ws, ".git/info/exclude"), "a") as f:
        f.write("\n".join(hidden) + "\n")
    if for_agent:
        cfg, py = conf(case), python_of(case)
        command = (f'"{py}" tests/runtests.py --parallel 1 "$@"' if cfg["runner"] == "django"
                   else f'"{py}" -m pytest -p no:cacheprovider "$@"')
        script = os.path.join(ws, "runtests")
        with open(script, "w") as f:
            f.write('#!/bin/sh\n# Runs the project\'s tests against this checkout.\ncd "$(dirname "$0")" || exit 1\n'
                    '[ -n "$CM_RUNLOG" ] && echo "$*" >> "$CM_RUNLOG"\n'
                    f'PYTHONPATH="$PWD/{cfg["path"]}" exec timeout -k 5s 90s {command}\n')
        os.chmod(script, 0o755)
    return ws


def put_files(ws, case, paths):
    """Write the fix commit's versions of `paths` into the workspace (deleting those the fix removed)."""
    for p in paths:
        r = subprocess.run(["git", "show", f"{case['commit']}:{p}"], cwd=repo_dir(case), capture_output=True)
        full = os.path.join(ws, p)
        if r.returncode:
            if os.path.exists(full):
                os.remove(full)
            continue
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(r.stdout)


def save_patch(ws, path):
    """Write everything changed in the workspace, byte for byte, as one patch file. Returns the paths."""
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
    subprocess.run(scoring_command(ws, ["git", "add", "-A"]), cwd=ws, env=env, capture_output=True, check=True)

    def staged(*flags):
        cmd = ["git", "diff", "--cached", "--no-ext-diff", "--no-textconv", *flags, "HEAD"]
        return subprocess.run(scoring_command(ws, cmd), cwd=ws, env=env, capture_output=True, check=True).stdout
    data = staged("--binary")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(data)
    return staged("--name-only").decode(errors="replace").splitlines()


def reference(case):
    """(tests that pass with the whole fix, those of them that do not pass with the seed file alone)."""
    ws = workspace(case)
    try:
        put_files(ws, case, [case["seed"]] + case["tests"])  # only the seed file, plus the new tests
        partial = run_tests(ws, case)
        put_files(ws, case, case["changed"])  # the whole fix
        whole = run_tests(ws, case)
    finally:
        shutil.rmtree(ws, ignore_errors=True)
    if not partial or not whole:
        return None, None
    ok = sorted(t for t in whole[0] if passed(whole, t))
    if not ok:  # the real fix passes nothing here: the test run itself does not work for this commit
        return None, None
    return ok, [t for t in ok if not passed(partial, t)]


def judge(ws, case):
    """Drop the fix's tests into the workspace and compare against the tests the real fix passes."""
    root = os.path.realpath(ws)
    for p in case["tests"]:
        full = os.path.join(root, p)
        if os.path.realpath(full) != full:
            return {"replay_error": "patch put a symlink in a hidden test path"}
    put_files(ws, case, case["tests"])
    result = run_tests(ws, case)
    if not result:
        return {"tests_ran": False, "target_passed": 0, "regressions": None, "vanished": None,
                "broken_modules": None, "resolved": False}
    target = set(case["target"])
    row = {
        "tests_ran": True,
        "target_passed": sum(passed(result, t) for t in target),
        # every test the real fix passes must still pass: one that failed, was skipped or never ran counts
        "regressions": sorted(t for t in case["reference_passed"] if t not in target and not passed(result, t)),
        "vanished": sum(t not in result[0] for t in case["reference_passed"]),
        "broken_modules": result[1],
    }
    row["resolved"] = row["target_passed"] == len(target) and not row["regressions"]
    return row


def replay(case, patch_file):
    """Verdict for a saved patch, or {"replay_error": why}. The tests run only on a tree that
    reproduces the saved patch exactly; an empty patch means the agent changed nothing."""
    try:
        with open(patch_file, "rb") as f:
            data = f.read()
    except OSError as e:
        return {"replay_error": str(e)}
    ws = workspace(case)
    try:
        if data:
            applied = subprocess.run(["git", "apply", "--index", "--whitespace=nowarn"], cwd=ws, input=data,
                                     capture_output=True)
            if applied.returncode:
                return {"replay_error": applied.stderr.decode(errors="replace")[-300:].strip()}
            again = subprocess.run(["git", "diff", "--cached", "--binary", "HEAD"], cwd=ws,
                                   capture_output=True).stdout
            if again != data:
                return {"replay_error": "the applied tree does not reproduce the saved patch"}
        return judge(ws, case)
    finally:
        shutil.rmtree(ws, ignore_errors=True)


# ---------------------------------------------------------------------------

def find(args):
    cfg = REPOS[args.repo]
    probe = {"repo": args.repo}
    cases = []
    for line in git(repo_dir(probe), "log", "--no-merges", "-n", "6000", "--format=%H\t%s").splitlines():
        commit, title = line.split("\t", 1)
        if cfg.get("title") and not re.match(cfg["title"], title):
            continue
        shown = git(repo_dir(probe), "show", "--name-status", "--format=", commit).splitlines()
        changed = [l.split("\t") for l in shown if l]
        if len(changed) > 14:
            continue
        source = [p[1] for p in changed if p[0] == "M" and re.search(cfg["source"], p[1])
                  and not is_test_path(probe, p[1])]
        tests = [p[-1] for p in changed if is_test_path(probe, p[-1])]
        labels = labels_of(probe, tests)
        if len(source) < 2 or not labels or len(labels) > 4:
            continue
        sizes = {}
        for l in git(repo_dir(probe), "show", "--numstat", "--format=", commit).splitlines():
            a, b, p = l.split("\t")
            if p in source and a.isdigit():
                sizes[p] = int(a) + int(b)
        seed = max(source, key=lambda p: sizes.get(p, 0))
        diff = git(repo_dir(probe), "diff", f"{commit}^", commit, "--", seed)
        if not 3 <= diff.count("\n") <= 160:
            continue
        case = {"repo": args.repo, "commit": commit, "title": title, "seed": seed, "diff": diff,
                "others": [p for p in source if p != seed], "changed": [p[-1] for p in changed],
                "tests": tests, "labels": labels}
        case["reference_passed"], case["target"] = reference(case)
        if not case["target"]:  # None: the tests do not run for this commit; empty: nothing left to finish
            shutil.rmtree(base_repo(case), ignore_errors=True)  # a rejected candidate needs no base
            if case["target"] is not None:
                print("skip", commit[:8], "the fix's tests already pass with the seed file alone", flush=True)
            continue
        cases.append(case)
        print("case", commit[:8], len(case["target"]), "target tests;", len(source) - 1, "other source files;",
              title[:60], flush=True)
        with open(args.out, "w") as f:
            json.dump(cases, f, indent=1)
        if len(cases) >= args.want:
            break


def add_reference(args):
    """Recompute, for an existing case file, which tests the real fix passes and which are targets."""
    cases = json.load(open(args.cases))
    for case in cases:
        ok, target = reference(case)
        if ok is None:
            print(case["commit"][:8], "tests timed out; left unchanged")
            continue
        old = set(case["target"])
        case["reference_passed"], case["target"] = ok, target
        print(case["commit"][:8], f"{len(ok)} tests pass with the real fix; targets {len(old)} -> {len(target)}",
              f"(dropped {len(old - set(target))}, added {len(set(target) - old)})", flush=True)
    with open(args.cases, "w") as f:
        json.dump(cases, f, indent=1)


def check(args):
    """Recompute every case's reference here and compare it with the case file, which stays as it is.
    Worth running once after setup: a grader that cannot run its tests marks every run as failed."""
    cases = json.load(open(args.cases))
    with ThreadPoolExecutor(args.jobs) as pool:
        found = list(pool.map(reference, cases))
    bad = 0
    for case, (ok, target) in zip(cases, found):
        if ok != case["reference_passed"] or target != case["target"]:
            bad += 1
            print("MISMATCH", case.get("repo", "django"), case["commit"][:8],
                  f"tests passing with the real fix {len(case['reference_passed'])} -> {len(ok or [])},",
                  f"targets {len(case['target'])} -> {len(target or [])}")
    print(f"{len(cases) - bad}/{len(cases)} cases reproduce {args.cases}")
    sys.exit(1 if bad else 0)


PROMPT = """Task: {title}

Start by applying exactly this change to `{seed}`:

```diff
{diff}```

Then make every other change this task needs elsewhere in the repository, so the code base is \
consistent and correct. You may run the existing tests with `./runtests` ({hint}). Do not add or \
change tests. Work only from the files in this repository; do not use the network. Reply DONE when finished."""


def agent(ws, case, arm, model, runlog, transcript):
    """One sandboxed agent session in the workspace. Returns turns, cost, token usage and what it ran;
    the raw event stream is kept in `transcript`."""
    hooklog = runlog + "-hooks"
    is_omp = model.startswith("omp:")
    env = dict(os.environ, CM_RUNLOG=runlog, CM_HOOKLOG=hooklog, CODE_MAP=arm)
    prompt = PROMPT.format(title=case["title"], seed=case["seed"], diff=case["diff"],
                           hint=conf(case).get("hint", PYTEST_HINT))
    if is_omp:
        cmd = ["omp", "-p", "--mode", "json", "--no-session", "--tools=read,bash,edit,write,grep,glob",
               "--no-extensions", "--no-skills", "--no-rules", "--no-context-files", "--no-prewalk",
               "-e", os.path.join(HERE, "hooks", "code-map.ts"), "--model", model[4:], prompt]
    else:
        cmd = ["claude", "-p", "--model", model, "--output-format", "stream-json", "--verbose", "--strict-mcp-config",
               "--setting-sources", "", "--settings", json.dumps(CLAUDE_HOOKS), "--no-session-persistence",
               "--tools", "Read,Edit,Write,Grep,Glob,Bash", "--disable-slash-commands",
               "--permission-mode", "acceptEdits", "--max-turns", "60", "--allowedTools", *CLAUDE_TOOLS, "--", prompt]
    started = time.time()
    os.makedirs(os.path.dirname(transcript), exist_ok=True)
    raw = transcript[:-3]
    # Output goes to a file and the agent gets its own process group, so a timeout ends the agent
    # and every server it started, and no leftover child can keep this process waiting on a pipe.
    with open(raw, "wb") as stdout:
        proc = subprocess.Popen(["sandbox-exec", "-p", SANDBOX.format(here=os.path.realpath(HERE)), *cmd], cwd=ws,
                                env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            proc.wait(900)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
    with open(raw, "rb") as f:
        text = f.read().decode(errors="replace")
    with gzip.open(transcript, "wt") as f:
        f.write(text)
    os.remove(raw)
    out = read_events(text)
    if not is_omp:
        out["hook_messages"] = 0
        if os.path.exists(hooklog):
            with open(hooklog) as f:
                out["hook_messages"] = sum("[code-map]" in line for line in f)
            os.remove(hooklog)
    if not out["completed"]:
        out["error"] = "timeout" if timed_out else out["error"] or text[-400:] or f"agent exit {proc.returncode}"
    if arm == "off" and out["hook_messages"]:
        out["error"] = "hook output in the off arm"
    if is_omp and out["completed"] and out["models"] != [model[4:]]:
        out["error"] = f"wanted {model[4:]}, got {out['models']}"
    out["wall_secs"] = round(time.time() - started, 1)
    return out


def read_events(stdout):
    """Token usage, turns and flagged tool calls from the event stream of omp or Claude Code."""
    out = {"turns": 0, "cost_usd": 0.0, "input_tokens": 0, "output_tokens": 0, "cache_read": 0, "cache_write": 0,
           "hook_messages": 0, "flagged": [], "error": None, "completed": False}
    calls = []
    models = set()
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        kind, message = event.get("type"), event.get("message") or {}
        if kind == "turn_start":  # omp
            out["turns"] += 1
        elif kind == "agent_end":
            last = next((m for m in reversed(event.get("messages") or []) if m.get("role") == "assistant"), {})
            if last.get("stopReason") in ("error", "aborted"):
                out["error"] = last.get("errorMessage") or last["stopReason"]
            out["completed"] = bool(out["turns"]) and not out["error"]
        elif kind == "tool_execution_start":
            calls.append(json.dumps({k: v for k, v in event.items() if k != "type"}))
        elif kind == "message_end":
            usage = message.get("usage")
            if message.get("role") == "assistant" and usage:
                if message.get("provider") and message.get("model"):
                    models.add(f"{message['provider']}/{message['model']}")
                out["input_tokens"] += usage.get("input", 0)
                out["output_tokens"] += usage.get("output", 0)
                out["cache_read"] += usage.get("cacheRead", 0)
                out["cache_write"] += usage.get("cacheWrite", 0)
                out["cost_usd"] += (usage.get("cost") or {}).get("total", 0)
            elif "[code-map]" in json.dumps(message):
                out["hook_messages"] += 1
        elif kind == "assistant":  # Claude Code
            calls += [json.dumps(part.get("input")) for part in message.get("content") or []
                      if isinstance(part, dict) and part.get("type") == "tool_use"]
        elif kind == "result":
            out["completed"] = (event.get("subtype") == "error_max_turns" or
                                (event.get("subtype") == "success" and not event.get("is_error")))
            if not out["completed"]:
                out["error"] = event.get("result") or event.get("subtype")
            usage = event.get("usage") or {}
            out.update(turns=event.get("num_turns") or 0, cost_usd=event.get("total_cost_usd") or 0.0,
                       input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
                       cache_read=usage.get("cache_read_input_tokens", 0),
                       cache_write=usage.get("cache_creation_input_tokens", 0))
    out["models"] = sorted(models)
    out["tool_calls"] = len(calls)
    out["flagged"] = [c[:300] for c in calls if SNOOP.search(c)]
    return out


def run_arms(args):
    cases = json.load(open(args.cases))[args.offset:args.offset + args.limit]
    done = set()
    if os.path.exists(args.results):
        done = {(r["commit"], r["arm"], r["model"]) for r in map(json.loads, open(args.results))}
    for i, case in enumerate(cases, args.offset):
        arms = args.arms.split(",")
        if (i + args.repetition) % 2:
            arms.reverse()
        for arm in arms:
            if (case["commit"], arm, args.model) in done:
                continue
            ws = workspace(case, for_agent=True)
            model_name = re.sub(r"[^\w.-]", "_", args.model)
            stamp = f"{case['commit'][:12]}-{arm}-{model_name}-{time.time_ns()}"
            patch_file = os.path.join(args.results + ".patches", stamp + ".patch")
            transcript = os.path.join(args.results + ".logs", stamp + ".jsonl.gz")
            runlog = os.path.join(tempfile.gettempdir(), f"cm-runlog-{stamp}")
            try:
                out = agent(ws, case, arm, args.model, runlog, transcript)
                record_trial(case, arm, args.model, ws, patch_file, transcript, runlog, out, args.results)
            finally:
                shutil.rmtree(ws, ignore_errors=True)


def record_trial(case, arm, model, ws, patch_file, transcript, runlog, out, results):
    edited = save_patch(ws, patch_file)
    source_edits = [p for p in edited if not is_test_path(case, p)]
    wanted = subprocess.run(["git", "show", f"{case['commit']}:{case['seed']}"], cwd=repo_dir(case),
                            capture_output=True, check=True).stdout
    seed_file = os.path.join(os.path.realpath(ws), case["seed"])
    seed_ok = False
    if os.path.realpath(seed_file) == seed_file and os.path.isfile(seed_file):
        with open(seed_file, "rb") as f:
            seed_ok = f.read() == wanted
    verdict = replay(case, patch_file)
    if "replay_error" in verdict:
        verdict.update(resolved=False, tests_ran=False, target_passed=0,
                       regressions=None, vanished=None, broken_modules=None)
    test_runs = 0
    if os.path.exists(runlog):
        with open(runlog) as f:
            test_runs = sum(1 for _ in f)
        os.remove(runlog)
    row = {
        "repo": case.get("repo", "django"), "commit": case["commit"], "arm": arm, "model": model,
        "target_total": len(case["target"]), **verdict, "seed_applied": seed_ok,
        "edited": source_edits, "test_files_edited": [p for p in edited if is_test_path(case, p)],
        "others": case["others"], "others_hit": sorted(set(source_edits) & set(case["others"])),
        "extra_files": sorted(set(source_edits) - set(case["others"]) - {case["seed"]}),
        "test_runs": test_runs, **out, "patch_file": patch_file, "transcript": transcript,
    }
    with open(results, "a") as f:
        f.write(json.dumps(row) + "\n")
    print(row["repo"], case["commit"][:8], arm, "resolved" if row["resolved"] else "not resolved",
          f"{row['target_passed']}/{row['target_total']} target",
          f"others {len(row['others_hit'])}/{len(case['others'])}", f"turns {row.get('turns')}",
          f"test runs {test_runs}", f"${row.get('cost_usd')}", row.get("error") or "", flush=True)


def rescore(args):
    """Judge saved patches again with the current scoring. A row whose patch is missing or does not
    apply exactly is written with resolved = null and is never counted."""
    cases = {c["commit"]: c for c in json.load(open(args.cases))}
    with open(args.out, "w") as out:
        for row in map(json.loads, open(args.results)):
            case = cases.get(row["commit"])
            verdict = replay(case, row["patch_file"]) if case and row.get("patch_file") else \
                {"replay_error": "no saved patch or case"}
            if "replay_error" in verdict:
                verdict.update(resolved=None, tests_ran=False)
            row.pop("replay_error", None)
            row.update(verdict, target_total=len(case["target"]) if case else None)
            out.write(json.dumps(row) + "\n")
            print(row["commit"][:8], row["arm"], "REPLAY FAILED: " + row["replay_error"] if row.get("replay_error")
                  else "resolved" if row["resolved"] else "not resolved", flush=True)


def report(args):
    """Pools the given result files. Every file is one repetition; a case counts once per file."""
    rows = []
    for rep, path in enumerate(args.results):
        for line in open(path):
            row = json.loads(line)
            row["rep"] = rep
            rows.append(row)

    def summary(label, rs):
        pairs = {}
        for r in rs:
            if not r.get("error") and not r.get("replay_error"):
                pairs.setdefault((r["rep"], r["commit"]), {})[r["arm"]] = r
        paired = [v for v in pairs.values() if len(v) == 2]
        if not paired:
            return
        print(f"{label}: {len(paired)} paired runs over {len({c for _, c in pairs})} cases")
        for arm in ("off", "on"):
            got = [v[arm] for v in paired]
            n = len(got)

            def total(key):
                return sum(r.get(key) or 0 for r in got)

            tokens = total("input_tokens") + total("output_tokens") + total("cache_read") + total("cache_write")
            print(f"  hook {arm:<3} resolved {sum(r['resolved'] for r in got)}/{n}"
                  f" | target-test rate {sum(r['target_passed'] / r['target_total'] for r in got) / n:.3f}"
                  f" | runs with regressions {sum(bool(r['regressions']) for r in got)}"
                  f" | tests did not report {sum(not r['tests_ran'] for r in got)}"
                  f" | other fix files edited {sum(len(r['others_hit']) for r in got)}/{sum(len(r['others']) for r in got)}"
                  f" | per run: turns {total('turns') / n:.1f}, test runs {total('test_runs') / n:.1f},"
                  f" tokens {tokens / n:,.0f}, cost ${total('cost_usd') / n:.3f}, {total('wall_secs') / n:.0f}s"
                  f" | flagged tool calls {sum(len(r.get('flagged') or []) for r in got)},"
                  f" hook messages {total('hook_messages')}")
        per_case = {}
        for v in paired:
            c = per_case.setdefault(v["off"]["commit"], [0, 0])
            c[0] += v["off"]["resolved"]
            c[1] += v["on"]["resolved"]
        print(f"  cases where hook on resolved more often: {sum(b > a for a, b in per_case.values())},"
              f" less often: {sum(b < a for a, b in per_case.values())}, same: {sum(a == b for a, b in per_case.values())}")

    for model in sorted({r["model"] for r in rows}):
        of_model = [r for r in rows if r["model"] == model]
        summary(f"model {model}, all repos", of_model)
        repos = sorted({r.get("repo", "django") for r in of_model})
        if len(repos) > 1:
            for repo in repos:
                summary(f"model {model}, {repo}", [r for r in of_model if r.get("repo", "django") == repo])
    errors = [r for r in rows if r.get("error")]
    if errors:
        print(f"{len(errors)} runs ended in an error and are left out:", sorted({str(r['error'])[:60] for r in errors}))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find")
    f.add_argument("repo", choices=sorted(REPOS))
    f.add_argument("out")
    f.add_argument("--want", type=int, default=20)
    a = sub.add_parser("reference")
    a.add_argument("cases")
    r = sub.add_parser("run")
    r.add_argument("cases")
    r.add_argument("results")
    r.add_argument("--model", required=True)
    r.add_argument("--arms", default="off,on")
    r.add_argument("--limit", type=int, default=1000)
    r.add_argument("--offset", type=int, default=0)
    r.add_argument("--repetition", type=int, default=1)
    s = sub.add_parser("rescore")
    s.add_argument("cases")
    s.add_argument("results")
    s.add_argument("out")
    p = sub.add_parser("report")
    p.add_argument("results", nargs="+")
    b = sub.add_parser("prepare")
    b.add_argument("cases")
    k = sub.add_parser("check")
    k.add_argument("cases")
    k.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args()
    {"find": find, "run": run_arms, "report": report, "reference": add_reference, "rescore": rescore, "check": check,
     "prepare": lambda a: [print(base_repo(c), flush=True) for c in json.load(open(a.cases))]}[args.cmd](args)
