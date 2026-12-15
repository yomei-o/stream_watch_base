// 常駐させるもの（ストリームの受信・解析など）の起動・停止。Python 版は python/testsv_api_watch.py。
//
// 両方とも同じ API・同じ fail message・同じ DATA_ROOT の置き方。片方だけ直さないこと。
// 何を常駐させるかは spec/watchers.json（WATCHERS_SPEC で場所を変えられる）。
//
// POST /api/watch/v0/list   {}              → {"runner", "watchers": [状態, ...]}
// POST /api/watch/v0/start  {"name": 名前}  → {"watcher": 状態}
// POST /api/watch/v0/stop   {"name": 名前}  → {"watcher": 状態}
// POST /api/watch/v0/log    {"name": 名前, "lines": 1〜200（既定 30）} → {"lines": [...]}
//
// 状態 = {"name", "title", "state": stopped | starting | running | stopping, "desired", "running", "event", "event_time"}
// ログインしていて、会社に入っている人が使える（いまは会社を問わず同じものを操作する）。
//
// runner（ECS_CLUSTER があれば ecs、無ければ local）:
//   ecs   ECS のサービス ECS_SERVICE_PREFIX + 名前 の desiredCount を 1 / 0 にする。ログは CloudWatch Logs の
//         LOG_GROUP_PREFIX + 名前 の最新のストリーム
//   local 子プロセスとして動かす。DATA_ROOT/watch/<名前>/ に pid（動いているプロセス）、state.json（最後の操作）、
//         log.txt（標準出力と標準エラー）。停止は POSIX では SIGTERM、Windows では TerminateProcess（強制終了）
#ifndef API_WATCH_H_
#define API_WATCH_H_

#include <chrono>
#include <thread>

#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#else
#include <fcntl.h>
#include <signal.h>
#include <sys/wait.h>
#include <unistd.h>
#endif

#include "app_common.h"
#include "aws_client.h"
#include "database.h"
#include "lambda_server.h"
#include "testsv_api_common.h"

namespace watch {

using json = nlohmann::json;
namespace fs = std::filesystem;

static const double LOCAL_START_WAIT = 2.0;            // s。起動してすぐ落ちたら（コマンドが無いなど）分かるように少し待つ
static const size_t LOG_TAIL_BYTES = 256 * 1024;      // ログは最後のこれだけを読む

inline const json& watchers_spec()
{
    static json spec = [] {
        std::vector<std::string> cand;
        if (!app::env("WATCHERS_SPEC").empty()) cand.push_back(app::env("WATCHERS_SPEC"));
        cand.push_back("spec/watchers.json");
        cand.push_back("../spec/watchers.json");
        for (auto& c : cand) {
            json j = app::read_json_file(c);
            if (j.is_object() && j.contains("watchers") && j["watchers"].is_object()) {
                fprintf(stderr, "watch: watchers from %s\n", c.c_str());
                return j;
            }
        }
        fprintf(stderr, "watch: spec/watchers.json not found\n");
        return json{{"watchers", json::object()}};
    }();
    return spec;
}

inline std::string runner() { return app::env("ECS_CLUSTER").empty() ? "local" : "ecs"; }

// 名前が spec にあれば true
inline bool find_watcher(const json& p, std::string& name, json& spec)
{
    if (!p.is_object() || !p.contains("name") || !p["name"].is_string()) return false;
    name = p["name"].get<std::string>();
    const json& ws = watchers_spec()["watchers"];
    if (!ws.contains(name)) return false;
    spec = ws[name];
    return true;
}

inline double now_sec()
{
    return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
}

// ---- local: 子プロセス ----

inline fs::path wdir(const std::string& name) { return common::data_root() / "watch" / name; }

inline long read_pid(const std::string& name)
{
    std::string s;
    if (!app::read_file(wdir(name) / "pid", s)) return 0;
    try {
        return std::stol(s);
    } catch (...) {
        return 0;
    }
}

inline bool pid_alive(long pid)
{
    if (pid <= 0) return false;
#ifdef _WIN32
    HANDLE h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, (DWORD)pid);
    if (!h) return false;
    DWORD code = 0;
    BOOL ok = GetExitCodeProcess(h, &code);
    CloseHandle(h);
    return ok && code == STILL_ACTIVE;
#else
    int st = 0;
    if (waitpid((pid_t)pid, &st, WNOHANG) == (pid_t)pid) return false;  // 自分の子で、もう終わっていた
    return kill((pid_t)pid, 0) == 0;
#endif
}

inline void write_state(const std::string& name, const std::string& action, const std::string& message)
{
    app::write_file(wdir(name) / "state.json",
                    json{{"action", action}, {"message", message}, {"time", now_sec()}}.dump());
}

inline json local_status(const std::string& name, const json& spec)
{
    json st = app::read_json_file(wdir(name) / "state.json");
    if (!st.is_object()) st = json::object();
    bool alive = pid_alive(read_pid(name));
    int want = st.value("action", "") == "start" ? 1 : 0;
    std::string state = alive ? (want ? "running" : "stopping") : "stopped";
    double t = st.contains("time") && st["time"].is_number() ? st["time"].get<double>() : 0.0;
    return {{"name", name}, {"title", spec.value("title", name)}, {"state", state}, {"desired", want},
            {"running", alive ? 1 : 0}, {"event", st.value("message", "")}, {"event_time", t}};
}

inline std::vector<std::string> local_command(const json& spec)
{
#ifdef _WIN32
    std::string py = app::env("PYTHON", "python");
#else
    std::string py = app::env("PYTHON", "python3");
#endif
    if (py.empty()) py = "python";
    std::string root = app::env("WATCH_ROOT", ".");
    if (root.empty()) root = ".";
    std::vector<std::string> out;
    for (auto& a : spec.value("local", json::array())) {
        std::string s = a.is_string() ? a.get<std::string>() : a.dump();
        for (auto [k, v] : {std::pair<std::string, std::string>{"{python}", py}, {"{root}", root}}) {
            size_t i;
            while ((i = s.find(k)) != std::string::npos) s.replace(i, k.size(), v);
        }
        out.push_back(s);
    }
    return out;
}

#ifdef _WIN32
inline std::string win_quote(const std::string& a)
{
    if (!a.empty() && a.find_first_of(" \t\"") == std::string::npos) return a;
    std::string o = "\"";
    size_t bs = 0;
    for (char c : a) {
        if (c == '\\') { ++bs; continue; }
        if (c == '"') o.append(bs * 2 + 1, '\\');
        else o.append(bs, '\\');
        bs = 0;
        o += c;
    }
    o.append(bs * 2, '\\');
    return o + "\"";
}
#endif

// 起動して pid を返す。exited は「すぐ落ちた」ときの終了コード（落ちていなければ -1000）
inline std::string local_start(const std::string& name, const json& spec)
{
    if (pid_alive(read_pid(name))) return "";
    auto args = local_command(spec);
    if (args.empty()) return "no local command for " + name;
    std::error_code ec;
    fs::create_directories(wdir(name), ec);
    fs::path logp = wdir(name) / "log.txt";
    long pid = 0;
    int exit_code = -1000;
#ifdef _WIN32
    SECURITY_ATTRIBUTES sa{sizeof(sa), nullptr, TRUE};
    HANDLE log = CreateFileW(logp.wstring().c_str(), FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa,
                             OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (log == INVALID_HANDLE_VALUE) return "cannot start: " + args[0];
    HANDLE nul = CreateFileA("NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, OPEN_EXISTING, 0, nullptr);
    std::string cmd;
    for (auto& a : args) cmd += (cmd.empty() ? "" : " ") + win_quote(a);
    STARTUPINFOA si{};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = nul;
    si.hStdOutput = log;
    si.hStdError = log;
    PROCESS_INFORMATION pi{};
    std::vector<char> buf(cmd.begin(), cmd.end());
    buf.push_back('\0');
    BOOL ok = CreateProcessA(nullptr, buf.data(), nullptr, nullptr, TRUE, CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW,
                             nullptr, nullptr, &si, &pi);
    CloseHandle(log);
    if (nul != INVALID_HANDLE_VALUE) CloseHandle(nul);
    if (!ok) return "cannot start: " + args[0];
    pid = (long)pi.dwProcessId;
    CloseHandle(pi.hThread);
    app::write_file(wdir(name) / "pid", std::to_string(pid));
    write_state(name, "start", "started (pid " + std::to_string(pid) + ")");
    double t0 = now_sec();
    while (now_sec() - t0 < LOCAL_START_WAIT) {
        if (WaitForSingleObject(pi.hProcess, 100) == WAIT_OBJECT_0) {
            DWORD code = 0;
            GetExitCodeProcess(pi.hProcess, &code);
            exit_code = (int)code;
            break;
        }
    }
    CloseHandle(pi.hProcess);
#else
    int fd = open(logp.c_str(), O_WRONLY | O_CREAT | O_APPEND, 0644);
    if (fd < 0) return "cannot start: " + args[0];
    int errpipe[2];
    if (pipe(errpipe) != 0) {
        close(fd);
        return "cannot start: " + args[0];
    }
    fcntl(errpipe[1], F_SETFD, FD_CLOEXEC);
    pid_t p = fork();
    if (p < 0) {
        close(fd);
        close(errpipe[0]);
        close(errpipe[1]);
        return "cannot start: " + args[0];
    }
    if (p == 0) {
        setsid();
        close(errpipe[0]);
        int nul = open("/dev/null", O_RDONLY);
        if (nul >= 0) dup2(nul, 0);
        dup2(fd, 1);
        dup2(fd, 2);
        std::vector<char*> argv;
        for (auto& a : args) argv.push_back(const_cast<char*>(a.c_str()));
        argv.push_back(nullptr);
        execvp(argv[0], argv.data());
        char c = 1;
        (void)!write(errpipe[1], &c, 1);  // exec できなかった
        _exit(127);
    }
    close(fd);
    close(errpipe[1]);
    char c;
    bool exec_failed = read(errpipe[0], &c, 1) == 1;
    close(errpipe[0]);
    if (exec_failed) {
        waitpid(p, nullptr, 0);
        return "cannot start: " + args[0];
    }
    pid = (long)p;
    app::write_file(wdir(name) / "pid", std::to_string(pid));
    write_state(name, "start", "started (pid " + std::to_string(pid) + ")");
    double t0 = now_sec();
    while (now_sec() - t0 < LOCAL_START_WAIT) {
        int st = 0;
        if (waitpid(p, &st, WNOHANG) == p) {
            exit_code = WIFEXITED(st) ? WEXITSTATUS(st) : -1;
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(100));
    }
#endif
    if (exit_code != -1000) {
        std::string m = "exited right after start (code " + std::to_string(exit_code) + ")";
        write_state(name, "stop", m);
        return m;
    }
    return "";
}

inline std::string local_stop(const std::string& name)
{
    long pid = read_pid(name);
    write_state(name, "stop", "stop requested");
    if (!pid_alive(pid)) return "";
#ifdef _WIN32
    HANDLE h = OpenProcess(PROCESS_TERMINATE, FALSE, (DWORD)pid);
    if (h) {
        TerminateProcess(h, 1);
        CloseHandle(h);
    }
#else
    if (kill((pid_t)pid, SIGTERM) != 0) return "cannot stop pid " + std::to_string(pid);
#endif
    return "";
}

inline std::vector<std::string> local_log(const std::string& name, int lines)
{
    std::vector<std::string> out;
    fs::path p = wdir(name) / "log.txt";
    std::error_code ec;
    auto size = fs::file_size(p, ec);
    if (ec) return out;
    std::string data = app::tail_file(p, LOG_TAIL_BYTES);
    if (size > LOG_TAIL_BYTES) {  // 途中から読んだので、最初の行は切れている（文字の途中かもしれない）
        size_t i = data.find('\n');
        data = i == std::string::npos ? "" : data.substr(i + 1);
    }
    std::string cur;
    for (char c : data) {
        if (c == '\n') {
            if (!cur.empty() && cur.back() == '\r') cur.pop_back();
            out.push_back(cur);
            cur.clear();
        } else {
            cur += c;
        }
    }
    if (!cur.empty()) out.push_back(cur);
    if ((int)out.size() > lines) out.erase(out.begin(), out.end() - lines);
    return out;
}

// ---- ecs: ECS のサービス ----

struct EcsNames {
    std::string cluster, service, log_group;
};
inline EcsNames ecs_names(const std::string& name)
{
    return {app::env("ECS_CLUSTER"), app::env("ECS_SERVICE_PREFIX") + name, app::env("LOG_GROUP_PREFIX") + name};
}

inline json ecs_status(const std::string& name, const json& spec, std::string& err)
{
    auto n = ecs_names(name);
    auto d = awsc::ecs_describe_service(n.cluster, n.service, err);
    if (!d.found) return nullptr;
    std::string state = d.desired > 0 ? (d.running > 0 ? "running" : "starting")
                                      : (d.running + d.pending > 0 ? "stopping" : "stopped");
    return {{"name", name}, {"title", spec.value("title", name)}, {"state", state}, {"desired", d.desired},
            {"running", d.running}, {"event", d.event}, {"event_time", d.event_time}};
}

// ---- API ----

inline json status_of(const std::string& name, const json& spec, std::string& err)
{
    if (runner() == "ecs") return ecs_status(name, spec, err);
    return local_status(name, spec);
}

// 画面がログインした人と会社を知るため。会社に入っていない人にも答える（画面が案内を出す）
inline json api_config(json& p, std::string auth)
{
    sql::connection& db = get_sql_connection();
    common::Who w = common::who(db, auth, false);
    if (!w.err.empty()) return common::fail(w.err);
    json company = nullptr;
    if (!w.company.empty()) company = {{"id", w.company}, {"name", w.company_name}};
    return {{"status", "success"}, {"user", w.user}, {"runner", runner()}, {"company", company}};
}

inline json api_list(json& p, std::string auth)
{
    sql::connection& db = get_sql_connection();
    common::Who w = common::who(db, auth);
    if (!w.err.empty()) return common::fail(w.err);
    json out = json::array();
    for (auto& [name, spec] : watchers_spec()["watchers"].items()) {
        std::string err;
        json s = status_of(name, spec, err);
        if (s.is_null()) return common::fail(err);
        out.push_back(s);
    }
    return {{"status", "success"}, {"runner", runner()}, {"watchers", out}};
}

inline json start_stop(json& p, const std::string& auth, bool start)
{
    sql::connection& db = get_sql_connection();
    common::Who w = common::who(db, auth);
    if (!w.err.empty()) return common::fail(w.err);
    std::string name;
    json spec;
    if (!find_watcher(p, name, spec)) return common::fail("no such watcher");
    std::string err;
    if (runner() == "ecs") {
        auto n = ecs_names(name);
        if (!awsc::ecs_set_desired(n.cluster, n.service, start ? 1 : 0, err)) return common::fail(err);
    } else {
        err = start ? local_start(name, spec) : local_stop(name);
        if (!err.empty()) return common::fail(err);
    }
    json s = status_of(name, spec, err);
    if (s.is_null()) return common::fail(err);
    fprintf(stderr, "watch: %s %s by %s\n", start ? "start" : "stop", name.c_str(), w.user.c_str());
    return {{"status", "success"}, {"watcher", s}};
}

inline json api_start(json& p, std::string auth) { return start_stop(p, auth, true); }
inline json api_stop(json& p, std::string auth) { return start_stop(p, auth, false); }

inline json api_log(json& p, std::string auth)
{
    sql::connection& db = get_sql_connection();
    common::Who w = common::who(db, auth);
    if (!w.err.empty()) return common::fail(w.err);
    std::string name;
    json spec;
    if (!find_watcher(p, name, spec)) return common::fail("no such watcher");
    int n = 30;
    if (p.contains("lines")) {
        const json& v = p["lines"];
        if (!v.is_number_integer() || v.get<long long>() < 1 || v.get<long long>() > 200)
            return common::fail("lines must be 1..200");
        n = (int)v.get<long long>();
    }
    std::vector<std::string> lines;
    if (runner() == "ecs") {
        std::string err;
        lines = awsc::logs_tail(ecs_names(name).log_group, n, err);
        if (!err.empty()) return common::fail(err);
    } else {
        lines = local_log(name, n);
    }
    return {{"status", "success"}, {"lines", lines}};
}

inline json api_empty(json& req, std::string auth = "") { return json::object(); }

#define WATCH_ROUTE(name, fn)                                                                       \
    svr.Post("/api/watch/v0/" name, [](const Request& req, Response& res) { API_CALL(fn); });       \
    svr.Options("/api/watch/v0/" name, [](const Request& req, Response& res) { API_CALL(api_empty); })

inline void init_api_watch(Server& svr)
{
    fprintf(stderr, "watch: runner=%s\n", runner().c_str());
    watchers_spec();
    WATCH_ROUTE("config", api_config);
    WATCH_ROUTE("list", api_list);
    WATCH_ROUTE("start", api_start);
    WATCH_ROUTE("stop", api_stop);
    WATCH_ROUTE("log", api_log);
}

}  // namespace watch

#endif
