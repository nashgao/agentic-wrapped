#!/usr/bin/env python3
"""Aider -> src_aider.sqlite

    python3 -m readers.aider        (from the folder that holds run.py)

Aider keeps its two logs in each project folder (the git root, or the folder it was started in) and no list of
projects. They are read and never written to:
  .aider.chat.history.md   Markdown, appended to by every run, never trimmed (aider/io.py):
      # aider chat started at 2026-03-05 10:00:00     one per run: local time, no zone. The only dated line.
      > /usr/bin/aider --model ...                    lines Aider printed, each after "> ": the command line it was
      > Aider v0.86.1                                 started with, the announcements (version, model, editor
      > Main model: <id> with diff edit format        model), and what it did
      #### the prompt, one "#### " per line           every such line ends in two spaces
      the model's reply, as it came
      > Tokens: 4.2k sent, 1.1k received. Cost: $0.02 message, $0.05 session.
      > Applied edit to a.py
      > Commit 1a2b3c4 fix: the commit message
  .aider.input.history     prompt_toolkit's FileHistory: every line entered at Aider's prompt, with its time
      # 2026-03-05 10:00:05.123456                    local time, no zone
      +the prompt                                     one "+" per line of it

Where it looks. With AIDER_PROJECTS set (folders, separated like PATH) those folders are searched. Otherwise,
and only when ~/.aider exists (Aider makes it on its first run), the home folder is: 6 levels down, past no
hidden folder, Library, node_modules and the like, and not below a folder that holds a chat history.
AIDER_CHAT_HISTORY_FILE and AIDER_INPUT_HISTORY_FILE are honoured: an absolute path is one more file to read,
a relative one a second name to look for in each folder. Files named in .aider.conf.yml or .env are not found.

Writes src_aider.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With no chat history holding a prompt the step is skipped: one line, no output file, exit status 0.

Sessions. One per "# aider chat started at" header that is followed by a prompt; the id is made from the
file's path and the header's time. The working directory is the folder holding the file (for a file named by
an absolute AIDER_CHAT_HISTORY_FILE: only what a "Git working dir:" line says). The header's time is read in
this machine's time zone. Nothing records when a run ended: t_end is the time of its last prompt.
A run found word for word in a second file (a copied project folder) is kept once, from the larger file.

Prompts and their times. A "#### " block carries no time. Each is paired, in order and by its text, with its
entry in the input history beside the chat history, between the run's header and the next one, and takes that
entry's time. prompt_toolkit does not store a line entered twice running, so a prompt that repeats the line
before it shares that line's entry and takes its time: the earliest it can have been. A prompt with no entry
(Aider ran without its prompt line, --message-file, no input history) takes the time of its run's header, again
the earliest it can have been. Replies, tool calls and the blocks Aider wrote itself have no time either: each
takes the time of the prompt it follows.

Typed or not. A block starting with "/" or "!" is a command. These blocks were not typed and are told apart by
what Aider records around them:
  - /ask, /code, /architect, /context and /ok write the prompt a second time, without the command: left out
  - the architect's reply, written again as the editor model's prompt -> 'agent'
  - lint errors handed back by /lint, the documents /help looked up, a confirmation answered by an earlier
    "all" or "skip", a prompt run from a /load file -> 'injected'
  - an empty Enter ("#### <blank>") is left out
A run whose recorded command line gave the prompt (--message, --msg, -m, --message-file) is 'dispatched' and
its prompts are 'agent': Aider does not record whether a person or a script ran that command.
A "#### " line without the two closing spaces is a heading in a reply, not a prompt.

Replies. One per "> Tokens:" line (and per "> N prompt tokens, N completion tokens" line of Aider before
0.47), with the model of the latest announcement. The numbers are stored as printed: since 0.52 that is
rounded ("4.2k" is stored as 4200), and with streaming on, Aider's default, they are Aider's own count of the
text, not the provider's. `sent` counts the cache figures printed beside it (once each from 0.51, both twice
in 0.61 and 0.62, the write figure twice since 0.63: see calculate_and_show_tokens_and_cost in
aider/coders/base_coder.py and the Anthropic usage of the litellm each version installs), so they are taken off
to give tok_in; where they add up to more than `sent` they cannot be part of it and `sent` is stored as it
stands. The cost is the "message" figure of the same line.

Tool calls. Aider has none: the model answers with text and Aider acts on it. What the chat history states
is stored as a tool call: 'edit' for "> Applied edit to <path>" (and, failed, for "> The LLM did not conform to
the edit format."), 'commit' for "> Commit <hash> <message>" (failed: "> Unable to commit: ..."), 'run' for
"> Running <command>", a shell command the model proposed and the person agreed to. Nothing says how a
command ended, so its `ok` is empty.

Not recorded by Aider: the end of a run, how long anything took, reasoning tokens (they are inside
`received`), the provider apart from the model id, why a reply stopped, an interrupted reply (a ^C line is
written at the prompt too), subagents (there are none).

This reader has not been run on real sessions from a real machine: it follows Aider's source code (0.86, and
back to 0.20 for the older lines) and the chat history in Aider's own tests.

Python 3.9+, standard library only.
"""
import collections
import hashlib
import os
import re
import sys
import time
from datetime import datetime

import common

HARNESS = "aider"
AIDER = os.path.join(common.HOME, ".aider")
CHAT = ".aider.chat.history.md"
INPUT = ".aider.input.history"

TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200

DEPTH = 6           # how far below a searched folder a project is looked for
REPLY_KEEP = 20000  # lines of the latest reply kept, to recognise it when Aider writes it again as a prompt
NEAR = 50           # input history entries looked at between a prompt and the next entry of the same line
BRACE_SPAN = 2000   # entries a "{" ... "}" prompt may span in the input history
# Folders that cannot hold a project, at any depth. Hidden folders are passed over as well.
SKIP = frozenset(("Library", "node_modules", "__pycache__", "site-packages", "bower_components", "Pods",
                  "DerivedData", "Applications", "Music", "Movies", "Pictures", "AppData", "snap"))
BUNDLES = (".app", ".photoslibrary", ".framework", ".bundle", ".xcodeproj", ".xcworkspace")

RE_HEADER = re.compile(r"# aider chat started at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s*$")
RE_MODEL = re.compile(r"(?:Main model|Models?): (\S+)(.*)")
RE_EFFORT = re.compile(r", reasoning ([^,\s]+)")
RE_VERSION = re.compile(r"(\d+)\.(\d+)")
RE_TOKENS = re.compile(r"(\d[\d,]*(?:\.\d+)?)(k?) (sent|cache write|cache hit|cached|received)\b")
RE_COST = re.compile(r"Cost: \$(\d[\d,]*(?:\.\d+)?) (?:message|request)")
RE_TOKENS_OLD = re.compile(r"(\d+) prompt tokens, (\d+) completion tokens(?:, \$(\d+(?:\.\d+)?) cost)?$")
RE_COMMIT = re.compile(r"Commit ([0-9a-f]{7,40}) (.*)")
RE_GROUP_ANSWER = re.compile(r" \(Y\)es/\(N\)o.* \[[^\]]+\]: (?:all|skip)$")  # io.confirm_ask, a group's preference

BAD_EDIT = "The LLM did not conform to the edit format."
LINT_OPENING = "# Fix any errors below, if possible."       # aider/linter.py
OK_TEXT = "Ok, please go ahead and make those changes."     # aider/commands.py, cmd_ok
REPEATING = ("/ask", "/code", "/architect", "/context")     # commands that write their prompt again
MESSAGE_FLAGS = (" --message", " --msg", " -m")

# ---------------------------------------------------------------- helpers


def clean(s):
    """Make a str safe for SQLite (lone surrogates from a path)."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "replace").decode("utf-8")


def when(stamp):
    """'2026-03-05 10:00:00' or '2026-03-05 10:00:05.123456', local time -> unix ms. None: not a time."""
    try:
        t = datetime.fromisoformat(stamp)
        return int(t.replace(microsecond=0).timestamp()) * 1000 + t.microsecond // 1000
    except (ValueError, OverflowError, OSError):
        return None


def key(text):
    """A prompt as it is compared between the two files: what either writer did to line ends does not count."""
    return "\n".join(s.rstrip() for s in text.splitlines()).strip()


def brace_key(text):
    """A prompt entered between "{" and "}", line by line: the history keeps no empty line and no line twice
    running, so neither counts."""
    out = []
    for s in text.splitlines():
        s = s.rstrip()
        if s and (not out or out[-1] != s):
            out.append(s)
    return ("{", "\n".join(out))


def number(digits, k):
    """'4.2' 'k' -> 4200, '1,234' '' -> 1234"""
    v = float(digits.replace(",", ""))
    return int(round(v * 1000)) if k else int(v)


def version_of(v):
    m = RE_VERSION.match(v or "")
    return (int(m.group(1)), int(m.group(2))) if m else None


def uncached(sent, write, hit, version):
    """`sent` as printed -> input tokens neither written to a cache nor read from one."""
    if write is None and hit is None:
        return sent
    w, h = write or 0, hit or 0
    if version and version < (0, 61):
        inside = w + h          # 0.51 on: Aider added both to the provider's count, which had neither
    elif version and version < (0, 63):
        inside = 2 * w + 2 * h  # litellm 1.51 began to count both, and Aider still added both
    else:
        inside = 2 * w + h      # Aider adds the write figure to a count that already has both
    if inside > sent * 1.1:     # more than `sent`, rounding allowed for: they are not part of it
        return sent
    return max(0, sent - inside)


def top(counter):
    """Most common key; ties broken by first insertion."""
    best = None
    for k, v in counter.items():
        if best is None or v > counter[best]:
            best = k
    return best


# ---------------------------------------------------------------- finding the files

def walk(root, plain, nested, found):
    """Add to `found` every chat history at most DEPTH folders below `root`. -> folders opened"""
    opened = 0
    stack = [(root, 0)]
    while stack:
        folder, depth = stack.pop()
        try:
            it = os.scandir(folder)
        except OSError:
            continue
        opened += 1
        below, hit = [], False
        with it:
            for e in it:
                name = e.name
                try:
                    if name in plain:
                        if e.is_file():
                            found.append((e.path, folder))
                            hit = True
                    elif (depth < DEPTH and name[0] != "." and name not in SKIP and not name.endswith(BUNDLES)
                          and e.is_dir(follow_symlinks=False)):
                        below.append(e.path)
                except OSError:
                    pass
        for rel in nested:
            path = os.path.join(folder, rel)
            if os.path.isfile(path):
                found.append((path, folder))
                hit = True
        if not hit:  # a project's own subfolders are not searched for more
            stack.extend((p, depth + 1) for p in below)
    return opened


def find():
    """-> ([(chat history, working directory or None, input history or None)], folders opened, how it looked)"""
    chat_env = os.environ.get("AIDER_CHAT_HISTORY_FILE") or ""
    input_env = os.environ.get("AIDER_INPUT_HISTORY_FILE") or ""
    plain, nested = {CHAT}, []
    if chat_env and not os.path.isabs(chat_env):
        if os.path.basename(chat_env) == chat_env:
            plain.add(chat_env)
        else:
            nested.append(chat_env)
    roots = [os.path.expanduser(p) for p in (os.environ.get("AIDER_PROJECTS") or "").split(os.pathsep) if p]
    looked = "the AIDER_PROJECTS folders" if roots else "the home folder" if os.path.isdir(AIDER) else None
    if not roots and looked:
        roots = [common.HOME]
    found, opened = [], 0
    for root in roots:
        opened += walk(root, plain, nested, found)
    if os.path.isabs(chat_env) and os.path.isfile(chat_env):
        found.append((chat_env, None))
        looked = looked or "AIDER_CHAT_HISTORY_FILE"

    files, seen, sized = [], set(), []
    for path, folder in sorted(found, key=lambda f: (f[0], f[1] is None)):
        real = os.path.realpath(path)
        if real in seen:  # reached twice: overlapping folders, a link
            continue
        seen.add(real)
        try:
            sized.append((-os.path.getsize(path), path, folder))
        except OSError:
            sized.append((0, path, folder))
    for _, path, folder in sorted(sized, key=lambda f: f[:2]):  # the larger of two copies is the one still in use
        beside = os.path.join(folder if folder is not None else os.path.dirname(path), INPUT)
        named = input_env if os.path.isabs(input_env) else os.path.join(folder, input_env) \
            if input_env and folder is not None else None
        # a history under its usual name pairs with the usual input history, one named by a variable with the other
        order = (beside, named) if os.path.basename(path) == CHAT else (named, beside)
        files.append((path, folder, next((p for p in order if p and os.path.isfile(p)), None)))
    return files, opened, looked


# ---------------------------------------------------------------- the input history

_ENTRIES = {}


def input_history(path):
    """-> ([(unix ms, key)] in file order, {key: [its places in that list]}); empty when it cannot be read.
    Format: prompt_toolkit FileHistory.store_string, "\\n# <datetime.now()>\\n" then "+<line>\\n" per line."""
    if path in _ENTRIES:
        return _ENTRIES[path]
    entries, raws = [], []
    ts, buf = None, []

    def add():
        if buf and ts is not None:
            text = "".join(buf)[:-1]  # as FileHistory.load_history_strings: joined, the last newline dropped
            entries.append((ts, key(text)))
            raws.append(text)

    try:
        with open(path, "rb") as fh:
            for raw in fh:
                line = raw.decode("utf-8", "replace")
                if line.startswith("+"):
                    buf.append(line[1:])
                    continue
                add()
                buf = []
                if line.startswith("# "):
                    ts = when(line[2:].strip())
                elif not line.strip():
                    ts = None
            add()
    except OSError:
        entries, raws = [], []
    places = {}
    for i, (_, k) in enumerate(entries):
        places.setdefault(k, []).append(i)
    # "{" or "{tag" opens a prompt entered line by line, "}" or "tag}" closes it (io.get_input): every line is
    # an entry of its own. The whole is filed under the closing entry, which has the time it was sent.
    i, n = 0, len(raws)
    while i < n:
        opener = raws[i].strip("\r\n")
        if opener[:1] == "{" and (len(opener) == 1 or opener[1:].isalnum()):
            closer = opener[1:] + "}"
            for j in range(i + 1, min(n, i + BRACE_SPAN)):
                if raws[j].strip("\r\n") == closer:
                    places.setdefault(brace_key("\n".join(raws[i + 1:j])), []).append(j)
                    i = j
                    break
        i += 1
    _ENTRIES[path] = (entries, places)
    return _ENTRIES[path]


def pair(sessions, entries, places, st):
    """Give every prompt of one chat history its time (see the module docstring)."""
    wanted = set(p[2] for s in sessions for p in s.prompts if p[3])
    cursor = {}
    ptr, n = 0, len(entries)
    for at, s in enumerate(sessions):
        later = sessions[at + 1].t0 if at + 1 < len(sessions) and sessions[at + 1].t0 >= s.t0 else None
        while ptr < n and entries[ptr][0] < s.t0:
            ptr += 1
        turn = s.t0
        for p in s.prompts:
            if not p[3]:  # Aider wrote it during the turn of the prompt before
                p[4] = turn
                continue
            cand = None
            for k in (p[2], None):
                spots = places.get(k if k is not None else brace_key(p[1]))
                if not spots:
                    continue
                c = cursor.get(id(spots), 0)
                while c < len(spots) and (spots[c] < ptr or entries[spots[c]][0] < s.t0):
                    c += 1
                cursor[id(spots)] = c
                if c < len(spots) and (later is None or entries[spots[c]][0] < later):
                    cand = spots[c]
                    break
            if ptr and entries[ptr - 1][1] == p[2]:
                # the line before this one in the history is the same line. A new entry was written only if
                # something else was entered in between, and that cannot have been another prompt
                if cand is not None and (cand - ptr > NEAR or any(entries[j][1] in wanted for j in range(ptr, cand))):
                    cand = None
                if cand is None and entries[ptr - 1][0] >= s.t0:
                    turn = p[4] = entries[ptr - 1][0]
                    st["shared"] += 1
                    continue
            if cand is None:
                turn = p[4] = s.t0
                st["at_start"] += 1
            else:
                turn = p[4] = entries[cand][0]
                ptr = cand + 1
                st["paired"] += 1


# ---------------------------------------------------------------- one chat history

class Session:
    def __init__(self, stamp, t0):
        self.stamp, self.t0 = stamp, t0
        self.version = self.model = self.editor = self.effort = self.gitdir = None
        self.launch = []        # launch lines that name a message option
        self.scripted = None    # the prompt came with the command line; None until the first prompt is seen
        self.prompts = []       # [kind, text, key, whether it has an input history entry of its own, ts]
        self.calls = []         # [index of the prompt it follows, tool, ok, arg, err]
        self.resps = []         # [index of the prompt it follows, model, effort, sent, cache write, cache hit,
        #                          received, cost, a cache count printed apart from `sent`]
        self.sha = hashlib.sha1()
        self.bytes = 0


class Scan:
    """A chat history read top to bottom, one line at a time."""

    def __init__(self):
        self.sessions = []
        self.s = None
        self.block = []           # the "#### " lines of the prompt being read
        self.reply = collections.deque(maxlen=REPLY_KEEP)  # the latest reply, without its empty lines
        self.reply_done = False
        self.expect = None        # (key of the prompt a command is about to write again, a /load file ran it)
        self.edit_agreed = False  # "Edit the files?" was just answered yes: the architect's reply comes next
        self.handoff = False      # the editor model is answering
        self.cost_for = None      # a reply whose cost is on the next line
        self.headless = self.unmarked = self.blank = self.repeated = self.undated = 0

    def feed(self, raw):
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("# aider chat started at "):
            m = RE_HEADER.match(line)
            t0 = when(m.group(1)) if m else None
            if m:
                self.close()
                self.s = None
                self.reply.clear()
                self.reply_done = self.edit_agreed = self.handoff = False
                self.expect = self.cost_for = None
                if t0 is None:
                    self.undated += 1
                else:
                    self.s = Session(m.group(1), t0)
                    self.sessions.append(self.s)
                    self.s.sha.update(raw)
                    self.s.bytes = len(raw)
                return
        s = self.s
        if s is not None:
            s.bytes += len(raw)
            if line:
                s.sha.update(raw)
        if line.startswith("#### "):
            if line.endswith("  "):  # io.user_input and append_chat_history(linebreak=True)
                self.block.append(line[5:-2])
                return
            self.unmarked += 1
        if self.block:
            self.close()
        cost_for, self.cost_for = self.cost_for, None
        if line.startswith("> "):
            if s is not None:
                self.printed(s, line[2:].strip())
        elif cost_for is not None and line.startswith("Cost: "):
            m = RE_COST.match(line)
            if m:
                cost_for[7] = float(m.group(1).replace(",", ""))
        elif line.strip():
            if self.reply_done:
                self.reply.clear()
                self.reply_done = False
            self.reply.append(line.rstrip())
            self.expect = None
            self.edit_agreed = False

    def close(self):
        """The prompt block has ended: decide what it was."""
        lines, self.block = self.block, []
        if not lines:
            return
        s = self.s
        text = "\n".join(lines).rstrip()
        expect, self.expect = self.expect, None
        agreed, self.edit_agreed = self.edit_agreed, False
        self.handoff = False
        if s is None:
            self.headless += 1
            return
        if not text.strip() or text == "<blank>":
            self.blank += 1
            return
        k = key(text)
        if expect is not None and expect[0] == k:
            if not expect[1]:
                self.repeated += 1
                return
            kind = "injected"
        elif (text.startswith(LINT_OPENING) or (text.startswith("# Question: ") and "\n# Relevant docs:" in text)
              or ("\n" not in text and RE_GROUP_ANSWER.search(text))):
            kind = "injected"
        elif agreed or self.is_reply(lines):
            kind = "agent"
            self.handoff = True
        else:
            if s.scripted is None:
                first = text.split("\n", 1)[0].strip()
                s.scripted = any(" --message-file" in c or (first and any(f + sep + first in c for f in MESSAGE_FLAGS
                                                                        for sep in " =")) for c in s.launch)
            kind = "command" if text[0] in "/!" else "typed"  # Commands.is_command
            if kind == "command":
                word = text.split(None, 1)[0]
                rest = text[len(word):].strip()
                if word == "/ok":
                    self.expect = (key((OK_TEXT + " " + rest).strip()), False)
                elif rest and len(word) > 1 and any(c.startswith(word) for c in REPEATING):
                    self.expect = (key(rest), False)
            if s.scripted:
                kind = "agent"
            s.prompts.append([kind, text, k, True, None])
            self.reply.clear()
            return
        s.prompts.append([kind, text, k, False, None])
        self.reply.clear()

    def is_reply(self, lines):
        """Whether the block is the reply above it, as ArchitectCoder.reply_completed hands it to the editor."""
        reply = self.reply
        if not reply:
            return False
        mine = [x.rstrip() for x in lines if x.strip() and not x.startswith("> ")]
        if not mine or mine[-1] != reply[-1] or len(mine) > len(reply) or (len(mine) < 3 and len(mine) != len(reply)):
            return False
        return list(reply)[-len(mine):] == mine

    def printed(self, s, t):
        """One "> " line: something Aider printed."""
        turn = len(s.prompts) - 1
        while turn >= 0 and not s.prompts[turn][3]:
            turn -= 1
        if t.startswith("Tokens: "):
            got = {label: number(digits, k) for digits, k, label in RE_TOKENS.findall(t)}
            if "sent" in got and "received" in got:
                cost = RE_COST.search(t)
                outside = got.get("cached")  # a count printed apart from `sent`, by development builds of 0.53
                editor = self.handoff and s.editor  # the announced effort is the main model's
                r = [turn, s.editor if editor else s.model, None if editor else s.effort, got["sent"],
                     got.get("cache write"), got.get("cache hit"), got["received"],
                     float(cost.group(1).replace(",", "")) if cost else None, outside]
                s.resps.append(r)
                self.reply_done = True
                if cost is None:
                    self.cost_for = r
        elif t.startswith("Applied edit to "):
            s.calls.append([turn, "edit", 1, t[16:ARG_CAP + 16], None])
        elif t == BAD_EDIT:
            s.calls.append([turn, "edit", 0, None, t[:ERR_CAP]])
        elif t.startswith("Commit "):
            m = RE_COMMIT.match(t)
            if m:
                s.calls.append([turn, "commit", 1, ("%s %s" % m.groups())[:ARG_CAP], None])
        elif t.startswith("Unable to commit: "):
            s.calls.append([turn, "commit", 0, None, t[18:ERR_CAP + 18]])
        elif t.startswith("Running "):
            if t[8:].strip():
                s.calls.append([turn, "run", None, t[8:].strip()[:ARG_CAP], None])
        elif t.startswith("Aider v"):
            s.version = t[7:].strip() or s.version
            s.editor = None
        elif t.startswith("Editor model: "):
            s.editor = t[14:].split(" ", 1)[0] or None
        elif t.startswith("Git working dir: "):
            s.gitdir = t[17:].strip() or None
        elif t.startswith("Edit the files?"):
            self.edit_agreed = t.endswith(" y")
        elif t.startswith("Executing: "):  # a command read from a /load file
            word = t[11:].split(None, 1)[0] if t[11:].strip() else ""
            rest = t[11:].strip()[len(word):].strip()
            if rest and len(word) > 1 and any(c.startswith(word) for c in REPEATING):
                self.expect = (key(rest), True)
        else:
            m = RE_TOKENS_OLD.match(t) if t[:1].isdigit() else None
            if m:
                s.resps.append([turn, s.model, s.effort, int(m.group(1)), None, None, int(m.group(2)),
                                float(m.group(3)) if m.group(3) else None, None])
                self.reply_done = True
                return
            m = RE_MODEL.match(t)
            if m:
                s.model = m.group(1)
                e = RE_EFFORT.search(m.group(2))
                s.effort = e.group(1) if e else None
            elif s.version is None and not s.prompts and len(s.launch) < 8 and (" --m" in t or " -m" in t):
                s.launch.append(t)  # main() prints " ".join(sys.argv) before the announcements


def scan(path):
    sc = Scan()
    with open(path, "rb") as fh:
        for raw in fh:
            sc.feed(raw)
    sc.close()
    return sc


# ---------------------------------------------------------------- rows

class Rows:
    def __init__(self):
        self.session, self.prompt, self.tool, self.resp = [], [], [], []
        self.errors = collections.Counter()
        self.st = collections.Counter()
        self.copies = set()

    def read(self, path, folder, history):
        try:
            sc = scan(path)
        except Exception as e:  # count and leave out the file rather than abort the whole run
            self.errors[type(e).__name__] += 1
            return
        st = self.st
        st["headless"] += sc.headless
        st["unmarked"] += sc.unmarked
        st["blank"] += sc.blank
        st["repeated"] += sc.repeated
        st["undated"] += sc.undated
        try:
            entries, places = input_history(history) if history else ([], {})
            pair(sc.sessions, entries, places, st)
        except Exception as e:
            self.errors[type(e).__name__] += 1
            return
        base = hashlib.sha1(os.fsencode(os.path.realpath(path))).hexdigest()[:12]
        stamps = collections.Counter()
        for s in sc.sessions:
            stamps[s.stamp] += 1
            if not s.prompts:
                st["no_prompt"] += 1
                continue
            digest = s.sha.digest()
            if digest in self.copies:  # the same run in a second file: the folder was copied
                st["copy"] += 1
                continue
            self.copies.add(digest)
            sid = "%s-%s" % (base, s.stamp.replace("-", "").replace(":", "").replace(" ", "T"))
            if stamps[s.stamp] > 1:
                sid += "-%d" % stamps[s.stamp]
            self.add(sid, s, folder if folder is not None else s.gitdir, path)

    def add(self, sid, s, cwd, path):
        cwd = clean(cwd) if cwd else None
        times = [s.t0]
        n_user = 0
        for kind, text, _, _, ts in s.prompts:
            n_user += kind != "injected"
            times.append(ts)
            self.prompt.append((HARNESS, sid, ts, cwd, kind, clean(text[:TEXT_CAP]), len(text), "transcript"))
        at = lambda turn: s.prompts[turn][4] if turn >= 0 else s.t0
        n_err = 0
        for turn, tool, ok, arg, err in s.calls:
            n_err += ok == 0
            self.tool.append((HARNESS, sid, at(turn), None, tool, ok, arg, err))
        version = version_of(s.version)
        models, efforts = collections.Counter(), collections.Counter()
        tok = [None] * 4
        cost_all = None
        for turn, model, effort, sent, write, hit, received, cost, outside in s.resps:
            usage = (uncached(sent, write, hit, version), received, hit if hit is not None else outside, write)
            for k in range(4):
                if usage[k] is not None:
                    tok[k] = (tok[k] or 0) + usage[k]
            if cost is not None:
                cost_all = (cost_all or 0.0) + cost
            if model:
                models[model] += 1
            if effort:
                efforts[effort] += 1
            self.resp.append((HARNESS, sid, at(turn), None, model, None, effort,
                              usage[0], usage[1], None, usage[2], usage[3], cost, None))
        self.session.append((
            HARNESS, sid, None, sid, "dispatched" if s.scripted else "typed", cwd, None, None,
            top(models) or s.model, None, top(efforts) or s.effort, None, s.version, s.t0, max(times),
            n_user, len(s.resps), len(s.calls), n_err, tok[0], tok[1], None, tok[2], tok[3],
            round(cost_all, 6) if cost_all is not None else None, 0, 0, s.bytes, clean(path),
        ))

    def flush(self, db):
        db.executemany("INSERT INTO session VALUES(%s)" % ",".join("?" * 29), self.session)
        db.executemany("INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)", self.prompt)
        db.executemany("INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)", self.tool)
        db.executemany("INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", self.resp)
        self.session, self.prompt, self.tool, self.resp = [], [], [], []


def main():
    t_run = time.time()
    files, opened, looked = find()
    t_walk = time.time() - t_run
    if looked is None:
        common.skipped(HARNESS, "no %s, so no folder was searched for a chat history "
                                "(AIDER_PROJECTS names folders to search)" % AIDER)
    if not files:
        common.skipped(HARNESS, "no %s in %s (%d folders opened, %.1fs)" % (CHAT, looked, opened, t_walk))

    rows = Rows()
    db = None
    for path, folder, history in files:
        rows.read(path, folder, history)
        if rows.session:
            db = db or common.fresh(HARNESS)
            rows.flush(db)
    st = rows.st
    failed = " (%s)" % ", ".join(sorted(rows.errors)) if rows.errors else ""
    left = ("runs without a prompt %d, empty prompts %d, prompts a command wrote a second time %d, copies of a "
            "run already read %d, prompts before any header %d, headers without a time %d, files that failed "
            "to read %d%s" % (st["no_prompt"], st["blank"], st["repeated"], st["copy"], st["headless"], st["undated"],
                              sum(rows.errors.values()), failed))
    if db is None:
        common.skipped(HARNESS, "%d chat history files in %s, none with a prompt in a dated run (%s)" % (
            len(files), looked, left))
    db.commit()

    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    print("aider: %d chat history files in %s (%d folders opened, %.1fs) in %.1fs" % (
        len(files), looked, opened, t_walk, time.time() - t_run))
    print("  " + "  ".join("%s %d" % (tbl, one("SELECT count(*) FROM %s" % tbl))
                           for tbl in ("session", "prompt", "tool_call", "response")))
    origins = dict(db.execute("SELECT origin, count(*) FROM session WHERE t_start>=? AND t_start<? GROUP BY 1",
                              (common.Y0, common.Y1)))
    print("  in %d: %d sessions started (%s), %d prompts typed" % (
        common.YEAR, sum(origins.values()),
        ", ".join("%s %d" % (o, origins[o]) for o in ("typed", "dispatched") if o in origins),
        one("SELECT count(*) FROM prompt WHERE kind IN ('typed','command') AND ts>=? AND ts<?", common.Y0, common.Y1)))
    print("  prompts dated by: their input history entry %d, the entry of the same line before them %d, "
          "the start of their run %d" % (st["paired"], st["shared"], st["at_start"]))
    print("  left out: %s" % left)
    if st["unmarked"]:
        print("  \"#### \" lines without the two closing spaces, read as reply text: %d" % st["unmarked"])
    db.close()
    print("  wrote %s" % os.path.join(common.OUT, "src_%s.sqlite" % HARNESS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
