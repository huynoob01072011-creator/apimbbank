#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MBBank API — bản gộp all-in-one (1 file duy nhất).

Gồm:
  * Lõi API: captcha (OCR + tự thử lại), mã hoá AES-256-GCM + TOTP, login,
    verify-biometric, số dư, lịch sử giao dịch, service token, loyalty.
  * CLI: add / list / remove / balance / history / captcha / probe / ui
  * Giao diện web (chạy local): thêm - xoá tài khoản, xem số dư, xem lịch sử,
    test captcha.  Mở bằng:  python main.py ui

Cài đặt:
    python3 -m pip install -r requirements.txt

Dùng nhanh:
    python main.py add                      # thêm tài khoản (hỏi từng bước)
    python main.py list                     # xem danh sách tài khoản đã lưu
    python main.py balance                  # số dư tài khoản mặc định
    python main.py balance --account TK1    # số dư tài khoản có label/id TK1
    python main.py history --from 20/12/2026 --to 25/12/2026
    python main.py ui                       # mở giao diện web http://127.0.0.1:8686
    python main.py probe                    # kiểm tra endpoint còn sống không

Tài khoản được lưu tại accounts.json (cùng thư mục với main.py).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import io
import json
import os
import struct
import sys
import threading
import time
import typing
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import requests

BASE_URL = "https://online.mbbank.com.vn"

# Endpoint
URL_CAPTCHA = BASE_URL + "/api/retail-internetbankingms/getCaptchaImage"
URL_LOGIN = BASE_URL + "/api/retail_web/internetbanking/v2.0/doLogin"
URL_VERIFY_BIOMETRIC = BASE_URL + "/api/retail-go-ekycms/v1.0/verify-biometric-nfc-transaction"
URL_BALANCE = BASE_URL + "/api/retail-accountms/accountms/getBalance"
URL_HISTORY = BASE_URL + "/api/retail-transactionms/transactionms/get-account-transaction-history"
URL_SERVICE_TOKEN = BASE_URL + "/api/retail_web/common/getServiceToken"
URL_LOYALTY = BASE_URL + "/api/retail_web/loyalty/getBalanceLoyalty"

FPR = "c7a1beebb9400375bb187daa33de9659"

HEADERS_DEFAULT = {
    "Cache-Control": "max-age=0",
    "Accept": "application/json, text/plain, */*",
    "Authorization": "Basic RU1CUkVUQUlMV0VCOlNEMjM0ZGZnMzQlI0BGR0AzNHNmc2RmNDU4NDNm",
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
    ),
    "Origin": BASE_URL,
    "Referer": BASE_URL + "/",
    "App": "MB_WEB",
    "Sec-Ch-Ua": '"Not.A/Brand";v="8", "Chromium";v="134", "Google Chrome";v="134"',
    "Sec-Ch-Ua-Mobile": "?0",
    "Sec-Ch-Ua-Platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


# --------------------------------------------------------------------------
# Lỗi
# --------------------------------------------------------------------------
class MBBankError(Exception):
    """Lỗi trả về từ API MB (có responseCode + message)."""

    def __init__(self, payload: typing.Any):
        self.payload = payload
        if isinstance(payload, dict):
            self.code = payload.get("responseCode") or payload.get("code")
            self.message = payload.get("message") or payload.get("desc") or str(payload)
        else:
            self.code = None
            self.message = str(payload)
        super().__init__(f"[{self.code}] {self.message}")


class CaptchaError(Exception):
    pass


class CryptoVerifyError(Exception):
    """HTTP 428 — server đòi lớp xác minh crypto/thiết bị."""


# --------------------------------------------------------------------------
# Mã hoá AES-256-GCM + TOTP
# --------------------------------------------------------------------------
class NativeCrypto:
    """AES-256-GCM + TOTP (8 số, chu kỳ 30 giây) giống bản app/web dùng."""

    TOTP_KEY = bytes.fromhex("77f567425cc9064fc899dc35ad1d912481565a8b9273fcc2216d245d403e6fab")
    TOTP_PERIOD = 30
    TOTP_DIGITS = 8

    def totp(self) -> bytes:
        counter = int(time.time() // self.TOTP_PERIOD)
        msg = struct.pack(">Q", counter)
        digest = hmac.new(self.TOTP_KEY, msg, hashlib.sha256).digest()
        offset = digest[-1] & 0x0F
        code = (
            ((digest[offset] & 0x7F) << 24)
            | (digest[offset + 1] << 16)
            | (digest[offset + 2] << 8)
            | digest[offset + 3]
        )
        return str(code % 10 ** self.TOTP_DIGITS).zfill(self.TOTP_DIGITS).encode()

    def encrypt(self, data: dict) -> str:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        raw_content = json.dumps(data).encode("utf-8")
        random_prefix = os.urandom(12)
        random_suffix = os.urandom(12)
        nonce = os.urandom(12)
        key = random_prefix + self.totp() + random_suffix

        cipher = AESGCM(key)
        encrypted_content = cipher.encrypt(nonce, raw_content, None)
        sha1_tail = hashlib.sha1(raw_content).digest()

        raw = random_prefix + random_suffix + nonce + encrypted_content + sha1_tail
        return base64.b64encode(raw).decode("ascii")


# --------------------------------------------------------------------------
# Giải captcha
# --------------------------------------------------------------------------
class CaptchaSolver:
    """
    Giải captcha ảnh của MB.

    backend:
      - "auto" (mặc định): thử mb-capcha-ocr -> ddddocr -> manual
      - "mb-capcha-ocr": model ONNX của thedtvn/mbbank-capcha-ocr
      - "ddddocr": fallback
      - "manual": lưu captcha.png, nhập tay qua terminal
    """

    def __init__(self, backend: str = "auto", model_path: typing.Optional[str] = None):
        self.backend = backend
        self.model_path = model_path
        self._impl = None
        self._active = None

    def _load(self):
        if self._impl is not None:
            return
        order = ["mb-capcha-ocr", "ddddocr", "manual"] if self.backend == "auto" else [self.backend]
        last_err: typing.Optional[Exception] = None
        for name in order:
            try:
                if name == "mb-capcha-ocr":
                    from mb_capcha_ocr import OcrModel

                    self._impl = OcrModel(self.model_path) if self.model_path else OcrModel()
                elif name == "ddddocr":
                    import ddddocr

                    self._impl = ddddocr.DdddOcr(show_ad=False)
                elif name == "manual":
                    self._impl = True
                else:
                    raise ValueError(f"backend không hỗ trợ: {name}")
                self._active = name
                return
            except Exception as e:  # noqa: BLE001
                last_err = e
                continue
        raise RuntimeError(f"Không load được bộ giải captcha nào: {last_err}")

    def solve(self, image_bytes: bytes) -> str:
        self._load()
        if self._active == "mb-capcha-ocr":
            from PIL import Image

            img = Image.open(io.BytesIO(image_bytes))
            return str(self._impl.predict(img)).strip()
        if self._active == "ddddocr":
            return str(self._impl.classification(image_bytes)).strip()
        path = "captcha.png"
        with open(path, "wb") as fh:
            fh.write(image_bytes)
        print(f"[manual] Đã lưu ảnh captcha vào {path} — nhập chuỗi captcha:")
        return input("captcha> ").strip()


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------
class MBClient:
    def __init__(
        self,
        username: str,
        password: str,
        *,
        timeout: float = 30.0,
        proxy: typing.Optional[str] = None,
        retries: int = 30,
        solver: typing.Optional[CaptchaSolver] = None,
    ):
        self.username = username.strip()
        self.password = password
        self.timeout = timeout
        self.retries = retries
        self.solver = solver or CaptchaSolver()

        self.session = requests.Session()
        if proxy:
            self.session.proxies = {"http": proxy, "https": proxy}

        self.crypto = NativeCrypto()
        self.device_id = "abi2jojr-mbib-0000-0000-" + self._now()
        self.session_id: typing.Optional[str] = None
        self.userinfo: typing.Optional[dict] = None

    @staticmethod
    def _now() -> str:
        now = dt.datetime.now()
        micro = int(now.strftime("%f")[:2])
        return now.strftime("%Y%m%d%H%M") + f"{micro:02d}"

    def _headers(self, rid: str) -> dict:
        h = dict(HEADERS_DEFAULT)
        h["X-Request-Id"] = rid
        h["RefNo"] = rid
        h["DeviceId"] = self.device_id
        return h

    def get_captcha_image(self) -> bytes:
        rid = f"{self.username}-{self._now()}"
        payload = {"sessionId": "", "refNo": rid, "deviceIdCommon": self.device_id}
        r = self.session.post(
            URL_CAPTCHA, headers=self._headers(rid), json=payload, timeout=self.timeout
        )
        if r.status_code == 428:
            raise CryptoVerifyError(r.text[:300])
        r.raise_for_status()
        data = r.json()
        image = data.get("imageString")
        if not image:
            raise MBBankError(data.get("result") or data)
        return base64.b64decode(image)

    def login(self, captcha_text: str) -> None:
        rid = f"{self.username}-{self._now()}"
        payload = {
            "userId": self.username,
            "password": hashlib.md5(self.password.encode()).hexdigest(),
            "captcha": captcha_text,
            "sessionId": "",
            "refNo": rid,
            "deviceIdCommon": self.device_id,
            "ibAuthen2faString": FPR,
        }
        enc = self.crypto.encrypt(payload)
        r = self.session.post(
            URL_LOGIN, headers=self._headers(rid), json={"dataEnc": enc}, timeout=self.timeout
        )
        if r.status_code == 428:
            raise CryptoVerifyError(r.text[:300])
        r.raise_for_status()
        data = r.json()
        result = data.get("result") or {}
        if not result.get("ok"):
            raise MBBankError(result or data)

        self.session_id = data.get("sessionId")
        self.userinfo = data
        self._verify_biometric()

    def _verify_biometric(self) -> None:
        self._req(URL_VERIFY_BIOMETRIC)

    def _authenticate(self) -> None:
        last_err: typing.Optional[Exception] = None
        for _attempt in range(1, self.retries + 1):
            self.session_id = None
            self.userinfo = None
            try:
                img = self.get_captcha_image()
                text = self.solver.solve(img)
                self.login(text)
                return
            except MBBankError as e:
                if e.code == "GW283":  # captcha sai -> lấy ảnh mới
                    last_err = e
                    continue
                raise
        raise CaptchaError(f"Thử captcha quá {self.retries} lần vẫn sai (lỗi cuối: {last_err})")

    def _req(self, url: str, payload: typing.Optional[dict] = None, encrypt: bool = False) -> dict:
        payload = dict(payload or {})
        while True:
            if self.session_id is None:
                self._authenticate()

            rid = f"{self.username}-{self._now()}"
            body = {
                "sessionId": self.session_id or "",
                "refNo": rid,
                "deviceIdCommon": self.device_id,
            }
            body.update(payload)

            if encrypt:
                body = {"dataEnc": self.crypto.encrypt(body)}

            r = self.session.post(url, headers=self._headers(rid), json=body, timeout=self.timeout)
            if r.status_code == 428:
                raise CryptoVerifyError(r.text[:300])
            r.raise_for_status()
            data = r.json()

            result = data.get("result")
            if result is None:
                self.get_balance()
            elif result.get("ok") or result.get("result"):
                data.pop("result", None)
                return data
            elif result.get("responseCode") == "GW200":
                self.session_id = None  # session hết hạn -> login lại
            else:
                raise MBBankError(result)

    # -- nghiệp vụ ---------------------------------------------------------
    def get_balance(self) -> dict:
        return self._req(URL_BALANCE)

    def get_transaction_history(
        self,
        from_date: dt.datetime,
        to_date: dt.datetime,
        account_no: typing.Optional[str] = None,
    ) -> dict:
        payload = {
            "accountNo": account_no or self.username,
            "fromDate": from_date.strftime("%d/%m/%Y"),
            "toDate": to_date.strftime("%d/%m/%Y"),
        }
        return self._req(URL_HISTORY, payload)

    def get_service_token(self) -> dict:
        return self._req(URL_SERVICE_TOKEN)

    def get_balance_loyalty(self) -> dict:
        return self._req(URL_LOYALTY)


# --------------------------------------------------------------------------
# Lưu tài khoản
# --------------------------------------------------------------------------
ACCOUNTS_FILE = os.environ.get("MB_ACCOUNTS") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "accounts.json"
)


class AccountStore:
    """Danh sách tài khoản lưu trong accounts.json (cùng thư mục main.py)."""

    def __init__(self, path: str = ACCOUNTS_FILE):
        self.path = path
        self.lock = threading.RLock()
        self._data: typing.Optional[list] = None

    def _load(self) -> list:
        if self._data is None:
            if os.path.exists(self.path):
                try:
                    with open(self.path, "r", encoding="utf-8") as fh:
                        self._data = json.load(fh)
                except Exception:  # noqa: BLE001
                    self._data = []
            else:
                self._data = []
        return self._data

    def _save(self) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def all(self) -> list:
        with self.lock:
            return list(self._load())

    def find(self, key: str) -> typing.Optional[dict]:
        key_l = (key or "").strip().lower()
        with self.lock:
            for a in self._load():
                if a["id"].lower() == key_l or a.get("label", "").strip().lower() == key_l \
                        or a["username"].lower() == key_l:
                    return dict(a)
        return None

    def add(
        self,
        username: str,
        password: str,
        label: str = "",
        proxy: str = "",
    ) -> dict:
        username = username.strip()
        if not username or not password:
            raise ValueError("Thiếu userid hoặc mật khẩu")
        with self.lock:
            data = self._load()
            for a in data:
                if a["username"] == username:
                    # cập nhật tài khoản đã có
                    a["password"] = password
                    if label:
                        a["label"] = label.strip()
                    a["proxy"] = (proxy or "").strip()
                    self._save()
                    return dict(a)
            acc = {
                "id": uuid.uuid4().hex[:8],
                "label": (label or "").strip() or username,
                "username": username,
                "password": password,
                "proxy": (proxy or "").strip(),
                "added_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            data.append(acc)
            self._save()
            return dict(acc)

    def remove(self, key: str) -> bool:
        key_l = (key or "").strip().lower()
        with self.lock:
            data = self._load()
            for i, a in enumerate(data):
                if a["id"].lower() == key_l or a.get("label", "").strip().lower() == key_l \
                        or a["username"].lower() == key_l:
                    data.pop(i)
                    self._save()
                    return True
        return False

    def default(self) -> typing.Optional[dict]:
        data = self.all()
        return dict(data[0]) if data else None


def public_view(acc: dict) -> dict:
    """Bản để hiển thị: che bớt mật khẩu."""
    out = dict(acc)
    pw = out.get("password") or ""
    out["password"] = (pw[:2] + "*" * max(0, len(pw) - 2)) if pw else ""
    return out


STORE = AccountStore()

# cache client theo id tài khoản (dùng lại session đã login)
_CLIENTS: typing.Dict[str, MBClient] = {}
_CLIENTS_LOCK = threading.Lock()


def build_solver(backend: str = "auto") -> CaptchaSolver:
    return CaptchaSolver(backend=backend)


def get_client(acc: dict, backend: str = "auto", retries: int = 10) -> MBClient:
    key = acc["id"]
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(key)
        if client is None or client.password != acc["password"]:
            client = MBClient(
                acc["username"],
                acc["password"],
                proxy=acc.get("proxy") or None,
                retries=retries,
                solver=build_solver(backend),
            )
            _CLIENTS[key] = client
    return client


def drop_client(acc_id: str) -> None:
    with _CLIENTS_LOCK:
        _CLIENTS.pop(acc_id, None)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def _resolve_account(key: typing.Optional[str]) -> dict:
    if key:
        acc = STORE.find(key)
        if not acc:
            sys.exit(f"Không tìm thấy tài khoản '{key}'. Xem danh sách: python main.py list")
        return acc
    acc = STORE.default()
    if not acc:
        sys.exit("Chưa có tài khoản nào. Thêm trước: python main.py add")
    return acc


def cmd_add(args) -> None:
    if args.user and args.password:
        user, pw = args.user, args.password
        label = args.label or ""
        proxy = args.proxy or ""
    else:
        print("Thêm tài khoản MB Bank")
        label = input(f"Nhãn gợi nhớ [{args.label or ''}]: ").strip() or (args.label or "")
        default_user = args.user or ""
        user = input(f"Số điện thoại / userid{' [' + default_user + ']' if default_user else ''}: ").strip() or default_user
        pw = args.password or input("Mật khẩu Internet Banking (gõ sẽ hiện): ").strip()
        proxy = input(f"Proxy (tuỳ chọn){' [' + args.proxy + ']' if args.proxy else ''}: ").strip() or (args.proxy or "")
    acc = STORE.add(user, pw, label=label, proxy=proxy)
    print(f"Đã lưu: {acc['label']} | user={acc['username']} | id={acc['id']}")


def cmd_list(args) -> None:
    data = STORE.all()
    if not data:
        print("Chưa có tài khoản nào. Thêm: python main.py add")
        return
    print(f"{'ID':<10} {'NHÃN':<18} {'USERID':<16} {'MẬT KHẨU':<10} THÊM LÚC")
    for a in data:
        v = public_view(a)
        print(f"{a['id']:<10} {a['label'][:18]:<18} {a['username']:<16} {v['password']:<10} {a['added_at']}")


def cmd_remove(args) -> None:
    acc = STORE.find(args.account)
    if acc and STORE.remove(args.account):
        drop_client(acc["id"])
        print(f"Đã xoá: {args.account}")
    else:
        print(f"Không tìm thấy: {args.account}")


def cmd_balance(args) -> None:
    acc = _resolve_account(args.account)
    mb = get_client(acc, backend=args.captcha_backend, retries=args.retries)
    data = mb.get_balance()
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_history(args) -> None:
    acc = _resolve_account(args.account)
    f = dt.datetime.strptime(args.from_date, "%d/%m/%Y")
    t = dt.datetime.strptime(args.to_date, "%d/%m/%Y")
    mb = get_client(acc, backend=args.captcha_backend, retries=args.retries)
    data = mb.get_transaction_history(f, t, account_no=args.account_no)
    print(json.dumps(data, ensure_ascii=False, indent=2))


def cmd_captcha(args) -> None:
    acc = _resolve_account(args.account) if args.account else {"username": "probe", "password": "probe", "id": "_probe", "proxy": ""}
    mb = MBClient(acc["username"], acc["password"], proxy=acc.get("proxy") or None,
                  solver=build_solver(args.captcha_backend))
    img = mb.get_captcha_image()
    with open("captcha.png", "wb") as fh:
        fh.write(img)
    text = mb.solver.solve(img)
    print(f"Đã lưu captcha.png | OCR đọc được: {text!r}")


def cmd_probe(args) -> None:
    mb = MBClient("probe", "probe")
    try:
        img = mb.get_captcha_image()
        print(f"OK: endpoint captcha còn sống, nhận {len(img)} bytes ảnh")
    except Exception as e:  # noqa: BLE001
        print(f"FAIL: {type(e).__name__}: {str(e)[:300]}")


# --------------------------------------------------------------------------
# Web UI
# --------------------------------------------------------------------------
PAGE_HTML = r"""<!doctype html>
<html lang="vi">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MB Bank API — Quản lý tài khoản</title>
<style>
  :root{
    --bg:#0a1420; --bg2:#0f1e2e; --card:#122436; --line:#1e3a52;
    --txt:#e8f1f8; --dim:#8ba9c2; --accent:#00c2ff; --accent2:#00e6a0; --danger:#ff5d6c;
  }
  *{box-sizing:border-box}
  body{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,Arial,sans-serif;
       background:radial-gradient(1200px 600px at 20% -10%,#123149 0%,var(--bg) 55%);
       color:var(--txt);min-height:100vh}
  header{padding:28px 20px 10px;text-align:center}
  header h1{margin:0;font-size:26px;letter-spacing:.2px}
  header h1 span{color:var(--accent)}
  header p{color:var(--dim);margin:8px 0 0;font-size:14px}
  main{max-width:880px;margin:0 auto;padding:16px 16px 64px}
  .card{background:linear-gradient(180deg,var(--card),var(--bg2));border:1px solid var(--line);
        border-radius:16px;padding:20px;margin-top:18px;box-shadow:0 10px 30px rgba(0,0,0,.25)}
  h2{font-size:17px;margin:0 0 14px;display:flex;align-items:center;gap:8px}
  /* form thêm tài khoản */
  form.add{display:grid;grid-template-columns:1fr 1fr;gap:10px}
  form.add .full{grid-column:1 / -1}
  input{width:100%;background:#0b1a28;border:1px solid var(--line);border-radius:10px;
        color:var(--txt);padding:11px 12px;font-size:14px;outline:none;transition:.15s}
  input:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(0,194,255,.15)}
  button{cursor:pointer;border:none;border-radius:10px;padding:11px 16px;font-size:14px;font-weight:600;
         background:linear-gradient(90deg,var(--accent),var(--accent2));color:#06202b;transition:.15s}
  button:hover{filter:brightness(1.08)} button:active{transform:translateY(1px)}
  button.ghost{background:transparent;border:1px solid var(--line);color:var(--txt)}
  button.ghost:hover{border-color:var(--accent)}
  button.danger{background:transparent;border:1px solid rgba(255,93,108,.45);color:var(--danger)}
  button.small{padding:7px 12px;font-size:13px}
  .hint{color:var(--dim);font-size:12.5px;margin:10px 0 0}
  .acc{display:flex;flex-wrap:wrap;gap:12px;justify-content:space-between;align-items:center;
       border:1px solid var(--line);border-radius:12px;padding:14px;margin-top:10px;background:#0e1f2f}
  .acc .who{display:flex;flex-direction:column;gap:3px;min-width:200px}
  .acc .who b{font-size:15px}
  .acc .who small{color:var(--dim)}
  .acc .ops{display:flex;gap:8px;flex-wrap:wrap}
  .res{margin-top:10px;background:#081521;border:1px solid var(--line);border-radius:10px;padding:12px}
  .res pre{margin:0;white-space:pre-wrap;word-break:break-word;font-size:12.5px;max-height:340px;overflow:auto;color:#bfe3f5}
  .res .status{font-size:12.5px;color:var(--dim);margin-bottom:6px}
  .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px}
  .row input{width:auto;flex:1 1 140px}
  .toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%) translateY(80px);opacity:0;
         background:#0c2537;border:1px solid var(--accent);color:var(--txt);padding:10px 16px;border-radius:10px;
         font-size:13.5px;transition:.25s;z-index:50}
  .toast.show{transform:translateX(-50%) translateY(0);opacity:1}
  .empty{color:var(--dim);text-align:center;padding:18px 0;font-size:14px}
  @media(max-width:560px){form.add{grid-template-columns:1fr}}
</style>
</head>
<body>
<header>
  <h1>MB Bank <span>API</span></h1>
  <p>Quản lý tài khoản &amp; tra cứu số dư / lịch sử giao dịch</p>
</header>
<main>

  <section class="card">
    <h2>Thêm tài khoản</h2>
    <form class="add" id="addForm" autocomplete="off">
      <input class="full" name="label" placeholder="Nhãn gợi nhớ (vd: TK chính, TK phụ...)">
      <input class="full" name="username" required placeholder="Số điện thoại / userid Internet Banking">
      <input class="full" name="password" type="password" required placeholder="Mật khẩu Internet Banking">
      <input class="full" name="proxy" placeholder="Proxy (tuỳ chọn) — vd http://user:pass@host:port">
      <button class="full" type="submit">Lưu tài khoản</button>
    </form>
    <p class="hint">Tài khoản lưu trong file <code>accounts.json</code> trên chính máy bạn. Lưu cùng userid thì sẽ cập nhật mật khẩu cũ.</p>
  </section>

  <section class="card">
    <h2>Danh sách tài khoản</h2>
    <div id="list"><div class="empty">Đang tải...</div></div>
  </section>

  <section class="card">
    <h2>Kiểm tra nhanh</h2>
    <div class="row">
      <button class="ghost small" onclick="probe()">Test endpoint captcha</button>
    </div>
    <div id="probeRes" class="res" style="display:none"><div class="status"></div><pre></pre></div>
  </section>

</main>
<div class="toast" id="toast"></div>

<script>
const $ = (s, r=document) => r.querySelector(s);
function toast(msg, ok=true){
  const t = $('#toast');
  t.textContent = msg;
  t.style.borderColor = ok ? '#00c2ff' : '#ff5d6c';
  t.classList.add('show');
  clearTimeout(toast._t);
  toast._t = setTimeout(()=>t.classList.remove('show'), 2600);
}
function esc(s){
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function todayStr(offsetDays){
  const d = new Date(Date.now() + (offsetDays||0)*86400000);
  const p = n => String(n).padStart(2,'0');
  return `${p(d.getDate())}/${p(d.getMonth()+1)}/${d.getFullYear()}`;
}

async function api(url, opts={}){
  const res = await fetch(url, Object.assign({headers:{'Content-Type':'application/json'}}, opts));
  const data = await res.json().catch(()=>({ok:false, error:'Phản hồi không hợp lệ'}));
  return data;
}

async function loadAccounts(){
  const data = await api('/api/accounts');
  const list = $('#list');
  if (!data.accounts || !data.accounts.length){
    list.innerHTML = '<div class="empty">Chưa có tài khoản nào. Thêm ở khung trên.</div>';
    return;
  }
  list.innerHTML = '';
  data.accounts.forEach(acc => {
    const el = document.createElement('div');
    el.className = 'acc';
    el.innerHTML = `
      <div class="who">
        <b>${esc(acc.label)}</b>
        <small>${esc(acc.username)} · mk: ${esc(acc.password)} · thêm ${esc(acc.added_at)}</small>
      </div>
      <div class="ops">
        <button class="small" onclick="getBalance('${acc.id}', this)">Số dư</button>
        <button class="ghost small" onclick="toggleHistory('${acc.id}', this)">Lịch sử GD</button>
        <button class="danger small" onclick="removeAcc('${acc.id}')">Xoá</button>
      </div>
      <div class="res" id="res-${acc.id}" style="display:none;width:100%">
        <div class="status"></div>
        <div class="row hist-row" style="display:none">
          <input id="from-${acc.id}" value="${todayStr(-30)}" placeholder="dd/mm/yyyy">
          <input id="to-${acc.id}" value="${todayStr(0)}" placeholder="dd/mm/yyyy">
          <button class="small" onclick="getHistory('${acc.id}', this)">Xem lịch sử</button>
        </div>
        <pre></pre>
      </div>`;
    list.appendChild(el);
  });
}

function showRes(id, status, body, loading=false){
  const box = $('#res-' + id);
  box.style.display = 'block';
  box.querySelector('.status').textContent = status;
  if (loading){ box.querySelector('pre').textContent = 'Đang xử lý... (có thể mất vài giây do giải captcha)'; }
  else if (body !== undefined) { box.querySelector('pre').textContent = typeof body === 'string' ? body : JSON.stringify(body, null, 2); }
}

async function getBalance(id, btn){
  btn.disabled = true;
  showRes(id, 'Đang đăng nhập & lấy số dư...', undefined, true);
  try {
    const data = await api(`/api/accounts/${id}/balance`, {method:'POST', body:'{}'});
    if (data.ok) showRes(id, 'Số dư:', data.data);
    else showRes(id, 'Lỗi: ' + (data.error || 'không rõ'), '');
  } catch(e){ showRes(id, 'Lỗi kết nối: ' + e.message, ''); }
  btn.disabled = false;
}

function toggleHistory(id){
  const box = $('#res-' + id);
  const show = box.style.display === 'none' || box.querySelector('.hist-row').style.display === 'none';
  box.style.display = 'block';
  box.querySelector('.hist-row').style.display = show ? 'flex' : 'none';
  if (show) showRes(id, 'Nhập khoảng ngày rồi bấm Xem lịch sử', '');
}

async function getHistory(id, btn){
  const from = $('#from-' + id).value.trim();
  const to = $('#to-' + id).value.trim();
  btn.disabled = true;
  showRes(id, `Đang lấy lịch sử ${from} → ${to}...`, undefined, true);
  try {
    const data = await api(`/api/accounts/${id}/history`, {method:'POST', body: JSON.stringify({from, to})});
    if (data.ok) showRes(id, 'Lịch sử giao dịch:', data.data);
    else showRes(id, 'Lỗi: ' + (data.error || 'không rõ'), '');
  } catch(e){ showRes(id, 'Lỗi kết nối: ' + e.message, ''); }
  btn.disabled = false;
}

async function removeAcc(id){
  if (!confirm('Xoá tài khoản này khỏi danh sách?')) return;
  const data = await api(`/api/accounts/${id}`, {method:'DELETE'});
  if (data.ok){ toast('Đã xoá'); loadAccounts(); }
  else toast(data.error || 'Không xoá được', false);
}

$('#addForm').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.target;
  const body = {
    label: f.label.value.trim(),
    username: f.username.value.trim(),
    password: f.password.value,
    proxy: f.proxy.value.trim(),
  };
  if (!body.username || !body.password){ toast('Nhập đủ userid và mật khẩu', false); return; }
  const data = await api('/api/accounts', {method:'POST', body: JSON.stringify(body)});
  if (data.ok){
    toast('Đã lưu tài khoản: ' + data.account.label);
    f.reset();
    loadAccounts();
  } else toast(data.error || 'Lưu thất bại', false);
});

async function probe(){
  const box = $('#probeRes');
  box.style.display = 'block';
  box.querySelector('.status').textContent = 'Đang kiểm tra endpoint...';
  box.querySelector('pre').textContent = '...';
  const data = await api('/api/probe', {method:'POST', body:'{}'});
  box.querySelector('.status').textContent = data.ok ? 'Endpoint ổn:' : 'Có lỗi:';
  box.querySelector('pre').textContent = typeof data.data === 'string' ? data.data : JSON.stringify(data, null, 2);
}

loadAccounts();
</script>
</body>
</html>
"""


def _json_ok(data: typing.Any) -> dict:
    return {"ok": True, "data": data}


def _json_err(msg: str) -> dict:
    return {"ok": False, "error": msg}


class UIHandler(BaseHTTPRequestHandler):
    server_version = "MBBankUI/1.0"

    def log_message(self, fmt, *args):  # tắt log rác
        pass

    # -- helpers -----------------------------------------------------------
    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj: typing.Any):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            raw = self.rfile.read(min(n, 1024 * 1024))
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            return {}

    # -- routes ------------------------------------------------------------
    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/healthz" or path == "/health":
            self._json(200, {"ok": True})
            return
        if path == "/api/accounts":
            self._json(200, {"ok": True, "accounts": [public_view(a) for a in STORE.all()]})
            return
        self._json(404, _json_err("Không tìm thấy đường dẫn"))

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        parts = [p for p in path.split("/") if p]

        if path == "/api/accounts":
            body = self._read_json()
            try:
                acc = STORE.add(
                    body.get("username", ""),
                    body.get("password", ""),
                    label=body.get("label", ""),
                    proxy=body.get("proxy", ""),
                )
                self._json(200, {"ok": True, "account": public_view(acc)})
            except Exception as e:  # noqa: BLE001
                self._json(400, _json_err(str(e)))
            return

        if path == "/api/probe":
            try:
                img = MBClient("probe", "probe").get_captcha_image()
                self._json(200, {"ok": True, "data": f"Endpoint captcha còn sống — nhận {len(img)} bytes ảnh."})
            except Exception as e:  # noqa: BLE001
                self._json(200, {"ok": False, "error": f"{type(e).__name__}: {str(e)[:300]}"})
            return

        # /api/accounts/<id>/<action>
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "accounts":
            acc_id, action = parts[2], parts[3]
            acc = STORE.find(acc_id)
            if not acc:
                self._json(404, _json_err("Không tìm thấy tài khoản"))
                return
            body = self._read_json()
            try:
                if action == "balance":
                    mb = get_client(acc, backend="auto", retries=10)
                    data = mb.get_balance()
                    self._json(200, _json_ok(data))
                    return
                if action == "history":
                    try:
                        f = dt.datetime.strptime(body.get("from", ""), "%d/%m/%Y")
                        t = dt.datetime.strptime(body.get("to", ""), "%d/%m/%Y")
                    except ValueError:
                        self._json(400, _json_err("Ngày phải theo dạng dd/mm/yyyy"))
                        return
                    mb = get_client(acc, backend="auto", retries=10)
                    data = mb.get_transaction_history(f, t)
                    self._json(200, _json_ok(data))
                    return
            except Exception as e:  # noqa: BLE001
                drop_client(acc_id)
                self._json(200, _json_err(f"{type(e).__name__}: {str(e)[:400]}"))
                return

        self._json(404, _json_err("Không tìm thấy đường dẫn"))

    def do_DELETE(self):  # noqa: N802
        path = urlparse(self.path).path
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "accounts":
            acc = STORE.find(parts[2])
            if acc:
                STORE.remove(parts[2])
                drop_client(acc["id"])
                self._json(200, {"ok": True})
            else:
                self._json(404, _json_err("Không tìm thấy tài khoản"))
            return
        self._json(404, _json_err("Không tìm thấy đường dẫn"))


def cmd_ui(args) -> None:
    env_port = os.environ.get("PORT")
    host = args.host or os.environ.get("HOST") or ("0.0.0.0" if env_port else "127.0.0.1")
    port = args.port or int(env_port or 8686)
    srv = ThreadingHTTPServer((host, port), UIHandler)
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}"
    print(f"Giao diện chạy tại: {url}")
    print(f"Đang lắng nghe trên {host}:{port}")
    print("Nhấn Ctrl+C để tắt.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã tắt giao diện.")
    finally:
        srv.server_close()


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="main.py",
        description="MBBank API all-in-one — CLI + giao diện web quản lý tài khoản",
    )
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--retries", type=int, default=10, help="số lần thử captcha tối đa")
    p.add_argument(
        "--captcha-backend",
        default="auto",
        choices=["auto", "mb-capcha-ocr", "ddddocr", "manual"],
    )

    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("ui", help="mở giao diện web thêm/quản lý tài khoản")
    s.add_argument("--host", default=None, help="mặc định 127.0.0.1 (có PORT thì 0.0.0.0)")
    s.add_argument("--port", type=int, default=None, help="mặc định 8686 hoặc $PORT")
    s.set_defaults(func=cmd_ui)

    s = sub.add_parser("add", help="thêm tài khoản")
    s.add_argument("--label", default=None, help="nhãn gợi nhớ")
    s.add_argument("--user", default=None, help="số điện thoại / userid")
    s.add_argument("--password", default=None)
    s.add_argument("--proxy", default=None)
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("list", help="xem danh sách tài khoản đã lưu")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("remove", help="xoá tài khoản")
    s.add_argument("account", help="id / nhãn / userid")
    s.set_defaults(func=cmd_remove)

    s = sub.add_parser("balance", help="số dư")
    s.add_argument("--account", default=None, help="id / nhãn / userid (mặc định tài khoản đầu)")
    s.set_defaults(func=cmd_balance)

    s = sub.add_parser("history", help="lịch sử giao dịch")
    s.add_argument("--from", dest="from_date", required=True, help="dd/mm/yyyy")
    s.add_argument("--to", dest="to_date", required=True, help="dd/mm/yyyy")
    s.add_argument("--account", default=None, help="id / nhãn / userid")
    s.add_argument("--account-no", default=None, help="số tài khoản cần xem (nếu khác userid)")
    s.set_defaults(func=cmd_history)

    s = sub.add_parser("captcha", help="tải + giải thử 1 captcha, in text")
    s.add_argument("--account", default=None)
    s.set_defaults(func=cmd_captcha)

    s = sub.add_parser("probe", help="check endpoint còn sống không")
    s.set_defaults(func=cmd_probe)

    return p


def main() -> None:
    p = build_parser()
    argv = sys.argv[1:]
    if not argv:
        # Chạy không kèm lệnh (vd. Render: `python main.py`) -> mở web UI
        argv = ["ui"]
    args = p.parse_args(argv)
    if not hasattr(args, "func"):
        args = p.parse_args(["ui"])
    args.func(args)


if __name__ == "__main__":
    main()
