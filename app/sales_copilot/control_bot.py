"""
app/sales_copilot/control_bot.py
Multi-Owner Telegram Control App via httpx long-polling (zero extra Telethon lock).
- Strictly locked to TAMER_OWNER_TELEGRAM_IDS / TAMER_OWNER_TELEGRAM_ID (+ auto-added main account).
- Synchronized cross-account broadcasting & live card updates.
- Per-chat wizard states, persistent bottom app bar, and BotFather command menu.
- Silences httpx/httpcore INFO logging so the Bot API token is NEVER printed in logs.
"""

import asyncio
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from app.sales_copilot.bot_ui import (
    BOT_COMMANDS,
    MENU_BUTTON_MAP,
    build_suggestion_keyboard,
    render_suggestion_card,
    resolve_menu_action,
)

# Prevent Telegram Bot API token URLs from leaking into Docker logs
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


def _parse_owner_ids(
    owner_id: Optional[int] = None,
    owner_ids: Optional[List[int]] = None,
) -> List[int]:
    result: List[int] = []

    def _add(val: Any) -> None:
        try:
            uid = int(str(val).strip())
            if uid > 0 and uid not in result:
                result.append(uid)
        except (TypeError, ValueError):
            pass

    if owner_ids:
        for item in owner_ids:
            _add(item)
    if owner_id is not None:
        _add(owner_id)
    if not result:
        raw_multi = os.getenv("TAMER_OWNER_TELEGRAM_IDS", "").strip()
        if raw_multi:
            for part in raw_multi.replace(";", ",").split(","):
                _add(part)
        raw_single = os.getenv("TAMER_OWNER_TELEGRAM_ID", "").strip()
        if raw_single:
            _add(raw_single)
    return result


# Backward-compatible wrappers used by existing imports/tests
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
    mode_badge = "Zero-Token" if route_mode == "zero_token" else "Gemini"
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
    return build_suggestion_keyboard(feedback_id=feedback_id, stage=stage, pin_override=pin_override)


class CopilotControlBot:
    def __init__(
        self,
        token: Optional[str] = None,
        owner_id: Optional[int] = None,
        owner_ids: Optional[List[int]] = None,
        on_callback: Optional[Callable[[str, Dict[str, Any]], Awaitable[None]]] = None,
        on_command: Optional[Callable[..., Awaitable[Optional[str]]]] = None,
        on_edit_text: Optional[Callable[[int, str], Awaitable[None]]] = None,
        on_menu_action: Optional[Callable[[int, str], Awaitable[None]]] = None,
        on_text_input: Optional[Callable[[int, Dict[str, Any], str], Awaitable[None]]] = None,
        on_unmatched_text: Optional[Callable[[int, str], Awaitable[None]]] = None,
    ):
        self.token = (token if token is not None else os.getenv("COPILOT_BOT_TOKEN", "")).strip()
        self.owner_ids: List[int] = _parse_owner_ids(owner_id=owner_id, owner_ids=owner_ids)

        self.on_callback = on_callback
        self.on_command = on_command
        self.on_edit_text = on_edit_text
        self.on_menu_action = on_menu_action
        self.on_text_input = on_text_input
        self.on_unmatched_text = on_unmatched_text

        self._api_base = f"https://api.telegram.org/bot{self.token}" if self.token else ""
        self._offset = 0
        self._pin_overrides: Dict[int, bool] = {}
        self._chat_states: Dict[int, Dict[str, Any]] = {}
        self._legacy_pending_edit_feedback_id: Optional[int] = None

    @property
    def owner_id(self) -> int:
        return self.owner_ids[0] if self.owner_ids else 0

    @property
    def is_configured(self) -> bool:
        return bool(self.token and self.owner_ids)

    def add_owner_id(self, uid: int) -> None:
        try:
            clean = int(uid)
        except (TypeError, ValueError):
            return
        if clean > 0 and clean not in self.owner_ids:
            self.owner_ids.append(clean)

    def get_owner_ids(self) -> List[int]:
        return list(self.owner_ids)

    def _extract_authorized_chat_id(self, update: Dict[str, Any]) -> Optional[int]:
        if "callback_query" in update:
            cq = update["callback_query"]
            from_id = (cq.get("from") or {}).get("id")
            if self.is_authorized(from_id):
                return int(((cq.get("message") or {}).get("chat") or {}).get("id") or from_id)
        msg = update.get("message")
        if msg:
            from_id = (msg.get("from") or {}).get("id")
            if self.is_authorized(from_id):
                return int((msg.get("chat") or {}).get("id") or from_id)
        return None

    def is_authorized(self, from_user_id: Optional[int]) -> bool:
        if not from_user_id or not self.owner_ids:
            return False
        try:
            return int(from_user_id) in self.owner_ids
        except (TypeError, ValueError):
            return False

    def get_pin_override(self, feedback_id: int) -> Optional[bool]:
        return self._pin_overrides.get(feedback_id)

    def toggle_pin_override(self, feedback_id: int, default_val: bool = False) -> bool:
        cur = self._pin_overrides.get(feedback_id, default_val)
        new_val = not cur
        self._pin_overrides[feedback_id] = new_val
        return new_val

    def set_chat_state(self, chat_id: int, state: Optional[Dict[str, Any]]) -> None:
        if state is None:
            self._chat_states.pop(int(chat_id), None)
        else:
            self._chat_states[int(chat_id)] = state

    def get_chat_state(self, chat_id: int) -> Optional[Dict[str, Any]]:
        return self._chat_states.get(int(chat_id))

    def set_pending_edit(self, feedback_id: Optional[int], chat_id: Optional[int] = None) -> None:
        target = chat_id if chat_id is not None else self.owner_id
        if feedback_id is None:
            self._legacy_pending_edit_feedback_id = None
            if target:
                self._chat_states.pop(int(target), None)
        else:
            self._legacy_pending_edit_feedback_id = feedback_id
            if target:
                self._chat_states[int(target)] = {"mode": "edit_card", "feedback_id": int(feedback_id)}

    async def handle_update(self, update: Dict[str, Any]) -> bool:
        """Process a single Bot API update with strict multi-owner ID gate."""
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
            chat_id = int((msg.get("chat") or {}).get("id") or from_id)
            text = str(msg.get("text", "") or "").strip()
            if not text:
                return True

            # 1. Persistent bottom Reply Keyboard buttons (iOS variation-selector & legacy safe!)
            menu_action = resolve_menu_action(text)
            if menu_action:
                logger.info(f"[BOT] chat={chat_id} menu={menu_action}")
                self.set_chat_state(chat_id, None)
                if self.on_menu_action:
                    await self.on_menu_action(chat_id, menu_action)
                return True

            # 2. Slash commands
            if text.startswith("/"):
                self.set_chat_state(chat_id, None)
                parts = text.split(maxsplit=1)
                cmd = parts[0].lower().split("@")[0]
                arg = parts[1].strip() if len(parts) > 1 else ""
                logger.info(f"[BOT] chat={chat_id} cmd={cmd}")
                if self.on_command:
                    try:
                        reply = await self.on_command(cmd, arg, chat_id)
                    except TypeError:
                        reply = await self.on_command(cmd, arg)
                    if reply:
                        await self.send_message(reply, chat_id=chat_id)
                return True

            # 3. Per-chat interactive wizard state (teach, simulate, edit, enroll, pin)
            state = self._chat_states.pop(chat_id, None)
            if state is not None and state.get("expires_at") and time.time() > float(state["expires_at"]):
                logger.info(f"[BOT] chat={chat_id} expired wizard={state.get('mode')}")
                state = None
            if state is not None:
                logger.info(f"[BOT] chat={chat_id} wizard={state.get('mode')}")
                if state.get("mode") == "edit_card" and self.on_edit_text and not self.on_text_input:
                    await self.on_edit_text(int(state["feedback_id"]), text)
                    return True
                if self.on_text_input:
                    await self.on_text_input(chat_id, state, text)
                    return True
                if state.get("mode") == "edit_card" and self.on_edit_text:
                    await self.on_edit_text(int(state["feedback_id"]), text)
                    return True

            # 4. Backward-compatible fallback edit
            if self._legacy_pending_edit_feedback_id is not None and self.on_edit_text:
                fid = self._legacy_pending_edit_feedback_id
                self._legacy_pending_edit_feedback_id = None
                await self.on_edit_text(fid, text)
                return True

            # 5. Zero-silence fallback for unmatched plain text
            logger.info(f"[BOT] chat={chat_id} unmatched_text_len={len(text)}")
            if self.on_unmatched_text:
                await self.on_unmatched_text(chat_id, text)
            return True

        return False

    async def set_bot_commands(self) -> None:
        if not self.is_configured:
            return
        import httpx

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                await client.post(
                    f"{self._api_base}/setMyCommands",
                    json={"commands": BOT_COMMANDS},
                )
        except Exception as exc:
            logger.debug(f"CopilotControlBot setMyCommands skipped: {exc}")

    @staticmethod
    def _describe_update_context(update: Dict[str, Any]) -> str:
        """Return compact handler/callback context for fast error debugging."""
        if not isinstance(update, dict):
            return "invalid_update"
        upd_id = update.get("update_id")
        if "callback_query" in update:
            cq = update.get("callback_query") or {}
            data = str(cq.get("data", ""))[:64]
            uid = (cq.get("from") or {}).get("id")
            return f"update_id={upd_id} callback={data} user={uid}"
        msg = update.get("message") or {}
        if msg:
            chat_id = (msg.get("chat") or {}).get("id")
            text = str(msg.get("text", "") or "").strip()
            if text.startswith("/"):
                return f"update_id={upd_id} cmd={text.split()[0][:32]} chat={chat_id}"
            return f"update_id={upd_id} msg_len={len(text)} chat={chat_id}"
        return f"update_id={upd_id} keys={list(update.keys())}"

    async def run_polling_loop(self, shutdown_event: asyncio.Event) -> None:
        if not self.is_configured:
            logger.info("CopilotControlBot: COPILOT_BOT_TOKEN or owner IDs not set; polling dormant.")
            while not shutdown_event.is_set():
                await asyncio.sleep(10)
            return

        import httpx

        await self.set_bot_commands()
        logger.info(
            f"CopilotControlBot: Polling active for {len(self.owner_ids)} authorized owner(s): {self.owner_ids}"
        )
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
                                upd_ctx = self._describe_update_context(upd)
                                logger.error(
                                    f"CopilotControlBot update error [{upd_ctx}]: {type(u_err).__name__}: {u_err}",
                                    exc_info=True,
                                )
                                err_chat_id = self._extract_authorized_chat_id(upd)
                                if err_chat_id:
                                    self.set_chat_state(err_chat_id, None)
                                    await self.send_message(
                                        f"⚠️ حدث خطأ تقني (<code>{type(u_err).__name__}</code>) — تم إلغاء الخطوة الحالية.\n"
                                        "تقدر تكمل عادي أو تضغط /start.",
                                        chat_id=err_chat_id,
                                    )
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.warning(f"CopilotControlBot polling error: {type(exc).__name__}")
                    await asyncio.sleep(5)

    async def send_message(
        self,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        disable_notification: bool = False,
        chat_id: Optional[int] = None,
        parse_mode: Optional[str] = "HTML",
    ) -> Optional[int]:
        if not self.is_configured:
            return None
        target = int(chat_id) if chat_id is not None else self.owner_id
        if not target:
            return None
        import httpx

        payload: Dict[str, Any] = {
            "chat_id": target,
            "text": text[:4000],
            "disable_notification": disable_notification,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup:
            payload["reply_markup"] = reply_markup
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(f"{self._api_base}/sendMessage", json=payload)
                data = resp.json()
                if data.get("ok"):
                    return int(data["result"]["message_id"])
                logger.debug(f"CopilotControlBot send_message rejected for chat {target}: {data.get('description')}")
        except Exception as exc:
            logger.warning(f"CopilotControlBot send_message failed: {type(exc).__name__}")
        return None

    async def broadcast_message(
        self,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        disable_notification: bool = False,
        parse_mode: Optional[str] = "HTML",
    ) -> Dict[int, int]:
        """Broadcast a card/alert to ALL authorized owner accounts. Returns {chat_id: msg_id}."""
        sent: Dict[int, int] = {}
        for uid in list(self.owner_ids):
            mid = await self.send_message(
                text=text,
                reply_markup=reply_markup,
                disable_notification=disable_notification,
                chat_id=uid,
                parse_mode=parse_mode,
            )
            if mid:
                sent[uid] = mid
        return sent

    async def edit_message_text(
        self,
        message_id: int,
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        chat_id: Optional[int] = None,
        parse_mode: Optional[str] = "HTML",
    ) -> None:
        if not self.is_configured or not message_id:
            return
        target = int(chat_id) if chat_id is not None else self.owner_id
        import httpx

        payload: Dict[str, Any] = {
            "chat_id": target,
            "message_id": int(message_id),
            "text": text[:4000],
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                await client.post(f"{self._api_base}/editMessageText", json=payload)
        except Exception:
            pass

    async def edit_reply_markup(
        self,
        message_id: int,
        reply_markup: Dict[str, Any],
        chat_id: Optional[int] = None,
    ) -> None:
        if not self.is_configured or not message_id:
            return
        target = int(chat_id) if chat_id is not None else self.owner_id
        import httpx

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                await client.post(
                    f"{self._api_base}/editMessageReplyMarkup",
                    json={"chat_id": target, "message_id": int(message_id), "reply_markup": reply_markup},
                )
        except Exception:
            pass

    async def sync_card_messages(
        self,
        card_msgs: Dict[int, int],
        text: str,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: Optional[str] = "HTML",
    ) -> None:
        for cid, mid in card_msgs.items():
            await self.edit_message_text(mid, text, reply_markup=reply_markup, chat_id=cid, parse_mode=parse_mode)

    async def sync_card_markup(
        self,
        card_msgs: Dict[int, int],
        reply_markup: Dict[str, Any],
    ) -> None:
        for cid, mid in card_msgs.items():
            await self.edit_reply_markup(mid, reply_markup, chat_id=cid)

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
        chat_id: Optional[int] = None,
    ) -> Optional[int]:
        if not self.is_configured or not photo_bytes:
            return None
        target = int(chat_id) if chat_id is not None else self.owner_id
        import httpx

        data: Dict[str, Any] = {"chat_id": str(target), "caption": caption[:1000]}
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
            logger.warning(f"CopilotControlBot send_photo_bytes failed: {type(exc).__name__}")
        return None

    async def broadcast_photo_bytes(
        self,
        photo_bytes: bytes,
        caption: str = "",
        reply_markup: Optional[Dict[str, Any]] = None,
    ) -> Dict[int, int]:
        sent: Dict[int, int] = {}
        for uid in list(self.owner_ids):
            mid = await self.send_photo_bytes(photo_bytes, caption=caption, reply_markup=reply_markup, chat_id=uid)
            if mid:
                sent[uid] = mid
        return sent
