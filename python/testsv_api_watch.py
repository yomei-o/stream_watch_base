"""常駐させるもの（ストリームの受信・解析など）の起動・停止。C++ 版は cpp/main/testsv_api_watch.h。

両方とも同じ API・同じ fail message・同じ DATA_ROOT の置き方。片方だけ直さないこと。
何を常駐させるかは spec/watchers.json（WATCHERS_SPEC で場所を変えられる）。

POST /api/watch/v0/config {}              → {"user", "company": {"id", "name"} か null, "runner"}（会社に入っていなくても答える）
POST /api/watch/v0/list   {}              → {"runner", "watchers": [状態, ...]}
POST /api/watch/v0/start  {"name": 名前}  → {"watcher": 状態}
POST /api/watch/v0/stop   {"name": 名前}  → {"watcher": 状態}
POST /api/watch/v0/log    {"name": 名前, "lines": 1〜200（既定 30）} → {"lines": [...]}

状態 = {"name", "title", "state": stopped | starting | running | stopping, "desired", "running", "event", "event_time"}
ログインしていて、会社に入っている人が使える（いまは会社を問わず同じものを操作する）。

runner（ECS_CLUSTER があれば ecs、無ければ local）:
  ecs   ECS のサービス ECS_SERVICE_PREFIX + 名前 の desiredCount を 1 / 0 にする。ログは CloudWatch Logs の
        LOG_GROUP_PREFIX + 名前 の最新のストリーム
  local 子プロセスとして動かす。DATA_ROOT/watch/<名前>/ に pid（動いているプロセス）、state.json（最後の操作）、
        log.txt（標準出力と標準エラー）。停止は POSIX では SIGTERM、Windows では TerminateProcess（強制終了）
"""
import json
import os
import subprocess
import sys
import time

import app_common as app
import aws_client as awsc
from testsv_api_common import data_root, fail, make, who
from fastapi import APIRouter

router = APIRouter()

_SPEC = None
LOCAL_START_WAIT = 2.0  # s。起動してすぐ落ちたら（コマンドが無いなど）分かるように少し待つ
LOG_TAIL_BYTES = 256 * 1024  # ログは最後のこれだけを読む


def watchers_spec():
    global _SPEC
    if _SPEC is None:
        cand = [app.env("WATCHERS_SPEC")] if app.env("WATCHERS_SPEC") else []
        cand += ["spec/watchers.json", "../spec/watchers.json"]
        for c in cand:
            j = app.read_json_file(c)
            if isinstance(j, dict) and isinstance(j.get("watchers"), dict):
                print("watch: watchers from %s" % c, file=sys.stderr)
                _SPEC = j
                break
        else:
            print("watch: spec/watchers.json not found", file=sys.stderr)
            _SPEC = {"watchers": {}}
    return _SPEC


def runner():
    return "ecs" if app.env("ECS_CLUSTER") else "local"


def find_watcher(p):
    name = p.get("name") if isinstance(p, dict) else None
    if not isinstance(name, str) or name not in watchers_spec()["watchers"]:
        return None, None
    return name, watchers_spec()["watchers"][name]


# ---- local: 子プロセス ----

def wdir(name):
    return os.path.join(data_root(), "watch", name)


def read_pid(name):
    try:
        with open(os.path.join(wdir(name), "pid"), encoding="utf-8") as f:
            return int(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def pid_alive(pid):
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong(0)
        ok = k.GetExitCodeProcess(h, ctypes.byref(code))
        k.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        if os.waitpid(pid, os.WNOHANG)[0] == pid:  # 自分の子で、もう終わっていた
            return False
    except ChildProcessError:
        pass
    except OSError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def write_state(name, action, message):
    app.write_file(os.path.join(wdir(name), "state.json"),
                   json.dumps({"action": action, "message": message, "time": time.time()}).encode("utf-8"))


def local_status(name, spec):
    st = app.read_json_file(os.path.join(wdir(name), "state.json"))
    st = st if isinstance(st, dict) else {}
    alive = pid_alive(read_pid(name))
    want = 1 if st.get("action") == "start" else 0
    if alive:
        state = "running" if want else "stopping"
    else:
        state = "stopped"
    return {"name": name, "title": spec.get("title", name), "state": state, "desired": want,
            "running": 1 if alive else 0, "event": st.get("message", ""), "event_time": float(st.get("time", 0) or 0)}


def local_command(spec):
    py = app.env("PYTHON") or ("python" if os.name == "nt" else "python3")
    root = app.env("WATCH_ROOT") or "."
    return [str(a).replace("{python}", py).replace("{root}", root) for a in spec.get("local", [])]


def local_start(name, spec):
    if pid_alive(read_pid(name)):
        return ""
    args = local_command(spec)
    if not args:
        return "no local command for " + name
    os.makedirs(wdir(name), exist_ok=True)
    log = open(os.path.join(wdir(name), "log.txt"), "ab")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000  # CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True
    try:
        pr = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **kw)
    except OSError:
        log.close()
        return "cannot start: " + args[0]
    log.close()
    app.write_file(os.path.join(wdir(name), "pid"), str(pr.pid).encode("utf-8"))
    write_state(name, "start", "started (pid %d)" % pr.pid)
    t0 = time.time()
    while time.time() - t0 < LOCAL_START_WAIT:
        if pr.poll() is not None:
            write_state(name, "stop", "exited right after start (code %s)" % pr.returncode)
            return "exited right after start (code %s)" % pr.returncode
        time.sleep(0.1)
    return ""


def local_stop(name):
    pid = read_pid(name)
    write_state(name, "stop", "stop requested")
    if not pid_alive(pid):
        return ""
    try:
        if os.name == "nt":
            import ctypes
            k = ctypes.windll.kernel32
            h = k.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
            if h:
                k.TerminateProcess(h, 1)
                k.CloseHandle(h)
        else:
            import signal
            os.kill(pid, signal.SIGTERM)
    except OSError:
        return "cannot stop pid %d" % pid
    return ""


def local_log(name, lines):
    try:
        with open(os.path.join(wdir(name), "log.txt"), "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            start = max(0, size - LOG_TAIL_BYTES)
            f.seek(start)
            data = f.read()
    except OSError:
        return []
    if start > 0:  # 途中から読んだので、最初の行は切れている（文字の途中かもしれない）
        data = data[data.find(b"\n") + 1:] if b"\n" in data else b""
    out = data.decode("utf-8", "replace").replace("\r\n", "\n").split("\n")
    if out and out[-1] == "":
        out.pop()
    return out[-lines:]


# ---- ecs: ECS のサービス ----

def ecs_names(name):
    return app.env("ECS_CLUSTER"), app.env("ECS_SERVICE_PREFIX") + name, app.env("LOG_GROUP_PREFIX") + name


def ecs_status(name, spec):
    cluster, service, _ = ecs_names(name)
    d, err = awsc.ecs_describe_service(cluster, service)
    if d is None:
        return None, err
    desired, running, pending = d["desired"], d["running"], d["pending"]
    if desired > 0:
        state = "running" if running > 0 else "starting"
    else:
        state = "stopping" if running + pending > 0 else "stopped"
    return {"name": name, "title": spec.get("title", name), "state": state, "desired": desired,
            "running": running, "event": d["event"], "event_time": d["event_time"]}, ""


# ---- API ----

def status_of(name, spec):
    if runner() == "ecs":
        return ecs_status(name, spec)
    return local_status(name, spec), ""


def api_config(db, p, auth, req):
    """画面がログインした人と会社を知るため。会社に入っていない人にも答える（画面が案内を出す）"""
    w = who(db, auth, False)
    if w.err:
        return fail(w.err)
    return {"status": "success", "user": w.user, "runner": runner(),
            "company": {"id": w.company, "name": w.company_name} if w.company else None}


def api_list(db, p, auth, req):
    w = who(db, auth)
    if w.err:
        return fail(w.err)
    out = []
    for name, spec in watchers_spec()["watchers"].items():
        s, err = status_of(name, spec)
        if s is None:
            return fail(err)
        out.append(s)
    return {"status": "success", "runner": runner(), "watchers": out}


def _start_stop(db, p, auth, start):
    w = who(db, auth)
    if w.err:
        return fail(w.err)
    name, spec = find_watcher(p)
    if name is None:
        return fail("no such watcher")
    if runner() == "ecs":
        cluster, service, _ = ecs_names(name)
        ok, err = awsc.ecs_set_desired(cluster, service, 1 if start else 0)
        if not ok:
            return fail(err)
    else:
        err = local_start(name, spec) if start else local_stop(name)
        if err:
            return fail(err)
    s, err = status_of(name, spec)
    if s is None:
        return fail(err)
    print("watch: %s %s by %s" % ("start" if start else "stop", name, w.user), file=sys.stderr)
    return {"status": "success", "watcher": s}


def api_start(db, p, auth, req):
    return _start_stop(db, p, auth, True)


def api_stop(db, p, auth, req):
    return _start_stop(db, p, auth, False)


def api_log(db, p, auth, req):
    w = who(db, auth)
    if w.err:
        return fail(w.err)
    name, spec = find_watcher(p)
    if name is None:
        return fail("no such watcher")
    n = p.get("lines", 30)
    if not isinstance(n, int) or isinstance(n, bool) or n < 1 or n > 200:
        return fail("lines must be 1..200")
    if runner() == "ecs":
        lines, err = awsc.logs_tail(ecs_names(name)[2], n)
        if err:
            return fail(err)
    else:
        lines = local_log(name, n)
    return {"status": "success", "lines": lines}


for _name, _fn in [("config", api_config), ("list", api_list), ("start", api_start), ("stop", api_stop), ("log", api_log)]:
    router.add_api_route("/watch/v0/" + _name, make(_fn), methods=["POST"])

print("watch: runner=%s" % runner(), file=sys.stderr)
watchers_spec()
