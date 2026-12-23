#!/usr/bin/env python3
"""Merge what the ingesters found into out/data.sqlite, then add what they share.

  build.py          all three steps, in order
  build.py merge    out/src_*.sqlite -> out/data.sqlite (session, prompt, tool_call, response)
  build.py git      which project each session was in, and the year's commits in those repositories
  build.py price    what each model reply would cost at public API list prices (models.dev)
"""
import glob
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.request
from collections import Counter

from common import HOME, OUT, Y0, Y1, YEAR

DATA = os.path.join(OUT, "data.sqlite")
# Slash commands that only drive the harness UI: they never reach a model, so they are not prompts.
UI_COMMAND = (r"^/(clear|model|plugin|effort|login|logout|compact|tui|buddy|exit|quit|resume|config|help|cost|usage|"
              r"mcp|agents|doctor|theme|vim|rename|export|context|memory|permissions|hooks|ide|fast|rewind|sandbox|"
              r"statusline|upgrade|terminal-setup|add-dir|release-notes|output-style|feedback|bug|stats|tasks|skills|"
              r"tree)(\s|$)")

SCHEMA = """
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
  text TEXT NOT NULL, chars INTEGER NOT NULL, src TEXT NOT NULL, canon INTEGER NOT NULL DEFAULT 1);
CREATE TABLE tool_call(harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  tool TEXT NOT NULL, ok INTEGER, arg TEXT, err TEXT);
CREATE TABLE response(harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  model TEXT, provider TEXT, effort TEXT, tok_in INTEGER, tok_out INTEGER, tok_reason INTEGER,
  tok_cache_read INTEGER, tok_cache_write INTEGER, cost_usd REAL, stop TEXT, purpose TEXT, ttft_ms INTEGER,
  list_usd REAL);
"""
S_COLS = ("harness, id, parent_id, root_id, origin, dir, title, agent, model, provider, effort, profile, version, "
          "t_start, t_end, n_user, n_assistant, n_tool, n_tool_err, tok_in, tok_out, tok_reason, tok_cache_read, "
          "tok_cache_write, cost_usd, n_compact, n_abort, bytes, src_file")
R_COLS = ("harness, session_id, ts, dur_ms, model, provider, effort, tok_in, tok_out, tok_reason, tok_cache_read, "
          "tok_cache_write, cost_usd, stop")


def merge():
    found = sorted(glob.glob(os.path.join(OUT, "src_*.sqlite")))  # one per tool that had something to read
    if not found:
        sys.exit(f"Nothing to merge: no src_*.sqlite in {OUT}. Run the ingesters first (or just run.py).")
    if os.path.exists(DATA):
        os.remove(DATA)
    db = sqlite3.connect(DATA)
    db.create_function("regexp", 2, lambda p, s: 1 if s is not None and re.search(p, s) else 0)
    db.executescript("pragma journal_mode=off; pragma synchronous=off;" + SCHEMA)
    for path in found:
        db.execute("attach ? as s", (path,))
        # a reader may record what a model call was for (a side call rather than an agent turn) and its latency
        optional = {r[1] for r in db.execute("pragma s.table_info(response)")}
        extra = ", purpose, ttft_ms" if {"purpose", "ttft_ms"} <= optional else ", NULL, NULL"
        db.executescript(f"""
            insert into session select {S_COLS} from s.session;
            insert into prompt select harness, session_id, ts, dir, kind, text, chars, src, 1 from s.prompt;
            insert into tool_call select harness, session_id, ts, dur_ms, tool, ok, arg, err from s.tool_call;
            insert into response select {R_COLS}{extra}, NULL from s.response;
        """)
        db.commit()
        db.execute("detach s")
    db.execute(r"update prompt set kind='typed' where kind='command' and not text regexp '^/[A-Za-z][\w:-]*(\s|$)'")
    db.execute("update prompt set kind='ui' where kind='command' and (text regexp ? or "
               "(harness='codex' and text regexp '^/status'))", (UI_COMMAND,))
    # Claude Code submits this itself when a plan is approved; the human action is the approval, not the text.
    db.execute("update prompt set kind='command', text='/plan-accept', chars=12 "
               "where harness='claude-code' and kind='typed' and text like 'Implement the following plan:%'")
    db.executescript("""
        -- the advisor side-channel's feed is not a prompt stream
        delete from prompt where harness='omp' and kind='injected' and session_id like '%/\\_\\_advisor' escape '\\';
        create index prompt_ts on prompt(ts);
        create index prompt_sid on prompt(harness, session_id);
        create index tool_sid on tool_call(harness, session_id, ts);
        create index tool_ts on tool_call(ts);
        create index resp_sid on response(harness, session_id, ts);
        create index resp_ts on response(ts);
        create index sess_root on session(harness, root_id);
    """)
    # Human prompts are counted once. Some tools (Claude Code, Codex) keep a typed-prompt history that outlives
    # the transcripts, so their history rows are the canonical ones and the transcript's copies are not. A
    # transcript prompt stays canonical only where history has nothing to say: a top-level session you typed
    # into that history never recorded, or no history file at all.
    for (h,) in db.execute("select distinct harness from prompt where src='history'").fetchall():
        # history rows with no session id cannot be matched to a session: up to the last of them, history rules
        loose = db.execute("select coalesce(max(ts), 0) from prompt where harness=? and src='history' "
                           "and coalesce(session_id,'')=''", (h,)).fetchone()[0]
        db.execute("""update prompt set canon=0
            where harness=?1 and src='transcript' and kind in ('typed','command') and not (ts > ?2
              and not exists (select 1 from prompt p where p.harness=?1 and p.src='history' and p.session_id=prompt.session_id)
              and exists (select 1 from session s where s.harness=?1 and s.id=prompt.session_id
                          and s.parent_id is null and s.origin='typed'))""", (h, loose))
    db.commit()
    for t in ("session", "prompt", "tool_call", "response"):
        print(f"  {t}:", ", ".join(f"{h} {n:,}" for h, n in db.execute(f"select harness, count(*) from {t} group by 1")))
    db.close()


def run_git(d, *args):
    try:
        r = subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, timeout=300, errors="replace")
        return r.stdout if r.returncode == 0 else ""
    except Exception:
        return ""


def git():
    db = sqlite3.connect(DATA)
    db.executescript("""drop table if exists dirmap; drop table if exists commit_; drop table if exists me;
        create table dirmap(dir text primary key, project text, repo text);
        create table commit_(repo text, hash text, ts integer, author text, email text, primary key(repo, hash));
        create table me(kind text, value text, primary key(kind, value));""")
    dirs = [r[0] for r in db.execute("select dir from session union select dir from prompt") if r[0]]
    repo_of, roots = {}, {}
    for d in dirs:
        if not os.path.isdir(d):
            continue
        common = run_git(d, "rev-parse", "--git-common-dir").strip()  # shared by a repository's worktrees
        if common:
            common = os.path.abspath(os.path.join(d, common))
            repo_of[d] = os.path.dirname(common) if common.endswith("/.git") else common
            roots[os.path.basename(repo_of[d])] = repo_of[d]
    rows = []
    for d in dirs:
        repo = repo_of.get(d)
        # Orca keeps its worktrees under ~/orca/workspaces/<project>/, and removes them when the work is done
        m = re.match(rf"{re.escape(HOME)}/orca/workspaces/([^/]+)", d)
        if repo:
            project = os.path.basename(repo)
        elif m:
            project, repo = m.group(1), roots.get(m.group(1))
        else:
            project = "~" if d.rstrip("/") == HOME else os.path.basename(d.rstrip("/"))
            repo = roots.get(project) if not os.path.isdir(d) else None
        rows.append((d, project, repo))
    db.executemany("insert or replace into dirmap values (?,?,?)", rows)
    repos = sorted({r for r in repo_of.values()})
    # Your commits are the ones written under a git identity set up on this machine: the global one, and any
    # repository's own.
    me = {(kind, v) for d, extra in [(HOME, ["--global"])] + [(r, []) for r in repos]
          for kind in ("email", "name") for v in [run_git(d, "config", *extra, f"user.{kind}").strip()] if v}
    db.executemany("insert into me values (?,?)", sorted(me))
    n = 0
    for repo in repos:  # every branch, but not the stash: its bookkeeping commits are not work
        out = run_git(repo, "log", "--exclude=refs/stash", "--all", "--no-merges", f"--since={YEAR - 1}-12-30",
                      f"--until={YEAR + 1}-01-02", "--pretty=format:%H%x1f%an%x1f%ae%x1f%at")
        for line in out.splitlines():
            f = line.split("\x1f")
            if len(f) == 4:
                db.execute("insert or ignore into commit_ values (?,?,?,?,?)", (repo, f[0], int(f[3]) * 1000, f[1], f[2]))
                n += 1
    db.commit()
    print(f"  {len(dirs):,} working directories, {len(repos):,} git repositories, {n:,} commits read")
    db.close()


def price_list(raw):
    cat = json.loads(raw)
    if not isinstance(cat, dict):
        raise ValueError("not a price list")
    return cat


def catalog():
    """The models.dev price list: opencode's cached copy if there is one, else a copy fetched at most weekly."""
    cached = os.path.join(OUT, "models.json")
    opencode = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.join(HOME, ".cache"), "opencode", "models.json")
    for path in (opencode, cached):
        if os.path.exists(path) and (path != cached or time.time() - os.path.getmtime(path) < 7 * 86400):
            try:
                return price_list(open(path, "rb").read())
            except ValueError:
                pass  # a damaged copy: try the next source
    try:  # the site turns away Python's default user agent
        ask = urllib.request.Request("https://models.dev/api.json", headers={"User-Agent": "agentic-wrapped"})
        with urllib.request.urlopen(ask, timeout=30) as r:
            body = r.read()
        cat = price_list(body)  # before it is kept: a login page saved as a price list would break every later run
        open(cached, "wb").write(body)
        return cat
    except Exception as e:
        print(f"  no price list ({e}): only costs a tool recorded itself are counted")
        return {}


def price():
    cat = catalog()
    table = {}
    for pid, p in cat.items():
        for mid, md in (p.get("models") or {}).items():
            c = md.get("cost") or {}
            if c.get("input") or c.get("output"):
                table.setdefault(mid, {})[pid] = (c.get("input") or 0, c.get("output") or 0,
                                                  c.get("cache_read"), c.get("cache_write"))

    def lookup(model, provider):
        for m in (model, re.sub(r"-(fast|1m)$", "", model or ""), re.sub(r"-\d{8}$", "", model or "")):
            e = table.get(m)
            if e:
                return e.get(provider) or e.get("openai") or e.get("anthropic") or sorted(e.items())[0][1]
        return None

    db = sqlite3.connect(DATA)
    db.executescript("drop table if exists price; create table price(model text, provider text, usd_in real, "
                     "usd_out real, usd_cache_read real, usd_cache_write real, primary key(model, provider));"
                     "update response set list_usd = null;")
    unpriced = Counter()
    for model, provider, tok in db.execute(
            "select model, coalesce(provider,''), sum(coalesce(tok_in,0)+coalesce(tok_out,0)+coalesce(tok_reason,0)+"
            "coalesce(tok_cache_read,0)+coalesce(tok_cache_write,0)) from response where model is not null "
            "group by 1,2").fetchall():
        p = lookup(model, provider)
        if p:
            i, o, cr, cw = p
            db.execute("insert into price values (?,?,?,?,?,?)",
                       (model, provider, i, o, cr if cr is not None else i * 0.1, cw if cw is not None else i))
        else:
            unpriced[model] += tok or 0
    # omp records its own list-price cost per request; elsewhere tokens are priced from the catalog.
    db.executescript("""
        update response set list_usd = cost_usd where harness='omp';
        update response set list_usd = (select (coalesce(response.tok_in,0)*p.usd_in
              + (coalesce(response.tok_out,0)+coalesce(response.tok_reason,0))*p.usd_out
              + coalesce(response.tok_cache_read,0)*p.usd_cache_read
              + coalesce(response.tok_cache_write,0)*p.usd_cache_write)/1e6
            from price p where p.model=response.model and p.provider=coalesce(response.provider,''))
          where harness!='omp';
    """)
    db.commit()
    usd = db.execute("select sum(list_usd) from response where ts>=? and ts<?", (Y0, Y1)).fetchone()[0] or 0
    print(f"  ${usd:,.0f} at list price in {YEAR}" + (f"; no price found for {len(unpriced)} models" if unpriced else ""))
    db.close()


if __name__ == "__main__":
    cmds = {"merge": merge, "git": git, "price": price}
    for c in sys.argv[1:] or list(cmds):
        if c not in cmds:
            sys.exit(__doc__)
        cmds[c]()
