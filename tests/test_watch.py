"""常駐させるもの（watch API）のテスト: C++ / Python サーバの両方で同じ結果になること（ローカルの子プロセス）。

    python tests/test_watch.py [--build build/Release] [--only cpp]

一覧 → 起動（計算のコンテナと同じスクリプト）→ ログに進み具合が出る → 二重起動しない → 停止 → 止まる →
すぐ落ちるもの → 失敗系。サーバはこのスクリプトが起動して、終わったら自分で止める（起動したプロセスだけ）。
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "client"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from swb_client import Client  # noqa: E402
from helpers import check, expect_fail, make_company, make_user, start_server  # noqa: E402


def wait_state(c, name, want, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        w = [x for x in c.watch("list")["watchers"] if x["name"] == name][0]
        if w["state"] == want:
            return w
        time.sleep(0.5)
    raise AssertionError("%s did not become %s (last %r)" % (name, want, w))


def scenario(base, workdir):
    root = Client(base)
    root.login("root", "adminpw")
    co = make_company(root, "会社A")
    alice = make_user(root, base, "alice", co)
    bob = make_user(root, base, "bob", co)

    expect_fail(lambda: Client(base).watch("list"), "not logged in")
    expect_fail(lambda: Client(base).watch("config"), "not logged in")
    cf = alice.config()
    check(cf["user"] == "alice" and cf["company"] == {"id": co, "name": "会社A"} and cf["runner"] == "local", cf)
    nobody = make_user(root, base, "nobody", "")
    cf = nobody.config()   # 会社に入っていなくても答える（画面が案内を出す）
    check(cf["user"] == "nobody" and cf["company"] is None, cf)
    expect_fail(lambda: nobody.watch("list"), "not a member of any company")
    r = alice.watch("list")
    check(r["runner"] == "local", "runner %r" % r["runner"])
    names = [w["name"] for w in r["watchers"]]
    check(names == ["compute", "crash"], "names %r" % names)
    w = r["watchers"][0]
    check(w["state"] == "stopped" and w["running"] == 0 and w["title"] == "計算（円周率と素数）", "first %r" % w)

    # 起動 → ログに進み具合
    w = alice.watch("start", name="compute")["watcher"]
    check(w["state"] == "running" and w["running"] == 1 and w["desired"] == 1, "after start %r" % w)
    pid1 = open(os.path.join(workdir, "data", "watch", "compute", "pid")).read()
    t0, lines = time.time(), []
    while time.time() - t0 < 20 and not any("pi:" in x for x in lines):
        time.sleep(1)
        lines = bob.watch("log", name="compute")["lines"]   # 同じ会社の別の人も見られる
    check(lines and lines[0].startswith("start:"), "log head %r" % lines[:2])
    check(any("pi:" in x and "3.14159" in x for x in lines), "progress in log %r" % lines[-2:])
    check(len(alice.watch("log", name="compute", lines=1)["lines"]) == 1, "lines=1")
    # 二重に起動しない
    alice.watch("start", name="compute")
    check(open(os.path.join(workdir, "data", "watch", "compute", "pid")).read() == pid1, "same process")

    # 停止
    w = bob.watch("stop", name="compute")["watcher"]
    check(w["desired"] == 0 and w["state"] in ("stopping", "stopped"), "after stop %r" % w)
    w = wait_state(alice, "compute", "stopped", 15)
    check(w["running"] == 0, "stopped %r" % w)
    alice.watch("stop", name="compute")   # 止まっているものを止めても失敗しない

    # すぐ落ちるもの
    expect_fail(lambda: alice.watch("start", name="crash"), "exited right after start")
    check(wait_state(alice, "crash", "stopped", 5)["desired"] == 0, "crash is stopped")

    # 失敗系
    expect_fail(lambda: alice.watch("start", name="nothing"), "no such watcher")
    expect_fail(lambda: alice.watch("start"), "no such watcher")
    expect_fail(lambda: alice.watch("log", name="compute", lines=0), "lines must be 1..200")
    expect_fail(lambda: alice.watch("log", name="compute", lines=201), "lines must be 1..200")
    expect_fail(lambda: alice.watch("log", name="compute", lines="5"), "lines must be 1..200")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", default=os.path.join(ROOT, "build", "Release"))
    ap.add_argument("--only", default="")
    a = ap.parse_args()
    ok = True
    for port, srv in ((18291, "cpp"), (18292, "py")):
        if a.only and a.only != srv:
            continue
        wd = tempfile.mkdtemp(prefix="swb-watch-")
        p = None
        try:
            with open(os.path.join(ROOT, "spec", "watchers.json"), encoding="utf-8") as f:
                spec = json.load(f)
            spec["watchers"]["crash"] = {"title": "すぐ落ちる", "local": ["{python}", "-c", "import sys; sys.exit(3)"]}
            sp = os.path.join(wd, "watchers.json")
            with open(sp, "w", encoding="utf-8") as f:
                json.dump(spec, f, ensure_ascii=False)
            os.environ.update({"WATCHERS_SPEC": sp, "WATCH_ROOT": ROOT, "PYTHON": sys.executable})
            os.environ.pop("ECS_CLUSTER", None)
            p = start_server(srv, port, wd, a.build)
            scenario("http://127.0.0.1:%d" % port, wd)
            print("PASS server=%s" % srv, flush=True)
        except Exception as e:
            ok = False
            print("FAIL server=%s %r" % (srv, e), flush=True)
            try:
                with open(os.path.join(wd, "server.log"), encoding="utf-8", errors="replace") as f:
                    print(f.read()[-3000:])
            except OSError:
                pass
        finally:
            if p:
                p.terminate()
                p.wait()
            time.sleep(1)
            shutil.rmtree(wd, ignore_errors=True)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
