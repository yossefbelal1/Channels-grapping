"""
app/sales_copilot/voice_transcriber.py
Voice-note transcription:
  1. Primary: Telegram Premium native TranscribeAudioRequest + UpdateTranscribedAudio (0 tokens, 0 RAM)
  2. Fallback: Gemini multimodal audio on .ogg bytes in memory
  3. Graceful failure without crashing
"""

import asyncio
import io
import logging
import os
from typing import Optional, Tuple

logger = logging.getLogger(__name__)


def is_gemini_audio_fallback_allowed() -> bool:
    """Privacy gate: do NOT upload raw client voice notes to Gemini Audio unless explicitly enabled."""
    return os.getenv("ALLOW_GEMINI_AUDIO_FALLBACK", "false").strip().lower() in ("1", "true", "yes", "on")


class VoiceTranscriber:
    def __init__(self, timeout_sec: float = 10.0, gemini_model: Optional[str] = None):
        self.timeout_sec = timeout_sec
        self.gemini_model = gemini_model or os.getenv("COPILOT_LIGHT_MODEL", "gemini-3.5-flash-lite")

    async def transcribe(self, user_client, event) -> Tuple[str, str]:
        """Return (transcribed_text, source): telegram_premium | gemini_audio | manual_review_needed | failed."""
        # 1. Try Telegram Premium native transcription first
        tg_text = await self._try_telegram_premium(user_client, event)
        if tg_text:
            return tg_text, "telegram_premium"

        # 2. Privacy gate: block external Gemini Audio upload by default
        if not is_gemini_audio_fallback_allowed():
            logger.info("VoiceTranscriber: Telegram Premium unavailable; Gemini audio fallback disabled by privacy policy.")
            return "[رسالة صوتية — يرجى الاستماع لها والرد يدوياً]", "manual_review_needed"

        # 3. Optional fallback to Gemini native multimodal audio on .ogg bytes (only when explicitly enabled)
        gm_text = await self._try_gemini_audio(user_client, event)
        if gm_text:
            return gm_text, "gemini_audio"

        return "[رسالة صوتية تعذر تفريغها]", "failed"

    async def _try_telegram_premium(self, user_client, event) -> Optional[str]:
        if user_client is None or event is None:
            return None
        try:
            from telethon import events, functions, types
        except Exception:
            return None

        try:
            peer = await event.get_input_chat()
            msg_id = event.id
            result = await user_client(functions.messages.TranscribeAudioRequest(peer=peer, msg_id=msg_id))
            if not getattr(result, "pending", False):
                text = (getattr(result, "text", "") or "").strip()
                return text or None

            transcription_id = getattr(result, "transcription_id", None)
            loop = asyncio.get_running_loop()
            fut = loop.create_future()

            async def _on_update(update):
                if getattr(update, "transcription_id", None) == transcription_id:
                    if not getattr(update, "pending", False) and not fut.done():
                        fut.set_result((getattr(update, "text", "") or "").strip())

            handler = user_client.add_event_handler(_on_update, events.Raw(types.UpdateTranscribedAudio))
            try:
                text = await asyncio.wait_for(fut, timeout=self.timeout_sec)
                return text or None
            except asyncio.TimeoutError:
                logger.info("VoiceTranscriber: Telegram Premium transcription timed out; falling back to Gemini.")
                return None
            finally:
                try:
                    user_client.remove_event_handler(handler)
                except Exception:
                    pass
        except Exception as exc:
            logger.debug(f"VoiceTranscriber: Telegram Premium path unavailable: {exc}")
            return None

    async def _try_gemini_audio(self, user_client, event) -> Optional[str]:
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key or user_client is None or event is None:
            return None

        try:
            from google import genai
            from google.genai import types as gtypes
        except ImportError:
            logger.debug("VoiceTranscriber: google-genai SDK not installed for audio fallback.")
            return None

        buf = io.BytesIO()
        try:
            await user_client.download_media(event.message, file=buf)
            audio_bytes = buf.getvalue()
            if not audio_bytes:
                return None

            client = genai.Client(api_key=api_key)
            resp = await asyncio.to_thread(
                client.models.generate_content,
                model=self.gemini_model,
                contents=[
                    "Transcribe this voice note verbatim in its original language (Arabic or English). Output ONLY the transcript text.",
                    gtypes.Part.from_bytes(data=audio_bytes, mime_type="audio/ogg"),
                ],
            )
            text = (getattr(resp, "text", "") or "").strip()
            return text or None
        except Exception as exc:
            logger.warning(f"VoiceTranscriber: Gemini audio fallback failed: {exc}")
            return None
        finally:
            buf.close()
