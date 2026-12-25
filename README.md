# Techcombank Transaction API

API lấy lịch sử giao dịch (LSGD) Techcombank, trả JSON đúng format:

```json
{
  "status": "success",
  "message": "Thành công",
  "transactions": [
    {
      "transactionID": "FT26359095190007",
      "amount": "4000",
      "description": "CUSTOMER CHUYEN TIEN ...",
      "transactionDate": "25/12/2026 23:20:02",
      "type": "OUT"
    }
  ]
}
```

Dữ liệu lấy trực tiếp từ onlinebanking.techcombank.com.vn bằng chính tài khoản của bạn
(đăng nhập OIDC + xác nhận trên app Techcombank, sau đó gọi API giao dịch bằng Bearer token).

## 1. Cài đặt và chạy

```bash
pip install -r requirements.txt
python main.py            # mặc định cổng 8000, hoặc đặt biến PORT
```

Mở http://localhost:8000/docs để xem Swagger UI.

Biến môi trường (tuỳ chọn):

| Biến | Ý nghĩa |
|---|---|
| `PORT` | Cổng chạy service (mặc định 8000) |
| `API_KEY` | Nếu đặt, mọi request `/api/*` phải gửi header `X-API-Key: <giá trị>` |
| `TCB_DATA_DIR` | Thư mục lưu `tokens.json` (mặc định `./data`) |

## 2. Đăng nhập / lấy token

### Cách A — đăng nhập qua API (cần xác nhận trên app Techcombank)

```bash
# Bắt đầu đăng nhập
curl -X POST http://localhost:8000/api/login/start \
  -H "Content-Type: application/json" \
  -d '{"username":"TÊN_ĐĂNG_NHẬP","password":"MẬT_KHẨU"}'
# -> {"status":"pending","loginId":"...","message":"..."}

# Mở app Techcombank trên điện thoại, bấm xác nhận yêu cầu đăng nhập
# Kiểm tra trạng thái:
curl http://localhost:8000/api/login/status/<loginId>
# -> {"status":"success","message":"Đăng nhập thành công","name":"..."}
```

Có thể dùng bản chặn (chờ tối đa `poll_timeout` giây, mặc định 180):

```bash
curl -X POST http://localhost:8000/api/login \
  -H "Content-Type: application/json" \
  -d '{"username":"...","password":"...","poll_timeout":180}'
```

Token được lưu vào `data/tokens.json` và tự refresh khi hết hạn.

### Cách B — dán access_token lấy từ trình duyệt (không cần OOB)

1. Đăng nhập https://onlinebanking.techcombank.com.vn
2. F12 → Console, chạy: `copy(sessionStorage.getItem('access_token'))`
3. Gửi vào API:

```bash
curl -X POST http://localhost:8000/api/token \
  -H "Content-Type: application/json" \
  -d '{"accessToken":"<token vừa copy>"}'
```

Token này sống ngắn (~15 phút). Hết hạn thì lấy lại token mới hoặc dùng cách A (có refresh token).

## 3. Gọi API

### Danh sách tài khoản

```bash
curl http://localhost:8000/api/accounts
```

```json
{"status":"success","message":"Thành công","accounts":[
  {"id":"<arrangementId>","accountNumber":"1907...","name":"...","currency":"VND","balance":...}
]}
```

### Lịch sử giao dịch

```bash
curl "http://localhost:8000/api/transactions?account=1907xxxxxxx&from=2026-12-25&to=2026-12-25&size=100"
```

hoặc POST:

```bash
curl -X POST http://localhost:8000/api/transactions \
  -H "Content-Type: application/json" \
  -d '{"account":"1907xxxxxxx","fromDate":"2026-12-25","toDate":"2026-12-25","size":100}'
```

Tham số:

| Tham số | Ý nghĩa |
|---|---|
| `account` | Số tài khoản (bỏ trống = lấy tất cả tài khoản) |
| `from` / `to` | `YYYY-MM-DD`, mặc định 7 ngày gần nhất tính tới hôm nay |
| `size` | Số giao dịch tối đa (mặc định 100, tối đa 1000) |
| `name` | Tên phiên token (nếu lưu nhiều tài khoản) |

Kết quả đúng format mẫu, sắp xếp mới nhất trước.

Lỗi trả về:

```json
{"status":"error","message":"Token hết hạn hoặc không hợp lệ"}
```

## 4. Deploy Render

- Build command: `pip install -r requirements.txt`
- Start command: `python main.py` (hoặc `uvicorn main:app --host 0.0.0.0 --port $PORT`)
- Filesystem Render free là tạm thời → `data/tokens.json` mất khi restart/redeploy.
  Nếu muốn giữ token lâu dài: gắn Render Disk mount vào `/data`, đặt `TCB_DATA_DIR=/data`,
  và nên đặt thêm `API_KEY` để không ai gọi bừa.

## 5. Lưu ý

- Nếu `/api/login` báo `chưa đăng ký thiết bị` (Techcombank trả trang `login.notregisterdevice`)
  thì dùng **Cách B**: đăng nhập bằng trình duyệt, copy `access_token` trong sessionStorage
  rồi gửi qua `POST /api/token` — cách này không phụ thuộc bước xác nhận OOB.
- Cần tài khoản Techcombank đang dùng Internet Banking và app để xác nhận đăng nhập.
- Techcombank có thể đổi luồng đăng nhập / endpoint bất cứ lúc nào; phần đổi token nằm trong
  `main.py` (hàm `login`, `refresh`), phần gọi API nằm ở `get_arrangements` / `get_transactions`.
- Token chỉ dùng cho tài khoản của chính bạn; không chia sẻ service công khai khi chưa đặt `API_KEY`.
