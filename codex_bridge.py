"""One ephemeral Codex app-server thread per approved request (stdio only)."""
import json
import os
from pathlib import Path
import tempfile
import queue
import signal
import subprocess
import threading
import time


class BridgeError(Exception):
    """Only locally authored messages are safe to display."""


def diagnose(executable):
    """Handshake only. Isolate user settings, project configuration and API keys."""
    deadline = time.monotonic() + 8

    def guard():
        if time.monotonic() >= deadline:
            raise BridgeError("初期接続が時間切れになりました")

    with tempfile.TemporaryDirectory(prefix="devcheck-probe-") as home:
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "PATHEXT"}}
        for name in ("HOME", "USERPROFILE", "CODEX_HOME", "APPDATA", "LOCALAPPDATA",
                     "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "TMPDIR", "TEMP", "TMP"):
            env[name] = home
        _session(executable, Path(home), None, guard, lambda _: None, env)


def run_turn(executable, root, prompt, guard, progress):
    if not isinstance(prompt, str) or not prompt.strip():
        raise BridgeError("依頼内容がありません")
    _session(executable, root, prompt, guard, progress, None)


def _session(executable, root, prompt, guard, progress, env):
    proc = subprocess.Popen(
        [executable, "app-server", "--listen", "stdio://"],
        cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, start_new_session=os.name != "nt",
    )
    inbox = queue.Queue(16)
    closing = threading.Event()
    thread = turn = None
    complete = False

    def read():
        try:
            while not closing.is_set():
                line = proc.stdout.readline(1024 * 1024 + 1)
                if not line or len(line) > 1024 * 1024:
                    return
                while not closing.is_set():
                    try:
                        inbox.put(line, timeout=.1)
                        break
                    except queue.Full:
                        continue
        finally:
            proc.stdout.close()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()

    # A stalled CLI must not block the deadline monitor on a full stdin pipe.
    outbox = queue.Queue(8)

    acknowledged = threading.Event()

    def write():
        try:
            with proc.stdin:
                while (entry := outbox.get()) is not None:
                    line, is_ack = entry
                    proc.stdin.write(line)
                    proc.stdin.flush()
                    if is_ack:
                        acknowledged.set()
        except OSError:
            pass

    writer = threading.Thread(target=write, daemon=True)
    writer.start()

    def send(message):
        outbox.put_nowait((json.dumps(message, ensure_ascii=False).encode() + b"\n",
                           message.get("method") == "initialized"))

    def receive(response=None):
        while True:
            guard()
            try:
                line = inbox.get(timeout=.1)
            except queue.Empty:
                if reader.is_alive():
                    continue
                raise BridgeError("通信終了または受信上限")
            try:
                msg = json.loads(line)
            except (ValueError, RecursionError):
                raise BridgeError("JSON 応答エラー") from None
            if not isinstance(msg, dict):
                raise BridgeError("応答形式エラー")
            method = msg.get("method")
            if "id" in msg:
                if method:
                    # Never accept elevation, new roots, network or session grants.
                    if method in ("item/commandExecution/requestApproval",
                                  "item/fileChange/requestApproval"):
                        send({"id": msg["id"], "result": {"decision": "decline"}})
                    elif method == "item/permissions/requestApproval":
                        send({"id": msg["id"], "result": {"permissions": {}, "scope": "turn"}})
                    raise BridgeError("追加権限または未対応の要求を拒否")
                if (response is None or type(msg["id"]) is not int or msg["id"] != response
                        or "error" in msg or not isinstance(msg.get("result"), dict)):
                    raise BridgeError("応答エラー • 認証とCLIの版を確認")
                return msg["result"]
            params = msg.get("params", {})
            if method == "error" and not params.get("willRetry"):
                raise BridgeError("処理エラー")
            if response is not None:
                continue
            if params.get("threadId") != thread:
                continue
            if method == "turn/completed" and params["turn"]["id"] == turn:
                if params["turn"]["status"] != "completed":
                    raise BridgeError("作業失敗または中断")
                return
            if method in ("item/started", "item/completed") and params.get("turnId") == turn:
                label = {"commandExecution": "コマンド", "fileChange": "ファイル変更",
                         "agentMessage": "応答", "reasoning": "推論",
                         "mcpToolCall": "外部ツール"}.get(params["item"]["type"])
                if label:
                    progress(label + (" 開始" if method == "item/started" else " 終了"))

    try:
        guard()
        progress("接続中")
        send({"id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "haru_devcheck", "title": "DevCheck", "version": "0.2.0"}}})
        hello = receive(1)
        if not isinstance(hello.get("userAgent"), str) or not hello["userAgent"]:
            raise BridgeError("初期化応答に CLI 情報がありません")
        send({"method": "initialized", "params": {}})
        if prompt is not None:
            guard()
            send({"id": 2, "method": "thread/start", "params": {
                "cwd": str(root), "ephemeral": True, "approvalPolicy": "on-request", "approvalsReviewer": "user",
                "sandbox": "workspace-write"}})
            settings = receive(2)
            policy = settings.get("sandbox") or {}
            if (settings.get("approvalPolicy") != "on-request"
                    or settings.get("approvalsReviewer") != "user"
                    or settings.get("cwd") != str(root)
                    or not isinstance(policy, dict)
                    or policy.get("type") != "workspaceWrite"
                    or policy.get("networkAccess", False) is not False
                    or policy.get("writableRoots", []) not in ([], [str(root)])):
                raise BridgeError("CLI の権限・作業場所が指定と異なるため依頼を中止")
            thread = settings["thread"]["id"]
            if not isinstance(thread, str) or not thread:
                raise BridgeError("スレッド識別不能")
            guard()
            send({"id": 3, "method": "turn/start", "params": {
                "threadId": thread, "cwd": str(root), "approvalPolicy": "on-request", "approvalsReviewer": "user",
                "sandboxPolicy": {"type": "workspaceWrite", "writableRoots": [str(root)],
                                  "networkAccess": False, "excludeTmpdirEnvVar": True,
                                  "excludeSlashTmp": True},
                "input": [{"type": "text", "text": prompt}]}})
            turn = receive(3)["turn"]["id"]
            if not isinstance(turn, str) or not turn:
                raise BridgeError("作業識別不能")
            progress("作業開始")
            receive()
            complete = True
            progress("作業終了")
    finally:
        if thread and turn and not complete and proc.poll() is None:
            try:
                send({"id": 4, "method": "turn/interrupt",
                      "params": {"threadId": thread, "turnId": turn}})
                time.sleep(.15)
            except OSError:
                pass
        closing.set()
        outbox.put_nowait(None)
        try:
            proc.wait(timeout=2 if prompt is None else .5)
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.kill()
            proc.wait()
        reader.join(.3)
        writer.join(.3)
    if not acknowledged.is_set():
        raise BridgeError("initialized 送信失敗")
    if proc.returncode:
        raise BridgeError("CLI 異常終了")
