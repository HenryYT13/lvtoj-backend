# LVTOJ Docker Judge Worker (qua Tailscale)

## 1. Chạy Docker Judge trên máy chủ chấm bài (cùng mạng Tailscale)
```bash
cd judge-worker
export JUDGE_API_TOKEN="your-secret-token"
docker compose up -d --build
```

## 2. Kết nối từ backend `prod` qua Tailscale
Thêm vào `/home/ttd/lvtoj-backend/.env` trên `prod`:
```env
JUDGE_SERVER_URL=http://<TAILSCALE_IP_CUA_MAY_CHAM>:9000
JUDGE_API_TOKEN=your-secret-token
RANKING_ENABLED=true
```
Sau đó khởi động lại backend:
```bash
sudo systemctl restart lvtoj-backend.service
```
