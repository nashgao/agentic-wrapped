"""Shared by every step: the year being wrapped, where the working files go, and what the readers have in common.

    WRAPPED_YEAR=2025 python3 run.py        # another year
    WRAPPED_OUT=/somewhere python3 run.py   # another output folder (default: ./out)

All times are local: this machine's time zone, daylight saving included. Set TZ to use another one.
"""
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

HOME = os.path.expanduser("~")
ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.abspath(os.environ.get("WRAPPED_OUT") or os.path.join(ROOT, "out"))
# In January the year you want is almost always the one that just ended.
YEAR = int(os.environ.get("WRAPPED_YEAR") or (date.today() - timedelta(days=31)).year)
Y0 = int(datetime(YEAR, 1, 1).timestamp() * 1000)       # the year starts here, in unix ms
Y1 = int(datetime(YEAR + 1, 1, 1).timestamp() * 1000)   # and ends just before here
os.makedirs(OUT, exist_ok=True)

# Every tool that has a reader, and the name it goes by on the cards.
NAMES = {"claude-code": "Claude Code", "codex": "Codex", "opencode": "opencode", "omp": "omp", "kimi": "Kimi Code",
         "kilo": "Kilo Code", "antigravity": "Antigravity", "gemini": "Gemini CLI", "copilot": "Copilot",
         "cursor": "Cursor", "cline": "Cline", "roo": "Roo Code", "aider": "Aider", "droid": "Droid"}

# The four tables every reader fills, each in its own out/src_<tool>.sqlite; build.py merges them.
# Times are unix milliseconds. A session started by a person has origin 'typed'; one started by another
# program is 'dispatched'; one spawned by an agent is 'subagent' and names its parent. A prompt a person
# typed has kind 'typed' (or 'command' for a slash command); text an agent or the tool wrote is 'agent' or
# 'injected'. tok_in excludes cached tokens and tok_out excludes reasoning tokens, which have their own columns.
UNIFIED = """
CREATE TABLE session(
  harness TEXT NOT NULL, id TEXT NOT NULL, parent_id TEXT, root_id TEXT NOT NULL, origin TEXT NOT NULL,
  dir TEXT, title TEXT, agent TEXT, model TEXT, provider TEXT, effort TEXT, profile TEXT, version TEXT,
  t_start INTEGER NOT NULL, t_end INTEGER NOT NULL,
  n_user INTEGER NOT NULL DEFAULT 0, n_assistant INTEGER NOT NULL DEFAULT 0,
  n_tool INTEGER NOT NULL DEFAULT 0, n_tool_err INTEGER NOT NULL DEFAULT 0,
  tok_in INTEGER, tok_out INTEGER, tok_reason INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER,
  cost_usd REAL, n_compact INTEGER NOT NULL DEFAULT 0, n_abort INTEGER NOT NULL DEFAULT 0,
  bytes INTEGER, src_file TEXT, PRIMARY KEY(harness, id));
CREATE TABLE prompt(harness TEXT NOT NULL, session_id TEXT, ts INTEGER NOT NULL, dir TEXT, kind TEXT NOT NULL,
  text TEXT NOT NULL, chars INTEGER NOT NULL, src TEXT NOT NULL);
CREATE TABLE tool_call(harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  tool TEXT NOT NULL, ok INTEGER, arg TEXT, err TEXT);
CREATE TABLE response(harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  model TEXT, provider TEXT, effort TEXT, tok_in INTEGER, tok_out INTEGER, tok_reason INTEGER,
  tok_cache_read INTEGER, tok_cache_write INTEGER, cost_usd REAL, stop TEXT);
"""


def drop(tool):
    """Remove out/src_<tool>.sqlite, if it is there. -> its path"""
    path = os.path.join(OUT, f"src_{tool}.sqlite")
    for suffix in ("", "-journal", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.remove(path + suffix)
    return path


def fresh(tool):
    """An empty out/src_<tool>.sqlite holding the unified tables. Whatever was there before is replaced."""
    db = sqlite3.connect(drop(tool))
    db.executescript("pragma journal_mode=off; pragma synchronous=off;" + UNIFIED)
    return db


def readonly(path):
    """Open a tool's own SQLite database so that it can only be read and nothing is left beside it.

    Plain mode=ro is not enough: on a write-ahead-log database it creates the -wal and -shm files when they are
    missing, and leaves them there. So it is used only while both already exist (the tool is running, or holds
    rows it has not folded into the main file yet). Otherwise the file is opened as immutable: read as it
    stands, no locks, no files made."""
    live = all(os.path.exists(path + suffix) for suffix in ("-wal", "-shm"))
    return sqlite3.connect(f"{Path(os.path.abspath(path)).as_uri()}?{'mode=ro' if live else 'immutable=1'}",
                           uri=True, timeout=5)


def skipped(tool, why):
    """The tool has left nothing on this machine: say so in one line, drop any stale output, stop cleanly."""
    drop(tool)
    print(f"{NAMES.get(tool, tool)}: skipped, {why}")
    sys.exit(0)
