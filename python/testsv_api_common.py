"""ログインした人と会社の確認、失敗の返し方、API の受け口。C++ 版は cpp/main/testsv_api_common.h。

会社 = object の folder/company（admin_company.html で作るもの）。ユーザの company 列がその guid を指す。
"""
import sys

from fastapi import Request

import app_common as app
import model_object
from database import SessionLocal
from testsv_api_user import get_user_from_session


def data_root():
    return app.env("DATA_ROOT", "data")


def fail(msg):
    return {"status": "fail", "message": msg}


class Who:
    def __init__(self):
        self.user = self.company = self.company_name = self.err = ""


def find_company(db, guid):
    """会社の名前を返す。無ければ None"""
    if not guid:
        return None
    O = model_object.Object
    r = (db.query(O.name).filter(O.guid == guid, O.type == "folder", O.subtype == "company",
                                 O.enable == "enabled").first())
    return None if r is None else (r.name or "")


def who(db, auth, need_company=True) -> Who:
    """呼び出し元のユーザと会社。err が空でなければそれを返して断る"""
    w = Who()
    u = get_user_from_session(db, auth) if auth else None
    if u is None or not u.user:
        w.err = "not logged in"
        return w
    w.user = u.user
    name = find_company(db, u.company or "")
    if name is not None:
        w.company, w.company_name = u.company, name
    elif need_company:
        w.err = "not a member of any company"
    return w


def bearer(request: Request) -> str:
    h = request.headers.get("authorization", "").strip()
    if h.lower().startswith("bearer"):
        parts = h[6:].strip().split(None, 1)
        return parts[0] if parts else ""
    return ""


def make(fn):
    """fn(db, p, auth, request) -> dict を POST の受け口にする（本文が JSON でなければ {}、例外は {}）"""
    async def handler(request: Request):
        try:
            p = await request.json()
            if not isinstance(p, dict):
                p = {}
        except Exception:
            p = {}
        auth = bearer(request)

        def run():
            db = SessionLocal()
            try:
                return fn(db, p, auth, request)
            except Exception as e:
                print("api: %s: %s" % (fn.__name__, e), file=sys.stderr)
                db.rollback()
                return {}
            finally:
                db.close()

        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(run)
    return handler
