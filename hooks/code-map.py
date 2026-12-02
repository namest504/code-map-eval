#!/usr/bin/env python3
"""code-map: what else an edit may affect, as a short ranked list for coding agents.

Given the uncommitted change in a file, other files are ranked by three signals:
  words     rare names and string keys on the changed lines, searched in every text file
            (code, config, SQL, docs); the touched or removed functions count here too
  history   files that changed in the same commits before (git history reachable from HEAD)
  names     its test file, and files whose name contains this file's name
Each signal ranks its own files and the ranks are fused, so there are no weights to tune.
Output is dense: a directory once, then file names with a one-word reason.
There is no index and no build step: everything comes from one search and `git log` on demand.
The list is a candidate set for the agent to check, not proof.

Hook commands (JSON on stdin; print nothing when there is nothing worth saying):
  prompt [--claude]      where the symbols and files named in a prompt live      {"prompt", "cwd"}
  post-edit [--claude]   files an edit may affect, only those not yet shown this session; one message of
                         at most BRIEF_CHARS characters however many files the edit touched
                         {"cwd", "paths", "session"} or Claude's {"cwd", "tool_input", "session_id"}
CLI (inside the repo):
  impact [FILE...]       longer ranked list for the uncommitted change in FILEs (default: every changed
                         file), at most FULL_CHARS characters; --brief prints what the hook would send
  related NAME           definitions and usage sites of a symbol

--claude wraps hook output as Claude Code hookSpecificOutput JSON.
"""
import bisect
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

CODE_EXT = ("java kt kts scala groovy py ts tsx js jsx mjs cjs go rs rb php cs "
            "c h cc cpp hpp m mm swift dart lua vue svelte").split()
SKIP = ("*.lock", "*lock.json", "*.min.*", "*.map", "*.svg", "*.snap")  # generated or huge text files
CODE_SPEC = [f"*.{e}" for e in CODE_EXT]
ALL_SPEC = [".", *(f":(exclude){g}" for g in SKIP)]
# How hints name this script: a path under the home directory is shortened to ~/…
_PATH, _HOME = os.path.abspath(__file__), os.path.expanduser("~") + os.sep
SELF = "python3 " + ("~/" + _PATH[len(_HOME):] if _PATH.startswith(_HOME) and shlex.quote(_PATH) == _PATH
                     else shlex.quote(_PATH))

BRIEF_CHARS = 600      # what a hook pushes into the conversation
FULL_CHARS = 3000      # what `impact FILE` prints on request
PROMPT_CHARS = 900
MAX_TERMS = 80         # names and keys searched per change
RRF_K = 10             # rank fusion: a file scores the sum over signals of 1 / (RRF_K + its rank there)
MIN_WORD_SCORE = 0.3   # shared words alone count only from here (one word found in about five files)
MIN_SHARED_COMMITS = 2  # fewer shared commits than this is not history worth showing
SIGNALS = ("words", "history", "names")
GIT_TIMEOUT = 5        # seconds per git call
# What a searched word is, strongest first. The strongest kind a file matches becomes its label.
KINDS = ("removed", "uses", "defines", "key", "shares", "module")
LABEL = {"removed": "stale", "uses": "uses", "defines": "defines", "key": "key", "shares": "word",
         "module": "name"}

# Words that look like names in code but carry no relationship.
NOT_NAMES = set("""if else elif for foreach while do switch case when match return new throw throws
try catch except finally raise await yield async in of not and or is with lambda assert
typeof instanceof sizeof delete super this self print println printf echo require
synchronized import from export package def class function fun func fn let const var val
true false null nil none undefined""".split())

ID_RE = re.compile(r"(?<![A-Za-z0-9_$])([A-Za-z_$][A-Za-z0-9_$]*)(?![A-Za-z0-9_$])")
FILE_RE = re.compile(r"(?<![\w./-])([\w./-]*\w\.(?:" + "|".join(CODE_EXT) + r"))(?![\w])")
STRING_RE = re.compile(r"\"([^\"\n]{4,80})\"|'([^'\n]{4,80})'")
KEY_RE = re.compile(r"[A-Za-z][\w]*(?:[.\-/:][\w]+)+")  # retry.max, user-id, app/events:created

MODS = (r"(?:(?:public|protected|private|internal|static|final|abstract|synchronized|native"
        r"|default|override|open|suspend|async|export|inline|virtual|readonly|get|set)\s+)")
ANNOT = r"(?:@\w+(?:\([^)]*\))?\s+)*"
TYPE = r"[\w$.\[\]<>?,]+"

# Generic definitions, used to find what encloses a line. Group 1 is the name.
# Index 0 is a type definition; the rest are functions.
GENERIC_DEF = [
    re.compile(r"\b(?:class|interface|enum|record|struct|trait|object|protocol|impl)\s+([A-Za-z_$][\w$]*)"),
    re.compile(r"\b(?:def|fun|func|fn|function)\s+(?:\([^)]*\)\s*)?(?:[\w$]+\.)?([A-Za-z_$][\w$]*)\s*[(<]"),
    re.compile(rf"^\s*{ANNOT}{MODS}+(?:<[^>]*>\s*)?{TYPE}\s+([A-Za-z_$][\w$]*)\s*\("),
    # Bodiless declarations: interface and abstract methods, C prototypes.
    re.compile(rf"^\s*{ANNOT}(?:(?:public|protected|private|abstract|default|static|synchronized)\s+)*"
               rf"(?!(?:return|new|throw|else|await|yield|delete|typeof|case|assert|print|echo)\b)"
               rf"{TYPE}\s+([A-Za-z_$][\w$]*)\s*\([^;=]*\)\s*(?:throws\s+[\w$., ]+)?;\s*$"),
    re.compile(rf"^\s*{ANNOT}{TYPE}\s+([A-Za-z_$][\w$]*)\s*\([^;]*\)\s*(?:throws\s+[\w$., ]+)?\{{\s*$"),
    re.compile(rf"^\s*{MODS}*([A-Za-z_$][\w$]*)\s*\([^()]*\)\s*(?::\s*[^{{=]+)?\{{\s*$"),
    re.compile(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?"
               r"(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[\w$]+\s*=>)"),
]


def is_comment(line):
    s = line.lstrip()
    return s.startswith(("//", "/*", "*", "#")) and not s.startswith(("#include", "#import", "#define"))


def is_test(path):
    return bool(re.search(r"(^|/)(tests?|__tests__|spec)(/|$)|Tests?\.|_test\.|\.test\.|\.spec\.|(^|/)test_", path))


def git(root, *args, stdin=None):
    try:
        r = subprocess.run(["git", "-c", "core.quotePath=false", "-C", root, *args], input=stdin,
                           capture_output=True, text=True, errors="replace", timeout=GIT_TIMEOUT)
        return r.stdout if r.returncode in (0, 1) else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


RG = shutil.which("rg") or next((p for p in ("/opt/homebrew/bin/rg", "/usr/local/bin/rg") if os.path.exists(p)), None)
CODE_GLOBS = [a for g in CODE_SPEC for a in ("-g", g)]
SKIP_GLOBS = [a for g in (*SKIP, ".git/") for a in ("-g", "!" + g)]


def search(root, terms, code_only, only_matching, per_file=None):
    """Lines `path:line:text` for whole-word, fixed-string matches. Uses ripgrep when it is installed
    (about ten times faster on many terms) and `git grep` otherwise; both skip ignored files."""
    patterns = [a for t in terms for a in ("-e", t)]
    if RG:
        cmd = [RG, "-n", "-w", "-F", "--no-heading", "--color", "never", "--hidden", *patterns,
               *(CODE_GLOBS + ["-g", "!.git/"] if code_only else SKIP_GLOBS)]
        cmd += ["-o"] if only_matching else ["--max-columns", "400"]
        cmd += ["-m", str(per_file)] if per_file else []
        try:
            r = subprocess.run([*cmd, "./"], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                               errors="replace", timeout=GIT_TIMEOUT)
            return [l[2:] if l.startswith("./") else l for l in r.stdout.splitlines()] if r.returncode in (0, 1) else []
        except (OSError, subprocess.TimeoutExpired):
            return []
    args = ["grep", "-I", "-n", "-w", "-F", "--untracked", *patterns]
    args += ["-o"] if only_matching else []
    args += ["-m", str(per_file)] if per_file else []
    return git(root, *args, "--", *(CODE_SPEC if code_only else ALL_SPEC)).splitlines()


def grep_term(root, term, per_file=3):
    """{path: [(line number, text)]} of whole-word matches of `term` in code files."""
    hits = {}
    for line in search(root, [term], code_only=True, only_matching=False, per_file=per_file):
        m = re.match(r"^(.+?):(\d+):(.*)$", line)
        if m and len(m[3]) <= 400:
            hits.setdefault(m[1], []).append((int(m[2]), m[3]))
    return hits


def grep_many(root, terms):
    """{term: {path: [(first line number, "")]}} for whole-word matches of several terms in one pass
    over every text file, code or not."""
    hits = {t: {} for t in terms}
    for line in search(root, terms, code_only=False, only_matching=True) if terms else ():
        m = re.match(r"^(.+?):(\d+):(.*)$", line)
        if m and m[3] in hits:
            hits[m[3]].setdefault(m[1], [(int(m[2]), "")])
    return hits


class FileInfo:
    """Lines of one file plus the definitions found in it and where each one ends."""

    def __init__(self, lines):
        self.lines = lines
        self.defs = []  # [line index, name, kind, indent, end index]
        stack = []
        for i, line in enumerate(lines):
            if len(line) > 400 or not line.strip() or is_comment(line):
                continue
            for k, pat in enumerate(GENERIC_DEF):
                m = pat.search(line)
                if m and m[1] not in NOT_NAMES:
                    indent = len(line) - len(line.lstrip())
                    while stack and self.defs[stack[-1]][3] >= indent:
                        self.defs[stack.pop()][4] = i
                    self.defs.append([i, m[1], "type" if k == 0 else "func", indent, len(lines)])
                    stack.append(len(self.defs) - 1)
                    break
        self.starts = [d[0] for d in self.defs]

    def enclosing(self, i):
        """Qualified name of the innermost definition whose body contains line index i."""
        names = []
        for k in range(bisect.bisect_right(self.starts, i) - 1, -1, -1):
            start, name, kind, _, end = self.defs[k]
            if start <= i < end and (not names or start < i):
                names.append(name)
                if kind == "type" or len(names) == 2:
                    break
        return ".".join(reversed(names)) or None


def read_info(root, path):
    try:
        with open(os.path.join(root, path), encoding="utf-8", errors="replace") as f:
            return FileInfo(f.read(2_000_000).splitlines())
    except OSError:
        return None


def file_defs(info):
    """(key, name, qualified name, kind, first line, end line), 1-based lines."""
    return [(s, n, info.enclosing(s) or n, k, s + 1, e) for s, n, k, _, e in info.defs] if info else []


def touched_defs(defs, ranges):
    """Innermost definitions overlapping each 1-based inclusive line range."""
    picked = {}
    for a, b in ranges:
        over = [d for d in defs if d[4] <= b and a <= d[5]]
        for d in over:
            if not any(e[0] != d[0] and d[4] <= e[4] and e[5] <= d[5] for e in over):
                picked[d[0]] = d
    return sorted(picked.values(), key=lambda d: d[4])


def def_patterns(sym):
    s = re.escape(sym)
    return [
        re.compile(rf"\b(?:class|interface|enum|record|struct|trait|object|type|typealias|def|fun|func|fn"
                   rf"|function|protocol|module|impl|union)\s+{s}\b"),
        re.compile(rf"\bfunc\s*\([^)]*\)\s*{s}\s*\("),
        re.compile(rf"\b(?:const|let|var|val)\s+{s}\s*[:=]"),
        re.compile(rf"^\s*{s}\s*[:=]\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[\w$]+\s*=>)"),
        re.compile(rf"^{s}\s*="),
        re.compile(rf"^\s*{ANNOT}{MODS}*(?:<[^>]*>\s*)?(?!(?:{'|'.join(NOT_NAMES)})\s){TYPE}\s+{s}\s*\("),
        re.compile(rf"^\s*{MODS}*{s}\s*\([^()]*\)\s*(?::\s*[^{{=]+)?\{{\s*$"),
    ]


def is_codeish(tok):
    if len(tok) < 4 or tok.lower() in NOT_NAMES:
        return False
    return "_" in tok.strip("_") or bool(re.search(r"[a-z][A-Z]", tok))


# ---------------------------------------------------------------------------
# What a change is about.

def diff_vs_head(root, rel):
    """(old ranges, new ranges, removed lines, added lines) of the working-tree file against HEAD."""
    out = git(root, "diff", "-U0", "--no-color", "--no-ext-diff", "HEAD", "--", rel)
    old, new, removed, added = [], [], [], []
    for line in out.splitlines():
        m = re.match(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
        if m:
            a, b = int(m[1]), int(m[2]) if m[2] is not None else 1
            c, d = int(m[3]), int(m[4]) if m[4] is not None else 1
            if b:
                old.append((a, a + b - 1))
            if d:
                new.append((c, c + d - 1))
        elif line.startswith("-") and not line.startswith("---"):
            removed.append(line[1:])
        elif line.startswith("+") and not line.startswith("+++"):
            added.append(line[1:])
    return old, new, removed, added


def change_terms(root, rel):
    """[(term, kind)] to search for, plus the names of touched and removed definitions."""
    old_ranges, new_ranges, removed, added = diff_vs_head(root, rel)
    if not removed and not added:
        return [], [], []
    terms = {}

    def add(term, kind):
        if term not in terms or KINDS.index(kind) < KINDS.index(terms[term]):
            terms[term] = kind

    touched, gone = [], []
    is_code = rel.rsplit(".", 1)[-1] in CODE_EXT
    if is_code:
        cur = file_defs(read_info(root, rel))
        cur_names = {d[1] for d in cur}
        head = git(root, "show", f"HEAD:{rel}")
        before = file_defs(FileInfo(head.splitlines())) if head else []
        for d in touched_defs(before, old_ranges):
            (touched if d[1] in cur_names else gone).append(d[1])
        touched += [d[1] for d in touched_defs(cur, new_ranges)]
        touched, gone = list(dict.fromkeys(touched)), list(dict.fromkeys(gone))
        for name in touched:
            add(name, "uses")
        for name in gone:
            add(name, "removed")
    text = "\n".join(removed) + "\n" + "\n".join(added)
    for m in STRING_RE.finditer(text):
        s = m[1] or m[2]
        if re.fullmatch(r"[\w.:/\-]+", s) and (is_codeish(s) or re.search(r"[.:/\-]", s)):
            add(s, "key")
    if not is_code:
        for tok in KEY_RE.findall(text):
            add(tok, "key")
    for tok in ID_RE.findall(text):
        if is_codeish(tok) and len(tok) >= 5:
            add(tok, "key" if not is_code else "shares")
    stem = os.path.basename(rel).split(".")[0]
    if len(stem) >= 4:
        add(stem, "module")
    ordered = sorted(terms.items(), key=lambda kv: (KINDS.index(kv[1]), -len(kv[0])))
    return ordered[:MAX_TERMS], touched, gone


def cochange(root, rel, max_commits=120, max_files=30, window=20000):
    """{path: (commits shared with rel, commits considered)} from the last `window` commits before HEAD,
    for files that changed together with rel at least MIN_SHARED_COMMITS times."""
    base = git(root, "rev-parse", "-q", "--verify", f"HEAD~{window}^{{commit}}").strip()
    hashes = git(root, "log", f"-n{max_commits}", "--no-merges", "--format=%H",
                 f"{base}..HEAD" if base else "HEAD", "--", rel).split()
    if not hashes:
        return {}
    out = git(root, "diff-tree", "-r", "--name-only", "--root", "--stdin", stdin="\n".join(hashes) + "\n")
    commits, files = [], None
    for line in out.splitlines():
        if re.fullmatch(r"[0-9a-f]{40}", line):
            files = []
            commits.append(files)
        elif files is not None and line:
            files.append(line)
    small = [c for c in commits if 1 < len(c) <= max_files]
    counts = {}
    for c in small:
        for p in c:
            if p != rel:
                counts[p] = counts.get(p, 0) + 1
    return {p: (n, len(small)) for p, n in counts.items() if n >= MIN_SHARED_COMMITS}


def tests_for(rel, tracked):
    stem = os.path.basename(rel).split(".")[0]
    if len(stem) < 3 or is_test(rel):
        return []
    names = {f"{stem}Test", f"{stem}Tests", f"{stem}IT", f"test_{stem}", f"{stem}_test", f"{stem}Spec", f"{stem}_spec"}
    found = []
    for p in tracked:
        base = os.path.basename(p)
        if base.split(".")[0] in names or base.startswith((f"{stem}.test.", f"{stem}.spec.")):
            found.append(p)
    return found


def fuse(signals):
    """Reciprocal-rank fusion of {path: score} maps: each signal ranks its own files, and a file's
    total is the sum of 1 / (RRF_K + rank). Files with equal scores share the middle position of
    their group, so fifty files that tie do not all count as first. No per-signal weights to tune."""
    total = {}
    for scores in signals:
        ordered = sorted(scores.items(), key=lambda kv: -kv[1])
        start = 0
        while start < len(ordered):
            end = start
            while end < len(ordered) and ordered[end][1] == ordered[start][1]:
                end += 1
            position = (start + end + 1) / 2  # mean of the 1-based positions start+1 .. end
            for path, _ in ordered[start:end]:
                total[path] = total.get(path, 0.0) + 1 / (RRF_K + position)
            start = end
    return total


def rank(root, rel):
    """(ranked, notes, touched names, removed names). Ranked items are (score, path, label, line),
    best first. A file is listed only with real backing: shared history, a matching name, or shared
    words that are rare enough."""
    terms, touched, gone = change_terms(root, rel)
    if not terms:
        return [], [], touched, gone
    with ThreadPoolExecutor(max_workers=6) as pool:
        found = pool.submit(grep_many, root, [t for t, _ in terms])
        sites = {t: pool.submit(grep_term, root, t) for t, k in terms if k == "uses"}  # line text, to spot definitions
        co = pool.submit(cochange, root, rel)
        tracked = pool.submit(lambda: git(root, "ls-files", "-co", "--exclude-standard").splitlines())
        found, co, tracked = found.result(), co.result(), tracked.result()
        sites = {t: f.result() for t, f in sites.items()}
    words, kind_of, line_of, notes = {}, {}, {}, []
    for term, kind in terms:
        files = found.get(term, {})
        files.pop(rel, None)
        if not files:
            continue
        if kind in ("uses", "removed") and len(files) > 60:
            notes.append(f"`{term}` appears in {len(files)} other files; `{SELF} related {term}` lists them")
        rarity = 1 / (1 + math.log2(len(files)))
        pats = def_patterns(term) if kind == "uses" else ()
        for path, hits in files.items():
            k = kind
            if pats and any(p.search(t) for _, t in sites[term].get(path, ()) if not is_comment(t) for p in pats):
                k = "defines"
            words[path] = words.get(path, 0.0) + rarity
            if path not in kind_of or KINDS.index(k) < KINDS.index(kind_of[path]):
                kind_of[path], line_of[path] = k, hits[0][0]
    existing = set(tracked)
    history = {p: (n / total) * min(1.0, n / 3) for p, (n, total) in co.items() if p in existing}
    stem = os.path.basename(rel).split(".")[0]
    names = {p: 0.5 for p in tracked if len(stem) >= 4 and stem in os.path.basename(p) and p != rel}
    tests = set(tests_for(rel, tracked))
    names.update((p, 1.0) for p in tests)
    available = {"words": words, "history": history, "names": names}
    use = {name: available[name] for name in SIGNALS}
    ranked = []
    for path, score in fuse(use.values()).items():
        strong_words = "words" in use and words.get(path, 0.0) >= MIN_WORD_SCORE
        if strong_words:
            ranked.append((score, path, LABEL[kind_of[path]], line_of[path]))
        elif path in use.get("names", ()) or path in use.get("history", ()):
            label = "test" if path in tests and "names" in use else "history" if path in use.get("history", ()) else "name"
            ranked.append((score, path, label, None))
    ranked.sort(key=lambda c: (-c[0], c[1]))
    return ranked, notes, touched, gone


def rank_all(root, rels):
    """One candidate list for several edited files: a file keeps its best score, and the edited
    files themselves are left out."""
    best, notes, touched, gone = {}, [], [], []
    for rel in rels:
        ranked, more_notes, more_touched, more_gone = rank(root, rel)
        notes, touched, gone = notes + more_notes, touched + more_touched, gone + more_gone
        for c in ranked:
            if c[1] not in rels and (c[1] not in best or c[0] > best[c[1]][0]):
                best[c[1]] = c
    return sorted(best.values(), key=lambda c: (-c[0], c[1])), notes, touched, gone


def render(rels, ranked, budget, footer):
    """(text, listed paths). Each directory is written once, then its files with a one-word reason,
    in rank order. The text never exceeds `budget` characters; nothing is returned if not even the
    first file fits."""
    names = [os.path.basename(r) for r in rels]
    head = f"[code-map] {', '.join(names[:3])}{' ...' if len(names) > 3 else ''} edited; may also need a look (best guess first):"
    tail = f"+{{}} more: {SELF} impact"
    groups, listed = {}, []
    used = len(head) + (len(tail.format(len(ranked))) + 1 if footer else 0)
    for _, path, label, line in ranked:
        folder, name = os.path.split(path)
        entry = (" " if folder else "") + name + (f":{line}" if line else "") + " " + label
        cost = len(entry) + 1 + (len(folder) + 2 if folder and folder not in groups else 0)
        if used + cost > budget:
            break
        groups.setdefault(folder, []).append(entry)
        used += cost
        listed.append(path)
    if not listed:
        return "", []
    out = [head]
    for folder, entries in groups.items():
        out += ([folder + "/"] if folder else []) + entries
    if footer and len(ranked) > len(listed):
        out.append(tail.format(len(ranked) - len(listed)))
    return "\n".join(out), listed


def brief(root, rels, skip=()):
    """(text, listed paths) for a hook, at most BRIEF_CHARS characters however many files were edited.
    Files shown before in this session are left out, and the line naming the `impact` command is
    added only while nothing has been shown yet."""
    ranked = [c for c in rank_all(root, rels)[0] if c[1] not in skip]
    return render(rels, ranked, BRIEF_CHARS, footer=not skip)


def full(root, rels):
    """The longer list an agent asks for, at most FULL_CHARS characters including the notes."""
    ranked, notes, touched, gone = rank_all(root, rels)
    what = "; ".join(filter(None, [gone and "removed: " + ", ".join(dict.fromkeys(gone[:6])),
                                   touched and "touched: " + ", ".join(dict.fromkeys(touched[:6]))]))
    legend = ("Labels: stale = still uses a name this edit removed; uses/defines = the touched function; "
              "key/word = shares a rare string or identifier from the changed lines; name = file name match; "
              "history = changed in the same commits before; test = named as its test.")
    extra = "\n".join(filter(None, [what, legend, *notes[:3]]))
    text = render(rels, ranked, FULL_CHARS - len(extra) - 1, footer=False)[0]
    return text + "\n" + extra if text else ""


# ---------------------------------------------------------------------------
# Symbols and files named in a prompt.

def symbol_sites(root, name, per_file=3):
    """(definitions [(path, line, text)], uses {path: [line]}) of a symbol in code files."""
    pats = def_patterns(name)
    defs, uses = [], {}
    for path, lines in grep_term(root, name, per_file).items():
        for n, text in lines:
            if is_comment(text):
                continue
            if any(p.search(text) for p in pats):
                defs.append((path, n, text))
            else:
                uses.setdefault(path, []).append(n)
    defs.sort(key=lambda d: (is_test(d[0]), d[0]))
    return defs, uses


def prompt_candidates(prompt):
    prompt = re.sub(r"https?://\S+", " ", prompt)
    files, syms = [], {}

    def add(tok, pri):
        if tok not in syms or syms[tok] > pri:
            syms[tok] = pri

    for m in re.finditer(r"`([^`\n]+)`", prompt):
        files += FILE_RE.findall(m[1])
        for tok in ID_RE.findall(FILE_RE.sub(" ", m[1])):
            if len(tok) >= 3 and tok.lower() not in NOT_NAMES:
                add(tok, 0)
    files += FILE_RE.findall(prompt)
    for tok in ID_RE.findall(prompt):
        if is_codeish(tok):
            add(tok, 1)
        elif re.fullmatch(r"[A-Z][a-z0-9]{3,}", tok):
            add(tok, 2)  # plain capitalized word: shown only if a definition exists
    files = list(dict.fromkeys(files))
    stems = {f.rsplit("/", 1)[-1].split(".")[0] for f in files}
    ordered = sorted((p, n, t) for n, (t, p) in enumerate(syms.items()) if t not in stems)
    return files, [(t, p) for p, _, t in ordered][:8]


def prompt_map(prompt, cwd):
    root = git(cwd, "rev-parse", "--show-toplevel").strip()
    if not root:
        return ""
    names, syms = prompt_candidates(prompt)
    lines = []

    def near(path, anchor):  # the file name alone when it sits next to the anchor
        return os.path.basename(path) if os.path.dirname(path) == os.path.dirname(anchor) else path

    with ThreadPoolExecutor(max_workers=6) as pool:
        sites = list(pool.map(lambda s: symbol_sites(root, s[0]), syms))
    for (name, pri), (defs, uses) in zip(syms, sites):
        if len(lines) == 4 or (not defs and (pri > 0 or not uses)):
            continue
        anchor = defs[0][0] if defs else ""
        where = (f"defined {anchor}:{defs[0][1]}" + (f" (+{len(defs) - 1} more)" if len(defs) > 1 else "")
                 if defs else "no definition here")
        top = sorted(uses, key=lambda p: (is_test(p), -len(uses[p]), p))[:2]
        lines.append(f"`{name}`: {where}; used in {len(uses)} files"
                     + (", e.g. " + ", ".join(near(p, anchor) for p in top) if top else ""))
    if names:
        tracked = git(root, "ls-files", "-co", "--exclude-standard").splitlines()
        for name in names[:3]:
            name = name.lstrip("./")
            for path in [p for p in tracked if p == name or p.endswith("/" + name)][:1]:
                tests = tests_for(path, tracked)[:1]
                co = [p for p, _ in sorted(cochange(root, path).items(), key=lambda kv: -kv[1][0])
                      if p not in tests][:2]
                parts = [p for p in (co and "often changes with " + ", ".join(near(p, path) for p in co),
                                     tests and "test: " + tests[0]) if p]
                if parts:
                    lines.append(f"{path}: " + "; ".join(parts))
    text = "[code-map] From a text search of this repo (check before relying):"
    kept = 0
    for line in lines:
        if kept and len(text) + len(line) > PROMPT_CHARS:
            break
        text += "\n" + line
        kept += 1
    return text + f"\nMore: {SELF} related NAME" if kept else ""


def related(root, name):
    defs, uses = symbol_sites(root, name, per_file=20)
    out = [f"`{name}`: {len(defs)} definitions, used in {len(uses)} files"]
    out += [f"def {p}:{n} {t.strip()[:100]}" for p, n, t in defs[:8]]
    ranked = sorted(uses.items(), key=lambda kv: (is_test(kv[0]), -len(kv[1]), kv[0]))
    for path, lines in ranked[:40]:
        info = read_info(root, path)
        where = list(dict.fromkeys((info and info.enclosing(n - 1)) or "top level" for n in lines))
        out.append(f"{path}:{lines[0]} in " + ", ".join(where[:4]) + (" ..." if len(where) > 4 else ""))
    if len(ranked) > 40:
        out.append(f"+{len(ranked) - 40} more files")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Hooks and CLI.

def post_edit(data):
    cwd = data.get("cwd") or "."
    root = git(cwd, "rev-parse", "--show-toplevel").strip()
    if not root:
        return ""
    tool_input = data.get("tool_input") or {}
    paths = list(data.get("paths") or []) + [p for p in (tool_input.get("file_path"), tool_input.get("path")) if p]
    real_root = os.path.realpath(root)
    rels = []
    for p in paths:
        rel = os.path.relpath(os.path.realpath(os.path.join(cwd, p)), real_root)
        if not rel.startswith(".."):
            rels.append(rel)
    session = data.get("session") or data.get("session_id")
    seen, seen_file = [], None
    if session:
        seen_dir = os.path.join(git(root, "rev-parse", "--absolute-git-dir").strip(), "code-map-seen")
        os.makedirs(seen_dir, exist_ok=True)
        seen_file = os.path.join(seen_dir, re.sub(r"[^\w.-]", "_", session) + ".json")
        try:
            with open(seen_file) as f:
                seen = json.load(f)
            if not isinstance(seen, list):
                seen = []
        except (OSError, ValueError):
            seen = []
        week_ago = time.time() - 7 * 86400
        for name in os.listdir(seen_dir):
            old = os.path.join(seen_dir, name)
            if os.path.getmtime(old) < week_ago:
                os.remove(old)
    rels = list(dict.fromkeys(rels))[:5]
    if not rels:
        return ""
    text, shown = brief(root, rels, skip=set(seen))  # one budget for the whole edit, however many files
    if seen_file and shown:
        with open(seen_file, "w") as f:
            json.dump(seen + shown, f)
    return text


def emit(text, event):
    if not text:
        return
    if "--claude" in sys.argv:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}},
                         ensure_ascii=False))
    else:
        print(text)


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    cmd = args[0] if args else ""
    if cmd in ("prompt", "post-edit"):
        if os.environ.get("CODE_MAP") == "off":  # lets one session run without the hooks
            return
        try:
            data = json.load(sys.stdin)
            if cmd == "prompt":
                emit(prompt_map(data.get("prompt") or "", data.get("cwd") or "."), "UserPromptSubmit")
            else:
                emit(post_edit(data), "PostToolUse")
        except Exception as e:  # a hook must never block the agent
            print(f"code-map: {e}", file=sys.stderr)
        return
    root = git(os.getcwd(), "rev-parse", "--show-toplevel").strip()
    if not root:
        sys.exit("code-map: run this inside a git repo")
    if cmd == "impact":
        real_root = os.path.realpath(root)
        rels = [os.path.relpath(os.path.realpath(a), real_root) for a in args[1:]]
        rels = rels or git(root, "diff", "--name-only", "HEAD").splitlines()[:10]  # default: every changed file
        text = brief(root, rels)[0] if "--brief" in sys.argv else full(root, rels)
        print(text or "No uncommitted change in these files, or nothing else looks related.")
    elif cmd == "related" and len(args) == 2:
        print(related(root, args[1]))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
