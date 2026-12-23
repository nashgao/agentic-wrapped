"""The whole run on a made-up home: every reader, the merge, the counts and the deck."""
import json
import os

from tests import ReaderCase, put
from tests.test_kimi import T, WORK, loop, session, turn


class Run(ReaderCase):
    def test_a_reader_that_fails_is_left_out_and_the_deck_is_still_built(self):
        session(self.home, "aaaa", [
            {"type": "metadata", "protocol_version": "1.5", "created_at": T},
            turn(T + 1000, "fix the login test"),
            loop(T + 1100, {"type": "step.begin", "step": 1}),
            {"type": "llm.request", "time": T + 1100, "kind": "loop", "provider": "kimi", "model": "k3"},
            loop(T + 2000, {"type": "tool.call", "toolCallId": "c1", "name": "Bash", "args": {"command": "make test"}}),
            loop(T + 2500, {"type": "tool.result", "toolCallId": "c1", "result": {"output": "ok", "durationMs": 480}}),
            loop(T + 3000, {"type": "step.end", "finishReason": "stop",
                            "usage": {"inputOther": 100, "output": 20, "inputCacheRead": 900, "inputCacheCreation": 0}}),
            turn(T + 60000, "now the signup test"),
        ], state={"title": "Login test", "cwd": WORK})
        put(self.home, ".local/share/kilo/kilo.db", "not a database")  # the Kilo reader cannot survive this
        put(self.out, "models.json", {})  # a price list on hand, so the run fetches nothing

        run = self.start("run.py", "--no-open")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("The kilo reader failed", run.stdout)
        self.assertIn("Left out, because the reader failed: kilo", run.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.out, "src_kilo.sqlite")))

        with open(os.path.join(self.out, "metrics.json"), encoding="utf-8") as fh:
            metrics = json.load(fh)
        self.assertEqual(metrics["harnesses"], ["kimi"])
        self.assertEqual(metrics["headline"]["human_prompts"], 2)
        with open(os.path.join(self.out, "wrapped.html"), encoding="utf-8") as fh:
            self.assertIn("Kimi Code", fh.read())

    def test_a_machine_with_none_of_the_tools(self):
        put(self.home, "notes.txt", "nothing here")
        run = self.start("run.py", "--no-open")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("No transcripts found", run.stdout + run.stderr)
        self.assertNotIn("Traceback", run.stdout + run.stderr)
