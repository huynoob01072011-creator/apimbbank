#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Techcombank LSGD API — bản gộp ALL-IN-ONE (chỉ 1 file main.py).

Gồm tất cả trong 1 file:
  1) Client Techcombank: login OIDC (xác nhận trên app), refresh token,
     lấy danh sách tài khoản, lấy lịch sử giao dịch (LSGD).
  2) Kho tài khoản: thêm / sửa / xoá / liệt kê nhiều tài khoản trong accounts.json
     (mỗi acc lưu label, username, password, access_token, refresh_token).
  3) HTTP API + giao diện web (mở mặc định khi chạy `python main.py`):
       GET  /                                    -> giao diện web (thêm acc, xem LSGD)
       GET  /api/lsgd?token=<token>&account=&from=&to=&size=
       GET  /api/lsgd/<token>                    -> trả JSON LSGD
       GET  /lsgd?token=<token>                  -> giống trên (đường ngắn)
       GET  /api/lsgd/<token>?...                -> token nằm sau link
       GET  /api/accounts                        -> danh sách acc đã lưu
       POST /api/accounts                        -> thêm / cập nhật acc
       DELETE /api/accounts/<id|label|username>  -> xoá acc
       POST /api/login                           -> đăng nhập (chờ xác nhận trên app)
       POST /api/login/start + GET /api/login/status/<loginId>
       GET  /api/bank-accounts?token=...         -> danh sách tài khoản ngân hàng
  4) CLI: add / list / remove / login / lsgd / serve

Chạy:
    pip install requests
    python main.py                 # web + API, cổng 8000 (hoặc $PORT)
    python main.py add --label tk --user USER --password PASS
    python main.py add --label tk1 --token <access_token>
    python main.py list
    python main.py remove tk1
    python main.py lsgd --token <access_token>
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import string
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36"
)

IDENTITY_BASE = "https://identity-tcb.techcombank.com.vn"
API_BASE = "https://onlinebanking.techcombank.com.vn"
REALM = "/auth/realms/backbase"
AUTH_URL = IDENTITY_BASE + REALM + "/protocol/openid-connect/auth"
TOKEN_URL = IDENTITY_BASE + REALM + "/protocol/openid-connect/token"
CLIENT_ID = "tcb-web-client"
REDIRECT_URI = API_BASE + "/redirect"

VN_TZ = timezone(timedelta(hours=7))


class TechcombankError(Exception):
    """Lỗi chung."""


class AuthError(TechcombankError):
    """Lỗi đăng nhập / token."""


class ApiError(TechcombankError):
    """API trả về không như mong đợi."""


# ==========================================================================
# HTML helpers (form login Keycloak)
# ==========================================================================

_FORM_TAG_RE = re.compile(r"<form\b[^>]*>", re.I | re.S)
_ACTION_RE = re.compile(r'action\s*=\s*"([^"]*)"', re.I)
_ID_RE = re.compile(r'id\s*=\s*"([^"]*)"', re.I)

_ERROR_RE = [
    re.compile(r'id="input-error"[^>]*>(.*?)</', re.I | re.S),
    re.compile(r'class="[^"]*alert-error[^"]*"[^>]*>(.*?)</', re.I | re.S),
    re.compile(r'class="[^"]*kc-feedback-text[^"]*"[^>]*>(.*?)</', re.I | re.S),
]


def find_form_action(html: str, form_id: str | None = None) -> str | None:
    """Trả về action URL của form (lọc theo id nếu có)."""
    for tag in _FORM_TAG_RE.findall(html or ""):
        m = _ACTION_RE.search(tag)
        if not m:
            continue
        if form_id:
            idm = _ID_RE.search(tag)
            if not idm or idm.group(1) != form_id:
                continue
        return unescape(m.group(1))
    return None


def _extract_error(html: str) -> str | None:
    clean = re.sub(
        r"<(\w+)[^>]*style=\"[^\"]*display:\s*none[^\"]*\"[^>]*>.*?</\1>",
        " ",
        html or "",
        flags=re.I | re.S,
    )
    for rx in _ERROR_RE:
        m = rx.search(clean)
        if m:
            txt = re.sub(r"<[^>]+>", " ", m.group(1))
            txt = unescape(txt).strip()
            if txt:
                return txt
    return None


def _screen_name(html: str) -> str | None:
    m = re.search(r"screen_name:\s*'([^']+)'", html or "")
    return m.group(1) if m else None


# ==========================================================================
# Mapping giao dịch
# ==========================================================================

def parse_dt(value) -> datetime | None:
    """Parse ISO date / datetime / epoch -> datetime múi giờ VN."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        ts = value / 1000.0 if value > 1e11 else float(value)
        try:
            return datetime.fromtimestamp(ts, VN_TZ)
        except (OverflowError, OSError, ValueError):
            return None
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            return datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=VN_TZ)
        except ValueError:
            return None
    dt = None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%d/%m/%Y %H:%M:%S", "%d/%m/%Y", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                dt = None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=VN_TZ)
    return dt.astimezone(VN_TZ)


def tx_datetime(tx: dict) -> datetime | None:
    booking = tx.get("bookingDate")
    if booking and ("T" in str(booking) or ":" in str(booking)):
        dt = parse_dt(booking)
        if dt:
            return dt
    for key in ("creationTime", "bookingDate", "valueDate", "transactionDate"):
        v = tx.get(key)
        if v:
            dt = parse_dt(v)
            if dt:
                return dt
    return None


def format_amount(raw) -> str:
    if raw is None:
        return "0"
    try:
        v = Decimal(str(raw).replace(",", ""))
    except Exception:
        return str(raw)
    if v == v.to_integral_value():
        return str(int(v))
    return format(v.normalize(), "f")


def map_transaction(tx: dict) -> dict:
    """Đổi 1 giao dịch Techcombank sang format yêu cầu."""
    amount_raw = None
    cur = tx.get("transactionAmountCurrency")
    if isinstance(cur, dict):
        amount_raw = cur.get("amount")
    if amount_raw is None:
        amount_raw = tx.get("amount", "0")

    indicator = str(tx.get("creditDebitIndicator") or "").upper()
    if indicator == "CRDT":
        tx_type = "IN"
    elif indicator == "DBIT":
        tx_type = "OUT"
    else:
        try:
            tx_type = "IN" if Decimal(str(amount_raw)) >= 0 else "OUT"
        except Exception:
            tx_type = "OUT"

    dt = tx_datetime(tx)
    return {
        "transactionID": str(tx.get("reference") or tx.get("id") or ""),
        "amount": format_amount(amount_raw),
        "description": tx.get("description") or "",
        "transactionDate": dt.strftime("%d/%m/%Y %H:%M:%S") if dt else "",
        "type": tx_type,
    }


# ==========================================================================
# Client Techcombank
# ==========================================================================

class TechcombankClient:
    def __init__(self, timeout: float = 30.0, user_agent: str = UA):
        self.timeout = timeout
        self.ua = user_agent

    # ---- low-level --------------------------------------------------------

    def _new_session(self) -> requests.Session:
        s = requests.Session()
        s.headers.update(
            {
                "User-Agent": self.ua,
                "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8,en;q=0.7",
            }
        )
        return s

    @staticmethod
    def _pkce() -> tuple[str, str]:
        alphabet = string.ascii_letters + string.digits
        verifier = "".join(secrets.choice(alphabet) for _ in range(60))
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        return verifier, challenge

    @staticmethod
    def _extract_code(url: str | None) -> str | None:
        if not url:
            return None
        p = urlparse(url)
        qs = parse_qs(p.query)
        if "code" in qs:
            return qs["code"][0]
        if p.fragment:
            frag = parse_qs(p.fragment)
            if "code" in frag:
                return frag["code"][0]
        return None

    def _token_headers(self) -> dict:
        return {
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": self.ua,
            "Accept": "application/json, text/plain, */*",
            "Origin": API_BASE,
            "Referer": API_BASE + "/",
            "sec-ch-ua": '"Not(A:Brand";v="99", "Google Chrome";v="133", "Chromium";v="133"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-site": "same-site",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
        }

    # ---- login flow -------------------------------------------------------

    def login(
        self,
        username: str,
        password: str,
        poll_timeout: float = 180.0,
        poll_interval: float = 2.0,
    ) -> dict:
        """Login OIDC đầy đủ (chờ bấm xác nhận trên app Techcombank)."""
        if not username or not password:
            raise AuthError("Thiếu tài khoản hoặc mật khẩu")

        s = self._new_session()
        verifier, challenge = self._pkce()
        state = secrets.token_urlsafe(32)

        r = s.get(
            AUTH_URL,
            params={
                "response_type": "code",
                "client_id": CLIENT_ID,
                "state": state,
                "redirect_uri": REDIRECT_URI,
                "scope": "openid",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "nonce": state,
                "ui_locales": "en-US",
            },
            timeout=self.timeout,
        )
        if r.status_code != 200:
            raise AuthError(f"Không mở được trang đăng nhập (HTTP {r.status_code})")

        action = find_form_action(r.text, "kc-form-login")
        if not action:
            raise AuthError("Không tìm thấy form đăng nhập của Techcombank")

        # Form đôi khi trỏ sang identitym-tcb.* (Akamai chặn 403) -> đổi về identity-tcb.*
        action = action.replace("//identitym-tcb.", "//identity-tcb.")

        q = parse_qs(urlparse(action).query)
        form = {k: v[0] for k, v in q.items() if v}
        form.setdefault("kc_locale", "en-US")
        form.update(
            {
                "username": username,
                "password": password,
                "login": "Log in",
                "threatMetrixBrowserType": "DESKTOP_BROWSER",
            }
        )

        r2 = s.post(
            action,
            data=form,
            allow_redirects=False,
            timeout=self.timeout,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": IDENTITY_BASE,
                "Referer": r.url,
            },
        )

        location = r2.headers.get("Location")
        if location:
            code = self._extract_code(location)
            if code:
                return self._exchange_code(s, code, verifier)

        html = r2.text or ""
        if r2.status_code in (301, 302, 303, 307, 308) and location:
            nxt = location if location.startswith("http") else IDENTITY_BASE + location
            lr = s.get(nxt, timeout=self.timeout)
            html = lr.text or ""
            code = self._extract_code(lr.url)
            if code:
                return self._exchange_code(s, code, verifier)

        err = _extract_error(html)
        if err:
            raise AuthError(f"Đăng nhập thất bại: {err}")

        screen = _screen_name(html)
        if screen and "notregisterdevice" in screen.lower():
            raise AuthError(
                "Techcombank trả về trang 'chưa đăng ký thiết bị' — kiểm tra lại "
                "tài khoản/mật khẩu, hoặc đăng nhập bằng trình duyệt rồi dán "
                "access_token qua POST /api/accounts"
            )

        poll_url = find_form_action(html)
        if not poll_url:
            raise AuthError(
                "Không có bước xác nhận trên app — kiểm tra lại tài khoản/mật khẩu "
                "hoặc Techcombank đã đổi flow đăng nhập"
            )

        if poll_url.startswith("/"):
            poll_url = IDENTITY_BASE + poll_url

        deadline = time.time() + poll_timeout
        confirmed = None
        while time.time() < deadline:
            pr = s.post(
                poll_url,
                data={"oob-authn-action": "confirmation-poll"},
                timeout=self.timeout,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Origin": IDENTITY_BASE,
                    "Referer": IDENTITY_BASE + "/",
                },
            )
            try:
                payload = pr.json()
            except ValueError:
                payload = None

            if not isinstance(payload, dict):
                err = _extract_error(pr.text)
                raise AuthError(err or "Bước xác nhận trả về dữ liệu không hợp lệ")

            status = str(payload.get("status") or "").upper()
            if status == "CONFIRMED":
                confirmed = payload
                break
            if status == "PENDING":
                nxt = payload.get("actionUrl")
                if nxt:
                    poll_url = nxt
                time.sleep(poll_interval)
                continue

            msg = payload.get("message") or payload.get("error") or str(payload)[:200]
            raise AuthError(f"Xác nhận thất bại: {msg}")

        if not confirmed:
            raise AuthError(
                f"Hết thời gian chờ xác nhận trên app Techcombank ({int(poll_timeout)}s). "
                "Gọi lại /api/login để thử lại."
            )

        final_action = confirmed.get("actionUrl") or poll_url
        rc = s.post(
            final_action,
            data={"oob-authn-action": "confirmation-continue"},
            allow_redirects=False,
            timeout=self.timeout,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": IDENTITY_BASE,
                "Referer": IDENTITY_BASE + "/",
            },
        )
        loc = rc.headers.get("Location")
        if not loc:
            raise AuthError("Không nhận được chuyển hướng sau khi xác nhận")

        code = self._extract_code(loc)
        if not code:
            rr = s.get(loc, timeout=self.timeout)
            code = self._extract_code(rr.url)
        if not code:
            raise AuthError("Không lấy được mã uỷ quyền (code)")

        return self._exchange_code(s, code, verifier)

    def _exchange_code(self, s: requests.Session, code: str, verifier: str) -> dict:
        r = s.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
                "client_id": CLIENT_ID,
                "ui_locales": "en-US",
            },
            timeout=self.timeout,
            headers=self._token_headers(),
        )
        if r.status_code != 200:
            raise AuthError(f"Đổi token thất bại (HTTP {r.status_code})")
        try:
            data = r.json()
        except ValueError:
            raise AuthError("Token trả về không phải JSON")
        if "access_token" not in data:
            raise AuthError("Techcombank không trả về access_token")
        return data

    def refresh(self, refresh_token: str) -> dict:
        r = requests.post(
            TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": CLIENT_ID,
            },
            timeout=self.timeout,
            headers=self._token_headers(),
        )
        if r.status_code != 200:
            raise AuthError(f"Refresh token thất bại (HTTP {r.status_code})")
        data = r.json()
        if "access_token" not in data:
            raise AuthError("Refresh token không trả về access_token")
        return data

    # ---- banking APIs -----------------------------------------------------

    def _api_headers(self, token: str) -> dict:
        return {
            "accept": "application/json",
            "authorization": f"Bearer {token}",
            "user-agent": self.ua,
            "referer": API_BASE + "/",
            "accept-language": "vi-VN,vi;q=0.9,en-US;q=0.8",
            "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
        }

    def get_arrangements(self, token: str) -> list[dict]:
        url = API_BASE + "/api/arrangement-manager/client-api/v2/productsummary/context/arrangements"
        r = requests.get(
            url,
            params={
                "businessFunction": "Product Summary",
                "resourceName": "Product Summary",
                "privilege": "view",
            },
            headers=self._api_headers(token),
            timeout=self.timeout,
        )
        if r.status_code == 401:
            raise AuthError("Token hết hạn hoặc không hợp lệ")
        if r.status_code != 200:
            raise ApiError(f"Lấy danh sách tài khoản thất bại (HTTP {r.status_code})")
        data = r.json()
        if isinstance(data, dict):
            for key in ("arrangements", "items", "data"):
                if isinstance(data.get(key), list):
                    return data[key]
            return []
        return data if isinstance(data, list) else []

    def get_transactions(
        self,
        token: str,
        arrangement_id: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        size: int = 200,
        page: int = 0,
    ) -> list[dict]:
        url = API_BASE + "/api/transaction-manager/client-api/v2/transactions"
        params: dict = {
            "bookingDateGreaterThan": from_date,
            "bookingDateLessThan": to_date,
            "from": page * size,
            "size": size,
            "orderBy": "bookingDate",
            "direction": "DESC",
        }
        if arrangement_id:
            params["arrangementId"] = arrangement_id

        r = requests.get(
            url,
            params=params,
            headers=self._api_headers(token),
            timeout=self.timeout,
        )
        if r.status_code == 401:
            raise AuthError("Token hết hạn hoặc không hợp lệ")
        if r.status_code != 200:
            raise ApiError(f"Lấy giao dịch thất bại (HTTP {r.status_code})")
        data = r.json()
        if isinstance(data, dict):
            for key in ("transactions", "items", "data"):
                if isinstance(data.get(key), list):
                    return data[key]
            return []
        return data if isinstance(data, list) else []


# ==========================================================================
# Kho tài khoản (accounts.json) — thêm / list / remove
# ==========================================================================

DATA_FILE = os.environ.get("TCB_ACCOUNTS") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "accounts.json"
)

API_KEY = os.environ.get("API_KEY", "").strip()


def _now_iso() -> str:
    return datetime.now(tz=VN_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _expires_at(token_data: dict) -> float:
    try:
        expires_in = float(token_data.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0
    if expires_in <= 0:
        expires_in = 300
    return time.time() + max(expires_in - 60, 30)


class AccountStore:
    """Danh sách tài khoản Techcombank, lưu trong accounts.json."""

    def __init__(self, path: str = DATA_FILE):
        self.path = path
        self.lock = threading.RLock()
        self._data: list | None = None

    def _load(self) -> list:
        if self._data is None:
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                if isinstance(data, dict):  # file cũ dạng {"sessions": {...}}
                    sessions = data.get("sessions") or {}
                    data = []
                    for name, sess in sessions.items():
                        data.append(
                            {
                                "id": uuid.uuid4().hex[:8],
                                "label": name,
                                "username": sess.get("username") or name,
                                "password": sess.get("password") or "",
                                "access_token": sess.get("access_token") or "",
                                "refresh_token": sess.get("refresh_token") or "",
                                "expires_at": sess.get("expires_at") or 0,
                                "added_at": _now_iso(),
                                "updated_at": _now_iso(),
                            }
                        )
                if not isinstance(data, list):
                    data = []
                self._data = data
            except Exception:
                self._data = []
        return self._data

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._data or [], fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def all(self) -> list:
        with self.lock:
            return [dict(a) for a in self._load()]

    def find(self, key: str) -> dict | None:
        key_l = (key or "").strip().lower()
        if not key_l:
            return None
        with self.lock:
            for a in self._load():
                if (
                    str(a.get("id", "")).lower() == key_l
                    or str(a.get("label", "")).strip().lower() == key_l
                    or str(a.get("username", "")).strip().lower() == key_l
                ):
                    return dict(a)
        return None

    def default(self) -> dict | None:
        for a in self.all():
            if a.get("access_token") or a.get("refresh_token") or a.get("password"):
                return a
        return None

    def upsert(
        self,
        label: str = "",
        username: str = "",
        password: str = "",
        access_token: str = "",
        refresh_token: str = "",
        expires_at: float | None = None,
    ) -> dict:
        label = (label or "").strip()
        username = (username or "").strip()
        password = password or ""
        access_token = (access_token or "").strip()
        refresh_token = (refresh_token or "").strip()
        if not (label or username):
            raise ValueError("Thiếu label hoặc username")
        ident = label or username
        with self.lock:
            data = self._load()
            acc = None
            for a in data:
                if (label and a.get("label", "").lower() == label.lower()) or (
                    username and a.get("username", "").lower() == username.lower()
                ):
                    acc = a
                    break
            if acc is None:
                acc = {
                    "id": uuid.uuid4().hex[:8],
                    "label": ident,
                    "username": username or ident,
                    "password": "",
                    "access_token": "",
                    "refresh_token": "",
                    "expires_at": 0,
                    "added_at": _now_iso(),
                }
                data.append(acc)
            if label:
                acc["label"] = label
            if username:
                acc["username"] = username
            if password:
                acc["password"] = password
            if access_token:
                acc["access_token"] = access_token
                acc["expires_at"] = expires_at if expires_at else time.time() + 900
            if refresh_token:
                acc["refresh_token"] = refresh_token
            acc["updated_at"] = _now_iso()
            self._save()
            return dict(acc)

    def set_tokens(self, acc_id: str, token_data: dict) -> None:
        with self.lock:
            for a in self._load():
                if a.get("id") == acc_id:
                    a["access_token"] = token_data.get("access_token") or a.get("access_token")
                    if token_data.get("refresh_token"):
                        a["refresh_token"] = token_data["refresh_token"]
                    a["expires_at"] = _expires_at(token_data)
                    a["updated_at"] = _now_iso()
                    self._save()
                    return

    def remove(self, key: str) -> bool:
        key_l = (key or "").strip().lower()
        with self.lock:
            data = self._load()
            for i, a in enumerate(data):
                if (
                    str(a.get("id", "")).lower() == key_l
                    or str(a.get("label", "")).strip().lower() == key_l
                    or str(a.get("username", "")).strip().lower() == key_l
                ):
                    data.pop(i)
                    self._save()
                    return True
        return False


STORE = AccountStore()


def public_view(acc: dict) -> dict:
    tok = acc.get("access_token") or ""
    exp = float(acc.get("expires_at") or 0)
    return {
        "id": acc.get("id"),
        "label": acc.get("label"),
        "username": acc.get("username"),
        "hasToken": bool(tok),
        "hasRefreshToken": bool(acc.get("refresh_token")),
        "tokenPreview": (tok[:12] + "..." + tok[-6:]) if len(tok) > 24 else (tok or ""),
        "expiresAt": datetime.fromtimestamp(exp, VN_TZ).strftime("%Y-%m-%d %H:%M:%S") if exp else "",
        "addedAt": acc.get("added_at"),
        "updatedAt": acc.get("updated_at"),
    }


# ==========================================================================
# Logic API
# ==========================================================================

def _ensure_token(acc: dict) -> str:
    tok = (acc.get("access_token") or "").strip()
    exp = float(acc.get("expires_at") or 0)
    if tok and exp > time.time() + 5:
        return tok
    rt = (acc.get("refresh_token") or "").strip()
    if rt:
        try:
            data = TechcombankClient().refresh(rt)
            STORE.set_tokens(acc["id"], data)
            acc["access_token"] = data.get("access_token")
            acc["refresh_token"] = data.get("refresh_token") or rt
            acc["expires_at"] = _expires_at(data)
            return acc["access_token"]
        except Exception:
            if tok:
                return tok
            raise
    if tok:
        return tok
    raise AuthError("Tài khoản chưa có token — thêm token hoặc gọi /api/login")


def _resolve_token(token_arg: str | None) -> tuple[dict | None, str]:
    """token_arg có thể là: id/label/username đã lưu, hoặc access_token thô."""
    if token_arg:
        acc = STORE.find(token_arg)
        if acc:
            return acc, _ensure_token(acc)
        return None, token_arg.strip()
    acc = STORE.default()
    if not acc:
        raise AuthError(
            "Chưa có tài khoản/token — thêm bằng POST /api/accounts hoặc thêm ?token=<access_token> vào link"
        )
    return acc, _ensure_token(acc)


def _run_with_token(token_arg: str | None, fn):
    """Gọi fn(client, access_token); nếu token hết hạn thì tự refresh (khi có refresh_token)."""
    acc, access = _resolve_token(token_arg)
    client = TechcombankClient()
    try:
        return fn(client, access)
    except AuthError:
        if acc and acc.get("refresh_token"):
            data = client.refresh(acc["refresh_token"])
            STORE.set_tokens(acc["id"], data)
            return fn(client, data["access_token"])
        if acc and acc.get("password") and acc.get("username"):
            data = client.login(acc["username"], acc["password"])
            STORE.set_tokens(acc["id"], data)
            return fn(client, data["access_token"])
        raise


def _parse_date(value: str | None, default):
    if not value:
        return default
    v = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            continue
    raise ValueError("Ngày sai định dạng, cần YYYY-MM-DD hoặc DD/MM/YYYY")


def fetch_lsgd(
    token: str | None = None,
    account: str | None = None,
    from_date: str | None = None,
    to_date: str | None = None,
    size: int = 100,
) -> dict:
    """Lấy lịch sử giao dịch -> dict JSON đúng format."""
    today = datetime.now(tz=VN_TZ).date()
    d_from = _parse_date(from_date, today - timedelta(days=6))
    d_to = _parse_date(to_date, today)
    if d_from > d_to:
        raise ValueError("from phải nhỏ hơn hoặc bằng to")

    size = max(1, min(int(size or 100), 1000))
    q_from = (d_from - timedelta(days=1)).isoformat()
    q_to = (d_to + timedelta(days=2)).isoformat()

    arrangements = _run_with_token(token, lambda c, t: c.get_arrangements(t))

    arrangement_id = None
    if account:
        acc_clean = str(account).strip()
        for a in arrangements:
            num = str(a.get("number") or "")
            bban = str(a.get("BBAN") or "")
            if acc_clean in (num, bban) or (num and num.endswith(acc_clean)):
                arrangement_id = a.get("id")
                break
        if not arrangement_id:
            raise ApiError(f"Không tìm thấy tài khoản {account} trong danh sách tài khoản")

    page_size = min(size, 200)
    raw: list[dict] = []
    page = 0
    while len(raw) < size and page < 20:
        batch = _run_with_token(
            token,
            lambda c, t, p=page: c.get_transactions(
                t,
                arrangement_id=arrangement_id,
                from_date=q_from,
                to_date=q_to,
                size=page_size,
                page=p,
            ),
        )
        if not batch:
            break
        raw.extend(batch)
        if len(batch) < page_size:
            break
        page += 1

    items: list[tuple[datetime, dict]] = []
    for tx in raw:
        dt = tx_datetime(tx)
        if dt and not (d_from <= dt.date() <= d_to):
            continue
        items.append((dt or datetime.min.replace(tzinfo=VN_TZ), map_transaction(tx)))

    items.sort(key=lambda x: x[0], reverse=True)
    out = [m for _, m in items][:size]
    return {"status": "success", "message": "Thành công", "transactions": out}


def fetch_bank_accounts(token: str | None = None) -> dict:
    arrangements = _run_with_token(token, lambda c, t: c.get_arrangements(t))
    accounts = [
        {
            "id": a.get("id"),
            "accountNumber": a.get("number") or a.get("BBAN"),
            "name": a.get("name"),
            "accountHolderName": a.get("accountHolderName"),
            "currency": a.get("currency"),
            "productTypeName": a.get("productTypeName"),
            "balance": a.get("balance") if a.get("balance") is not None else a.get("bookedBalance"),
        }
        for a in arrangements
    ]
    return {"status": "success", "message": "Thành công", "accounts": accounts}


# ---- login task (chạy nền) ------------------------------------------------

_login_tasks: dict[str, dict] = {}
_login_tasks_lock = threading.Lock()


def _login_worker(login_id: str, username: str, password: str, name: str, poll_timeout: int) -> None:
    try:
        client = TechcombankClient()
        token = client.login(username, password, poll_timeout=poll_timeout)
        acc = STORE.upsert(
            label=name or username,
            username=username,
            password=password,
            access_token=token.get("access_token"),
            refresh_token=token.get("refresh_token") or "",
            expires_at=_expires_at(token),
        )
        with _login_tasks_lock:
            _login_tasks[login_id] = {
                "status": "success",
                "message": "Đăng nhập thành công",
                "name": acc["label"],
                "id": acc["id"],
                "updatedAt": int(time.time()),
            }
    except Exception as exc:  # noqa: BLE001
        with _login_tasks_lock:
            _login_tasks[login_id] = {
                "status": "error",
                "message": str(exc),
                "updatedAt": int(time.time()),
            }


def start_login(username: str, password: str, name: str = "", poll_timeout: int = 180) -> str:
    login_id = secrets.token_urlsafe(12)
    with _login_tasks_lock:
        _login_tasks[login_id] = {
            "status": "pending",
            "message": "Đang đăng nhập...",
            "updatedAt": int(time.time()),
        }
    threading.Thread(
        target=_login_worker,
        args=(login_id, username, password, name, poll_timeout),
        daemon=True,
    ).start()
    return login_id


def wait_login(login_id: str, timeout: float) -> dict | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with _login_tasks_lock:
            task = _login_tasks.get(login_id)
        if task and task.get("status") != "pending":
            return task
        time.sleep(0.5)
    return None


# ==========================================================================
# Giao diện web (1 trang)
# ==========================================================================

PAGE_HTML = """<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Techcombank LSGD API</title>
<style>
  :root{--bg:#0f1420;--card:#171d2c;--line:#26304a;--txt:#e6ebf5;--mut:#8d9ab5;--ok:#2ecc71;--err:#ff5c72;--pri:#4c7dff}
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif}
  .wrap{max-width:960px;margin:0 auto;padding:20px 16px 60px}
  h1{font-size:20px;margin:0 0 4px}
  h2{font-size:15px;margin:22px 0 10px;color:#cfe0ff}
  .sub{color:var(--mut);font-size:13px;margin-bottom:16px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:14px}
  label{display:block;font-size:12px;color:var(--mut);margin:8px 0 4px}
  input,select,textarea{width:100%;background:#0d1320;border:1px solid var(--line);color:var(--txt);border-radius:8px;padding:9px 10px;font:inherit;outline:none}
  input:focus{border-color:var(--pri)}
  .row{display:grid;grid-template-columns:1fr 1fr;gap:10px}
  .row3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px}
  button{background:var(--pri);color:#fff;border:0;border-radius:8px;padding:9px 14px;font:inherit;cursor:pointer;margin-top:10px}
  button.ghost{background:#222c44}
  button.danger{background:#4a2230;color:#ffb3c0}
  button:disabled{opacity:.5;cursor:default}
  table{width:100%;border-collapse:collapse;font-size:13px}
  th,td{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:middle}
  th{color:var(--mut);font-weight:500;font-size:12px}
  code{background:#0d1320;border:1px solid var(--line);border-radius:6px;padding:1px 6px;font-size:12px;word-break:break-all}
  pre{background:#0a0f1a;border:1px solid var(--line);border-radius:10px;padding:12px;overflow:auto;max-height:420px;font-size:12px;margin:10px 0 0}
  .msg{margin-top:10px;font-size:13px}
  .msg.ok{color:var(--ok)} .msg.err{color:var(--err)}
  .tag{display:inline-block;font-size:11px;padding:1px 7px;border-radius:20px;border:1px solid var(--line);color:var(--mut)}
  .tag.on{color:var(--ok);border-color:#1f5c3a}
  .hint{font-size:12px;color:var(--mut);margin-top:8px;line-height:1.6}
</style>
</head>
<body>
<div class="wrap">
  <h1>Techcombank LSGD API</h1>
  <div class="sub">1 file main.py — thêm tài khoản, xem lịch sử giao dịch dạng JSON.</div>

  <h2>1. Thêm tài khoản</h2>
  <div class="card">
    <div class="row">
      <div><label>Nhãn (label)</label><input id="a-label" placeholder="vd: tk_chinh"></div>
      <div><label>Tên đăng nhập (username)</label><input id="a-user" placeholder="username Techcombank (tuỳ chọn)"></div>
    </div>
    <div class="row">
      <div><label>Mật khẩu (tuỳ chọn)</label><input id="a-pass" type="password" placeholder="để trống nếu chỉ thêm token"></div>
      <div><label>Refresh token (tuỳ chọn)</label><input id="a-refresh" placeholder="refresh_token (tuỳ chọn)"></div>
    </div>
    <label>Access token (dán từ trình duyệt — cách B)</label>
    <input id="a-token" placeholder="dán access_token vào đây nếu không muốn đăng nhập">
    <button id="btn-add">Lưu tài khoản</button>
    <div class="hint">Đăng nhập bằng user/pass (cần bấm xác nhận trên app Techcombank):
      <button class="ghost" id="btn-login" style="margin:0 0 0 8px;padding:4px 10px">Đăng nhập ngay</button>
    </div>
    <div class="msg" id="add-msg"></div>
  </div>

  <h2>2. Tài khoản đã lưu</h2>
  <div class="card">
    <table>
      <thead><tr><th>Nhãn</th><th>Username</th><th>Token</th><th>Hết hạn</th><th></th></tr></thead>
      <tbody id="acc-body"><tr><td colspan="5" style="color:#8d9ab5">Đang tải...</td></tr></tbody>
    </table>
  </div>

  <h2>3. Lấy LSGD bằng token</h2>
  <div class="card">
    <label>token (id/label tài khoản đã lưu, hoặc access_token)</label>
    <input id="q-token" placeholder="vd: tk_chinh  hoặc  eyJhbGciOi...">
    <div class="row3">
      <div><label>from (YYYY-MM-DD)</label><input id="q-from" placeholder="mặc định 6 ngày trước"></div>
      <div><label>to (YYYY-MM-DD)</label><input id="q-to" placeholder="mặc định hôm nay"></div>
      <div><label>size</label><input id="q-size" value="100"></div>
    </div>
    <button id="btn-lsgd">Lấy JSON LSGD</button>
    <button class="ghost" id="btn-link" style="margin-left:8px">Mở link trực tiếp</button>
    <pre id="out">{"status": "chưa gọi"}</pre>
    <div class="hint">Link dùng được luôn: <code>/api/lsgd?token=&lt;token&gt;</code> hoặc <code>/lsgd?token=&lt;token&gt;</code></div>
  </div>
</div>

<script>
const $ = (id) => document.getElementById(id);

async function api(path, opts) {
  const r = await fetch(path, opts);
  let j;
  try { j = await r.json(); } catch (e) { j = {status: 'error', message: 'HTTP ' + r.status}; }
  return {ok: r.ok, data: j};
}

function msg(el, text, ok) {
  el.textContent = text;
  el.className = 'msg ' + (ok ? 'ok' : 'err');
}

async function loadAccounts() {
  const body = $('acc-body');
  const {data} = await api('/api/accounts');
  const list = data.accounts || [];
  body.innerHTML = '';
  if (!list.length) {
    body.innerHTML = '<tr><td colspan="5" style="color:#8d9ab5">Chưa có tài khoản nào</td></tr>';
    return;
  }
  list.forEach(a => {
    const tr = document.createElement('tr');
    tr.innerHTML = `<td><code>${a.label || ''}</code></td>
      <td>${a.username || ''}</td>
      <td>${a.hasToken ? '<span class="tag on">có token</span>' : '<span class="tag">chưa có</span>'}</td>
      <td>${a.expiresAt || ''}</td>
      <td>
        <button class="ghost" style="margin:0;padding:4px 10px" onclick="fillToken('${a.id}')">Dùng</button>
        <button class="danger" style="margin:0;padding:4px 10px" onclick="delAccount('${a.id}')">Xoá</button>
      </td>`;
    body.appendChild(tr);
  });
}

function fillToken(id) {
  $('q-token').value = id;
  window.scrollTo({top: 400, behavior: 'smooth'});
}

async function delAccount(id) {
  if (!confirm('Xoá tài khoản này?')) return;
  await api('/api/accounts/' + encodeURIComponent(id), {method: 'DELETE'});
  loadAccounts();
}

$('btn-add').onclick = async () => {
  const payload = {
    label: $('a-label').value.trim(),
    username: $('a-user').value.trim(),
    password: $('a-pass').value,
    accessToken: $('a-token').value.trim(),
    refreshToken: $('a-refresh').value.trim()
  };
  if (!payload.label && !payload.username) { msg($('add-msg'), 'Nhập label hoặc username', false); return; }
  const {ok, data} = await api('/api/accounts', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
  });
  msg($('add-msg'), data.message || JSON.stringify(data), ok);
  if (ok) { $('a-label').value = $('a-user').value = $('a-pass').value = $('a-token').value = $('a-refresh').value = ''; loadAccounts(); }
};

$('btn-login').onclick = async () => {
  const username = $('a-user').value.trim();
  const password = $('a-pass').value;
  if (!username || !password) { msg($('add-msg'), 'Nhập username + password để đăng nhập', false); return; }
  msg($('add-msg'), 'Đang đăng nhập... mở app Techcombank và bấm xác nhận (tối đa 180s)', true);
  const {ok, data} = await api('/api/login', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({username, password, name: $('a-label').value.trim(), poll_timeout: 180})
  });
  msg($('add-msg'), data.message || JSON.stringify(data), ok);
  if (ok) loadAccounts();
};

function lsgdUrl() {
  const p = new URLSearchParams();
  const tok = $('q-token').value.trim();
  if (tok) p.set('token', tok);
  if ($('q-from').value.trim()) p.set('from', $('q-from').value.trim());
  if ($('q-to').value.trim()) p.set('to', $('q-to').value.trim());
  if ($('q-size').value.trim()) p.set('size', $('q-size').value.trim());
  return '/api/lsgd?' + p.toString();
}

$('btn-lsgd').onclick = async () => {
  $('out').textContent = 'Đang lấy...';
  const r = await fetch(lsgdUrl());
  const text = await r.text();
  try { $('out').textContent = JSON.stringify(JSON.parse(text), null, 2); }
  catch (e) { $('out').textContent = text; }
};

$('btn-link').onclick = () => { window.open(lsgdUrl(), '_blank'); };

loadAccounts();
</script>
</body>
</html>
"""


# ==========================================================================
# HTTP server
# ==========================================================================

def _ok(payload: dict, status: int = 200) -> dict:
    return {"status": status, "payload": payload}


def _json_err(message: str, code: int = 400) -> dict:
    return {"status": code, "payload": {"status": "error", "message": message}}


def _first(qs: dict, *names):
    for n in names:
        v = qs.get(n)
        if v and v[0] != "":
            return v[0]
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "TechcombankLSGD/1.0"

    # ---- helpers ----------------------------------------------------------

    def _send(self, status: int, data: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-API-Key")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except BrokenPipeError:
            pass

    def _json(self, status: int, obj: dict) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def log_message(self, fmt, *args):  # noqa: A003
        # Gọn log: chỉ in khi có DEBUG
        if os.environ.get("TCB_DEBUG"):
            super().log_message(fmt, *args)

    def _read_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            raw = self.rfile.read(min(n, 1024 * 1024))
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            return {}

    def _key_ok(self, qs: dict, has_token: bool) -> bool:
        if not API_KEY:
            return True
        if has_token:  # link dạng ?token=... cho phép chạy mà không cần api_key
            return True
        key = self.headers.get("X-API-Key") or _first(qs, "api_key") or ""
        return key == API_KEY

    def do_OPTIONS(self):  # noqa: N802
        self._send(204, b"", "text/plain")

    # ---- GET --------------------------------------------------------------

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        parts = [p for p in path.split("/") if p]

        try:
            if path == "/" or path == "/index.html":
                self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path in ("/health", "/healthz"):
                self._json(200, {"status": "ok", "service": "techcombank-lsgd", "time": int(time.time())})
                return

            # ---- LSGD: /api/lsgd?token=... | /lsgd?token=... | /api/lsgd/<token> ----
            is_lsgd = path in ("/api/lsgd", "/lsgd") or (
                len(parts) in (3,) and parts[0] == "api" and parts[1] == "lsgd"
            ) or (len(parts) == 2 and parts[0] == "lsgd")

            if is_lsgd:
                token = _first(qs, "token", "access_token", "name")
                if not token and len(parts) >= 2:
                    token = parts[-1]
                has_token = bool(token)
                if not self._key_ok(qs, has_token):
                    self._json(401, {"status": "error", "message": "API key không đúng"})
                    return
                result = fetch_lsgd(
                    token=token,
                    account=_first(qs, "account", "accountNumber", "acc", "acct"),
                    from_date=_first(qs, "from", "fromDate", "from_date"),
                    to_date=_first(qs, "to", "toDate", "to_date"),
                    size=int(_first(qs, "size", "limit") or 100),
                )
                self._json(200, result)
                return

            # ---- /api/transactions  (alias của lsgd) ----
            if path in ("/api/transactions", "/transactions"):
                token = _first(qs, "token", "name")
                if not self._key_ok(qs, bool(token)):
                    self._json(401, {"status": "error", "message": "API key không đúng"})
                    return
                result = fetch_lsgd(
                    token=token,
                    account=_first(qs, "account", "accountNumber"),
                    from_date=_first(qs, "from", "fromDate", "from_date"),
                    to_date=_first(qs, "to", "toDate", "to_date"),
                    size=int(_first(qs, "size", "limit") or 100),
                )
                self._json(200, result)
                return

            # ---- /api/accounts (danh sách acc đã lưu) ----
            if path == "/api/accounts":
                if not self._key_ok(qs, False):
                    self._json(401, {"status": "error", "message": "API key không đúng"})
                    return
                self._json(200, {"status": "success", "accounts": [public_view(a) for a in STORE.all()]})
                return

            # ---- /api/bank-accounts?token=... ----
            if path in ("/api/bank-accounts", "/api/arrangements"):
                token = _first(qs, "token", "name")
                if not self._key_ok(qs, bool(token)):
                    self._json(401, {"status": "error", "message": "API key không đúng"})
                    return
                self._json(200, fetch_bank_accounts(token))
                return

            # ---- /api/accounts/<key>/transactions  (dùng acc đã lưu, không cần token) ----
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "accounts" and parts[3] in ("lsgd", "transactions", "history"):
                acc = STORE.find(parts[2])
                if not acc:
                    self._json(404, {"status": "error", "message": "Không tìm thấy tài khoản"})
                    return
                result = fetch_lsgd(
                    token=acc["id"],
                    account=_first(qs, "account", "accountNumber"),
                    from_date=_first(qs, "from", "fromDate", "from_date"),
                    to_date=_first(qs, "to", "toDate", "to_date"),
                    size=int(_first(qs, "size", "limit") or 100),
                )
                self._json(200, result)
                return

            # ---- /api/login/status/<loginId> ----
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "login" and parts[2] == "status":
                with _login_tasks_lock:
                    task = _login_tasks.get(parts[3])
                if not task:
                    self._json(404, {"status": "error", "message": "Không tìm thấy phiên đăng nhập"})
                    return
                self._json(200, task)
                return

            self._json(404, {"status": "error", "message": "Không tìm thấy đường dẫn"})
        except AuthError as exc:
            self._json(401, {"status": "error", "message": str(exc)})
        except ApiError as exc:
            self._json(502, {"status": "error", "message": str(exc)})
        except ValueError as exc:
            self._json(400, {"status": "error", "message": str(exc)})
        except TechcombankError as exc:
            self._json(502, {"status": "error", "message": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"status": "error", "message": f"{type(exc).__name__}: {str(exc)[:300]}"})

    # ---- POST -------------------------------------------------------------

    def do_POST(self):  # noqa: N802
        u = urlparse(self.path)
        path = u.path
        qs = parse_qs(u.query)
        parts = [p for p in path.split("/") if p]
        body = self._read_json()

        try:
            # ---- thêm / cập nhật tài khoản ----
            if path in ("/api/accounts", "/api/token"):
                if not self._key_ok(qs, bool(body.get("token") or body.get("accessToken"))):
                    self._json(401, {"status": "error", "message": "API key không đúng"})
                    return
                token = (body.get("accessToken") or body.get("token") or body.get("access_token") or "").strip()
                refresh = (body.get("refreshToken") or body.get("refresh_token") or "").strip()
                label = (body.get("label") or body.get("name") or "").strip()
                username = (body.get("username") or "").strip()
                password = body.get("password") or ""
                if not (label or username):
                    label = username or "acc"
                    username = username or "acc"
                if token and len(token) < 20:
                    self._json(400, {"status": "error", "message": "accessToken không hợp lệ"})
                    return
                if not token and not password:
                    self._json(400, {"status": "error", "message": "Cần accessToken hoặc username+password"})
                    return
                acc = STORE.upsert(
                    label=label,
                    username=username or label,
                    password=password,
                    access_token=token,
                    refresh_token=refresh,
                )
                self._json(
                    200,
                    {
                        "status": "success",
                        "message": "Đã lưu tài khoản",
                        "name": acc["label"],
                        "id": acc["id"],
                        "account": public_view(acc),
                    },
                )
                return

            # ---- /api/accounts/<key>/token  -> cập nhật token cho acc ----
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "accounts" and parts[3] == "token":
                acc = STORE.find(parts[2])
                if not acc:
                    self._json(404, {"status": "error", "message": "Không tìm thấy tài khoản"})
                    return
                token = (body.get("accessToken") or body.get("token") or "").strip()
                if len(token) < 20:
                    self._json(400, {"status": "error", "message": "accessToken không hợp lệ"})
                    return
                acc = STORE.upsert(
                    label=acc["label"],
                    username=acc["username"],
                    access_token=token,
                    refresh_token=(body.get("refreshToken") or "").strip(),
                )
                self._json(200, {"status": "success", "message": "Đã cập nhật token", "account": public_view(acc)})
                return

            # ---- đăng nhập (chờ xác nhận trên app) ----
            if path == "/api/login":
                username = (body.get("username") or "").strip()
                password = body.get("password") or ""
                if not username or not password:
                    self._json(400, {"status": "error", "message": "Thiếu username hoặc password"})
                    return
                poll_timeout = int(body.get("poll_timeout") or body.get("pollTimeout") or 180)
                login_id = start_login(username, password, body.get("name") or body.get("label") or "", poll_timeout)
                task = wait_login(login_id, poll_timeout + 30)
                if not task:
                    self._json(408, {"status": "error", "message": "Hết thời gian chờ đăng nhập"})
                    return
                if task.get("status") == "success":
                    self._json(200, task)
                else:
                    self._json(400, {"status": "error", "message": task.get("message") or "Đăng nhập thất bại"})
                return

            if path == "/api/login/start":
                username = (body.get("username") or "").strip()
                password = body.get("password") or ""
                if not username or not password:
                    self._json(400, {"status": "error", "message": "Thiếu username hoặc password"})
                    return
                poll_timeout = int(body.get("poll_timeout") or 180)
                login_id = start_login(username, password, body.get("name") or "", poll_timeout)
                self._json(
                    200,
                    {
                        "status": "pending",
                        "loginId": login_id,
                        "message": "Mở app Techcombank và bấm xác nhận, rồi gọi GET /api/login/status/" + login_id,
                    },
                )
                return

            # ---- LSGD bằng POST ----
            if path in ("/api/lsgd", "/lsgd", "/api/transactions"):
                token = body.get("token") or body.get("name") or body.get("accessToken")
                if not self._key_ok(qs, bool(token)):
                    self._json(401, {"status": "error", "message": "API key không đúng"})
                    return
                result = fetch_lsgd(
                    token=token,
                    account=body.get("account") or body.get("accountNumber"),
                    from_date=body.get("from") or body.get("fromDate"),
                    to_date=body.get("to") or body.get("toDate"),
                    size=int(body.get("size") or 100),
                )
                self._json(200, result)
                return

            self._json(404, {"status": "error", "message": "Không tìm thấy đường dẫn"})
        except AuthError as exc:
            self._json(401, {"status": "error", "message": str(exc)})
        except ApiError as exc:
            self._json(502, {"status": "error", "message": str(exc)})
        except ValueError as exc:
            self._json(400, {"status": "error", "message": str(exc)})
        except TechcombankError as exc:
            self._json(502, {"status": "error", "message": str(exc)})
        except Exception as exc:  # noqa: BLE001
            self._json(500, {"status": "error", "message": f"{type(exc).__name__}: {str(exc)[:300]}"})

    # ---- DELETE -----------------------------------------------------------

    def do_DELETE(self):  # noqa: N802
        path = urlparse(self.path).path
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "accounts":
            if STORE.remove(parts[2]):
                self._json(200, {"status": "success", "message": "Đã xoá tài khoản"})
            else:
                self._json(404, {"status": "error", "message": "Không tìm thấy tài khoản"})
            return
        self._json(404, {"status": "error", "message": "Không tìm thấy đường dẫn"})


# ==========================================================================
# CLI
# ==========================================================================

def cmd_serve(args) -> None:
    env_port = os.environ.get("PORT")
    host = args.host or os.environ.get("HOST") or ("0.0.0.0" if env_port else "0.0.0.0")
    port = args.port or int(env_port or 8000)
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"Techcombank LSGD API chạy tại http://{host}:{port}")
    print(f"  Web UI : http://127.0.0.1:{port}/")
    print(f"  LSGD   : /api/lsgd?token=<token>  |  /lsgd?token=<token>")
    print("Nhấn Ctrl+C để tắt.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã tắt.")
    finally:
        srv.server_close()


def cmd_add(args) -> None:
    token = (args.token or "").strip()
    if token:
        acc = STORE.upsert(
            label=args.label or args.user or "acc",
            username=args.user or "",
            password=args.password or "",
            access_token=token,
            refresh_token=(args.refresh or "").strip(),
        )
        print(json.dumps({"status": "success", "account": public_view(acc)}, ensure_ascii=False, indent=2))
        return
    if not args.user or not args.password:
        print("Cần --token hoặc --user + --password", file=sys.stderr)
        sys.exit(2)
    client = TechcombankClient()
    print("Đang đăng nhập... mở app Techcombank và bấm xác nhận.")
    data = client.login(args.user, args.password, poll_timeout=args.poll_timeout)
    acc = STORE.upsert(
        label=args.label or args.user,
        username=args.user,
        password=args.password,
        access_token=data.get("access_token"),
        refresh_token=data.get("refresh_token") or "",
        expires_at=_expires_at(data),
    )
    print(json.dumps({"status": "success", "account": public_view(acc)}, ensure_ascii=False, indent=2))


def cmd_list(args) -> None:
    accounts = [public_view(a) for a in STORE.all()]
    print(json.dumps({"status": "success", "accounts": accounts}, ensure_ascii=False, indent=2))


def cmd_remove(args) -> None:
    if STORE.remove(args.account):
        print("Đã xoá:", args.account)
    else:
        print("Không tìm thấy:", args.account)
        sys.exit(1)


def cmd_login(args) -> None:
    client = TechcombankClient()
    print("Đang đăng nhập... mở app Techcombank và bấm xác nhận.")
    data = client.login(args.user, args.password, poll_timeout=args.poll_timeout)
    acc = STORE.upsert(
        label=args.label or args.user,
        username=args.user,
        password=args.password,
        access_token=data.get("access_token"),
        refresh_token=data.get("refresh_token") or "",
        expires_at=_expires_at(data),
    )
    print(json.dumps({"status": "success", "account": public_view(acc)}, ensure_ascii=False, indent=2))


def cmd_lsgd(args) -> None:
    result = fetch_lsgd(
        token=args.token,
        account=args.account,
        from_date=args.from_date,
        to_date=args.to_date,
        size=args.size,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="main.py",
        description="Techcombank LSGD API — all-in-one (client + lưu acc + web + CLI)",
    )
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("serve", aliases=["ui"], help="chạy web + API (mặc định khi không truyền lệnh)")
    s.add_argument("--host", default=None)
    s.add_argument("--port", type=int, default=None)
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("add", help="thêm tài khoản (token, hoặc user+password để đăng nhập)")
    s.add_argument("--label", default=None, help="nhãn gợi nhớ")
    s.add_argument("--user", default=None, help="username Techcombank")
    s.add_argument("--password", default=None)
    s.add_argument("--token", default=None, help="access_token (dán từ trình duyệt)")
    s.add_argument("--refresh", default=None, help="refresh_token (tuỳ chọn)")
    s.add_argument("--poll-timeout", type=int, default=180)
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("list", help="xem danh sách tài khoản đã lưu")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("remove", help="xoá tài khoản")
    s.add_argument("account", help="id / label / username")
    s.set_defaults(func=cmd_remove)

    s = sub.add_parser("login", help="đăng nhập bằng user+password rồi lưu token")
    s.add_argument("--label", default=None)
    s.add_argument("--user", required=True)
    s.add_argument("--password", required=True)
    s.add_argument("--poll-timeout", type=int, default=180)
    s.set_defaults(func=cmd_login)

    s = sub.add_parser("lsgd", help="in JSON lịch sử giao dịch")
    s.add_argument("--token", default=None, help="id/label đã lưu hoặc access_token")
    s.add_argument("--account", default=None, help="số tài khoản")
    s.add_argument("--from", dest="from_date", default=None, help="YYYY-MM-DD")
    s.add_argument("--to", dest="to_date", default=None, help="YYYY-MM-DD")
    s.add_argument("--size", type=int, default=100)
    s.set_defaults(func=cmd_lsgd)

    return p


def main() -> None:
    parser = build_parser()
    argv = sys.argv[1:]
    if not argv:
        argv = ["serve"]
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        args = parser.parse_args(["serve"])
    args.func(args)


if __name__ == "__main__":
    main()
