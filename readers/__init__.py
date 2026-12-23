"""One module per tool. Each reads what that tool left on this machine and writes out/src_<tool>.sqlite.

A reader is started by run.py as `python3 -m readers.<tool>` and never writes to the tool's own folders.

What every reader does:
  - fills the four tables in common.UNIFIED, through `db = common.fresh("<tool>")`
  - when the tool has left nothing here, calls `common.skipped("<tool>", why)`: one line, no output, exit 0
  - leaves out a file it cannot parse and counts it, rather than stopping
  - prints counts only, never the text of a prompt

To add a tool: write readers/<tool>.py, add it to READERS in run.py and its name to NAMES in common.py, and
give it a test in tests/ that builds a small made-up home folder in the tool's format.
"""
