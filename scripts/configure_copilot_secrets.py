#!/usr/bin/env python3
"""
scripts/configure_copilot_secrets.py
Secure out-of-chat interactive setup script for AI Sales Copilot secrets & templates.

Security guarantees:
- Zero external dependencies (Python stdlib only).
- Masked input (getpass) for GEMINI_API_KEY and COPILOT_BOT_TOKEN (never echoed).
- Never prints raw keys, never saves secrets to local disk/git.
- Never passes secrets as SSH command-line arguments (JSON payload sent via ssh stdin).
- Atomic backup (.env.bak.<timestamp>) + chmod 600 on the remote VPS .env file.
"""

import argparse
import getpass
import json
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Dict, List, Optional, Tuple

DEFAULT_HOST = "root@167.233.246.102"
DEFAULT_KEY = r"C:\Users\NV LAP\Downloads\telegram-saas-key.pem"
DEFAULT_REMOTE_ENV = "/root/Channels-grapping/.env"
DEFAULT_REMOTE_DIR = "/root/Channels-grapping"

DEFAULT_ADMIN_EXCHANGE = "ارفعني أدمن وافتح عني النشر والمسح فقط 🤝"
DEFAULT_ADMIN_EXTERNAL = "ارفعني أدمن واقفل عني كل الصلاحيات حتى النشر — عشان السيستم يعمل لينك تتبع بس 🤝"

SECTION_HEADER = "# ── AI Sales Copilot ──"


def format_env_value(value: str) -> str:
    """Safely encode a value for .env (escapes newlines as literal \\n and quotes if needed)."""
    raw = str(value).replace("\r\n", "\n").replace("\r", "\n")
    escaped = raw.replace("\\", "\\\\").replace("\n", "\\n")
    if any(ch in escaped for ch in (" ", "#", '"', "'", "\t", ":")):
        escaped = escaped.replace('"', '\\"')
        return f'"{escaped}"'
    return escaped


def merge_env_content(existing_text: str, updates: Dict[str, Optional[str]]) -> str:
    """
    Update existing keys in-place and append missing keys under SECTION_HEADER.
    Preserves 100% of unrelated existing lines/comments. Skips None/empty values.
    """
    clean_updates: Dict[str, str] = {}
    for k, v in updates.items():
        if v is None:
            continue
        s = str(v).strip()
        if s == "":
            continue
        clean_updates[k.strip()] = format_env_value(s)

    if not clean_updates:
        return existing_text

    lines: List[str] = existing_text.splitlines()
    seen = set()
    out_lines: List[str] = []

    for line in lines:
        stripped = line.lstrip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in clean_updates:
                out_lines.append(f"{key}={clean_updates[key]}")
                seen.add(key)
                continue
        out_lines.append(line)

    missing = [k for k in clean_updates.keys() if k not in seen]
    if missing:
        if out_lines and out_lines[-1].strip() != "":
            out_lines.append("")
        if not any(SECTION_HEADER in ln for ln in out_lines):
            out_lines.append(SECTION_HEADER)
        for k in missing:
            out_lines.append(f"{k}={clean_updates[k]}")

    return "\n".join(out_lines) + "\n"


def telegram_api_get(token: str, method: str, timeout: int = 12) -> Dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def telegram_api_send(token: str, chat_id: int, text: str, timeout: int = 12) -> bool:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps({"chat_id": int(chat_id), "text": text}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        return bool(data.get("ok"))


def verify_bot_token(token: str) -> Tuple[bool, str]:
    try:
        data = telegram_api_get(token, "getMe")
        if data.get("ok"):
            username = data["result"].get("username", "unknown")
            return True, f"@{username}"
        return False, str(data.get("description", "invalid token"))
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError) as exc:
        return False, str(exc)


def detect_owner_id_from_updates(token: str) -> Optional[int]:
    try:
        data = telegram_api_get(token, "getUpdates")
        if not data.get("ok"):
            return None
        for upd in reversed(data.get("result", [])):
            msg = upd.get("message") or upd.get("edited_message") or {}
            from_user = msg.get("from") or {}
            uid = from_user.get("id")
            if uid:
                return int(uid)
    except Exception:
        return None
    return None


def read_multiline(prompt: str) -> str:
    print(prompt)
    print("(اكتب السطور واضغط Enter مرتين متتاليتين للحفظ، أو Enter مباشرة للتخطي)")
    buf: List[str] = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if line == "":
            break
        buf.append(line)
    return "\n".join(buf).strip()


def build_remote_updater_script() -> str:
    """Remote Python script executed via ssh stdin-safe payload."""
    return r'''
import json, os, shutil, sys, time
from pathlib import Path

payload = json.loads(sys.stdin.read())
env_path = Path(payload["remote_env"])
updates = payload["updates"]

existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""

def fmt(v):
    raw = str(v).replace("\r\n", "\n").replace("\r", "\n")
    esc = raw.replace("\\", "\\\\").replace("\n", "\\n")
    if any(ch in esc for ch in (" ", "#", '"', "'", "\t", ":")):
        esc = esc.replace('"', '\\"')
        return f'"{esc}"'
    return esc

clean = {k.strip(): fmt(str(v).strip()) for k, v in updates.items() if v is not None and str(v).strip() != ""}
lines = existing.splitlines()
seen = set()
out = []
for line in lines:
    st = line.lstrip()
    if st and not st.startswith("#") and "=" in st:
        key = st.split("=", 1)[0].strip()
        if key in clean:
            out.append(f"{key}={clean[key]}")
            seen.add(key)
            continue
    out.append(line)

missing = [k for k in clean if k not in seen]
header = "# ── AI Sales Copilot ──"
if missing:
    if out and out[-1].strip() != "":
        out.append("")
    if not any(header in ln for ln in out):
        out.append(header)
    for k in missing:
        out.append(f"{k}={clean[k]}")

if env_path.exists():
    bak = env_path.with_name(f".env.bak.{int(time.time())}")
    shutil.copy2(env_path, bak)
    os.chmod(bak, 0o600)

tmp = env_path.with_name(".env.tmp_copilot")
tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
os.chmod(tmp, 0o600)
try:
    os.chown(tmp, 1000, 1000)
except Exception:
    pass
os.replace(tmp, env_path)
print("REMOTE_ENV_UPDATED_KEYS:" + ",".join(clean.keys()))
'''


def push_env_over_ssh(host: str, key_path: str, remote_env: str, updates: Dict[str, str]) -> None:
    payload = json.dumps({"remote_env": remote_env, "updates": updates}).encode("utf-8")
    remote_cmd = "python3 - <<'PYEOF'\n" + build_remote_updater_script() + "\nPYEOF"
    # Pass remote_cmd via ssh arg and JSON payload strictly via stdin?
    # Note: heredoc uses stdin, so pass script via base64 inside command and JSON strictly via stdin!
    import base64
    b64_script = base64.b64encode(build_remote_updater_script().encode("utf-8")).decode("ascii")
    safe_cmd = f"python3 -c \"import base64; exec(base64.b64decode('{b64_script}').decode('utf-8'))\""

    proc = subprocess.run(
        ["ssh", "-i", key_path, "-o", "StrictHostKeyChecking=no", host, safe_cmd],
        input=payload,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"SSH update failed (exit {proc.returncode}): {err}")
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    print(f"✅ {out}")


def recreate_remote_containers(host: str, key_path: str, remote_dir: str) -> None:
    cmd = f"cd {remote_dir} && docker compose up -d --no-deps --force-recreate worker_validator dashboard"
    proc = subprocess.run(
        ["ssh", "-i", key_path, "-o", "StrictHostKeyChecking=no", host, cmd],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Container recreate failed: {proc.stderr.strip()}")
    print("✅ تم إعادة إنشاء وتشغيل worker_validator و dashboard بالمتغيرات الجديدة.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure AI Sales Copilot secrets securely over SSH stdin.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--key", default=DEFAULT_KEY)
    parser.add_argument("--remote-env", default=DEFAULT_REMOTE_ENV)
    parser.add_argument("--remote-dir", default=DEFAULT_REMOTE_DIR)
    args = parser.parse_args()

    print("=" * 60)
    print("🔐 إعداد مفاتيح AI Sales Copilot بشكل آمن (خارج الشات)")
    print("لن يُطبع أي مفتاح على الشاشة ولن يُحفظ على جهازك أو في Git.")
    print("=" * 60)

    updates: Dict[str, str] = {}

    # Step A: Bot Token & Owner ID
    bot_token = getpass.getpass("\n1) الصق COPILOT_BOT_TOKEN من @BotFather (مخفي، Enter للتخطي): ").strip()
    verified_bot_token = ""
    owner_id_int: Optional[int] = None

    if bot_token:
        ok, info = verify_bot_token(bot_token)
        if not ok:
            print(f"❌ التوكن غير صالح أو تعذر التحقق: {info}")
            return 1
        print(f"✅ تم التحقق من البوت بنجاح: {info}")
        updates["COPILOT_BOT_TOKEN"] = bot_token
        verified_bot_token = bot_token

        input(f"\nافتح البوت {info} في تيليجرام واضغط Start (/start) ثم اضغط Enter هنا لاكتشاف الـ ID تلقائياً...")
        detected = detect_owner_id_from_updates(bot_token)
        if detected:
            confirm = input(f"تم اكتشاف ID حسابك: {detected} — اعتماد هذا الرقم؟ [Y/n]: ").strip().lower()
            if confirm in ("", "y", "yes"):
                owner_id_int = detected
        if owner_id_int is None:
            raw_id = input("اكتب TAMER_OWNER_TELEGRAM_ID الرقمي يدوياً (Enter للتخطي): ").strip()
            if raw_id.isdigit():
                owner_id_int = int(raw_id)
    else:
        raw_id = input("TAMER_OWNER_TELEGRAM_ID الرقمي (Enter للتخطي): ").strip()
        if raw_id.isdigit():
            owner_id_int = int(raw_id)

    if owner_id_int:
        updates["TAMER_OWNER_TELEGRAM_ID"] = str(owner_id_int)
        extra_ids = input("IDs حسابات إضافية مسموح لها بالتحكم (مفصولة بفاصلة، Enter للتخطي): ").strip()
        all_ids = [str(owner_id_int)]
        for part in extra_ids.replace(";", ",").split(","):
            p = part.strip()
            if p.isdigit() and p not in all_ids:
                all_ids.append(p)
        updates["TAMER_OWNER_TELEGRAM_IDS"] = ",".join(all_ids)
        updates["COPILOT_ALLOW_MAIN_ACCOUNT"] = "true"

    # Step B: Gemini API Key
    gemini_key = getpass.getpass("\n2) الصق GEMINI_API_KEY (مخفي، يبدأ بـ AQ. — Enter للتخطي): ").strip()
    if gemini_key:
        updates["GEMINI_API_KEY"] = gemini_key
        print("✅ تم استلام GEMINI_API_KEY بأمان (لن يُطبع).")

    # Step C: Locked templates
    print("\n3) قوالب الدفع والأدمن المحقونة برمجياً فقط (لا تُرسل لـ Gemini أبداً):")
    binance_tpl = read_multiline("قالب Binance Pay / USDT:")
    if binance_tpl:
        updates["BINANCE_PAYMENT_TEMPLATE"] = binance_tpl

    adm_ex = input(f"قالب أدمن التبادل (Enter للافتراضي: {DEFAULT_ADMIN_EXCHANGE}): ").strip()
    updates["ADMIN_REQUEST_EXCHANGE_TEMPLATE"] = adm_ex or DEFAULT_ADMIN_EXCHANGE

    adm_ext = input(f"قالب أدمن النشر الخارجي (Enter للافتراضي: {DEFAULT_ADMIN_EXTERNAL}): ").strip()
    updates["ADMIN_REQUEST_EXTERNAL_TEMPLATE"] = adm_ext or DEFAULT_ADMIN_EXTERNAL

    addlist = input("رابط مجلد شبكتك TAMER_ADDLIST_URL (اختياري، Enter للتخطي): ").strip()
    if addlist:
        updates["TAMER_ADDLIST_URL"] = addlist

    # Step D: Operating Mode
    print("\n4) وضع التشغيل:")
    enabled_in = input("COPILOT_ENABLED [true/false] (الافتراضي true): ").strip().lower()
    updates["COPILOT_ENABLED"] = enabled_in if enabled_in in ("true", "false") else "true"

    dry_in = input("COPILOT_DRY_RUN [true/false] (الافتراضي true للتجربة الآمنة بدون إرسال فعلي): ").strip().lower()
    updates["COPILOT_DRY_RUN"] = dry_in if dry_in in ("true", "false") else "true"

    model_in = input("COPILOT_MODEL (الافتراضي gemini-3.5-flash-lite): ").strip()
    updates["COPILOT_MODEL"] = model_in or "gemini-3.5-flash-lite"

    print("\nجارٍ تحديث ملف .env على السيرفر بشكل ذرّي (مع نسخة احتياطية .env.bak)...")
    push_env_over_ssh(args.host, args.key, args.remote_env, updates)

    reload_ans = input("\nإعادة تشغيل الحاويات الآن لتحميل المتغيرات الجديدة (--force-recreate)؟ [Y/n]: ").strip().lower()
    if reload_ans in ("", "y", "yes"):
        recreate_remote_containers(args.host, args.key, args.remote_dir)

    if verified_bot_token and owner_id_int:
        try:
            ok = telegram_api_send(
                verified_bot_token,
                owner_id_int,
                f"✅ تم ربط بوت المساعد بنجاح!\n• COPILOT_ENABLED={updates['COPILOT_ENABLED']}\n• COPILOT_DRY_RUN={updates['COPILOT_DRY_RUN']}\n• MODEL={updates['COPILOT_MODEL']}\nجرّب إرسال /status هنا.",
            )
            if ok:
                print("✅ تم إرسال رسالة اختبار مباشرة لبوت التحكم الخاص بك في تيليجرام!")
        except Exception as exc:
            print(f"⚠️ تعذر إرسال رسالة الاختبار: {exc}")

    print("\n🎉 اكتمل الإعداد بنجاح وأمان.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
