"""常駐の操作の画面（html/watch/）を本物のブラウザ（Playwright の Chromium）で: C++ / Python サーバの両方。

    python tests/test_watch_ui.py [--build build/Release] [--only cpp] [--shots <フォルダ>]

ログイン → プロジェクトを 2 つ作る → 両方起動 → それぞれのログに自分の名前 → 片方だけ停止 →
名前の変更 → 削除 → ログアウト。動かすものはローカルの子プロセス（計算のスクリプト）。
"""
import argparse
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tests"))
from helpers import check, make_company, make_user, start_server  # noqa: E402
from swb_client import Client  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402


def wait(fn, msg, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if fn():
            return
        time.sleep(0.3)
    raise AssertionError(msg)


def scenario(base, br, shots, tag):
    root = Client(base)
    root.login("root", "adminpw")
    co = make_company(root, "会社A")
    make_user(root, base, "alice", co)
    pg = br.new_context(viewport={"width": 1100, "height": 900}).new_page()
    errs = []
    pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.on("dialog", lambda d: d.accept("計算いち") if d.type == "prompt" else d.accept())
    pg.goto(base + "/html/watch/login.html")
    pg.fill("#user", "alice")
    pg.fill("#pass", "pw-alice")
    pg.click("#btnLogin")
    pg.wait_for_url("**/watch/index.html")
    pg.wait_for_selector("#work:not([hidden])")
    check(pg.inner_text("#who") == "alice" and pg.inner_text("#company") == "会社A", "who")
    check(pg.is_visible("#empty"), "empty message")
    check("計算（円周率と素数）" in pg.inner_text("#newType"), "types")

    ids = []
    for name in ("計算1", "計算2"):
        pg.fill("#newName", name)
        pg.click("#btnCreate")
        wait(lambda: len(pg.query_selector_all("#list .project")) == len(ids) + 1, "created " + name)
        ids.append(pg.query_selector_all("#list .project")[0].get_attribute("id")[2:])   # 新しい順
    card = lambda i: "#p-" + ids[i]
    check(pg.inner_text(card(1) + " .name") == "計算2" and not pg.is_visible("#empty"), "names")
    names = [e.inner_text() for e in pg.query_selector_all("#list .project .name")]
    check(names == ["計算2", "計算1"], "order %r" % names)

    for i in (0, 1):
        pg.click(card(i) + " .b-start")
        wait(lambda: pg.inner_text(card(i) + " .state") == "動いています", "running %d" % i)
    for i in (0, 1):
        sel = card(i) + " .log"
        if not pg.is_visible(sel):
            pg.click(card(i) + " .b-log")
        wait(lambda: "pi:" in pg.inner_text(sel), "log %d" % i)
        check(("project 計算%d " % (i + 1)) in pg.inner_text(sel), "own log %d" % i)
    if shots:
        pg.screenshot(path=os.path.join(shots, tag + "_running.png"), full_page=True)

    pg.click(card(0) + " .b-stop")
    wait(lambda: pg.inner_text(card(0) + " .state") == "止まっています", "stopped 0")
    check(pg.inner_text(card(1) + " .state") == "動いています", "1 still running")
    check(pg.is_enabled(card(0) + " .b-start") and not pg.is_enabled(card(0) + " .b-stop"), "buttons after stop")

    pg.click(card(0) + " .b-rename")
    wait(lambda: pg.inner_text(card(0) + " .name") == "計算いち", "renamed")

    pg.click(card(1) + " .b-delete")   # 動いているものを消す
    wait(lambda: pg.query_selector(card(1)) is None, "deleted")
    if shots:
        pg.screenshot(path=os.path.join(shots, tag + "_after.png"), full_page=True)
    pg.click("#btnLogout")
    pg.wait_for_url("**/watch/login.html")
    check(not errs, "page errors %r" % errs)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--build", default=os.path.join(ROOT, "build", "Release"))
    ap.add_argument("--only", default="")
    ap.add_argument("--shots", default="")
    a = ap.parse_args()
    ok = True
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        for port, srv in ((18293, "cpp"), (18294, "py")):
            if a.only and a.only != srv:
                continue
            wd = tempfile.mkdtemp(prefix="swb-watch-ui-")
            p = None
            try:
                os.environ.update({"WATCH_ROOT": ROOT, "PYTHON": sys.executable,
                                   "WATCHERS_SPEC": os.path.join(ROOT, "spec", "watchers.json")})
                os.environ.pop("ECS_CLUSTER", None)
                p = start_server(srv, port, wd, a.build)
                scenario("http://127.0.0.1:%d" % port, br, a.shots, srv)
                print("PASS server=%s" % srv, flush=True)
            except Exception as e:
                ok = False
                print("FAIL server=%s %r" % (srv, e), flush=True)
            finally:
                if p:
                    p.terminate()
                    p.wait()
                time.sleep(1)
                shutil.rmtree(wd, ignore_errors=True)
        br.close()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
