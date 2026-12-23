"""Aider: the chat history and the input history it keeps in each project folder.

Nothing here comes from a real machine. The samples are written the way Aider's own code writes them (the
helpers below copy its writers) and after the one real chat history in Aider's repository:
https://github.com/Aider-AI/aider/blob/main/tests/fixtures/chat-history.md
"""
import os
import shutil
import unittest

from tests import ReaderCase, ms, put

CHAT = ".aider.chat.history.md"
INPUT = ".aider.input.history"
APP = "code/app"


def header(stamp):
    # https://github.com/Aider-AI/aider/blob/main/aider/io.py  InputOutput.__init__:
    #   self.append_chat_history(f"\n# aider chat started at {current_time}\n\n")
    return "\n# aider chat started at %s\n\n" % stamp


def said(*lines):
    # io.py tool_output -> append_chat_history(hist, linebreak=True, blockquote=True): "> " + text + "  \n".
    # A text of several lines keeps its own line breaks, so only its first line gets the "> ".
    return "".join("> %s  \n" % line for line in lines)


def asked(text):
    # io.py user_input: every line of the prompt after "#### ", lines joined with two spaces and a newline,
    # the whole ended the same way; an empty prompt is written as "<blank>"
    hist = "\n#### " + "  \n#### ".join(text.splitlines() or ["<blank>"])
    return hist.rstrip() + "  \n"


def reply(text):
    # io.py ai_output: "\n" + content.strip() + "\n\n"
    return "\n" + text.strip() + "\n\n"


def entry(stamp, text):
    # https://github.com/prompt-toolkit/python-prompt-toolkit/blob/main/src/prompt_toolkit/history.py
    # FileHistory.store_string: "\n# <datetime.datetime.now()>\n", then "+<line>\n" for every line
    return "\n# %s\n" % stamp + "".join("+%s\n" % line for line in text.split("\n"))


def announced(launch="/usr/local/bin/aider", version="0.86.1",
              model="Main model: anthropic/claude-sonnet-4-5 with diff edit format, infinite output", *more):
    # https://github.com/Aider-AI/aider/blob/main/aider/main.py  io.tool_output(" ".join(sys.argv), log_only=True)
    # https://github.com/Aider-AI/aider/blob/main/aider/coders/base_coder.py  Coder.get_announcements
    return said(launch, "Aider v" + version, model, *more, "Git repo: .git with 12 files",
                "Repo-map: using 4096 tokens, auto refresh")


def one_prompt(stamp, text="add a test", tokens="Tokens: 2.3k sent, 120 received."):
    return header(stamp) + announced() + asked(text) + reply("Done.") + said(tokens)


class Aider(ReaderCase):
    def setUp(self):
        super().setUp()
        os.makedirs(os.path.join(self.home, ".aider"))  # Aider makes it on its first run: analytics.py, main.py
        self.app = os.path.join(self.home, APP)

    def test_a_typed_session_with_an_edit_a_commit_a_command_and_a_failed_edit(self):
        t = ms("2026-03-05 10:00:00")
        put(self.home, f"{APP}/{CHAT}", (
            header("2026-03-05 10:00:00")
            + announced("/usr/local/bin/aider a.py", "0.86.1",
                        "Main model: anthropic/claude-sonnet-4-5 with diff edit format, infinite output",
                        "Weak model: anthropic/claude-haiku-4-5")
            + said("Added a.py to the chat.")
            + asked("rename foo to bar")
            + reply("I will rename it.\n\na.py\n```python\n<<<<<<< SEARCH\ndef foo():\n=======\ndef bar():\n"
                    ">>>>>>> REPLACE\n```\n\n```bash\nmake test\n```")
            # base_coder.py calculate_and_show_tokens_and_cost, apply_updates; repo.py GitRepo.commit;
            # base_coder.py handle_shell_commands with io.py confirm_ask
            + said("Tokens: 4.2k sent, 1.1k received. Cost: $0.02 message, $0.02 session.",
                   "Applied edit to a.py",
                   "Commit 1a2b3c4 refactor: rename foo to bar",
                   "make test",
                   "Run shell command? (Y)es/(N)o/(D)on't ask again [Yes]: y",
                   "Running make test")
            + asked("/add b.py")
            + said("Added b.py to the chat")
            + asked("fix the test\n\nit fails on empty input")
            + reply("Like this:\n\nb.py\n```python\n<<<<<<< SEARCH\nnothing like the file\n=======\nx\n>>>>>>> REPLACE\n```")
            + said("Tokens: 5.0k sent, 320 received. Cost: $0.02 message, $0.04 session.",
                   "The LLM did not conform to the edit format.",
                   "https://aider.chat/docs/troubleshooting/edit-errors.html")))
        # the answer typed at the confirmation and the command Aider ran are in the input history too
        put(self.home, f"{APP}/{INPUT}", (
            entry("2026-03-05 10:00:05.250000", "rename foo to bar")
            + entry("2026-03-05 10:00:40.000000", "y")
            + entry("2026-03-05 10:00:40.100000", "/run make test")
            + entry("2026-03-05 10:02:00.500000", "/add b.py")
            + entry("2026-03-05 10:03:10", "fix the test\n\nit fails on empty input")))

        db, printed = self.read("aider")
        self.assertEqual(
            self.rows(db, "select origin, parent_id, id = root_id, dir, model, version, t_start, t_end, n_user, "
                          "n_assistant, n_tool, n_tool_err, tok_in, tok_out, tok_cache_read, cost_usd from session"),
            [("typed", None, 1, self.app, "anthropic/claude-sonnet-4-5", "0.86.1", t, t + 190000, 3, 2, 4, 1,
              9200, 1420, None, 0.04)])
        self.assertRegex(self.rows(db, "select id from session")[0][0], r"^[0-9a-f]{12}-20260305T100000$")
        self.assertEqual(self.rows(db, "select kind, text, chars, ts, dir, src from prompt order by ts"),
                         [("typed", "rename foo to bar", 17, t + 5250, self.app, "transcript"),
                          ("command", "/add b.py", 9, t + 120500, self.app, "transcript"),
                          ("typed", "fix the test\n\nit fails on empty input", 37, t + 190000, self.app, "transcript")])
        # no call has a time of its own: each has the time of the prompt it follows
        self.assertEqual(self.rows(db, "select tool, ok, arg, err, ts, dur_ms from tool_call order by rowid"),
                         [("edit", 1, "a.py", None, t + 5250, None),
                          ("commit", 1, "1a2b3c4 refactor: rename foo to bar", None, t + 5250, None),
                          ("run", None, "make test", None, t + 5250, None),
                          ("edit", 0, None, "The LLM did not conform to the edit format.", t + 190000, None)])
        self.assertEqual(self.rows(db, "select model, provider, tok_in, tok_out, tok_reason, tok_cache_read, "
                                       "tok_cache_write, cost_usd, ts from response order by rowid"),
                         [("anthropic/claude-sonnet-4-5", None, 4200, 1100, None, None, None, 0.02, t + 5250),
                          ("anthropic/claude-sonnet-4-5", None, 5000, 320, None, None, None, 0.02, t + 190000)])
        self.assertIn("their input history entry 3, the entry of the same line before them 0, "
                      "the start of their run 0", printed)
        self.assertNotIn(self.app, printed)
        self.assertNotIn("rename foo", printed)

    def test_the_token_line_of_every_aider_version(self):
        put(self.home, f"{APP}/{CHAT}", (
            # before 0.47: https://github.com/Aider-AI/aider/blob/v0.40.0/aider/coders/base_coder.py
            #   f"{prompt_tokens} prompt tokens, {completion_tokens} completion tokens" + f", ${cost:.6f} cost"
            header("2024-06-01 09:00:00")
            + said("Aider v0.40.0", "Models: gpt-4o with diff edit format, weak model gpt-3.5-turbo")
            + asked("one") + reply("ok") + said("1234 prompt tokens, 56 completion tokens, $0.012340 cost")
            # 0.47 to 0.51, exact numbers: https://github.com/Aider-AI/aider/blob/v0.48.0/aider/coders/base_coder.py
            + header("2024-08-01 09:00:00")
            + said("Aider v0.48.0", "Model: deepseek/deepseek-coder with diff edit format")
            + asked("two") + reply("ok") + said("Tokens: 1,234 sent, 567 received. Cost: $0.01 request, $0.05 session.")
            # 0.51 to 0.60: `sent` is the provider's count with the cache figures added once each
            # https://github.com/Aider-AI/aider/blob/v0.60.0/aider/coders/base_coder.py
            + header("2024-10-20 09:00:00")
            + said("Aider v0.60.0", "Main model: claude-3-5-sonnet-20241022 with diff edit format, prompt cache",
                   "Weak model: claude-3-5-haiku-20241022")
            + asked("three") + reply("ok")
            + "> Tokens: 13k sent, 11k cache write, 1.3k cache hit, 105 received.\nCost: $0.05 message, $0.05 session.  \n"
            # today: Aider adds the write figure to a provider count that litellm has already put both into
            # https://github.com/Aider-AI/aider/blob/main/aider/coders/base_coder.py
            # https://github.com/BerriAI/litellm/blob/main/litellm/llms/anthropic/chat/transformation.py
            + header("2026-02-01 09:00:00")
            + said("Aider v0.86.1", "Main model: openai/gpt-5 with diff edit format, reasoning high",
                   "Weak model: openai/gpt-5-mini")
            + asked("four") + reply("ok")
            # with both cache figures the cost goes on a line of its own, as in Aider's chat-history.md
            + "> Tokens: 30k sent, 13k cache write, 1.6k cache hit, 133 received.\nCost: $0.05 message, $0.05 session.  \n"
            + asked("five") + reply("ok")
            + said("Tokens: 2.3k sent, 120 received.")  # a model Aider has no price for
            + asked("six") + reply("ok")
            # figures that cannot be inside `sent`, as a development build printed them in chat-history.md
            + said("Tokens: 194 sent, 9,474 cache hit, 7 received. Cost: $0.00029 message, $0.05 session.")))

        db, _ = self.read("aider")
        self.assertEqual(self.rows(db, "select model, effort, tok_in, tok_out, tok_cache_read, tok_cache_write, cost_usd "
                                       "from response order by rowid"),
                         [("gpt-4o", None, 1234, 56, None, None, 0.01234),
                          ("deepseek/deepseek-coder", None, 1234, 567, None, None, 0.01),
                          ("claude-3-5-sonnet-20241022", None, 700, 105, 1300, 11000, 0.05),
                          ("openai/gpt-5", "high", 2400, 133, 1600, 13000, 0.05),
                          ("openai/gpt-5", "high", 2300, 120, None, None, None),
                          ("openai/gpt-5", "high", 194, 7, 9474, None, 0.00029)])
        self.assertEqual(self.rows(db, "select version, model, effort, tok_in, tok_cache_read, cost_usd, t_start "
                                       "from session order by t_start"),
                         [("0.40.0", "gpt-4o", None, 1234, None, 0.01234, ms("2024-06-01 09:00:00")),
                          ("0.48.0", "deepseek/deepseek-coder", None, 1234, None, 0.01, ms("2024-08-01 09:00:00")),
                          ("0.60.0", "claude-3-5-sonnet-20241022", None, 700, 1300, 0.05, ms("2024-10-20 09:00:00")),
                          ("0.86.1", "openai/gpt-5", "high", 4894, 11074, 0.05029, ms("2026-02-01 09:00:00"))])

    def test_text_that_aider_wrote_as_a_prompt_is_not_typed(self):
        t = ms("2026-04-02 14:00:00")
        plan = "Move the parser into parser.py.\n\n1. Create parser.py\n2. Import it from main.py"
        lint = "# Fix any errors below, if possible.\n\n## Running: flake8 x.py\n\nx.py:3:1: F401 'os' imported but unused"
        docs = ("# Question: how do I undo\n\n# Relevant docs:\n\n<doc from_url=\"https://aider.chat/docs/git.html\">\n"
                "Use /undo\n</doc>\n\n\n# Announcement lines from when this session of aider was launched:\n\nAider v0.86.1")
        skip_all = "Run shell command? (Y)es/(N)o/(S)kip all/(D)on't ask again [Yes]: skip"
        put(self.home, f"{APP}/{CHAT}", (
            header("2026-04-02 14:00:00")
            + announced("/usr/local/bin/aider --architect", "0.86.1",
                        "Main model: openai/o3 with architect edit format, reasoning high",
                        "Editor model: openai/gpt-4.1 with editor-diff edit format", "Weak model: openai/gpt-4.1-mini")
            + asked("split the module in two")
            + reply(plan)
            + said("Tokens: 3.1k sent, 250 received. Cost: $0.01 message, $0.01 session.")
            # https://github.com/Aider-AI/aider/blob/main/aider/coders/architect_coder.py
            #   editor_coder.run(with_message=content, preproc=False) -> Coder.run -> io.user_input(with_message)
            + asked(plan)
            + reply("parser.py\n```python\n<<<<<<< SEARCH\n=======\nimport re\n>>>>>>> REPLACE\n```")
            + said("Tokens: 1.9k sent, 400 received. Cost: $0.0040 message, $0.01 session.",
                   "Applied edit to parser.py", "Commit 2b3c4d5 refactor: move the parser")
            # https://github.com/Aider-AI/aider/blob/main/aider/commands.py  _generic_chat_command:
            #   coder.run(user_msg) writes the question again, without the command
            + asked("/ask why two files")
            + asked("why two files")
            + reply("Smaller files are easier to read.\n\n#### Summary\n\nTwo files.")  # a heading, not a prompt
            + said("Tokens: 2.0k sent, 90 received. Cost: $0.0050 message, $0.02 session.")
            + asked("")  # Enter on an empty line
            # commands.py cmd_lint: lint_coder.run(errors); the text is from aider/linter.py Linter.lint
            + asked("/lint")
            + said("x.py:3:1: F401 'os' imported but unused", "Fix lint errors in x.py? (Y)es/(N)o [Yes]: y")
            + asked(lint)
            + reply("x.py\n```python\n<<<<<<< SEARCH\nimport os\n=======\n>>>>>>> REPLACE\n```")
            + said("Tokens: 1.2k sent, 60 received. Cost: $0.0030 message, $0.02 session.", "Applied edit to x.py")
            # commands.py cmd_help: coder.run(user_msg, preproc=False); the text is from aider/help.py Help.ask
            + asked("/help how do I undo")
            + asked(docs)
            + reply("Use /undo.")
            + said("Tokens: 1.5k sent, 12 received. Cost: $0.0030 message, $0.03 session.")
            # io.py confirm_ask, a group whose answer was already given: self.user_input(f"{question}{res}")
            + asked(skip_all)
            + said("Run shell command? (Y)es/(N)o/(S)kip all/(D)on't ask again [Yes]: s")))
        put(self.home, f"{APP}/{INPUT}", (
            entry("2026-04-02 14:01:00.000000", "split the module in two")
            + entry("2026-04-02 14:05:00.000000", "/ask why two files")
            + entry("2026-04-02 14:06:00.000000", "/lint")
            + entry("2026-04-02 14:07:00.000000", "/help how do I undo")))

        db, printed = self.read("aider")
        self.assertEqual(self.rows(db, "select kind, text, ts from prompt order by rowid"),
                         [("typed", "split the module in two", t + 60000),
                          ("agent", plan, t + 60000),
                          ("command", "/ask why two files", t + 300000),
                          ("command", "/lint", t + 360000),
                          ("injected", lint, t + 360000),
                          ("command", "/help how do I undo", t + 420000),
                          ("injected", docs, t + 420000),
                          ("injected", skip_all, t + 420000)])
        # the architect's plan is answered by the editor model
        self.assertEqual(self.rows(db, "select model, effort, tok_in, ts from response order by rowid"),
                         [("openai/o3", "high", 3100, t + 60000), ("openai/gpt-4.1", None, 1900, t + 60000),
                          ("openai/o3", "high", 2000, t + 300000), ("openai/o3", "high", 1200, t + 360000),
                          ("openai/o3", "high", 1500, t + 420000)])
        self.assertEqual(self.rows(db, "select origin, model, effort, n_user, n_assistant, n_tool, t_end from session"),
                         [("typed", "openai/o3", "high", 5, 5, 3, t + 420000)])
        self.assertIn("empty prompts 1, prompts a command wrote a second time 1", printed)
        self.assertIn("without the two closing spaces, read as reply text: 1", printed)

    def test_a_prompt_given_on_the_command_line_is_not_typed(self):
        put(self.home, f"{APP}/{CHAT}", (
            # main.py: `aider --message` adds the message to the input history, runs it and exits
            header("2026-04-01 09:00:00")
            + announced("/usr/local/bin/aider --yes-always --message add a docstring to main")
            + asked("add a docstring to main") + reply("Done.")
            + said("Tokens: 2.3k sent, 120 received.", "Applied edit to main.py")
            + header("2026-04-01 09:30:00")
            + announced("/usr/bin/python3 -m aider --model sonnet")
            + asked("hello") + reply("Hi.") + said("Tokens: 2.3k sent, 3 received.")
            + header("2026-04-01 10:00:00")
            + announced("/usr/local/bin/aider --message-file task.md")
            + asked("do what the file says") + reply("Done.") + said("Tokens: 2.3k sent, 3 received.")))
        put(self.home, f"{APP}/{INPUT}", (entry("2026-04-01 09:00:01.000000", "add a docstring to main")
                                          + entry("2026-04-01 09:30:20.000000", "hello")))
        db, printed = self.read("aider")
        self.assertEqual(self.rows(db, "select s.origin, p.kind, p.text, p.ts from session s join prompt p "
                                       "on p.session_id = s.id order by s.t_start"),
                         [("dispatched", "agent", "add a docstring to main", ms("2026-04-01 09:00:01")),
                          ("typed", "typed", "hello", ms("2026-04-01 09:30:20")),
                          ("dispatched", "agent", "do what the file says", ms("2026-04-01 10:00:00"))])
        self.assertIn("in 2026: 3 sessions started (typed 1, dispatched 2), 1 prompts typed", printed)

    def test_where_each_prompt_gets_its_time(self):
        morning, noon = ms("2026-05-01 08:00:00"), ms("2026-05-01 12:00:00")
        put(self.home, f"{APP}/{CHAT}", (
            header("2026-05-01 08:00:00") + announced()
            + asked("/undo") + said("Removed: 1a2b3c4 a commit")
            + asked("/undo") + said("Removed: 0a1b2c3 the commit before")
            + asked("fix it") + reply("ok") + said("Tokens: 2.0k sent, 5 received.", "Running pytest")
            + asked("/undo")
            + asked("line one\nline two")
            + asked("go")
            + header("2026-05-01 12:00:00") + announced()
            + asked("go")
            + asked("never recorded") + reply("ok") + said("Tokens: 2.0k sent, 5 received.", "Applied edit to a.py")))
        put(self.home, f"{APP}/{INPUT}", (
            # https://github.com/prompt-toolkit/python-prompt-toolkit/blob/main/src/prompt_toolkit/buffer.py
            # Buffer.append_to_history stores nothing for a line equal to the last one: one "/undo" for two
            entry("2026-05-01 08:01:00.000000", "/undo")
            + entry("2026-05-01 08:03:00.000000", "fix it")
            + entry("2026-05-01 08:03:30.000000", "y")
            + entry("2026-05-01 08:03:31.000000", "/run pytest")
            + entry("2026-05-01 08:05:00.000000", "/undo")
            # io.py get_input: a prompt between "{" and "}" is entered, and stored, one line at a time
            + entry("2026-05-01 08:06:00.000000", "{")
            + entry("2026-05-01 08:06:01.000000", "line one")
            + entry("2026-05-01 08:06:02.000000", "line two")
            + entry("2026-05-01 08:06:03.000000", "}")
            + entry("2026-05-01 12:00:10.000000", "go")))

        db, printed = self.read("aider")
        self.assertEqual(self.rows(db, "select text, ts - ? from prompt where ts < ? order by rowid", morning, noon),
                         [("/undo", 60000), ("/undo", 60000), ("fix it", 180000), ("/undo", 300000),
                          ("line one\nline two", 363000),
                          ("go", 0)])  # its entry is not before the next run's header: not this run's
        self.assertEqual(self.rows(db, "select text, ts - ? from prompt where ts >= ? order by rowid", noon, noon),
                         [("go", 10000), ("never recorded", 0)])
        self.assertEqual(self.rows(db, "select tool, ts from tool_call order by rowid"),
                         [("run", morning + 180000), ("edit", noon)])
        self.assertEqual(self.rows(db, "select ts from response order by rowid"), [(morning + 180000,), (noon,)])
        self.assertEqual(self.rows(db, "select t_start, t_end from session order by t_start"),
                         [(morning, morning + 363000), (noon, noon + 10000)])
        self.assertIn("their input history entry 5, the entry of the same line before them 1, "
                      "the start of their run 2", printed)

    def test_a_session_is_counted_once(self):
        first = one_prompt("2026-06-01 09:00:00", "add a test")
        put(self.home, f"{APP}/{CHAT}", first + one_prompt("2026-06-02 09:00:00", "and another")
            + one_prompt("2026-06-02 09:00:00", "started in the same second"))
        put(self.home, "backup/app copy/" + CHAT, first)  # the folder as it was copied after the first run
        both = os.pathsep.join([self.app, os.path.join(self.home, "code"), os.path.join(self.home, "backup")])
        db, printed = self.read("aider", env={"AIDER_PROJECTS": both})
        self.assertEqual(self.rows(db, "select p.text, s.dir from session s join prompt p on p.session_id = s.id "
                                       "order by p.rowid"),
                         [("add a test", self.app), ("and another", self.app),
                          ("started in the same second", self.app)])
        ids = self.rows(db, "select id from session order by rowid")
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(ids[1][0] + "-2", ids[2][0])
        self.assertEqual(self.rows(db, "select count(*) from response"), [(3,)])
        self.assertIn("aider: 2 chat history files in the AIDER_PROJECTS folders", printed)
        self.assertIn("copies of a run already read 1", printed)
        again, _ = self.read("aider", env={"AIDER_PROJECTS": both})
        self.assertEqual(self.rows(again, "select id from session order by rowid"), ids)

    def test_where_it_looks(self):
        for folder, text in (
                (APP, "found"),
                (f"{APP}/vendored/tool", "below a project"),
                ("a/b/c/d/e/six", "six folders down"),
                ("a/b/c/d/e/f/seven", "seven folders down"),
                (".config/proj", "in a hidden folder"),
                ("code/web/node_modules/pkg", "in node_modules"),
                ("Library/proj", "in Library")):
            put(self.home, f"{folder}/{CHAT}", one_prompt("2026-07-01 09:00:00", text))
        db, printed = self.read("aider")
        self.assertEqual(self.rows(db, "select text from prompt order by text"), [("found",), ("six folders down",)])
        self.assertIn("aider: 2 chat history files in the home folder", printed)

        # a folder that is named is searched whatever it is called, and nothing else is
        db, _ = self.read("aider", env={"AIDER_PROJECTS": os.path.join(self.home, ".config")})
        self.assertEqual(self.rows(db, "select text, dir from prompt"),
                         [("in a hidden folder", os.path.join(self.home, ".config/proj"))])

        # without ~/.aider Aider has never run here: the home folder is not searched
        os.rmdir(os.path.join(self.home, ".aider"))
        db, printed = self.read("aider")
        self.assertIsNone(db)
        self.assertIn("Aider: skipped, no %s" % os.path.join(self.home, ".aider"), printed)

    def test_history_files_named_by_aiders_own_variables(self):
        # https://github.com/Aider-AI/aider/blob/main/aider/args.py  auto_env_var_prefix="AIDER_":
        # --chat-history-file and --input-history-file are AIDER_CHAT_HISTORY_FILE and AIDER_INPUT_HISTORY_FILE
        put(self.home, "code/other/chat.md", one_prompt("2026-08-01 09:00:00", "a second name"))
        put(self.home, "code/other/typed.txt", entry("2026-08-01 09:00:30.000000", "a second name"))
        put(self.home, f"{APP}/{CHAT}", one_prompt("2026-08-02 09:00:00", "the usual name"))
        db, _ = self.read("aider", env={"AIDER_CHAT_HISTORY_FILE": "chat.md", "AIDER_INPUT_HISTORY_FILE": "typed.txt"})
        self.assertEqual(self.rows(db, "select text, ts, dir from prompt order by ts"),
                         [("a second name", ms("2026-08-01 09:00:30"), os.path.join(self.home, "code/other")),
                          ("the usual name", ms("2026-08-02 09:00:00"), self.app)])

        # one file for every project: its folder is not a working directory. main.py prints the git root when
        # Aider was started below it, and nothing else in the file says where it ran
        os.rmdir(os.path.join(self.home, ".aider"))
        log = put(self.home, "logs/all.md", (
            one_prompt("2026-08-03 09:00:00", "somewhere")
            + header("2026-08-03 10:00:00")
            + said("/usr/local/bin/aider", "Aider v0.86.1", "Model: gpt-4o with diff edit format",
                   "Git repo: ../.git with 12 files", "Repo-map: using 4096 tokens, auto refresh",
                   "Note: in-chat filenames are always relative to the git working dir, not the current working dir.",
                   "Cur working dir: /work/app/src", "Git working dir: /work/app")
            + asked("in a subfolder") + reply("ok")))
        typed = put(self.home, "logs/typed.txt", entry("2026-08-03 10:00:45.000000", "in a subfolder"))
        db, printed = self.read("aider", env={"AIDER_CHAT_HISTORY_FILE": log, "AIDER_INPUT_HISTORY_FILE": typed})
        self.assertEqual(self.rows(db, "select p.text, p.ts, s.dir, s.src_file from prompt p join session s "
                                       "on s.id = p.session_id order by p.ts"),
                         [("somewhere", ms("2026-08-03 09:00:00"), None, log),
                          ("in a subfolder", ms("2026-08-03 10:00:45"), "/work/app", log)])
        self.assertNotIn(log, printed)

    def test_damaged_files_are_left_out_and_counted(self):
        good = one_prompt("2026-09-01 09:00:00", "still read")
        put(self.home, f"{APP}/{CHAT}", (
            asked("the header above this one was cut off")
            + header("2026-13-45 25:61:61") + asked("in a run with no real time")
            + good
            + "\n#### cut off in the middle of a li"))
        put(self.home, f"{APP}/{INPUT}", b"\xff\xfe\x00not a history\n+\n# nor a time\n+still read\n")
        put(self.home, "code/noise/" + CHAT, b"\x00\xff\xfe" * 2000 + b"\n#### \xff\xff  \n")
        put(self.home, "code/empty/" + CHAT, "")
        os.makedirs(os.path.join(self.home, "code/folder", CHAT))  # not a file at all
        db, printed = self.read("aider")
        self.assertEqual(self.rows(db, "select text, ts from prompt"), [("still read", ms("2026-09-01 09:00:00"))])
        self.assertIn("aider: 3 chat history files", printed)
        self.assertIn("prompts before any header 3, headers without a time 1, files that failed to read 0", printed)
        self.assertIn("the start of their run 1", printed)

    @unittest.skipIf(not hasattr(os, "geteuid") or os.geteuid() == 0, "needs a file this user cannot read")
    def test_a_file_that_cannot_be_read_is_counted_by_its_error(self):
        put(self.home, f"{APP}/{CHAT}", one_prompt("2026-09-01 09:00:00", "still read"))
        locked = put(self.home, "code/locked/" + CHAT, one_prompt("2026-09-02 09:00:00", "out of reach") * 3)
        os.chmod(locked, 0)
        try:
            db, printed = self.read("aider")
        finally:
            os.chmod(locked, 0o600)
        self.assertEqual(self.rows(db, "select text from prompt"), [("still read",)])
        self.assertIn("files that failed to read 1 (PermissionError)", printed)

    def test_long_text_is_cut_and_its_length_kept(self):
        put(self.home, f"{APP}/{CHAT}", (
            header("2026-10-01 09:00:00") + announced() + asked("x" * 25000) + reply("ok")
            + said("Applied edit to " + "d/" * 200 + "a.py", "Unable to commit: " + "no " * 100)))
        db, _ = self.read("aider")
        self.assertEqual(self.rows(db, "select length(text), chars from prompt"), [(20000, 25000)])
        self.assertEqual(self.rows(db, "select tool, ok, length(arg), length(err) from tool_call order by rowid"),
                         [("edit", 1, 300, None), ("commit", 0, None, 200)])

    def test_aider_ran_here_but_left_no_prompt(self):
        put(self.home, f"{APP}/{CHAT}", header("2026-11-01 09:00:00") + announced("/usr/local/bin/aider --commit")
            + said("Commit 1a2b3c4 chore: tidy up"))
        stale = put(self._tmp.name, "out/src_aider.sqlite", "left by an earlier run")
        db, printed = self.read("aider")
        self.assertIsNone(db)
        self.assertFalse(os.path.exists(stale))
        self.assertIn("Aider: skipped, 1 chat history files in the home folder, none with a prompt", printed)
        self.assertIn("runs without a prompt 1", printed)

        shutil.rmtree(os.path.join(self.home, "code"))
        db, printed = self.read("aider")
        self.assertIsNone(db)
        self.assertIn("Aider: skipped, no %s in the home folder" % CHAT, printed)

    def test_no_aider_on_this_machine(self):
        os.rmdir(os.path.join(self.home, ".aider"))
        put(self.home, "_out_marker", "")
        db, printed = self.read("aider")
        self.assertIsNone(db)
        self.assertIn("Aider: skipped", printed)
        self.assertEqual(len(printed.splitlines()), 1)
