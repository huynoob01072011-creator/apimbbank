#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SunWin API - tách lịch sử game thường khỏi các luồng livestream.
Không giả mạo dữ liệu khi chưa có endpoint lịch sử game thường đã xác minh.

Cách dùng:
  1) CLI:    python main.py --all
             python main.py --table 305 --limit 50
             python main.py --all --out history.json
  2) Server: python main.py --serve 8080
     GET  /health
     GET  /tables
     GET  /api/taixiu/sunwin   (game thường; chỉ hoạt động khi tích hợp endpoint chính thức)
     GET  /api/sicbo/sunwin    (SicBo Tài Phú; chỉ hoạt động khi tích hợp endpoint chính thức)
     GET  /history?table=305&limit=100
     GET  /all?limit=100
     (thêm ?limit=15 hoặc &refresh=1 để đổi số phiên / bỏ qua cache)

Phụ thuộc: pip install websockets
"""

import argparse
import asyncio
import concurrent.futures
import gzip
import hashlib
import inspect
import json
import os
import random
import ssl
import sys
import threading
import time
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse

try:
    import websockets
except ImportError:  # pragma: no cover
    websockets = None

try:
    import certifi
except ImportError:  # pragma: no cover
    certifi = None


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = float(raw.strip())
        return val if val > 0 else default
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Cấu hình (có thể override bằng biến môi trường)
# ---------------------------------------------------------------------------
USERNAME = os.environ.get("SUNWIN_USER", "HuyDaiXuSunWin").strip()
PASSWORD = os.environ.get("SUNWIN_PASS", "Nguyenvangiahuy123")

BRAND = os.environ.get("SUNWIN_BRAND", "sun.win")
PLATFORM_ID = _env_int("SUNWIN_PLATFORM_ID", 2)
HSK = os.environ.get("SUNWIN_HSK", "domaytimduocday")
LOGIN_URL = os.environ.get("SUNWIN_LOGIN_URL", "https://api.azhkthg1.net/id")
WS_ORIGIN = os.environ.get("SUNWIN_WS_ORIGIN", "https://web.sun.fun")
DEFAULT_TIMEOUT = _env_float("SUNWIN_TIMEOUT", 12.0)
TAIXIU_TABLE_ID = _env_int("SUNWIN_TAIXIU_GAME_ID", 100)
SICBO_TABLE_ID = _env_int("SUNWIN_SICBO_GAME_ID", 407)
DEFAULT_API_LIMIT = max(1, _env_int("SUNWIN_API_LIMIT", 15))

# Các game thường nhận diện từ swebv363.json.
# Đây là gameID, KHÔNG phải roomID/tableID của WebSocket livestream.
REGULAR_GAMES = {
    100: {"name": "Tài Xỉu thường", "key": "taixiu", "history_ready": False},
    407: {"name": "SicBo Tài Phú (cần xác minh gameID)", "key": "sicbo", "history_ready": False},
}

# Các bàn có lịch sử phiên qua WebSocket livestream. Không dùng các ID này
# làm nguồn dữ liệu cho Tài Xỉu thường hoặc SicBo Tài Phú.
TABLES = {
    305: {
        "name": "Tài Xỉu Livestream",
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
        "name": "SicBo 88 Livestream",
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


class AuthError(RuntimeError):
    """Token hết hạn hoặc bị server WebSocket từ chối đăng nhập."""


# ---------------------------------------------------------------------------
# Tiện ích chung
# ---------------------------------------------------------------------------
def _configure_stdio():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def random_device_id() -> str:
    return "".join(random.choice("0123456789abcdef") for _ in range(16))


def _normalize_expire_ms(raw) -> int:
    """Chuẩn hóa expireIn về epoch milliseconds (hỗ trợ ms, s, hoặc thời lượng)."""
    if raw is None or raw == "":
        return 0
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return 0
    if val <= 0:
        return 0
    if val < 1_000_000_000:
        # Thời lượng tương đối (giây)
        return int(time.time() * 1000 + val * 1000)
    if val < 10_000_000_000:
        # Unix timestamp (giây)
        return int(val * 1000)
    return int(val)


def _format_time(st):
    if st is None or st == "":
        return None
    try:
        val = float(st)
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    if val >= 1e11:
        val /= 1000.0
    try:
        return datetime.fromtimestamp(val, tz=VN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return None


def _decode_body(raw_bytes: bytes, content_encoding: str = "") -> str:
    if content_encoding and "gzip" in content_encoding.lower():
        try:
            raw_bytes = gzip.decompress(raw_bytes)
        except OSError:
            pass
    return raw_bytes.decode("utf-8", errors="replace")


def _build_ssl_context(use_certifi: bool = False):
    if use_certifi and certifi is not None:
        return ssl.create_default_context(cafile=certifi.where())
    return ssl.create_default_context()


def _urlopen_with_ssl_fallback(req, timeout: float):
    try:
        return urlrequest.urlopen(req, timeout=timeout, context=_build_ssl_context(False))
    except URLError as e:
        if (
            certifi is not None
            and isinstance(e.reason, ssl.SSLCertVerificationError)
            and urlparse(req.full_url).scheme == "https"
        ):
            return urlrequest.urlopen(req, timeout=timeout, context=_build_ssl_context(True))
        raise


def _require_websockets():
    if websockets is None:
        raise RuntimeError("Thiếu thư viện websockets. Chạy: pip install websockets")


def _ws_connect_kwargs(url: str, timeout: float, use_certifi: bool = False) -> dict:
    """Tương thích cả websockets < 14 (extra_headers) lẫn >= 14 (additional_headers)."""
    headers = {
        "Origin": WS_ORIGIN,
        "User-Agent": "Mozilla/5.0",
    }
    kwargs = {}
    params = {}
    try:
        params = inspect.signature(websockets.connect).parameters
    except (TypeError, ValueError):
        params = {}

    if "additional_headers" in params:
        kwargs["additional_headers"] = headers
    elif "extra_headers" in params:
        kwargs["extra_headers"] = headers
    else:
        ver_str = str(getattr(websockets, "__version__", "")).split(".", 1)[0]
        try:
            major = int(ver_str)
        except ValueError:
            major = 14
        kwargs["additional_headers" if major >= 14 else "extra_headers"] = headers

    if not params or "open_timeout" in params:
        kwargs["open_timeout"] = timeout
    if not params or "close_timeout" in params:
        kwargs["close_timeout"] = min(5.0, timeout)
    if urlparse(url).scheme == "wss" and (not params or "ssl" in params):
        kwargs["ssl"] = _build_ssl_context(use_certifi)
    return kwargs


def _is_ws_auth_status_error(exc: Exception) -> bool:
    code = getattr(exc, "status_code", None)
    if code is None:
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
    return code in (401, 403)


def _run_async(coro):
    """Chạy coroutine an toàn dù đang ở trong hay ngoài event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


# ---------------------------------------------------------------------------
# Đăng nhập
# ---------------------------------------------------------------------------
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
        self._lock = threading.Lock()

    def _login_unlocked(self, timeout: float = 20.0):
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
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Mozilla/5.0",
            },
            method="POST",
        )
        try:
            with _urlopen_with_ssl_fallback(req, timeout=timeout) as r:
                raw = _decode_body(r.read(), r.headers.get("Content-Encoding", ""))
        except HTTPError as e:
            err_body = ""
            try:
                err_body = _decode_body(e.read(), e.headers.get("Content-Encoding", "") if e.headers else "")
            except Exception:
                pass
            raise RuntimeError(f"Login HTTP {e.code}: {err_body[:300] or e.reason}") from e
        except URLError as e:
            raise RuntimeError(f"Login lỗi kết nối: {e.reason}") from e

        try:
            res = json.loads(raw)
        except json.JSONDecodeError as e:
            raise RuntimeError(f"Login trả về dữ liệu không phải JSON: {raw[:200]}") from e

        if not isinstance(res, dict) or res.get("status") != 0:
            raise RuntimeError(f"Login thất bại: {res}")

        d = res.get("data")
        if not isinstance(d, dict) or not d.get("wsToken"):
            raise RuntimeError(f"Login thiếu wsToken trong phản hồi: {res}")

        self.access_token = d.get("accessToken")
        self.refresh_token = d.get("refreshToken")
        self.ws_token = str(d.get("wsToken"))
        self.signature = d.get("signature")
        self.info = d.get("info")
        self.expire_at = _normalize_expire_ms(d.get("expireIn"))
        return self

    def login(self, timeout: float = 20.0):
        with self._lock:
            return self._login_unlocked(timeout=timeout)

    def ensure(self, timeout: float = 20.0):
        with self._lock:
            if not self.ws_token or (
                self.expire_at and time.time() * 1000 > self.expire_at - 60_000
            ):
                self._login_unlocked(timeout=timeout)
            return self

    def force_relogin(self, stale_token: str = None, timeout: float = 20.0):
        """Chỉ đăng nhập lại nếu chưa có thread khác làm mới token."""
        with self._lock:
            if stale_token is not None and self.ws_token and self.ws_token != stale_token:
                return self
            return self._login_unlocked(timeout=timeout)

    def info_json(self) -> str:
        if isinstance(self.info, str):
            return self.info
        if self.info is None:
            return "{}"
        return json.dumps(self.info, separators=(",", ":"), ensure_ascii=False)

    def info_dict(self) -> dict:
        if isinstance(self.info, dict):
            return self.info
        if isinstance(self.info, str):
            try:
                parsed = json.loads(self.info)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
        return {}

    def get_username(self) -> str:
        return str(self.info_dict().get("username") or self.username or "")

    def snapshot(self) -> dict:
        """Lấy bản chụp thread-safe thông tin phiên để kết nối WebSocket."""
        with self._lock:
            return {
                "username": self.username,
                "password": self.password,
                "ws_token": self.ws_token,
                "signature": self.signature,
                "info_json": self.info_json(),
            }


# ---------------------------------------------------------------------------
# Lấy lịch sử phiên qua WebSocket
# ---------------------------------------------------------------------------
def _parse_result(table_type: str, raw):
    """Trả về dict mô tả kết quả từ resultRaw."""
    if raw is None:
        return None
    if table_type == "dice":
        if isinstance(raw, (list, tuple)):
            try:
                dice = [int(c) for c in raw]
            except (TypeError, ValueError):
                dice = []
        else:
            dice = [int(c) for c in str(raw) if c.isdigit()]
        if len(dice) == 3:
            s = sum(dice)
            return {
                "dice": dice,
                "sum": s,
                "result": "TÀI" if s >= 11 else "XỈU",
            }
        return {"raw": str(raw)}
    raw_str = str(raw)
    if table_type == "xocdia":
        return {
            "raw": raw_str,
            "chan": raw_str.count("1") if (raw_str and set(raw_str) <= set("01")) else None,
        }
    return {"raw": raw_str}


def _sort_sessions(sessions: list) -> list:
    if len(sessions) <= 1:
        return sessions
    try:
        return sorted(sessions, key=lambda it: int(it["sessionId"]))
    except (KeyError, TypeError, ValueError):
        return sessions


def _decode_ws_message(msg):
    if isinstance(msg, bytes):
        msg = msg.decode("utf-8", errors="replace")
    if not isinstance(msg, str):
        return None
    try:
        return json.loads(msg)
    except json.JSONDecodeError:
        return None


def _slice_result(res: dict, limit: int = None) -> dict:
    """Trả về bản sao shallow với sessions đã cắt theo limit."""
    out = dict(res)
    sessions = out.get("sessions")
    if isinstance(sessions, list):
        if limit is not None and limit > 0:
            sessions = sessions[-limit:]
        out["sessions"] = sessions
        out["count"] = len(sessions)
    return out


async def _ws_fetch(cred: dict, table_id: int, timeout: float = DEFAULT_TIMEOUT):
    cfg = TABLES[table_id]
    _require_websockets()

    ws_token = cred.get("ws_token")
    if not ws_token:
        raise AuthError("Thiếu ws_token để kết nối WebSocket")

    url = f"{cfg['ws']}?token={quote(str(ws_token), safe='')}"
    login_msg = [
        1,
        "Livestream",
        cred["username"],
        cred["password"],
        {
            "info": cred["info_json"],
            "signature": cred["signature"],
            "pid": 4,
            "subi": True,
        },
    ]
    sub_msg = [6, "Livestream", cfg["plugin"], {"cmd": 1950}]

    deadline = time.monotonic() + timeout
    conn_closed_cls = getattr(getattr(websockets, "exceptions", None), "ConnectionClosed", ())

    async def _run(use_certifi: bool = False):
        kwargs = _ws_connect_kwargs(url, max(0.5, deadline - time.monotonic()), use_certifi=use_certifi)
        best = None
        async with websockets.connect(url, **kwargs) as ws:
            await ws.send(json.dumps(login_msg, ensure_ascii=False))
            # Chờ phản hồi LOGIN ([1, ...]) trong giới hạn thời gian chung
            while time.monotonic() < deadline:
                remain = max(0.1, deadline - time.monotonic())
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=remain)
                except asyncio.TimeoutError:
                    break
                j = _decode_ws_message(msg)
                if isinstance(j, list) and j and j[0] == 1:
                    if len(j) > 1 and j[1] is False:
                        raise AuthError(f"Bàn {table_id} từ chối đăng nhập WS: {j}")
                    break

            await ws.send(json.dumps(sub_msg, ensure_ascii=False))
            while time.monotonic() < deadline:
                remain = max(0.1, deadline - time.monotonic())
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=remain)
                except asyncio.TimeoutError:
                    break
                except conn_closed_cls:
                    if best is not None:
                        return best
                    raise
                j = _decode_ws_message(msg)
                if not isinstance(j, list) or not j:
                    continue
                if j[0] == 1 and len(j) > 1 and j[1] is False:
                    raise AuthError(f"Bàn {table_id} từ chối phiên WS: {j}")
                if not (len(j) > 1 and j[0] == 5 and isinstance(j[1], dict)):
                    continue
                body = j[1]
                if "htr" not in body and "sessionId" not in body:
                    continue
                htr = body.get("htr")
                if not isinstance(htr, list):
                    htr = []
                sessions = []
                for it in htr:
                    if not isinstance(it, dict):
                        continue
                    raw = it.get("resultRaw")
                    st = it.get("st")
                    sessions.append(
                        {
                            "sessionId": it.get("sessionId"),
                            "resultRaw": raw,
                            "time": st,
                            "timeStr": _format_time(st),
                            "parsed": _parse_result(cfg["type"], raw),
                        }
                    )
                sessions = _sort_sessions(sessions)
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
            if best is not None:
                return best
        raise TimeoutError(f"Bàn {table_id} không trả về dữ liệu lịch sử")

    try:
        return await _run(use_certifi=False)
    except ssl.SSLCertVerificationError:
        if certifi is not None and urlparse(url).scheme == "wss":
            return await _run(use_certifi=True)
        raise
    except AuthError:
        raise
    except Exception as e:
        if _is_ws_auth_status_error(e):
            raise AuthError(f"Bàn {table_id} xác thực WS thất bại: {e}") from e
        raise


def _error_entry(tid: int, err: Exception) -> dict:
    cfg = TABLES[tid]
    return {
        "tableId": tid,
        "name": cfg["name"],
        "plugin": cfg["plugin"],
        "count": 0,
        "error": str(err),
        "sessions": [],
    }


def get_history(
    session: SunwinSession,
    table_id: int,
    limit: int = None,
    timeout: float = DEFAULT_TIMEOUT,
):
    if table_id not in TABLES:
        raise KeyError(f"Không hỗ trợ bàn {table_id}. Các bàn: {sorted(TABLES)}")
    _require_websockets()
    session.ensure()
    cred = session.snapshot()
    try:
        res = _run_async(_ws_fetch(cred, table_id, timeout=timeout))
    except AuthError:
        session.force_relogin(stale_token=cred["ws_token"])
        cred = session.snapshot()
        res = _run_async(_ws_fetch(cred, table_id, timeout=timeout))
    return _slice_result(res, limit)


async def _ws_fetch_all(cred: dict, table_ids, timeout: float = DEFAULT_TIMEOUT):
    tasks = {
        tid: asyncio.create_task(_ws_fetch(cred, tid, timeout=timeout))
        for tid in table_ids
    }
    out = {}
    auth_failed = []
    for tid, t in tasks.items():
        try:
            out[tid] = await t
        except AuthError as e:
            auth_failed.append(tid)
            out[tid] = _error_entry(tid, e)
        except Exception as e:
            out[tid] = _error_entry(tid, e)
    return out, auth_failed


def get_all_history(
    session: SunwinSession,
    table_ids=None,
    limit: int = None,
    timeout: float = DEFAULT_TIMEOUT,
):
    table_ids = list(TABLES.keys() if table_ids is None else table_ids)
    for tid in table_ids:
        if tid not in TABLES:
            raise KeyError(f"Không hỗ trợ bàn {tid}. Các bàn: {sorted(TABLES)}")
    _require_websockets()
    session.ensure()
    cred = session.snapshot()
    raw, auth_failed = _run_async(_ws_fetch_all(cred, table_ids, timeout=timeout))
    if auth_failed:
        try:
            session.force_relogin(stale_token=cred["ws_token"])
            cred = session.snapshot()
            retried, _ = _run_async(_ws_fetch_all(cred, auth_failed, timeout=timeout))
            raw.update(retried)
        except Exception:
            pass
    return {str(tid): _slice_result(raw[tid], limit) for tid in table_ids}


# ---------------------------------------------------------------------------
# HTTP API server
# ---------------------------------------------------------------------------
SESSION = None
SESSION_LOCK = threading.Lock()
CACHE = {}
CACHE_LOCKS = {}
CACHE_META_LOCK = threading.Lock()
CACHE_TTL = _env_float("SUNWIN_CACHE_TTL", 10.0)  # giây
CACHE_MAX_SIZE = 128
SERVER_TIMEOUT = DEFAULT_TIMEOUT


def get_session() -> SunwinSession:
    global SESSION
    with SESSION_LOCK:
        if SESSION is None:
            if not (USERNAME and PASSWORD):
                raise RuntimeError("Thiếu tài khoản SUNWIN_USER / SUNWIN_PASS")
            SESSION = SunwinSession(USERNAME, PASSWORD).login()
        elif SESSION.username != USERNAME or SESSION.password != PASSWORD:
            SESSION = SunwinSession(USERNAME, PASSWORD).login()
        else:
            SESSION.ensure()
        return SESSION


def cached(key, fn, force_refresh: bool = False, is_cacheable=None):
    req_ts = time.monotonic()
    with CACHE_META_LOCK:
        if not force_refresh:
            hit = CACHE.get(key)
            if hit and req_ts - hit[0] < CACHE_TTL:
                return hit[1]
        key_lock = CACHE_LOCKS.setdefault(key, threading.Lock())

    with key_lock:
        now = time.monotonic()
        with CACHE_META_LOCK:
            hit = CACHE.get(key)
            if hit and (
                (not force_refresh and now - hit[0] < CACHE_TTL)
                or (force_refresh and hit[0] >= req_ts)
            ):
                return hit[1]
        val = fn()
        if is_cacheable is None or is_cacheable(val):
            with CACHE_META_LOCK:
                if len(CACHE) >= CACHE_MAX_SIZE:
                    expired = [k for k, (ts, _) in CACHE.items() if now - ts >= CACHE_TTL]
                    for k in expired:
                        CACHE.pop(k, None)
                    while len(CACHE) >= CACHE_MAX_SIZE:
                        CACHE.pop(next(iter(CACHE)), None)
                CACHE[key] = (time.monotonic(), val)
        return val


def _parse_int_param(q: dict, name: str, default: int, min_value: int = None) -> int:
    raw_list = q.get(name)
    if not raw_list:
        return default
    try:
        val = int(raw_list[0])
    except (TypeError, ValueError):
        raise ValueError(f"Tham số '{name}' phải là số nguyên hợp lệ")
    if min_value is not None and val < min_value:
        raise ValueError(f"Tham số '{name}' phải >= {min_value}")
    return val


def _parse_bool_param(q: dict, name: str) -> bool:
    raw_list = q.get(name)
    if not raw_list:
        return False
    return raw_list[0].strip().lower() in ("1", "true", "yes")


def _format_simple_sessions(res: dict, limit: int = DEFAULT_API_LIMIT) -> list:
    """Chuyển dữ liệu lịch sử sang mảng JSON rút gọn, mới nhất đứng đầu."""
    sessions = res.get("sessions") if isinstance(res, dict) else []
    if not isinstance(sessions, list):
        return []
    recent = list(reversed(sessions[-limit:])) if limit > 0 else list(reversed(sessions))
    out = []
    for it in recent:
        if not isinstance(it, dict):
            continue
        phien = it.get("sessionId")
        try:
            phien = int(phien)
        except (TypeError, ValueError):
            pass
        parsed = it.get("parsed") if isinstance(it.get("parsed"), dict) else {}
        dice = parsed.get("dice")
        if isinstance(dice, list) and len(dice) == 3:
            total = parsed.get("sum")
            if total is None:
                total = sum(dice)
            ket_qua = "Tài" if total >= 11 else "Xỉu"
            xuc_xac = f"{dice[0]} + {dice[1]} + {dice[2]} = {total}"
        else:
            raw_res = parsed.get("result") or ""
            if raw_res == "TÀI":
                ket_qua = "Tài"
            elif raw_res == "XỈU":
                ket_qua = "Xỉu"
            else:
                ket_qua = str(raw_res)
            xuc_xac = str(it.get("resultRaw") if it.get("resultRaw") is not None else "")
        out.append(
            {
                "ket_qua": ket_qua,
                "phien": phien,
                "xuc_xac": xuc_xac,
            }
        )
    return out


class ReusableHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    def _send_cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _json(self, obj, code: int = 200):
        # ensure_ascii=False giữ nguyên tiếng Việt "Tài", "Xỉu" thay vì \u00e0 / \u1ec9
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._send_cors_headers()
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt, *args):  # yên lặng
        pass

    def do_OPTIONS(self):
        try:
            self.send_response(204)
            self._send_cors_headers()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self):
        path = urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            ok_paths = (
                "/", "/health", "/tables", "/history", "/all",
                "/api/taixiu/sunwin", "/api/sicbo/sunwin",
                "/api/taixiu/history", "/api/sicbo/history",
            )
            code = 200 if path in ok_paths else 404
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self._send_cors_headers()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        q = parse_qs(u.query)
        try:
            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if path == "/health":
                return self._json(
                    {
                        "status": "ok",
                        "livestreamTables": len(TABLES),
                        "regularGames": REGULAR_GAMES,
                        "websocketsInstalled": websockets is not None,
                        "hasCredentials": bool(USERNAME and PASSWORD),
                        "hasSession": SESSION is not None,
                    }
                )
            if path in ("/tables", "/"):
                return self._json(
                    {
                        "regularGames": [
                            {"gameId": k, **v, "status": "endpoint_chua_xac_minh"}
                            for k, v in REGULAR_GAMES.items()
                        ],
                        "livestreamTables": [
                            {"tableId": k, "name": v["name"], "plugin": v["plugin"]}
                            for k, v in TABLES.items()
                        ],
                    }
                )
            if path in (
                "/api/taixiu/sunwin", "/api/sicbo/sunwin",
                "/api/taixiu/history", "/api/sicbo/history",
            ):
                game_key = "taixiu" if "taixiu" in path else "sicbo"
                game_id = TAIXIU_TABLE_ID if game_key == "taixiu" else SICBO_TABLE_ID
                game = REGULAR_GAMES.get(game_id, REGULAR_GAMES[100 if game_key == "taixiu" else 407])
                # Fail closed: IDs 100/407 in the public config are game IDs,
                # while TABLES contains only livestream websocket channels.
                # Do not silently return 305/311 history as a substitute.
                return self._json({
                    "status": "error",
                    "code": "REGULAR_GAME_HISTORY_NOT_INTEGRATED",
                    "game": game_key,
                    "game_id": game_id,
                    "game_name": game["name"],
                    "message": (
                        "Source hiện tại chỉ có WebSocket lịch sử livestream (305/311), "
                        "chưa có request/endpoint lịch sử của game thường đã xác minh. "
                        "API từ chối trả dữ liệu để tránh sai mã phiên."
                    ),
                    "required": [
                        "Request lịch sử thực tế khi mở đúng game",
                        "Tên plugin/cmd hoặc endpoint lịch sử",
                        "Mẫu response có sessionId và kết quả xúc xắc",
                    ],
                }, 501)
            if path == "/history":
                tid = _parse_int_param(q, "table", 305)
                if tid not in TABLES:
                    return self._json(
                        {"error": f"Không hỗ trợ bàn {tid}", "tables": sorted(TABLES)},
                        404,
                    )
                limit = _parse_int_param(q, "limit", 200, min_value=1)
                refresh = _parse_bool_param(q, "refresh")
                full = cached(
                    ("h", tid),
                    lambda: get_history(get_session(), tid, timeout=SERVER_TIMEOUT),
                    force_refresh=refresh,
                    is_cacheable=lambda v: "error" not in v,
                )
                return self._json(_slice_result(full, limit))
            if path == "/all":
                limit = _parse_int_param(q, "limit", 200, min_value=1)
                refresh = _parse_bool_param(q, "refresh")
                full = cached(
                    ("all",),
                    lambda: get_all_history(get_session(), timeout=SERVER_TIMEOUT),
                    force_refresh=refresh,
                    is_cacheable=lambda v: bool(v) and any("error" not in it for it in v.values()),
                )
                sliced = {k: _slice_result(v, limit) for k, v in full.items()}
                return self._json(sliced)
            return self._json(
                {
                    "error": "not found",
                    "paths": [
                        "/health",
                        "/tables",
                        "/api/taixiu/sunwin",
                        "/api/sicbo/sunwin",
                        "/api/taixiu/history",
                        "/api/sicbo/history",
                        "/history?table=305&limit=100 (livestream only)",
                        "/all?limit=100",
                    ],
                },
                404,
            )
        except ValueError as e:
            return self._json({"error": str(e)}, 400)
        except KeyError as e:
            return self._json({"error": str(e)}, 404)
        except Exception as e:
            return self._json({"error": str(e)}, 500)


def _prelogin_bg():
    try:
        s = get_session()
        exp_str = _format_time(s.expire_at)
        suffix = f" ({exp_str})" if exp_str else ""
        print(
            f"Login OK: {s.get_username()} | hết hạn {s.expire_at}{suffix}",
            file=sys.stderr,
            flush=True,
        )
    except Exception as e:
        print(f"Login lỗi: {e}", file=sys.stderr, flush=True)


def serve(port: int = 8080, host: str = "0.0.0.0", prelogin: bool = False):
    httpd = ReusableHTTPServer((host, port), Handler)
    print(
        f"API server: http://{host}:{port}  (/health, /tables, /api/taixiu/history, /api/sicbo/history, /history, /all)",
        flush=True,
    )
    if prelogin and websockets is not None and USERNAME and PASSWORD:
        threading.Thread(target=_prelogin_bg, daemon=True).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã dừng server.", file=sys.stderr, flush=True)
    finally:
        httpd.server_close()


def main():
    global USERNAME, PASSWORD, SERVER_TIMEOUT
    _configure_stdio()

    env_port_set = bool((os.environ.get("PORT") or "").strip())
    is_render = bool((os.environ.get("RENDER") or "").strip())
    default_port = _env_int("PORT", 10000 if is_render else 8080)
    p = argparse.ArgumentParser(description="Sunwin session history API")
    p.add_argument("--user", default=USERNAME, help="tài khoản")
    p.add_argument("--pass", dest="password", default=PASSWORD, help="mật khẩu")
    p.add_argument("--all", action="store_true", help="lấy lịch sử tất cả các bàn (in JSON)")
    p.add_argument("--table", type=int, help="lấy 1 bàn theo tableId")
    p.add_argument("--limit", type=int, default=200, help="số phiên trả về (phải > 0)")
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="timeout mỗi bàn (giây)")
    p.add_argument("--host", default="0.0.0.0", help="host bind cho --serve")
    p.add_argument(
        "--serve",
        type=int,
        nargs="?",
        const=default_port,
        help=f"chạy HTTP API server (mặc định {default_port} hoặc biến môi trường PORT)",
    )
    p.add_argument("--out", default="", help="ghi kết quả JSON ra file")
    a = p.parse_args()

    if a.limit <= 0:
        p.error("--limit phải lớn hơn 0")
    if a.timeout <= 0:
        p.error("--timeout phải lớn hơn 0")

    USERNAME = a.user
    PASSWORD = a.password
    SERVER_TIMEOUT = a.timeout

    # Tự động chạy HTTP server trên Render / môi trường có biến PORT nếu không truyền cờ CLI
    auto_serve = (
        a.serve is None
        and not a.all
        and a.table is None
        and not a.out
        and (env_port_set or is_render)
    )
    if a.serve is not None or auto_serve:
        port = a.serve if a.serve is not None else default_port
        if not (0 < port <= 65535):
            p.error("--serve port phải nằm trong khoảng 1..65535")
        if websockets is None:
            print(
                "Cảnh báo: thiếu thư viện websockets. Chạy: pip install websockets",
                file=sys.stderr,
                flush=True,
            )
        return serve(port, host=a.host, prelogin=True)

    if not (USERNAME and PASSWORD):
        p.error("Thiếu --user / --pass (hoặc biến môi trường SUNWIN_USER / SUNWIN_PASS)")

    try:
        _require_websockets()
        s = SunwinSession(USERNAME, PASSWORD).login()
        exp_str = _format_time(s.expire_at)
        suffix = f" ({exp_str})" if exp_str else ""
        print(
            f"Login OK: {s.get_username()} | hết hạn {s.expire_at}{suffix}",
            file=sys.stderr,
            flush=True,
        )

        if a.table is not None:
            out = get_history(s, a.table, limit=a.limit, timeout=a.timeout)
        else:
            out = get_all_history(s, limit=a.limit, timeout=a.timeout)

        text = json.dumps(out, ensure_ascii=False, indent=1)
        if a.out:
            parent = os.path.dirname(a.out)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(a.out, "w", encoding="utf-8") as f:
                f.write(text)
            print(f"Đã ghi {a.out}", file=sys.stderr, flush=True)
        else:
            print(text, flush=True)
    except KeyboardInterrupt:
        print("\nĐã hủy.", file=sys.stderr, flush=True)
        sys.exit(130)
    except Exception as e:
        print(f"Lỗi: {e}", file=sys.stderr, flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()