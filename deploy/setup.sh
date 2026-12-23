#!/usr/bin/env bash
# One-time setup for running the bot on your own machine (WSL on Windows, Linux, macOS).
#
#   cd freqtrade/deploy && bash setup.sh
#
# What it does:
#   1. checks Docker is usable from this shell
#   2. creates .env from .env.example (keeps an existing .env), locks it to your user
#   3. generates API_PASSWORD / API_JWT_SECRET if empty
#   4. asks for the Telegram token + chat id and (optional) Claude API key if empty.
#      What you type goes only into .env on this machine; secrets are not shown on screen.
#   5. sends a Telegram test message, builds the images, starts everything, shows the status
#
# It never changes DRY_RUN: the bot stays in paper trading until you edit .env yourself.
# Safe to run again: it only asks for values that are still empty.
set -euo pipefail
cd "$(dirname "$0")"

say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
warn() { printf '\033[33m!! %s\033[0m\n' "$*"; }
die() { printf '\033[31mLỖI: %s\033[0m\n' "$*" >&2; exit 1; }

# ---- 1. Docker
say "1/5 Kiểm tra Docker"
if ! command -v docker >/dev/null 2>&1; then
  die "Không thấy lệnh 'docker' trong WSL.
  Mở Docker Desktop trên Windows > Settings > Resources > WSL integration,
  bật công tắc cho bản Ubuntu đang dùng, bấm Apply & restart, mở lại cửa sổ WSL rồi chạy lại: bash setup.sh"
fi
docker info >/dev/null 2>&1 || die "Docker chưa chạy hoặc chưa có quyền.
  Mở Docker Desktop trên Windows và chờ nó báo 'Engine running', rồi chạy lại: bash setup.sh"
docker compose version >/dev/null 2>&1 || die "Thiếu 'docker compose' (cần Docker Compose v2). Cập nhật Docker Desktop."
echo "Docker OK: $(docker --version)"
case "$PWD" in
  /mnt/[a-z]/*) warn "Thư mục đang nằm trên ổ Windows ($PWD). Vẫn chạy được nhưng chậm hơn; nên clone vào thư mục nhà của WSL (~)." ;;
esac

# ---- 2. .env
say "2/5 Tạo file .env"
if [ -f .env ]; then
  echo ".env đã có, giữ nguyên các giá trị đã điền."
else
  cp .env.example .env
  echo "Đã tạo .env từ .env.example"
fi
chmod 600 .env 2>/dev/null || true
# Windows editors may leave CRLF line endings, which break values
if grep -q $'\r' .env; then
  tmp=$(mktemp) && tr -d '\r' < .env > "$tmp" && cat "$tmp" > .env && rm -f "$tmp"
  echo "Đã sửa ký tự xuống dòng kiểu Windows trong .env"
fi

get() { grep -E "^$1=" .env | tail -n1 | cut -d= -f2- || true; }
# set KEY VALUE: replace the KEY= line in place (or append). The value never appears in a command line.
set_kv() {
  local tmp
  tmp=$(mktemp)
  K="$1" V="$2" awk '
    BEGIN { k = ENVIRON["K"]; v = ENVIRON["V"]; done = 0 }
    index($0, k "=") == 1 { print k "=" v; done = 1; next }
    { print }
    END { if (!done) print k "=" v }' .env > "$tmp"
  cat "$tmp" > .env
  rm -f "$tmp"
}
rand_hex() {
  if command -v openssl >/dev/null 2>&1; then openssl rand -hex "$1"; else head -c "$1" /dev/urandom | od -An -tx1 | tr -d ' \n'; fi
}
# ask KEY "prompt" [secret]: only when the value is still empty
ask() {
  local key="$1" prompt="$2" secret="${3:-}" val=""
  if [ -n "$(get "$key")" ]; then
    echo "$key: đã có"
    return
  fi
  if [ -n "$secret" ]; then
    read -r -s -p "$prompt: " val </dev/tty; echo
  else
    read -r -p "$prompt: " val </dev/tty
  fi
  val=$(printf '%s' "$val" | tr -d '\r\n' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')
  if [ -n "$val" ]; then
    set_kv "$key" "$val"
    echo "$key: đã lưu vào .env"
  else
    echo "$key: bỏ trống"
  fi
}

# ---- 3. generated secrets
say "3/5 Mật khẩu cho API của bot"
if [ -z "$(get API_PASSWORD)" ]; then set_kv API_PASSWORD "$(rand_hex 16)"; echo "API_PASSWORD: đã tạo ngẫu nhiên"; else echo "API_PASSWORD: đã có"; fi
if [ -z "$(get API_JWT_SECRET)" ]; then set_kv API_JWT_SECRET "$(rand_hex 32)"; echo "API_JWT_SECRET: đã tạo ngẫu nhiên"; else echo "API_JWT_SECRET: đã có"; fi

# ---- 4. values only you have
say "4/5 Telegram và Claude API key"
echo "Token lấy từ @BotFather (/newbot). Chat id lấy từ @userinfobot. Nhớ bấm Start với bot của anh."
echo "Khi dán key, màn hình không hiện gì: dán xong bấm Enter."
ask TELEGRAM_TOKEN "Telegram bot token" secret
ask TELEGRAM_CHAT_ID "Telegram chat id"
ask ANTHROPIC_API_KEY "Claude API key (Enter để bỏ qua)" secret

[ -n "$(get TELEGRAM_TOKEN)" ] || die "Thiếu TELEGRAM_TOKEN. Chạy lại: bash setup.sh"
[ -n "$(get TELEGRAM_CHAT_ID)" ] || die "Thiếu TELEGRAM_CHAT_ID. Chạy lại: bash setup.sh"

dry=$(get DRY_RUN)
if [ "${dry:-true}" != "true" ]; then
  warn "DRY_RUN=$dry trong .env: bot sẽ giao dịch TIỀN THẬT."
  read -r -p "Gõ CHAY THAT để tiếp tục, phím khác để dừng: " ok </dev/tty
  [ "$ok" = "CHAY THAT" ] || die "Đã dừng. Đặt DRY_RUN=true trong .env rồi chạy lại."
else
  echo "Chế độ: dry-run (tiền giả)."
fi

if command -v curl >/dev/null 2>&1; then
  # token goes through stdin (-K -), not the command line
  code=$(printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$(get TELEGRAM_TOKEN)" |
    curl -s -o /dev/null -w '%{http_code}' -m 15 -K - \
      --data-urlencode "chat_id=$(get TELEGRAM_CHAT_ID)" \
      --data-urlencode "text=✅ setup.sh: Telegram đã nối được. Bot sắp khởi động (dry-run=${dry:-true})." || true)
  case "$code" in
    200) echo "Telegram: đã gửi tin thử, anh kiểm tra điện thoại." ;;
    401) die "Telegram từ chối token (401). Xoá dòng TELEGRAM_TOKEN trong .env cho trống rồi chạy lại để nhập lại." ;;
    400|403) die "Telegram không gửi được tới chat id này ($code). Kiểm tra TELEGRAM_CHAT_ID và đã bấm Start với bot chưa." ;;
    *) warn "Không thử được Telegram (mã $code). Vẫn tiếp tục." ;;
  esac
fi

# ---- 5. build + start
say "5/5 Build và khởi động (lần đầu mất 5-10 phút)"
docker compose pull freqtrade
docker compose build
docker compose up -d

echo "Chờ 60 giây để có số liệu..."
sleep 60
say "Trạng thái container"
docker compose ps
say "Dòng tiền (./flow)"
./flow || warn "Chưa có số liệu dòng tiền. Xem: docker compose logs --tail 50 flow"
say "On-chain (./chain)"
./chain || warn "Chưa có số liệu on-chain (lần đầu cần vài phút để đọc lịch sử). Xem: docker compose logs --tail 50 chain"
say "Tin tức (./news)"
./news || warn "Chưa có số liệu tin tức. Xem: docker compose logs --tail 50 news"

cat <<'EOF'

Xong. Lệnh hay dùng (chạy trong thư mục này):
  ./flow            dòng tiền live          ./chain          dòng token on-chain
  ./news            tin tức, lịch vĩ mô, các lần tạm dừng
  ./bot status      lệnh đang mở            ./bot profit     lãi lỗ
  docker compose logs --tail 50 flow chain news freqtrade     xem log
  docker compose down                        tắt        docker compose up -d      bật lại
Giao diện web: http://127.0.0.1:8080  (user: freqtrader, mật khẩu: dòng API_PASSWORD trong .env)
EOF
