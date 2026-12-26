#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Sunwin API - lấy lịch sử phiên (session history) của tất cả các bàn.

Cách dùng:
  1) CLI:   python sunwin_api.py --all
  2) Server: python sunwin_api.py --serve 8080
     GET  /tables
     GET  /history?table=305&limit=100
     GET  /all?limit=100

Phụ thuộc: pip install websockets
"""

import argparse
import hashlib
import json
import os
import random
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs
from urllib import request as urlrequest

try:
    import asyncio
    import websockets
except ImportError:  # pragma: no cover
    websockets = None

# ---------------------------------------------------------------------------
# Cấu hình (có thể override bằng biến môi trường)
# ---------------------------------------------------------------------------
USERNAME = os.environ.get("SUNWIN_USER", "HuyDaiXuSunWin")
PASSWORD = os.environ.get("SUNWIN_PASS", "Nguyenvangiahuy123")

BRAND = os.environ.get("SUNWIN_BRAND", "sun.win")
PLATFORM_ID = int(os.environ.get("SUNWIN_PLATFORM_ID", "2"))
HSK = os.environ.get("SUNWIN_HSK", "domaytimduocday")
LOGIN_URL = os.environ.get("SUNWIN_LOGIN_URL", "https://api.azhkthg1.net/id")

# Các bàn có lịch sử phiên qua WebSocket "Livestream"
TABLES = {
    305: {
        "name": "Tài Xỉu",
        "ws": "wss://ws-taixiu-ls.azhkthg1.com/websocket",
        "plugin": "TaiXiuLivestreamPlugin",
        "type": "dice",
    },
    306: {
        "name": "Xóc Đĩa",
        "ws": "wss://ws-xocdia-ls.azhkthg1.com/websocket",
        "plugin": "ShakeDiskLivestreamPlugin",
        "type": "xocdia",
    },
    311: {
        "name": "SicBo 88",
        "ws": "wss://livecasino.azhkthg1.com/websocket-sicbo88",
        "plugin": "Sicbo88Plugin",
        "type": "dice",
    },
    316: {
        "name": "Baccarat",
        "ws": "wss://livearena.azhkthg1.net/bcr",
        "plugin": "BaccaratLivestreamPlugin",
        "type": "baccarat",
    },
    317: {
        "name": "Xóc Đĩa Thủy Tinh",
        "ws": "wss://livearena.azhkthg1.net/xdtt",
        "plugin": "ShakeDiskGlassLivestreamPlugin",
        "type": "xocdia",
    },
    504: {
        "name": "Baccarat 8",
        "ws": "wss://livearena.azhkthg1.net/bcr8",
        "plugin": "Baccarat8LivestreamPlugin",
        "type": "baccarat",
    },
}

VN_TZ = timezone(timedelta(hours=7))


# ---------------------------------------------------------------------------
# Đăng nhập
# ---------------------------------------------------------------------------
def md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def random_device_id() -> str:
    return "".join(random.choice("0123456789abcdef") for _ in range(16))


class SunwinSession:
    def __init__(self, username: str, password: str):
        self.username = username
        self.password = password
        self.device_id = random_device_id()
        self.access_token = None
        self.refresh_token = None
        self.ws_token = None
        self.signature = None
        self.info = None
        self.expire_at = 0

    def login(self):
        h = md5(f"{self.username}{self.password}{PLATFORM_ID}{self.device_id}{HSK}")
        payload = {
            "command": "loginHash",
            "username": self.username,
            "password": self.password,
            "platformId": PLATFORM_ID,
            "advId": "",
            "deviceId": self.device_id,
            "hash": h,
            "brand": BRAND,
            "sessionId": "",
        }
        data = json.dumps(payload).encode("utf-8")
        req = urlrequest.Request(
            LOGIN_URL,
            data=data,
            headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        )
        with urlrequest.urlopen(req, timeout=20) as r:
            res = json.loads(r.read().decode("utf-8"))
        if res.get("status") != 0:
            raise RuntimeError(f"Login thất bại: {res}")
        d = res["data"]
        self.access_token = d.get("accessToken")
        self.refresh_token = d.get("refreshToken")
        self.ws_token = d.get("wsToken")
        self.signature = d.get("signature")
        self.info = d.get("info")
        self.expire_at = int(d.get("expireIn") or 0)
        return self

    def ensure(self):
        if not self.ws_token or (self.expire_at and time.time() * 1000 > self.expire_at - 60_000):
            self.login()
        return self


# ---------------------------------------------------------------------------
# Lấy lịch sử phiên qua WebSocket
# ---------------------------------------------------------------------------
def _parse_result(table_type: str, raw: str):
    """Trả về dict mô tả kết quả từ resultRaw."""
    if raw is None:
        return None
    raw = str(raw)
    if table_type == "dice":
        dice = [int(c) for c in raw if c.isdigit()]
        if len(dice) == 3:
            s = sum(dice)
            return {
                "dice": dice,
                "sum": s,
                "result": "TÀI" if s >= 11 else "XỈU",
            }
        return {"raw": raw}
    if table_type == "xocdia":
        return {
            "raw": raw,
            "chan": raw.count("1") if set(raw) <= set("01") else None,
        }
    return {"raw": raw}


async def _ws_fetch(session: SunwinSession, table_id: int, timeout: float = 12.0):
    cfg = TABLES[table_id]
    if websockets is None:
        raise RuntimeError("Thiếu thư viện websockets. Chạy: pip install websockets")

    url = f"{cfg['ws']}?token={session.ws_token}"
    info = json.dumps(session.info, separators=(",", ":"))
    login_msg = [
        1,
        "Livestream",
        session.username,
        session.password,
        {"info": info, "signature": session.signature, "pid": 4, "subi": True},
    ]
    sub_msg = [6, "Livestream", cfg["plugin"], {"cmd": 1950}]

    async with websockets.connect(
        url,
        additional_headers={
            "Origin": "https://web.sun.fun",
            "User-Agent": "Mozilla/5.0",
        },
        open_timeout=timeout,
    ) as ws:
        await ws.send(json.dumps(login_msg))
        # chờ LOGIN response
        for _ in range(4):
            msg = await asyncio.wait_for(ws.recv(), timeout=timeout)
            if isinstance(msg, str) and msg.startswith("[1"):
                break
        await ws.send(json.dumps(sub_msg))
        deadline = time.time() + timeout
        best = None
        while time.time() < deadline:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=max(0.1, deadline - time.time()))
            except asyncio.TimeoutError:
                break
            try:
                j = json.loads(msg)
            except Exception:
                continue
            if not (isinstance(j, list) and len(j) > 1 and j[0] == 5 and isinstance(j[1], dict)):
                continue
            body = j[1]
            if "htr" not in body and "sessionId" not in body:
                continue
            htr = body.get("htr") or []
            sessions = []
            for it in htr:
                raw = it.get("resultRaw")
                sessions.append(
                    {
                        "sessionId": it.get("sessionId"),
                        "resultRaw": raw,
                        "time": it.get("st"),
                        "timeStr": datetime.fromtimestamp(
                            (it.get("st") or 0) / 1000, tz=VN_TZ
                        ).strftime("%Y-%m-%d %H:%M:%S")
                        if it.get("st")
                        else None,
                        "parsed": _parse_result(cfg["type"], raw),
                    }
                )
            result = {
                "tableId": table_id,
                "name": cfg["name"],
                "plugin": cfg["plugin"],
                "currentSessionId": body.get("sessionId"),
                "count": len(sessions),
                "sessions": sessions,
            }
            if best is None or len(sessions) > len(best["sessions"]):
                best = result
            if sessions:
                return result
            # tiếp tục chờ message khác có thể chứa htr
        if best is not None:
            return best
    raise TimeoutError(f"Bàn {table_id} không trả về dữ liệu lịch sử")


def get_history(session: SunwinSession, table_id: int, limit: int = None, timeout: float = 12.0):
    if table_id not in TABLES:
        raise KeyError(f"Không hỗ trợ bàn {table_id}. Các bàn: {sorted(TABLES)}")
    session.ensure()
    res = asyncio.run(_ws_fetch(session, table_id, timeout=timeout))
    sessions = res["sessions"]
    if limit and limit > 0:
        sessions = sessions[-limit:]
        res["sessions"] = sessions
        res["count"] = len(sessions)
    return res


async def _ws_fetch_all(session: SunwinSession, table_ids, timeout=12.0):
    tasks = {tid: asyncio.create_task(_ws_fetch(session, tid, timeout)) for tid in table_ids}
    out = {}
    for tid, t in tasks.items():
        try:
            out[tid] = await t
        except Exception as e:
            out[tid] = {"tableId": tid, "name": TABLES[tid]["name"], "error": str(e), "sessions": []}
    return out


def get_all_history(session: SunwinSession, table_ids=None, limit: int = None, timeout: float = 12.0):
    table_ids = list(table_ids or TABLES.keys())
    session.ensure()
    raw = asyncio.run(_ws_fetch_all(session, table_ids, timeout=timeout))
    result = {}
    for tid, r in raw.items():
        if limit and r.get("sessions"):
            r["sessions"] = r["sessions"][-limit:]
            r["count"] = len(r["sessions"])
        result[str(tid)] = r
    return result


# ---------------------------------------------------------------------------
# HTTP API server
# ---------------------------------------------------------------------------
SESSION = None
SESSION_LOCK = threading.Lock()
CACHE = {}
CACHE_TTL = 10  # giây


def get_session():
    global SESSION
    with SESSION_LOCK:
        if SESSION is None:
            SESSION = SunwinSession(USERNAME, PASSWORD).login()
        else:
            SESSION.ensure()
        return SESSION


def cached(key, fn):
    now = time.time()
    hit = CACHE.get(key)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    val = fn()
    CACHE[key] = (now, val)
    return val


class Handler(BaseHTTPRequestHandler):
    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # yên lặng
        pass

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        limit = int(q.get("limit", ["200"])[0])
        try:
            if u.path in ("/tables", "/"):
                return self._json(
                    {
                        "tables": [
                            {"tableId": k, "name": v["name"], "plugin": v["plugin"]}
                            for k, v in TABLES.items()
                        ]
                    }
                )
            if u.path == "/history":
                tid = int(q.get("table", ["305"])[0])
                data = cached(
                    ("h", tid, limit),
                    lambda: get_history(get_session(), tid, limit=limit),
                )
                return self._json(data)
            if u.path == "/all":
                data = cached(
                    ("all", limit),
                    lambda: get_all_history(get_session(), limit=limit),
                )
                return self._json(data)
            return self._json({"error": "not found", "paths": ["/tables", "/history?table=305", "/all"]}, 404)
        except Exception as e:
            return self._json({"error": str(e)}, 500)


def serve(port: int = 8080):
    httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"API server: http://0.0.0.0:{port}  (/tables, /history?table=305, /all)")
    httpd.serve_forever()


def main():
    global USERNAME, PASSWORD
    p = argparse.ArgumentParser(description="Sunwin session history API")
    p.add_argument("--user", default=USERNAME, help="tài khoản")
    p.add_argument("--pass", dest="password", default=PASSWORD, help="mật khẩu")
    p.add_argument("--all", action="store_true", help="lấy lịch sử tất cả các bàn (in JSON)")
    p.add_argument("--table", type=int, help="lấy 1 bàn theo tableId")
    p.add_argument("--limit", type=int, default=200, help="số phiên trả về (tối đa 200)")
    p.add_argument("--serve", type=int, nargs="?", const=8080, help="chạy HTTP API server")
    p.add_argument("--out", default="", help="ghi kết quả JSON ra file")
    a = p.parse_args()

    if a.user:
        USERNAME = a.user
    if a.password:
        PASSWORD = a.password

    if a.serve:
        if USERNAME and PASSWORD:
            try:
                get_session()
            except Exception as e:
                print("Login lỗi:", e, file=sys.stderr)
        return serve(a.serve)

    if not (USERNAME and PASSWORD):
        p.error("Thiếu --user / --pass (hoặc biến môi trường SUNWIN_USER / SUNWIN_PASS)")

    s = SunwinSession(USERNAME, PASSWORD).login()
    print(f"Login OK: {s.info.get('username') if s.info else ''} | hết hạn {s.expire_at}", file=sys.stderr)

    if a.table:
        out = get_history(s, a.table, limit=a.limit)
    else:
        out = get_all_history(s, limit=a.limit)
    text = json.dumps(out, ensure_ascii=False, indent=1)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"Đã ghi {a.out}", file=sys.stderr)
    else:
        print(text)


if __name__ == "__main__":
    main()
