# Sunwin API – Lịch sử phiên tất cả các bàn

Công cụ đăng nhập bằng tài khoản Sunwin rồi lấy **lịch sử phiên (session history)** của mọi bàn
(phiênId, kết quả `resultRaw`, thời gian, kết quả đã giải mã TÀI/XỈU…).

## Cài đặt

```bash
pip install websockets
```

## 1. Dùng dòng lệnh

```bash
# Lấy tất cả các bàn (in JSON ra màn hình)
python sunwin_api.py --user HuyDaiXuSunWin --pass <mật_khẩu> --all

# Chỉ 1 bàn + giới hạn số phiên gần nhất
python sunwin_api.py --user HuyDaiXuSunWin --pass <mật_khẩu> --table 305 --limit 50

# Ghi ra file
python sunwin_api.py --user HuyDaiXuSunWin --pass <mật_khẩu> --all --out history.json
```

Có thể dùng biến môi trường thay cho `--user/--pass`:

```bash
SUNWIN_USER=... SUNWIN_PASS=... python sunwin_api.py --all
```

## 2. Chạy HTTP API server

```bash
python sunwin_api.py --user HuyDaiXuSunWin --pass <mật_khẩu> --serve 8080
```

Các endpoint:

| Method | Path | Mô tả |
|---|---|---|
| GET | `/tables` | Danh sách bàn + tableId |
| GET | `/history?table=305&limit=200` | Lịch sử phiên của 1 bàn |
| GET | `/all?limit=200` | Lịch sử phiên của tất cả các bàn |

Ví dụ:

```
http://localhost:8080/tables
http://localhost:8080/history?table=305&limit=100
http://localhost:8080/all?limit=100
```

Server có cache 10 giây để tránh mở WebSocket liên tục.

## 3. Dùng như module Python

```python
from sunwin_api import SunwinSession, get_history, get_all_history

s = SunwinSession("HuyDaiXuSunWin", "<mật_khẩu>").login()
data = get_all_history(s, limit=100)
print(data["305"]["sessions"][-1])
```

## Các bàn đang hỗ trợ

| tableId | Tên | Plugin |
|---|---|---|
| 305 | Tài Xỉu (livestream) | TaiXiuLivestreamPlugin |
| 306 | Xóc Đĩa (livestream) | ShakeDiskLivestreamPlugin |
| 311 | SicBo 88 (livestream) | Sicbo88Plugin |
| 316 | Baccarat (livestream) | BaccaratLivestreamPlugin |
| 317 | Xóc Đĩa Thủy Tinh | ShakeDiskGlassLivestreamPlugin |
| 504 | Baccarat 8 | Baccarat8LivestreamPlugin |

> Lưu ý: mỗi bàn trả tối đa 200 phiên gần nhất (server chỉ gửi tối đa 200).
> Có bàn đang bảo trì / chưa có dữ liệu thì `sessions` sẽ rỗng (`count: 0`).

## Kết quả trả về

```json
{
  "305": {
    "tableId": 305,
    "name": "Tài Xỉu",
    "plugin": "TaiXiuLivestreamPlugin",
    "currentSessionId": 2590199,
    "count": 2,
    "sessions": [
      {
        "sessionId": 2590198,
        "resultRaw": "344",
        "time": 1798259950558,
        "timeStr": "2026-12-26 11:39:10",
        "parsed": { "dice": [3, 4, 4], "sum": 11, "result": "TÀI" }
      }
    ]
  }
}
```

`parsed`:
- Bàn xúc xắc (Tài Xỉu / SicBo): `dice` 3 mặt, `sum`, `result` = TÀI (>=11) / XỈU (<=10)
- Bàn Xóc Đĩa: `raw` (số/chuỗi kết quả server trả)
- Baccarat: `raw` (dạng `PLAYER_CARDS-BANKER_CARDS`)

## Ghi chú kỹ thuật

- Đăng nhập: `POST https://api.azhkthg1.net/id` với `command: loginHash`,
  `hash = md5(username + password + platformId + deviceId + HSK)` (HSK mặc định `domaytimduocday`),
  `platformId = 2`, `brand = sun.win`.
- Kết nối WS: `wss://.../websocket?token=<wsToken>` → gửi gói login
  `[1,"Livestream",user,pass,{info,signature,pid:4,subi:true}]`
  → gửi subscribe `[6,"Livestream","<Plugin>",{"cmd":1950}]`
  → server trả về state có `htr` (lịch sử phiên) + `sessionId` hiện tại.
- Token hết hạn sau ~58 phút, code tự đăng nhập lại khi hết hạn.
