# Chạy Freqtrade 24/7 trên Binance Futures + thông báo Telegram

Thư mục này chứa mọi thứ để chạy bot liên tục bằng Docker:

| File | Nội dung |
|---|---|
| `docker-compose.yml` | Chạy bot, tự khởi động lại khi lỗi/reboot, xoay vòng log |
| `.env.example` | Mẫu biến môi trường (API key Binance, Telegram, giới hạn rủi ro) |
| `user_data/config.json` | Cấu hình bot, **không chứa secret** |
| `user_data/strategies/FlowStrategy.py` | Strategy mặc định: vào/thoát theo dòng tiền live |
| `user_data/strategies/SafeSampleStrategy.py` | Strategy kỹ thuật mẫu + đòn bẩy + các lớp bảo vệ (FlowStrategy kế thừa) |
| `user_data/tools/flowwatch.py` | Service đọc dòng tiền live (container `flow`) |
| `flow` / `flow.cmd` | Xem dòng tiền live |
| `bot` / `bot.cmd` | Lệnh để anh hoặc Claude xem trạng thái, vào/thoát lệnh qua REST API |
| `CLAUDE.md` | Quy tắc cho Claude khi điều khiển bot |
| `caddy/Caddyfile` | HTTPS + giới hạn IP cho API khi chạy trên VPS (tuỳ chọn) |

> ⚠️ Mặc định bot chạy **dry-run** (giao dịch giả lập, không đặt lệnh thật). Strategy mẫu chỉ để kiểm tra hệ thống chạy đúng, **không phải** chiến lược đã được chứng minh có lãi.

## Mặc định về rủi ro

- **Binance USDT-M Futures**, margin **isolated**, vào cả **long và short**.
- Chỉ 2 cặp: `BTW/USDT:USDT` và `GRVT/USDT:USDT` (cả hai đều là coin mới niêm yết, biến động rất mạnh).
- `STAKE_AMOUNT=20` USDT ký quỹ mỗi lệnh, `LEVERAGE=2` → vị thế 40 USDT mỗi lệnh. Strategy chặn đòn bẩy tối đa 3x.
- `MAX_OPEN_TRADES=2` → tối đa 40 USDT ký quỹ, 80 USDT vị thế.
- Stoploss -8% tính trên tiền ký quỹ: với 2x, giá đi ngược khoảng 4% là cắt lỗ. Lệnh stoploss đặt luôn trên sàn (`stoploss_on_exchange`), nên vẫn có hiệu lực nếu bot bị tắt. Mức này còn rất xa điểm thanh lý ở 2x.
- Futures có phí funding mỗi 8 giờ; bot tự tính vào lãi/lỗ.
- Protections: nghỉ 30 phút sau mỗi lệnh trên cùng cặp; 3 lần dính stoploss trong 6h → dừng toàn bộ 6h; drawdown > 10% trong 48h → dừng 12h; cặp lỗ 2 lệnh liên tiếp → khoá cặp đó 12h.
- Đổi cặp: sửa `pair_whitelist` trong `user_data/config.json` (định dạng `XXX/USDT:USDT`), rồi `docker compose restart`.

## Hai cách bot vào lệnh

1. **Tự động 24/7 theo dòng tiền**: `FlowStrategy` đọc dòng tiền live (xem mục dưới) mỗi 5 giây, tự vào và thoát lệnh.
2. **Anh + Claude**: anh hỏi Claude (Claude Desktop trên máy anh) phân tích, Claude xem trạng thái bot,
   nến và chỉ báo qua lệnh `./bot`, rồi vào hoặc thoát lệnh khi anh đồng ý. Khi chạy tiền thật,
   lệnh vào/thoát luôn cần anh xác nhận.

Hai cách chạy song song trên cùng một bot. Claude chỉ hoạt động khi anh mở chat; phần tự động không phụ thuộc Claude.

## Dòng tiền live (container `flow`)

Chạy song song với bot, chỉ dùng dữ liệu công khai của Binance Futures (không cần API key). Với mỗi cặp trong `pair_whitelist` nó theo dõi realtime:

| Dữ liệu | Ý nghĩa |
|---|---|
| CVD (mua chủ động − bán chủ động) | Ai đang chủ động đẩy giá |
| Lệnh cá voi (≥ `FLOW_WHALE_USD`) | Tiền lớn mua hay bán |
| Thanh lý long / short | Vị thế bị ép đóng (squeeze, flush) |
| Open interest và thay đổi 5m/15m/1h | Tiền mới vào hay rút ra khỏi hợp đồng |
| Funding, basis | Phe long hay short đang đông và trả phí |
| Tỷ lệ long/short (taker, toàn sàn, top trader) | Tâm lý vị thế |
| Lệch sổ lệnh trong ±2% | Bên nào đang chặn giá |

Từ đó tính **flow score** (−1 đến +1) và **trạng thái**:
`PUMP_NEW_LONGS` (giá tăng, OI tăng, mua chủ động), `SHORT_SQUEEZE`, `DISTRIBUTION` (giá tăng nhưng cá voi/taker đang bán, kiểu đội dev xả hàng), `DUMP_NEW_SHORTS`, `LONG_FLUSH`, `ACCUMULATION`, `NEUTRAL`.

- **Bot dùng nó**: chỉ long khi score ≥ `FLOW_ENTRY_SCORE` và không ở `DISTRIBUTION`/`LONG_FLUSH`/`DUMP_NEW_SHORTS`; chỉ short khi score ≤ −`FLOW_ENTRY_SCORE` và không ở `SHORT_SQUEEZE`/`PUMP_NEW_LONGS`/`ACCUMULATION`; không vào khi funding quá lệch, spread quá rộng hoặc dữ liệu cũ hơn 20 giây. Đang có lệnh mà dòng tiền đảo chiều thì thoát ngay (`flow_exit`), không chờ hết nến.
- **Telegram báo** khi OI đổi mạnh, thanh lý lớn, lệnh cá voi lớn, funding cực đoan, giá chạy mạnh trong 5 phút, hoặc trạng thái đổi. Ngưỡng chỉnh trong `.env` (`FLOW_ALERT_*`).
- **Xem bằng lệnh**: `./flow`, `./flow GRVT`, `./flow BTW --history 60`. Claude dùng các lệnh này để phân tích khi anh hỏi.
- **Lịch sử** lưu mỗi phút ở `user_data/flow_data/history/`, sau này dùng làm dữ liệu cho FreqAI.

Giới hạn: đây là dòng tiền trên sàn (order flow), **chưa theo dõi ví on-chain** của đội dev. Các ngưỡng mặc định là ước lượng cho coin vốn hoá nhỏ; nên xem `./flow` vài ngày rồi chỉnh. Không backtest được vì chưa có lịch sử dòng tiền (bot chỉ vào lệnh khi chạy dry-run/live).

Kiểm tra code dòng tiền (không cần mạng):
```bash
docker compose run --rm --no-deps -v "$PWD/tests:/freqtrade/tests:ro" --entrypoint python flow /freqtrade/tests/test_flow.py
```

## Chạy trên máy anh trước, lên VPS chỉ cần đổi cờ

Cùng một `docker-compose.yml` cho cả hai nơi. Khác nhau chỉ ở file `.env`:

| Cờ trong `.env` | Máy anh (thử) | VPS (24/7) |
|---|---|---|
| `DRY_RUN` | `true` | `true` khi mới lên, `false` khi đã sẵn sàng chạy tiền thật |
| `COMPOSE_PROFILES` | để trống | để trống (dùng SSH tunnel), hoặc `https` để mở API qua HTTPS |
| `API_DOMAIN`, `API_ALLOWED_IPS` | để trống | chỉ cần khi `COMPOSE_PROFILES=https` |
| `BINANCE_API_*` | để trống khi dry-run | key đã giới hạn IP của VPS |

Database tự tách: dry-run ghi vào `user_data/tradesv3.dryrun.sqlite`, tiền thật ghi vào `user_data/tradesv3.sqlite`.

## 1. Chuẩn bị

### Telegram
1. Nhắn `@BotFather` → `/newbot` → lấy **token**.
2. Nhắn `@userinfobot` → lấy **chat id** của anh.
3. Nhắn `/start` cho bot vừa tạo (bắt buộc, nếu không bot không gửi tin được).

### Binance API key (chỉ cần khi chạy thật)
1. Binance → **API Management** → tạo key loại *System generated*.
2. Quyền: chỉ bật **Enable Reading** và **Enable Futures** (tài khoản phải mở Futures trước và chuyển USDT sang ví Futures).
3. **Không bật Enable Withdrawals.**
4. Chọn **Restrict access to trusted IPs only** và nhập IP của VPS.

### VPS
- 1 vCPU, 1–2 GB RAM, Ubuntu 22.04/24.04 là đủ (khoảng 5–6 USD/tháng: Hetzner, Vultr, DigitalOcean, Contabo...).
- Chọn vùng gần sàn như Tokyo, Singapore hoặc Frankfurt. **Không dùng vùng Mỹ**: Binance.com chặn IP Mỹ.

## 2a. Chạy thử trên máy anh

1. Cài [Docker Desktop](https://www.docker.com/products/docker-desktop/) (Windows/macOS) và Git.
2. Mở Terminal (Windows: PowerShell):
   ```bash
   git clone https://github.com/truonglehcm/freqtrade.git
   cd freqtrade/deploy
   cp .env.example .env        # Windows PowerShell: copy .env.example .env
   ```
3. Mở `.env`, điền `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, `API_PASSWORD` (chuỗi ngẫu nhiên) và
   `API_JWT_SECRET` (chuỗi ngẫu nhiên **ít nhất 32 ký tự**). Tạo nhanh: `openssl rand -hex 32`.
4. `docker compose up -d`. Telegram sẽ báo *"Bot started"* trong vòng 1 phút.
5. Kiểm tra: `./flow` (dòng tiền, có số sau khoảng 1 phút), `./bot status` (Windows PowerShell: `.\bot status`). FreqUI: mở http://127.0.0.1:8080, đăng nhập bằng `API_USERNAME` / `API_PASSWORD`.

### Để Claude điều khiển bot trên máy anh
Trong Claude Desktop, cho Claude truy cập thư mục `freqtrade/deploy` (Remote Control hoặc chia sẻ thư mục).
Claude đọc `CLAUDE.md` rồi dùng `./bot` để xem trạng thái, phân tích nến, và vào/thoát lệnh khi anh bảo.
Ví dụ anh nhắn: *"xem bot đang có lệnh nào, phân tích ETH/USDT, nếu đẹp thì vào 20 USDT"*.

## 2b. Lên VPS 24/7

```bash
# Docker
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER && newgrp docker

# Code
git clone https://github.com/truonglehcm/freqtrade.git
cd freqtrade/deploy

# Secrets: chép nội dung .env từ máy anh sang (hoặc tạo lại), rồi khoá quyền
nano .env
chmod 600 .env

# Chạy
docker compose up -d
docker compose logs -f     # Ctrl+C để thoát xem log, bot vẫn chạy
```

Nếu đúng, Telegram sẽ nhận tin *"Bot started"* trong vòng 1 phút. Bot tự chạy lại khi VPS khởi động lại (`restart: unless-stopped`).

### Claude làm việc với bot trên VPS
Cách an toàn nhất (khuyên dùng): Claude chạy lệnh qua SSH từ máy anh, API không mở ra internet:
```bash
ssh user@IP_VPS "cd freqtrade/deploy && ./bot status"
```

Muốn gọi API trực tiếp qua HTTPS (ví dụ xem FreqUI trên điện thoại):
1. Trỏ tên miền (A record) về IP VPS, mở cổng 80 và 443.
2. Trong `.env`: `COMPOSE_PROFILES=https`, `API_DOMAIN=bot.ten-mien-cua-anh.com`,
   `API_ALLOWED_IPS="IP_nha_anh IP_4G_cua_anh"`.
3. `docker compose up -d`. Caddy tự lấy chứng chỉ HTTPS; IP không nằm trong danh sách nhận lỗi 403.

### Lệnh Telegram hay dùng
`/status` lệnh đang mở · `/profit` tổng lãi/lỗ · `/daily` theo ngày · `/balance` số dư · `/performance` theo cặp · `/stopentry` dừng vào lệnh mới · `/stop` dừng bot · `/start` chạy lại · `/forcelong GRVT/USDT:USDT` · `/forceshort GRVT/USDT:USDT` vào lệnh · `/forceexit <id|all>` đóng lệnh · `/help`.

## 3. Chuyển sang giao dịch thật

Chỉ làm sau khi đã chạy dry-run ít nhất 1–2 tuần và kết quả chấp nhận được.

1. Điền `BINANCE_API_KEY`, `BINANCE_API_SECRET` vào `.env`.
2. Đổi `DRY_RUN=false`. Kiểm tra lại `STAKE_AMOUNT`, `MAX_OPEN_TRADES` và `LEVERAGE` theo số vốn anh chấp nhận mất.
3. `docker compose up -d`. Lịch sử dry-run giữ nguyên trong `tradesv3.dryrun.sqlite`, lệnh thật ghi vào `tradesv3.sqlite`.
4. Tin nhắn khởi động trên Telegram phải ghi rõ chế độ **live** (không còn dry-run).

Muốn tắt khẩn cấp: gửi `/stopentry` hoặc `/stop` trên Telegram, hoặc `docker compose down` (stoploss trên sàn vẫn giữ).

## 4. Vận hành

```bash
docker compose pull && docker compose up -d   # cập nhật Freqtrade
docker compose restart                         # sau khi sửa config.json
docker compose logs --tail 200                 # xem log
cp user_data/tradesv3*.sqlite ~/   # sao lưu lịch sử lệnh
```

### Backtest trước khi đổi strategy
```bash
docker compose run --rm freqtrade download-data --config /freqtrade/user_data/config.json \
  --pairs BTW/USDT:USDT GRVT/USDT:USDT --timeframes 5m --trading-mode futures --timerange 20260801-
docker compose run --rm freqtrade backtesting --config /freqtrade/user_data/config.json \
  --strategy SafeSampleStrategy --timerange 20260801-   # FlowStrategy chưa backtest được
```

### FreqUI trên VPS qua SSH tunnel
Từ máy anh:
```bash
ssh -L 8080:127.0.0.1:8080 user@IP_VPS
```
và vào http://127.0.0.1:8080. Cổng chỉ mở trên localhost của VPS, không lộ ra internet.

## 5. Chạy lâu dài trên máy anh thay vì VPS?

Được, nhưng máy phải bật 24/7, không ngủ, mạng ổn định, và IP nhà thường thay đổi nên khó giới hạn IP cho key Binance. Với tiền thật, VPS vẫn tốt hơn.

## Bảo mật

- Không commit `.env` (đã có trong `.gitignore`). Không gửi API key qua chat.
- Key Binance: tắt rút tiền, giới hạn IP.
- VPS: đăng nhập SSH bằng key, tắt đăng nhập mật khẩu, bật `ufw` chỉ mở cổng 22.
