"""Night shift: a real local HTTP server plays the model, and a real tmux pane plays the agent."""
import argparse
import json
import os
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
    def check(self, label, now, want):
        self.assertEqual(ns.reset_time(label, now), want, label)

    def test_time_only_means_the_nearest_one(self):
        self.check("12:30am (UTC)", utc(2026, 5, 1, 21), utc(2026, 5, 2, 0, 30))
        self.check("12:30am (UTC)", utc(2026, 5, 2, 3), utc(2026, 5, 2, 0, 30))
        self.check("11pm (UTC)", utc(2026, 5, 2, 0, 5), utc(2026, 5, 1, 23))

    def test_dates_weekdays_and_zones(self):
        now = utc(2026, 12, 30, 12)  # a Wednesday
        self.check("Jan 2 at 9am (UTC)", now, utc(2027, 1, 2, 9))
        self.check("Jan 2, 9am (UTC)", now, utc(2027, 1, 2, 9))
        self.check("Mon 9am (UTC)", now, utc(2027, 1, 4, 9))
        self.check("Tue 9am (UTC)", now, utc(2027, 1, 5, 9))  # never yesterday
        self.check("Wed 9am (UTC)", now, utc(2026, 12, 30, 9))
        self.check("9am (America/New_York)", now, utc(2026, 12, 30, 14))
        self.check("Feb 29 at 9am (UTC)", utc(2028, 2, 27), utc(2028, 2, 29, 9))

    def test_a_banner_with_newer_text_under_it_is_old_news(self):
        self.assertEqual(ns.last_label("resets 9am (UTC)\n  /upgrade for more\n\n" + "─" * 9 + "\n❯ "), "9am (UTC)")
        self.assertEqual(ns.last_label("resets 9am (UTC)\na\nb\nc\nd\n" + "─" * 9 + "\n❯ "), "")

    def test_when_the_clocks_go_back_it_waits_for_the_second_one(self):
        self.check("1:30am (America/New_York)", utc(2026, 11, 1, 4), utc(2026, 11, 1, 6, 30))

    def test_anything_uncertain_is_not_a_time(self):
        for label in ("", "soon", "25:00", "13pm", "9:75am (UTC)", "9am (Mars/Base)", "9am (UTC-05:00)", "9am -0500", "9am +2", "9am (UTC), tomorrow", "9am (UTC); not today", "in 3 hours",
                      "Feb 31 at 9am (UTC)", "Foo 3 at 9am", "9am tomorrow", "3 tests"):
            self.check(label, utc(2026, 5, 1), None)

    def test_only_the_last_banner_counts(self):
        self.assertEqual(ns.last_label("resets 9pm (UTC)\nresets 12:30am (UTC)\nstarts 3pm"), "12:30am (UTC)")
        self.assertIsNone(ns.reset_time(ns.last_label("I will reset the cache at 9pm"), utc(2026, 5, 1)))
        self.assertIsNone(ns.reset_time(ns.last_label("resets 9pm (UTC)\nresets in 3 hours"), utc(2026, 5, 1)))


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

    def test_a_time_from_an_older_banner_is_dropped(self):
        self.assertEqual(self.ask(LIMIT, screen=SCREEN + "\nresets 5am (UTC)"), ("limit", None))

    def test_no_server(self):
        self.assertEqual(ns.classify("http://127.0.0.1:1/x", "m", SCREEN, utc(2026, 5, 1))[0], "model_unavailable")


class RemoteModel(unittest.TestCase):
    def test_screens_stay_on_this_machine_unless_allowed(self):
        for url in ("https://api.example.com/v1", "http://127.0.0.1.evil.test/v1", "http://localhost@evil.test/", "file:///etc/hosts"):
            self.assertFalse(ns.is_local(url), url)
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                ns.main(["--once", "--url", url])
        self.assertTrue(ns.is_local("http://127.0.0.1:8080/v1"))
        with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
            ns.main(["--once", "--model", "big-model:120b-cloud "])


RULE = "─" * 80
WAITING = f"{SCREEN}\n{RULE}\n❯ @\n{RULE}\n  ? for shortcuts"  # @ is where typed text appears

FAKE_AGENT = """
import os, sys, tty
d = sys.argv[1]; screen = open(d + "/screen", encoding="utf-8").read(); text = ""
tty.setraw(0)
def draw():
    os.write(1, ("\\033[H\\033[2J" + screen.replace("@", text)).replace("\\n", "\\r\\n").encode())
draw(); open(d + "/shown", "w").close()
while True:
    c = os.read(0, 1)
    c = (c + os.read(0, 1) if c[0] > 127 else c).decode()
    if c == "\\r":
        open(d + "/sent", "a").write(text + "\\n"); text = ""
    else:
        open(d + "/keys", "a").write(c); text += c
    draw()
"""


@unittest.skipUnless(shutil.which("tmux"), "needs tmux")
class RealPane(unittest.TestCase):
    """A real tmux pane, running a stand-in that draws a prompt box and records what is submitted."""
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        (self.dir / "agent.py").write_text(FAKE_AGENT)
        self.sock = f"ns-test-{os.getpid()}-{id(self)}"
        self.tmux = ns.Tmux(self.sock)
        self.addCleanup(subprocess.run, ["tmux", "-L", self.sock, "kill-server"], capture_output=True)
        self.model = Model(LIMIT)
        self.addCleanup(self.model.close)
        self.args = argparse.Namespace(session="fleet", send=True, runs=self.dir, url=self.model.url, model="m")
        self.state = {}

    def pane(self, screen=WAITING, session="fleet"):
        (self.dir / "screen").write_text(screen, encoding="utf-8")
        (self.dir / "shown").unlink(missing_ok=True)
        self.tmux.run("-f", "/dev/null", "new-session", "-d", "-s", session, "-x", "80", "-y", "24",
                      sys.executable, str(self.dir / "agent.py"), str(self.dir))
        deadline = time.time() + 8
        while not ((self.dir / "shown").exists() and "limit" in self.tmux.screen(session)):
            self.assertLess(time.time(), deadline, "pane never came up")
            time.sleep(0.05)
        name = self.tmux.run("display-message", "-p", "-t", session, "#{pane_current_command}").strip()
        patch = mock.patch.object(ns, "AGENT", name)
        patch.start()
        self.addCleanup(patch.stop)

    def look(self, now=utc(2026, 5, 2, 0, 33)):
        return [what for _, what in ns.look(self.tmux, self.args, self.state, now)]

    def got(self, name="sent"):
        time.sleep(0.2)
        f = self.dir / name
        return f.read_text() if f.exists() else ""

    def test_waits_then_types_continue_exactly_once(self):
        self.pane()
        self.assertIn("waiting until", self.look(utc(2026, 5, 1, 21))[0])
        self.assertIn("waiting until", self.look(utc(2026, 5, 2, 0, 31))[0])
        self.assertEqual(self.got("keys"), "")
        self.assertEqual(self.look(), ["limit is over; typed continue"])
        self.assertEqual(self.got(), "continue\n")
        self.state = json.loads((self.dir / "night-shift.json").read_text())  # a restart remembers
        self.assertEqual(self.look(), ["limit, already tried for this reset"])
        self.assertEqual(self.got(), "continue\n")

    def test_the_same_banner_a_day_later_is_not_a_new_reset(self):
        self.pane()
        self.look()
        for rec in self.state.values():
            rec["seen"] = None  # as if the footer had redrawn
        self.assertEqual(self.look(utc(2026, 5, 3, 0, 40)), ["limit, already tried for this reset"])
        self.model.replies = [{"state": "working"}]
        for rec in self.state.values():
            rec["seen"] = None
        self.look(utc(2026, 5, 3, 1))
        self.model.replies = [LIMIT]
        for rec in self.state.values():
            rec["seen"] = None
        self.assertEqual(self.look(utc(2026, 5, 4, 0, 40)), ["limit is over; typed continue"])

    def test_a_reworded_banner_a_day_later_is_not_a_new_reset(self):
        self.pane()
        self.look()
        real = self.tmux.screen
        for old, new in (("(UTC)", "(UTC) · /upgrade"), ("30am", "30 AM"), ("30am", "30AM")):
            with mock.patch.object(self.tmux, "screen", lambda p: real(p).replace(old, new)):
                self.assertEqual(self.look(utc(2026, 5, 3, 0, 40)), ["limit, already tried for this reset"])

    def test_an_odd_letter_in_the_month_does_not_crash(self):
        self.pane()
        real = self.tmux.screen
        self.model.replies = [{"state": "limit", "reset_time": "APR\u0130L 2 at 12:30am (UTC)"}]
        with mock.patch.object(self.tmux, "screen", lambda p: real(p).replace("resets ", "resets APR\u0130L 2 at ")):
            self.assertEqual(self.look(utc(2026, 4, 1)), ["limit, waiting until " +
                             utc(2026, 4, 2, 0, 32).astimezone().strftime("%a %H:%M")])

    def test_no_enter_if_the_conversation_changed_meanwhile(self):
        self.pane()
        real, sent = self.tmux.screen, []
        run = self.tmux.run

        def spy(*args):
            sent.extend(a for a in args[:1] if a == "send-keys")
            return run(*args)

        with mock.patch.object(self.tmux, "run", spy), \
                mock.patch.object(self.tmux, "screen", lambda p: real(p).replace("hit your", "left your") if sent else real(p)):
            self.assertIn("Enter not pressed", self.look()[0])
        self.assertEqual(self.got(), "")

    def test_one_bad_reading_does_not_make_an_old_banner_new(self):
        self.pane()
        self.look()
        self.model.replies = [{"state": "limit", "reset_time": "4am (UTC)"}]
        for rec in self.state.values():
            rec["seen"] = None
        self.assertEqual(self.look(utc(2026, 5, 3, 0, 40)), ["limit, but no reset time I can read"])
        self.model.replies = [LIMIT]
        self.assertEqual(self.look(utc(2026, 5, 3, 0, 46)), ["limit, already tried for this reset"])

    def test_an_unsure_reading_is_retried_and_a_new_model_starts_afresh(self):
        self.model.replies = ["nonsense"]
        self.pane()
        self.args.send = False
        self.assertEqual(self.look(), ["unsure"])
        asked = len(self.model.seen)
        self.look(utc(2026, 5, 2, 0, 35))
        self.assertEqual(len(self.model.seen), asked)
        self.model.replies = [LIMIT]
        self.args.model = "better"
        self.assertIn("would type continue", self.look(utc(2026, 5, 2, 0, 36))[0])

    def test_looking_at_another_session_forgets_nothing(self):
        self.pane()
        self.look()
        self.pane(session="other")
        self.args.session, self.args.send = "other", False
        self.look()
        self.args.session, self.args.send = "fleet", True
        self.assertEqual(self.look(), ["limit, already tried for this reset"])

    def test_still_types_when_the_machine_slept_past_the_reset(self):
        self.pane()
        self.look(utc(2026, 5, 1, 21))
        self.assertEqual(self.look(utc(2026, 5, 2, 15)), ["limit is over; typed continue"])

    def test_report_only_and_pause_type_nothing(self):
        self.pane()
        self.args.send = False
        self.assertIn("would type continue", self.look()[0])
        self.args.send = True
        (self.dir / "night-shift.pause").touch()
        self.assertEqual(self.look(), ["limit is over; paused"])
        self.assertEqual(self.got("keys"), "")
        (self.dir / "night-shift.pause").unlink()  # pausing doesn't use up the one try
        self.assertEqual(self.look(), ["limit is over; typed continue"])

    def test_a_pause_while_typing_stops_the_enter_key(self):
        self.pane()
        paused = iter([False, False, True])
        what = ns.type_continue(self.tmux, "fleet", self.tmux.screen("fleet"), lambda: next(paused), lambda _: None)
        self.assertIn("Enter not pressed", what)
        self.assertEqual((self.got("keys"), self.got()), ("continue", ""))

    def test_no_enter_if_someone_else_types_at_the_same_moment(self):
        self.pane()
        what = ns.type_continue(self.tmux, "fleet", self.tmux.screen("fleet"), lambda: False,
                                lambda tried: tried and self.tmux.run("send-keys", "-t", "fleet", "-l", "do not ") and time.sleep(0.3))
        self.assertIn("skipped", what)
        self.assertEqual((self.got("keys"), self.got()), ("do not ", ""))

    def test_a_slow_redraw_still_gets_its_enter(self):
        self.pane()
        real, typed = self.tmux.screen, []

        def slow(pane):
            screen = real(pane)
            if "❯ continue" in screen:
                typed.append(1)
                if len(typed) < 5:
                    return screen.replace("❯ continue", "❯ ")
            return screen

        with mock.patch.object(self.tmux, "screen", slow):
            self.assertEqual(self.look(), ["limit is over; typed continue"])
        self.assertEqual(self.got(), "continue\n")

    def test_no_enter_if_the_prompt_says_more_than_continue(self):
        self.pane()
        real, first = self.tmux.run, []

        def also_typed(*args):  # someone types just before us, after the last check
            if args[0] == "send-keys" and not first:
                first.append(real("send-keys", "-t", "fleet", "-l", "\u00a0"))
            return real(*args)

        with mock.patch.object(self.tmux, "run", also_typed), mock.patch.object(ns, "SETTLE", 0.5):
            self.assertIn("Enter not pressed", self.look()[0])
        self.assertEqual(self.got(), "")

    def test_a_pause_or_sync_that_lands_while_saving_stops_it_and_keeps_the_try(self):
        self.pane()
        real, block = ns.save, []

        def slow_save(path, state):
            real(path, state)
            if not block:
                block.append((self.dir / "night-shift.pause").touch())

        with mock.patch.object(ns, "save", slow_save):
            self.assertEqual(self.look(), ["limit is over; paused"])
        self.assertEqual(self.got("keys"), "")
        (self.dir / "night-shift.pause").unlink()
        self.assertEqual(self.look(), ["limit is over; typed continue"])

    def test_a_crash_while_typing_uses_up_the_one_try(self):
        self.pane()
        real = self.tmux.run

        def crash(*args):
            if args[0] == "send-keys":
                raise KeyboardInterrupt
            return real(*args)

        with mock.patch.object(self.tmux, "run", crash), self.assertRaises(KeyboardInterrupt):
            self.look()
        self.state = json.loads((self.dir / "night-shift.json").read_text())
        self.assertEqual(self.look(), ["limit, already tried for this reset"])

    def test_leaves_copy_mode_synced_panes_and_other_programs_alone(self):
        self.pane()
        screen = self.tmux.screen("fleet")
        self.tmux.run("copy-mode", "-t", "fleet")
        self.assertIn("copy mode", self.tmux.prompt("fleet", screen)[1])
        self.tmux.run("send-keys", "-t", "fleet", "-X", "cancel")
        self.tmux.run("set-window-option", "-t", "fleet", "synchronize-panes", "on")
        self.assertIn("synchronize-panes", self.look()[0])
        self.tmux.run("set-window-option", "-t", "fleet", "synchronize-panes", "off")
        with mock.patch.object(ns, "AGENT", "claude"):
            self.assertEqual(self.look(), [])
            self.assertIn("isn't running", self.tmux.prompt("fleet", screen)[1])
        self.assertEqual(self.got("keys"), "")

    def test_only_an_exactly_empty_prompt_will_do(self):
        self.pane()
        self.assertEqual(self.tmux.prompt("fleet", WAITING.replace("@", "")), ("", ""))
        self.assertEqual(self.tmux.prompt("fleet", WAITING.replace("@", "|"))[0], "|")
        self.assertEqual(self.tmux.prompt("fleet", WAITING.replace("@", "\u00a0"))[0], "\u00a0")
        for name, screen in {
            "two-line draft": WAITING.replace("@", "\n  more"),
            "draft ending in a quote": WAITING.replace("@", "text\n  >"),
            "draft with a prompt in it": WAITING.replace("@", "text\n  ❯"),
            "draft whose last line looks empty": WAITING.replace("@", "text\n❯ "),
            "draft with a pasted rule": WAITING.replace("@", "\n" + RULE + "\n  more"),
            "menu": f"{SCREEN}\n{RULE}\nWhat now?\n❯ 1. Stop and wait\n  2. Upgrade\n{RULE}",
            "menu under the prompt": WAITING + "\n❯ 1. Yes",
            "question under the prompt": WAITING.replace("@", "") + "\n  Delete the branch?",
            "no bottom rule": f"{SCREEN}\n{RULE}\n❯ \n  text",
            "short rules": WAITING.replace(RULE, "─" * 40),
            "old prompt, new output": WAITING + "\nline" * 3,
            "no prompt": SCREEN,
        }.items():
            self.assertIsNone(self.tmux.prompt("fleet", screen)[0], name)

    def test_a_draft_is_left_alone(self):
        self.pane()
        self.tmux.run("send-keys", "-t", "fleet", "-l", "delete the old branch")
        time.sleep(0.2)
        self.args.send = False
        self.assertIn("text in the prompt", self.look()[0])  # the dry run says so too
        self.args.send = True
        self.assertIn("text in the prompt", self.look()[0])
        self.assertEqual(self.got("keys"), "delete the old branch")

    def test_a_screen_that_changed_since_the_reading_is_left_alone(self):
        self.pane()
        self.assertEqual(ns.type_continue(self.tmux, "fleet", "older screen", lambda: False, self.fail),
                         "skipped: the screen changed")

    def test_other_states_are_only_reported(self):
        self.model.replies = [{"state": "needs_approval", "reset_time": "12:30am (UTC)"}]
        self.pane()
        self.assertEqual(self.look(), ["needs_approval"])
        self.assertEqual(self.got("keys"), "")

    def test_the_saved_state_and_report_hold_no_screen_text(self):
        self.pane("password hunter2\n" + WAITING)
        self.assertNotIn("hunter2", str(self.look()) + (self.dir / "night-shift.json").read_text())

    def test_unreadable_history_means_no_typing(self):
        self.pane()
        at = '"at": "2026-05-02T00:00:00+00:00"'
        for bad in ('{"trunc', "[]", '{"a": {}}', '{"a": {"tried": {}, %s}}' % at, '{"a": {"tried": [], "at": "2026-05-02T00:00:00"}}',
                    '{"a": {"tried": [], "seen": "x", "status": "limit", %s}}' % at):
            (self.dir / "night-shift.json").write_text(bad)
            with mock.patch("sys.stderr"):
                code = ns.main(["--once", "--send", "--runs", str(self.dir), "--tmux-socket", self.sock, "--url", self.model.url])
            self.assertEqual(code, 1, bad)
        self.assertEqual(self.got("keys"), "")


if __name__ == "__main__":
    unittest.main()
