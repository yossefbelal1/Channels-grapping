"""
tg_manager.py — Centralized Telegram Client & Request Manager

Production-Hardened Features:
- Distributed Session Locking with host:pid:uuid ownership & atomic Lua release
- Automatic Lock Renewal Heartbeat
- Atomic Sliding-Window Rate Limiter via Redis Lua
- Granular FloodWait Classification (transient backoff vs cooldown vs quarantine)
- Bounded Iterative Failover (zero recursive call stacks)
- Full Backward-Compatibility for all existing callers
"""

import os
import sys
import json
import random
import time
import uuid
import socket
import asyncio
import logging
from typing import Optional, Dict, Any, List, Tuple
from datetime import datetime, timezone
import redis
from telethon import TelegramClient, errors

from app.core.telegram_pool import (
    AccountState,
    AccountPoolManager,
    RetryPolicy,
    MembershipManager
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s'
)

class SearchPostsUnsupportedError(Exception):
    """Raised when channels.searchPosts is unsupported, restricted, or unavailable in the API."""
    pass


# ── Centralized Rate Limits & Self-Healing Lock Defaults ──────────────────────
DEFAULT_MAX_REQUESTS_PER_HOUR = int(os.getenv("TELEGRAM_MAX_REQUESTS_PER_HOUR", "300"))
LOCK_TTL_SECONDS = int(os.getenv("TELEGRAM_SESSION_LOCK_TTL", "30"))
LOCK_HEARTBEAT_INTERVAL = float(
    os.getenv("TELEGRAM_LOCK_HEARTBEAT_INTERVAL", str(max(1, LOCK_TTL_SECONDS // 3)))
)
LOCK_ACQUIRE_TIMEOUT_SECONDS = float(os.getenv("TELEGRAM_SESSION_LOCK_ACQUIRE_TIMEOUT", "40"))
LOCK_ACQUIRE_RETRY_INTERVAL = float(os.getenv("TELEGRAM_SESSION_LOCK_RETRY_INTERVAL", "2"))

# ── Atomic Redis Lua Scripts ──────────────────────────────────────────────────
# 1. Atomic Lock Release (Compare and Delete)
LUA_RELEASE_LOCK = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
else
    return 0
end
"""

# 2. Atomic Lock Renewal (Compare and Expire)
LUA_RENEW_LOCK = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], ARGV[2])
else
    return 0
end
"""

# 3. Atomic Sliding-Window Rate Limiter
LUA_RATE_LIMIT = """
local key = KEYS[1]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local max_limit = tonumber(ARGV[3])
local clear_before = now - window

-- Clean entries older than current sliding window
redis.call('ZREMRANGEBYSCORE', key, '-inf', clear_before)

local current_count = redis.call('ZCARD', key)
if current_count < max_limit then
    local seq = redis.call('INCR', key .. ':seq')
    redis.call('ZADD', key, now, now .. ':' .. seq)
    redis.call('EXPIRE', key, window + 60)
    return 1
else
    return 0
end
"""


def validate_telegram_credentials(session_name: str, api_id, api_hash: str):
    """
    Validates api_id and api_hash.
    Rejects placeholder values like 123456, your_telegram_api_hash_here, empty or invalid values.
    Raises ValueError with a clear explanation if invalid.
    """
    if api_id is None or api_hash is None:
        raise ValueError(
            f"CRITICAL CONFIG ERROR: Session '{session_name}' has missing api_id or api_hash. "
            f"Please check accounts.json or environment variables."
        )

    api_id_str = str(api_id).strip()
    api_hash_str = str(api_hash).strip()

    if not api_id_str or not api_hash_str:
        raise ValueError(
            f"CRITICAL CONFIG ERROR: Session '{session_name}' has empty api_id or api_hash."
        )

    try:
        api_id_int = int(api_id_str)
    except ValueError:
        raise ValueError(
            f"CRITICAL CONFIG ERROR: Session '{session_name}' has non-integer api_id '{api_id_str}'."
        )

    if api_id_int == 123456:
        raise ValueError(
            f"CRITICAL CONFIG ERROR: Session '{session_name}' is using placeholder api_id '123456'. "
            f"Please update accounts.json or .env with your actual Telegram API ID from https://my.telegram.org."
        )

    placeholder_hashes = [
        "your_telegram_api_hash_here",
        "your_api_hash_here",
        "your_api_hash"
    ]
    if api_hash_str.lower() in placeholder_hashes or len(api_hash_str) < 10:
        raise ValueError(
            f"CRITICAL CONFIG ERROR: Session '{session_name}' is using a placeholder or invalid api_hash '{api_hash_str}'. "
            f"Please update accounts.json or .env with your actual Telegram API Hash from https://my.telegram.org."
        )


def get_session_path(session_name: str) -> str:
    """
    Resolves the writable session file path.
    Checks and targets a 'sessions' subdirectory first.
    Falls back to user home directory or /tmp if the directory is not writable.
    """
    if not session_name:
        return "default_session"
    if os.path.isabs(session_name) or '/' in session_name or '\\' in session_name:
        return session_name

    sessions_dir = "sessions"
    try:
        os.makedirs(sessions_dir, exist_ok=True)
        test_file = os.path.join(sessions_dir, f".write_test_{session_name}")
        with open(test_file, 'w') as f:
            f.write('check')
        os.remove(test_file)
        return os.path.join(sessions_dir, session_name)
    except (IOError, OSError):
        try:
            test_file = f".write_test_{session_name}"
            with open(test_file, 'w') as f:
                f.write('check')
            os.remove(test_file)
            return session_name
        except (IOError, OSError):
            home_dir = os.path.expanduser("~")
            fallback_dir = os.path.join(home_dir, ".telegram_sessions")
            try:
                os.makedirs(fallback_dir, exist_ok=True)
                return os.path.join(fallback_dir, session_name)
            except Exception:
                tmp_dir = os.path.join("/tmp", ".telegram_sessions")
                os.makedirs(tmp_dir, exist_ok=True)
                return os.path.join(tmp_dir, session_name)


class TelegramManager:
    """
    Centralized Request Manager for multiple Telegram accounts.
    Manages rate limits, dynamic health scoring, adaptive jitter, atomic distributed locks,
    and automatic bounded failovers.
    """

    def __init__(
        self,
        redis_conn: redis.Redis,
        session_name: str = None,
        worker_type: str = None,
        shutdown_event: Optional[asyncio.Event] = None,
        on_lock_lost=None,
    ):
        self.redis_conn = redis_conn
        self.session_name = session_name
        self.worker_type = worker_type
        self.shutdown_event = shutdown_event
        self.on_lock_lost = on_lock_lost
        self._lock_lost = False
        self.accounts = []
        self.clients = {}
        
        # Production-grade unique per-process owner identifier (hostname:pid:full_uuid4)
        hostname = socket.gethostname() or "unknown_host"
        self.owner_id = f"{hostname}:{os.getpid()}:{uuid.uuid4().hex}"
        self.lock_value = self.owner_id  # Backward-compatible alias
        
        # Registered Lua scripts
        self._lua_release = self.redis_conn.register_script(LUA_RELEASE_LOCK)
        self._lua_renew = self.redis_conn.register_script(LUA_RENEW_LOCK)
        self._lua_ratelimit = self.redis_conn.register_script(LUA_RATE_LIMIT)
        
        self.heartbeat_tasks = {}
        
        # Hardened account pool & retry components (v7)
        self.pool_mgr = AccountPoolManager(self.redis_conn)
        self.retry_policy = RetryPolicy()
        self.membership_mgr = MembershipManager(redis_conn=self.redis_conn)

        self.load_account()

    def load_account(self):
        """
        Loads the assigned session + any backup accounts of the same worker type from accounts.json.
        Backup accounts are identified by role field: backup_<session_type>.
        """
        session_to_load = self.session_name
        if not session_to_load:
            session_to_load = os.getenv("SESSION_NAME")

        if not session_to_load:
            session_to_load = "validator_session"

        self.session_name = session_to_load
        json_path = "accounts.json"
        primary_account = None
        backup_accounts = []

        w_type = self.worker_type
        if not w_type:
            w_type = session_to_load.replace("_session", "")
        backup_role = f"backup_{w_type}"
        backup_roles = [backup_role]

        if os.path.exists(json_path):
            try:
                with open(json_path, 'r') as f:
                    all_accounts = json.load(f)
                for acc in all_accounts:
                    if acc.get("session_name") == session_to_load:
                        primary_account = acc
                    elif acc.get("role") in backup_roles:
                        backup_accounts.append(acc)
                    # Only load accounts explicitly designated as backups for this worker type
            except Exception as e:
                logging.error(f"Error reading accounts.json: {e}")

        if primary_account:
            self.accounts = [primary_account] + backup_accounts
            logging.info(f"Loaded primary session '{session_to_load}' + {len(backup_accounts)} backup account(s) for worker type '{w_type}'.")
        else:
            api_id = os.getenv("API_ID")
            api_hash = os.getenv("API_HASH")
            if api_id and api_hash:
                self.accounts = [
                    {
                        "session_name": session_to_load,
                        "api_id": int(api_id),
                        "api_hash": api_hash
                    }
                ]
                logging.info(f"Loaded assigned account configuration '{session_to_load}' from .env parameters.")
            else:
                logging.error(f"No Telegram account configuration found for session: {session_to_load}")

        for acc in self.accounts:
            validate_telegram_credentials(acc.get("session_name"), acc.get("api_id"), acc.get("api_hash"))

    async def initialize_clients(self):
        """
        Initializes Telethon clients for configured accounts using safe writable session paths.
        """
        for acc in self.accounts:
            session_name = acc["session_name"]
            api_id = acc["api_id"]
            api_hash = acc["api_hash"]

            session_path = get_session_path(session_name)
            client = TelegramClient(session_path, api_id, api_hash)
            client.flood_sleep_threshold = int(os.getenv("TELEGRAM_FLOOD_SLEEP_THRESHOLD", "120"))
            self.clients[session_name] = client

            if not self.redis_conn.exists(f"health:{session_name}:score"):
                self.redis_conn.set(f"health:{session_name}:score", 100)
                self.redis_conn.set(f"health:{session_name}:joins_today", 0)

    # ── Distributed Locking (P0 Self-Healing) ─────────────────────────────────

    def _trigger_lock_lost(self, session_name: str, reason: str):
        """Fail-safe handler invoked when distributed session lock ownership is lost."""
        self._lock_lost = True
        logging.critical(
            f"CRITICAL: Session lock '{session_name}' ownership LOST (Owner: {self.owner_id}, reason={reason}). "
            f"Triggering fail-safe shutdown to prevent concurrent Telegram session access!"
        )
        if self.shutdown_event is not None:
            try:
                self.shutdown_event.set()
            except Exception:
                pass
        if callable(self.on_lock_lost):
            try:
                self.on_lock_lost(session_name, reason)
            except TypeError:
                try:
                    self.on_lock_lost(session_name)
                except Exception as cb_err:
                    logging.error(f"Error inside on_lock_lost callback: {cb_err}")
            except Exception as cb_err:
                logging.error(f"Error inside on_lock_lost callback: {cb_err}")

    async def acquire_lock(
        self,
        session_name: str,
        ttl: int = LOCK_TTL_SECONDS,
        acquire_timeout: Optional[float] = None,
        retry_interval: Optional[float] = None,
        heartbeat_interval: Optional[float] = None,
        shutdown_event: Optional[asyncio.Event] = None,
    ):
        """
        Atomically acquires a distributed Redis session lock with per-process ownership tracking,
        startup retry window for hard-crash TTL recovery, and background heartbeat renewal.
        """
        lock_key = f"lock:session:{session_name}"
        timeout_s = LOCK_ACQUIRE_TIMEOUT_SECONDS if acquire_timeout is None else max(0.0, float(acquire_timeout))
        interval_s = LOCK_ACQUIRE_RETRY_INTERVAL if retry_interval is None else max(0.05, float(retry_interval))
        stop_ev = shutdown_event if shutdown_event is not None else self.shutdown_event
        started_at = time.monotonic()

        while True:
            success = self.redis_conn.set(lock_key, self.owner_id, ex=ttl, nx=True)
            if success:
                break

            # Atomic compare-and-expire for safe same-process re-entry
            try:
                reentered = self._lua_renew(keys=[lock_key], args=[self.owner_id, ttl])
            except Exception:
                reentered = 0
            if reentered == 1:
                break

            if stop_ev is not None and stop_ev.is_set():
                raise asyncio.CancelledError(f"Shutdown requested while waiting for session lock '{session_name}'.")

            try:
                current_owner = self.redis_conn.get(lock_key)
            except Exception:
                current_owner = "unknown"
            try:
                cur_ttl = self.redis_conn.ttl(lock_key)
            except Exception:
                cur_ttl = -1

            elapsed = time.monotonic() - started_at
            if elapsed >= timeout_s:
                raise RuntimeError(
                    f"SESSION CONCURRENCY LOCK ERROR: Telethon session '{session_name}' is currently held "
                    f"by another instance ({current_owner}, ttl={cur_ttl}s) after waiting {elapsed:.1f}s. "
                    f"Access denied to protect SQLite session."
                )

            sleep_s = min(interval_s, max(0.05, timeout_s - elapsed))
            logging.warning(
                f"⏳ Session lock '{session_name}' held by {current_owner} (ttl={cur_ttl}s); "
                f"retrying in {sleep_s:.1f}s ({elapsed:.1f}/{timeout_s:.0f}s)..."
            )
            if stop_ev is not None:
                try:
                    await asyncio.wait_for(stop_ev.wait(), timeout=sleep_s)
                    raise asyncio.CancelledError(f"Shutdown requested while waiting for session lock '{session_name}'.")
                except asyncio.TimeoutError:
                    pass
            else:
                await asyncio.sleep(sleep_s)

        self._lock_lost = False
        logging.info(
            f"🔒 Acquired distributed session lock for '{session_name}' "
            f"(Owner: {self.owner_id}, TTL: {ttl}s)."
        )

        # Stop any existing heartbeat for this session before creating a new one
        if session_name in self.heartbeat_tasks and not self.heartbeat_tasks[session_name].done():
            self.heartbeat_tasks[session_name].cancel()

        hb_interval = (
            float(heartbeat_interval)
            if heartbeat_interval is not None
            else min(LOCK_HEARTBEAT_INTERVAL, max(1.0, float(ttl) / 3.0))
        )
        self.heartbeat_tasks[session_name] = asyncio.create_task(
            self._lock_heartbeat_loop(session_name, lock_key, ttl, hb_interval)
        )

    async def _lock_heartbeat_loop(
        self,
        session_name: str,
        lock_key: str,
        ttl: int,
        heartbeat_interval: Optional[float] = None,
    ):
        """
        Background heartbeat that periodically extends lock TTL using atomic Lua renewal.
        Triggers fail-safe shutdown if ownership is lost (lock_lost) or Redis stays unreachable past TTL.
        """
        interval = (
            float(heartbeat_interval)
            if heartbeat_interval is not None
            else min(LOCK_HEARTBEAT_INTERVAL, max(1.0, float(ttl) / 3.0))
        )
        last_renew_ok = time.monotonic()
        while True:
            try:
                await asyncio.sleep(interval)
                res = self._lua_renew(keys=[lock_key], args=[self.owner_id, ttl])
                if res == 1:
                    last_renew_ok = time.monotonic()
                    continue
                self._trigger_lock_lost(session_name, f"ownership_lost (lua_renew={res})")
                break
            except asyncio.CancelledError:
                break
            except Exception as e:
                elapsed_since_ok = time.monotonic() - last_renew_ok
                logging.error(
                    f"Error in lock renewal heartbeat for '{session_name}' "
                    f"(elapsed_since_ok={elapsed_since_ok:.1f}s/{ttl}s): {e}"
                )
                if elapsed_since_ok >= float(ttl):
                    self._trigger_lock_lost(session_name, f"redis_error_past_ttl ({e})")
                    break
                await asyncio.sleep(min(2.0, max(0.05, interval / 2.0)))

    def release_lock(self, session_name: str) -> bool:
        """
        Releases the session lock atomically via Lua script ONLY if this instance is the owner.
        """
        if session_name in self.heartbeat_tasks:
            task = self.heartbeat_tasks.pop(session_name, None)
            if task and not task.done():
                task.cancel()

        lock_key = f"lock:session:{session_name}"
        try:
            res = self._lua_release(keys=[lock_key], args=[self.owner_id])
            if res == 1:
                logging.info(
                    f"🔓 Successfully released distributed lock for '{session_name}' "
                    f"(Owner: {self.owner_id})."
                )
                return True
            logging.debug(
                f"Lock for '{session_name}' was not held by {self.owner_id} or already expired (lua_release={res})."
            )
            return False
        except Exception as e:
            logging.error(f"Error during atomic lock release for '{session_name}': {e}")
            return False

    async def release_lock_async(self, session_name: str) -> bool:
        """Cancels and awaits heartbeat task cleanly, then releases lock atomically."""
        task = self.heartbeat_tasks.pop(session_name, None)
        if task and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=2.0)
            except asyncio.TimeoutError:
                pass
        return self.release_lock(session_name)

    # ── Health & Cooldowns ────────────────────────────────────────────────────

    async def health_recovery_loop(self):
        """
        Periodically recovers health scores of all sessions (+5 health every 10 minutes).
        """
        while True:
            try:
                await asyncio.sleep(600)
                for acc in self.accounts:
                    session_name = acc["session_name"]
                    self.update_health_score(session_name, 5)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logging.error(f"Error in health recovery loop: {e}")
                await asyncio.sleep(60)

    async def start_all(self):
        """
        Connects and authenticates the primary client safely without removing locks of other workers.
        """
        await self.initialize_clients()

        primary_session = self.session_name
        
        # Reset health score for primary session on clean start
        self.redis_conn.set(f"health:{primary_session}:score", 100)

        client = self.clients.get(primary_session)
        if not client:
            raise RuntimeError(f"Primary session '{primary_session}' client not initialized.")

        try:
            await self.acquire_lock(primary_session)
            logging.info(f"Connecting Telethon primary session: {primary_session}...")
            await client.connect()
            authorized = await client.is_user_authorized()
            if not authorized:
                raise RuntimeError(
                    f"TELEGRAM AUTHENTICATION ERROR: Primary session '{primary_session}' is not authorized. "
                    f"Please run 'python login.py' to authenticate."
                )
            logging.info(f"Starting Telethon primary session: {primary_session}...")
            await client.start()
            logging.info(f"Primary client '{primary_session}' connected and authorized.")
        except Exception as e:
            logging.error(f"Failed to start primary client '{primary_session}': {e}")
            try:
                if client.is_connected():
                    await client.disconnect()
            except Exception:
                pass
            self.release_lock(primary_session)
            self.redis_conn.set(f"health:{primary_session}:score", 0)
            raise e

        asyncio.create_task(self.health_recovery_loop())

    async def disconnect_all(self):
        """
        Gracefully disconnects all client sessions, stops heartbeats, and releases locks atomically.
        """
        for session_name, client in list(self.clients.items()):
            try:
                if client.is_connected():
                    logging.info(f"Disconnecting client: {session_name}...")
                    await asyncio.wait_for(client.disconnect(), timeout=3.0)
            except Exception as e:
                logging.warning(f"Error disconnecting client {session_name}: {e}")
            finally:
                await self.release_lock_async(session_name)
        for pending_session in list(self.heartbeat_tasks.keys()):
            await self.release_lock_async(pending_session)
        self.clients.clear()

    def get_health_score(self, session_name: str) -> int:
        """Retrieves health score from Redis, defaulting to 100."""
        score = self.redis_conn.get(f"health:{session_name}:score")
        if score is None:
            return 100
        try:
            return int(score)
        except ValueError:
            return 100

    def update_health_score(self, session_name: str, delta: int):
        """Modifies account health score (capped between 0 and 100)."""
        current = self.get_health_score(session_name)
        new_score = min(100, max(0, current + delta))
        self.redis_conn.set(f"health:{session_name}:score", new_score)

    async def sleep_adaptive_jitter(self, session_name: str, shutdown_event: asyncio.Event):
        """Calculates and sleeps an adaptive jitter delay based on account health."""
        health = self.get_health_score(session_name)
        if health >= 80:
            jitter = random.randint(4, 8)
        elif health >= 50:
            jitter = random.randint(5, 10)
        elif health >= 30:
            jitter = random.randint(10, 25)
        else:
            jitter = random.randint(25, 60)

        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=jitter)
        except asyncio.TimeoutError:
            pass

    # ── Atomic Rate Limiter (P0 Hardened) ─────────────────────────────────────

    def check_request_limit(self, session_name: str, max_requests: int = DEFAULT_MAX_REQUESTS_PER_HOUR, window: int = 3600) -> bool:
        """
        Enforces rate limiting using an atomic Redis sliding-window log.
        Fails CLOSED on Redis/Lua errors to protect Telegram accounts from bans.
        """
        key = f"limit:{session_name}:requests_sliding"
        now = time.time()
        try:
            allowed = self._lua_ratelimit(keys=[key], args=[now, window, max_requests])
            return bool(allowed == 1)
        except Exception as e:
            logging.error(f"Rate limiter Redis/Lua error for '{session_name}': {e}. Failing CLOSED to prevent Telegram account bans.")
            return False

    def is_rate_limited(self, name: str) -> bool:
        """Returns True if the given session is currently in a cooldown or FloodWait window."""
        until_ts = self.redis_conn.get(f"health:{name}:rate_limited_until")
        if until_ts:
            try:
                return time.time() < float(until_ts)
            except ValueError:
                pass
        return False

    def get_healthiest_session(self, preferred_session: str = None) -> str:
        """Finds the healthiest available session name not currently rate-limited."""
        if preferred_session and preferred_session in self.clients:
            if self.get_health_score(preferred_session) >= 30 and not self.is_rate_limited(preferred_session):
                return preferred_session

        best_session = None
        best_score = -1

        for name in self.clients.keys():
            if is_rate_limited(name):
                continue
            score = self.get_health_score(name)
            if score > best_score:
                best_score = score
                best_session = name

        if best_session and best_score >= 30:
            return best_session

        if preferred_session and preferred_session in self.clients:
            return preferred_session
        return best_session or (list(self.clients.keys())[0] if self.clients else None)

    def mark_account_banned(self, session_name: str):
        """Marks an account as permanently banned in Redis."""
        self.redis_conn.set(f"health:{session_name}:score", 0)
        self.redis_conn.set(f"health:{session_name}:banned", "1", ex=86400 * 30)
        logging.critical(f"🚨 ACCOUNT BANNED: Session '{session_name}' marked as permanently banned. Rotating to backup.")

    def is_account_banned(self, session_name: str) -> bool:
        """Returns True if this account is marked as banned in Redis."""
        return self.redis_conn.get(f"health:{session_name}:banned") == "1"

    # ── Bounded Iterative Request Execution (P0 Hardened) ─────────────────────

    async def execute_request(self, preferred_session: str, request_func, *args, **kwargs):
        """
        Executes a Telegram API call using a bounded iterative retry/failover loop.
        Zero recursion, robust distributed locking, atomic rate limiting, and granular FloodWait handling.
        """
        shutdown_event = kwargs.pop('shutdown_event', asyncio.Event())
        
        # Clean internal kwargs
        target_kwargs = {k: v for k, v in kwargs.items() if not k.startswith('_') and k != 'shutdown_event'}

        attempted_sessions = set()
        
        # ── Two-Way Strict Isolation Guard ────────────────────────────────────
        # Guard 1: If campaign/outreach or preferred_session is user_session,
        # ONLY user_session is permitted. Zero failover to helper accounts.
        outbound_names = {'send_message', 'send_file', 'forward_messages', 'send_telegram_message'}
        func_name = getattr(request_func, '__name__', '')
        is_outbound_request = (func_name in outbound_names) or (self.worker_type == 'campaign')

        if is_outbound_request or preferred_session == 'user_session':
            total_candidates = ['user_session']
        else:
            # Guard 2: For discovery/scraping/radar/graph, EXCLUDE user_session from candidate pool.
            # Tamer's account must never be used as a generic failover for bulk discovery.
            total_candidates = [k for k in self.clients.keys() if k != 'user_session']
            if preferred_session and preferred_session != 'user_session' and preferred_session not in total_candidates:
                total_candidates.insert(0, preferred_session)

        max_session_attempts = max(1, len(total_candidates))

        last_exception = None

        for attempt_idx in range(max_session_attempts):
            if shutdown_event.is_set():
                return None

            # 1. Select healthiest, least-loaded available candidate (v7 Account Pool)
            eligible_candidates = [
                name for name in total_candidates
                if name not in attempted_sessions and not self.is_account_banned(name) and not self.is_rate_limited(name)
            ]
            if not eligible_candidates:
                quarantined = [name for name in total_candidates if self.is_rate_limited(name)]
                if quarantined:
                    wait_times = []
                    for q_name in quarantined:
                        u_ts = self.redis_conn.get(f"health:{q_name}:rate_limited_until")
                        if u_ts:
                            try:
                                rem = float(u_ts) - time.time()
                                if rem > 0:
                                    wait_times.append(rem)
                            except ValueError:
                                pass
                    min_wait = min(wait_times) if wait_times else 60
                    logging.warning(f"All candidate sessions {total_candidates} are rate-limited or in cooldown. Earliest expiry in {int(min_wait)}s.")
                break # All candidates exhausted

            if preferred_session and preferred_session in eligible_candidates:
                session_name = preferred_session
            else:
                session_name = self.pool_mgr.select_least_loaded(eligible_candidates)
                if not session_name:
                    session_name = eligible_candidates[0]

            attempted_sessions.add(session_name)
            client = self.clients.get(session_name)
            if not client:
                continue

            # 2. Dynamic connection for backup sessions
            if not client.is_connected():
                logging.info(f"⚡ Connecting dynamically to session '{session_name}'...")
                try:
                    await self.acquire_lock(session_name)
                    await client.connect()
                    if not await client.is_user_authorized():
                        raise RuntimeError(f"Session '{session_name}' is not authorized.")
                    await client.start()
                    logging.info(f"⚡ Session '{session_name}' connected and authenticated.")
                except Exception as conn_err:
                    logging.error(f"Failed to connect to session '{session_name}': {conn_err}")
                    try:
                        if client.is_connected():
                            await client.disconnect()
                    except Exception:
                        pass
                    self.release_lock(session_name)
                    if "lock" not in str(conn_err).lower():
                        self.update_health_score(session_name, -50)
                    self.pool_mgr.set_state(session_name, AccountState.UNAVAILABLE, ttl_seconds=300)
                    last_exception = conn_err
                    continue  # Try next session in loop

            # 3. Inner bounded retry loop for transient issues with exponential backoff & jitter
            retries = 0
            max_inner_retries = self.retry_policy.max_retries
            session_success = False

            while retries < max_inner_retries and not shutdown_event.is_set():
                # Check atomic rate limit
                if not self.check_request_limit(session_name):
                    logging.warning(f"Hourly rate limit reached for '{session_name}'. Cooling down and rotating...")
                    self.pool_mgr.set_state(session_name, AccountState.COOLDOWN, ttl_seconds=60)
                    self.redis_conn.set(f"health:{session_name}:rate_limited_until", time.time() + 60, ex=60)
                    break  # Rotate to next session

                await self.sleep_adaptive_jitter(session_name, shutdown_event)
                if shutdown_event.is_set():
                    return None

                # Hard assertion on outbound messaging
                if is_outbound_request and session_name != 'user_session':
                    raise PermissionError(
                        f"CRITICAL SAFETY VIOLATION: Helper account '{session_name}' is strictly forbidden from executing outbound action '{func_name}'."
                    )

                self.pool_mgr.record_request_start(session_name)
                try:
                    res = await request_func(client, *args, **target_kwargs)
                    self.update_health_score(session_name, 1)
                    self.pool_mgr.record_request_end(session_name, success=True)
                    self.pool_mgr.set_state(session_name, AccountState.HEALTHY)
                    return res

                except errors.FloodWaitError as e:
                    self.pool_mgr.record_flood_wait(session_name, e.seconds)
                    self.pool_mgr.record_request_end(session_name, success=False, error_type="FloodWait")
                    if e.seconds <= 60:
                        logging.warning(f"Transient FloodWait ({e.seconds}s) on '{session_name}'. Sleeping...")
                        self.update_health_score(session_name, -5)
                        try:
                            await asyncio.wait_for(shutdown_event.wait(), timeout=e.seconds + 2)
                        except asyncio.TimeoutError:
                            pass
                        retries += 1
                    elif e.seconds <= 300:
                        logging.warning(f"Moderate FloodWait ({e.seconds}s) on '{session_name}'. Setting cooldown and rotating...")
                        self.update_health_score(session_name, -15)
                        self.redis_conn.set(f"health:{session_name}:rate_limited_until", time.time() + e.seconds, ex=e.seconds + 60)
                        last_exception = e
                        break  # Rotate to next session
                    else:
                        logging.warning(f"Severe FloodWait ({e.seconds}s) on '{session_name}'. Setting quarantine cooldown...")
                        self.update_health_score(session_name, -30)
                        self.redis_conn.set(f"health:{session_name}:rate_limited_until", time.time() + e.seconds, ex=e.seconds + 3600)
                        last_exception = e
                        break  # Rotate to next session

                except (errors.UserDeactivatedBanError, errors.AuthKeyUnregisteredError,
                        errors.AuthKeyInvalidError, errors.SessionRevokedError) as e:
                    self.mark_account_banned(session_name)
                    self.pool_mgr.set_state(session_name, AccountState.UNAVAILABLE)
                    self.pool_mgr.record_request_end(session_name, success=False, error_type=type(e).__name__)
                    logging.critical(f"🚨 Session '{session_name}' permanently banned/revoked: {e}")
                    last_exception = e
                    break  # Rotate to next session

                except errors.RPCError as e:
                    self.pool_mgr.record_request_end(session_name, success=False, error_type=type(e).__name__)
                    if self.retry_policy.is_permanent_error(e):
                        logging.warning(f"Permanent RPC error on '{session_name}': {e}")
                        raise e
                    # Transient RPC error: backoff with jitter
                    backoff_delay = self.retry_policy.compute_backoff(retries)
                    logging.warning(f"Transient RPC call failed on session '{session_name}': {e}. Backing off {backoff_delay}s...")
                    try:
                        await asyncio.wait_for(shutdown_event.wait(), timeout=backoff_delay)
                    except asyncio.TimeoutError:
                        pass
                    retries += 1
                    last_exception = e

                except (ValueError, TypeError) as e:
                    self.pool_mgr.record_request_end(session_name, success=False, error_type=type(e).__name__)
                    logging.warning(f"Entity not found / invalid argument on '{session_name}': {e}")
                    last_exception = e
                    raise e

                except Exception as e:
                    if "successfully requested to join" in str(e) or "InviteRequestSent" in type(e).__name__:
                        logging.info(f"Stealth join request sent successfully (pending approval) on '{session_name}'.")
                        self.update_health_score(session_name, 1)
                        return True

                    if self.retry_policy.is_permanent_error(e):
                        self.pool_mgr.record_request_end(session_name, success=False, error_type=type(e).__name__)
                        logging.warning(f"Permanent/schema error on '{session_name}': {e}")
                        raise e

                    logging.error(f"Telegram API exception on session '{session_name}': {e}")
                    self.update_health_score(session_name, -5)
                    backoff = min(30, (2 ** retries) * 3)
                    try:
                        await asyncio.wait_for(shutdown_event.wait(), timeout=backoff)
                    except asyncio.TimeoutError:
                        pass
                    retries += 1
        if last_exception:
            raise last_exception
        raise RuntimeError("No Telegram clients available or all candidate sessions failed.")

    # ── Advanced Discovery Methods (v5 Graph Intelligence) ────────────────────

    async def search_global_messages(
        self,
        query: str,
        session_name: Optional[str] = None,
        offset_peer: Any = None,
        offset_rate: int = 0,
        offset_id: int = 0,
        limit: int = 100,
        shutdown_event: Optional[asyncio.Event] = None
    ):
        """
        Executes a global message search (messages.searchGlobal) across all public Telegram channels.
        Returns messages and chats matching the query.
        """
        from telethon.tl.functions.messages import SearchGlobalRequest
        from telethon.tl.types import InputMessagesFilterEmpty, InputPeerEmpty

        active_session = session_name or (list(self.clients.keys())[0] if self.clients else "user_session")

        async def _req(cl):
            actual_peer = InputPeerEmpty()
            if offset_peer is not None:
                if isinstance(offset_peer, (int, str)):
                    try:
                        actual_peer = await cl.get_input_entity(int(offset_peer))
                    except Exception:
                        actual_peer = InputPeerEmpty()
                else:
                    actual_peer = offset_peer

            return await cl(SearchGlobalRequest(
                q=query,
                filter=InputMessagesFilterEmpty(),
                min_date=None,
                max_date=None,
                offset_rate=offset_rate,
                offset_peer=actual_peer,
                offset_id=offset_id,
                limit=limit
            ))

        return await self.execute_request(active_session, _req, shutdown_event=shutdown_event or asyncio.Event())

    async def get_channel_recommendations(
        self,
        channel_peer,
        session_name: Optional[str] = None,
        shutdown_event: Optional[asyncio.Event] = None
    ):
        """
        Fetches similar channel recommendations (channels.getChannelRecommendations) for a given channel.
        """
        from telethon.tl.functions.channels import GetChannelRecommendationsRequest

        active_session = session_name or (list(self.clients.keys())[0] if self.clients else "user_session")

        async def _req(cl):
            return await cl(GetChannelRecommendationsRequest(channel=channel_peer))

        return await self.execute_request(active_session, _req, shutdown_event=shutdown_event or asyncio.Event())

    async def search_posts(
        self,
        query: Optional[str] = None,
        hashtag: Optional[str] = None,
        session_name: Optional[str] = None,
        offset_peer: Any = None,
        offset_rate: int = 0,
        offset_id: int = 0,
        limit: int = 100,
        shutdown_event: Optional[asyncio.Event] = None
    ):
        """
        Executes native public channel post search (channels.searchPosts) by keyword or hashtag.
        Raises SearchPostsUnsupportedError if unsupported or restricted.
        """
        from telethon.tl.functions.channels import SearchPostsRequest
        from telethon.tl.types import InputPeerEmpty

        active_session = session_name or (list(self.clients.keys())[0] if self.clients else "user_session")
        clean_hashtag = hashtag.lstrip('#') if hashtag else None

        async def _req(cl):
            actual_peer = InputPeerEmpty()
            if offset_peer is not None:
                if isinstance(offset_peer, (int, str)):
                    try:
                        actual_peer = await cl.get_input_entity(int(offset_peer))
                    except Exception:
                        actual_peer = InputPeerEmpty()
                else:
                    actual_peer = offset_peer

            try:
                return await cl(SearchPostsRequest(
                    hashtag=clean_hashtag,
                    query=query,
                    offset_rate=offset_rate,
                    offset_peer=actual_peer,
                    offset_id=offset_id,
                    limit=limit
                ))
            except Exception as err:
                raise SearchPostsUnsupportedError(f"channels.searchPosts failed/unsupported: {err}") from err

        return await self.execute_request(active_session, _req, shutdown_event=shutdown_event or asyncio.Event())

