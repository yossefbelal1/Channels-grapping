"""
tests/test_session_lock.py — Comprehensive tests for Self-Healing Distributed Session Lock
"""

import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import tg_manager as tgm
from tg_manager import (
    LOCK_ACQUIRE_TIMEOUT_SECONDS,
    LOCK_HEARTBEAT_INTERVAL,
    LOCK_TTL_SECONDS,
    LUA_RELEASE_LOCK,
    LUA_RENEW_LOCK,
    TelegramManager,
)


class FakeOwnershipRedis:
    """In-memory Redis fake executing exact compare-and-delete / compare-and-expire Lua semantics."""

    def __init__(self):
        self.store = {}
        self.ttls = {}
        self.renew_calls = 0
        self.release_calls = 0

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return False
        self.store[key] = value
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    def get(self, key):
        return self.store.get(key)

    def ttl(self, key):
        return self.ttls.get(key, -2)

    def exists(self, key):
        return 1 if key in self.store else 0

    def expire(self, key, seconds):
        if key in self.store:
            self.ttls[key] = int(seconds)
            return 1
        return 0

    def register_script(self, script_text):
        def _runner(keys=None, args=None):
            key = keys[0]
            if script_text == LUA_RELEASE_LOCK:
                self.release_calls += 1
                owner = args[0]
                if self.store.get(key) == owner:
                    self.store.pop(key, None)
                    self.ttls.pop(key, None)
                    return 1
                return 0
            if script_text == LUA_RENEW_LOCK:
                self.renew_calls += 1
                owner, new_ttl = args[0], int(args[1])
                if self.store.get(key) == owner:
                    self.ttls[key] = new_ttl
                    return 1
                return 0
            return 1

        return _runner


class TestDistributedLockLogic(unittest.TestCase):

    def test_defaults_and_owner_identity_uniqueness(self):
        self.assertEqual(LOCK_TTL_SECONDS, 30)
        self.assertEqual(LOCK_HEARTBEAT_INTERVAL, 10.0)
        self.assertGreater(LOCK_ACQUIRE_TIMEOUT_SECONDS, LOCK_TTL_SECONDS)

        fake = FakeOwnershipRedis()
        m1 = TelegramManager(fake, session_name="user_session", worker_type="validator")
        m2 = TelegramManager(fake, session_name="user_session", worker_type="validator")

        parts = m1.owner_id.split(":")
        self.assertEqual(len(parts), 3)
        self.assertEqual(parts[1], str(os.getpid()))
        self.assertGreaterEqual(len(parts[2]), 32)
        self.assertNotEqual(m1.owner_id, m2.owner_id)

    def test_release_and_renew_lua_semantics(self):
        self.assertIn('redis.call("get", KEYS[1]) == ARGV[1]', LUA_RELEASE_LOCK)
        self.assertIn('redis.call("del", KEYS[1])', LUA_RELEASE_LOCK)
        self.assertIn('redis.call("get", KEYS[1]) == ARGV[1]', LUA_RENEW_LOCK)
        self.assertIn('redis.call("expire", KEYS[1], ARGV[2])', LUA_RENEW_LOCK)

    def test_atomic_acquire_and_ownership_protection(self):
        async def _run():
            fake = FakeOwnershipRedis()
            owner_a = TelegramManager(fake, session_name="user_session", worker_type="validator")
            owner_b = TelegramManager(fake, session_name="user_session", worker_type="validator")

            await owner_a.acquire_lock("user_session", ttl=30, acquire_timeout=0.1, heartbeat_interval=60)
            self.assertEqual(fake.get("lock:session:user_session"), owner_a.owner_id)
            self.assertEqual(fake.ttl("lock:session:user_session"), 30)

            # Owner B MUST NOT be able to renew or release Owner A's lock
            self.assertEqual(owner_b._lua_renew(keys=["lock:session:user_session"], args=[owner_b.owner_id, 30]), 0)
            self.assertFalse(owner_b.release_lock("user_session"))
            self.assertEqual(fake.get("lock:session:user_session"), owner_a.owner_id)

            # Owner A releasing removes lock cleanly
            self.assertTrue(owner_a.release_lock("user_session"))
            self.assertIsNone(fake.get("lock:session:user_session"))

        asyncio.run(_run())

    def test_heartbeat_renews_lock_and_triggers_fail_safe_on_lock_lost(self):
        async def _run():
            fake = FakeOwnershipRedis()
            shutdown_ev = asyncio.Event()
            lost_events = []
            mgr = TelegramManager(
                fake,
                session_name="user_session",
                worker_type="validator",
                shutdown_event=shutdown_ev,
                on_lock_lost=lambda sess, reason: lost_events.append((sess, reason)),
            )

            await mgr.acquire_lock("user_session", ttl=30, acquire_timeout=0.1, heartbeat_interval=0.05)
            fake.ttls["lock:session:user_session"] = 5
            await asyncio.sleep(0.14)
            # Heartbeat must have refreshed TTL back to 30
            self.assertGreaterEqual(fake.renew_calls, 1)
            self.assertEqual(fake.ttl("lock:session:user_session"), 30)
            self.assertFalse(shutdown_ev.is_set())

            # Simulate overtaking by another instance -> lock_lost triggers fail-safe shutdown!
            fake.store["lock:session:user_session"] = "other-host:999:deadbeef"
            await asyncio.sleep(0.14)
            self.assertTrue(mgr._lock_lost)
            self.assertTrue(shutdown_ev.is_set())
            self.assertEqual(len(lost_events), 1)
            self.assertEqual(lost_events[0][0], "user_session")

        asyncio.run(_run())

    def test_startup_acquire_retries_until_stale_lock_expires(self):
        async def _run():
            fake = FakeOwnershipRedis()
            fake.set("lock:session:user_session", "crashed-host:1:oldtoken", ex=1, nx=True)
            mgr = TelegramManager(fake, session_name="user_session", worker_type="validator")

            async def _expire_soon():
                await asyncio.sleep(0.12)
                fake.store.pop("lock:session:user_session", None)
                fake.ttls.pop("lock:session:user_session", None)

            asyncio.create_task(_expire_soon())
            await mgr.acquire_lock(
                "user_session",
                ttl=30,
                acquire_timeout=1.5,
                retry_interval=0.05,
                heartbeat_interval=60,
            )
            self.assertEqual(fake.get("lock:session:user_session"), mgr.owner_id)
            await mgr.release_lock_async("user_session")

        asyncio.run(_run())

    def test_startup_acquire_times_out_or_cancels_on_shutdown(self):
        async def _run():
            fake = FakeOwnershipRedis()
            fake.set("lock:session:user_session", "active-host:1:live", ex=30, nx=True)
            mgr = TelegramManager(fake, session_name="user_session", worker_type="validator")

            with self.assertRaises(RuntimeError):
                await mgr.acquire_lock(
                    "user_session",
                    ttl=30,
                    acquire_timeout=0.15,
                    retry_interval=0.05,
                    heartbeat_interval=60,
                )

            stop_ev = asyncio.Event()

            async def _fire_sigterm():
                await asyncio.sleep(0.06)
                stop_ev.set()

            asyncio.create_task(_fire_sigterm())
            with self.assertRaises(asyncio.CancelledError):
                await mgr.acquire_lock(
                    "user_session",
                    ttl=30,
                    acquire_timeout=5.0,
                    retry_interval=0.5,
                    shutdown_event=stop_ev,
                )

        asyncio.run(_run())

    def test_disconnect_all_cancels_heartbeat_and_releases_lock(self):
        async def _run():
            fake = FakeOwnershipRedis()
            mgr = TelegramManager(fake, session_name="user_session", worker_type="validator")
            fake_client = MagicMock()
            fake_client.is_connected.return_value = True
            fake_client.disconnect = AsyncMock()
            mgr.clients["user_session"] = fake_client

            await mgr.acquire_lock("user_session", ttl=30, acquire_timeout=0.1, heartbeat_interval=60)
            self.assertIn("user_session", mgr.heartbeat_tasks)

            await mgr.disconnect_all()
            fake_client.disconnect.assert_awaited_once()
            self.assertIsNone(fake.get("lock:session:user_session"))
            self.assertNotIn("user_session", mgr.heartbeat_tasks)

        asyncio.run(_run())

    def test_compose_uses_exec_form_and_stop_grace_period(self):
        compose_path = Path(__file__).resolve().parent.parent / "docker-compose.yml"
        content = compose_path.read_text(encoding="utf-8")
        self.assertIn('command: ["python", "validator.py"]', content)
        self.assertIn("stop_grace_period: 20s", content)


if __name__ == "__main__":
    unittest.main()
