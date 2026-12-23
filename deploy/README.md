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
| `user_data/tools/chainwatch.py` | Service canh ví on-chain (container `chain`) |
| `user_data/chain_watch.json` | Contract của token, ví sàn, ví đội dev cần canh, pool DEX |
| `chain` / `chain.cmd` | Xem dòng token on-chain; `./chain scan` tìm ví đội dev |
| `user_data/tools/chainscan.py` | Quét lịch sử token, dựng cây ví nội bộ và cụm ví |
| `user_data/tools/notify.py` | Gửi Telegram và nhận xét của Claude (nếu có API key) |
| `monitor.Dockerfile` | Image cho `flow` và `chain` (image bot + thư viện `anthropic`) |
| `bot` / `bot.cmd` | Lệnh để anh hoặc Claude xem trạng thái, vào/thoát lệnh qua REST API |
| `CLAUDE.md` | Quy tắc cho Claude khi điều khiển bot |
| `caddy/Caddyfile` | HTTPS + giới hạn IP cho API khi chạy trên VPS (tuỳ chọn) |

> ⚠️ Mặc định bot chạy **dry-run** (giao dịch giả lập, không đặt lệnh thật). Strategy mẫu chỉ để kiểm tra hệ thống chạy đúng, **không phải** chiến lược đã được chứng minh có lãi.

## Mặc định về rủi ro

- **Binance USDT-M Futures**, margin **isolated**.
- **Strategy mặc định: `OverboughtShortStrategy`** (mục dưới). Strategy này chỉ vào lệnh short.
- 19 cặp altcoin: ETH, SOL, XRP, DOGE, BNB, ADA, LINK, AVAX, DOT, LTC, TRX, SUI, ARB, OP, NEAR, APT, ATOM, UNI, FIL. Đổi ở `user_data/config.json` → `pair_whitelist`, rồi `docker compose restart`. BTC không có trong danh sách vì Binance đòi lệnh tối thiểu 50 USDT, lớn hơn vị thế 40 USDT.
- `STAKE_AMOUNT=20` USDT ký quỹ mỗi lệnh, `LEVERAGE=2` → vị thế 40 USDT mỗi lệnh. Strategy chặn đòn bẩy tối đa 3x.
- `MAX_OPEN_TRADES=2` → tối đa 40 USDT ký quỹ, 80 USDT vị thế.
- Mỗi strategy tự đặt stoploss, và lệnh stoploss nằm luôn trên sàn (`stoploss_on_exchange`), nên vẫn có hiệu lực khi bot tắt.
  - `OverboughtShortStrategy`: cắt lỗ khi giá đi ngược 8% (−16% ký quỹ ở 2x), chốt lời khi giá giảm 3%.
  - `FlowStrategy` và `SafeSampleStrategy`: −8% ký quỹ.
- Futures có phí funding; bot tự tính vào lãi/lỗ.

## Strategy mặc định: short altcoin vọt quá mua khi BTC đang giảm

`OverboughtShortStrategy` vào short khi đủ cả 4 điều kiện:
- cây nến 5 phút có RSI(14) > 75;
- giá đóng cửa vượt dải Bollinger trên;
- BTC (nến 1 giờ) đang nằm dưới EMA 7 ngày;
- container `news` không đang tạm dừng lệnh short (quanh giờ CPI/FOMC, hoặc ngay sau tin tốt mạnh).

Bot thoát lệnh khi giá giảm 3% (chốt lời), khi giá tăng 8% (cắt lỗ), hoặc sau 48 giờ. Các mức này chỉnh ở `OBS_*` trong `.env`.

**Chiến lược này chưa được chứng minh, chỉ nên chạy thử (dry-run).** Kết quả trên dữ liệu thật của Binance, đã tính phí, trượt giá và funding:
- 01/2025 → 11/2026 (giai đoạn dùng để chọn): thắng 62–68%, lãi rất mỏng, +0,04% đến +0,47% ký quỹ mỗi lệnh, vốn từng sụt 18–54%. Bộ lọc BTC được thêm sau khi thấy chiến lược cháy tài khoản trên 12 coin, nên các số này không phải bài kiểm tra độc lập.
- 2021 → 2024 (giai đoạn chưa dùng tới, 19 coin, 6.111 lệnh): vẫn thắng 65% nhưng trung bình **lỗ 0,30% ký quỹ mỗi lệnh**, và tài khoản 50 USDT **cháy ngay trong năm 2021**.

Tỉ lệ thắng cao không có nghĩa là có lãi: một lần cắt lỗ 8% ăn hết gần ba lần chốt lời 3%. Báo cáo đầy đủ ở thư mục `winrate-study` và `regime-study` của project.

## Hai cách bot vào lệnh

1. **Tự động 24/7**: strategy chọn ở `STRATEGY` trong `.env` tự vào và thoát lệnh. Mặc định là `OverboughtShortStrategy`. Muốn bot giao dịch theo dòng tiền live (xem mục dưới) thì đặt `STRATEGY=FlowStrategy`.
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
- **Xem bằng lệnh**: `./flow`, `./flow ETH`, `./flow BTC --history 60`. Claude dùng các lệnh này để phân tích khi anh hỏi.
- **Lịch sử** lưu mỗi phút ở `user_data/flow_data/history/`, sau này dùng làm dữ liệu cho FreqAI.

Giới hạn: đây là dòng tiền trên sàn (order flow); ví on-chain do container `chain` canh riêng (mục dưới). Các ngưỡng mặc định là ước lượng cho coin vốn hoá nhỏ; nên xem `./flow` vài ngày rồi chỉnh. Không backtest được vì chưa có lịch sử dòng tiền (bot chỉ vào lệnh khi chạy dry-run/live).

Kiểm tra code dòng tiền (không cần mạng):
```bash
docker compose run --rm --no-deps -v "$PWD/tests:/freqtrade/tests:ro" --entrypoint python flow /freqtrade/tests/test_flow.py
```

## Cảnh báo rủi ro sập: luật premium + OI (chỉ cảnh báo)

Container `flow` kiểm luật này mỗi 5 phút và **chỉ gửi Telegram, không bao giờ tự vào lệnh**:

- **Bước 1, "RỦI RO SẬP"**: giá đã tăng ≥ 20% trong 72 giờ, premium của hợp đồng (trung bình 4 giờ) dưới −2%, và giá trị OI giảm ≥ 10% trong 12 giờ.
- **Bước 2, "XÁC NHẬN"**: trong 12 giờ sau đó giá rơi ≥ 8% từ đỉnh và CVD 15 phút âm.

Vì sao chỉ cảnh báo: trên dữ liệu 717 coin (tháng 4 đến 11/2026), 44% lần có tín hiệu bước 1 thì giá giảm từ 25% trong 24 giờ (bình thường 8,4%), nhưng mô phỏng short chỉ có 48 lệnh, thắng 60%, lãi trung bình +3,6% ± 2,7% mỗi lệnh sau phí funding. Số mẫu nhỏ, chưa đủ để giao tiền cho nó. Ngưỡng chỉnh ở `.env` (`RISK_*`), tắt bằng `RISK_ALERT=false`. `./flow ETH --json` có mục `risk` cho biết ba con số hiện tại.

## Canh ví on-chain (container `chain`)

Đọc mọi lệnh chuyển token (sự kiện `Transfer` của contract) qua node RPC công khai, **không cần API key**, và báo Telegram khi:

- token được **nạp lên sàn** (vào ví nóng của sàn, hoặc vào ví nạp). Ví nạp được học tự động: ví nào chuyển tiếp vào ví nóng của sàn thì là ví nạp, và ai vừa gửi token lớn cho nó trong 6 giờ trước sẽ bị nêu tên là người nạp;
- một ví trong danh sách `watch` (ví đội dev, ví nắm nhiều) chuyển token đi;
- token được bán vào pool DEX trong danh sách `pools`, rút khỏi sàn, mint mới, hoặc có lệnh chuyển rất lớn giữa các ví lạ;
- tổng **nạp ròng lên sàn trong 1 giờ** vượt `CHAIN_ALERT_NETFLOW_USD`.

Xem bằng lệnh: `./chain`, `./chain XYZ`, `./chain XYZ --json` (nạp/rút ròng 1h, 6h, 24h và các lệnh chuyển đáng chú ý gần đây).

Cấu hình ở `user_data/chain_watch.json` (sửa xong lưu lại, container tự nạp lại trong 30 giây):

- `tokens`: token ERC-20/BEP-20 đứng sau các cặp đang trade, ví dụ `"XYZUSDT": {"chain": "bsc", "contract": "0x..."}`. Hiện để trống vì BTC và ETH là coin gốc, không phải token, nên không có ví dev để canh. Khi để trống, container `chain` chỉ chờ, và bot bỏ qua phần on-chain. Thêm token xong lưu file, container tự khởi động lại. Nhớ đối chiếu địa chỉ contract với trang chính thức hoặc CoinGecko.
- `watch`: để trống cũng được, container tự tìm (mục dưới). Muốn thêm tay: mở trang Holders của token trên BscScan hoặc Etherscan, chép 10 đến 20 ví lớn nhất không phải sàn, không phải pool, không phải contract khoá token, theo mẫu `"0x...": "Top 3"`. Hoặc dán danh sách cho Claude để Claude phân loại rồi điền giúp.
- `pools`: địa chỉ pool DEX của token (PancakeSwap, Uniswap), nếu có.
- `exchanges`: ví nóng của Binance, OKX, Bybit, Gate, MEXC, Bitget. Danh sách này chưa đầy đủ; thấy ví nào có nhãn sàn trên explorer thì thêm vào.

### Tự động hoàn toàn: tự tìm ví đội dev, tự canh, tự nối vào bot

Anh không phải điền ví nào. Sau `docker compose up -d`, container `chain` tự làm:

1. **Quét lịch sử** token từ lúc phát hành (lúc khởi động, rồi mỗi 24 giờ). Nếu node không cho tra block tạo contract, nó tự quét lùi cho tới khi tìm đủ toàn bộ lượng token đã mint. Lần đầu có thể mất từ vài phút tới cả giờ; dừng giữa chừng thì lần sau chạy tiếp.
2. **Tìm ví nội bộ**: ví nhận mint, cây ví nhận token qua tối đa 3 lần chuyển lớn (từ 0,1% cung), cụm từ 3 ví cùng nguồn, top 30 ví đang giữ. Contract có rất nhiều lệnh chuyển ra được coi là pool DEX.
3. **Tự canh** các ví đó và báo Telegram kết quả quét, sau đó báo mỗi khi có ví mới.
4. **Nối vào bot** (FlowStrategy): khi ví nội bộ đưa từ `CHAIN_INSIDER_PCT` % cung ra sàn/DEX trong 6 giờ, hoặc nạp ròng lên sàn 1 giờ vượt ngưỡng, bot **không mở long và đóng long đang mở**. Khi rút ròng khỏi sàn vượt `CHAIN_OUTFLOW_PCT` % cung trong 6 giờ, bot không mở short. Tắt bằng `CHAIN_GATE=false`.
5. **Bản tin mỗi ngày** lúc 08:00 giờ Việt Nam: giá, dòng tiền, on-chain 24 giờ, trạng thái luật premium + OI, kèm nhận xét của Claude nếu có key.

Muốn xem báo cáo quét đầy đủ: `./chain scan XYZ`. Ví anh tự thêm vào `chain_watch.json` được cộng thêm và có ưu tiên hơn kết quả tự động.

Giới hạn cần biết: `./chain scan` suy ra ví nội bộ từ đường đi của token chứ không biết danh tính, nên có thể lẫn ví quỹ đầu tư hay ví airdrop; token nằm trong contract vesting/multisig chỉ thấy khi nó được chuyển ra; nạp lên sàn chưa chắc là bán ngay; node RPC công khai có thể chậm hoặc giới hạn, khi đó đặt node riêng ở `CHAIN_RPC_BSC` / `CHAIN_RPC_ETH`. Khi chạy lần đầu nó đọc lại khoảng 20.000 block gần nhất để học ví nạp.

## Tin tức live (container `news`)

Container `news` đọc mỗi 30 giây:
- **thông báo của Binance**: niêm yết, hủy niêm yết và các thông báo khác;
- **RSS** của CoinDesk, Cointelegraph, Decrypt và The Block (đổi được ở `NEWS_RSS`);
- **lịch kinh tế Mỹ** ở `user_data/macro_events.json`: ngày công bố CPI và lãi suất Fed (FOMC) năm 2027, lấy từ lịch chính thức của BLS và Fed.

Mỗi tin được chấm: nói về coin nào (hoặc `*` là cả thị trường), tốt hay xấu, mạnh cỡ nào (0–3). Việc chấm làm bằng từ khoá. Nếu có `ANTHROPIC_API_KEY`, Claude chấm lại những tin quan trọng và tóm tắt một câu tiếng Việt, tối đa `NEWS_CLAUDE_MAX_PER_HOUR` lần mỗi giờ.

Container này **không tự vào lệnh**. Nó chỉ làm 3 việc:
1. Gửi Telegram khi có tin mạnh (mức ≥ `NEWS_ALERT_MIN_STRENGTH`) hoặc có tin về coin đang trade.
2. **Tạm dừng vào lệnh mới**:
   - mọi cặp, từ 30 phút trước tới 60 phút sau giờ công bố CPI/FOMC, vì đây là lúc giá giật hai chiều và dễ quét cắt lỗ;
   - tin xấu mạnh về coin đang trade (mức ≥ 2) hoặc tin rất lớn cho cả thị trường (mức 3, ví dụ vụ hack lớn hay tin về Fed): không mở long trong `NEWS_BLOCK_MIN` phút;
   - tin tốt mạnh: ngược lại, không mở short.
   Lệnh đang mở vẫn do stoploss và dòng tiền quản lý. Tắt phần này bằng `NEWS_GATE=false`.
3. Ghi mọi tin kèm giá lúc đó vào `user_data/news_data/log.jsonl`. Sau vài tuần sẽ đo được loại tin nào thật sự báo trước được giá, rồi mới tính chuyện cho bot vào lệnh theo tin.

Xem bằng lệnh: `./news` (các lần đang tạm dừng, lịch sắp tới, tin gần đây), `./news --log 50`, `./news --json`.

### Claude đoán trước, chấm điểm sau

Đã kiểm tra 5 cách đọc tiêu đề đơn giản (từ khoá, chấm cảm xúc, máy học) trên tin 2024–2026: **không cách nào đoán được giá sau tin**. Claude đọc hiểu tốt hơn, nhưng nó đã biết kết quả của tin cũ, nên phải kiểm tra theo hai cách không gian lận được. Cả hai đều **không đặt lệnh**.

1. **Tin mới** (tự chạy khi có `ANTHROPIC_API_KEY`): mỗi 2 giờ Claude đọc các tin mới một lần (khoảng 4–6 USD mỗi tháng với `claude-opus-5-5`, dưới 1 USD nếu đặt `NEWS_FORECAST_MODEL=claude-haiku-5-5`), ghi lại coin nào sẽ tăng hay giảm sau 24 giờ và tự tin bao nhiêu. Hết 24 giờ hệ thống lấy giá Binance để chấm. Dự đoán từ 60% trở lên được gửi Telegram, bảng điểm gửi mỗi tuần. Xem bất cứ lúc nào: `./news --score`.
2. **Thi lại quá khứ** (chạy một lần): Claude Opus 4.6 chỉ được học dữ liệu tới tháng 8/2025, nên tin từ 9/2025 là tin nó chưa biết kết quả.
   - `./news --backtest`: đếm tin và ước tính chi phí, chưa tốn gì.
   - `./news --backtest --run`: chạy thật, khoảng 3–4 USD (tối đa khoảng 9 USD), thường xong trong 1 giờ. Ngắt giữa chừng thì chạy lại lệnh này để làm tiếp.

Tiêu chí đạt được chốt trước trong `newsforecast.py`: ít nhất 50 dự đoán, có lời sau phí với t ≥ 2, thắng ≥ 52%, và cả nửa đầu lẫn nửa sau đều dương. Đạt thì bước sau mới là chạy thử bằng tiền giả.

Giới hạn: RSS và thông báo Binance chậm hơn các bot tin tức chuyên nghiệp từ vài giây tới vài phút, nên không dùng để đua vào lệnh theo tin. Lịch vĩ mô phải được thêm tay cho năm 2028. Tin chỉ được dịch là tốt hay xấu theo tiêu đề, nên có thể sai.

## Nhận xét của Claude trên cảnh báo (tuỳ chọn, cần API key)

Điền `ANTHROPIC_API_KEY=` trong `.env` (tạo key ở https://platform.claude.com, tự dán vào file, **không gửi key qua chat**), rồi `docker compose up -d`. Khi có cảnh báo premium + OI hoặc nạp lên sàn, Claude nhận số liệu dòng tiền hiện tại và gửi thêm một tin Telegram ngắn giải thích. Claude **chỉ nhận xét, không đặt lệnh**. Mặc định dùng `claude-opus-5-5`, tối đa `CLAUDE_MAX_CALLS_PER_HOUR=6` lần gọi mỗi giờ cho mỗi container (mỗi lần khoảng vài nghìn token, cỡ 0,01 đến 0,03 USD). Bỏ trống key thì mọi thứ khác vẫn chạy bình thường.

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

**Cách nhanh (Windows + WSL, Linux, macOS):** mở Docker Desktop, bật *Settings > Resources > WSL integration* cho bản Ubuntu, rồi trong WSL:

```bash
cd ~ && git clone -b claude/project-thread-600etf https://github.com/truonglehcm/freqtrade.git
cd freqtrade/deploy && bash setup.sh
```

`setup.sh` tạo `.env`, tự sinh mật khẩu API, hỏi token Telegram, chat id và Claude API key (không hiện lên màn hình, chỉ ghi vào `.env`), gửi tin Telegram thử, build rồi khởi động. Nó không đụng tới `DRY_RUN`. Chạy lại bao nhiêu lần cũng được, nó chỉ hỏi những giá trị còn trống. Các bước thủ công tương đương ở dưới.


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
`/status` lệnh đang mở · `/profit` tổng lãi/lỗ · `/daily` theo ngày · `/balance` số dư · `/performance` theo cặp · `/stopentry` dừng vào lệnh mới · `/stop` dừng bot · `/start` chạy lại · `/forcelong ETH/USDT:USDT` · `/forceshort ETH/USDT:USDT` vào lệnh · `/forceexit <id|all>` đóng lệnh · `/help`.

## 3. Chuyển sang giao dịch thật

Chỉ làm sau khi đã chạy dry-run ít nhất 1–2 tuần và kết quả chấp nhận được.

1. Điền `BINANCE_API_KEY`, `BINANCE_API_SECRET` vào `.env`.
2. Đổi `DRY_RUN=false`. Hiện chưa có strategy nào trong bộ này qua được kiểm tra trên dữ liệu mới, nên em khuyên giữ dry-run. Kiểm tra lại `STAKE_AMOUNT`, `MAX_OPEN_TRADES` và `LEVERAGE` theo số vốn anh chấp nhận mất.
3. `docker compose up -d`. Lịch sử dry-run giữ nguyên trong `tradesv3.dryrun.sqlite`, lệnh thật ghi vào `tradesv3.sqlite`.
4. Tin nhắn khởi động trên Telegram phải ghi rõ chế độ **live** (không còn dry-run).

Muốn tắt khẩn cấp: gửi `/stopentry` hoặc `/stop` trên Telegram, hoặc `docker compose down` (stoploss trên sàn vẫn giữ).

## 4. Vận hành

```bash
docker compose pull freqtrade && docker compose build --pull && docker compose up -d   # cập nhật Freqtrade
docker compose restart                         # sau khi sửa config.json
docker compose logs --tail 200                 # xem log
cp user_data/tradesv3*.sqlite ~/   # sao lưu lịch sử lệnh
```

### Backtest trước khi đổi strategy
```bash
docker compose run --rm freqtrade download-data --config /freqtrade/user_data/config.json \
  --pairs BTC/USDT:USDT ETH/USDT:USDT --timeframes 5m --trading-mode futures --timerange 20260801-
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
