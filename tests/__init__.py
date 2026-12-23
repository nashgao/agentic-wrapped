"""Reader tests: python3 -m unittest discover -s tests -t .   (from the folder that holds run.py)

Most of these tools have never been run on a machine this project could test on. So each test writes a small
made-up home folder in the tool's own format, taken from its source code or documentation, runs the reader on
it, and checks what comes out. A test proves the reader agrees with that description of the format. It does
not prove the description matches what the tool really writes.
"""
import calendar
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def ms(iso):
    """'2026-03-05 10:00:00', read as UTC -> unix milliseconds. Readers run with TZ=UTC here."""
    return calendar.timegm(time.strptime(iso, "%Y-%m-%d %H:%M:%S")) * 1000


def put(home, path, content):
    """Write one file under the made-up home. A dict or list is written as JSON, a list of dicts given with
    lines=True as JSON lines; str and bytes go in as they are."""
    full = os.path.join(home, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    if isinstance(content, bytes):
        with open(full, "wb") as fh:
            fh.write(content)
    else:
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content if isinstance(content, str) else json.dumps(content))
    return full


def lines(records):
    """A list of dicts -> JSON lines text."""
    return "".join(json.dumps(r) + "\n" for r in records)


class ReaderCase(unittest.TestCase):
    """A made-up home folder per test. `self.read("kimi")` runs that reader on it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = os.path.join(self._tmp.name, "home")
        self.out = os.path.join(self._tmp.name, "out")
        os.makedirs(self.home)
        self._open = []

    def tearDown(self):
        for db in self._open:
            db.close()
        self._tmp.cleanup()

    def start(self, *command, env=None):
        """Run python with these arguments on the made-up home, with none of this machine's settings."""
        clean = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR")}
        return subprocess.run(
            [sys.executable, *command], cwd=ROOT, capture_output=True, text=True,
            env={**clean, "HOME": self.home, "WRAPPED_OUT": self.out, "WRAPPED_YEAR": "2026", "TZ": "UTC", **(env or {})})

    def read(self, reader, *flags, key=None, env=None):
        """Run a reader. -> (database connection, or None when it wrote none; what it printed)"""
        run = self.start("-m", f"readers.{reader}", *flags, env=env)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        path = os.path.join(self.out, f"src_{key or reader}.sqlite")
        if not os.path.exists(path):
            return None, run.stdout
        db = sqlite3.connect(path)
        self._open.append(db)
        self.check(db)
        return db, run.stdout

    def check(self, db):
        """What a reader's output has to satisfy whatever the tool, so that the later steps can trust it."""
        for what, sql in {
            "a prompt kind the later steps do not know":
                "select distinct kind from prompt where kind not in ('typed','command','agent','injected')",
            "a session origin the later steps do not know":
                "select distinct origin from session where origin not in ('typed','dispatched','subagent','unknown')",
            "a prompt marked as coming from a history file": "select distinct src from prompt where src != 'transcript'",
            "a tool call whose outcome is neither worked, failed nor unknown":
                "select tool, ok from tool_call where ok is not null and ok not in (0, 1)",
            "a time that is not unix milliseconds":
                "select 'prompt', ts from prompt where ts not between 946684800000 and 4102444800000 union all "
                "select 'tool_call', ts from tool_call where ts not between 946684800000 and 4102444800000 union all "
                "select 'response', ts from response where ts not between 946684800000 and 4102444800000 union all "
                "select 'session', t_start from session where t_start not between 946684800000 and 4102444800000",
            "a session that ends before it starts": "select id from session where t_end < t_start",
            "a prompt longer than its recorded length": "select session_id from prompt where chars < length(text)",
            "a tool call or reply in a session that was not written":
                "select 'tool_call', session_id from tool_call t where not exists (select 1 from session s where "
                "s.harness=t.harness and s.id=t.session_id) union all select 'response', session_id from response r "
                "where not exists (select 1 from session s where s.harness=r.harness and s.id=r.session_id)",
            "a negative count":
                "select 'response' from response where min(coalesce(tok_in,0), coalesce(tok_out,0), coalesce(tok_reason,0), "
                "coalesce(tok_cache_read,0), coalesce(tok_cache_write,0), coalesce(dur_ms,0)) < 0 union all "
                "select 'tool_call' from tool_call where dur_ms < 0",
            "a session whose totals disagree with its rows":
                "select id from session s where n_tool != (select count(*) from tool_call t where t.harness=s.harness "
                "and t.session_id=s.id)",
        }.items():
            self.assertEqual(db.execute(sql).fetchall(), [], what)

    def rows(self, db, sql, *args):
        return db.execute(sql, args).fetchall()
