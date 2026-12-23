#!/usr/bin/env python3
"""Codex CLI -> src_codex.sqlite

    python3 -m readers.codex        (from the folder that holds run.py)

Reads Codex's own folder, ~/.codex or $CODEX_HOME, and never writes to it:
  sessions/, archived_sessions/    rollouts, *.jsonl and *.jsonl.zst
  history.jsonl                    one line per prompt typed

Compressed rollouts are decompressed as a stream, in memory, by the first of these found: Python 3.14+
(compression.zstd), the zstandard module (pip install zstandard), the zstd command-line tool. With none of
them the compressed rollouts are left out and one line says how many.

Writes src_codex.sqlite into the output folder (./out, or $WRAPPED_OUT) with the unified session / prompt /
tool_call / response tables that build.py merges. The file is recreated on every run.
With no Codex data on this machine the step is skipped: one line, no output file, exit status 0.

Python 3.9+, standard library only.
"""
import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from multiprocessing import Pool

import common

HARNESS = 'codex'
CODEX = os.environ.get('CODEX_HOME') or os.path.join(common.HOME, '.codex')
OUT_DB = os.path.join(common.OUT, 'src_codex.sqlite')
ROLLOUT_DIRS = ('sessions', 'archived_sessions')
HISTORY = os.path.join(CODEX, 'history.jsonl')

# Timestamps outside these bounds are treated as noise: nothing here is older than 2020, and two days past
# the clock leaves room for a rollout still being written or copied from a machine in another time zone.
MIN_MS = 1577836800000  # 2020-01-01T00:00:00Z
MAX_MS = int((time.time() + 2 * 86400) * 1000)
TEXT_CAP = 20000
ARG_CAP = 300
ERR_CAP = 200

DDL = """
CREATE TABLE session(
  harness TEXT NOT NULL,            -- 'codex' or 'claude-code'
  id TEXT NOT NULL,                 -- native session id
  parent_id TEXT,                   -- parent session id when spawned by another session, else NULL
  root_id TEXT NOT NULL,            -- top-level ancestor id (= id when top-level)
  origin TEXT NOT NULL,             -- 'typed' | 'dispatched' | 'subagent' | 'unknown'
  dir TEXT,                         -- absolute working directory
  title TEXT,                       -- native title/summary if any
  agent TEXT,                       -- agent/subagent type name if any
  model TEXT,                       -- model with the most responses in this session
  provider TEXT,
  effort TEXT,                      -- reasoning effort if recorded
  profile TEXT,                     -- leave NULL
  version TEXT,                     -- harness CLI version
  t_start INTEGER NOT NULL,         -- first record, unix epoch MILLISECONDS UTC
  t_end INTEGER NOT NULL,           -- last record, unix ms UTC
  n_user INTEGER NOT NULL DEFAULT 0,       -- transcript prompt rows of kind typed|command|agent
  n_assistant INTEGER NOT NULL DEFAULT 0,  -- response rows
  n_tool INTEGER NOT NULL DEFAULT 0,
  n_tool_err INTEGER NOT NULL DEFAULT 0,
  tok_in INTEGER, tok_out INTEGER, tok_reason INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER,
  cost_usd REAL,
  n_compact INTEGER NOT NULL DEFAULT 0,    -- context compactions
  n_abort INTEGER NOT NULL DEFAULT 0,      -- user interrupts / aborted turns
  bytes INTEGER,                    -- uncompressed transcript bytes
  src_file TEXT,                    -- transcript file path
  PRIMARY KEY(harness, id)
);
CREATE TABLE prompt(
  harness TEXT NOT NULL, session_id TEXT, ts INTEGER NOT NULL, dir TEXT,
  kind TEXT NOT NULL,               -- 'typed' | 'command' | 'injected' | 'agent'
  text TEXT NOT NULL,               -- full text capped at 20000 chars
  chars INTEGER NOT NULL,           -- original length before the cap
  src TEXT NOT NULL                 -- 'history' | 'transcript'
);
CREATE TABLE tool_call(
  harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  tool TEXT NOT NULL,               -- native tool name as recorded
  ok INTEGER,                       -- 1 success, 0 error, NULL unknown
  arg TEXT,                         -- main argument, max 300 chars
  err TEXT                          -- first 200 chars of error text when ok=0
);
CREATE TABLE response(
  harness TEXT NOT NULL, session_id TEXT NOT NULL, ts INTEGER NOT NULL, dur_ms INTEGER,
  model TEXT, provider TEXT, effort TEXT,
  tok_in INTEGER, tok_out INTEGER, tok_reason INTEGER, tok_cache_read INTEGER, tok_cache_write INTEGER,
  cost_usd REAL, stop TEXT          -- stop/finish reason, or error name if the response failed
);
"""

# ---------------------------------------------------------------- helpers

def zstd_reader():
    """-> (name, opener) for *.zst here; opener(path) is a context manager giving the decompressed lines."""
    try:
        from compression import zstd  # Python 3.14+
        return 'compression.zstd', lambda path: zstd.open(path, 'rb')
    except ImportError:
        pass
    try:
        import zstandard
    except ImportError:
        pass
    else:
        @contextlib.contextmanager
        def with_module(path):
            with open(path, 'rb') as raw:
                stream = zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True)
                with io.BufferedReader(stream) as f:
                    yield f
        return 'zstandard', with_module
    exe = shutil.which('zstd')
    if exe:
        @contextlib.contextmanager
        def with_tool(path):
            proc = subprocess.Popen([exe, '-dcq', '--', path], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                yield proc.stdout
            finally:
                proc.stdout.close()
                status = proc.wait()
            if status:
                raise OSError('zstd exited with status %d' % status)
        return 'zstd tool', with_tool
    return None, None


ZSTD_NAME, ZSTD_OPEN = zstd_reader()


def open_rollout(path):
    return ZSTD_OPEN(path) if path.endswith('.zst') else open(path, 'rb')


RE_ISO = re.compile(r'^(\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$')


def parse_iso(s):
    """datetime.fromisoformat, plus the 'Z' suffix and odd fraction lengths that Python < 3.11 rejects."""
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        m = RE_ISO.match(s)
        if not m:
            raise
        base, frac, tz = m.groups()
        if tz == 'Z':
            tz = '+00:00'
        elif tz and ':' not in tz:
            tz = tz[:3] + ':' + tz[3:]
        return datetime.fromisoformat('%s.%s%s' % (base, (frac or '')[:6].ljust(6, '0'), tz or ''))


RE_UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
RE_ID_OAI = re.compile(r'^[a-z]+_[0-9a-f]{18}([0-9a-f]{8})')          # rs_/msg_/fc_/ctc_: server ids embed unix seconds
RE_ID_U7 = re.compile(r'^(?:[a-z]+_)?([0-9a-f]{8})-([0-9a-f]{4})-7')  # harness ids are UUIDv7 (unix ms)
RE_WALL = re.compile(r'Wall time:? ([0-9.]+) seconds')
RE_EXIT = re.compile(r'Process exited with code (-?\d+)')
RE_EXIT_HEAD = re.compile(r'^Exit code: (-?\d+)')
RE_SCRIPT = re.compile(r'^Script (completed|failed|running)')
RE_ERR_START = re.compile(
    r'^(?:[\w`\' ./:-]{0,60}? failed\b|failed to |unsupported call|unknown (?:field|agent_type)|aborted by user'
    r'|LSP diagnostics after editing|comment-checker found issues|Command blocked by'
    r'|timeout_ms must|agent type is currently not available|Provide either|Full-history forked agents'
    r'|cannot |`\w+` must|provide only one of|live agent path|agent_name `|image content omitted'
    r'|tool call error|user cancell|Computer Use server error|Error\b|error\b)')
RE_NESTED = re.compile(r'\btools\.([A-Za-z_][A-Za-z0-9_]*)\s*\(|\btools\[\s*["\']([^"\']+)["\']\s*\]\s*\(')
RE_PATCH_FILE = re.compile(r'\*\*\* (?:Add|Update|Delete) File: ([^\n\\"`\']+)')
RE_GUARDIAN_PARENT = re.compile(r'Reviewed Codex session id: ([0-9a-f]{8}-[0-9a-f-]{27})')
RE_INSTR_HEAD = re.compile(r'^# \S+ instructions')

# user-role message parts the human did not write (matched on the left-stripped text)
INJECTED_PREFIXES = (
    '<environment_context', '<recommended_plugins', '<subagent_notification', '<hook_prompt',
    '<codex_internal_context', '<goal_context', '<skill>', '<turn_aborted', '<user_action',
    '<user_instructions', '<send_user_message_question_reply', '<system', '<model_switch',
    '<permissions', '<collaboration_mode', '<skills_instructions', '<multi_agent', '<context_window',
    '<start-work-continuation', '<task_notification',
)
REAL_KINDS = ('user.text', 'user.image')
TYPED_ORIGINATORS = {'codex-tui', 'codex_cli_rs', 'codex_cli', 'Codex Desktop', 'codex_work_desktop',
                     'codex_vscode', 'codex-vscode', 'codex_ide'}
OUTPUT_ITEMS = {'reasoning', 'function_call', 'custom_tool_call', 'local_shell_call', 'web_search_call',
                'tool_search_call', 'image_generation_call'}
ARG_KEYS = ('cmd', 'command', 'path', 'file_path', 'filePath', 'uri', 'url', 'query', 'pattern', 'q',
            'objective', 'prompt', 'code', 'target', 'targets', 'chars', 'explanation', 'status', 'title',
            'name', 'cell_id')

_ts_cache = {}


def parse_ts(s):
    """ISO-8601 'Z' timestamp -> unix ms (None when unparseable)."""
    v = _ts_cache.get(s)
    if v is None:
        try:
            v = int(parse_iso(s).timestamp() * 1000)
        except (TypeError, ValueError):
            return None
        if len(_ts_cache) > 4096:
            _ts_cache.clear()
        _ts_cache[s] = v
    return v


def u7ms(u):
    try:
        return int(u[:8] + u[9:13], 16)
    except (TypeError, ValueError, IndexError):
        return None


def id_ts(item_id):
    """Timestamp embedded in an item id, unix ms (None when absent or out of range)."""
    if not isinstance(item_id, str):
        return None
    m = RE_ID_OAI.match(item_id)
    if m:
        ms = int(m.group(1), 16) * 1000
    else:
        m = RE_ID_U7.match(item_id)
        if not m:
            return None
        ms = int(m.group(1) + m.group(2), 16)
    return ms if MIN_MS <= ms < MAX_MS else None


def out_head(out):
    """Leading text of a tool output (string, content-part list, or legacy dict)."""
    if isinstance(out, str):
        return out[:1500]
    if isinstance(out, list):
        parts = []
        for x in out[:4]:
            if isinstance(x, dict) and isinstance(x.get('text'), str):
                parts.append(x['text'][:800])
        return '\n'.join(parts)
    if isinstance(out, dict):
        c = out.get('content')
        return c[:1500] if isinstance(c, str) else out_head(c)
    return ''


def judge_output(out):
    """-> (ok, dur_ms, err) from a tool output: exit code / script status / harness error strings."""
    head = out_head(out)
    dur = None
    m = RE_WALL.search(head, 0, 200)
    if m:
        try:
            dur = int(float(m.group(1)) * 1000)
        except ValueError:
            pass
    k = head.find('Output:\n', 0, 400)
    body = head[k + 8:].lstrip() if k >= 0 else head.lstrip()
    ok = 1
    if isinstance(out, dict) and isinstance(out.get('success'), bool):
        ok = 1 if out['success'] else 0
    m = RE_EXIT.search(head, 0, 400) or RE_EXIT_HEAD.match(head)
    if m:
        ok = 1 if m.group(1) == '0' else 0
    else:
        m = RE_SCRIPT.match(head)
        if m:
            ok = {'completed': 1, 'failed': 0, 'running': None}[m.group(1)]
        elif 'Process running with session' in head[:300]:
            ok = None
        elif ok:
            probe = body[24:] if body.startswith('[{"type":"text","text":"') else body
            if RE_ERR_START.match(probe):
                ok = 0
    return ok, dur, (body[:ERR_CAP] if ok == 0 else None)


def js_str_after(src, key):
    """Value of the first `key: "<string literal>"` in a JS snippet (None when not a literal)."""
    m = re.search(r'["\']?%s["\']?\s*:\s*' % key, src)
    if not m:
        return None
    j = m.end()
    if j >= len(src) or src[j] not in '"\'`':
        return None
    q = src[j]
    k = j + 1
    end = min(len(src), k + 1200)
    buf = []
    while k < end:
        c = src[k]
        if c == '\\' and k + 1 < len(src):
            nx = src[k + 1]
            buf.append({'n': '\n', 't': '\t', 'r': '\r'}.get(nx, nx))
            k += 2
            continue
        if c == q:
            break
        buf.append(c)
        k += 1
    return ''.join(buf)


def patch_files(text):
    files = []
    for m in RE_PATCH_FILE.finditer(text):
        p = m.group(1).strip()
        if p not in files:
            files.append(p)
            if len(files) >= 6:
                break
    return ', '.join(files) if files else None


def spawn_arg(agent_type, desc):
    desc = (desc or '').strip().split('\n', 1)[0]
    return '%s: %s' % (agent_type or 'default', desc)


def exec_arg(script):
    """Main argument of a code-mode `exec` call: '<nested tool(s)>: <its main argument>'."""
    names = []
    for m in RE_NESTED.finditer(script):
        n = m.group(1) or m.group(2)
        if n not in names:
            names.append(n)
            if len(names) >= 3:
                break
    main = None
    if 'exec_command' in names:
        main = js_str_after(script, 'cmd')
    if main is None and ('apply_patch' in names or '*** Begin Patch' in script):
        main = patch_files(script)
        if main and not names:
            names.append('apply_patch')
    if main is None and 'write_stdin' in names:
        main = js_str_after(script, 'chars')
    if main is None and any(n.endswith('spawn_agent') for n in names):
        main = spawn_arg(js_str_after(script, 'agent_type'),
                         js_str_after(script, 'task_name') or js_str_after(script, 'message'))
    if main is None:
        m = RE_NESTED.search(script)
        main = ' '.join(script[m.end() if m else 0:][:600].split())
    return ('%s: %s' % ('+'.join(names), main) if names else main)[:ARG_CAP]


def func_arg(name, raw):
    """Main argument of a function call from its JSON arguments string."""
    if isinstance(raw, str):
        try:
            a = json.loads(raw)
        except ValueError:
            return raw[:ARG_CAP]
    else:
        a = raw
    if not isinstance(a, dict):
        return None if a is None else str(a)[:ARG_CAP]
    v = None
    if name.endswith('spawn_agent'):
        v = spawn_arg(a.get('agent_type'), a.get('task_name') or a.get('message'))
    elif name.endswith(('send_message', 'followup_task', 'send_input')):
        v = '%s: %s' % (a.get('target'), a.get('message'))
    elif name == 'write_stdin':
        v = '%s: %s' % (a.get('session_id'), a.get('chars') or '')
    elif name == 'update_plan':
        plan = a.get('plan')
        v = a.get('explanation') or (plan[0].get('step') if isinstance(plan, list) and plan
                                     and isinstance(plan[0], dict) else None)
    elif name.endswith('web__run'):
        sq = a.get('search_query')
        if isinstance(sq, list) and sq and isinstance(sq[0], dict):
            v = sq[0].get('q')
    if v is None:
        for k in ARG_KEYS:
            if a.get(k) not in (None, '', []):
                v = a[k]
                break
    if v is None:
        v = json.dumps(a, ensure_ascii=False) if a else None
    elif isinstance(v, list):
        v = ' '.join(str(x) for x in v)
    elif not isinstance(v, str):
        v = json.dumps(v, ensure_ascii=False)
    return v[:ARG_CAP] if v else None


def classify_origin(meta):
    """-> (origin, parent_id, agent)"""
    src = meta.get('source')
    originator = meta.get('originator')
    sub = src.get('subagent') if isinstance(src, dict) else None
    parent = meta.get('parent_thread_id')
    agent = meta.get('agent_role')
    if sub is not None or parent or meta.get('thread_source') in ('subagent', 'guardian_review'):
        if isinstance(sub, dict):
            spawn = sub.get('thread_spawn')
            if isinstance(spawn, dict):
                parent = parent or spawn.get('parent_thread_id')
                agent = agent or spawn.get('agent_role')
            elif sub.get('other'):
                agent = agent or str(sub['other'])
        elif isinstance(sub, str):
            agent = agent or sub
        return 'subagent', parent, agent
    if originator == 'codex_exec' or src == 'exec':      # codex exec
        return 'dispatched', None, agent
    if src == 'mcp' or originator in ('codex_mcp_server', 'codex-mcp-server'):
        return 'dispatched', None, agent
    if originator in TYPED_ORIGINATORS:
        return 'typed', None, agent
    if originator:                                       # some other app-server client
        return 'dispatched', None, agent
    return 'unknown', None, agent


def usage_cols(u):
    """Codex usage dict -> disjoint (in, out, reason, cache_read, cache_write)."""
    inp = u.get('input_tokens') or 0
    cached = u.get('cached_input_tokens') or 0
    out = u.get('output_tokens') or 0
    reason = u.get('reasoning_output_tokens')
    cw = u.get('cache_write_input_tokens') or None
    if reason is None:
        return inp - cached, out, None, cached, cw
    return inp - cached, out - reason, reason, cached, cw


def usage_key(u):
    return (u.get('input_tokens') or 0, u.get('cached_input_tokens') or 0,
            u.get('output_tokens') or 0, u.get('reasoning_output_tokens') or 0)


# ---------------------------------------------------------------- rollout parser

def parse_rollout(path):
    """Parse one rollout file. Returns a dict with the session row parts and child rows."""
    fname_id = RE_UUID.findall(os.path.basename(path))
    sid = fname_id[-1] if fname_id else os.path.basename(path)
    meta = {}
    origin, parent_id, agent = 'unknown', None, None
    nbytes = n_rec = n_bad = 0

    prompts = []    # [ts, dir, kind, text, chars]
    tools = []      # [ts, dur, tool, ok, arg, err, flat]
    responses = []  # [ts, dur, model, effort, in, out, reason, cache_read, cache_write, stop, credited]
    calls = {}      # call_id -> tools index, awaiting first output
    open_exec = []  # tools indexes of code-mode exec calls awaiting output
    nested_fail = {}
    n_compact = n_abort = 0

    inherited = False
    sid_ms = None
    flat_s = None
    clock = 0
    t_min = t_max = None
    cwd = None
    model = effort = None
    ctx_models = Counter()
    ctx_efforts = Counter()

    # response assembly
    grp = None            # [start_ts, last_out_ts, n_tools, has_msg, flat]
    last_input_ts = None
    last_resp_empty = False
    seen_resp_ids = set()
    pending_tur = {}      # usage_key -> responses index (token_usage_record not yet seen in token_count)
    # cumulative-total check
    prev_total = None
    base_total = None
    expected = 0          # sum over counter segments of (final - base)
    has_tc = False
    guardian = False

    def emit_response(ts, usage, mdl, stop, credited):
        nonlocal grp, last_resp_empty
        dur = None
        if grp is not None:
            if usage is None or ts < grp[1]:
                ts = max(ts, grp[1]) if usage is not None else grp[1]
            d = ts - grp[0]
            if d > 0 or (d == 0 and not grp[4]):
                dur = d
            if stop is None:
                stop = 'tool_calls' if grp[2] else ('stop' if grp[3] else None)
        cols = usage_cols(usage) if usage is not None else (None, None, None, None, None)
        responses.append([ts, dur, mdl or model, effort, cols[0], cols[1], cols[2], cols[3], cols[4],
                          stop, credited])
        last_resp_empty = grp is None
        grp = None
        return len(responses) - 1

    with open_rollout(path) as f:
        for raw in f:
            nbytes += len(raw)
            try:
                o = json.loads(raw)
            except ValueError:
                n_bad += 1
                continue
            if not isinstance(o, dict):
                n_bad += 1
                continue
            n_rec += 1
            typ = o.get('type')
            pl = o.get('payload')
            if not isinstance(pl, dict):
                pl = {}
            pt = pl.get('type')
            ts_s = o.get('timestamp')
            ms = parse_ts(ts_s) if ts_s else None

            if typ == 'session_meta' and not meta:
                meta = pl
                sid = pl.get('id') or sid
                sid_ms = u7ms(sid) if RE_UUID.fullmatch(sid or '') else None
                cwd = pl.get('cwd')
                origin, parent_id, agent = classify_origin(pl)
                src = pl.get('source')
                guardian = isinstance(src, dict) and isinstance(src.get('subagent'), dict) \
                    and src['subagent'].get('other') == 'guardian'
                # a forked session starts with a copy of its parent's history
                inherited = bool(pl.get('forked_from_id')) and sid_ms is not None
                flat_s = ts_s
                mts = parse_ts(pl.get('timestamp')) if pl.get('timestamp') else None
                for v in (ms, mts):
                    if v is not None and MIN_MS <= v < MAX_MS:
                        t_min = v if t_min is None else min(t_min, v)
                        t_max = v if t_max is None else max(t_max, v)
                clock = ms or mts or 0
                continue

            if inherited:
                if typ == 'event_msg' and pt == 'task_started':
                    x = u7ms(pl.get('turn_id') or '') if RE_UUID.fullmatch(pl.get('turn_id') or '') else None
                    if x is not None and x >= sid_ms:
                        inherited = False
                if inherited:
                    if typ == 'event_msg' and pt == 'token_count' and isinstance(pl.get('info'), dict):
                        tot = pl['info'].get('total_token_usage') or {}
                        prev_total = base_total = tot.get('total_tokens')
                    elif typ == 'turn_context':
                        model = pl.get('model') or model
                        effort = pl.get('effort') or effort
                    continue
            md = o.get('metadata')
            if md and md.get('inherited_user_message'):
                continue

            # ---- effective timestamp (bulk-rewritten rollouts carry one flat timestamp)
            flat = ms is None or (ts_s == flat_s)
            if flat:
                hint = None
                if typ == 'response_item':
                    hint = id_ts(pl.get('id'))
                elif typ == 'event_msg':
                    if pt == 'task_started':
                        hint = pl.get('started_at')
                    elif pt in ('task_complete', 'turn_aborted'):
                        hint = pl.get('completed_at')
                    elif pt == 'item_completed':
                        it = pl.get('item')
                        hint = id_ts(it.get('id')) if isinstance(it, dict) else None
                    if isinstance(hint, (int, float)) and hint < 10 ** 11:
                        hint = int(hint * 1000)
                if isinstance(hint, int) and clock < hint < MAX_MS and hint >= (t_min or MIN_MS) - 86400000:
                    clock = hint
                ts = max(clock, ms or 0)
            else:
                ts = clock = ms
            if MIN_MS <= ts < MAX_MS:
                if t_min is None or ts < t_min:
                    t_min = ts
                if t_max is None or ts > t_max:
                    t_max = ts

            # ---- records
            if typ == 'response_item':
                if pt == 'message':
                    role = pl.get('role')
                    if role == 'assistant':
                        if grp is None:
                            grp = [last_input_ts if last_input_ts is not None else ts, ts, 0, True, flat]
                        else:
                            grp[1] = max(grp[1], ts)
                            grp[3] = True
                    elif role == 'user':
                        last_input_ts = ts
                        content = pl.get('content')
                        if isinstance(content, str):
                            content = [{'type': 'input_text', 'text': content}]
                        if not isinstance(content, list):
                            continue
                        kinds = (pl.get('internal_chat_message_metadata_passthrough') or {}).get('content_item_kinds')
                        if not isinstance(kinds, list) or len(kinds) != len(content):
                            kinds = None
                        real, inj, n_img = [], [], 0
                        for j, part in enumerate(content):
                            if not isinstance(part, dict):
                                continue
                            if part.get('type') != 'input_text':
                                n_img += part.get('type') == 'input_image'
                                continue
                            tx = part.get('text')
                            if not isinstance(tx, str):
                                continue
                            head = tx.lstrip()[:60]
                            if head.startswith(('<image name=', '</image>')):
                                continue
                            kd = kinds[j] if kinds else None
                            if head.startswith(INJECTED_PREFIXES) or RE_INSTR_HEAD.match(head):
                                inj.append(tx)
                            elif kd is not None and kd not in REAL_KINDS and kd != 'unknown':
                                inj.append(tx)
                            else:
                                real.append(tx)
                        if guardian and parent_id is None:
                            for tx in real:
                                m = RE_GUARDIAN_PARENT.search(tx)
                                if m:
                                    parent_id = m.group(1)
                                    break
                        if inj:
                            tx = '\n'.join(inj)
                            prompts.append([ts, cwd, 'injected', tx[:TEXT_CAP], len(tx)])
                        if real or (n_img and not inj):
                            tx = '\n'.join(real) if real else '[image]'
                            if origin in ('typed', 'unknown'):
                                kind = 'command' if tx.startswith('/') else 'typed'
                            else:
                                kind = 'agent'
                            prompts.append([ts, cwd, kind, tx[:TEXT_CAP], len(tx)])
                    continue
                if pt == 'agent_message':
                    last_input_ts = ts
                    author = pl.get('author') or ''
                    recipient = pl.get('recipient') or ''
                    parts = []
                    enc = False
                    for part in pl.get('content') or ():
                        if isinstance(part, dict):
                            if isinstance(part.get('text'), str):
                                parts.append(part['text'])
                            elif part.get('type') == 'encrypted_content':
                                enc = True
                    tx = '\n'.join(parts) + ('[encrypted payload]' if enc else '')
                    if author.startswith(recipient.rstrip('/') + '/'):
                        kind = 'injected'   # report/notification coming up from a child agent
                    else:
                        kind = 'agent'      # task or follow-up from the parent (or a peer) agent
                    prompts.append([ts, cwd, kind, tx[:TEXT_CAP], len(tx)])
                    continue
                if pt in OUTPUT_ITEMS:
                    if grp is None:
                        grp = [last_input_ts if last_input_ts is not None else ts, ts, 0, False, flat]
                    else:
                        grp[1] = max(grp[1], ts)
                    if pt == 'reasoning':
                        continue
                    grp[2] += 1
                    row = None
                    if pt == 'function_call':
                        ns = pl.get('namespace')
                        name = pl.get('name') or '?'
                        if ns:
                            name = ns.rstrip('_') + '__' + name
                        row = [ts, None, name, None, func_arg(name, pl.get('arguments')), None, flat]
                    elif pt == 'custom_tool_call':
                        name = pl.get('name') or '?'
                        inp = pl.get('input')
                        inp = inp if isinstance(inp, str) else json.dumps(inp, ensure_ascii=False)
                        if name == 'exec':
                            arg = exec_arg(inp)
                        elif name == 'apply_patch':
                            arg = (patch_files(inp) or inp)[:ARG_CAP]
                        else:
                            arg = inp[:ARG_CAP]
                        row = [ts, None, name, None, arg, None, flat]
                    elif pt == 'local_shell_call':
                        cmd = (pl.get('action') or {}).get('command')
                        arg = ' '.join(map(str, cmd)) if isinstance(cmd, list) else cmd
                        st = pl.get('status')
                        row = [ts, None, 'local_shell', None, (arg or '')[:ARG_CAP] or None, None, flat]
                    elif pt == 'web_search_call':
                        a = pl.get('action') or {}
                        q = a.get('query') or (a.get('queries') or [None])[0] or a.get('url') or a.get('pattern')
                        st = pl.get('status')
                        row = [ts, None, 'web_search', {'completed': 1, 'failed': 0}.get(st),
                               q[:ARG_CAP] if isinstance(q, str) else None, None, flat]
                    elif pt == 'tool_search_call':
                        a = pl.get('arguments')
                        q = a.get('query') if isinstance(a, dict) else a
                        row = [ts, None, 'tool_search', None, q[:ARG_CAP] if isinstance(q, str) else None,
                               None, flat]
                    elif pt == 'image_generation_call':
                        q = pl.get('revised_prompt')
                        row = [ts, None, 'image_generation', {'completed': 1, 'failed': 0}.get(pl.get('status')),
                               q[:ARG_CAP] if isinstance(q, str) else None, None, flat]
                    tools.append(row)
                    cid = pl.get('call_id')
                    if cid and pt not in ('web_search_call', 'image_generation_call'):
                        calls[cid] = len(tools) - 1
                        if pt == 'custom_tool_call' and row[2] == 'exec':
                            open_exec.append(len(tools) - 1)
                    continue
                if pt in ('function_call_output', 'custom_tool_call_output', 'local_shell_call_output',
                          'tool_search_output'):
                    last_input_ts = ts
                    cid = pl.get('call_id')
                    idx = calls.pop(cid, None)
                    if idx is None:
                        continue
                    row = tools[idx]
                    if pt == 'tool_search_output':
                        ok, dur, err = {'completed': 1, 'failed': 0}.get(pl.get('status')), None, None
                    else:
                        ok, dur, err = judge_output(pl.get('output'))
                    if idx in open_exec:
                        open_exec.remove(idx)
                        nf = nested_fail.pop(idx, None)
                        if nf is not None and ok == 1:
                            ok, err = 0, nf
                    if dur is None and not (row[6] and flat):
                        dur = max(0, ts - row[0])
                    row[1], row[3], row[5] = dur, ok, err
                    continue
                continue

            if typ == 'event_msg':
                if pt == 'token_count':
                    info = pl.get('info')
                    if not isinstance(info, dict):
                        continue
                    tot = info.get('total_token_usage') or {}
                    last = info.get('last_token_usage') or {}
                    total = tot.get('total_tokens')
                    if total is None:
                        continue
                    has_tc = True
                    last_sum = (last.get('input_tokens') or 0) + (last.get('output_tokens') or 0)
                    if prev_total is not None and total == prev_total:
                        continue                       # repeated event: same cumulative total
                    if prev_total is None or total < prev_total or (last_sum == total != prev_total + last_sum):
                        # first event, or the cumulative counter restarted (session resumed)
                        if prev_total is not None:
                            expected += prev_total - base_total
                        base_total = total - last_sum if total >= last_sum else total
                    prev_total = total
                    if not last_sum:
                        continue                       # total moved without a per-response usage
                    hit = pending_tur.pop(usage_key(last), None)
                    if hit is not None:
                        responses[hit][10] = True      # already stored from its token_usage_record
                    else:
                        emit_response(ts, last, None, None, True)
                    pending_tur.clear()
                    continue
                if pt == 'task_started':
                    last_input_ts = ts
                    continue
                if pt == 'turn_aborted':
                    n_abort += 1
                    if grp is not None:
                        emit_response(ts, None, None, 'aborted', False)
                    continue
                if pt == 'task_complete':
                    e = pl.get('error')
                    if e:
                        name = e.get('codex_error_info') if isinstance(e, dict) else None
                        if isinstance(name, dict):
                            name = next(iter(name), None)
                        emit_response(ts, None, None, str(name or 'error'), False)
                    elif grp is not None:
                        emit_response(ts, None, None, None, False)
                    continue
                if pt == 'item_completed':
                    it = pl.get('item')
                    if open_exec and isinstance(it, dict) and it.get('type') == 'CommandExecution':
                        ec = it.get('exit_code')
                        if (ec not in (None, 0)) or it.get('status') == 'failed':
                            out = it.get('aggregated_output')
                            nested_fail.setdefault(open_exec[-1], ('exit %s: %s' % (
                                ec, out.strip() if isinstance(out, str) else ''))[:ERR_CAP])
                    continue
                if pt == 'thread_settings_applied' and model is None:
                    s = pl.get('thread_settings') or {}
                    model = s.get('model')
                    effort = s.get('reasoning_effort')
                continue

            if typ == 'token_usage_record':
                u = pl.get('usage')
                if not isinstance(u, dict):
                    continue
                rid = pl.get('response_id')
                if rid:
                    if rid in seen_resp_ids:
                        continue
                    seen_resp_ids.add(rid)
                pending_tur[usage_key(u)] = emit_response(ts, u, pl.get('model'), None, False)
                continue
            if typ == 'turn_context':
                cwd = pl.get('cwd') or cwd
                model = pl.get('model') or model
                cm = pl.get('collaboration_mode')
                effort = pl.get('effort') or ((cm.get('settings') or {}).get('reasoning_effort')
                                              if isinstance(cm, dict) else None) or effort
                if model:
                    ctx_models[model] += 1
                if effort:
                    ctx_efforts[effort] += 1
                continue
            if typ == 'compacted':
                n_compact += 1
                last_input_ts = ts
                if last_resp_empty and responses and grp is None:
                    responses[-1][9] = 'compaction'
                continue

    if grp is not None:
        emit_response(grp[1], None, None, None, False)
    if prev_total is not None:
        expected += prev_total - base_total

    resp_models = Counter(r[2] for r in responses if r[2])
    resp_efforts = Counter(r[3] for r in responses if r[3])
    top = lambda c: c.most_common(1)[0][0] if c else None
    if t_min is None:
        t_min = t_max = clock if MIN_MS <= clock < MAX_MS else (sid_ms or MIN_MS)

    def tsum(col):
        vals = [r[col] for r in responses if r[col] is not None]
        return sum(vals) if vals else None

    def total(r):
        return sum(v or 0 for v in r[4:9])

    return {
        'id': sid, 'n_rec': n_rec, 'n_bad': n_bad, 'path': path,
        'session': [sid, parent_id, origin, meta.get('cwd'),
                    meta.get('agent_path') or meta.get('agent_nickname'), agent,
                    top(resp_models) or top(ctx_models), meta.get('model_provider'),
                    top(resp_efforts) or top(ctx_efforts), meta.get('cli_version'),
                    t_min, max(t_max, t_min),
                    sum(1 for p in prompts if p[2] != 'injected'), len(responses), len(tools),
                    sum(1 for t in tools if t[3] == 0),
                    tsum(4), tsum(5), tsum(6), tsum(7), tsum(8),
                    n_compact, n_abort, nbytes, path],
        'provider': meta.get('model_provider'),
        'prompts': prompts,
        'tools': [t[:6] for t in tools],
        'responses': [r[:10] for r in responses],
        # the rollout's own running token total, against what its response rows add up to
        'tokens_agree': (expected == sum(total(r) for r in responses if r[10])) if has_tc else None,
    }


def parse_safe(path):
    try:
        return parse_rollout(path)
    except Exception as e:  # count and exclude the file rather than abort the whole run
        return {'error': type(e).__name__, 'path': path}


# ---------------------------------------------------------------- main

def list_rollouts():
    """-> (rollout files, largest first; compressed ones among them; compressed ones nothing here can read)"""
    files = []
    n_zst = 0
    for d in ROLLOUT_DIRS:
        for root, _, names in os.walk(os.path.join(CODEX, d)):
            for n in names:
                if n.endswith('.jsonl.zst'):
                    n_zst += 1
                    if not ZSTD_OPEN:
                        continue
                elif not n.endswith('.jsonl'):
                    continue
                files.append(os.path.join(root, n))
    files.sort(key=lambda p: -os.path.getsize(p))
    return (files, n_zst, 0) if ZSTD_OPEN else (files, 0, n_zst)


def main():
    t0 = time.time()
    for suffix in ('', '-journal', '-wal', '-shm'):
        try:
            os.remove(OUT_DB + suffix)
        except FileNotFoundError:
            pass
    files, n_zst, n_unread = list_rollouts()
    if not files and not n_unread and not os.path.isfile(HISTORY):
        print('codex: skipped, no rollouts or history.jsonl in %s' % CODEX)
        return 0
    db = sqlite3.connect(OUT_DB)
    db.executescript('PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;' + DDL)

    per_id = Counter()
    for p in files:
        ids = RE_UUID.findall(os.path.basename(p))
        per_id[ids[-1] if ids else p] += 1

    sessions = {}     # id -> session list
    agree = Counter() # does the rollout's running token total match its response rows: True / False
    errors = Counter()
    held = defaultdict(list)   # ids present in more than one file: decide once all are parsed
    n_bad_lines = 0
    dup_dropped = []

    def store(r):
        sid = r['id']
        sessions[sid] = r['session']
        if r['tokens_agree'] is not None:
            agree[r['tokens_agree']] += 1
        prov = r['provider']
        db.executemany('INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)',
                       [(HARNESS, sid, p[0], p[1], p[2], p[3], p[4], 'transcript') for p in r['prompts']])
        db.executemany('INSERT INTO tool_call VALUES(?,?,?,?,?,?,?,?)',
                       [(HARNESS, sid, *t) for t in r['tools']])
        db.executemany('INSERT INTO response VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       [(HARNESS, sid, x[0], x[1], x[2], prov, x[3], x[4], x[5], x[6], x[7], x[8], None, x[9])
                        for x in r['responses']])

    with Pool(min(18, os.cpu_count() or 4)) as pool:
        for r in pool.imap_unordered(parse_safe, files, chunksize=2):
            if 'error' in r:
                errors[r['error']] += 1
                continue
            n_bad_lines += r['n_bad']
            ids = RE_UUID.findall(os.path.basename(r['path']))
            key = ids[-1] if ids else r['path']
            if per_id[key] > 1 or r['id'] in sessions or r['id'] in held:
                held[r['id']].append(r)
            else:
                store(r)
    for sid, rs in held.items():
        rs.sort(key=lambda r: -r['n_rec'])
        if sid in sessions:     # same id already stored from a differently named file
            dup_dropped += [r['path'] for r in rs]
            continue
        store(rs[0])
        dup_dropped += [r['path'] for r in rs[1:]]

    # parent chain -> root id (the highest known ancestor, even when its rollout is absent)
    def root_of(sid):
        seen = set()
        while sid in sessions and sessions[sid][1] and sid not in seen:
            seen.add(sid)
            sid = sessions[sid][1]
        return sid

    rows = []
    for sid, s in sessions.items():
        rows.append((HARNESS, s[0], s[1], root_of(sid), s[2], s[3], s[4], s[5], s[6], s[7], s[8], None, s[9],
                     s[10], s[11], s[12], s[13], s[14], s[15], s[16], s[17], s[18], s[19], s[20], None,
                     s[21], s[22], s[23], s[24]))
    db.executemany('INSERT INTO session VALUES(%s)' % ','.join('?' * 29), rows)

    # history.jsonl
    hrows = []
    if os.path.isfile(HISTORY):
        with open(HISTORY, 'rb') as f:
            for raw in f:
                if not raw.strip():
                    continue
                try:
                    o = json.loads(raw)
                    text = o['text']
                    ts = int(float(o['ts']) * 1000)
                except (ValueError, KeyError, TypeError):
                    continue
                if not isinstance(text, str):
                    continue
                sid = o.get('session_id')
                s = sessions.get(sid)
                kind = 'command' if text.startswith('/') else 'typed'
                hrows.append((HARNESS, sid, ts, s[3] if s else None, kind, text[:TEXT_CAP], len(text), 'history'))
    db.executemany('INSERT INTO prompt VALUES(?,?,?,?,?,?,?,?)', hrows)
    db.commit()

    # ---- summary and self-check
    one = lambda sql, *a: db.execute(sql, a).fetchone()[0]
    print('codex: %d rollout files%s, %d history lines in %.1fs'
          % (len(files), ' (%d compressed, read with %s)' % (n_zst, ZSTD_NAME) if n_zst else '',
             len(hrows), time.time() - t0))
    if n_unread:
        print('  %d compressed rollouts skipped: reading *.zst takes Python 3.14+, `pip install zstandard` '
              'or the zstd tool' % n_unread)
    print('  ' + '  '.join('%s %d' % (t, one('SELECT count(*) FROM %s' % t))
                           for t in ('session', 'prompt', 'tool_call', 'response')))
    print('  in %d: %d sessions started, %d history prompts' % (
        common.YEAR, one('SELECT count(*) FROM session WHERE t_start>=? AND t_start<?', common.Y0, common.Y1),
        one("SELECT count(*) FROM prompt WHERE src='history' AND ts>=? AND ts<?", common.Y0, common.Y1)))
    if agree:
        print("  response tokens add up to the rollout's own total in %d of %d sessions"
              % (agree[True], agree[True] + agree[False]))
    if errors or dup_dropped or n_bad_lines:
        print('  left out: files that failed to parse %d%s, files repeating a session id %d, unparseable lines %d'
              % (sum(errors.values()), ' (%s)' % ', '.join(sorted(errors)) if errors else '',
                 len(dup_dropped), n_bad_lines))
    failed = []
    if one('SELECT count(*) FROM session WHERE t_end < t_start'):
        failed.append('a session ends before it starts')
    if sum(one('SELECT count(*) FROM %s WHERE %s < ? OR %s >= ?' % (t, c, c), MIN_MS, MAX_MS)
           for t, c in (('session', 't_start'), ('session', 't_end'), ('prompt', 'ts'), ('tool_call', 'ts'),
                        ('response', 'ts'))):
        failed.append('timestamps before 2020 or in the future')
    if one("""SELECT count(*) FROM session s
        LEFT JOIN (SELECT session_id, count(*) n FROM prompt WHERE src='transcript'
                   AND kind IN ('typed','command','agent') GROUP BY 1) p ON p.session_id=s.id
        LEFT JOIN (SELECT session_id, count(*) n, sum(ok=0) e FROM tool_call GROUP BY 1) t ON t.session_id=s.id
        LEFT JOIN (SELECT session_id, count(*) n, sum(tok_in) a, sum(tok_out) b, sum(tok_reason) c,
                   sum(tok_cache_read) d, sum(tok_cache_write) e FROM response GROUP BY 1) r ON r.session_id=s.id
        WHERE s.n_user != coalesce(p.n,0) OR s.n_assistant != coalesce(r.n,0) OR s.n_tool != coalesce(t.n,0)
           OR s.n_tool_err != coalesce(t.e,0) OR s.tok_in IS NOT r.a OR s.tok_out IS NOT r.b
           OR s.tok_reason IS NOT r.c OR s.tok_cache_read IS NOT r.d OR s.tok_cache_write IS NOT r.e"""):
        failed.append('session counters differ from their rows')
    db.close()
    if failed:
        print('  warning, self-check failed: %s' % '; '.join(failed))
    print('  wrote %s' % OUT_DB)
    return 0


if __name__ == '__main__':
    sys.exit(main())
