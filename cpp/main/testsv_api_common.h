// ログインした人と会社の確認、失敗の返し方。Python 版は python/testsv_api_common.py。
//
// 会社 = object の folder/company（admin_company.html で作るもの）。ユーザの company 列がその guid を指す。
#ifndef API_COMMON_H_
#define API_COMMON_H_

#include <filesystem>
#include <string>

#include "app_common.h"
#include "database.h"
#include "model_object.h"
#include "testsv_api_user.h"

namespace common {

using json = nlohmann::json;
namespace fs = std::filesystem;

inline fs::path data_root() { return fs::path(app::env("DATA_ROOT", "data")); }

inline json fail(const std::string& msg) { return {{"status", "fail"}, {"message", msg}}; }

// 呼び出し元のユーザと会社。err が空でなければそれを返して断る
struct Who {
    std::string user, company, company_name, err;
};

// 会社の名前を返す。無ければ false
inline bool find_company(sql::connection& db, const std::string& guid, std::string& name)
{
    if (guid.empty()) return false;
    const auto tab = test::object::Object{};
    for (const auto& r : db(select(tab.name).from(tab).where(tab.guid == guid and tab.type == "folder" and
                                                              tab.subtype == "company" and tab.enable == "enabled"))) {
        name = r.name.is_null() ? "" : std::string(r.name);
        return true;
    }
    return false;
}

inline Who who(sql::connection& db, const std::string& auth, bool need_company = true)
{
    Who w;
    json u = user::get_sessioned_user(db, auth);
    if (!u.is_object() || u.value("user", "").empty()) {
        w.err = "not logged in";
        return w;
    }
    w.user = u["user"];
    std::string c = u.contains("company") && u["company"].is_string() ? u["company"].get<std::string>() : "";
    if (find_company(db, c, w.company_name)) w.company = c;
    else if (need_company) w.err = "not a member of any company";
    return w;
}

}  // namespace common

#endif
