"""テストで共通の小物: サーバの起動と待ち合わせ、会社とユーザを作る、確かめる。"""
import os
import secrets
import subprocess
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "client"))
from swb_client import ApiError, Client  # noqa: E402


def wait_up(port, proc, timeout=30):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/health" % port, timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.5)
    return False


def start_server(kind, port, workdir, build):
    """kind = cpp | py。DB は workdir の SQLite、管理者は root / adminpw"""
    env = dict(os.environ)
    for k in ("S3_BUCKET", "ECS_CLUSTER", "SAFIE_CLIENT_ID", "DATABASE_URL", "RDS_PROXY_HOST", "DATA_ROOT"):
        env.pop(k, None)
    env.update({"ADMIN_PASSWORD": "adminpw", "PORT": str(port), "HTML_DIR": os.path.join(ROOT, "html"),
                "APP_SECRET": "test-secret", "PYTHONUTF8": "1"})
    env.setdefault("WATCHERS_SPEC", os.path.join(ROOT, "spec", "watchers.json"))
    if kind == "cpp":
        cmd = [os.path.join(build, "lambda_server.exe" if os.name == "nt" else "lambda_server")]
    else:
        cmd = [sys.executable, os.path.join(ROOT, "python", "lambda_server.py")]
    log = open(os.path.join(workdir, "server.log"), "wb")
    p = subprocess.Popen(cmd, cwd=workdir, env=env, stdout=log, stderr=subprocess.STDOUT)
    if not wait_up(port, p):
        p.kill()
        p.wait()
        raise RuntimeError("server %s did not start" % kind)
    return p


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


def expect_fail(fn, want):
    try:
        fn()
    except ApiError as e:
        check(want in str(e), "want %r, got %s" % (want, e))
        return
    check(False, "should fail with %r" % want)


ROOT_GUID = "0" * 32


def make_company(root, name):
    """admin_company.html と同じ手順で会社（object の folder/company）を作る"""
    guid = secrets.token_hex(16)
    root.call("/api/object/v0/add", {"guid": guid, "parent_guid": ROOT_GUID, "enable": "enabled",
                                     "type": "folder", "subtype": "company"})
    root.call("/api/object/v0/update", {"guid": guid, "name": name})
    return guid


def make_user(root, base, name, company):
    root.call("/api/user/v0/add", {"user": name, "password": "pw-" + name, "type": "user", "company": company})
    c = Client(base)
    c.login(name, "pw-" + name)
    return c
