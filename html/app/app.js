// 画面（html/watch/ など）で共通の部品: ログイン、ログアウト、API の呼び出し。
// 各画面は login.html（ローカルアカウント / Safie）と index.html（メイン）を持ち、この部品を読む。
"use strict";

const LBB = (() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
  const sleep = (ms) => new Promise((ok) => setTimeout(ok, ms));

  const token = () => sessionStorage.getItem("access_token") || "";

  async function api(path, body) {
    const r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json", "Authorization": "Bearer " + token()},
                                 body: JSON.stringify(body || {})});
    const j = await r.json().catch(() => ({}));
    if (j.status !== "success") {
      const e = new Error(j.message || ("HTTP " + r.status));
      e.status = r.status;
      throw e;
    }
    return j;
  }

  // ---- ログイン画面 ----
  // home: ログインできたら行くページ（例 "/html/watch/index.html"）
  function loginPage(home) {
    if (token()) { location.replace(home); return; }
    $("btnLogin").onclick = async () => {
      $("loginMsg").textContent = "";
      try {
        const r = await fetch("/api/user/v0/login", {method: "POST", headers: {"Content-Type": "application/json"},
                              body: JSON.stringify({user: $("user").value, password: $("pass").value})}).then((r) => r.json());
        if (r.status !== "success")
          throw new Error(r.message === "login is not allowed from this network"
            ? "このネットワークからはローカルアカウントでログインできません。Safie アカウントでログインしてください。" : "ユーザ名かパスワードが違います");
        sessionStorage.setItem("access_token", r.access_token);
        sessionStorage.setItem("email", $("user").value);
        location.replace(home);
      } catch (e) { $("loginMsg").textContent = e.message; }
    };
    $("pass").addEventListener("keydown", (e) => { if (e.key === "Enter") $("btnLogin").click(); });
    // Safie: 認可が済むと /html/oauth_done.html がトークンを入れて home へ戻す
    $("btnOauth").onclick = () => { location.href = "/api/auth/safie-auth?return=" + encodeURIComponent(home); };
  }

  // ---- メイン画面: ログインしていなければ login へ。config を返す ----
  async function mainPage(login) {
    if (!token()) { location.replace(login); return null; }
    let config;
    try { config = await api("/api/watch/v0/config"); }
    catch (e) { sessionStorage.removeItem("access_token"); location.replace(login); return null; }
    $("who").textContent = config.user || sessionStorage.getItem("email") || "";
    $("company").textContent = config.company ? config.company.name : "";
    $("btnLogout").onclick = () => {
      sessionStorage.removeItem("access_token"); sessionStorage.removeItem("email");
      location.replace(login);
    };
    $("noCompany").hidden = !!config.company;
    $("work").hidden = !config.company;
    return config;
  }

  return {$, esc, sleep, api, loginPage, mainPage};
})();
