"""POSIX executable fixture. No network, accounts, models or real Codex."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

import devcheck as dc

MOCK = r'''
import json, sys
from pathlib import Path

def write(**fields):
    print(json.dumps(fields), flush=True)

def read(method):
    obj = json.loads(input())
    assert obj["method"] == method
    return obj.get("params", {})

assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
read("initialize")
write(id=1, result={"userAgent": "fixture"})
read("initialized")
config = read("thread/start")
assert config["ephemeral"] and config["sandbox"] == "workspace-write"
assert config["approvalPolicy"] == "on-request" and "model" not in config
flag = Path("scenario").read_text()
assert config["approvalsReviewer"] == "user"
write(id=2, result={"thread": {"id": "a", "ephemeral": True}, "cwd": config["cwd"],
    "approvalPolicy":"on-request", "approvalsReviewer":"auto_review" if flag=="reviewer" else "user",
    "sandbox":{"type":"workspaceWrite","networkAccess":flag=="network",
               "writableRoots":["/"] if flag=="roots" else []}})
if flag in ("reviewer","network","roots"):
    if sys.stdin.readline():
        Path("unexpected").touch()
    sys.exit()
task = read("turn/start")
assert task["approvalsReviewer"] == "user"
assert task["threadId"] == "a" and "model" not in task
assert task["sandboxPolicy"]["networkAccess"] is False
assert task["approvalPolicy"] == "on-request"
write(id=3, result={"turn": {"id": "b"}})
ids = dict(threadId="a", turnId="b")
write(method="item/started", params=dict(ids,item={"type":"fileChange","text":"private_marker"}))
flag = Path("scenario").read_text()
if flag in ("stop", "timeout", "denied"):
    if flag == "denied":
        write(method="item/commandExecution/requestApproval", id=101, params=ids)
        assert json.loads(input()) == {"id":101,"result":{"decision":"decline"}}
    assert read("turn/interrupt") == ids
    Path("interrupted").touch()
    sys.exit()
if flag == "exit":
    sys.exit(4)
if flag == "broken":
    print("private_marker", flush=True)
    sys.exit()
if flag == "success":
    prompt = task["input"][0]["text"]
    if "失敗だけ" in prompt:
        assert "AssertionError" in prompt and "private_marker" not in prompt
        Path("value.py").write_text("value = 2\n")
    else:
        assert "double" in prompt
        Path("value.py").write_text("value = 2\ndouble = value * 2\n")
write(method="item/completed", params=dict(ids,item={"type":"fileChange"}))
write(method="turn/completed", params={"threadId":"a","turn":{"id":"b","status":
    "completed" if flag=="success" else "failed"}})
'''


@unittest.skipIf(os.name == "nt", "POSIX CLI fixture")
class ServerFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = root / "project"
        self.project.mkdir()
        dc.demo(self.project)
        self.cli = root / "codex"
        self.cli.write_text("#!/usr/bin/env python3\n" + MOCK)
        self.cli.chmod(0o700)

    def start(self, scenario):
        (self.project / "scenario").write_text(scenario)
        cmd = [sys.executable, "devcheck.py", str(self.project), "--no-browser",
               "--codex-server", str(self.cli), "--check", "value and double",
               dc.shlex.join([sys.executable, "-B", "-c",
                              "import value as v; assert v.value==2, 'private_'+'marker'; "
                              "assert getattr(v,'double',4)==4"])]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
        self.addCleanup(self.close)
        base, ticket = self.proc.stdout.readline().strip().split("#")
        self.api = base + "api"
        self.headers = {"Origin": base[:-1], "X-Dev": ticket}
        self.call("loop", tasks="add double", seconds=5 if scenario=="timeout" else 20, limit=2)
        first = self.wait("承認待ち")
        self.assertEqual(first["result"], "失敗")
        self.call("approve", ticket=first["ticket"])

    def close(self):
        self.proc.send_signal(dc.signal.SIGINT)
        self.proc.wait(timeout=8)
        self.proc.stdout.close()

    def call(self, op, **fields):
        data = json.dumps(dict(op=op, **fields)).encode()
        with urllib.request.urlopen(urllib.request.Request(self.api, data, self.headers),timeout=3) as r:
            state = json.load(r)
        self.assertNotIn("private_marker", json.dumps(state))
        return state

    def wait(self, phase=None):
        for _ in range(200):
            state = self.call("state")
            if not state["busy"] or (phase and state["phase"] == phase):
                if phase:
                    self.assertEqual(state["phase"], phase)
                return state
            time.sleep(.05)
        self.fail("timeout")

    def test_success(self):
        self.start("success")
        for phase in ["再検証の承認待ち", "承認待ち", "再検証の承認待ち"]:
            state = self.wait(phase)
            self.assertEqual(state["result"], "合格" if phase=="承認待ち" else "未確認")
            self.call("approve", ticket=state["ticket"])
        state = self.wait()
        self.assertEqual(state["result"], "合格")
        self.assertEqual(state["count"], 2)
        self.assertEqual(state["history"].count("Codex • ファイル変更 開始"), 2)
        self.assertIn("double =", (self.project/"value.py").read_text())

    def test_conflict_after_review(self):
        self.start("success")
        state = self.wait("再検証の承認待ち")
        (self.project/"value.py").write_text("value=3")
        self.call("approve", ticket=state["ticket"])
        self.assertIn("中断", self.wait()["phase"])

    def check_policy(self, scenario):
        self.start(scenario)
        state = self.wait()
        self.assertIn("権限・作業場所", state["phase"])
        self.assertEqual(state["result"], "未確認")
        self.assertFalse((self.project/"unexpected").exists())

    def test_auto_review(self):
        self.check_policy("reviewer")

    def test_network(self):
        self.check_policy("network")

    def test_extra_roots(self):
        self.check_policy("roots")

    def probe(self, body, option='--diagnose-codex'):
        self.cli.write_text("#!/usr/bin/env python3\n" + body)
        env = dict(os.environ, DEVCHECK_PRIVATE_MARKER="private_marker")
        return subprocess.run([sys.executable, "devcheck.py", option, str(self.cli)],
                              env=env, capture_output=True, text=True, timeout=12)

    def test_probe_only(self):
        r = self.probe("""
import json, os, sys
assert os.environ["HOME"] == os.environ["CODEX_HOME"] == os.getcwd()
assert "DEVCHECK_PRIVATE_MARKER" not in os.environ
assert json.loads(input())["method"] == "initialize"
print(json.dumps({"id":1, "result":{"userAgent":"private_marker"}}), flush=True)
assert json.loads(input())["method"] == "initialized"
assert sys.stdin.readline() == ""
""")
        self.assertEqual(r.returncode, 0)
        self.assertIn("初期接続 OK", r.stdout)
        self.assertNotIn("private_marker", r.stdout+r.stderr)

    def test_probe_error(self):
        r = self.probe("""input()
print('{"id":1,"error":{"message":"private_marker"}}',flush=True)
""")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("private_marker", r.stdout+r.stderr)

    def test_probe_invalid(self):
        r = self.probe("""input()
print('{"id":true,"result":{"userAgent":"private_marker"}}',flush=True)
""")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("private_marker", r.stdout+r.stderr)

    def test_failed(self):
        self.start("failed")
        self.assertIn("作業失敗", self.wait()["phase"])

    def test_exit(self):
        self.start("exit")
        self.assertIn("通信終了", self.wait()["phase"])

    def test_broken(self):
        self.start("broken")
        self.assertEqual(self.wait()["result"], "未確認")

    def test_denied(self):
        self.start("denied")
        self.assertIn("拒否", self.wait()["phase"])
        self.assertTrue((self.project/"interrupted").exists())

    def test_stop(self):
        self.start("stop")
        self.wait("Codex • ファイル変更 開始")
        self.call("stop")
        self.assertEqual(self.wait()["phase"], "停止")
        self.assertTrue((self.project/"interrupted").exists())

    def test_timeout(self):
        self.start("timeout")
        self.assertEqual(self.wait()["phase"], "時間上限")
        self.assertTrue((self.project/"interrupted").exists())

    def thread_probe(self, mode):
        body = "mode=" + repr(mode) + "\n" + r"""
import os, json, sys
from pathlib import Path
def expect(method):
    msg=json.loads(input())
    assert msg["method"] == method
    return msg
def reply(msg, **result):
    print(json.dumps(dict(id=msg["id"],result=result)),flush=True)
assert Path(".git").is_dir()
assert Path(os.environ["CODEX_HOME"]).resolve()!=Path.cwd()
assert "DEVCHECK_PRIVATE_MARKER" not in os.environ
reply(expect("initialize"),userAgent="private_marker")
expect("initialized")
msg=expect("thread/start")
assert msg["params"]==dict(cwd=os.getcwd(),sandbox="workspace-write",
    approvalPolicy="on-request",approvalsReviewer="user",ephemeral=True)
if mode in ("socket","auth","version"):
    message={"socket":"app-server socket directory must be a user-owned directory with mode 0700",
             "auth":"authentication required","version":"unknown method"}[mode]
    print(json.dumps(dict(id=msg["id"],error=dict(code=-32601 if mode=="version" else -32603,
        message=message+" private_marker"))),flush=True)
else:
    reply(msg,thread=dict(id="sample",ephemeral=mode!="persistent"),
        cwd=os.getcwd(),approvalPolicy="on-request",approvalsReviewer="user",
        sandbox=dict(type="workspaceWrite",networkAccess=False,writableRoots=[]))
    if mode!="persistent":
        end=expect("thread/unsubscribe")
        assert end["params"]==dict(threadId="sample")
        reply(end,status="notSubscribed" if mode=="missing" else "unsubscribed")
assert sys.stdin.readline()==""
"""
        r=self.probe(body,"--diagnose-thread")
        self.assertNotIn("private_marker",r.stdout+r.stderr)
        return r

    def test_thread_probe(self):
        r=self.thread_probe("ok")
        self.assertEqual(r.returncode,0,r.stderr)
        self.assertIn("thread/unsubscribe OK",r.stdout)

    def test_thread_cancel(self):
        self.cli.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path
assert json.loads(input())["method"]=="initialize"
print(json.dumps({"id":1,"result":{"userAgent":"test"}}),flush=True)
assert json.loads(input())["method"]=="initialized"
assert json.loads(input())["method"]=="thread/start"
marker=Path(__file__).with_name("ready")
marker.touch()
if sys.stdin.readline()=="":
    marker.with_name("closed").touch()
""")
        with subprocess.Popen([sys.executable,"devcheck.py","--diagnose-thread",str(self.cli)],
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True) as proc:
            for _ in range(100):
                if self.cli.with_name("ready").exists():
                    break
                time.sleep(.03)
            proc.send_signal(dc.signal.SIGINT)
            _,error=proc.communicate(timeout=6)
            self.assertEqual(proc.returncode,130)
            self.assertIn("中止",error)
            self.assertTrue(self.cli.with_name("closed").exists())

    def test_thread_diagnostics(self):
        for mode,hint in [("auth","認証"),("socket","0700"),("version","未対応"),
                          ("persistent","一時スレッド"),("missing","購読解除")]:
            with self.subTest(mode=mode):
                r=self.thread_probe(mode)
                self.assertEqual(r.returncode,2)
                self.assertIn(hint,r.stderr)
                self.assertNotIn("診断 OK",r.stdout)


@unittest.skipUnless(os.environ.get("DEVCHECK_REAL_CLI"), "opt-in real CLI, no turns")
class RealCLI(unittest.TestCase):
    def test_handshake(self):
        self.check_cli("--diagnose-codex","初期接続 OK")

    def test_thread(self):
        self.check_cli("--diagnose-thread","一時スレッド診断 OK")

    def check_cli(self, option, expected):
        r=subprocess.run([sys.executable, "devcheck.py", option, os.environ["DEVCHECK_REAL_CLI"]],
                         capture_output=True,text=True,timeout=30)
        self.assertEqual(r.returncode,0,r.stderr.splitlines()[-1:] or "no result")
        self.assertIn(expected,r.stdout)
