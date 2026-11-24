# LVTOJ Backend (FastAPI + SQLAlchemy + PocketBase Sync)

Hệ thống Backend API hiệu năng cao cho nền tảng chấm bài trực tuyến **LVT Online Judge (LVTOJ)**. Được tối ưu hoá để chạy mượt mà trên VPS tài nguyên khiêm tốn (1 vCore / 1 GB RAM) bằng cách kết hợp cơ sở dữ liệu SQLite chế độ WAL (tốc độ cao, backup cục bộ) và đồng bộ thời gian thực hai chiều với PocketBase.

---

## 🛠️ Công nghệ sử dụng

- **Framework:** Python FastAPI (ASGI) + Uvicorn
- **Database:** SQLite (chế độ Write-Ahead Logging `WAL`, cache 8MB) + SQLAlchemy 2.0 ORM
- **PocketBase Sync:** Đồng bộ dữ liệu hai chiều thời gian thực với PocketBase (`pb_sync.py`, `pb_client.py`)
- **Authentication:** JWT (JSON Web Tokens) với kiểm tra phiên đơn (Single-Session Token `jti`)
- **Push & Notifications:** VAPID Web Push (`pywebpush`), Discord Bot & Webhook (`discord_notify.py`), thông báo nội bộ hệ thống
- **Testing:** Pytest + HTTPX

---

## 📂 Cấu trúc thư mục

```
backend/
├── app/
│   ├── main.py                  # Khởi tạo FastAPI, middleware CORS, migrations tự động
│   ├── database.py              # Engine SQLite WAL, SessionLocal, base model
│   ├── models.py                # Định nghĩa bảng SQLAlchemy (User, Problem, Exam, Contest,...)
│   ├── schemas.py               # Pydantic schemas cho dữ liệu request / response
│   ├── auth.py                  # JWT, mã hoá mật khẩu, phân quyền role, kiểm tra phiên đơn
│   ├── pb_client.py             # Client REST giao tiếp với PocketBase
│   ├── pb_sync.py               # SQLAlchemy hooks (before_flush, after_commit) & hydrator
│   ├── notify_service.py        # Logic phát thông báo hệ thống và VAPID push
│   ├── subtask_service.py       # Phân tích subtask tự động từ đề bài và chia test
│   ├── discord_notify.py        # Gửi thông báo nộp bài / vi phạm tới Discord
│   ├── config.py                # Đọc biến môi trường (.env)
│   └── routers/
│       ├── auth.py              # Đăng ký, đăng nhập, đổi mật khẩu, quản lý phiên
│       ├── problems.py          # CRUD bài tập, tag, phân subtask, vote độ khó, ghi chú
│       ├── exams.py             # Thư viện đề thi, import PDF/DOCX qua OCR/AI
│       ├── contests.py          # Kỳ thi trực tuyến, bảo mật mật khẩu, chống gian lận
│       ├── submissions.py       # Nộp bài, chấm điểm subtask, rejudge, so sánh code
│       ├── playground.py        # Runner thực thi code tự do (Python, C++14..26)
│       ├── notifications.py     # API thông báo hệ thống, VAPID push, xóa thông báo
│       ├── comments.py          # Bình luận dưới đề bài (có duyệt)
│       └── backup.py            # Sao lưu và phục hồi CSDL
├── tests/                       # Bộ kiểm thử tự động pytest
├── requirements.txt             # Danh sách thư viện Python
├── seed.py                      # Tạo dữ liệu mẫu ban đầu
└── lvtoj-backend.service        # Systemd service file chạy trên production
```

---

## ⚙️ Cài đặt & Chạy cục bộ (Local Development)

### Yêu cầu
- Python 3.9+
- pip & virtualenv

### Các bước thực hiện

```bash
cd backend

# 1. Tạo và kích hoạt môi trường ảo
python3 -m venv .venv
source .venv/bin/activate

# 2. Cài đặt các thư viện phụ thuộc
pip install -r requirements.txt

# 3. Tạo file cấu hình môi trường
cp .env.example .env
# Chỉnh sửa .env nếu cần (JWT_SECRET, POCKETBASE_URL,...)

# 4. Tạo dữ liệu khởi tạo (tuỳ chọn)
python seed.py

# 5. Chạy server phát triển
uvicorn app.main:app --reload --port 8000
```

- **Tài liệu Swagger API:** Truy cập [http://localhost:8000/docs](http://localhost:8000/docs)
- **Tài khoản quản trị mặc định:**
  - Username: `admin`
  - Password: `admin123`

---

## 🧪 Kiểm thử (Testing)

Trước khi commit bất kỳ thay đổi nào lên backend, luôn chạy bộ test tự động:

```bash
cd backend
PYTHONPATH=. .venv/bin/pytest -q
```

---

## 🚀 Quy trình Deploy lên Production

Hệ thống backend được quản lý bởi `systemd` trên VPS Production:

```bash
ssh prod 'cd /home/ttd/lvtoj-backend && git pull origin main && sudo systemctl restart lvtoj-backend.service && sudo systemctl is-active lvtoj-backend.service'
```

### Lưu ý quan trọng khi sửa đổi dữ liệu trực tiếp:
Khi viết script chỉnh sửa trực tiếp các bảng `User`, `Problem`, `Exam`, `Contest`, `Notification` trên server `prod`, luôn đính kèm bộ lắng nghe PocketBase:
```python
from app.database import SessionLocal
from app.pb_sync import attach_pb_listeners

attach_pb_listeners(SessionLocal)
with SessionLocal() as db:
    # Thực hiện thay đổi tại đây...
    db.commit()
```
để đảm bảo dữ liệu luôn được đồng bộ chính xác sang PocketBase.
