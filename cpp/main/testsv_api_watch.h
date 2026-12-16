// 常駐させるもの（ストリームの受信・解析など）を、プロジェクトごとに起動・停止する。Python 版は python/testsv_api_watch.py。
//
// 両方とも同じ API・同じ fail message・同じ DATA_ROOT の置き方。片方だけ直さないこと。
// 何を常駐させられるか（種類）は spec/watchers.json（WATCHERS_SPEC で場所を変えられる）。
// プロジェクトは会社ごと（lambda_batch_base のプロジェクトと同じ）。1 プロジェクト = 動かすもの 1 つ。
//
// POST /api/watch/v0/config          {}                     → {"user", "company": {"id", "name"} か null, "runner",
//                                                               "types": [{"type", "title"}, ...]}（会社に入っていなくても答える）
// POST /api/watch/v0/project_create  {"name", "type"}       → {"project_id"}
// POST /api/watch/v0/project_list    {}                     → {"runner", "projects": [状態, ...]}（新しい順）
// POST /api/watch/v0/project_rename  {"project_id", "name"} → {}
// POST /api/watch/v0/project_delete  {"project_id"}         → {}（動いていれば止めてから消す）
// POST /api/watch/v0/start           {"project_id"}         → {"project": 状態}
// POST /api/watch/v0/stop            {"project_id"}         → {"project": 状態}
// POST /api/watch/v0/log             {"project_id", "lines": 1〜200（既定 30）} → {"lines": [...]}
//
// 状態 = {"project_id", "name", "type", "title", "user", "created_at",
//         "state": stopped | starting | running | stopping | crashed（動かしておくはずが止まっている）,
//         "desired": 0/1, "running": 0/1, "event", "event_time"}
// 動かすものには環境変数 PROJECT_ID と PROJECT_NAME を渡す。
// 落ちたときの立て直しは種類の restart（ECS の restartPolicy と同じ意味）。ecs はタスク定義の restartPolicy に同じ値を書いて
// ECS が同じタスクの中で立て直す。local はこのサーバが子を見張って同じ決まりで立て直す。
//
// runner（ECS_CLUSTER があれば ecs、無ければ local）:
//   ecs   Fargate のタスクをプロジェクトごとに 1 つ立てる（RunTask、startedBy = project_id）。タスク定義は
//         ECS_TASK_PREFIX + 種類、コンテナ名は種類、ネットワークは ECS_SUBNETS / ECS_SECURITY_GROUPS（カンマ区切り）、
//         ECS_PUBLIC_IP=1 なら公開 IP。ログは CloudWatch Logs の LOG_GROUP_PREFIX + 種類 の
//         「種類/種類/タスク ID」（タスク定義の awslogs-stream-prefix は種類にしておく）
//   local 子プロセスとして動かす。DATA_ROOT/watch/<project_id>/log.txt（標準出力と標準エラー）、pid は DB。
//         停止は POSIX では SIGTERM、Windows では TerminateProcess（強制終了）
#ifndef API_WATCH_H_
#define API_WATCH_H_

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <chrono>
#include <map>
#include <memory>
#include <mutex>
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
#include "model_watch.h"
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

inline double now_sec()
{
    return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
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
    // 自分の子の後始末（waitpid）は見張りのスレッドだけがする（終了コードを取るため）。ここでは覗くだけ
    return kill((pid_t)pid, 0) == 0;
#endif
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

// ---- プロジェクト（DB の 1 行）----

struct Row {
    std::string project_id, company, name, type, user, task, event, event_time, created_at, updated_at;
    int desired = 0;
};

inline void create_tables(sql::connection& db)
{
#ifdef USE_MYSQL
    const char* id = "id int PRIMARY KEY AUTO_INCREMENT";
#else
    const char* id = "id INTEGER PRIMARY KEY AUTOINCREMENT";
#endif
    db.execute(std::string("CREATE TABLE IF NOT EXISTS watch_project (") + id +
               ", project_id TEXT NOT NULL, company TEXT NOT NULL, name TEXT NOT NULL, type TEXT NOT NULL,"
               " user TEXT NOT NULL, status TEXT NOT NULL, desired INTEGER NOT NULL, task TEXT, event TEXT,"
               " event_time TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL)");
}

template <typename R>
inline Row to_row(const R& r)
{
    auto str = [](const auto& f) { return f.is_null() ? std::string() : std::string(f); };
    Row o;
    o.project_id = str(r.projectId);
    o.company = str(r.company);
    o.name = str(r.name);
    o.type = str(r.type);
    o.user = str(r.user);
    o.task = str(r.task);
    o.event = str(r.event);
    o.event_time = str(r.eventTime);
    o.created_at = str(r.createdAt);
    o.updated_at = str(r.updatedAt);
    o.desired = r.desired.is_null() ? 0 : (int)(int64_t)r.desired;
    return o;
}

inline bool find_project(sql::connection& db, const std::string& co, const std::string& project_id, Row& out)
{
    const auto tab = test::watch::WatchProject{};
    for (const auto& r : db(select(all_of(tab)).from(tab).where(tab.projectId == project_id and tab.company == co and
                                                                tab.status == "active"))) {
        out = to_row(r);
        return true;
    }
    return false;
}

inline void save_row(sql::connection& db, const Row& r)
{
    const auto tab = test::watch::WatchProject{};
    db(update(tab)
           .set(tab.name = r.name, tab.desired = r.desired, tab.task = r.task, tab.event = r.event,
                tab.eventTime = r.event_time, tab.updatedAt = r.updated_at)
           .where(tab.projectId == r.project_id and tab.company == r.company));
}

inline void set_event(Row& r, const std::string& msg)
{
    r.event = msg;
    r.event_time = app::now_str();
    r.updated_at = r.event_time;
}

inline std::map<std::string, std::string> project_env(const Row& r)
{
    return {{"PROJECT_ID", r.project_id}, {"PROJECT_NAME", r.name}};
}

inline const json* type_spec(const std::string& t)
{
    const json& ws = watchers_spec()["watchers"];
    if (t.empty() || !ws.contains(t) || !ws[t].is_object()) return nullptr;
    return &ws[t];
}

inline bool get_project_id(const json& p, std::string& out)
{
    if (!p.is_object() || !p.contains("project_id") || !p["project_id"].is_string()) return false;
    out = p["project_id"].get<std::string>();
    if (out.size() != 32) return false;
    for (char c : out)
        if (!isxdigit((unsigned char)c)) return false;
    return true;
}

// プロジェクト名: 前後の空白を除いて 1〜100 文字、改行などの制御文字なし
inline bool get_name(const json& p, std::string& out)
{
    if (!p.is_object() || !p.contains("name") || !p["name"].is_string()) return false;
    std::string v = p["name"];
    const char* ws = " \t\r\n\f\v";
    size_t b = v.find_first_not_of(ws), e = v.find_last_not_of(ws);
    if (b == std::string::npos) return false;
    v = v.substr(b, e - b + 1);
    size_t n = 0;
    for (unsigned char c : v) {
        if (c < 32 || c == 127) return false;
        if ((c & 0xC0) != 0x80) n++;
    }
    if (n < 1 || n > 100) return false;
    out = v;
    return true;
}

// ---- local: 子プロセス ----

inline fs::path wdir(const std::string& project_id) { return common::data_root() / "watch" / project_id; }

inline long task_pid(const Row& r)
{
    try {
        return r.task.empty() ? 0 : std::stol(r.task);
    } catch (...) {
        return 0;
    }
}

#ifdef _WIN32
inline std::wstring widen(const std::string& s)
{
    if (s.empty()) return L"";
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), nullptr, 0);
    std::wstring w(n, L'\0');
    MultiByteToWideChar(CP_UTF8, 0, s.c_str(), (int)s.size(), &w[0], n);
    return w;
}

// 今の環境変数に extra を足した（同じ名前は置き換えた）Unicode の環境ブロック
inline std::wstring env_block(const std::map<std::string, std::string>& extra)
{
    std::wstring out;
    wchar_t* base = GetEnvironmentStringsW();
    for (wchar_t* p = base; p && *p; p += wcslen(p) + 1) {
        std::wstring kv(p);
        bool replaced = false;
        for (auto& [k, v] : extra) {
            std::wstring wk = widen(k) + L"=";
            if (kv.size() >= wk.size() && _wcsnicmp(kv.c_str(), wk.c_str(), wk.size()) == 0) replaced = true;
        }
        if (!replaced) out += kv + L'\0';
    }
    if (base) FreeEnvironmentStringsW(base);
    for (auto& [k, v] : extra) out += widen(k) + L"=" + widen(v) + L'\0';
    out += L'\0';
    return out;
}
#endif

// spec の restart（ECS の restartPolicy と同じ意味）
struct RestartPolicy {
    bool enabled = false;
    std::vector<int> ignored;
    int period = 300;  // restart_attempt_period（秒）
};

inline RestartPolicy restart_policy(const json& spec)
{
    RestartPolicy o;
    if (!spec.contains("restart") || !spec["restart"].is_object()) return o;
    const json& r = spec["restart"];
    o.enabled = r.contains("enabled") && r["enabled"].is_boolean() && r["enabled"].get<bool>();
    if (r.contains("ignored_exit_codes") && r["ignored_exit_codes"].is_array())
        for (auto& c : r["ignored_exit_codes"])
            if (c.is_number_integer()) o.ignored.push_back(c.get<int>());
    if (r.contains("restart_attempt_period") && r["restart_attempt_period"].is_number_integer() &&
        r["restart_attempt_period"].get<long long>() >= 0)
        o.period = (int)r["restart_attempt_period"].get<long long>();
    return o;
}

// 立てた子プロセス
struct Child {
    long pid = 0;
#ifdef _WIN32
    HANDLE h = nullptr;
#endif
};

// 子プロセスを立てる。失敗なら fail の message
inline std::string spawn(const std::string& project_id, const std::map<std::string, std::string>& envs, const json& spec,
                         Child& out)
{
    auto args = local_command(spec);
    if (args.empty()) return "no local command";
    std::error_code ec;
    fs::create_directories(wdir(project_id), ec);
    fs::path logp = wdir(project_id) / "log.txt";
#ifdef _WIN32
    SECURITY_ATTRIBUTES sa{sizeof(sa), nullptr, TRUE};
    HANDLE log = CreateFileW(logp.wstring().c_str(), FILE_APPEND_DATA, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                             &sa, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
    if (log == INVALID_HANDLE_VALUE) return "cannot start: " + args[0];
    HANDLE nul = CreateFileA("NUL", GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE, &sa, OPEN_EXISTING, 0, nullptr);
    std::string cmd;
    for (auto& a : args) cmd += (cmd.empty() ? "" : " ") + win_quote(a);
    STARTUPINFOW si{};
    si.cb = sizeof(si);
    si.dwFlags = STARTF_USESTDHANDLES;
    si.hStdInput = nul;
    si.hStdOutput = log;
    si.hStdError = log;
    PROCESS_INFORMATION pi{};
    std::wstring wcmd = widen(cmd);
    std::vector<wchar_t> buf(wcmd.begin(), wcmd.end());
    buf.push_back(L'\0');
    std::wstring eb = env_block(envs);
    BOOL ok = CreateProcessW(nullptr, buf.data(), nullptr, nullptr, TRUE,
                             CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | CREATE_UNICODE_ENVIRONMENT, (LPVOID)eb.data(),
                             nullptr, &si, &pi);
    CloseHandle(log);
    if (nul != INVALID_HANDLE_VALUE) CloseHandle(nul);
    if (!ok) return "cannot start: " + args[0];
    CloseHandle(pi.hThread);
    out.pid = (long)pi.dwProcessId;
    out.h = pi.hProcess;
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
        for (auto& [k, v] : envs) setenv(k.c_str(), v.c_str(), 1);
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
    out.pid = (long)p;
#endif
    return "";
}

// 子が終わるのを待つ（timeout_ms < 0 なら終わるまで）。終わっていれば終了コード（シグナルは 128 + 番号）、まだなら -1000
inline int wait_child(Child& c, int timeout_ms)
{
#ifdef _WIN32
    if (WaitForSingleObject(c.h, timeout_ms < 0 ? INFINITE : (DWORD)timeout_ms) != WAIT_OBJECT_0) return -1000;
    DWORD code = 0;
    GetExitCodeProcess(c.h, &code);
    return (int)code;
#else
    int st = 0;
    if (timeout_ms < 0) {
        while (waitpid((pid_t)c.pid, &st, 0) < 0)
            if (errno != EINTR) return -1;
    } else {
        double t0 = now_sec();
        for (;;) {
            if (waitpid((pid_t)c.pid, &st, WNOHANG) == (pid_t)c.pid) break;
            if ((now_sec() - t0) * 1000 >= timeout_ms) return -1000;
            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        }
    }
    return WIFEXITED(st) ? WEXITSTATUS(st) : (WIFSIGNALED(st) ? 128 + WTERMSIG(st) : -1);
#endif
}

inline void close_child(Child& c)
{
#ifdef _WIN32
    if (c.h) CloseHandle(c.h);
    c.h = nullptr;
#endif
}

// ---- 見張り: 子プロセスが終わったら、restart の決まりで立て直す（ECS の restartPolicy と同じ決まり）----
// 立て直すのは: 止める操作をしていない、プロジェクトが「動かしておく」のまま、終了コードが ignored_exit_codes に無い、
// restart_attempt_period 秒以上動いていた。立て直さないときは event に終了コードを書く（画面は crashed になる）。
// 見張るのはこのサーバが立てた子だけ（サーバを立て直す前から動いているものは立て直さない）。

struct Monitor {
    std::atomic<bool> stop{false};  // 止める操作をした
};

inline std::mutex& mon_lock()
{
    static std::mutex m;
    return m;
}
inline std::map<std::string, std::shared_ptr<Monitor>>& monitors()
{
    static auto* m = new std::map<std::string, std::shared_ptr<Monitor>>();  // 終了時に壊さない
    return *m;
}

inline void watch_child(std::string project_id, Child c, json spec, std::shared_ptr<Monitor> m, double t0)
{
    RestartPolicy rp = restart_policy(spec);
    for (;;) {
        int code = wait_child(c, -1);
        close_child(c);
        double ran = now_sec() - t0;
        db_lock_t lk;
        try {
            sql::connection& db = get_sql_connection();
            const auto tab = test::watch::WatchProject{};
            Row r;
            bool found = false;
            for (const auto& x : db(select(all_of(tab)).from(tab).where(tab.projectId == project_id and tab.status == "active"))) {
                r = to_row(x);
                found = true;
            }
            if (m->stop || !found || !r.desired || r.task != std::to_string(c.pid)) return;
            bool ignored = std::find(rp.ignored.begin(), rp.ignored.end(), code) != rp.ignored.end();
            if (!rp.enabled || ignored || ran < rp.period) {
                set_event(r, "exited (code " + std::to_string(code) + ")");
                save_row(db, r);
                return;
            }
            Child next;
            double started = now_sec();
            std::string err = spawn(project_id, project_env(r), spec, next);
            if (!err.empty()) {
                set_event(r, err);
                save_row(db, r);
                return;
            }
            r.task = std::to_string(next.pid);
            set_event(r, "restarted after exit " + std::to_string(code) + " (pid " + std::to_string(next.pid) + ")");
            save_row(db, r);
            fprintf(stderr, "watch: restart %s after exit %d\n", project_id.c_str(), code);
            c = next;
            t0 = started;
        } catch (const std::exception& e) {
            fprintf(stderr, "watch: monitor %s: %s\n", project_id.c_str(), e.what());
            db_reset_connection();
            return;
        }
    }
}

inline void start_monitor(const std::string& project_id, const Child& c, const json& spec, double t0)
{
    auto m = std::make_shared<Monitor>();
    {
        std::lock_guard<std::mutex> g(mon_lock());
        auto& ms = monitors();
        auto it = ms.find(project_id);
        if (it != ms.end()) it->second->stop = true;
        ms[project_id] = m;
    }
    std::thread(watch_child, project_id, c, spec, m, t0).detach();
}

// 起動できなければ fail の message、できれば空。r.task に pid を入れる
inline std::string local_start(Row& r, const json& spec)
{
    if (pid_alive(task_pid(r))) return "";
    if (local_command(spec).empty()) return "no local command for " + r.type;
    double t0 = now_sec();
    Child c;
    std::string err = spawn(r.project_id, project_env(r), spec, c);
    if (!err.empty()) return err;
    r.task = std::to_string(c.pid);
    int code = wait_child(c, (int)(LOCAL_START_WAIT * 1000));
    if (code != -1000) {
        close_child(c);
        return "exited right after start (code " + std::to_string(code) + ")";
    }
    set_event(r, "started (pid " + std::to_string(c.pid) + ")");
    start_monitor(r.project_id, c, spec, t0);
    return "";
}

inline std::string local_stop(const Row& r)
{
    {
        std::lock_guard<std::mutex> g(mon_lock());
        auto it = monitors().find(r.project_id);
        if (it != monitors().end()) it->second->stop = true;  // 止めたものは見張りが立て直さない
    }
    long pid = task_pid(r);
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

inline std::vector<std::string> local_log(const std::string& project_id, int lines)
{
    std::vector<std::string> out;
    fs::path p = wdir(project_id) / "log.txt";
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

// ---- ecs: Fargate のタスク ----

inline std::vector<std::string> csv_env(const char* name)
{
    std::vector<std::string> out;
    std::string s = app::env(name), cur;
    s += ",";
    for (char c : s) {
        if (c == ',') {
            size_t b = cur.find_first_not_of(" \t"), e = cur.find_last_not_of(" \t");
            if (b != std::string::npos) out.push_back(cur.substr(b, e - b + 1));
            cur.clear();
        } else {
            cur += c;
        }
    }
    return out;
}

inline std::string task_id_of(const std::string& arn)
{
    size_t i = arn.rfind('/');
    return i == std::string::npos ? arn : arn.substr(i + 1);
}

inline std::string ecs_start(Row& r)
{
    std::string err;
    std::string arn = awsc::ecs_run_task(app::env("ECS_CLUSTER"), app::env("ECS_TASK_PREFIX") + r.type, r.type,
                                         r.project_id, project_env(r), csv_env("ECS_SUBNETS"),
                                         csv_env("ECS_SECURITY_GROUPS"), app::env("ECS_PUBLIC_IP") == "1", err);
    if (arn.empty()) return err;
    r.task = arn;
    set_event(r, "task started " + task_id_of(arn));
    return "";
}

// ---- 状態 ----

// info: ecs ならそのタスクの DescribeTasks の結果（無ければ nullptr）。local では使わない
inline json project_json(const Row& r, const awsc::EcsTask* info)
{
    const json* spec = type_spec(r.type);
    std::string event = r.event, event_time = r.event_time;
    bool alive = false, busy = false;
    if (runner() == "ecs") {
        std::string last = info ? info->last : "STOPPED";
        if (last == "STOPPED") {
            if (info) {
                event = info->reason + (info->has_exit ? " (exit " + std::to_string(info->exit_code) + ")" : "");
                if (info->stopped_at > 0) event_time = app::utc_str((time_t)info->stopped_at);
            }
        } else {
            alive = last == "RUNNING";
            busy = !alive;
        }
    } else {
        alive = pid_alive(task_pid(r));
    }
    std::string state;
    if (r.desired) state = alive ? "running" : (busy ? "starting" : (!r.task.empty() ? "crashed" : "stopped"));
    else state = alive || busy ? "stopping" : "stopped";
    return {{"project_id", r.project_id}, {"name", r.name}, {"type", r.type},
            {"title", spec ? spec->value("title", r.type) : r.type}, {"user", r.user}, {"created_at", r.created_at},
            {"state", state}, {"desired", r.desired}, {"running", alive ? 1 : 0}, {"event", event},
            {"event_time", event_time}};
}

inline bool ecs_infos(const std::vector<Row>& rows, std::map<std::string, awsc::EcsTask>& out, std::string& err)
{
    std::vector<std::string> arns;
    for (auto& r : rows)
        if (!r.task.empty()) arns.push_back(r.task);
    if (runner() != "ecs" || arns.empty()) return true;
    return awsc::ecs_describe_tasks(app::env("ECS_CLUSTER"), arns, out, err);
}

inline const awsc::EcsTask* info_of(const std::map<std::string, awsc::EcsTask>& m, const Row& r)
{
    auto it = m.find(r.task);
    return it == m.end() ? nullptr : &it->second;
}

// 動いているか。ecs では止まりきっていないものも動いているとみなす
inline bool is_alive(const Row& r, std::string& err)
{
    if (runner() != "ecs") return pid_alive(task_pid(r));
    if (r.task.empty()) return false;
    std::map<std::string, awsc::EcsTask> m;
    if (!ecs_infos({r}, m, err)) return false;
    auto* i = info_of(m, r);
    return i && i->last != "STOPPED";
}

inline std::string stop_row(Row& r)
{
    r.desired = 0;
    std::string err;
    if (runner() == "ecs") {
        bool alive = is_alive(r, err);
        if (!err.empty()) return err;
        if (alive && !awsc::ecs_stop_task(app::env("ECS_CLUSTER"), r.task, "stopped from the watch page", err))
            return err;
    } else {
        err = local_stop(r);
        if (!err.empty()) return err;
    }
    set_event(r, "stop requested");
    return "";
}

// ---- API ----

// 画面がログインした人と会社を知るため。会社に入っていない人にも答える（画面が案内を出す）
inline json api_config(json& p, std::string auth)
{
    sql::connection& db = get_sql_connection();
    common::Who w = common::who(db, auth, false);
    if (!w.err.empty()) return common::fail(w.err);
    json company = nullptr;
    if (!w.company.empty()) company = {{"id", w.company}, {"name", w.company_name}};
    json types = json::array();
    for (auto& [k, v] : watchers_spec()["watchers"].items()) types.push_back({{"type", k}, {"title", v.value("title", k)}});
    return {{"status", "success"}, {"user", w.user}, {"runner", runner()}, {"types", types}, {"company", company}};
}

inline json api_project_create(json& p, std::string auth)
{
    sql::connection& db = get_sql_connection();
    common::Who w = common::who(db, auth);
    if (!w.err.empty()) return common::fail(w.err);
    std::string t = p.is_object() && p.contains("type") && p["type"].is_string() ? p["type"].get<std::string>() : "";
    if (!type_spec(t)) return common::fail("bad type");
    std::string name;
    if (!get_name(p, name)) return common::fail("bad name");
    std::string project_id = app::random_hex(16), now = app::now_str();
    const auto tab = test::watch::WatchProject{};
    db(insert_into(tab).set(tab.projectId = project_id, tab.company = w.company, tab.name = name, tab.type = t,
                            tab.user = w.user, tab.status = "active", tab.desired = 0, tab.task = "", tab.event = "",
                            tab.eventTime = "", tab.createdAt = now, tab.updatedAt = now));
    return {{"status", "success"}, {"project_id", project_id}};
}

inline json api_project_list(json& p, std::string auth)
{
    sql::connection& db = get_sql_connection();
    common::Who w = common::who(db, auth);
    if (!w.err.empty()) return common::fail(w.err);
    const auto tab = test::watch::WatchProject{};
    std::vector<Row> rows;
    for (const auto& r : db(select(all_of(tab)).from(tab).where(tab.company == w.company and tab.status == "active")
                                .order_by(tab.id.desc())))
        rows.push_back(to_row(r));
    std::map<std::string, awsc::EcsTask> infos;
    std::string err;
    if (!ecs_infos(rows, infos, err)) return common::fail(err);
    json out = json::array();
    for (auto& r : rows) out.push_back(project_json(r, info_of(infos, r)));
    return {{"status", "success"}, {"runner", runner()}, {"projects", out}};
}

// 失敗なら fail を返す（null でなければそれを返す）
inline json get_row(sql::connection& db, const json& p, const std::string& auth, common::Who& w, Row& r)
{
    w = common::who(db, auth);
    if (!w.err.empty()) return common::fail(w.err);
    std::string project_id;
    if (!get_project_id(p, project_id)) return common::fail("project_id is required");
    if (!find_project(db, w.company, project_id, r)) return common::fail("no such project");
    return nullptr;
}

inline json api_project_rename(json& p, std::string auth)
{
    sql::connection& db = get_sql_connection();
    common::Who w;
    Row r;
    json f = get_row(db, p, auth, w, r);
    if (!f.is_null()) return f;
    std::string name;
    if (!get_name(p, name)) return common::fail("bad name");
    r.name = name;
    r.updated_at = app::now_str();
    save_row(db, r);
    return {{"status", "success"}};
}

inline json api_project_delete(json& p, std::string auth)
{
    sql::connection& db = get_sql_connection();
    common::Who w;
    Row r;
    json f = get_row(db, p, auth, w, r);
    if (!f.is_null()) return f;
    std::string err = stop_row(r);
    if (!err.empty()) return common::fail(err);
    save_row(db, r);
    const auto tab = test::watch::WatchProject{};
    db(update(tab).set(tab.status = "deleted").where(tab.projectId == r.project_id and tab.company == r.company));
    if (runner() != "ecs") {
        std::error_code ec;
        fs::remove_all(wdir(r.project_id), ec);
        for (int i = 0; ec && i < 20; i++) {  // Windows: 止めたプロセスがログを閉じるまで少し待つ
            std::this_thread::sleep_for(std::chrono::milliseconds(100));
            ec.clear();
            fs::remove_all(wdir(r.project_id), ec);
        }
    }
    fprintf(stderr, "watch: delete %s by %s\n", r.project_id.c_str(), w.user.c_str());
    return {{"status", "success"}};
}

inline json start_stop(json& p, const std::string& auth, bool start)
{
    sql::connection& db = get_sql_connection();
    common::Who w;
    Row r;
    json f = get_row(db, p, auth, w, r);
    if (!f.is_null()) return f;
    std::string err;
    if (start) {
        bool alive = is_alive(r, err);
        if (!err.empty()) return common::fail(err);
        r.desired = 1;
        if (!alive) {
            const json* spec = type_spec(r.type);
            if (!spec) err = "no such type: " + r.type;
            else err = runner() == "ecs" ? ecs_start(r) : local_start(r, *spec);
            if (!err.empty()) {
                r.desired = 0;
                set_event(r, err);
                save_row(db, r);
                return common::fail(err);
            }
        }
    } else {
        err = stop_row(r);
        if (!err.empty()) return common::fail(err);
    }
    r.updated_at = app::now_str();
    save_row(db, r);
    std::map<std::string, awsc::EcsTask> infos;
    if (!ecs_infos({r}, infos, err)) return common::fail(err);
    fprintf(stderr, "watch: %s %s by %s\n", start ? "start" : "stop", r.project_id.c_str(), w.user.c_str());
    return {{"status", "success"}, {"project", project_json(r, info_of(infos, r))}};
}

inline json api_start(json& p, std::string auth) { return start_stop(p, auth, true); }
inline json api_stop(json& p, std::string auth) { return start_stop(p, auth, false); }

inline json api_log(json& p, std::string auth)
{
    sql::connection& db = get_sql_connection();
    common::Who w;
    Row r;
    json f = get_row(db, p, auth, w, r);
    if (!f.is_null()) return f;
    int n = 30;
    if (p.is_object() && p.contains("lines")) {
        if (!p["lines"].is_number_integer() || p["lines"].get<long long>() < 1 || p["lines"].get<long long>() > 200)
            return common::fail("lines must be 1..200");
        n = (int)p["lines"].get<long long>();
    }
    std::vector<std::string> lines;
    if (runner() == "ecs") {
        if (r.task.empty()) return {{"status", "success"}, {"lines", json::array()}};
        std::string err;
        lines = awsc::logs_get(app::env("LOG_GROUP_PREFIX") + r.type, r.type + "/" + r.type + "/" + task_id_of(r.task), n,
                               err);
        if (!err.empty()) return common::fail(err);
    } else {
        lines = local_log(r.project_id, n);
    }
    return {{"status", "success"}, {"lines", lines}};
}

inline json api_empty(json& req, std::string auth = "") { return json::object(); }

#define WATCH_ROUTE(name, fn)                                                                       \
    svr.Post("/api/watch/v0/" name, [](const Request& req, Response& res) { API_CALL(fn); });       \
    svr.Options("/api/watch/v0/" name, [](const Request& req, Response& res) { API_CALL(api_empty); })

inline void init_api_watch(Server& svr)
{
    {
        db_lock_t lk;
        create_tables(get_sql_connection());
    }
    fprintf(stderr, "watch: runner=%s\n", runner().c_str());
    watchers_spec();
    WATCH_ROUTE("config", api_config);
    WATCH_ROUTE("project_create", api_project_create);
    WATCH_ROUTE("project_list", api_project_list);
    WATCH_ROUTE("project_rename", api_project_rename);
    WATCH_ROUTE("project_delete", api_project_delete);
    WATCH_ROUTE("start", api_start);
    WATCH_ROUTE("stop", api_stop);
    WATCH_ROUTE("log", api_log);
}

}  // namespace watch

#endif
