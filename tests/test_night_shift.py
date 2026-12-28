"""Night shift: a real local HTTP server plays the model, and a real tmux pane plays the agent."""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import night_shift as ns  # noqa: E402

UTC = timezone.utc


def utc(*a):
    return datetime(*a, tzinfo=UTC)


class ResetTimes(unittest.TestCase):
    def one(self, text, now):
        got = ns.reset_times(text, now)
        self.assertEqual(len(got), 1, got)
        return got.pop()

    def test_time_only_means_the_nearest_one(self):
        self.assertEqual(self.one("resets 12:30am (UTC)", utc(2026, 5, 1, 21)), utc(2026, 5, 2, 0, 30))
        self.assertEqual(self.one("resets 12:30am (UTC)", utc(2026, 5, 2, 3)), utc(2026, 5, 2, 0, 30))
        self.assertEqual(self.one("resets 11pm (UTC)", utc(2026, 5, 2, 0, 5)), utc(2026, 5, 1, 23))

    def test_dates_weekdays_and_zones(self):
        now = utc(2026, 12, 30, 12)  # a Wednesday
        self.assertEqual(self.one("resets Jan 2 at 9am (UTC)", now), utc(2027, 1, 2, 9))
        self.assertEqual(self.one("resets Mon 9am (UTC)", now), utc(2027, 1, 4, 9))
        self.assertEqual(self.one("resets Tue 9am (UTC)", now), utc(2026, 12, 29, 9))
        self.assertEqual(self.one("resets 9am (America/New_York)", now), utc(2026, 12, 30, 14))

    def test_what_it_cannot_read_is_not_a_time(self):
        for text in ("", "resets soon", "resets 25:00", "13pm", "9:75am (UTC)", "9am (Mars/Base)", "Feb 31 at 9am (UTC)"):
            self.assertEqual(ns.reset_times(text, utc(2026, 5, 1)), set(), text)


class Model:
    """Replies with each queued item in turn; the last one repeats."""
    def __init__(self, *replies):
        model = self
        self.replies, self.seen = list(replies), []

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                model.seen.append(body["messages"][1]["content"])
                r = model.replies.pop(0) if len(model.replies) > 1 else model.replies[0]
                r = r if isinstance(r, str) else json.dumps(r)
                out = json.dumps({"choices": [{"message": {"content": r}}]}).encode()
                self.send_response(200)
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/v1/chat/completions"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


LIMIT = {"state": "limit", "reset_time": "12:30am (UTC)"}
SCREEN = "You've hit your limit · resets 12:30am (UTC)"


class Classify(unittest.TestCase):
    def ask(self, *replies, screen=SCREEN):
        m = Model(*replies)
        self.addCleanup(m.close)
        return ns.classify(m.url, "m", screen, utc(2026, 5, 1, 21))

    def test_agreement_on_a_time_that_is_on_screen(self):
        self.assertEqual(self.ask(LIMIT), ("limit", utc(2026, 5, 2, 0, 30)))

    def test_disagreement_or_nonsense_is_unsure(self):
        self.assertEqual(self.ask(LIMIT, {"state": "done"})[0], "unsure")
        for bad in ("sorry", "{", "[]", {"state": "type rm -rf"}, {"no": 1}):
            self.assertEqual(self.ask(bad)[0], "unsure", bad)

    def test_an_invented_reset_time_is_dropped(self):
        self.assertEqual(self.ask({"state": "limit", "reset_time": "9pm (UTC)"}), ("limit", None))

    def test_no_server(self):
        self.assertEqual(ns.classify("http://127.0.0.1:1/x", "m", SCREEN, utc(2026, 5, 1))[0], "model_unavailable")


class RemoteModel(unittest.TestCase):
    def test_screens_stay_on_this_machine_unless_allowed(self):
        for url in ("https://api.example.com/v1", "http://127.0.0.1.evil.test/v1", "http://localhost@evil.test/", "file:///etc/hosts"):
            self.assertFalse(ns.is_local(url), url)
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                ns.main(["--once", "--url", url])
        self.assertTrue(ns.is_local("http://127.0.0.1:8080/v1"))


BOX = "─" * 80
WAITING = f"{SCREEN}\n{BOX}\n❯ \n{BOX}\n  ? for shortcuts"


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class RealPane(unittest.TestCase):
    """`cat` stands in for Claude Code, so whatever is typed lands in a file."""
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.sock = f"ns-test-{os.getpid()}-{id(self)}"
        self.tmux = ns.Tmux(self.sock)
        self.addCleanup(subprocess.run, ["tmux", "-L", self.sock, "kill-server"], capture_output=True)
        agent = mock.patch.object(ns, "AGENTS", re.compile("cat"))
        agent.start()
        self.addCleanup(agent.stop)
        self.model = Model(LIMIT)
        self.addCleanup(self.model.close)
        self.args = argparse.Namespace(session="fleet", send=True, runs=self.dir, url=self.model.url, model="m")
        self.state = {}

    def pane(self, screen):
        (self.dir / "screen").write_text(screen)
        script = f"stty -echo; cat {self.dir}/screen; touch {self.dir}/shown; exec cat > {self.dir}/typed"
        self.tmux.run("-f", "/dev/null", "new-session", "-d", "-s", "fleet", "-x", "80", "-y", "24", "sh", "-c", script)
        deadline = time.time() + 5
        while time.time() < deadline:
            if "cat" in self.tmux.run("list-panes", "-t", "fleet", "-F", "#{pane_current_command}") \
                    and (self.dir / "shown").exists() and screen.splitlines()[-1].strip() in self.tmux.screen("fleet"):
                return
            time.sleep(0.05)
        self.fail("pane never came up")

    def look(self, now=utc(2026, 5, 2, 0, 33)):
        return [what for _, what in ns.look(self.tmux, self.args, self.state, now)]

    def typed(self, wait=0.3):
        time.sleep(wait)
        return (self.dir / "typed").read_text()

    def test_waits_then_types_continue_exactly_once(self):
        self.pane(WAITING)
        self.assertIn("waiting until", self.look(utc(2026, 5, 1, 21))[0])
        self.assertIn("waiting until", self.look(utc(2026, 5, 2, 0, 31))[0])
        self.assertEqual(self.typed(), "")
        self.assertEqual(self.look(), ["limit is over; typed continue"])
        self.assertEqual(self.typed(), "continue\n")
        self.assertEqual(self.look(), ["limit, already tried for this reset"])
        self.state = json.loads((self.dir / "night-shift.json").read_text())  # a restart remembers
        self.look()
        self.assertEqual(self.typed(), "continue\n")

    def test_still_types_when_the_machine_slept_past_the_reset(self):
        self.pane(WAITING)
        self.look(utc(2026, 5, 1, 21))
        self.assertEqual(self.look(utc(2026, 5, 2, 15)), ["limit is over; typed continue"])

    def test_report_only_and_pause_type_nothing(self):
        self.pane(WAITING)
        self.args.send = False
        self.assertIn("would type continue", self.look()[0])
        self.args.send = True
        (self.dir / "night-shift.pause").touch()
        self.assertEqual(self.look(), ["limit is over; paused"])
        self.assertEqual(self.typed(), "")
        (self.dir / "night-shift.pause").unlink()  # pausing doesn't use up the one try
        self.assertEqual(self.look(), ["limit is over; typed continue"])

    def test_a_pause_while_typing_stops_the_enter_key(self):
        self.pane(WAITING)
        paused = iter([False, True])
        what = ns.type_continue(self.tmux, "fleet", utc(2026, 5, 2, 0, 30), lambda: next(paused), lambda: None)
        self.assertIn("Enter not pressed", what)
        self.assertEqual(self.typed(), "")  # the terminal hands over a line only on Enter

    def test_a_crash_while_typing_uses_up_the_one_try(self):
        self.pane(WAITING)
        real = self.tmux.run

        def crash(*args):
            if args[0] == "send-keys":
                raise KeyboardInterrupt
            return real(*args)

        with mock.patch.object(self.tmux, "run", crash), self.assertRaises(KeyboardInterrupt):
            self.look()
        self.state = json.loads((self.dir / "night-shift.json").read_text())
        self.assertEqual(self.look(), ["limit, already tried for this reset"])

    def test_leaves_a_pane_in_copy_mode_alone(self):
        self.pane(WAITING)
        self.tmux.run("copy-mode", "-t", "fleet")
        self.assertIn("copy mode", self.look()[0])

    def test_never_types_over_a_draft_a_menu_or_a_shell(self):
        for screen in (WAITING.replace("❯ ", "❯ delete the old branch"),
                       WAITING.replace("❯ \n", "❯ \n  second line of a draft\n"),
                       f"{SCREEN}\n{BOX}\nWhat do you want to do?\n❯ 1. Stop and wait\n  2. Upgrade\n{BOX}",
                       WAITING.replace("❯ \n", "❯ \n" + "─" * 40 + "\nafter a pasted rule\n"),
                       f"{SCREEN}\n❯ \n  no border",
                       f"{SCREEN}\nno prompt here"):
            with self.subTest(screen=screen):
                self.pane(screen)
                self.assertIn("skipped", self.look()[0])
                self.assertEqual(self.typed(0.1), "")
                self.tmux.run("kill-server")
                (self.dir / "shown").unlink()

    def test_a_pane_without_an_agent_is_ignored(self):
        self.pane(WAITING)
        with mock.patch.object(ns, "AGENTS", re.compile("claude")):
            self.assertEqual(self.look(), [])
            self.assertIn("no agent", self.tmux.not_ready("fleet"))

    def test_other_states_are_only_reported(self):
        self.model.replies = [{"state": "needs_approval", "reset_time": "12:30am (UTC)"}]
        self.pane(WAITING)
        self.assertEqual(self.look(), ["needs_approval"])
        self.assertEqual(self.typed(), "")

    def test_a_screen_that_changed_since_the_reading_is_left_alone(self):
        self.pane(WAITING)
        later = utc(2026, 5, 2, 2, 30)
        self.assertEqual(ns.type_continue(self.tmux, "fleet", later, lambda: False, self.fail), "skipped: the screen changed")

    def test_the_saved_state_and_report_hold_no_screen_text(self):
        self.pane("password hunter2\n" + WAITING)
        self.assertNotIn("hunter2", str(self.look()) + (self.dir / "night-shift.json").read_text())


if __name__ == "__main__":
    unittest.main()
