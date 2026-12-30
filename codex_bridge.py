"""One ephemeral Codex app-server thread per approved request (stdio only)."""
import json
import os
import queue
import signal
import subprocess
import threading
import time


class BridgeError(Exception):
    """Only locally authored messages are safe to display."""


def run_turn(executable, root, prompt, guard, progress):
    proc = subprocess.Popen(
        [executable, "app-server", "--listen", "stdio://"],
        cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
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

    def write():
        try:
            with proc.stdin:
                while (line := outbox.get()) is not None:
                    proc.stdin.write(line)
                    proc.stdin.flush()
        except OSError:
            pass

    writer = threading.Thread(target=write, daemon=True)
    writer.start()

    def send(message):
        outbox.put_nowait(json.dumps(message, ensure_ascii=False).encode() + b"\n")

    def receive(response=None):
        while True:
            guard()
            try:
                line = inbox.get(timeout=.1)
            except queue.Empty:
                if reader.is_alive():
                    continue
                raise BridgeError("通信終了または受信上限")
            msg = json.loads(line)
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
                if response is None or msg["id"] != response or "error" in msg:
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
        receive(1)
        send({"method": "initialized", "params": {}})
        guard()
        send({"id": 2, "method": "thread/start", "params": {
            "cwd": str(root), "ephemeral": True, "approvalPolicy": "on-request",
            "sandbox": "workspace-write"}})
        thread = receive(2)["thread"]["id"]
        if not isinstance(thread, str) or not thread:
            raise BridgeError("スレッド識別不能")
        guard()
        send({"id": 3, "method": "turn/start", "params": {
            "threadId": thread, "cwd": str(root), "approvalPolicy": "on-request",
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
            proc.wait(timeout=.5)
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
    if proc.returncode:
        raise BridgeError("CLI 異常終了")
