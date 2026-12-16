"""常駐させるもの（watch API）のテスト: C++ / Python サーバの両方で同じ結果になること（ローカルの子プロセス）。

    python tests/test_watch.py [--build build/Release] [--only cpp]

プロジェクトを 2 つ作って同時に起動（計算のコンテナと同じスクリプト）→ それぞれのログ → 二重起動しない →
片方だけ停止 → 名前の変更 → 動いているものを削除 → すぐ落ちる／あとで落ちる（crashed）→ 立て直し（restart の決まり:
立て直す・短すぎて立て直さない・終了コード 0 は立て直さない・止めたら立て直さない）→ ほかの会社から見えない → 失敗系。サーバはこのスクリプトが起動して、終わったら自分で止める（起動したプロセスだけ）。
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


def find(c, pid):
    return [x for x in c.watch("project_list")["projects"] if x["project_id"] == pid][0]


def wait_state(c, pid, want, timeout):
    t0 = time.time()
    while time.time() - t0 < timeout:
        w = find(c, pid)
        if w["state"] == want:
            return w
        time.sleep(0.5)
    raise AssertionError("%s did not become %s (last %r)" % (pid, want, w))


def wait_event(c, pid, prefix, timeout=10):
    """プロセスが終わってから、見張りが event を書くまでの少しの間を待つ"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        w = find(c, pid)
        if w["event"].startswith(prefix):
            return w
        time.sleep(0.3)
    return find(c, pid)


def wait_log(c, pid, word, timeout=20):
    t0, lines = time.time(), []
    while time.time() - t0 < timeout:
        lines = c.watch("log", project_id=pid)["lines"]
        if any(word in x for x in lines):
            return lines
        time.sleep(1)
    raise AssertionError("%r not in log %r" % (word, lines[-3:]))


def scenario(base, workdir):
    root = Client(base)
    root.login("root", "adminpw")
    co = make_company(root, "会社A")
    co2 = make_company(root, "会社B")
    alice = make_user(root, base, "alice", co)
    bob = make_user(root, base, "bob", co)
    carol = make_user(root, base, "carol", co2)

    expect_fail(lambda: Client(base).watch("project_list"), "not logged in")
    expect_fail(lambda: Client(base).watch("config"), "not logged in")
    cf = alice.config()
    check(cf["user"] == "alice" and cf["company"] == {"id": co, "name": "会社A"} and cf["runner"] == "local", cf)
    check([t["type"] for t in cf["types"]] == ["compute", "crash", "die", "die0", "revive"] and
          cf["types"][0]["title"] == "計算（円周率と素数）", cf["types"])
    nobody = make_user(root, base, "nobody", "")
    cf = nobody.config()   # 会社に入っていなくても答える（画面が案内を出す）
    check(cf["user"] == "nobody" and cf["company"] is None, cf)
    expect_fail(lambda: nobody.watch("project_list"), "not a member of any company")

    # プロジェクトを 2 つ作る（同じ種類）
    check(alice.watch("project_list")["projects"] == [], "empty")
    p1 = alice.watch("project_create", name="計算1", type="compute")["project_id"]
    p2 = bob.watch("project_create", name=" 計算2 ", type="compute")["project_id"]
    ps = alice.watch("project_list")["projects"]
    check([x["project_id"] for x in ps] == [p2, p1], "order %r" % ps)   # 新しい順
    check(ps[0]["name"] == "計算2" and ps[0]["user"] == "bob" and ps[0]["type"] == "compute"
          and ps[0]["title"] == "計算（円周率と素数）" and ps[0]["state"] == "stopped" and ps[0]["desired"] == 0
          and ps[0]["running"] == 0, ps[0])
    check(carol.watch("project_list")["projects"] == [], "other company sees nothing")
    expect_fail(lambda: carol.watch("start", project_id=p1), "no such project")
    expect_fail(lambda: carol.watch("log", project_id=p1), "no such project")

    # 2 つとも起動 → それぞれのログに自分の名前と進み具合
    w = alice.watch("start", project_id=p1)["project"]
    check(w["state"] == "running" and w["running"] == 1 and w["desired"] == 1 and w["project_id"] == p1, "start %r" % w)
    bob.watch("start", project_id=p2)
    l1 = wait_log(bob, p1, "pi:")
    l2 = wait_log(alice, p2, "pi:")
    check(l1[0].startswith("start:") and ("project 計算1 " + p1) in l1[0], "log1 head %r" % l1[:1])
    check(("project 計算2 " + p2) in l2[0] and not any("計算1" in x for x in l2), "log2 %r" % l2[:1])
    check(any("3.14159" in x for x in l1), "pi in log")
    check(len(alice.watch("log", project_id=p1, lines=1)["lines"]) == 1, "lines=1")
    # 二重に起動しない（同じプロセス）
    ev = find(alice, p1)["event"]
    alice.watch("start", project_id=p1)
    check(find(alice, p1)["event"] == ev and find(alice, p1)["running"] == 1, "same process")

    # 片方だけ止める
    w = bob.watch("stop", project_id=p1)["project"]
    check(w["desired"] == 0 and w["state"] in ("stopping", "stopped"), "after stop %r" % w)
    check(wait_state(alice, p1, "stopped", 15)["running"] == 0, "p1 stopped")
    check(find(alice, p2)["state"] == "running", "p2 still running")
    alice.watch("stop", project_id=p1)   # 止まっているものを止めても失敗しない

    # 名前の変更
    alice.watch("project_rename", project_id=p1, name="計算いち")
    check(find(alice, p1)["name"] == "計算いち", "rename")
    expect_fail(lambda: alice.watch("project_rename", project_id=p1, name="  "), "bad name")
    expect_fail(lambda: alice.watch("project_rename", project_id=p1, name="a\nb"), "bad name")
    expect_fail(lambda: alice.watch("project_rename", project_id=p1, name="x" * 101), "bad name")

    # 動いているものを消す → 止まって一覧から消える
    alice.watch("project_delete", project_id=p2)
    check([x["project_id"] for x in alice.watch("project_list")["projects"]] == [p1], "deleted")
    expect_fail(lambda: alice.watch("start", project_id=p2), "no such project")
    t0 = time.time()
    while os.path.exists(os.path.join(workdir, "data", "watch", p2)) and time.time() - t0 < 5:
        time.sleep(0.5)
    check(not os.path.exists(os.path.join(workdir, "data", "watch", p2)), "dir removed")

    # すぐ落ちるもの → 起動できない。少しして落ちるもの → crashed
    pc = alice.watch("project_create", name="落ちる", type="crash")["project_id"]
    expect_fail(lambda: alice.watch("start", project_id=pc), "exited right after start (code 3)")
    w = find(alice, pc)
    check(w["state"] == "stopped" and w["desired"] == 0 and "exited right after start" in w["event"], "crash %r" % w)
    pd = alice.watch("project_create", name="あとで落ちる", type="die")["project_id"]
    alice.watch("start", project_id=pd)
    wait_state(alice, pd, "crashed", 15)
    w = wait_event(alice, pd, "exited")
    check(w["desired"] == 1 and w["running"] == 0 and w["event"] == "exited (code 2)", "crashed %r" % w)
    alice.watch("stop", project_id=pd)
    check(find(alice, pd)["state"] == "stopped", "crashed then stopped")
    pz = alice.watch("project_create", name="あとで終わる", type="die0")["project_id"]
    alice.watch("start", project_id=pz)
    wait_state(alice, pz, "crashed", 15)
    w = wait_event(alice, pz, "exited")
    check(w["event"] == "exited (code 0)", "exit 0 is not restarted %r" % w)

    # 立て直し: 3 秒で落ちて、2 秒動いていたので立て直される（pid が変わる）→ 止めたらもう立て直さない
    pr_ = alice.watch("project_create", name="立て直される", type="revive")["project_id"]
    alice.watch("start", project_id=pr_)
    t0 = time.time()
    while "restarted after exit 2" not in find(alice, pr_)["event"] and time.time() - t0 < 20:
        time.sleep(0.5)
    w = find(alice, pr_)
    check("restarted after exit 2" in w["event"] and w["state"] == "running" and w["desired"] == 1, "restarted %r" % w)
    runs = [x for x in alice.watch("log", project_id=pr_)["lines"] if x == "run " + pr_]
    check(len(runs) >= 2, "ran again %r" % runs)
    alice.watch("stop", project_id=pr_)
    check(wait_state(alice, pr_, "stopped", 10)["desired"] == 0, "stopped")
    n = len([x for x in alice.watch("log", project_id=pr_)["lines"] if x.startswith("run ")])
    time.sleep(5)
    w = find(alice, pr_)
    m = len([x for x in alice.watch("log", project_id=pr_)["lines"] if x.startswith("run ")])
    check(w["state"] == "stopped" and m == n, "not restarted after stop %r %d %d" % (w, n, m))

    # 失敗系
    expect_fail(lambda: alice.watch("project_create", name="x", type="nothing"), "bad type")
    expect_fail(lambda: alice.watch("project_create", name="x"), "bad type")
    expect_fail(lambda: alice.watch("project_create", type="compute"), "bad name")
    expect_fail(lambda: alice.watch("start"), "project_id is required")
    expect_fail(lambda: alice.watch("start", project_id="xyz"), "project_id is required")
    expect_fail(lambda: alice.watch("stop", project_id="0" * 32), "no such project")
    expect_fail(lambda: alice.watch("log", project_id=p1, lines=0), "lines must be 1..200")
    expect_fail(lambda: alice.watch("log", project_id=p1, lines=201), "lines must be 1..200")
    expect_fail(lambda: alice.watch("log", project_id=p1, lines="5"), "lines must be 1..200")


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
            R = lambda period, ignored=(): {"enabled": True, "ignored_exit_codes": list(ignored),
                                            "restart_attempt_period": period}
            spec["watchers"]["crash"]["restart"] = R(1)   # すぐ落ちるものは起動の時点で失敗（立て直さない）
            # 4 秒で落ちる。10 秒動かないと立て直さない → crashed
            spec["watchers"]["die"] = {"title": "あとで落ちる", "restart": R(10),
                                       "local": ["{python}", "-c", "import sys, time; time.sleep(4); sys.exit(2)"]}
            # 3 秒で終了コード 0。0 は立て直さない → crashed
            spec["watchers"]["die0"] = {"title": "あとで終わる", "restart": R(1, [0]),
                                        "local": ["{python}", "-c", "import sys, time; time.sleep(3); sys.exit(0)"]}
            # 3 秒で落ちる。2 秒動けば立て直す → 何度も立て直される
            spec["watchers"]["revive"] = {"title": "立て直される", "restart": R(2),
                                          "local": ["{python}", "-u", "-c", "import os, sys, time; "
                                                    "print('run', os.environ['PROJECT_ID']); time.sleep(3); sys.exit(2)"]}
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
