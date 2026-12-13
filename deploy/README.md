# Chạy Freqtrade 24/7 trên Binance + thông báo Telegram

Thư mục này chứa mọi thứ để chạy bot liên tục bằng Docker:

| File | Nội dung |
|---|---|
| `docker-compose.yml` | Chạy bot, tự khởi động lại khi lỗi/reboot, xoay vòng log |
| `.env.example` | Mẫu biến môi trường (API key Binance, Telegram, giới hạn rủi ro) |
| `user_data/config.json` | Cấu hình bot, **không chứa secret** |
| `user_data/strategies/SafeSampleStrategy.py` | Strategy mẫu + các lớp bảo vệ (protections) |

> ⚠️ Mặc định bot chạy **dry-run** (giao dịch giả lập, không đặt lệnh thật). Strategy mẫu chỉ để kiểm tra hệ thống chạy đúng, **không phải** chiến lược đã được chứng minh có lãi.

## Mặc định về rủi ro

- Spot, chỉ mua lên (không margin/futures, không đòn bẩy), cặp `/USDT`.
- `STAKE_AMOUNT=20` USDT mỗi lệnh, `MAX_OPEN_TRADES=3` → tối đa 60 USDT đang vào lệnh.
- Stoploss cứng -8%, đặt luôn trên sàn Binance (`stoploss_on_exchange`), nên vẫn có hiệu lực nếu bot bị tắt.
- Protections: nghỉ 30 phút sau mỗi lệnh trên cùng cặp; 3 lần dính stoploss trong 6h → dừng toàn bộ 6h; drawdown > 10% trong 48h → dừng 12h; cặp lỗ 2 lệnh liên tiếp → khoá cặp đó 12h.
- Danh sách cặp: top 20 theo volume, lọc bỏ coin mới niêm yết, spread cao, stablecoin, token đòn bẩy.

## 1. Chuẩn bị

### Telegram
1. Nhắn `@BotFather` → `/newbot` → lấy **token**.
2. Nhắn `@userinfobot` → lấy **chat id** của anh.
3. Nhắn `/start` cho bot vừa tạo (bắt buộc, nếu không bot không gửi tin được).

### Binance API key (chỉ cần khi chạy thật)
1. Binance → **API Management** → tạo key loại *System generated*.
2. Quyền: chỉ bật **Enable Reading** và **Enable Spot & Margin Trading**.
3. **Không bật Enable Withdrawals.**
4. Chọn **Restrict access to trusted IPs only** và nhập IP của VPS.

### VPS
- 1 vCPU, 1–2 GB RAM, Ubuntu 22.04/24.04 là đủ (khoảng 5–6 USD/tháng: Hetzner, Vultr, DigitalOcean, Contabo...).
- Chọn vùng gần sàn như Tokyo, Singapore hoặc Frankfurt. **Không dùng vùng Mỹ**: Binance.com chặn IP Mỹ.

## 2. Cài đặt trên VPS

```bash
# Docker
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER && newgrp docker

# Code
git clone https://github.com/truonglehcm/freqtrade.git
cd freqtrade/deploy

# Secrets
cp .env.example .env
chmod 600 .env
nano .env      # điền TELEGRAM_TOKEN, TELEGRAM_CHAT_ID (BINANCE_* có thể để trống khi dry-run)

# Chạy
docker compose up -d
docker compose logs -f     # Ctrl+C để thoát xem log, bot vẫn chạy
```

Nếu đúng, Telegram sẽ nhận tin *"Bot started"* trong vòng 1 phút. Bot tự chạy lại khi VPS khởi động lại (`restart: unless-stopped`).

### Lệnh Telegram hay dùng
`/status` lệnh đang mở · `/profit` tổng lãi/lỗ · `/daily` theo ngày · `/balance` số dư · `/performance` theo cặp · `/stop` dừng vào lệnh mới · `/start` chạy lại · `/forceexit <id|all>` đóng lệnh · `/help`.

## 3. Chuyển sang giao dịch thật

Chỉ làm sau khi đã chạy dry-run ít nhất 1–2 tuần và kết quả chấp nhận được.

1. Điền `BINANCE_API_KEY`, `BINANCE_API_SECRET` vào `.env`.
2. Đổi `DRY_RUN=false`. Kiểm tra lại `STAKE_AMOUNT` và `MAX_OPEN_TRADES` theo số vốn anh chấp nhận mất.
3. Database dry-run và live nên tách riêng:
   ```bash
   docker compose down
   mv user_data/tradesv3.sqlite user_data/tradesv3.dryrun.sqlite
   docker compose up -d
   ```
4. Tin nhắn khởi động trên Telegram phải ghi rõ chế độ **live** (không còn dry-run).

Muốn tắt khẩn cấp: gửi `/stopentry` hoặc `/stop` trên Telegram, hoặc `docker compose down` (stoploss trên sàn vẫn giữ).

## 4. Vận hành

```bash
docker compose pull && docker compose up -d   # cập nhật Freqtrade
docker compose restart                         # sau khi sửa config.json
docker compose logs --tail 200                 # xem log
cp user_data/tradesv3.sqlite ~/backup-$(date +%F).sqlite   # sao lưu lịch sử lệnh
```

### Backtest trước khi đổi strategy
```bash
docker compose run --rm freqtrade download-data --config /freqtrade/user_data/config.json \
  --pairs BTC/USDT ETH/USDT SOL/USDT --timeframes 5m --timerange 20250101-
docker compose run --rm freqtrade backtesting --config /freqtrade/user_data/config.json \
  --strategy SafeSampleStrategy --timerange 20250101- --pairs BTC/USDT ETH/USDT SOL/USDT
```

### FreqUI (giao diện web, tuỳ chọn)
Bỏ comment các dòng `FREQTRADE__API_SERVER__*` trong `.env` (tạo mật khẩu bằng `openssl rand -hex 32`), `docker compose up -d`, rồi từ máy anh mở tunnel:
```bash
ssh -L 8080:127.0.0.1:8080 user@IP_VPS
```
và vào http://127.0.0.1:8080. Cổng chỉ mở trên localhost của VPS, không lộ ra internet.

## 5. Chạy trên máy của anh (không thuê VPS)

Cài Docker Desktop, làm giống bước 2 trong thư mục `deploy`. Lưu ý: máy phải bật 24/7, không ngủ, mạng ổn định, và IP nhà thường thay đổi nên khó whitelist IP trên Binance. VPS vẫn là lựa chọn tốt hơn cho chạy thật.

## Bảo mật

- Không commit `.env` (đã có trong `.gitignore`). Không gửi API key qua chat.
- Key Binance: tắt rút tiền, giới hạn IP.
- VPS: đăng nhập SSH bằng key, tắt đăng nhập mật khẩu, bật `ufw` chỉ mở cổng 22.
