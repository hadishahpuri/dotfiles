#!/usr/bin/env python3
"""Claude Code PreToolUse(Bash) hook enforcing Hadi's test-run rules (2026-10-01).

Rule 1 - never a full suite. A test command must name its targets, and those
         targets together may hold at most MAX_TEST_FILES test files.
Rule 4 - one test run at a time across every session and subagent. While any
         other test process is alive this hook waits for it to finish (up to
         MAX_WAIT_S) and only then lets the command through.

Rules 2 (test once, at the end) and 3 (at most 3 agents at once) are judgement
calls; they live in ~/.claude/CLAUDE.md, not here.

Fails open: a command it cannot parse is allowed, and errors go to errors.log.
"""
import json
import os
import random
import re
import shlex
import subprocess
import sys
import time

MAX_TEST_FILES = 20
MAX_WAIT_S = int(os.environ.get("TEST_GUARD_MAX_WAIT_S", 20 * 60))
POLL_S = float(os.environ.get("TEST_GUARD_POLL_S", 10))
# Covers the gap between this hook approving a run and its process appearing.
RESERVATION_TTL_S = 30
STATE_DIR = os.path.expanduser("~/.claude/state/test-guard")
RESERVATION = os.path.join(STATE_DIR, "reservation.json")

# Quick reject: most Bash calls never mention a test runner.
MAYBE_TEST = re.compile(r"test|vitest|jest|playwright")

# Processes that are a test run in progress.
TEST_PROC = re.compile(
    r"(?:^|[\s/])(?:pytest|py\.test)(?:\s|$)"
    r"|\s-m\s+pytest(?:\s|$)"
    r"|(?:^|[\s/])bctest(?:\s|$)"
    r"|manage\.py\s+test(?:\s|$)"
    r"|(?:^|[\s/])vitest(?:\.mjs)?(?:\s|$)"
    r"|(?:^|[\s/])jest(?:\.js)?(?:\s|$)"
    r"|(?:^|[\s/])playwright(?:\.js)?\s+test(?:\s|$)"
)
# ...unless they only search for one, or belong to an editor's test explorer.
IGNORE_PROC = re.compile(
    r"\b(?:grep|egrep|pgrep|pkill|rg)\b|test-guard|<defunct>"
    r"|Visual Studio Code|\.vscode|Cursor\.app"
)

# A command that only lists or inspects tests is not a run.
NON_RUN_FLAGS = {
    "--collect-only", "--co", "--version", "-h", "--help", "--fixtures",
    "--markers", "--list", "--listTests", "--showConfig",
}

PY_TEST_FILE = re.compile(r"^(?:test_.*|.*_test|tests)\.py$")
JS_TEST_FILE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")
SKIP_DIRS = {"node_modules", "venv", "__pycache__", "dist", "build", "coverage"}

PYTEST_VALUE_OPTS = {
    "-n", "-k", "-m", "-p", "-c", "-o", "-W", "-r", "--maxfail", "--tb",
    "--durations", "--dist", "--rootdir", "--junitxml", "--junit-xml",
    "--basetemp", "--log-level", "--log-cli-level", "--log-file", "--cov",
    "--cov-report", "--deselect", "--ignore", "--ignore-glob", "--ds", "--dc",
    "--confcutdir", "--timeout", "--reruns", "--import-mode", "--capture",
    "--numprocesses", "--maxprocesses", "--color",
}
DJANGO_VALUE_OPTS = {
    "--settings", "--pythonpath", "-v", "--verbosity", "--parallel", "-k",
    "--tag", "--exclude-tag", "-p", "--pattern", "-t", "--top-level-directory",
    "--testrunner",
}
JS_VALUE_OPTS = {
    "--project", "-t", "--testNamePattern", "--reporter", "-c", "--config",
    "-r", "--root", "--pool", "--shard", "--environment", "--maxWorkers",
    "--minWorkers", "-w", "--outputFile", "--selectProjects", "--testTimeout",
    "--retry", "--workers", "-j", "--grep", "-g", "--grep-invert", "--timeout",
    "--repeat-each", "--max-failures",
}
# Options whose value is itself a path filter, i.e. a target.
JS_PATH_OPTS = {"--testPathPattern", "--testPathPatterns", "--dir"}
VITEST_SUBCOMMANDS = {"run", "watch", "dev", "related"}

ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
PYTHON = re.compile(r"^python[0-9.]*$")
SEPARATOR_CHARS = set(";&|()\n")
HEREDOC = re.compile(
    r"<<-?[ \t]*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1([^\n]*)\n.*?\n[ \t]*\2[ \t]*(?=\n|$)",
    re.S,
)


def log(name, line):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, name), "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), line))
    except OSError:
        pass


# ---------------------------------------------------------------- parsing

def segments(command):
    """Split a shell command into simple commands, minus redirections."""
    command = HEREDOC.sub(lambda m: m.group(3), command)
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    current, skip_next = [], False
    for tok in lex:
        if skip_next:
            skip_next = False
            continue
        if tok and set(tok) <= SEPARATOR_CHARS:
            if current:
                yield current
            current = []
        elif tok and set(tok) <= set("<>&|") and ("<" in tok or ">" in tok):
            skip_next = True  # the redirection's file / fd
        else:
            current.append(tok)
    if current:
        yield current


def skip_opts(words, i, value_opts):
    while i < len(words) and words[i].startswith("-"):
        if words[i] in value_opts:
            i += 1
        i += 1
    return i


PKG_VALUE_OPTS = {"-C", "--dir", "--prefix", "--filter", "-F", "--workspace", "--cwd"}


def unwrap(words):
    """Drop env assignments and wrappers like `timeout 600`, `uv run`, `npx`."""
    i, n = 0, len(words)
    while i < n:
        w, b = words[i], os.path.basename(words[i])
        if ASSIGN.match(w):
            i += 1
        elif b == "env":
            i = skip_opts(words, i + 1, {"-u", "-C", "-S"})
            while i < n and ASSIGN.match(words[i]):
                i += 1
        elif b in ("time", "nice", "nohup", "caffeinate", "command", "exec", "builtin", "noglob", "sudo"):
            i = skip_opts(words, i + 1, {"-n"})
        elif b in ("timeout", "gtimeout"):
            i = skip_opts(words, i + 1, {"-s", "-k", "--signal", "--kill-after"}) + 1
        elif b in ("uv", "poetry", "pipenv", "pdm", "hatch", "rye") and words[i + 1:i + 2] == ["run"]:
            i = skip_opts(words, i + 2, {"--with", "--directory", "--project", "--python",
                                         "-p", "--env-file", "--group", "--extra"})
        elif b in ("npx", "pnpx", "bunx"):
            i = skip_opts(words, i + 1, {"-p", "--package", "-c", "--call"})
        elif b in ("pnpm", "npm", "yarn", "bun"):
            j = skip_opts(words, i + 1, PKG_VALUE_OPTS)
            if j < n and words[j] in ("exec", "dlx", "x"):
                i = skip_opts(words, j + 1, {"-p", "--package"})
            else:
                break
        else:
            break
    return words[i:]


def classify(words, cwd):
    """Return (kind, args, base_dir) for a test command, else None."""
    if not words:
        return None
    b, rest = os.path.basename(words[0]), words[1:]
    if b in ("pytest", "py.test"):
        return ("pytest", rest, cwd)
    if PYTHON.match(b):
        j = skip_opts(rest, 0, {"-X", "-W"}) if rest[:1] not in (["-m"], ["-c"]) else 0
        if rest[j:j + 2] == ["-m", "pytest"]:
            return ("pytest", rest[j + 2:], cwd)
        if j < len(rest) and os.path.basename(rest[j]) == "manage.py" and rest[j + 1:j + 2] == ["test"]:
            return ("django", rest[j + 2:], cwd)
        return None
    if b == "manage.py" and rest[:1] == ["test"]:
        return ("django", rest[1:], cwd)
    if b == "bctest":
        repo = cwd
        if "/" in words[0]:  # devtools/bctest cds to its repo root before running
            repo = os.path.dirname(os.path.dirname(os.path.join(cwd, words[0])))
        return ("bctest", rest, os.path.normpath(repo))
    if b in ("vitest", "jest"):
        return (b, rest, cwd)
    if b == "playwright":
        return ("playwright", rest[1:], cwd) if rest[:1] == ["test"] else None
    if b in ("pnpm", "npm", "yarn", "bun"):
        j = skip_opts(rest, 0, PKG_VALUE_OPTS)
        sub, after = (rest[j], rest[j + 1:]) if j < len(rest) else ("", [])
        if sub in ("test", "t", "tst"):
            return ("script", after, cwd)
        if sub in ("run", "run-script"):
            k = skip_opts(after, 0, set())
            if k < len(after) and after[k].startswith("test"):
                return ("script", after[k + 1:], cwd)
            return None
        if sub in ("vitest", "jest"):
            return (sub, after, cwd)
        if sub == "playwright" and after[:1] == ["test"]:
            return ("playwright", after[1:], cwd)
        if b != "npm" and sub.startswith("test"):  # `pnpm test:unit` runs the script
            return ("script", after, cwd)
        return None
    if b in ("make", "gmake"):
        return ("make", rest, cwd)
    return None


def positionals(args, value_opts, path_opts=()):
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a == "--":
            out.extend(args[i + 1:])
            break
        if a.startswith("-") and a != "-":
            name, eq, val = a.partition("=")
            if name in path_opts:
                if eq:
                    out.append(val)
                elif i + 1 < len(args):
                    out.append(args[i + 1])
                    i += 1
            elif name in value_opts and not eq:
                i += 1
            i += 1
            continue
        out.append(a)
        i += 1
    return [p for p in out if not p.isdigit()]


# ---------------------------------------------------------------- rule 1

def count_test_files(target, base, pattern):
    """Test files under a target path; None when the target is not a path."""
    path = os.path.normpath(os.path.join(base, os.path.expanduser(target.split("::", 1)[0])))
    if os.path.isfile(path):
        return 1
    if not os.path.isdir(path):
        return None
    n = 0
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        n += sum(1 for f in files if pattern.search(f))
        if n > MAX_TEST_FILES:
            break
    return n


def judge_targets(targets, base, pattern):
    if not targets:
        return ("block", "it names no test files or directories, so it runs the whole suite")
    total = 0
    for t in targets:
        n = count_test_files(t, base, pattern)
        if n is None and pattern is PY_TEST_FILE and "/" not in t and "." in t:
            # a Django dotted label: app.tests.test_x
            label = t.replace(".", "/")
            n = count_test_files(label + ".py", base, pattern) or count_test_files(label, base, pattern)
        total += n or 0
        if total > MAX_TEST_FILES:
            return ("block", "its targets hold more than %d test files (%s)" % (MAX_TEST_FILES, " ".join(targets)))
    return ("run", None)


def judge(kind, args, base):
    """Return ('block', reason), ('run', None) or ('skip', None)."""
    if any(a.split("=", 1)[0] in NON_RUN_FLAGS for a in args):
        return ("skip", None)
    if kind == "bctest":
        sub = args[0] if args else ""
        if sub == "scope":
            return ("skip", None)
        if sub == "":
            return ("block", "bare `bctest` runs every app the working tree touches and escalates "
                             "to the full suite when shared files change")
        if sub == "all":
            return ("block", "`bctest all` is the full suite")
        if sub == "fast":
            args = args[1:]
        return judge_targets(positionals(args, PYTEST_VALUE_OPTS), base, PY_TEST_FILE)
    if kind == "pytest":
        return judge_targets(positionals(args, PYTEST_VALUE_OPTS), base, PY_TEST_FILE)
    if kind == "django":
        return judge_targets(positionals(args, DJANGO_VALUE_OPTS), base, PY_TEST_FILE)
    if kind in ("vitest", "jest", "script"):
        pos = positionals(args, JS_VALUE_OPTS, JS_PATH_OPTS)
        if pos[:1] == ["list"]:
            return ("skip", None)
        return judge_targets([p for p in pos if p not in VITEST_SUBCOMMANDS], base, JS_TEST_FILE)
    if kind == "playwright":
        return judge_targets(positionals(args, JS_VALUE_OPTS), base, JS_TEST_FILE)
    if kind == "make":
        targets = [w for w in args if not w.startswith("-") and "=" not in w]
        mvars = dict(w.split("=", 1) for w in args if "=" in w and not w.startswith("-"))
        for t in targets:
            if t in ("test", "test-all"):
                return ("block", "`make %s` runs the full suite" % t)
            if t in ("test-ci", "test-one", "test-fast"):
                raw = mvars.get("ARGS") or mvars.get("T") or ""
                return judge_targets(positionals(shlex.split(raw), PYTEST_VALUE_OPTS), base, PY_TEST_FILE)
    return ("skip", None)


def analyse(command, cwd, depth=0):
    """Yield (verdict, reason) for each test command inside a shell command."""
    for words in segments(command):
        if words[0] == "cd" and len(words) > 1 and words[1] != "-":
            cwd = os.path.normpath(os.path.join(cwd, os.path.expanduser(words[1])))
            continue
        words = unwrap(words)
        if not words:
            continue
        b = os.path.basename(words[0])
        if b in ("bash", "sh", "zsh", "fish") and depth < 3:
            flag = next((i for i, w in enumerate(words) if re.match(r"^-[a-z]*c$", w)), None)
            if flag is not None and flag + 1 < len(words):
                for found in analyse(words[flag + 1], cwd, depth + 1):
                    yield found
            continue
        hit = classify(words, cwd)
        if hit:
            yield judge(*hit)


# ---------------------------------------------------------------- rule 4

def running_tests():
    out = subprocess.run(["ps", "-axo", "pid=,etime=,command="],
                         capture_output=True, text=True, timeout=10).stdout
    me = os.getpid()
    hits = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or not parts[0].isdigit() or int(parts[0]) == me:
            continue
        if TEST_PROC.search(parts[2]) and not IGNORE_PROC.search(parts[2]):
            hits.append("pid %s (running %s): %s" % (parts[0], parts[1], parts[2][:160]))
    return hits


def try_reserve(info):
    """Atomically claim the next test slot; False if another hook just did."""
    os.makedirs(STATE_DIR, exist_ok=True)
    for _ in range(2):
        try:
            fd = os.open(RESERVATION, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                if time.time() - os.stat(RESERVATION).st_mtime < RESERVATION_TTL_S:
                    return False
                os.unlink(RESERVATION)
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(fd, "w") as f:
            json.dump(info, f)
        return True
    return False


def deny(reason):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    sys.exit(0)


def main():
    payload = json.load(sys.stdin)
    if payload.get("tool_name") != "Bash":
        return
    command = (payload.get("tool_input") or {}).get("command") or ""
    if not MAYBE_TEST.search(command):
        return
    cwd = payload.get("cwd") or os.getcwd()
    try:
        verdicts = list(analyse(command, cwd))
    except ValueError:  # unbalanced quotes etc. - fail open
        return
    blocks = [r for v, r in verdicts if v == "block"]
    if blocks:
        log("decisions.log", "BLOCK %s :: %s" % (blocks[0], command[:200]))
        deny("test-guard (rule 1 - no full or oversized suites): blocked because %s. "
             "Run only the tests for the code you changed: name the specific test files "
             "(at most %d), e.g. `devtools/bctest payment/tests/test_x.py` or "
             "`pnpm vitest run src/path/to/x.test.ts`. The full suite runs in CI."
             % (blocks[0], MAX_TEST_FILES))
    if not any(v == "run" for v, _ in verdicts):
        return

    info = {"session": payload.get("session_id"), "cwd": cwd,
            "command": command[:300], "at": time.time()}
    start = time.time()
    while True:
        busy = running_tests()
        if not busy and try_reserve(info):
            break
        if time.time() - start > MAX_WAIT_S:
            log("decisions.log", "TIMEOUT waiting on %s :: %s" % (busy[:1], command[:200]))
            deny("test-guard (rule 4 - one test run at a time): another test run is still active "
                 "after %d minutes of waiting: %s. Do not kill it and do not retry in a loop; "
                 "tell the user your tests are still pending."
                 % (MAX_WAIT_S // 60, "; ".join(busy) or "a run that was just approved"))
        time.sleep(POLL_S + random.uniform(0, POLL_S / 3))
    waited = time.time() - start
    if waited > 1:
        log("decisions.log", "WAITED %ds :: %s" % (waited, command[:200]))
        print(json.dumps({"systemMessage": "test-guard: waited %dm%02ds for another test run to finish"
                                           % (waited // 60, waited % 60)}))


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:  # never break Bash because of a guard bug
        log("errors.log", repr(exc))
