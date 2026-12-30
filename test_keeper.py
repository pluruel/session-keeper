import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from unittest import mock

import keeper

CLAUDE = """
import json, os, subprocess, sys, time

def say(kind):
    print(json.dumps({"type": kind}), flush=True)

for line in sys.stdin:
    order = json.loads(line)
    if order["type"] == "control_request":
        asked = order["request"]
        if asked["subtype"] == "interrupt":
            say("result")
        if asked["subtype"] != "unheard":
            answer = {"subtype": "error", "error": "not so"} if asked["subtype"] == "wrong" else {"subtype": "success", "response": {"seen": asked}}
            print(json.dumps({"type": "control_response", "response": {"request_id": "of others"}}))
            print(json.dumps({"type": "control_response", "response": answer | {"request_id": order["request_id"]}}), flush=True)
        continue
    text = order["message"]["content"]
    child = None
    for flags in (subprocess.CREATE_BREAKAWAY_FROM_JOB, 0) if "child" in text else ():
        try:
            child = child or subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags).pid
        except PermissionError:
            pass
    with open("told.jsonl", "a") as file:
        file.write(json.dumps({"text": text, "message": order["uuid"], "fields": {key: value for key, value in order.items() if key not in ("uuid", "message")}, "process": os.getpid(), "child": child, "args": sys.argv[1:], "inherited": [key for key in os.environ if key.startswith("CLAUDE")]}) + "\\n")
    if text == "silent":
        continue
    say("assistant")
    if "break" in text:
        sys.exit("it broke")
    if "deaf" in text:
        time.sleep(60)
    if text != "long":
        say("result")
"""
AGAIN = """
import pathlib, sys, keeper
keeper.OWN, keeper.CLAUDE = pathlib.Path(sys.argv.pop(1)), (sys.executable, "-c", sys.argv.pop(1))
keeper.main()
"""


def runs(process):
    return f'"{process}"' in subprocess.run(["tasklist", "/fi", f"pid eq {process}", "/fo", "csv", "/nh"], capture_output=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW).stdout


def until(true):
    end = time.monotonic() + 10
    while time.monotonic() < end:
        if found := true():
            return found
        time.sleep(0.025)
    raise AssertionError("it did not come")


def ask(address, path, token="right", kind="application/json", **given):
    request = urllib.request.Request(address + path, json.dumps(given).encode() if given else None, {"Authorization": f"Bearer {token}", "Content-Type": kind})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as refused:
        with refused:
            return refused.code, json.loads(refused.read())


class Keeper(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.own = pathlib.Path(folder.name).resolve()
        self.folder = self.own / "listed" / "below"
        self.folder.mkdir(parents=True)
        (self.own / "folders.txt").write_text(f"{self.own / 'listed'}\n", encoding="utf-8-sig")
        for name, value in {"OWN": self.own, "CONVERSATIONS": self.own / "conversations", "CLAUDE": (sys.executable, "-c", CLAUDE), "sessions": {}, "print": lambda *_, **__: None}.items():
            patch = mock.patch.object(keeper, name, value, create=True)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(keeper.Handler, "token", "right")
        patch.start()
        self.addCleanup(patch.stop)
        server = keeper.Server(("127.0.0.1", 0), keeper.Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.end_all)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        self.address = f"http://127.0.0.1:{server.server_port}"

    def end_all(self):
        for session in keeper.sessions.values():
            session.process.kill()
            until(lambda: session.process.stdin.closed)

    def ask(self, path, **given):
        code, answer = ask(self.address, path, **given)
        self.assertEqual(code, 200, answer)
        return answer

    def tell(self, text, **other):
        return self.ask("/tell", **{"owner": "us", "folder": str(self.folder), "model": "opus", "effort": "high", "text": text} | other)

    def refused(self, path, **given):
        code, answer = ask(self.address, path, **given)
        self.assertEqual(code, 400, answer)
        return answer["error"]

    def state(self, name):
        return next(one for one in self.ask("/sessions") if one["id"] == name)

    def told(self):
        return [json.loads(line) for line in (self.folder / "told.jsonl").read_text().splitlines()]

    def test_a_session_works_until_its_turn_ends(self):
        given = self.tell("long")
        name = given["id"]
        until(lambda: (self.folder / "told.jsonl").exists())
        before = self.state(name)
        self.assertEqual({key: value for key, value in before.items() if key not in ("id", "since")}, {"owner": "us", "folder": str(self.folder), "model": "opus", "effort": "high", "running": True, "working": True, "failed": None})
        self.assertEqual(self.ask("/interrupt", id=name, owner="us"), {"interrupted": True})
        after = until(lambda: not (now := self.state(name))["working"] and now)
        self.assertEqual((after["running"], after["since"] > before["since"]), (True, True))
        message = str(uuid.uuid4())
        self.assertEqual(self.tell("ü 한 \n two lines", id=name, message=message), {"id": name, "message": message, "started": False})
        until(lambda: len(self.told()) == 2 and not self.state(name)["working"])
        first, second = self.told()
        self.assertEqual((given["started"], first["message"]), (True, given["message"]))
        self.assertEqual((second["text"], second["message"], second["process"]), ("ü 한 \n two lines", message, first["process"]))
        self.tell("silent", id=name)
        self.assertTrue(self.state(name)["working"])

    def test_what_is_passed_on_as_it_is(self):
        name = self.tell("one", fields={"priority": "now", "origin": {"kind": "human"}, "type": "other", "uuid": "other", "message": "other"})["id"]
        until(lambda: (self.folder / "told.jsonl").exists())
        [told] = self.told()
        self.assertEqual((told["text"], told["fields"]), ("one", {"priority": "now", "origin": {"kind": "human"}, "type": "user"}))
        request = {"subtype": "apply_flag_settings", "settings": {"effortLevel": "high"}}
        self.assertEqual(self.ask("/control", id=name, owner="us", request=request), {"running": True, "answer": {"seen": request}})
        self.assertIn("not so", self.refused("/control", id=name, owner="us", request={"subtype": "wrong"}))
        with mock.patch.object(keeper, "ANSWERED_WITHIN", 0.2):
            self.assertIn("has not answered", self.refused("/control", id=name, owner="us", request={"subtype": "unheard"}))
        self.assertEqual(keeper.sessions[name].asked, {})
        for wrong in ({}, "interrupt", None):
            self.assertIn("subtype", self.refused("/control", id=name, owner="us", request=wrong))
        self.assertIn("belongs to us", self.refused("/control", id=name, owner="them", request=request))
        self.ask("/end", id=name, owner="us")
        self.assertEqual(self.ask("/control", id=name, owner="us", request=request), {"running": False, "answer": None})

    def test_how_claude_is_started(self):
        parent, ours, known, seen = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), self.folder / "told.jsonl"
        (self.own / "conversations" / "C--shop").mkdir(parents=True)
        (self.own / "conversations" / "C--shop" / f"{known}.jsonl").touch()
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "x", "CLAUDE_EFFORT": "low", "CLAUDE_PID": "1", "CLAUDE_CONFIG_DIR": "kept"}):
            for other, begin in (({"id": ours}, "--session-id {name}"), ({"parent": parent}, "--resume {parent} --fork-session --session-id {name}"), ({"id": known, "parent": parent, "options": ["--permission-mode", "auto"]}, "--resume {name}")):
                with self.subTest(other=other):
                    name = self.tell("one", **other)["id"]
                    until(lambda: seen.exists() and not self.state(name)["working"])
                    [told] = self.told()
                    seen.unlink()
                    begin, options = begin.format(name=name, parent=parent), "".join(f" {option}" for option in other.get("options", []))
                    self.assertEqual(" ".join(told["args"]), f"-p {begin} --input-format stream-json --output-format stream-json --verbose --model opus --effort high{options}")
                    self.assertEqual((told["inherited"], other.get("id", name)), (["CLAUDE_CONFIG_DIR"], name))

    def test_a_session_that_breaks_says_why_and_is_started_again(self):
        name = self.tell("break")["id"]
        broken = until(lambda: (now := self.state(name))["failed"] and now)
        self.assertEqual((broken["failed"], broken["running"], broken["working"]), ("it broke", False, False))
        keeper.sessions[name].busy = True
        self.assertFalse(self.state(name)["working"])
        self.assertEqual(self.ask("/interrupt", id=name, owner="us"), {"interrupted": False})
        self.assertTrue(self.tell("more", id=name)["started"])
        until(lambda: len(self.told()) == 2)
        self.assertEqual((self.state(name)["running"], self.state(name)["failed"], len(self.ask("/sessions"))), (True, None, 1))

    def test_a_session_ends_with_all_that_it_has_started(self):
        name, broken = self.tell("deaf with a child")["id"], self.tell("break with a child")["id"]
        deaf, other = sorted(until(lambda: (self.folder / "told.jsonl").exists() and len(told := self.told()) == 2 and told), key=lambda told: "break" in told["text"])
        until(lambda: not runs(other["child"]))
        self.assertTrue(runs(deaf["process"]) and runs(deaf["child"]))
        self.assertIn("belongs to us", self.refused("/end", id=name, owner="them"))
        self.assertEqual(self.ask("/end", id=name, owner="us"), {"ended": True})
        until(lambda: not runs(deaf["process"]) and not runs(deaf["child"]))
        self.assertEqual([one["id"] for one in self.ask("/sessions")], [broken])
        self.assertIn("belongs to us", self.refused("/end", id=broken, owner="them"))
        self.assertEqual([self.ask("/end", id=one, owner="us") for one in (broken, name)], [{"ended": False}] * 2)
        self.assertEqual(self.ask("/sessions"), [])
        self.assertTrue(self.tell("one", id=name)["started"])

    def test_each_owner_has_its_own_sessions(self):
        ours, theirs = self.tell("long")["id"], self.tell("long", owner="them")["id"]
        self.assertEqual([[one["id"] for one in self.ask(f"/sessions{asked}")] for asked in ("?owner=us", "?owner=them", "?owner=nobody", "")], [[ours], [theirs], [], [ours, theirs]])
        self.assertIn("belongs to them", self.refused("/interrupt", id=theirs, owner="us"))
        self.assertIn("belongs to them", self.refused("/tell", id=theirs, owner="us", folder=str(self.folder), model="opus", effort="high", text="one"))

    def test_what_is_refused(self):
        usual = {"owner": "us", "folder": str(self.folder), "model": "opus", "effort": "high", "text": "one"}
        for wrong, why in (({"folder": str(self.own)}, "nor below"), ({"folder": str(self.own / "no")}, "FileNotFoundError"), ({"text": " "}, "an order needs"), ({"owner": ""}, "an order needs"), ({"model": "--debug"}, "an order needs"), ({"effort": ""}, "an order needs"), ({"options": "--debug"}, "an order needs"), ({"options": [1]}, "an order needs"), ({"fields": []}, "an order needs"), ({"parent": "--debug"}, "UUID"), ({"id": "one"}, "UUID"), ({"message": "one"}, "UUID")):
            with self.subTest(wrong=wrong):
                self.assertIn(why, self.refused("/tell", **usual | wrong))
        (self.own / "folders.txt").unlink()
        self.assertIn("nor below", self.refused("/tell", **usual))
        self.assertEqual(self.ask("/sessions"), [])

    def test_nothing_is_answered_without_the_token(self):
        for path, given, code in (("/sessions", {"token": "wrong"}, 403), ("/sessions", {"token": ""}, 403), ("/interrupt", {"token": "wrong", "id": "x", "owner": "y"}, 403), ("/interrupt", {"kind": "text/plain", "id": "x", "owner": "y"}, 403), ("/other", {}, 404), ("/other", {"id": "x"}, 404), ("/tell", {"id": "x"}, 400)):
            with self.subTest(path=path, given=given):
                self.assertEqual(ask(self.address, path, **given)[0], code)
        with mock.patch.object(keeper.Handler, "token", ""):
            self.assertEqual(ask(self.address, "/sessions", token="")[0], 403)

    def test_a_keeper_that_is_killed_takes_its_sessions_along(self):
        line = [sys.executable, "-c", AGAIN, str(self.own), CLAUDE, "--port", "0"]
        with subprocess.Popen(line, cwd=pathlib.Path(keeper.__file__).parent, stdout=subprocess.PIPE, encoding="utf-8", creationflags=subprocess.CREATE_NO_WINDOW) as again:
            try:
                address = again.stdout.readline().split()[-1]
                token = (self.own / "token").read_text(encoding="utf-8")
                code, answer = ask(address, "/tell", token=token, owner="us", folder=str(self.folder), model="opus", effort="high", text="deaf with a child")
                self.assertEqual((code, len(token)), (200, 43), answer)
                [told] = until(lambda: (self.folder / "told.jsonl").exists() and self.told())
            finally:
                again.kill()
        until(lambda: not runs(told["process"]) and not runs(told["child"]))

    def test_two_keepers_do_not_share_a_port(self):
        with self.assertRaises(OSError):
            keeper.Server(("127.0.0.1", int(self.address.rpartition(":")[2])), keeper.Handler)


if __name__ == "__main__":
    unittest.main()
