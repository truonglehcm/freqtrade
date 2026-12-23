"""
Shared helpers for the monitor containers (flowwatch, chainwatch):

  * send_telegram()  - plain Telegram message, never raises
  * Commentator      - optional short Vietnamese commentary on an alert, written by Claude.
                       Enabled only when ANTHROPIC_API_KEY is set in .env. It explains an alert,
                       it never places or changes orders.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import deque

import aiohttp


log = logging.getLogger("notify")

TELEGRAM_BASE = os.environ.get("TELEGRAM_BASE", "https://api.telegram.org")
ALERTS_ON = os.environ.get("FLOW_ALERTS", "true").lower() in ("1", "true", "yes", "on")


async def send_telegram(session: aiohttp.ClientSession, text: str) -> bool:
    token = os.environ.get("TELEGRAM_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not (ALERTS_ON and text and token and chat_id):
        return False
    try:
        async with session.post(
            f"{TELEGRAM_BASE}/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": True},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as r:
            if r.status != 200:
                log.warning("telegram send failed: HTTP %s", r.status)
            return r.status == 200
    except Exception as e:  # alerts must never kill a monitor
        log.warning("telegram send failed: %s", type(e).__name__)
        return False


SYSTEM_PROMPT = """Bạn là trợ lý phân tích cho một người giao dịch hợp đồng tương lai USDT-M trên Binance, \
chuyên các đồng vốn hóa nhỏ dễ bị đội phát hành đẩy giá rồi xả.

Mỗi lần bạn nhận một cảnh báo do hệ thống giám sát tự động phát ra, kèm số liệu dòng tiền hiện tại \
(JSON). Người đọc xem trên Telegram ở điện thoại, thường đang bận, và cần biết ngay: chuyện gì vừa \
xảy ra, nó có ý nghĩa gì với rủi ro giá, và nên theo dõi thêm con số nào.

Viết bằng tiếng Việt, văn bản thuần (Telegram không hiển thị Markdown), tối đa 5 câu ngắn. Chỉ dựa \
vào số liệu được cung cấp và nêu rõ con số bạn dùng. Nếu số liệu mâu thuẫn nhau hoặc quá ít để kết \
luận, hãy nói thẳng như vậy. Các luật cảnh báo này mới chỉ được kiểm trên dữ liệu quá khứ với số mẫu \
nhỏ và chưa chứng minh được là có lãi, nên đừng khuyên vào lệnh hay nêu điểm vào/ra cụ thể; việc \
quyết định là của người đọc."""


class Commentator:
    """Asks Claude for a short commentary on an alert. No-op without ANTHROPIC_API_KEY."""

    def __init__(self) -> None:
        self.model = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
        self.max_per_hour = int(float(os.environ.get("CLAUDE_MAX_CALLS_PER_HOUR", 6)))
        self.calls: deque = deque()
        self.client = None
        if os.environ.get("CLAUDE_COMMENTARY", "true").lower() not in ("1", "true", "yes", "on"):
            return
        if not os.environ.get("ANTHROPIC_API_KEY"):
            return
        try:
            import anthropic

            self._anthropic = anthropic
            self.client = anthropic.AsyncAnthropic(timeout=60.0, max_retries=1)
            log.info("Claude commentary on (%s, max %d/hour)", self.model, self.max_per_hour)
        except ImportError:
            log.warning("ANTHROPIC_API_KEY is set but the 'anthropic' package is missing: docker compose build")

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def _allow(self, now: float) -> bool:
        while self.calls and now - self.calls[0] > 3600:
            self.calls.popleft()
        if len(self.calls) >= self.max_per_hour:
            return False
        self.calls.append(now)
        return True

    async def comment(self, alert: str, context: dict) -> str | None:
        """Return commentary text, or None (disabled, rate-limited, refused, or failed)."""
        if not self.enabled or not self._allow(time.time()):
            return None
        user = (
            f"Cảnh báo:\n{alert}\n\nSố liệu hiện tại (JSON):\n"
            f"{json.dumps(context, ensure_ascii=False, default=str)[:12000]}"
        )
        try:
            resp = await self.client.beta.messages.create(
                model=self.model,
                max_tokens=2000,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": "low"},
                # If the model declines, the API retries on its default fallback model in the same call.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except self._anthropic.AuthenticationError:
            log.warning("Claude: API key rejected; commentary off until restart")
            self.client = None
            return None
        except self._anthropic.APIError as e:
            log.warning("Claude call failed: %s", type(e).__name__)
            return None
        if resp.stop_reason == "refusal":
            return None
        text = "".join(b.text for b in resp.content if b.type == "text").strip()
        return text or None
