"""HARU LAB DevCheck • Python 3.10+"""
import codex_bridge
import argparse, hashlib, http.server, json, os, re, secrets, shlex
import shutil, signal, subprocess as sp, sys, tempfile, threading, time, webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
GIT = shutil.which("git")
ENV = {k:v for k,v in os.environ.items() if k.upper() in
       "PATH HOME USERPROFILE SYSTEMROOT WINDIR TEMP TMP TMPDIR LANG LOCALAPPDATA APPDATA PATHEXT".split()}
ENV.update(GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", PYTHONDONTWRITEBYTECODE="1")

def git(root,*args):
    return sp.check_output([GIT,"-c","core.fsmonitor=false","--no-pager",*args],
        cwd=root,env=ENV,stderr=sp.DEVNULL,timeout=5)

def snapshot(root):
    try:
        status=git(root,"status","--porcelain","-uall")
        stat=git(root,"diff","--no-ext-diff","--no-textconv","--stat","HEAD")
        digest=hashlib.sha256(git(root,"rev-parse","HEAD")+status+
            git(root,"diff","--no-ext-diff","--no-textconv","--binary","HEAD"))
        for name in git(root,"ls-files","--others","--exclude-standard","-z").split(b'\0'):
            if name:
                p=root/os.fsdecode(name)
                if p.is_symlink() or not p.is_file(): raise ValueError
                with p.open("rb") as f:
                    for part in iter(lambda:f.read(65536),b""): digest.update(part)
        return (status+stat).decode(errors="replace")[:5000] or "変更なし",digest.hexdigest()
    except Exception:
        return "未確認 • Git ルート・初回コミット・ファイル状態を確認",None

def excerpt(data):
    # Never forward raw log lines, even locally.
    kinds=re.findall(rb'\b(?:AssertionError|SyntaxError|TypeError|ValueError|ImportError|FAILED|ERROR|FAIL|PASS|OK)\b',data)
    return " / ".join(x.decode() for x in kinds[-6:]) or "抽出対象なし"

def evidence(argv,code,data):
    """Trust only the final standard unittest summary for direct Python invocations."""
    python=re.fullmatch(r"(?:pythonw?|py)(?:\d+(?:\.\d+)*)?(?:\.exe)?",Path(argv[0]).name.lower())
    args=argv[1:]
    while args and re.fullmatch(r"-(?:[BEIsSuqOP]+|3(?:\.\d+)?)",args[0]):
        args=args[1:]
    if not python or args[:2]!=["-m","unittest"]:
        return ("失敗" if code else "合格"),"終了コードのみ確認"
    match=re.search(rb"(?m)^Ran ([0-9]{1,9}) tests? in [0-9.]+s\n\n(OK|FAILED|NO TESTS RAN)(?: \(([^()\n]*)\))?\Z",
                    data.replace(b"\r\n",b"\n").rstrip())
    if not match:
        return ("失敗" if code else "未確認"),"unittest 件数不明"
    count=int(match[1])
    label=f"unittest 件数確認 {count}件"
    if count==0 and match[2] in (b"OK",b"NO TESTS RAN") and code in (0,5):
        return "未確認",label+" • 検出対象を確認"
    if code or match[2]==b"FAILED":
        return "失敗",label
    skipped=re.search(rb"\bskipped=(\d{1,9})\b",match[3] or b"")
    if skipped:
        n=int(skipped[1])
        label+=f"（スキップ {n}件）"
        if n>=count:
            return "未確認",label
    return ("合格" if count and match[2]==b"OK" else "未確認"),label


def execute(argv,root,stop,deadline,interactive=False):
    kw=dict(cwd=root,start_new_session=(os.name!="nt" and not interactive))
    if not interactive:
        kw.update(env=ENV,stdin=sp.DEVNULL,stdout=sp.PIPE,stderr=sp.STDOUT)
    elif os.name=="nt": kw.update(creationflags=sp.CREATE_NEW_PROCESS_GROUP)
    proc=sp.Popen(argv,**kw)
    tail=bytearray()
    def read():
        while chunk:=proc.stdout.read1(4096):
            tail.extend(chunk)
            del tail[:-32768]
    if not interactive:
        reader=threading.Thread(target=read,daemon=True)
        reader.start()
    while proc.poll() is None:
        if stop.wait(.1) or time.monotonic()>=deadline:
            if os.name=="nt":
                sp.run(["taskkill","/T","/F","/PID",str(proc.pid)],stdout=sp.DEVNULL)
            elif interactive: proc.terminate()
            else:
                try: os.killpg(proc.pid,signal.SIGKILL)
                except ProcessLookupError: pass
            try: proc.wait(timeout=2)
            except sp.TimeoutExpired: proc.kill(); proc.wait()
            if not interactive:
                reader.join(.3)
                if not reader.is_alive(): proc.stdout.close()
            raise InterruptedError
    if not interactive:
        reader.join(.3)
        if not reader.is_alive(): proc.stdout.close()
    return proc.returncode,excerpt(bytes(tail)),evidence(argv,proc.returncode,bytes(tail))

class Session:
    def __init__(self,root,checks,mode="manual",codex=None):
        self.root,self.checks,self.mode,self.codex=root,checks,mode,codex
        self.lock=threading.RLock()
        self.stop=threading.Event()
        self.yes=threading.Event()
        self.state=dict(project=root.name,mode=mode,busy=False,phase="待機中",result="未確認",
            rows=self.blank(),diff=snapshot(root)[0],history=[],prompt="",ticket="",count=0)

    def blank(self):
        return [dict(name=n,cmd=shlex.join(a),code=None,log="") for n,a in self.checks]

    def put(self,**changes):
        with self.lock: self.state.update(changes)

    def action(self,d):
        with self.lock:
            s=self.state
            if d["op"]=="stop":
                self.stop.set()
                return
            if d["op"]=="approve" and s["ticket"] and d.get("ticket")==s["ticket"]:
                self.put(ticket="")
                self.yes.set()
                return
            if s["busy"] or d["op"] not in ("check","loop"): raise ValueError
            limit=int(d["limit"])
            seconds=int(d["seconds"])
            tasks=[x.strip() for x in d["tasks"].splitlines() if x.strip()]
            if not 1<=limit<=10 or not 5<=seconds<=1800 or len(tasks)>10: raise ValueError
            if any(len(t)>300 or re.search(r'[\x00-\x1f]|(?:key|token|password|secret)\s*[:=]|sk-',t,re.I) for t in tasks): raise ValueError
            if self.mode=="demo" and len(self.checks)>1: tasks=[]
            if self.mode=="demo" and tasks and tasks!=["倍の値も確認"]: raise ValueError
            self.stop.clear()
            self.put(busy=True,phase="準備中",count=0,history=[],result="未確認",rows=self.blank())
            threading.Thread(target=self.run,args=(limit if d["op"]=="loop" else 0,seconds,tasks)).start()

    def run(self,limit,seconds,tasks):
        deadline=time.monotonic()+seconds
        def guard():
            if self.stop.is_set() or time.monotonic()>=deadline: raise InterruptedError
        def finish(msg):
            self.put(phase=msg)
        def progress(label):
            event="Codex • "+label
            self.put(phase=event,history=(self.state["history"]+[event])[-100:])
        count=0
        reviewed=None
        fixing=False
        active=""
        try:
            while True:
                guard()
                diff,before=snapshot(self.root)
                if limit and not before:
                    self.put(diff=diff,result="未確認")
                    return finish("Git 状態不明 • 連携停止")
                if reviewed and reviewed!=before:
                    return finish("承認後に変更あり • 中断")
                reviewed=None
                rows=self.blank()
                self.put(diff=diff,rows=rows,result="未確認")
                for i,(_,argv) in enumerate(self.checks):
                    guard()
                    if i and before and snapshot(self.root)[1]!=before:
                        self.put(diff=snapshot(self.root)[0],result="未確認")
                        return finish("検証中に変更あり • 次のコマンドを中止")
                    guard()
                    finish(f"検証 {i+1} / {len(rows)}")
                    code,log,(status,basis)=execute(argv,self.root,self.stop,deadline)
                    rows=[*rows]
                    rows[i]=dict(rows[i],code=code,log=log,status=status,basis=basis)
                    self.put(rows=rows)
                diff,after=snapshot(self.root)
                guard()
                failed=[f"#{i+1} exit {r['code']} {r['log']}" for i,r in enumerate(rows) if r["status"]=="失敗"]
                unknown=any(r["status"]=="未確認" for r in rows)
                result="失敗" if failed else "未確認" if unknown else "合格"
                if before!=after: result="未確認"
                entry=f"検証 {count+1}　{result}　"+", ".join(str(r["code"]) for r in rows)
                entry+="　"+" / ".join(r["basis"] for r in rows)
                self.put(diff=diff,result=result,history=self.state["history"]+[entry])
                if before!=after: return finish("検証中に変更あり • 再確認")
                if unknown: return finish("未確認の項目あり • テストの検出先・集計を確認")
                if not limit: return finish("検証終了")
                if not after: return finish("Git 状態不明 • 連携停止")
                if fixing and failed: return finish("修正後も失敗 • 停止")
                fixing=bool(failed)
                if not fixing:
                    if not tasks: return finish("検証終了 • 機能の確認は手動")
                    active=tasks.pop(0)
                if count>=limit: return finish("依頼回数の上限")
                prompt=("このプロジェクト内のみ。テストの緩和、コミット、外部送信、無関係な変更は禁止。"+
                    ("失敗だけを修正。"+" ".join(failed) if fixing else "次の作業のみ実施。")+
                    (" 目標 "+active if active else "")+" 検証条件 "+ " / ".join(f"#{i} {n}" for i,(n,_) in enumerate(self.checks,1)))
                self.yes.clear()
                self.put(prompt=prompt,ticket=secrets.token_hex(12),phase="承認待ち")
                while not self.yes.wait(.1): guard()
                guard()
                if self.mode!="manual" and snapshot(self.root)[1]!=after:
                    self.put(result="未確認")
                    return finish("別の変更を検出 • 中断")
                count+=1
                self.put(count=count,prompt="",phase="作業中 • 端末を確認",result="未確認",rows=self.blank(),
                         history=self.state["history"]+[f"依頼 {count}　"+("修正" if fixing else active)])
                guard()
                if self.mode=="demo":
                    if (self.root/"value.py").is_symlink(): raise ValueError
                    (self.root/"value.py").write_text("value = 2\n"+("" if fixing else "double = value * 2\n"))
                    if not fixing: self.checks.append(("倍の値が4",[sys.executable,"-B","-c","from value import double; assert double==4"]))
                elif self.mode=="server":
                    codex_bridge.run_turn(self.codex,self.root,prompt,guard,progress)
                elif self.mode=="codex":
                    code,_,_=execute([self.codex,"--sandbox","workspace-write","--ask-for-approval","on-request",prompt],self.root,self.stop,deadline,True)
                    if code: return finish(f"Codex 終了 {code} • 停止")
                guard()
                changes,current=snapshot(self.root)
                self.put(diff=changes)
                if not current or current==after: return finish("変更を確認できず停止")
                if self.mode in ("server","codex"):
                    self.yes.clear()
                    self.put(phase="再検証の承認待ち",ticket=secrets.token_hex(12),
                             prompt="端末で git diff HEAD と未追跡ファイルを確認してください。変更されたコードを本人権限で実行します。")
                    while not self.yes.wait(.1): guard()
                    reviewed=current
        except codex_bridge.BridgeError as e:
            self.put(result="未確認",phase="Codex • "+str(e),diff=snapshot(self.root)[0])
        except InterruptedError:
            self.put(result="未確認",phase="停止" if self.stop.is_set() else "時間上限",diff=snapshot(self.root)[0])
        except Exception as e:
            self.put(result="未確認",phase="実行不能 • "+type(e).__name__)
        finally:
            self.put(busy=False,ticket="",prompt="")

def server(session):
    token=secrets.token_urlsafe(32)
    page=(HERE/"ui.html").read_bytes()
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def reply(self,data,kind):
            self.send_response(200)
            self.send_header("Content-Type",kind+"; charset=utf-8")
            self.send_header("Cache-Control","no-store")
            self.send_header("Content-Security-Policy","default-src 'none'; frame-ancestors 'none'; connect-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'")
            self.send_header("Referrer-Policy","no-referrer")
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self):
            if self.path!="/" or self.headers.get("Host")!=host: return self.send_error(403)
            self.reply(page,"text/html")
        def do_POST(self):
            if (self.path!="/api" or self.headers.get("Host")!=host or self.headers.get("Origin")!="http://"+host
                or self.headers.get("X-Dev")!=token): return self.send_error(403)
            try:
                size=int(self.headers["Content-Length"])
                if not 1<=size<=16000: raise ValueError
                d=json.loads(self.rfile.read(size))
                if d["op"]!="state": session.action(d)
                with session.lock: data=json.dumps(session.state).encode()
            except (TypeError,ValueError,KeyError,AttributeError): return self.send_error(400)
            self.reply(data,"application/json")
    srv=http.server.ThreadingHTTPServer(("127.0.0.1",0),Handler)
    host="127.0.0.1:"+str(srv.server_port)
    return srv,"http://"+host+"/#"+token

def demo(root):
    git(root,"-c","init.templateDir=","init","-q")
    (root/"value.py").write_text("value = 1\n")
    git(root,"add","value.py")
    git(root,"-c","core.hooksPath="+str(root/".git"/"nohooks"),"-c","user.name=DevCheck","-c","user.email=demo@example.invalid","-c","commit.gpgsign=false","commit","-qm","fixture")
    return Session(root,[("値が2",[sys.executable,"-B","-c","from value import value; assert value==2"])],"demo")

def main():
    p=argparse.ArgumentParser()
    p.add_argument("project",nargs="?")
    p.add_argument("--check",action="append",nargs=2,metavar=("CONDITION","COMMAND"))
    modes=p.add_mutually_exclusive_group()
    modes.add_argument("--diagnose-thread", metavar="CODEX",
                       help="一時 Git でスレッド作成・権限・購読解除を確認（推論なし）")
    modes.add_argument("--diagnose-codex", metavar="CODEX",
                       help="隔離した一時ホームで初期接続のみ確認")
    modes.add_argument("--codex")
    modes.add_argument("--codex-server",metavar="CODEX")
    p.add_argument("--no-browser",action="store_true")
    a=p.parse_args()
    if a.diagnose_codex or a.diagnose_thread:
        path=Path(a.diagnose_codex or a.diagnose_thread)
        if a.project or a.check or not path.is_absolute() or path.name not in ("codex","codex.exe"):
            p.error("診断は公式 codex の絶対パスだけを指定してください")
        if not path.is_file() or not os.access(path,os.X_OK):
            p.error("CLI が見つからないか実行できません")
        try:
            codex_bridge.diagnose(str(path),check_thread=bool(a.diagnose_thread),
                                  progress=lambda msg: print(msg,flush=True))
        except KeyboardInterrupt:
            p.exit(130,"診断を中止しました。作業依頼は送っていません。\n")
        except codex_bridge.BridgeError as e:
            p.error(str(e))
        except Exception:
            p.error("初期接続失敗 • CLI の版、実行権限と標準入出力を確認")
        if a.diagnose_thread:
            print("一時スレッド診断 OK • CLI 正常終了 • 認証・推論・編集は未確認")
            return
        print("初期接続 OK • initialize 応答受信 / initialized 送信 • 認証・推論は未確認")
        return
    a.codex=a.codex or a.codex_server
    if not GIT: p.error("Git が必要です")
    with tempfile.TemporaryDirectory(prefix="devcheck-") as tmp:
        if not a.project:
            if a.check or a.codex: p.error("プロジェクトを指定してください")
            session=demo(Path(tmp))
        else:
            root=Path(a.project).resolve(strict=True)
            if not a.check or not root.is_dir() or root in (Path.home(),Path(root.anchor)): p.error("対象と --check を確認")
            checks=[]
            for name,line in a.check:
                argv=shlex.split(line)
                exe=shutil.which(argv[0]) if argv else None
                if len(name)>150 or re.search(r"[\x00-\x1f]|(?:key|token|password|secret)\s*[:=]|sk-",name,re.I) or not name.strip() or not exe or Path(exe).suffix.lower() in (".bat",".cmd"): p.error("検証条件・実行ファイルを確認")
                argv[0]=str(Path(exe).absolute())
                checks.append((name,argv))
            if a.codex:
                path=Path(a.codex)
                if not path.is_absolute() or not path.is_file() or path.name not in ("codex","codex.exe") or root in path.resolve().parents: p.error("公式 codex の絶対パスを指定")
            session=Session(root,checks,"server" if a.codex_server else "codex" if a.codex else "manual",a.codex)
        if git(session.root,"rev-parse","--show-prefix").strip(): p.error("Git ルートから起動")
        key=hashlib.sha256(os.path.normcase(str(session.root)).encode()).hexdigest()
        lock=Path(tempfile.gettempdir())/("devcheck-"+key+".lock")
        try: lock.mkdir(mode=0o700)
        except FileExistsError: p.error("同じ対象が起動中、または残存ロック "+str(lock))
        try:
            srv,url=server(session)
            print(url,flush=True)
            if not a.no_browser: webbrowser.open(url)
            try: srv.serve_forever()
            except KeyboardInterrupt: pass
            finally:
                session.stop.set()
                srv.server_close()
                while session.state["busy"]: time.sleep(.1)
        finally: lock.rmdir()

if __name__=="__main__": main()
