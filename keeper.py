import argparse
import contextlib
import ctypes
import datetime
import hmac
import http.server
import json
import os
import pathlib
import queue
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import urllib.parse
import uuid

OWN = pathlib.Path.home() / ".session-keeper"
CONVERSATIONS = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or pathlib.Path.home() / ".claude") / "projects"
CLAUDE, OF_A_SESSION = ("claude",), ("CLAUDECODE", "CLAUDE_CODE_", "CLAUDE_EFFORT", "CLAUDE_PID")
LONGEST, ANSWERED_WITHIN = 2_000_000, 20
KILL_ON_JOB_CLOSE, EXTENDED_LIMITS, SIZE_OF_LIMITS = 0x2000, 9, 144
sessions, starting = {}, threading.Lock()
kernel = ctypes.WinDLL("kernel32", use_last_error=True)
kernel.CreateJobObjectW.restype = ctypes.c_void_p
kernel.SetInformationJobObject.argtypes = ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32
kernel.AssignProcessToJobObject.argtypes = ctypes.c_void_p, ctypes.c_void_p
kernel.CloseHandle.argtypes = (ctypes.c_void_p,)


def stamp():
    return datetime.datetime.now(datetime.UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def job_of(process):
    job, limits = kernel.CreateJobObjectW(None, None), struct.pack("<qqI", 0, 0, KILL_ON_JOB_CLOSE).ljust(SIZE_OF_LIMITS, b"\0")
    if not kernel.SetInformationJobObject(job, EXTENDED_LIMITS, limits, len(limits)) or not kernel.AssignProcessToJobObject(job, int(process._handle)):
        process.kill()
        raise ctypes.WinError(ctypes.get_last_error())
    return job


class Session:
    def __init__(self, name, owner, folder, model, effort, parent, options):
        self.name, self.owner, self.folder, self.model, self.effort = name, owner, folder, model, effort
        self.busy, self.since, self.failed, self.last, self.writing = True, stamp(), None, "", threading.Lock()
        self.ending, self.asked = threading.Lock(), {}
        begin = ["--resume", name] if any(CONVERSATIONS.glob(f"*/{name}.jsonl")) else [*(("--resume", parent, "--fork-session") if parent else ()), "--session-id", name]
        command = [*CLAUDE, "-p", *begin, "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--model", model, "--effort", effort, *options]
        surroundings = {key: value for key, value in os.environ.items() if not key.startswith(OF_A_SESSION)}
        self.process = subprocess.Popen(command, cwd=folder, env=surroundings, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
        self.job = job_of(self.process)
        print(stamp(), "started", name, "for", owner, "in", folder, flush=True)
        threading.Thread(target=self.listen, daemon=True).start()

    def write(self, order):
        with self.writing:
            self.process.stdin.write(json.dumps(order) + "\n")
            self.process.stdin.flush()

    def tell(self, text, message, fields):
        self.turn(True)
        self.write({**fields, "type": "user", "uuid": message, "message": {"role": "user", "content": text}})

    def control(self, request):
        name = str(uuid.uuid4())
        answer = self.asked[name] = queue.SimpleQueue()
        try:
            self.write({"type": "control_request", "request_id": name, "request": request})
            found = answer.get(timeout=ANSWERED_WITHIN)
        except queue.Empty:
            raise ValueError(f"claude has not answered within {ANSWERED_WITHIN} seconds")
        finally:
            self.asked.pop(name, None)
        if found.get("subtype") != "success":
            raise ValueError(found.get("error") or "claude refuses")
        return found.get("response") or {}

    def turn(self, busy):
        if busy != self.busy:
            self.busy, self.since = busy, stamp()

    def end_all(self):
        with self.ending:
            job, self.job = self.job, None
            if job:
                kernel.CloseHandle(job)

    def listen(self):
        for line in self.process.stdout:
            try:
                entry = json.loads(line)
                kind = entry.get("type")
            except (ValueError, AttributeError):
                self.last = line.strip() or self.last
                continue
            if kind in ("assistant", "result"):
                self.turn(kind == "assistant")
            elif kind == "control_response" and (waiting := self.asked.get(entry["response"].get("request_id"))):
                waiting.put(entry["response"])
        code = self.process.wait()
        self.end_all()
        self.process.stdout.close()
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        self.failed = (self.last or f"claude ended with {code}")[-600:] if code else None
        self.turn(False)
        print(stamp(), "ended", self.name, "with", code, flush=True)

    def state(self):
        running = self.process.poll() is None
        return {"id": self.name, "owner": self.owner, "folder": str(self.folder), "model": self.model, "effort": self.effort, "running": running, "working": running and self.busy, "since": self.since, "failed": self.failed}


def permitted(folder):
    folder, listed = pathlib.Path(folder).resolve(strict=True), OWN / "folders.txt"
    lines = listed.read_text(encoding="utf-8-sig").splitlines() if listed.exists() else []
    if not any(folder.is_relative_to(pathlib.Path(line.strip()).resolve()) for line in lines if line.strip()):
        raise ValueError(f"{folder} is neither in {listed} nor below a folder that is")
    return folder


def known(name, owner):
    session = sessions.get(name)
    if session and session.owner != owner:
        raise ValueError(f"{name} belongs to {session.owner}")
    return session


def running(name, owner):
    session = known(name, owner)
    return session if session and session.process.poll() is None else None


def tell(asked):
    name = str(uuid.UUID(asked["id"]) if asked.get("id") else uuid.uuid4())
    message = str(uuid.UUID(asked["message"]) if asked.get("message") else uuid.uuid4())
    parent = str(uuid.UUID(asked["parent"])) if asked.get("parent") else None
    owner, text, folder, model, effort, options = asked["owner"].strip(), asked["text"], permitted(asked["folder"]), asked["model"], asked["effort"], asked.get("options", [])
    fields = asked.get("fields", {})
    if not owner or not text.strip() or not all(re.fullmatch(r"\w[\w.\[\]-]*", word) for word in (model, effort)) or not isinstance(options, list) or not all(isinstance(option, str) for option in options) or not isinstance(fields, dict):
        raise ValueError("an order needs an owner, a text, a model, an effort, and if any, options as a list of texts and fields as an object")
    with starting:
        session = running(name, owner)
        started = not session
        if started:
            session = sessions[name] = Session(name, owner, folder, model, effort, parent, options)
    session.tell(text, message, fields)
    return {"id": name, "message": message, "started": started}


def control(asked):
    session, request = running(asked["id"], asked["owner"]), asked["request"]
    if not isinstance(request, dict) or not isinstance(request.get("subtype"), str):
        raise ValueError("a request needs a subtype")
    return {"running": bool(session), "answer": session.control(request) if session else None}


def interrupt(asked):
    return {"interrupted": control(asked | {"request": {"subtype": "interrupt"}})["running"]}


def end(asked):
    session, there = known(asked["id"], asked["owner"]), running(asked["id"], asked["owner"])
    if there:
        there.end_all()
        there.process.wait(20)
    if session:
        sessions.pop(session.name, None)
    return {"ended": bool(there)}


ORDERS = {"/tell": tell, "/control": control, "/interrupt": interrupt, "/end": end}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    token = ""

    def known(self):
        return bool(self.token) and hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {self.token}".encode())

    def do_GET(self):
        if not self.known():
            return self.answer(403, {"error": f"ask with the token of {OWN / 'token'}"})
        asked = urllib.parse.urlsplit(self.path)
        if asked.path != "/sessions":
            return self.answer(404, {"error": "no such thing"})
        owner = dict(urllib.parse.parse_qsl(asked.query)).get("owner")
        self.answer(200, [session.state() for session in list(sessions.values()) if owner in (None, session.owner)])

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length < LONGEST:
            self.close_connection = True
            return self.answer(413, {"error": f"an order has 1 to {LONGEST:,} bytes"})
        given = self.rfile.read(length)
        if not self.known() or self.headers.get("Content-Type") != "application/json":
            return self.answer(403, {"error": f"only JSON, and only with the token of {OWN / 'token'}"})
        if self.path not in ORDERS:
            return self.answer(404, {"error": "no such thing"})
        try:
            found = ORDERS[self.path](json.loads(given))
        except (KeyError, ValueError, AttributeError, TypeError, OSError, subprocess.SubprocessError) as failure:
            return self.answer(400, {"error": f"{type(failure).__name__}: {failure}"})
        self.answer(200, found)

    def answer(self, code, found):
        body = json.dumps(found, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        with contextlib.suppress(ConnectionError):
            self.wfile.write(body)

    def log_message(self, *_):
        pass


class Server(http.server.ThreadingHTTPServer):
    # On Windows SO_REUSEADDR would let a second process take over the port.
    allow_reuse_address = False

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def own_token():
    token = OWN / "token"
    if not token.exists():
        made = OWN / f"token.{os.getpid()}"
        made.write_text(secrets.token_urlsafe(32), encoding="utf-8")
        os.replace(made, token)
    return token.read_text(encoding="utf-8").strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8791)
    options = parser.parse_args()
    OWN.mkdir(mode=0o700, exist_ok=True)
    if sys.stderr is None:
        sys.stdout = sys.stderr = open(OWN / "keeper.log", "a", encoding="utf-8", buffering=1)
    Handler.token = own_token()
    server = Server(("127.0.0.1", options.port), Handler)
    print(stamp(), f"http://127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
