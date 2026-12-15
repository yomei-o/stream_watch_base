// stream_watch_base の API クライアント（C++、ヘッダオンリー）。Python 版は client/swb_client.py（同じ関数）。
//
//   swb::Client c("http://127.0.0.1:8000");
//   c.login("alice", "pw");                    // または OAuth: auto [t, url] = c.oauth_start(); ブラウザで url → c.oauth_wait(t)
//   json cfg = c.config();                     // ログインした人と会社
//   c.watch("start", {{"name", "compute"}});   // 常駐させるものを起動（list / start / stop / log）
//
// https を使うときは CPPHTTPLIB_OPENSSL_SUPPORT を定義する（このリポでは cpp/openssl の mbedtls 版）。
#ifndef SWB_CLIENT_HPP_
#define SWB_CLIENT_HPP_

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cstdio>
#include <functional>
#include <map>
#include <mutex>
#include <random>
#include <stdexcept>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "httplib.h"
#include "json.hpp"

namespace swb {

using json = nlohmann::json;

struct ApiError : std::runtime_error {
    using std::runtime_error::runtime_error;
};

// "https://host:port/path?query" → ("https://host:port", "/path?query")
inline std::pair<std::string, std::string> split_url(const std::string& url)
{
    size_t s = url.find("://");
    size_t p = url.find('/', s == std::string::npos ? 0 : s + 3);
    if (p == std::string::npos) return {url, "/"};
    return {url.substr(0, p), url.substr(p)};
}

inline std::string url_encode(const std::string& s)
{
    static const char* hex = "0123456789ABCDEF";
    std::string o;
    for (unsigned char c : s) {
        if (isalnum(c) || c == '-' || c == '_' || c == '.' || c == '~') {
            o += (char)c;
        } else {
            o += '%';
            o += hex[c >> 4];
            o += hex[c & 15];
        }
    }
    return o;
}

class Client {
public:
    std::string base, token;
    int timeout = 60;

    explicit Client(std::string base_url, std::string tok = "") : base(std::move(base_url)), token(std::move(tok))
    {
        while (!base.empty() && base.back() == '/') base.pop_back();
    }

    // ---- 共通 ----
    json call(const std::string& path, const json& body = json::object(), bool need_success = true) const
    {
        auto [host, prefix] = split_url(base);
        std::string full = (prefix == "/" ? "" : prefix) + path;
        httplib::Headers h;
        if (!token.empty()) h.emplace("Authorization", "Bearer " + token);
        for (int i = 0;; i++) {
            httplib::Client cli(host);
            cli.set_connection_timeout(10, 0);
            cli.set_read_timeout(timeout, 0);
            auto r = cli.Post(full, h, body.dump(), "application/json");
            if (!r) {
                if (i == 2) throw ApiError(path + ": " + httplib::to_string(r.error()));
            } else if (r->status == 502 || r->status == 503 || r->status == 504) {
                // Lambda の 502/503（起動の重なりなど）は少し待ってやり直す
                if (i == 2) throw ApiError(path + ": HTTP " + std::to_string(r->status) + " " + r->body.substr(0, 300));
            } else if (r->status != 200) {
                throw ApiError(path + ": HTTP " + std::to_string(r->status) + " " + r->body.substr(0, 300));
            } else {
                json res = json::parse(r->body.empty() ? "{}" : r->body, nullptr, false);
                if (res.is_discarded()) throw ApiError(path + ": not JSON");
                if (need_success && res.value("status", "") != "success") {
                    std::string m = res.contains("message") && res["message"].is_string() ? res["message"].get<std::string>()
                                                                                           : res.dump();
                    throw ApiError(path + ": " + m);
                }
                return res;
            }
            std::this_thread::sleep_for(std::chrono::seconds(1 + i));
        }
    }

    // 常駐させるものの操作: /api/watch/v0/<name>（config / list / start / stop / log）
    json watch(const std::string& name, const json& body = json::object()) const
    {
        return call("/api/watch/v0/" + name, body);
    }

    // ログインした人（user）と会社（company: {id, name} か null）
    json config() const { return watch("config"); }

    // ---- ログイン ----
    std::string login(const std::string& user, const std::string& password)
    {
        json r = call("/api/user/v0/login", {{"user", user}, {"password", password}});
        token = r["access_token"].get<std::string>();
        return token;
    }

    // (ticket, ブラウザで開く URL)。開いてログインしたら oauth_wait(ticket)
    std::pair<std::string, std::string> oauth_start(const std::string& return_path = "") const
    {
        std::random_device rd;
        static const char* hex = "0123456789abcdef";
        std::string t;
        for (int i = 0; i < 32; i++) t += hex[rd() & 15];
        std::string url = base + "/api/auth/safie-auth?ticket=" + t;
        if (!return_path.empty()) url += "&return=" + url_encode(return_path);
        return {t, url};
    }

    bool oauth_poll(const std::string& ticket)
    {
        json r = call("/api/auth/v0/ticket", {{"ticket", ticket}}, false);
        if (r.value("status", "") != "success") return false;
        token = r["access_token"].get<std::string>();
        return true;
    }

    void oauth_wait(const std::string& ticket, int timeout_s = 300)
    {
        auto t0 = std::chrono::steady_clock::now();
        while (std::chrono::steady_clock::now() - t0 < std::chrono::seconds(timeout_s)) {
            if (oauth_poll(ticket)) return;
            std::this_thread::sleep_for(std::chrono::seconds(2));
        }
        throw ApiError("oauth: timed out");
    }
};

}  // namespace swb

#endif
