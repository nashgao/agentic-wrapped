# agentic-wrapped

Your year with the coding agents, as a Wrapped-style deck.

It reads the sessions your coding agents already keep on your machine, counts what you and your agents did this year, and builds a deck of full-screen cards. It can also save every card as a picture sized for Instagram.

It reads fourteen tools: Claude Code, Codex, opencode, omp, Kimi Code and Antigravity have been run on real sessions. Gemini CLI, Copilot, Cursor, Cline, Roo Code, Kilo Code, Aider and Droid were written from each tool's published format and are waiting for someone who uses them. See [What it reads](#what-it-reads).

<p>
  <img src="examples/cover.png" width="270" alt="Cover card: 2026, with prompts per month coloured by the tool used most">
  <img src="examples/personality.png" width="270" alt="Personality card: The Night Dispatcher, with four figures behind the label">
  <img src="examples/biggest-hit.png" width="270" alt="Biggest hit card: the prompt that set off the most work">
</p>

## Run it

```sh
git clone https://github.com/nashgao/agentic-wrapped
cd agentic-wrapped
python3 run.py
```

It takes about a minute and opens `out/wrapped.html` in your browser. Move through the deck with the arrow keys.

You need Python 3.9 or newer and nothing else: there are no packages to install. It runs on macOS and Linux.

One exception: Codex compresses its older sessions with zstd. Python 3.14 reads those on its own. On an older Python, install the `zstd` command-line tool or run `pip install zstandard`; otherwise those sessions are skipped and the run says how many.

| Option | What it does |
|---|---|
| `--year 2025` | Wrap another year. The default is this year, or last year if you run it in January. |
| `--stills` | Also save every card as a picture (see below). |
| `--skip-ingest` | Reuse what was read last time and only redo the numbers and the deck. |
| `--no-open` | Don't open the deck in a browser at the end. |

## What it reads

A tool you don't use is skipped in one line, and a card with nothing to show is left out. A year with one tool and full transcripts gives about 14 cards; several tools give 15.

### Run on real sessions

| Tool | Where it looks | Moved by |
|---|---|---|
| Claude Code | `~/.claude` | `CLAUDE_CONFIG_DIR` |
| Codex | `~/.codex` | `CODEX_HOME` |
| opencode | `~/.local/share/opencode/opencode.db` | `XDG_DATA_HOME` |
| omp | `~/.omp` | Read from inside omp: see the top of `readers/omp.py`. |
| Kimi Code | `~/.kimi-code`, and `~/.kimi` from version 1 | `KIMI_CODE_HOME`, `KIMI_SHARE_DIR` |
| Antigravity, the `agy` command line | `~/.gemini/antigravity-cli` | |

Antigravity has only been run on two conversations.

### Not yet run on a real machine

These readers follow each tool's own source code or documentation, and each has a test built from that description. None has seen a real session, so the numbers for these tools may be wrong.

| Tool | Where it looks | What you will not get |
|---|---|---|
| Gemini CLI | `~/.gemini/tmp`, moved by `GEMINI_CLI_HOME` | Sessions older than 30 days, which the tool deletes unless you raised its retention. |
| GitHub Copilot | The CLI's `~/.copilot` (`COPILOT_HOME`), and the chat sessions of VS Code, VS Code Insiders and VSCodium | Token counts from older versions of VS Code, which did not record them. |
| Cursor | The editor's `state.vscdb`, and `~/.cursor` for its command line | Tokens and spend. Cursor keeps no token counts on disk. |
| Cline | `~/.cline` (`CLINE_DIR`), and the extension's storage in VS Code and its relatives | Whether an older-version tool call worked, and how long it took. |
| Roo Code | The extension's storage in VS Code and its relatives | The same. |
| Kilo Code | `~/.local/share/kilo/kilo.db` (`KILO_DB`), and the old extension's storage | |
| Aider | `.aider.chat.history.md` in each project. It searches your home folder six levels deep, and only if `~/.aider` exists. `AIDER_PROJECTS` names other folders. | Tool calls, beyond edits, commits and shell commands. Token counts are as rounded as Aider prints them. |
| Droid | `~/.factory/sessions` | Tokens per reply. Droid keeps one total per session. |

If you use one of these, tell me how it went. Each reader prints a few lines of counts as it runs and never any prompt text, so those lines are safe to paste into an issue. Say whether the counts look right.

A reader that fails is skipped and named at the end of the run. The rest of the deck is still built.

### Cannot be read

- **Windsurf** encrypts its conversations on disk.
- **Antigravity's desktop app** encrypted its conversations before version 2. Newer ones are read only when the app has written a transcript log.
- **Amp** keeps conversations on its servers, not on your machine.

It also runs `git log` in the repositories your agents worked in, to count your commits.

## Pictures for Instagram

`python3 run.py --stills` saves every card twice under `out/instagram/`:

- `post/` at 1080×1350, for a feed post
- `story/` at 1080×1920, for stories, with the top and bottom kept clear of Instagram's own controls

This needs the headless Chrome that Playwright installs:

```sh
npx playwright install chromium-headless-shell
```

If you have that binary somewhere else, point `HEADLESS_SHELL` at it.

## Privacy

- Everything is read and written on your machine. Nothing is uploaded.
- One file is downloaded: a public list of model prices from models.dev, and only if opencode has not already cached it. Without it the deck still builds, normally without the spend card.
- Everything it makes goes in `out/`, which git ignores. That folder holds every prompt you typed, so don't share it.
- The deck quotes you. Your most repeated prompts, and the one that set off the most work, appear word for word. Read the cards before you post them.

## Good to know

- **Claude Code deletes transcripts after 30 days** unless you raise [`cleanupPeriodDays`](https://code.claude.com/docs/en/settings-reference#cleanupperioddays). Your prompts are still counted, because they are kept in a separate history file, but what the agent did is only known for transcripts that still exist. Raise the setting now if you want next year's deck to cover the whole year.
- **Dollars are list price**: tokens multiplied by public API prices. That is not what you were billed, least of all on a subscription. Models with no public price are left out of the total, and the spend card is dropped when fewer than 80% of your tokens have a price.
- **Commits count as yours** when the author matches a git name or email configured on this machine. Stashes are not counted, and a commit held by two clones counts once.
- **Prompts are the ones you typed.** Text that a tool or plugin injects on your behalf is filtered out where it can be recognised; an unusual plugin may slip through.
- **Two more cards**, the mix of work and the mood by hour, need a model to read your prompts. That step is not automated here. If you produce `out/labels.json` yourself, in the format described in `labels()` in `metrics.py`, the two cards appear.
- **It has been tested on one machine**: macOS, Python 3.9 and 3.15, one person's transcripts. If it trips on yours, open an issue with the traceback.
- **Gemini CLI deletes sessions after 30 days** too, unless you change `general.sessionRetention` in its settings.

## How it works

| Step | Script | Writes |
|---|---|---|
| Read each tool's sessions | `readers/<tool>.py`, one per tool | `out/src_*.sqlite` |
| Merge them, map sessions to projects, load commits, look up prices | `build.py` | `out/data.sqlite` |
| Count the year | `metrics.py` | `out/metrics.json` |
| Draw the deck and the pictures | `wrapped.py` | `out/wrapped.html`, `out/instagram/` |

`run.py` runs them in order and `common.py` holds the year and the output folder. Each script also runs on its own; a reader runs as `python3 -m readers.kimi`. To change the look, edit `tokens.css`: it holds the colours, type and spacing.

To add a tool, see the top of `readers/__init__.py`. The reader tests run with `python3 -m unittest discover -s tests -t .`: each builds a small made-up home folder in the tool's format and checks what the reader makes of it.

## Licence

MIT. Not affiliated with Spotify; the format is a nod to Wrapped.
