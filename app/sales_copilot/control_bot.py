"""
app/sales_copilot/control_bot.py
Lightweight Private Telegram Control Bot via httpx long-polling (zero extra Telethon lock).
Strictly ignores 100% of updates/callbacks from any user other than TAMER_OWNER_TELEGRAM_ID.
"""

import asyncio
import logging
import os
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


def build_card_text(
    lead_label: str,
    stage: str,
    route_mode: str,
    incoming_text: str,
    coach_tip: str,
    options: List[Dict[str, Any]],
    guardrail_warning: str = "",
    has_pin_context: bool = False,
    dry_run: bool = True,
) -> str:
    mode_badge = "⚡ Zero-Token" if route_mode == "zero_token" else "🧠 Gemini"
    dry_tag = " [DRY_RUN]" if dry_run else ""
    pin_tag = " | 📌 مثبت" if has_pin_context else ""

    lines = [
        f"🎯 {lead_label} | {stage} | {mode_badge}{pin_tag}{dry_tag}",
        f"📩 العميل: {incoming_text[:450]}",
    ]
    if guardrail_warning:
        lines.append(guardrail_warning)
    if coach_tip:
        lines.append(f"💡 نصيحة: {coach_tip}")
    lines.append("")

    emojis = ("1️⃣", "2️⃣", "3️⃣")
    for idx, opt in enumerate(options[:3]):
        action_tag = opt.get("action_tag", "NONE")
        tags = []
        if action_tag and action_tag != "NONE":
            tags.append(action_tag)
        if opt.get("should_pin"):
            tags.append("📌")
        suffix = f" [{' '.join(tags)}]" if tags else ""
        lines.append(f"{emojis[idx]}{suffix} {opt.get('text', '')[:320]}")
    return "\n".join(lines)


def build_card_keyboard(
    feedback_id: int,
    stage: str,
    pin_override: bool = False,
) -> Dict[str, Any]:
    pin_label = "📌 تثبيت: ✅" if pin_override else "📌 تثبيت: ❌"
    rows = [
        [
            {"text": "✅ إرسال 1", "callback_data": f"sc:send:{feedback_id}:1"},
            {"text": "✅ إرسال 2", "callback_data": f"sc:send:{feedback_id}:2"},
            {"text": "✅ إرسال 3", "callback_data": f"sc:send:{feedback_id}:3"},
        ],
        [
            {"text": pin_label, "callback_data": f"sc:togglepin:{feedback_id}"},
            {"text": "✏️ تصحيح وتعليم", "callback_data": f"sc:edit:{feedback_id}"},
            {"text": "❌ رفض", "callback_data": f"sc:reject:{feedback_id}"},
            {"text": "✋ يدوي", "callback_data": f"sc:takeover:{feedback_id}"},
        ],
    ]
    if stage in ("PAYMENT_PENDING", "PAYMENT_VERIFY", "ADMIN_PENDING"):
        rows.append([
            {"text": "💰 تأكيد استلام الدفع", "callback_data": f"sc:payok:{feedback_id}"},
            {"text": "🏁 إغلاق كعميل حالي", "callback_data": f"sc:closewon:{feedback_id}"},
        ])
    return {"inline_keyboard": rows}


class CopilotControlBot:
    def __init__(
        self,
        token: Optional[str] = None,
        owner_id: Optional[int] = None,
        on_callback: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
        on_command: Optional[Callable[[str, str], Awaitable[str]]] = None,
        on_edit_text: Optional[Callable[[int, str], Awaitable[None]]] = None,
    ):
        self.token = (token if token is not None else os.getenv("COPILOT_BOT_TOKEN", "")).strip()
        raw_owner = owner_id if owner_id is not None else os.getenv("TAMER_OWNER_TELEGRAM_ID", "0")
        try:
            self.owner_id = int(str(raw_owner).strip() or "0")
        except ValueError:
            self.owner_id = 0

        self.on_callback = on_callback
        self.on_command = on_command
        self.on_edit_text = on_edit_text

        self._api_base = f"https://api.telegram.org/bot{self.token}" if self.token else ""
        self._offset = 0
        self._pending_edit_feedback_id: Optional[int] = None
        self._pin_overrides: Dict[int, bool] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self.token and self.owner_id > 0)

    def is_authorized(self, from_user_id: Optional[int]) -> bool:
        return bool(self.owner_id > 0 and from_user_id == self.owner_id)

    def get_pin_override(self, feedback_id: int) -> Optional[bool]:
        return self._pin_overrides.get(feedback_id)

    def toggle_pin_override(self, feedback_id: int, default_val: bool = False) -> bool:
        cur = self._pin_overrides.get(feedback_id, default_val)
        new_val = not cur
        self._pin_overrides[feedback_id] = new_val
        return new_val

    def set_pending_edit(self, feedback_id: Optional[int]) -> None:
        self._pending_edit_feedback_id = feedback_id

    async def handle_update(self, update: Dict[str, Any]) -> bool:
        """Process a single Bot API update with strict owner-ID gate. Returns True if authorized."""
        if "callback_query" in update:
            cq = update["callback_query"]
            from_id = (cq.get("from") or {}).get("id")
            if not self.is_authorized(from_id):
                return False
            data = str(cq.get("data", ""))
            await self.answer_callback(cq.get("id", ""))
            if self.on_callback:
                await self.on_callback(data, cq)
            return True

        msg = update.get("message")
        if msg:
            from_id = (msg.get("from") or {}).get("id")
            if not self.is_authorized(from_id):
                return False
            text = str(msg.get("text", "") or "").strip()
            if not text:
                return True

            if text.startswith("/"):
                parts = text.split(maxsplit=1)
                cmd = parts[0].lower().split("@")[0]
                arg = parts[1].strip() if len(parts) > 1 else ""
                if self.on_command:
                    reply = await self.on_command(cmd, arg)
                    if reply:
                        await self.send_message(reply)
                return True

            if self._pending_edit_feedback_id is not None and self.on_edit_text:
                fid = self._pending_edit_feedback_id
                self._pending_edit_feedback_id = None
                await self.on_edit_text(fid, text)
                return True

        return False

    async def run_polling_loop(self, shutdown_event: asyncio.Event) -> None:
        if not self.is_configured:
            logger.info("CopilotControlBot: COPILOT_BOT_TOKEN or TAMER_OWNER_TELEGRAM_ID not set; polling dormant.")
            while not shutdown_event.is_set():
                await asyncio.sleep(10)
            return

        import httpx

        logger.info("CopilotControlBot: Starting Telegram Bot API long-polling loop...")
        async with httpx.AsyncClient(timeout=35.0) as client:
            while not shutdown_event.is_set():
                try:
                    resp = await client.get(
                        f"{self._api_base}/getUpdates",
                        params={"offset": self._offset, "timeout": 25},
                    )
                    data = resp.json()
                    if data.get("ok"):
                        for upd in data.get("result", []):
                            self._offset = max(self._offset, int(upd["update_id"]) + 1)
                            try:
                                await self.handle_update(upd)
                            except Exception as u_err:
                                logger.error(f"CopilotControlBot update error: {u_err}", exc_info=True)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning(f"CopilotControlBot polling error: {exc}")
                    await asyncio.sleep(5)

    async def send_message(
        self,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        disable_notification: bool = False,
    ) -> Optional[int]:
        if not self.is_configured:
            return None
        import httpx

        payload: Dict[str, Any] = {
            "chat_id": self.owner_id,
            "text": text[:4000],
            "disable_notification": disable_notification,
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(f"{self._api_base}/sendMessage", json=payload)
                data = resp.json()
                if data.get("ok"):
                    return int(data["result"]["message_id"])
        except Exception as exc:
            logger.warning(f"CopilotControlBot send_message failed: {exc}")
        return None

    async def edit_message_text(
        self,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not self.is_configured or not message_id:
            return
        import httpx

        payload: Dict[str, Any] = {
            "chat_id": self.owner_id,
            "message_id": int(message_id),
            "text": text[:4000],
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                await client.post(f"{self._api_base}/editMessageText", json=payload)
        except Exception as exc:
            logger.debug(f"CopilotControlBot edit_message_text failed: {exc}")

    async def edit_reply_markup(self, message_id: int, reply_markup: Dict[str, Any]) -> None:
        if not self.is_configured or not message_id:
            return
        import httpx

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                await client.post(
                    f"{self._api_base}/editMessageReplyMarkup",
                    json={"chat_id": self.owner_id, "message_id": int(message_id), "reply_markup": reply_markup},
                )
        except Exception as exc:
            logger.debug(f"CopilotControlBot edit_reply_markup failed: {exc}")

    async def answer_callback(self, callback_query_id: str, text: str = "") -> None:
        if not self.is_configured or not callback_query_id:
            return
        import httpx

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{self._api_base}/answerCallbackQuery",
                    json={"callback_query_id": callback_query_id, "text": text},
                )
        except Exception:
            pass

    async def send_photo_bytes(
        self,
        photo_bytes: bytes,
        caption: str = "",
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> Optional[int]:
        if not self.is_configured or not photo_bytes:
            return None
        import httpx
        import json

        data: Dict[str, Any] = {"chat_id": str(self.owner_id), "caption": caption[:1000]}
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        try:
            async with httpx.AsyncClient(timeout=25.0) as client:
                resp = await client.post(
                    f"{self._api_base}/sendPhoto",
                    data=data,
                    files={"photo": ("receipt.jpg", photo_bytes, "image/jpeg")},
                )
                body = resp.json()
                if body.get("ok"):
                    return int(body["result"]["message_id"])
        except Exception as exc:
            logger.warning(f"CopilotControlBot send_photo_bytes failed: {exc}")
        return None
