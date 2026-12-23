#!/usr/bin/env python3
"""
scripts/set_vps_gemini_key.py
Secure out-of-chat Gemini API key rotator (Windows Laptop -> VPS .env).

Security guarantees:
- Python stdlib only (zero extra dependencies).
- Hidden input via getpass (never echoed, never saved to local disk or Git).
- Secret JSON streamed strictly over SSH stdin (never in CLI arguments).
- Remote timestamped backup (.env.bak.<ts>) with chmod 600 + atomic replacement.
- Promotes NEW key -> GEMINI_API_KEY and safely demotes OLD key -> GEMINI_API_KEY_BACKUP.
- Prints ONLY non-sensitive SHA-256 fingerprints (k0_xxxxxx, k1_yyyyyy).
"""

import argparse
import base64
import getpass
import hashlib
import json
import re
import subprocess
import sys
from typing import Optional, Tuple

DEFAULT_HOST = "root@167.233.246.102"
DEFAULT_KEY = r"C:\Users\NV LAP\Downloads\telegram-saas-key.pem"
DEFAULT_REMOTE_ENV = "/root/Channels-grapping/.env"
DEFAULT_REMOTE_DIR = "/root/Channels-grapping"


def key_fingerprint(idx: int, raw_key: str) -> str:
    digest = hashlib.sha256((raw_key or "").encode("utf-8")).hexdigest()[:6]
    return f"k{idx}_{digest}"


def validate_new_key(raw_key: str) -> str:
    cleaned = (raw_key or "").strip()
    if not cleaned:
        raise ValueError("API key cannot be empty.")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("API key must not contain spaces or newlines.")
    if len(cleaned) < 12:
        raise ValueError("API key looks too short (minimum 12 characters).")
    return cleaned


def _extract_env_value(env_text: str, key_name: str) -> Optional[str]:
    pat = re.compile(rf"^\s*{re.escape(key_name)}\s*=\s*(.*)\s*$")
    for line in env_text.splitlines():
        m = pat.match(line)
        if m:
            val = m.group(1).strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            return val.strip()
    return None


def rotate_gemini_keys_env(existing_text: str, new_key: str) -> Tuple[str, str, str]:
    """
    Pure atomic env rotator:
      - Refuses if existing GEMINI_API_KEY is missing/empty (prevents wiping backup).
      - Refuses if new_key equals current GEMINI_API_KEY (prevents duplicate backup).
      - Sets GEMINI_API_KEY=new_key and GEMINI_API_KEY_BACKUP=old_key.
      - Preserves every other line, comment, and order untouched.
    Returns (updated_env_text, primary_fp, backup_fp).
    """
    clean_new = validate_new_key(new_key)
    old_primary = _extract_env_value(existing_text, "GEMINI_API_KEY")
    if not old_primary:
        raise ValueError("Current VPS GEMINI_API_KEY is missing or empty; aborting rotation safely.")
    if clean_new == old_primary:
        raise ValueError("New key matches current PRIMARY key; refusing to overwrite BACKUP with a duplicate.")

    updates = {
        "GEMINI_API_KEY": clean_new,
        "GEMINI_API_KEY_BACKUP": old_primary,
    }
    out_lines = []
    seen = set()
    for line in existing_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            out_lines.append(line)
            continue
        k = line.split("=", 1)[0].strip()
        if k in updates:
            if k not in seen:
                out_lines.append(f"{k}={updates[k]}")
                seen.add(k)
        else:
            out_lines.append(line)

    if "GEMINI_API_KEY" not in seen:
        out_lines.append(f"GEMINI_API_KEY={updates['GEMINI_API_KEY']}")
    if "GEMINI_API_KEY_BACKUP" not in seen:
        out_lines.append(f"GEMINI_API_KEY_BACKUP={updates['GEMINI_API_KEY_BACKUP']}")

    trailing_nl = "\n" if existing_text.endswith("\n") or not existing_text else "\n"
    return (
        "\n".join(out_lines) + trailing_nl,
        key_fingerprint(0, clean_new),
        key_fingerprint(1, old_primary),
    )


_REMOTE_UPDATER = r'''
import datetime, hashlib, json, os, re, shutil, subprocess, sys, tempfile

payload = json.loads(sys.stdin.read())
env_path = payload["env_path"]
remote_dir = payload["remote_dir"]
new_key = (payload["new_key"] or "").strip()

def fp(idx, val):
    return f"k{idx}_{hashlib.sha256(val.encode('utf-8')).hexdigest()[:6]}"

def extract(text, name):
    pat = re.compile(rf"^\s*{re.escape(name)}\s*=\s*(.*)\s*$")
    for ln in text.splitlines():
        m = pat.match(ln)
        if m:
            v = m.group(1).strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
                v = v[1:-1]
            return v.strip()
    return None

if not new_key or any(c.isspace() for c in new_key) or len(new_key) < 12:
    print("ERROR: Invalid new API key format.", file=sys.stderr)
    sys.exit(2)

with open(env_path, "r", encoding="utf-8") as f:
    existing = f.read()

old_key = extract(existing, "GEMINI_API_KEY")
if not old_key:
    print("ERROR: Current GEMINI_API_KEY is empty on VPS; aborting.", file=sys.stderr)
    sys.exit(3)
if new_key == old_key:
    print("ERROR: New key matches current PRIMARY key; refusing to overwrite BACKUP.", file=sys.stderr)
    sys.exit(4)

orig_stat = os.stat(env_path)
ts = datetime.datetime.utcnow().strftime("%Y%m%d_%H%M%S")
bak_path = f"{env_path}.bak.{ts}"
shutil.copy2(env_path, bak_path)
os.chmod(bak_path, 0o600)
try:
    os.chown(bak_path, orig_stat.st_uid, orig_stat.st_gid)
except Exception:
    pass

updates = {"GEMINI_API_KEY": new_key, "GEMINI_API_KEY_BACKUP": old_key}
out_lines, seen = [], set()
for ln in existing.splitlines():
    s = ln.strip()
    if not s or s.startswith("#") or "=" not in ln:
        out_lines.append(ln)
        continue
    k = ln.split("=", 1)[0].strip()
    if k in updates:
        if k not in seen:
            out_lines.append(f"{k}={updates[k]}")
            seen.add(k)
    else:
        out_lines.append(ln)
for k in ("GEMINI_API_KEY", "GEMINI_API_KEY_BACKUP"):
    if k not in seen:
        out_lines.append(f"{k}={updates[k]}")

new_content = "\n".join(out_lines) + "\n"
fd, tmp_path = tempfile.mkstemp(prefix=".env_rot_", dir=os.path.dirname(env_path))
try:
    with os.fdopen(fd, "w", encoding="utf-8") as tf:
        tf.write(new_content)
    os.chmod(tmp_path, 0o600)
    try:
        os.chown(tmp_path, orig_stat.st_uid, orig_stat.st_gid)
    except Exception:
        pass
    os.replace(tmp_path, env_path)
finally:
    if os.path.exists(tmp_path):
        os.remove(tmp_path)

os.chmod(env_path, 0o600)
try:
    os.chown(env_path, orig_stat.st_uid, orig_stat.st_gid)
except Exception:
    pass
dry_run = extract(new_content, "COPILOT_DRY_RUN") or "unknown"

# Clear stale model circuit breaker keys in Redis
subprocess.run(
    ["sh", "-c", "docker exec leadhunter_redis sh -c 'keys=$(redis-cli --scan --pattern \"copilot:model_cb:*\"); [ -n \"$keys\" ] && echo \"$keys\" | xargs -r redis-cli DEL >/dev/null || true'"],
    check=False,
)

# Recreate worker_validator to reload .env cleanly
subprocess.run(
    ["docker", "compose", "up", "-d", "--no-deps", "--force-recreate", "worker_validator"],
    cwd=remote_dir,
    check=True,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
status = subprocess.check_output(
    ["docker", "ps", "--filter", "name=worker_validator", "--format", "{{.Names}} | {{.Status}}"],
    text=True,
).strip()

print(f"BACKUP_CREATED={os.path.basename(bak_path)} (chmod 600)")
print(f"KEYS_LOADED=2 DISTINCT | Primary={fp(0, new_key)} | Backup={fp(1, old_key)}")
print(f"CONTAINER={status}")
print(f"COPILOT_DRY_RUN={dry_run}")
'''


def main() -> int:
    parser = argparse.ArgumentParser(description="Rotate VPS Gemini API key safely over SSH stdin.")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--ssh-key", default=DEFAULT_KEY)
    parser.add_argument("--remote-env", default=DEFAULT_REMOTE_ENV)
    parser.add_argument("--remote-dir", default=DEFAULT_REMOTE_DIR)
    args = parser.parse_args()

    print("=" * 64)
    print("🔐 Secure Gemini API Key Rotation (Windows -> VPS .env)")
    print("New key is NEVER echoed, NEVER logged, NEVER stored locally.")
    print("=" * 64)
    try:
        raw_new = getpass.getpass("Paste NEW Primary Gemini API Key (hidden): ")
        new_key = validate_new_key(raw_new)
    except ValueError as exc:
        print(f"❌ Validation failed: {exc}", file=sys.stderr)
        return 2

    print(f"Ready: New key fingerprint = {key_fingerprint(0, new_key)}")
    confirm = input("New key -> PRIMARY, Current VPS key -> BACKUP. Proceed? [y/N]: ").strip().lower()
    if confirm not in ("y", "yes"):
        print("Cancelled. No changes made.")
        return 0

    b64_script = base64.b64encode(_REMOTE_UPDATER.encode("utf-8")).decode("ascii")
    remote_cmd = f"python3 -c \"import base64; exec(base64.b64decode('{b64_script}').decode('utf-8'))\""
    payload = json.dumps({
        "env_path": args.remote_env,
        "remote_dir": args.remote_dir,
        "new_key": new_key,
    })

    proc = subprocess.run(
        ["ssh", "-i", args.ssh_key, "-o", "StrictHostKeyChecking=accept-new", args.host, remote_cmd],
        input=payload,
        text=True,
        capture_output=True,
    )
    if proc.stdout:
        print(proc.stdout.strip())
    if proc.returncode != 0:
        if proc.stderr:
            print(proc.stderr.strip(), file=sys.stderr)
        return proc.returncode
    print("\n✅ Rotation completed cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
