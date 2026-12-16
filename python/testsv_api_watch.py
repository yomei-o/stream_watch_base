"""常駐させるもの（ストリームの受信・解析など）を、プロジェクトごとに起動・停止する。C++ 版は cpp/main/testsv_api_watch.h。

両方とも同じ API・同じ fail message・同じ DATA_ROOT の置き方。片方だけ直さないこと。
何を常駐させられるか（種類）は spec/watchers.json（WATCHERS_SPEC で場所を変えられる）。
プロジェクトは会社ごと（lambda_batch_base のプロジェクトと同じ）。1 プロジェクト = 動かすもの 1 つ。

POST /api/watch/v0/config          {}                     → {"user", "company": {"id", "name"} か null, "runner",
                                                              "types": [{"type", "title"}, ...]}（会社に入っていなくても答える）
POST /api/watch/v0/project_create  {"name", "type"}       → {"project_id"}
POST /api/watch/v0/project_list    {}                     → {"runner", "projects": [状態, ...]}（新しい順）
POST /api/watch/v0/project_rename  {"project_id", "name"} → {}
POST /api/watch/v0/project_delete  {"project_id"}         → {}（動いていれば止めてから消す）
POST /api/watch/v0/start           {"project_id"}         → {"project": 状態}
POST /api/watch/v0/stop            {"project_id"}         → {"project": 状態}
POST /api/watch/v0/log             {"project_id", "lines": 1〜200（既定 30）} → {"lines": [...]}

状態 = {"project_id", "name", "type", "title", "user", "created_at",
        "state": stopped | starting | running | stopping | crashed（動かしておくはずが止まっている）,
        "desired": 0/1, "running": 0/1, "event", "event_time"}
動かすものには環境変数 PROJECT_ID と PROJECT_NAME を渡す。
落ちたときの立て直しは種類の restart（ECS の restartPolicy と同じ意味）。ecs はタスク定義の restartPolicy に同じ値を書いて
ECS が同じタスクの中で立て直す。local はこのサーバが子を見張って同じ決まりで立て直す。

runner（ECS_CLUSTER があれば ecs、無ければ local）:
  ecs   Fargate のタスクをプロジェクトごとに 1 つ立てる（RunTask、startedBy = project_id）。タスク定義は
        ECS_TASK_PREFIX + 種類、コンテナ名は種類、ネットワークは ECS_SUBNETS / ECS_SECURITY_GROUPS（カンマ区切り）、
        ECS_PUBLIC_IP=1 なら公開 IP。ログは CloudWatch Logs の LOG_GROUP_PREFIX + 種類 の
        「種類/種類/タスク ID」（タスク定義の awslogs-stream-prefix は種類にしておく）
  local 子プロセスとして動かす。DATA_ROOT/watch/<project_id>/log.txt（標準出力と標準エラー）、pid は DB。
        停止は POSIX では SIGTERM、Windows では TerminateProcess（強制終了）
"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time

import app_common as app
import aws_client as awsc
import model_watch
from database import SessionLocal, engine
from testsv_api_common import data_root, fail, make, who
from fastapi import APIRouter

router = APIRouter()
WP = model_watch.WatchProject
model_watch.Base.metadata.create_all(bind=engine, tables=[WP.__table__])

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


def type_spec(t):
    ws = watchers_spec()["watchers"]
    return ws.get(t) if isinstance(t, str) and isinstance(ws.get(t), dict) else None


_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def get_project_id(p):
    v = p.get("project_id") if isinstance(p, dict) else None
    return v if isinstance(v, str) and _ID_RE.match(v) else None


def get_name(p):
    """プロジェクト名: 前後の空白を除いて 1〜100 文字、改行などの制御文字なし"""
    v = p.get("name") if isinstance(p, dict) else None
    if not isinstance(v, str):
        return None
    v = v.strip(" \t\r\n\f\v")
    if not 1 <= len(v) <= 100 or any(ord(c) < 32 or ord(c) == 127 for c in v):
        return None
    return v


def find_project(db, co, project_id):
    return db.query(WP).filter(WP.project_id == project_id, WP.company == co, WP.status == "active").first()


def set_event(row, msg):
    row.event, row.event_time = msg, app.now_str()
    row.updated_at = row.event_time


def project_env(row):
    return {"PROJECT_ID": row.project_id, "PROJECT_NAME": row.name}


# ---- local: 子プロセス ----

def wdir(project_id):
    return os.path.join(data_root(), "watch", project_id)


def task_pid(row):
    try:
        return int(row.task or 0)
    except ValueError:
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
    # 自分の子の後始末（waitpid）は見張りのスレッドだけがする（終了コードを取るため）。ここでは覗くだけ
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def local_command(spec):
    py = app.env("PYTHON") or ("python" if os.name == "nt" else "python3")
    root = app.env("WATCH_ROOT") or "."
    return [str(a).replace("{python}", py).replace("{root}", root) for a in spec.get("local", [])]


def restart_policy(spec):
    """spec の restart（ECS の restartPolicy と同じ意味）→ (enabled, ignored_exit_codes, restart_attempt_period 秒)"""
    r = spec.get("restart") if isinstance(spec.get("restart"), dict) else {}
    codes = [c for c in r.get("ignored_exit_codes", []) if isinstance(c, int) and not isinstance(c, bool)] \
        if isinstance(r.get("ignored_exit_codes"), list) else []
    period = r.get("restart_attempt_period", 300)
    if not isinstance(period, int) or isinstance(period, bool) or period < 0:
        period = 300
    return r.get("enabled") is True, codes, period


def exit_code_of(rc):
    """シグナルで終わったものは 128 + シグナル番号（C++ 版・シェルと同じ）"""
    return 128 - rc if rc < 0 else rc


def spawn(project_id, env, spec):
    """子プロセスを立てる。(Popen, "") か (None, fail の message)"""
    args = local_command(spec)
    if not args:
        return None, "no local command"
    os.makedirs(wdir(project_id), exist_ok=True)
    log = open(os.path.join(wdir(project_id), "log.txt"), "ab")
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | 0x08000000  # CREATE_NO_WINDOW
    else:
        kw["start_new_session"] = True
    try:
        pr = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                              env=dict(os.environ, **env), **kw)
    except OSError:
        return None, "cannot start: " + args[0]
    finally:
        log.close()
    return pr, ""


# ---- 見張り: 子プロセスが終わったら、restart の決まりで立て直す（ECS の restartPolicy と同じ決まり）----
# 立て直すのは: 止める操作をしていない、プロジェクトが「動かしておく」のまま、終了コードが ignored_exit_codes に無い、
# restart_attempt_period 秒以上動いていた。立て直さないときは event に終了コードを書く（画面は crashed になる）。
# 見張るのはこのサーバが立てた子だけ（サーバを立て直す前から動いているものは立て直さない）。

class Monitor:
    def __init__(self):
        self.stop = False   # 止める操作をした


_MON_LOCK = threading.Lock()
_MONITORS = {}   # project_id → Monitor


def start_monitor(project_id, pr, spec, started):
    m = Monitor()
    with _MON_LOCK:
        old = _MONITORS.get(project_id)
        if old:
            old.stop = True
        _MONITORS[project_id] = m
    threading.Thread(target=watch_child, args=(project_id, pr, spec, m, started), daemon=True).start()


def watch_child(project_id, pr, spec, m, t0):
    """t0: 子を立てた時刻（どれだけ動いたかはここから数える）"""
    enabled, ignored, period = restart_policy(spec)
    while True:
        code = exit_code_of(pr.wait())
        ran = time.time() - t0
        db = SessionLocal()
        try:
            row = db.query(WP).filter(WP.project_id == project_id, WP.status == "active").first()
            if m.stop or row is None or not row.desired or row.task != str(pr.pid):
                return
            if not enabled or code in ignored or ran < period:
                set_event(row, "exited (code %d)" % code)
                db.commit()
                return
            started_at = time.time()
            nxt, err = spawn(project_id, project_env(row), spec)
            if nxt is None:
                set_event(row, err)
                db.commit()
                return
            row.task = str(nxt.pid)
            set_event(row, "restarted after exit %d (pid %d)" % (code, nxt.pid))
            db.commit()
            print("watch: restart %s after exit %d" % (project_id, code), file=sys.stderr)
            pr, t0 = nxt, started_at
        except Exception as e:
            print("watch: monitor %s: %s" % (project_id, e), file=sys.stderr)
            return
        finally:
            db.close()


def local_start(row, spec):
    """起動できなければ fail の message、できれば空文字"""
    if pid_alive(task_pid(row)):
        return ""
    if not local_command(spec):
        return "no local command for " + row.type
    t0 = time.time()
    pr, err = spawn(row.project_id, project_env(row), spec)
    if pr is None:
        return err
    row.task = str(pr.pid)
    while time.time() - t0 < LOCAL_START_WAIT:
        if pr.poll() is not None:
            return "exited right after start (code %d)" % exit_code_of(pr.returncode)
        time.sleep(0.1)
    set_event(row, "started (pid %d)" % pr.pid)
    start_monitor(row.project_id, pr, spec, t0)
    return ""


def local_stop(row):
    with _MON_LOCK:
        m = _MONITORS.get(row.project_id)
    if m:
        m.stop = True   # 止めたものは見張りが立て直さない
    pid = task_pid(row)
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


def local_log(project_id, lines):
    try:
        with open(os.path.join(wdir(project_id), "log.txt"), "rb") as f:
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


# ---- ecs: Fargate のタスク ----

def csv_env(name):
    return [x.strip() for x in app.env(name).split(",") if x.strip()]


def ecs_start(row):
    arn, err = awsc.ecs_run_task(app.env("ECS_CLUSTER"), app.env("ECS_TASK_PREFIX") + row.type, row.type,
                                 row.project_id, project_env(row), csv_env("ECS_SUBNETS"),
                                 csv_env("ECS_SECURITY_GROUPS"), app.env("ECS_PUBLIC_IP") == "1")
    if not arn:
        return err
    row.task = arn
    set_event(row, "task started " + arn.rsplit("/", 1)[-1])
    return ""


def ecs_log_names(row):
    task_id = (row.task or "").rsplit("/", 1)[-1]
    return app.env("LOG_GROUP_PREFIX") + row.type, "%s/%s/%s" % (row.type, row.type, task_id)


# ---- 状態 ----

def project_json(row, info):
    """info: ecs ならそのタスクの DescribeTasks の結果（無ければ None）。local では使わない"""
    spec = type_spec(row.type) or {}
    event, event_time = row.event or "", row.event_time or ""
    if runner() == "ecs":
        last = info["last"] if info else "STOPPED"
        if last == "STOPPED":
            alive, busy = False, False
            if info:
                event = info["reason"] + ("" if info["exit_code"] is None else " (exit %s)" % info["exit_code"])
                event_time = app.utc_str(info["stopped_at"]) if info["stopped_at"] else event_time
        else:
            alive, busy = last == "RUNNING", last != "RUNNING"
    else:
        alive, busy = pid_alive(task_pid(row)), False
    if row.desired:
        state = "running" if alive else ("starting" if busy else ("crashed" if row.task else "stopped"))
    else:
        state = "stopping" if alive or busy else "stopped"
    return {"project_id": row.project_id, "name": row.name, "type": row.type, "title": spec.get("title", row.type),
            "user": row.user, "created_at": row.created_at, "state": state, "desired": int(row.desired),
            "running": 1 if alive else 0, "event": event, "event_time": event_time}


def ecs_infos(rows):
    arns = [r.task for r in rows if r.task]
    if runner() != "ecs" or not arns:
        return {}, ""
    return awsc.ecs_describe_tasks(app.env("ECS_CLUSTER"), arns)


def is_alive(row):
    """(動いているか, err)。ecs では止まりきっていないものも動いているとみなす"""
    if runner() != "ecs":
        return pid_alive(task_pid(row)), ""
    if not row.task:
        return False, ""
    infos, err = ecs_infos([row])
    if err:
        return False, err
    info = infos.get(row.task)
    return bool(info) and info["last"] != "STOPPED", ""


# ---- API ----

def api_config(db, p, auth, req):
    """画面がログインした人と会社を知るため。会社に入っていない人にも答える（画面が案内を出す）"""
    w = who(db, auth, False)
    if w.err:
        return fail(w.err)
    types = [{"type": k, "title": v.get("title", k)} for k, v in sorted(watchers_spec()["watchers"].items())]
    return {"status": "success", "user": w.user, "runner": runner(), "types": types,
            "company": {"id": w.company, "name": w.company_name} if w.company else None}


def api_project_create(db, p, auth, req):
    w = who(db, auth)
    if w.err:
        return fail(w.err)
    t = p.get("type")
    if type_spec(t) is None:
        return fail("bad type")
    name = get_name(p)
    if name is None:
        return fail("bad name")
    project_id = app.random_hex(16)
    now = app.now_str()
    db.add(WP(project_id=project_id, company=w.company, name=name, type=t, user=w.user, status="active",
              desired=0, task="", event="", event_time="", created_at=now, updated_at=now))
    db.commit()
    return {"status": "success", "project_id": project_id}


def api_project_list(db, p, auth, req):
    w = who(db, auth)
    if w.err:
        return fail(w.err)
    rows = db.query(WP).filter(WP.company == w.company, WP.status == "active").order_by(WP.id.desc()).all()
    infos, err = ecs_infos(rows)
    if err:
        return fail(err)
    return {"status": "success", "runner": runner(), "projects": [project_json(r, infos.get(r.task)) for r in rows]}


def _get_row(db, p, auth):
    """(w, row, fail)"""
    w = who(db, auth)
    if w.err:
        return w, None, fail(w.err)
    project_id = get_project_id(p)
    if not project_id:
        return w, None, fail("project_id is required")
    row = find_project(db, w.company, project_id)
    if row is None:
        return w, None, fail("no such project")
    return w, row, None


def api_project_rename(db, p, auth, req):
    w, row, f = _get_row(db, p, auth)
    if f:
        return f
    name = get_name(p)
    if name is None:
        return fail("bad name")
    row.name, row.updated_at = name, app.now_str()
    db.commit()
    return {"status": "success"}


def stop_row(row):
    row.desired = 0
    if runner() == "ecs":
        alive, err = is_alive(row)
        if err:
            return err
        if alive:
            ok, err = awsc.ecs_stop_task(app.env("ECS_CLUSTER"), row.task, "stopped from the watch page")
            if not ok:
                return err
    else:
        err = local_stop(row)
        if err:
            return err
    set_event(row, "stop requested")
    return ""


def api_project_delete(db, p, auth, req):
    w, row, f = _get_row(db, p, auth)
    if f:
        return f
    err = stop_row(row)
    if err:
        db.rollback()
        return fail(err)
    row.status = "deleted"
    db.commit()
    if runner() != "ecs":
        for _ in range(20):   # Windows: 止めたプロセスがログを閉じるまで少し待つ
            shutil.rmtree(wdir(row.project_id), ignore_errors=True)
            if not os.path.exists(wdir(row.project_id)):
                break
            time.sleep(0.1)
    print("watch: delete %s by %s" % (row.project_id, w.user), file=sys.stderr)
    return {"status": "success"}


def _start_stop(db, p, auth, start):
    w, row, f = _get_row(db, p, auth)
    if f:
        return f
    if start:
        alive, err = is_alive(row)
        if err:
            return fail(err)
        row.desired = 1
        if not alive:
            spec = type_spec(row.type)
            if spec is None:
                err = "no such type: " + row.type
            else:
                err = ecs_start(row) if runner() == "ecs" else local_start(row, spec)
            if err:
                row.desired = 0
                set_event(row, err)
                db.commit()
                return fail(err)
    else:
        err = stop_row(row)
        if err:
            db.rollback()
            return fail(err)
    row.updated_at = app.now_str()
    db.commit()
    infos, err = ecs_infos([row])
    if err:
        return fail(err)
    print("watch: %s %s by %s" % ("start" if start else "stop", row.project_id, w.user), file=sys.stderr)
    return {"status": "success", "project": project_json(row, infos.get(row.task))}


def api_start(db, p, auth, req):
    return _start_stop(db, p, auth, True)


def api_stop(db, p, auth, req):
    return _start_stop(db, p, auth, False)


def api_log(db, p, auth, req):
    w, row, f = _get_row(db, p, auth)
    if f:
        return f
    n = p.get("lines", 30)
    if not isinstance(n, int) or isinstance(n, bool) or n < 1 or n > 200:
        return fail("lines must be 1..200")
    if runner() == "ecs":
        if not row.task:
            return {"status": "success", "lines": []}
        group, stream = ecs_log_names(row)
        lines, err = awsc.logs_get(group, stream, n)
        if err:
            return fail(err)
    else:
        lines = local_log(row.project_id, n)
    return {"status": "success", "lines": lines}


for _name, _fn in [("config", api_config), ("project_create", api_project_create),
                   ("project_list", api_project_list), ("project_rename", api_project_rename),
                   ("project_delete", api_project_delete), ("start", api_start), ("stop", api_stop),
                   ("log", api_log)]:
    router.add_api_route("/watch/v0/" + _name, make(_fn), methods=["POST"])

print("watch: runner=%s" % runner(), file=sys.stderr)
watchers_spec()
