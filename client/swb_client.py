"""stream_watch_base の API クライアント（依存なし）。C++ 版は client/swb_client.hpp（同じ関数）。

    c = Client("http://127.0.0.1:8000")
    c.login("alice", "pw")                   # または OAuth: t, url = c.oauth_start(); ブラウザで url → c.oauth_wait(t)
    print(c.config())                        # ログインした人と会社
    c.watch("start", name="compute")         # 常駐させるものを起動（list / start / stop / log）
    print(c.watch("log", name="compute", lines=10)["lines"])
"""
import json
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request


class ApiError(Exception):
    pass


class Client:
    def __init__(self, base_url: str, token: str = "", timeout: float = 60):
        self.base = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout

    # ---- 共通 ----
    def call(self, path: str, body: dict = None, need_success: bool = True) -> dict:
        data = json.dumps(body or {}).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method="POST",
                                     headers={"Content-Type": "application/json"})
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        for i in range(3):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    res = json.loads(r.read().decode("utf-8") or "{}")
                break
            except urllib.error.HTTPError as e:
                # Lambda の 502/503（起動の重なりなど）は少し待ってやり直す
                if e.code not in (502, 503, 504) or i == 2:
                    raise ApiError("%s: HTTP %d %s" % (path, e.code, e.read()[:300]))
                time.sleep(1 + i)
        if need_success and res.get("status") != "success":
            raise ApiError("%s: %s" % (path, res.get("message") or res))
        return res

    def watch(self, api: str, /, **kw) -> dict:
        """常駐させるものの操作: /api/watch/v0/<api>（config / list / start / stop / log）"""
        return self.call("/api/watch/v0/" + api, kw)

    def config(self) -> dict:
        """ログインした人（user）と会社（company: {id, name} か None）"""
        return self.watch("config")

    # ---- ログイン ----
    def login(self, user: str, password: str) -> str:
        res = self.call("/api/user/v0/login", {"user": user, "password": password})
        self.token = res["access_token"]
        return self.token

    def oauth_start(self, return_path: str = ""):
        """(ticket, ブラウザで開く URL)。開いてログインしたら oauth_wait(ticket)"""
        ticket = secrets.token_hex(16)
        q = {"ticket": ticket}
        if return_path:
            q["return"] = return_path
        return ticket, self.base + "/api/auth/safie-auth?" + urllib.parse.urlencode(q)

    def oauth_poll(self, ticket: str):
        res = self.call("/api/auth/v0/ticket", {"ticket": ticket}, need_success=False)
        if res.get("status") == "success":
            self.token = res["access_token"]
            return res
        return None

    def oauth_wait(self, ticket: str, timeout: float = 300, interval: float = 2):
        t0 = time.time()
        while time.time() - t0 < timeout:
            r = self.oauth_poll(ticket)
            if r:
                return r
            time.sleep(interval)
        raise ApiError("oauth: timed out")
