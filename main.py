"""Techcombank web API client.

Flow:
  1. OIDC authorization-code + PKCE on identity-tcb.techcombank.com.vn
  2. Submit username/password -> Techcombank app pushes a confirmation request
  3. Poll until the user confirms on the app -> exchange code for access_token
  4. Use Bearer token against onlinebanking.techcombank.com.vn APIs
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
import string
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html import unescape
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
    """Base error."""


class AuthError(TechcombankError):
    """Login / token problem."""


class ApiError(TechcombankError):
    """API returned an unexpected response."""


# --------------------------------------------------------------------------
# HTML helpers
# --------------------------------------------------------------------------

_FORM_TAG_RE = re.compile(r"<form\b[^>]*>", re.I | re.S)
_ACTION_RE = re.compile(r'action\s*=\s*"([^"]*)"', re.I)
_ID_RE = re.compile(r'id\s*=\s*"([^"]*)"', re.I)

_ERROR_RE = [
    re.compile(r'id="input-error"[^>]*>(.*?)</', re.I | re.S),
    re.compile(r'class="[^"]*alert-error[^"]*"[^>]*>(.*?)</', re.I | re.S),
    re.compile(r'class="[^"]*kc-feedback-text[^"]*"[^>]*>(.*?)</', re.I | re.S),
]


def find_form_action(html: str, form_id: str | None = None) -> str | None:
    """Return the action URL of the form (optionally filtered by id)."""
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
    # Hidden template blocks (style="display: none") always contain strings
    # like "Invalid email address..." — strip them before looking for errors.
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


# --------------------------------------------------------------------------
# Transaction mapping helpers
# --------------------------------------------------------------------------

def parse_dt(value) -> datetime | None:
    """Parse ISO date / datetime / epoch into a VN-timezone datetime."""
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
    """Pick the best timestamp for a transaction.

    bookingDate on Techcombank's API is often date-only ("2024-04-04"),
    while creationTime carries the real time ("2024-04-04T19:26:56+07:00").
    """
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
    """Map a Techcombank API transaction to the required output format."""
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


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------

class TechcombankClient:
    def __init__(self, timeout: float = 30.0, user_agent: str = UA):
        self.timeout = timeout
        self.ua = user_agent

    # ---- low-level helpers ------------------------------------------------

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
        """Full OIDC login.

        After the credentials are posted, Techcombank sends a confirmation
        prompt to the user's phone app. This method polls until the user taps
        approve on the app (or until `poll_timeout` seconds elapse).
        """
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

        # The page sometimes points the form at identitym-tcb.* which Akamai
        # answers with 403 on POST; the identity-tcb.* host accepts the same form.
        action = action.replace("//identitym-tcb.", "//identity-tcb.")

        q = parse_qs(urlparse(action).query)
        # Keep every query param Keycloak put on the action URL (session_code,
        # execution, client_id, tab_id, client_data, ...), otherwise it answers 403.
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
                "access_token qua POST /api/token"
            )

        poll_url = find_form_action(html)
        if not poll_url:
            raise AuthError(
                "Không có bước xác nhận trên app — kiểm tra lại tài khoản/mật khẩu "
                "hoặc Techcombank đã đổi flow đăng nhập"
            )

        if poll_url.startswith("/"):
            poll_url = IDENTITY_BASE + poll_url

        # Poll until the user confirms in the Techcombank app.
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


# ======================================================================
# FastAPI service
# ======================================================================

"""Techcombank transaction-history API.

Endpoints:
  POST /api/login/start        {username, password}      -> loginId
  GET  /api/login/status/{id}                            -> pending/success/error
  POST /api/login              {username, password}      -> blocking login (waits for app confirm)
  POST /api/token              {accessToken, name?}      -> store a token copied from the browser
  GET  /api/accounts                                     -> list accounts
  GET  /api/transactions?account=&from=YYYY-MM-DD&to=&size=
  POST /api/transactions       {account?, fromDate?, toDate?, size?, name?}
"""

import json
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field


# --------------------------------------------------------------------------
# Config / token store
# --------------------------------------------------------------------------

DATA_DIR = Path(os.getenv("TCB_DATA_DIR") or (Path(__file__).resolve().parent / "data"))
TOKEN_FILE = DATA_DIR / "tokens.json"
_store_lock = threading.Lock()

API_KEY = os.getenv("API_KEY", "").strip()


def _load_store() -> dict:
    try:
        with open(TOKEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("sessions"), dict):
            return data
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        pass
    return {"sessions": {}}


def _save_store(store: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_FILE.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(store, f, ensure_ascii=False, indent=2)
    os.replace(tmp, TOKEN_FILE)


def _token_expires_at(token_data: dict) -> float:
    try:
        expires_in = float(token_data.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0
    if expires_in <= 0:
        # Techcombank tokens usually live ~15 minutes; refresh early.
        expires_in = 300
    return time.time() + max(expires_in - 60, 30)


def _apply_token(sess: dict, token_data: dict) -> None:
    sess["access_token"] = token_data["access_token"]
    if token_data.get("refresh_token"):
        sess["refresh_token"] = token_data["refresh_token"]
    if token_data.get("id_token"):
        sess["id_token"] = token_data["id_token"]
    sess["expires_at"] = _token_expires_at(token_data)
    sess["updated_at"] = int(time.time())


def _save_session(name: str, username: str | None, token_data: dict) -> None:
    with _store_lock:
        store = _load_store()
        sess = store["sessions"].get(name) or {}
        sess["username"] = username or sess.get("username") or name
        _apply_token(sess, token_data)
        store["sessions"][name] = sess
        _save_store(store)


# --------------------------------------------------------------------------
# Error helpers
# --------------------------------------------------------------------------

def ok(payload: dict) -> JSONResponse:
    return JSONResponse(payload)


def err(message: str, status_code: int = 400, extra: Optional[dict] = None) -> JSONResponse:
    body = {"status": "error", "message": message}
    if extra:
        body.update(extra)
    return JSONResponse(body, status_code=status_code)


# --------------------------------------------------------------------------
# App
# --------------------------------------------------------------------------

app = FastAPI(title="Techcombank Transaction API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def api_key_guard(request: Request, call_next):
    if API_KEY and request.url.path.startswith("/api/"):
        key = request.headers.get("x-api-key") or request.query_params.get("api_key")
        if key != API_KEY:
            return JSONResponse({"status": "error", "message": "API key không đúng"}, status_code=401)
    return await call_next(request)


@app.get("/")
def root():
    return {"service": "techcombank-api", "status": "ok", "docs": "/docs"}


@app.get("/health")
def health():
    return {"status": "ok", "time": int(time.time())}


# --------------------------------------------------------------------------
# Login
# --------------------------------------------------------------------------

class LoginBody(BaseModel):
    username: str
    password: str
    name: Optional[str] = None       # session name, defaults to username
    poll_timeout: int = 180          # seconds to wait for the app confirmation


_login_tasks: dict[str, dict] = {}
_login_tasks_lock = threading.Lock()


def _login_worker(login_id: str, body: LoginBody) -> None:
    client = TechcombankClient()
    try:
        token = client.login(body.username, body.password, poll_timeout=body.poll_timeout)
        name = body.name or body.username
        _save_session(name, body.username, token)
        with _login_tasks_lock:
            _login_tasks[login_id] = {
                "status": "success",
                "message": "Đăng nhập thành công",
                "name": name,
                "updatedAt": int(time.time()),
            }
    except Exception as exc:  # noqa: BLE001
        with _login_tasks_lock:
            _login_tasks[login_id] = {
                "status": "error",
                "message": str(exc),
                "updatedAt": int(time.time()),
            }


def _start_login(body: LoginBody) -> str:
    login_id = secrets.token_urlsafe(12)
    with _login_tasks_lock:
        _login_tasks[login_id] = {"status": "pending", "message": "Đang đăng nhập...", "updatedAt": int(time.time())}
    t = threading.Thread(target=_login_worker, args=(login_id, body), daemon=True)
    t.start()
    return login_id


@app.post("/api/login/start")
def api_login_start(body: LoginBody):
    login_id = _start_login(body)
    return {
        "status": "pending",
        "loginId": login_id,
        "message": "Đã gửi yêu cầu đăng nhập. Mở app Techcombank và bấm xác nhận trong vòng "
                   f"{body.poll_timeout}s. Sau đó gọi GET /api/login/status/{login_id}",
    }


@app.get("/api/login/status/{login_id}")
def api_login_status(login_id: str):
    with _login_tasks_lock:
        task = _login_tasks.get(login_id)
    if not task:
        return err("Không tìm thấy phiên đăng nhập", 404)
    return task


@app.post("/api/login")
def api_login(body: LoginBody):
    """Blocking variant: waits until the user confirms on the app or timeout."""
    login_id = _start_login(body)
    deadline = time.time() + body.poll_timeout + 30
    while time.time() < deadline:
        time.sleep(0.5)
        with _login_tasks_lock:
            task = _login_tasks.get(login_id)
        if task and task.get("status") != "pending":
            if task["status"] == "success":
                return task
            return err(task.get("message") or "Đăng nhập thất bại", 400)
    return err("Hết thời gian chờ đăng nhập", 408)


class TokenBody(BaseModel):
    accessToken: str
    refreshToken: Optional[str] = None
    name: Optional[str] = None


@app.post("/api/token")
def api_set_token(body: TokenBody):
    token = (body.accessToken or "").strip()
    if len(token) < 20:
        return err("accessToken không hợp lệ")
    name = body.name or "default"
    now = time.time()
    sess = {
        "access_token": token,
        "refresh_token": (body.refreshToken or "").strip() or None,
        "expires_at": now + 900,
        "updated_at": int(now),
        "username": name,
    }
    with _store_lock:
        store = _load_store()
        store["sessions"][name] = sess
        _save_store(store)
    return {"status": "success", "message": "Đã lưu token", "name": name}


# --------------------------------------------------------------------------
# Token selection / refresh
# --------------------------------------------------------------------------

def _resolve_session_name(name: Optional[str]) -> Optional[str]:
    store = _load_store()
    sessions = store.get("sessions") or {}
    if not sessions:
        return None
    if name:
        return name if name in sessions else None
    if "default" in sessions:
        return "default"
    return next(iter(sessions))


def _call_with_token(name: Optional[str], fn):
    """Run fn(client, token), refreshing the token when needed."""
    client = TechcombankClient()
    sname = _resolve_session_name(name)
    if not sname:
        raise AuthError("Chưa có token. Gọi POST /api/login hoặc POST /api/token trước.")

    store = _load_store()
    sess = store["sessions"][sname]

    def _maybe_refresh(force: bool = False) -> None:
        expired = float(sess.get("expires_at") or 0) <= time.time()
        if (force or expired) and sess.get("refresh_token"):
            new_token = client.refresh(sess["refresh_token"])
            _apply_token(sess, new_token)
            with _store_lock:
                st = _load_store()
                cur = st["sessions"].get(sname) or sess
                cur.update(sess)
                st["sessions"][sname] = cur
                _save_store(st)

    _maybe_refresh(force=False)
    try:
        return fn(client, sess["access_token"])
    except AuthError:
        _maybe_refresh(force=True)
        return fn(client, sess["access_token"])


# --------------------------------------------------------------------------
# Accounts
# --------------------------------------------------------------------------

@app.get("/api/accounts")
def api_accounts(name: Optional[str] = None):
    try:
        arrangements = _call_with_token(name, lambda c, t: c.get_arrangements(t))
    except AuthError as exc:
        return err(str(exc), 401)
    except TechcombankError as exc:
        return err(str(exc), 502)

    accounts = []
    for a in arrangements:
        accounts.append(
            {
                "id": a.get("id"),
                "accountNumber": a.get("number") or a.get("BBAN"),
                "name": a.get("name"),
                "accountHolderName": a.get("accountHolderName"),
                "currency": a.get("currency"),
                "productTypeName": a.get("productTypeName"),
                "balance": a.get("balance") if a.get("balance") is not None else a.get("bookedBalance"),
            }
        )
    return {"status": "success", "message": "Thành công", "accounts": accounts}


# --------------------------------------------------------------------------
# Transactions
# --------------------------------------------------------------------------

def _parse_ymd(value: Optional[str], default):
    if not value:
        return default
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise ValueError("Ngày sai định dạng, cần YYYY-MM-DD")


def _fetch_transactions(
    account: Optional[str],
    from_date: Optional[str],
    to_date: Optional[str],
    size: int,
    name: Optional[str],
):
    today = datetime.now(tz=VN_TZ).date()
    try:
        d_from = _parse_ymd(from_date, today - timedelta(days=6))
        d_to = _parse_ymd(to_date, today)
    except ValueError as exc:
        return err(str(exc), 400)
    if d_from > d_to:
        return err("fromDate phải nhỏ hơn hoặc bằng toDate", 400)

    size = max(1, min(int(size or 100), 1000))
    q_from = (d_from - timedelta(days=1)).isoformat()
    q_to = (d_to + timedelta(days=2)).isoformat()

    try:
        arrangements = _call_with_token(name, lambda c, t: c.get_arrangements(t))
    except AuthError as exc:
        return err(str(exc), 401)
    except TechcombankError as exc:
        return err(str(exc), 502)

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
            return err(f"Không tìm thấy tài khoản {account} trong danh sách tài khoản", 404)

    page_size = min(size, 200)
    raw: list[dict] = []
    page = 0
    try:
        while len(raw) < size and page < 20:
            batch = _call_with_token(
                name,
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
    except AuthError as exc:
        return err(str(exc), 401)
    except TechcombankError as exc:
        return err(str(exc), 502)

    out: list[dict] = []
    for tx in raw:
        dt = tx_datetime(tx)
        if dt and not (d_from <= dt.date() <= d_to):
            continue
        out.append(map_transaction(tx))
        if len(out) >= size:
            break

    return {"status": "success", "message": "Thành công", "transactions": out}


@app.get("/api/transactions")
def api_transactions_get(
    account: Optional[str] = Query(default=None),
    from_date: Optional[str] = Query(default=None, alias="from"),
    to_date: Optional[str] = Query(default=None, alias="to"),
    fromDate: Optional[str] = Query(default=None),
    toDate: Optional[str] = Query(default=None),
    size: int = 100,
    name: Optional[str] = None,
):
    from_q = from_date or fromDate
    to_q = to_date or toDate
    return _fetch_transactions(account, from_q, to_q, size, name)


class TxBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    account: Optional[str] = None
    accountNumber: Optional[str] = None
    fromDate: Optional[str] = None
    toDate: Optional[str] = None
    from_: Optional[str] = Field(default=None, alias="from")
    to: Optional[str] = None
    size: int = 100
    name: Optional[str] = None


@app.post("/api/transactions")
def api_transactions_post(body: TxBody):
    account = body.account or body.accountNumber
    from_q = body.fromDate or body.from_
    to_q = body.toDate or body.to
    return _fetch_transactions(account, from_q, to_q, body.size, body.name)


# --------------------------------------------------------------------------
# Entrypoint
# --------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, log_level="info")
