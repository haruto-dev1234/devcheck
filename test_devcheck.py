import tempfile, unittest, time, threading, sys, urllib.request, urllib.error
from pathlib import Path
import devcheck as dc

class Tests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.s=dc.demo(Path(tmp.name))
        self.s.checks[0][1][0]=sys.executable
    def start(self,**kwargs):
        self.s.action(dict(dict(op="loop",limit=2,seconds=20,tasks="倍の値も確認"),**kwargs))
    def wait(self,approve=False):
        for _ in range(500):
            state=self.s.state
            if not state["busy"]: return state
            if state["ticket"]:
                if not approve: return state
                self.s.action(dict(op="approve",ticket=state["ticket"]))
            time.sleep(.02)
        self.fail("timeout")
    def test_flow(self):
        self.start()
        s=self.wait(True)
        self.assertEqual([r["code"] for r in s["rows"]],[0,0])
        self.assertIn("失敗",s["history"][0])
        self.assertEqual(s["count"],2)
    def test_manual(self):
        self.s.mode="manual"
        self.start(tasks="")
        self.wait()
        (self.s.root/"value.py").write_text("value=2")
        self.assertEqual(self.wait(True)["result"],"合格")
    @unittest.skipIf(sys.platform=="win32","POSIX mock executable")
    def test_codex_mock(self):
        self.s.mode="codex"
        exe=self.s.root/"fake"
        exe.write_text("#!/bin/sh\n"+
            'test "$1 $2 $3 $4" = "--sandbox workspace-write --ask-for-approval on-request" || exit 8\n'+
            'echo value=2 > value.py\n')
        exe.chmod(0o700)
        self.s.codex=str(exe)
        self.start(tasks="")
        self.assertEqual(self.wait(True)["result"],"合格")
    def test_real_entry(self):
        cmd=[sys.executable,"devcheck.py",str(self.s.root),"--check","example",
             dc.shlex.join(self.s.checks[0][1]),"--no-browser"]
        proc=dc.sp.Popen(cmd,stdout=dc.sp.PIPE,text=True)
        try:
            url=proc.stdout.readline().strip()
            base,token=url.split("#")
            duplicate=dc.sp.run(cmd,capture_output=True,timeout=5)
            self.assertEqual(duplicate.returncode,2)
            for i in range(50):
                body=dc.json.dumps(dict(op="state" if i else "check",tasks="",limit=1,seconds=10)).encode()
                req=urllib.request.Request(base+"api",body,{"Origin":base[:-1],"X-Dev":token})
                with urllib.request.urlopen(req,timeout=3) as response: state=dc.json.load(response)
                if not state["busy"]: break
                time.sleep(.05)
            self.assertEqual(state["rows"][0]["code"],1)
        finally:
            if sys.platform=="win32": proc.terminate()
            else: proc.send_signal(dc.signal.SIGINT)
            proc.wait(timeout=5)
            proc.stdout.close()
    def test_limit(self):
        self.start(limit=1)
        self.assertIn("上限",self.wait(True)["phase"])
    def test_denial(self):
        self.start()
        self.wait()
        with self.assertRaises(ValueError): self.s.action(dict(op="approve",ticket="bad"))
        with self.assertRaises(ValueError): self.start()
        self.s.action(dict(op="stop"))
        self.assertEqual(self.wait(True)["count"],0)
    def test_conflict(self):
        self.start()
        self.wait()
        (self.s.root/"value.py").write_text("value=3")
        self.assertIn("中断",self.wait(True)["phase"])
    def test_error(self):
        self.s.checks=[("missing",["nonexistent-devcheck-exe"])]
        self.start()
        self.assertIn("実行不能",self.wait()["phase"])
    def test_repeat_failure(self):
        self.s.checks=[("fail",[sys.executable,"-c","exit(1)"])]
        self.start()
        self.assertIn("修正後も失敗",self.wait(True)["phase"])
    def test_timeout(self):
        self.s.checks=[("sleep",[sys.executable,"-c","import time; time.sleep(30)"])]
        self.start(seconds=5)
        self.assertEqual(self.wait()["phase"],"時間上限")
    def test_stop(self):
        self.s.checks=[("sleep",[sys.executable,"-c","import time; time.sleep(30)"])]
        self.start()
        time.sleep(.3)
        self.s.action(dict(op="stop"))
        self.assertEqual(self.wait()["phase"],"停止")
    def test_stop_before_modified_command(self):
        self.s.checks=[("modify",[sys.executable,"-c","open('value.py','w').close()"]),
                       ("blocked",[sys.executable,"-c","open('unexpected','w').close()"])]
        self.start(op="check")
        state=self.wait()
        self.assertEqual(state["result"],"未確認")
        self.assertIsNone(state["rows"][1]["code"])
        self.assertFalse((self.s.root/"unexpected").exists())

    def test_mask(self):
        self.assertEqual(dc.excerpt(b'AssertionError: private value'),"AssertionError")
    def test_http(self):
        srv,url=dc.server(self.s)
        threading.Thread(target=srv.serve_forever,daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base,token=url.split("#")
        for header in [{"Origin":"https://example.invalid","X-Dev":token},{"Origin":base[:-1]},{"Host":"other.invalid","Origin":base[:-1],"X-Dev":token}]:
            with self.assertRaises(urllib.error.HTTPError) as err:
                urllib.request.urlopen(urllib.request.Request(base+"api",b'{}',header))
            self.assertEqual(err.exception.code,403)

class Counts(unittest.TestCase):
    def check_cli(self, files, expected, detail, args="-m unittest"):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            dc.demo(root)
            for name,body in files.items():
                (root/name).write_text(body)
            command=dc.shlex.join([sys.executable,"-B",*dc.shlex.split(args)])
            with dc.sp.Popen([sys.executable,"devcheck.py",tmp,"--no-browser","--check","sample",command],
                             stdout=dc.sp.PIPE,text=True) as proc:
                try:
                    base,key=proc.stdout.readline().strip().split("#")
                    for i in range(100):
                        data=dc.json.dumps(dict(op="state" if i else "loop",tasks="next",limit=1,seconds=15)).encode()
                        req=urllib.request.Request(base+"api",data,{"Origin":base[:-1],"X-Dev":key})
                        with urllib.request.urlopen(req,timeout=3) as resp:
                            state=dc.json.load(resp)
                        if state["ticket"] or not state["busy"]: break
                        time.sleep(.05)
                    self.assertEqual(state["result"],expected,state["phase"])
                    self.assertIn(detail,state["rows"][0]["basis"])
                    self.assertIn(detail,state["history"][0])
                    self.assertEqual(bool(state["ticket"]),expected!="未確認")
                    if expected=="未確認":
                        self.assertFalse(state["busy"])
                    else:
                        self.assertIn("next" if expected=="合格" else "失敗だけ",state["prompt"])
                finally:
                    if sys.platform=="win32": proc.terminate()
                    else: proc.send_signal(dc.signal.SIGINT)
                    proc.wait(timeout=6)

    def test_empty(self):
        self.check_cli({},"未確認","0件")

    def test_zero_exit_ok(self):
        self.check_cli({"unittest.py":r'print("Ran 0 tests in 0.000s\n\nOK")'},"未確認","0件")

    def test_missing_summary(self):
        self.check_cli({"unittest.py":'print("OK")'},"未確認","件数不明")

    def test_runner(self):
        for line,status,detail in [("pass","合格","1件"),("self.fail()","失敗","1件"),
                                   ("self.skipTest('demo')","未確認","スキップ 1件")]:
            with self.subTest(line=line):
                self.check_cli({"test_value.py":"import unittest\nclass T(unittest.TestCase):\n def test_one(self): "+line},status,detail)

    def test_generic(self):
        self.check_cli({".gitignore":"__pycache__/"}, "合格","終了コードのみ確認","-m compileall -q value.py")
        self.check_cli({"other.py":r'print("Ran 0 tests in 0.000s\n\nOK")'},"合格","終了コードのみ確認","other.py")

if __name__=="__main__": unittest.main()
