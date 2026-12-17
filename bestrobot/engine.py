from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

from telethon import TelegramClient
from telethon.errors import (
    ChannelPrivateError,
    ChatForwardsRestrictedError,
    ChatWriteForbiddenError,
    FloodWaitError,
    MessageIdInvalidError,
    RPCError,
)
from telethon.tl.types import MessageEntityStrike

from .bot_pool import BotApiError, BotPool, PoolBot, RelayNothingDelivered
from .config import Settings, normalize_peer
from .db import Database, now_ts


log = logging.getLogger(__name__)

TEHRAN_TZ = ZoneInfo("Asia/Tehran")
# این تعداد محدودیت ارسال پشت‌سرهم در یک مقصد ← ربات «گیرکرده» حساب می‌شود
STUCK_STREAK = 4
# هر مبدا حداکثر هر چند ثانیه یک بار برای «پیام پاک‌شده» بررسی شود
EXISTS_CHECK_SECONDS = 240
# ثبت خودکار عضویت ربات‌ها در مقصدها (جایگزین اجرای دستی bots-sync):
# مقصدی که هنوز هیچ ربات عضوی برایش ثبت نشده اول بعد از ۲ دقیقه و بعد با فاصله‌ی دو برابر
# (حداکثر ۳۰ دقیقه) دوباره چک می‌شود؛ همه‌ی مقصدها هم هر ۶ ساعت یک بار تازه می‌شوند.
MEMBERSHIP_RETRY_FIRST_SECONDS = 120
MEMBERSHIP_RETRY_MAX_SECONDS = 1800
MEMBERSHIP_FULL_REFRESH_SECONDS = 6 * 3600


class ForwardEngine:
    def __init__(self, client: TelegramClient, db: Database, settings: Settings, pool: BotPool | None = None) -> None:
        self.client = client
        self.db = db
        self.settings = settings
        # اگر استخر ربات فعال باشد، ارسال در گروه‌های مقصد با ربات‌هاست و
        # اکانت فقط پیام را یک بار در پی‌وی یک ربات فوروارد می‌کند.
        self.pool = pool if (pool is not None and pool.enabled) else None
        self._dest_chat_ids: dict[int, int] = {}
        # (bot_index, chat_id) -> تا این زمان این ربات در این مقصد استفاده نمی‌شود
        # (بیرون شده/عضو نیست/اجازه‌ی ارسال ندارد)
        self._bot_blocked: dict[tuple[int, int], int] = {}
        self._last_relay_purge = 0
        self.stop_event = asyncio.Event()
        self.send_semaphore = asyncio.Semaphore(settings.max_parallel_sends)
        self.tasks: list[asyncio.Task[None]] = []
        self._group_flood_until: dict[int, int] = {}
        # (bot_index, source_id, پیام مبدا) → آخرین زمانی که همین نسخه‌ی پی‌وی ربات
        # در یک مقصد با موفقیت فرستاده شد. اگر همان نسخه در مقصد دیگری «پیدا نشد»
        # بگیرد، ایراد از آن مقصد است (مثلاً نوع پیام در آن گروه بسته است)، نه از
        # پی‌وی ربات؛ پس نسخه پاک نمی‌شود و اکانت بی‌جهت دوباره منتقل نمی‌کند.
        self._relay_ok: dict[tuple[int, int, int], int] = {}
        # (bot_index, chat_id) → چند بار پشت‌سرهم در این مقصد محدودیت ارسال (429) گرفته.
        # رباتی که مدام محدود است «گیرکرده» حساب می‌شود و پیام‌هایش به ربات دیگری
        # سپرده می‌شود؛ وگرنه کل صف پشت همان یک ربات می‌ماند (مثل ربات ۲ روبیکا).
        self._flood_streak: dict[tuple[int, int], int] = {}
        self._flood_last: dict[tuple[int, int], int] = {}
        # source_id → آخرین زمانی که بررسی شد آگهی‌های امروزِ این مبدا هنوز در کانال هستند
        self._exists_checked: dict[int, int] = {}

    async def start(self) -> None:
        recovered = self.db.recover_running_jobs()
        if recovered:
            log.warning("تعداد %s ارسال نیمه‌کاره دوباره به صف برگشت.", recovered)
        self.tasks = [
            asyncio.create_task(self.scan_sources_loop(), name="scan-sources"),
            asyncio.create_task(self.repeat_scheduler_loop(), name="repeat-scheduler"),
            asyncio.create_task(self.scheduled_starts_loop(), name="scheduled-starts"),
            asyncio.create_task(self.watchdog_loop(), name="watchdog"),
            asyncio.create_task(self.membership_sync_loop(), name="membership-sync"),
            asyncio.create_task(self.diagnostics_loop(), name="diagnostics"),
        ]
        for index in range(self.settings.worker_count):
            self.tasks.append(asyncio.create_task(self.worker_loop(f"worker-{index + 1}"), name=f"worker-{index + 1}"))
        log.info("موتور فوروارد روشن شد.")

    async def stop(self) -> None:
        self.stop_event.set()
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        log.info("موتور فوروارد خاموش شد.")

    async def scan_sources_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                if self.pool and now_ts() - self._last_relay_purge > 6 * 3600:
                    self._last_relay_purge = now_ts()
                    purged = self.db.purge_old_relays()
                    if purged:
                        log.info("%s رکورد قدیمی relay پاک شد.", purged)
                await self.scan_sources_once()
            except Exception:
                log.exception("خطا در اسکن مبداها")
            await asyncio.sleep(self.settings.poll_interval_seconds)

    async def scan_sources_once(self) -> None:
        groups = self.db.active_groups()
        for group in groups:
            group_id = int(group["id"])
            sources = self.db.group_sources(group_id)
            if not sources:
                continue
            for source in sources:
                await self.scan_one_source(group, source)

    async def scan_one_source(self, group, source) -> None:
        group_id = int(group["id"])
        source_id = int(source["id"])
        peer = str(source["peer"])
        today = datetime.now(TEHRAN_TZ).date()
        try:
            last_id = self.db.get_last_message_id(group_id, source_id)
            if last_id <= 0:
                await self.enqueue_todays_messages(group, source)
                return

            max_seen = last_id
            async for message in self.client.iter_messages(peer, min_id=last_id, reverse=True):
                if not message or not message.id:
                    continue
                max_seen = max(max_seen, int(message.id))
                if message.date and (now_ts() - int(message.date.timestamp())) > 24 * 3600:
                    log.info(
                        "پیام %s از %s قدیمی‌تر از ۲۴ ساعت است؛ فوروارد نمی‌شود و دیگر هم بررسی نمی‌شود.",
                        message.id,
                        peer,
                    )
                    continue
                if self._is_sticker(message):
                    log.info("پیام %s از %s استیکر است؛ فوروارد نمی‌شود.", message.id, peer)
                    continue
                date_text = self._message_date_text(message.date)
                has_strike = self._has_strike(message)
                self.db.remember_message(group_id, source_id, int(message.id), date_text, message.text, has_strike)
                if not self.db.should_forward(group_id, message.text, has_strike):
                    log.info(
                        "پیام %s از %s فیلتر شد (ایموجی لازم/کلمه ممنوعه/خط‌خوردگی)؛ فوروارد نمی‌شود.",
                        message.id,
                        peer,
                    )
                    continue
                cycle_key = "once" if group["mode"] == "once" else "initial"
                enqueued = self.db.enqueue_message(group_id, source_id, int(message.id), cycle_key)
                if enqueued:
                    log.info("پیام %s از %s برای گروه %s وارد صف شد.", message.id, peer, group_id)

            if max_seen > last_id:
                self.db.set_last_message_id(group_id, source_id, max_seen)
        except ValueError as exc:
            if str(exc).startswith("No user has"):
                self.db.disable_entity(source_id)
                self.db.mark_error(group_id, f"مبدا {peer} دیگر روی تلگرام وجود ندارد و خاموش شد")
                log.warning(
                    "مبدا %s دیگر پیدا نشد (یوزرنیم عوض شده یا حذف شده) و به‌صورت خودکار خاموش شد. "
                    "برای فعال‌سازی دوباره باید یوزرنیم درست را از پنل وارد کنی.",
                    peer,
                )
            else:
                self.db.mark_error(group_id, f"خطا در خواندن مبدا {peer}: {exc}")
                log.exception("خطا در خواندن مبدا %s", peer)
        except RPCError as exc:
            self.db.mark_error(group_id, f"خطای تلگرام هنگام خواندن مبدا {peer}: {exc.__class__.__name__}")
            log.warning("خطای تلگرام در خواندن مبدا %s: %s", peer, exc)
        except Exception as exc:
            self.db.mark_error(group_id, f"خطا در خواندن مبدا {peer}: {exc}")
            log.exception("خطا در خواندن مبدا %s", peer)

    async def enqueue_todays_messages(self, group, source, day_message_limit: int = 200) -> None:
        group_id = int(group["id"])
        source_id = int(source["id"])
        peer = str(source["peer"])
        today = datetime.now(TEHRAN_TZ).date()
        cycle_key = "once" if group["mode"] == "once" else "initial"

        collected = []
        highest_seen_id = 0
        async for message in self.client.iter_messages(peer, limit=day_message_limit):
            if not message or not message.id:
                continue
            if self._local_date(message.date) != today:
                break
            highest_seen_id = max(highest_seen_id, int(message.id))
            if self._is_sticker(message):
                log.info("پیام %s از %s استیکر است؛ فوروارد نمی‌شود.", message.id, peer)
                continue
            collected.append(message)

        if not collected:
            if highest_seen_id:
                self.db.set_last_message_id(group_id, source_id, highest_seen_id)
                log.info(
                    "گروه %s / مبدا %s امروز فقط استیکر داشت؛ از پیام %s به بعد ادامه می‌شود.",
                    group_id,
                    peer,
                    highest_seen_id,
                )
                return
            latest = await self.client.get_messages(peer, limit=1)
            if latest:
                message = latest[0]
                message_id = int(message.id)
                date_text = self._message_date_text(message.date)
                self.db.remember_message(group_id, source_id, message_id, date_text, message.text, self._has_strike(message))
                self.db.set_last_message_id(group_id, source_id, message_id)
                log.info("گروه %s / مبدا %s امروز پستی نداشت؛ از پیام %s به بعد ادامه می‌شود.", group_id, peer, message_id)
            return

        max_seen = highest_seen_id
        for message in reversed(collected):
            message_id = int(message.id)
            date_text = self._message_date_text(message.date)
            has_strike = self._has_strike(message)
            self.db.remember_message(group_id, source_id, message_id, date_text, message.text, has_strike)
            if self.db.should_forward(group_id, message.text, has_strike):
                self.db.enqueue_message(group_id, source_id, message_id, cycle_key)
            else:
                log.info("پیام %s از %s فیلتر شد (ایموجی لازم/کلمه ممنوعه/خط‌خوردگی)؛ فوروارد نمی‌شود.", message_id, peer)
            max_seen = max(max_seen, message_id)

        self.db.set_last_message_id(group_id, source_id, max_seen)
        log.info("گروه %s / مبدا %s: %s آگهی امروز وارد صف شد.", group_id, peer, len(collected))

    async def repeat_scheduler_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                await self.enqueue_due_repeats()
            except Exception:
                log.exception("خطا در زمان‌بندی ارسال تکراری")
            await asyncio.sleep(self.settings.repeat_scan_seconds)

    async def enqueue_due_repeats(self) -> None:
        today = datetime.now(TEHRAN_TZ).date().isoformat()
        max_pending_per_group = 100
        for group in self.db.active_groups():
            if group["mode"] != "repeat":
                continue
            group_id = int(group["id"])
            health = self.db.fetchone("SELECT last_repeat_at FROM group_health WHERE group_id=?", (group_id,))
            last_repeat = int(health["last_repeat_at"] or 0) if health else 0
            interval = int(group["interval_seconds"])
            if not last_repeat:
                self.db.execute("UPDATE group_health SET last_repeat_at=? WHERE group_id=?", (now_ts(), group_id))
                continue
            if last_repeat and now_ts() - last_repeat < interval:
                continue
            pending = self.db.count_pending_jobs(group_id)
            if pending >= max_pending_per_group:
                self.db.execute("UPDATE group_health SET last_repeat_at=? WHERE group_id=?", (now_ts(), group_id))
                log.warning(
                    "گروه %s هنوز %s پیام در صف دارد؛ این دور تکرار رد شد تا صف خالی‌تر شود.",
                    group_id,
                    pending,
                )
                continue
            await self.drop_deleted_messages(group_id, today)
            cycle_key = f"repeat:{today}:{now_ts() // max(1, interval)}"
            total = self.db.enqueue_repeat_due_messages(group_id, cycle_key, today)
            if total:
                log.info("برای گروه %s تعداد %s ارسال تکراری وارد صف شد.", group_id, total)

    async def drop_deleted_messages(self, group_id: int, today: str) -> None:
        """دور تکرار باید همان چیزی را بفرستد که الان در کانال است.

        ربات‌ها از نسخه‌ی پی‌وی خودشان می‌فرستند، پس پاک شدن یا ویرایش پیام در کانال
        مبدا خودبه‌خود دیده نمی‌شود. قبل از هر دور تکرار، پیام‌های امروزِ هر مبدا با
        اکانت دوباره خوانده می‌شوند (حداکثر هر EXISTS_CHECK_SECONDS یک بار برای هر مبدا):
        - پیام پاک‌شده از حافظه، صف و نسخه‌های پی‌وی ربات‌ها پاک می‌شود (دیگر نمی‌رود)؛
        - پیام ویرایش‌شده: متن تازه ثبت و نسخه‌ی قدیمی پی‌وی ربات‌ها دور ریخته می‌شود،
          پس دور بعد نسخه‌ی ویرایش‌شده منتقل و فرستاده می‌شود.
        """
        if now_ts() < max(self._group_flood_until.values(), default=0):
            return  # اکانت در FloodWait است؛ این دور بررسی نمی‌شود
        for source in self.db.group_sources(group_id):
            source_id = int(source["id"])
            if now_ts() - self._exists_checked.get(source_id, 0) < EXISTS_CHECK_SECONDS:
                continue
            cached = self.db.cached_messages(source_id, today)
            if not cached:
                continue
            ids = sorted(cached)
            peer = str(source["peer"])
            gone: list[int] = []
            edited: list = []
            try:
                for start in range(0, len(ids), 100):
                    chunk = ids[start : start + 100]
                    found = await self.client.get_messages(peer, ids=chunk)
                    for mid, msg in zip(chunk, found):
                        if msg is None or getattr(msg, "action", None) is not None:
                            gone.append(mid)
                        elif (msg.text or "") != (cached.get(mid) or ""):
                            edited.append((mid, msg))
            except FloodWaitError as exc:
                wait_seconds = int(getattr(exc, "seconds", 60)) + 5
                self._group_flood_until[group_id] = now_ts() + wait_seconds
                log.warning("FloodWait اکانت هنگام بررسی پیام‌های پاک‌شده‌ی %s: %s ثانیه", peer, wait_seconds)
                return
            except Exception as exc:  # noqa: BLE001
                log.warning("بررسی پیام‌های پاک‌شده‌ی %s نشد: %s", peer, exc)
                continue
            self._exists_checked[source_id] = now_ts()
            for mid, msg in edited:
                self.db.update_edited_message(source_id, mid, msg.text, self._has_strike(msg))
            if edited:
                log.info("%s پیام امروزِ %s در کانال ویرایش شده بود؛ از دور بعد نسخه‌ی ویرایش‌شده می‌رود.", len(edited), peer)
            if gone:
                removed = self.db.forget_deleted_messages(source_id, gone)
                log.info(
                    "%s پیام امروزِ %s در کانال پاک شده بود؛ دیگر تکرار نمی‌شود (%s ردیف حافظه/صف پاک شد).",
                    len(gone),
                    peer,
                    removed,
                )

    async def scheduled_starts_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                for row in self.db.due_scheduled_starts():
                    self.db.complete_scheduled_start(int(row["id"]), int(row["group_id"]))
                    log.info("گروه %s طبق شروع فاصله‌ای روشن شد.", row["group_id"])
            except Exception:
                log.exception("خطا در روشن‌کردن زمان‌بندی‌شده گروه‌ها")
            await asyncio.sleep(5)

    async def diagnostics_loop(self) -> None:
        """فقط‌خواندنی: هر DIAG_INTERVAL_SECONDS (پیش‌فرض ۳۰۰) خلاصه‌ی وضعیت صف را در لاگ
        می‌نویسد تا بشود فهمید چرا کانال‌ها یا مقصدی فوروارد نمی‌شود. با DIAG_LOG=0 خاموش می‌شود.
        هیچ‌چیز را عوض نمی‌کند و خطایش هرگز موتور را نمی‌اندازد."""
        if os.getenv("DIAG_LOG", "1").strip().lower() in {"0", "false", "no", "off"}:
            return
        try:
            interval = max(60, int(os.getenv("DIAG_INTERVAL_SECONDS", "300")))
        except ValueError:
            interval = 300
        await asyncio.sleep(30)
        while not self.stop_event.is_set():
            try:
                self._log_diagnostics()
            except Exception:  # noqa: BLE001
                log.exception("تشخیص: خطا در تهیه‌ی گزارش (موتور ادامه می‌دهد)")
            await asyncio.sleep(interval)

    def _log_diagnostics(self) -> None:
        now = now_ts()
        lines = ["تشخیص ▸ وضعیت صف:"]
        rows = self.db.fetchall(
            """
            SELECT e.peer AS dest, j.source_id AS source_id,
                   SUM(j.status='pending') AS pending,
                   SUM(j.status='pending' AND j.run_after<=?) AS due_now,
                   SUM(j.status='running') AS running,
                   MIN(CASE WHEN j.status='pending' THEN j.run_after END) AS oldest_run_after
            FROM send_jobs j JOIN entities e ON e.id=j.destination_id
            WHERE j.status IN ('pending','running')
            GROUP BY e.peer, j.source_id
            ORDER BY pending DESC
            LIMIT 40
            """,
            (now,),
        )
        if not rows:
            lines.append("  صف خالی است (هیچ پیام منتظر یا در حال ارسال نیست).")
        for r in rows:
            src = self.db.fetchone("SELECT peer FROM entities WHERE id=?", (int(r["source_id"]),))
            err = self.db.fetchone(
                "SELECT last_error, COUNT(*) AS c FROM send_jobs WHERE status='pending' AND source_id=? "
                "AND destination_id=(SELECT id FROM entities WHERE peer=? AND kind='destination' LIMIT 1) "
                "AND last_error IS NOT NULL GROUP BY last_error ORDER BY c DESC LIMIT 1",
                (int(r["source_id"]), str(r["dest"])),
            )
            lag = ""
            if r["oldest_run_after"] and int(r["oldest_run_after"]) < now:
                lag = f"، قدیمی‌ترین {now - int(r['oldest_run_after'])}s است که آماده است"
            reason = f" | علت: {str(err['last_error'])[:120]}" if err and err["last_error"] else ""
            lines.append(
                f"  {src['peer'] if src else r['source_id']} → {r['dest']}: منتظر={r['pending']} "
                f"(آماده={r['due_now']}){lag}، در حال ارسال={r['running']}{reason}"
            )

        running = self.db.fetchall(
            "SELECT j.locked_by AS w, e.peer AS dest, COUNT(*) AS n, MIN(j.updated_at) AS since "
            "FROM send_jobs j JOIN entities e ON e.id=j.destination_id WHERE j.status='running' "
            "GROUP BY j.locked_by, e.peer"
        )
        for r in running:
            lines.append(f"  کارگر {r['w']} روی {r['dest']}: {r['n']} پیام، {now - int(r['since'])}s است که مشغول است")
        if len(running) >= self.settings.worker_count:
            lines.append("  ⚠ همه‌ی کارگرها مشغول‌اند؛ کار تازه‌ی هر مقصد دیگر باید صبر کند.")

        floods = [(gid, until - now) for gid, until in self._group_flood_until.items() if until > now]
        if floods:
            lines.append("  ⚠ FloodWaitِ اکانت: " + "، ".join(f"گروه {g}: {int(w)}s" for g, w in floods)
                         + " (در این مدت پیام‌های تازه‌ی همه‌ی کانال‌ها منتقل نمی‌شوند)")
        else:
            lines.append("  FloodWaitِ اکانت: ندارد.")

        if self.pool is not None:
            limited, stuck = [], []
            for bot in self.pool.bots:
                active = [int(u - now) for u in getattr(bot, "flood_until", {}).values() if u > now]
                if active:
                    limited.append(f"{bot.label}({max(active)}s)")
            for (bi, chat), n in self._flood_streak.items():
                if n >= STUCK_STREAK:
                    stuck.append(f"ربات{bi}@{chat}")
            dead = [bot.label for bot in self.pool.bots if not bot.alive]
            lines.append(f"  ربات‌ها: {len(self.pool.bots)} تا | در محدودیت ۴۲۹: {', '.join(limited) or 'هیچ'}"
                         f" | گیرکرده: {', '.join(stuck) or 'هیچ'} | ناسالم: {', '.join(dead) or 'هیچ'}")
        log.info("\n".join(lines))

    async def watchdog_loop(self) -> None:
        """هر چند دقیقه چک می‌کند کلاینت تلگرام واقعاً پاسخگوست یا فقط ظاهراً وصل است.
        اگر پاسخ نگرفت، عمداً کل پروسه را می‌بندد تا PM2 آن را تمیز دوباره بالا بیاورد،
        چون تلاش برای ریکانکت دستی توی همین پروسه گاهی به‌خاطر هنگ‌کردن واقعی شبکه جواب نمی‌دهد.
        اگر همین الان یک یا چند گروه در محدودیت شناخته‌شده‌ی FloodWait هستند، کندی/عدم‌پاسخ
        سریع طبیعی است (نه هنگ واقعی)، پس در آن حالت به‌جای کشتن پروسه فقط صبر می‌کند."""
        while not self.stop_event.is_set():
            await asyncio.sleep(self.settings.watchdog_interval_seconds)
            if self.stop_event.is_set():
                return
            try:
                await asyncio.wait_for(self.client.get_me(), timeout=self.settings.watchdog_timeout_seconds)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                now = now_ts()
                active_flood_groups = [gid for gid, until in self._group_flood_until.items() if until > now]
                if active_flood_groups:
                    log.warning(
                        "نگهبان: کلاینت به‌موقع پاسخ نداد (%s)، اما %s گروه در محدودیت شناخته‌شده‌ی FloodWait هستند؛ "
                        "این کندی طبیعی است، پروسه بسته نمی‌شود.",
                        exc,
                        len(active_flood_groups),
                    )
                    continue
                log.error(
                    "نگهبان: کلاینت تلگرام به موقع پاسخ نداد (%s) و هیچ FloodWait شناخته‌شده‌ای هم در جریان نیست. "
                    "برای ریست تمیز، پروسه الان بسته می‌شود تا PM2 دوباره بالا بیاوردش.",
                    exc,
                )
                os._exit(1)

    async def worker_loop(self, worker_name: str) -> None:
        while not self.stop_event.is_set():
            try:
                jobs = self.db.claim_next_batch(worker_name)
                if not jobs:
                    await asyncio.sleep(1)
                    continue
                async with self.send_semaphore:
                    await self.send_batch(list(jobs))
                await asyncio.sleep(self.settings.min_send_delay_seconds)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("خطای غیرمنتظره در %s؛ ورکر به‌جای مردن، بعد از یک مکث ادامه می‌دهد.", worker_name)
                await asyncio.sleep(2)

    async def send_batch(self, jobs: list) -> None:
        first = jobs[0]
        group_id = int(first["group_id"])
        job_ids = [int(j["id"]) for j in jobs]

        group = self.db.get_group(group_id)
        if not group or not group["enabled"]:
            for jid in job_ids:
                self.db.finish_job(
                    jid,
                    ok=False,
                    error="گروه خاموش است؛ ارسال فعلا عقب افتاد",
                    run_after=now_ts() + 3600,
                    max_attempts=999999,
                )
            return

        source = self.db.fetchone("SELECT * FROM entities WHERE id=?", (int(first["source_id"]),))
        destination = self.db.fetchone("SELECT * FROM entities WHERE id=?", (int(first["destination_id"]),))
        if not source or not destination:
            for jid in job_ids:
                self.db.finish_job(jid, ok=False, error="مبدا یا مقصد حذف شده است", max_attempts=1)
            return

        if self.pool is not None and self._dest_uses_pool(destination):
            await self.send_batch_via_bots(jobs, group_id, source, destination)
            return

        blocked_until = self._group_flood_until.get(group_id)
        # با استخر ربات‌ها، FloodWait اکانت فقط انتقال پیام‌های تازه را عقب می‌اندازد
        # (send_batch_via_bots)؛ پیام‌هایی که در پی‌وی ربات‌ها هست همچنان می‌روند
        if blocked_until and now_ts() < blocked_until:
            for jid in job_ids:
                self.db.finish_job(
                    jid,
                    ok=False,
                    error="گروه هنوز در محدودیت FloodWait قبلی است؛ ارسال عقب افتاد",
                    run_after=blocked_until,
                    max_attempts=999999,
                )
            return

        message_ids = [int(j["telegram_message_id"]) for j in jobs]
        try:
            await self.client.forward_messages(
                entity=str(destination["peer"]),
                messages=message_ids,
                from_peer=str(source["peer"]),
            )
            for jid in job_ids:
                self.db.finish_job(jid, ok=True, max_attempts=self.settings.max_job_attempts)
            log.info(
                "ارسال موفق (یکجا): گروه %s، %s پیام، مقصد %s",
                group_id,
                len(job_ids),
                destination["peer"],
            )
        except FloodWaitError as exc:
            wait_seconds = int(getattr(exc, "seconds", 60)) + 5
            self._group_flood_until[group_id] = now_ts() + wait_seconds
            for jid in job_ids:
                self.db.finish_job(
                    jid,
                    ok=False,
                    error=f"تلگرام محدودیت داد؛ {wait_seconds} ثانیه صبر",
                    run_after=now_ts() + wait_seconds,
                    max_attempts=999999,
                )
            log.warning("FloodWait برای گروه %s: %s ثانیه", group_id, wait_seconds)
        except (ChatWriteForbiddenError, ChannelPrivateError) as exc:
            for jid in job_ids:
                self.db.finish_job(
                    jid,
                    ok=False,
                    error=f"اکانت از مقصد {destination['peer']} بن شده یا بهش دسترسی نداره — دیگه تلاش نمی‌کنیم",
                    max_attempts=1,
                )
            log.warning("اکانت از مقصد %s بن شده/بی‌دسترسیه؛ %s job دیگه retry نمی‌شن.", destination["peer"], len(job_ids))
        except MessageIdInvalidError:
            if len(jobs) == 1:
                self.db.finish_job(
                    job_ids[0],
                    ok=False,
                    error="آیدیِ پیامِ مبدا نامعتبره (احتمالاً حذف شده) — دیگه تلاش نمی‌کنیم",
                    max_attempts=1,
                )
                log.warning("پیامِ مبدا برای job %s نامعتبره؛ دیگه retry نمی‌شه.", job_ids[0])
            else:
                # یکی از پیام‌های این دسته نامعتبره؛ دسته را دو نیم می‌کنیم و هرکدام
                # را جدا امتحان می‌کنیم تا فقط همان یک پیام خراب کنار برود، نه کل دسته.
                mid = len(jobs) // 2
                log.warning(
                    "یکی از پیام‌های دسته (گروه %s، %s پیام) نامعتبره؛ دسته دو نیم می‌شود.",
                    group_id,
                    len(jobs),
                )
                await self.send_batch(jobs[:mid])
                await self.send_batch(jobs[mid:])
        except RPCError as exc:
            if len(jobs) > 1:
                # این خطا ممکن است چون دسته خیلی بزرگ بوده رخ داده باشد (نه هر دلیل
                # دیگری)؛ به‌جای اینکه کل دسته را ۲ دقیقه معطل کنیم، دو نیمش می‌کنیم
                # و هر نیمه را جدا امتحان می‌کنیم. این‌طوری اندازه‌ی دسته خودش را با
                # سقف واقعی تلگرام (که مستند نیست) تطبیق می‌دهد، بدون این‌که لازم
                # باشد از قبل عدد درستش را حدس بزنیم.
                mid = len(jobs) // 2
                log.warning(
                    "خطای تلگرام در ارسال دسته (گروه %s، %s پیام): %s؛ دسته دو نیم می‌شود.",
                    group_id,
                    len(jobs),
                    exc,
                )
                await self.send_batch(jobs[:mid])
                await self.send_batch(jobs[mid:])
                return
            for jid in job_ids:
                self.db.finish_job(
                    jid,
                    ok=False,
                    error=f"خطای تلگرام در ارسال به {destination['peer']}: {exc.__class__.__name__}",
                    run_after=now_ts() + 120,
                    max_attempts=self.settings.max_job_attempts,
                )
            log.warning("خطای تلگرام در ارسال job %s: %s", job_ids[0], exc)
        except Exception as exc:
            if len(jobs) > 1:
                mid = len(jobs) // 2
                log.warning(
                    "خطای غیرمنتظره در ارسال دسته (گروه %s، %s پیام): %s؛ دسته دو نیم می‌شود.",
                    group_id,
                    len(jobs),
                    exc,
                )
                await self.send_batch(jobs[:mid])
                await self.send_batch(jobs[mid:])
                return
            for jid in job_ids:
                self.db.finish_job(
                    jid,
                    ok=False,
                    error=f"خطای ارسال به {destination['peer']}: {exc}",
                    run_after=now_ts() + 120,
                    max_attempts=self.settings.max_job_attempts,
                )
            log.exception("خطای ارسال job %s", job_ids[0])

    # ------------------------------------------------------------ bot pool

    async def membership_sync_loop(self) -> None:
        """عضویت ربات‌های استخر در مقصدها را خودکار ثبت می‌کند (همان کاری که دستور bots-sync دستی می‌کرد).

        فقط از خود ربات‌ها با getChatMember می‌پرسد؛ هیچ کاری با اکانت نمی‌کند، پس خطر محدود
        شدن اکانت ندارد. ربات‌ها را به گروه اضافه نمی‌کند (آن کار bots-join است)؛ فقط وقتی
        ربات‌ها در گروه عضو شدند، خودش می‌فهمد و ثبت می‌کند.
        با AUTO_BOT_SYNC=0 در .env خاموش می‌شود."""
        if self.pool is None or self.settings.is_rubika:
            return
        if os.getenv("AUTO_BOT_SYNC", "1").strip().lower() in {"0", "false", "no", "off"}:
            log.info("ثبت خودکار عضویت ربات‌ها خاموش است (AUTO_BOT_SYNC=0).")
            return
        schedule: dict[int, tuple[int, int]] = {}  # مقصد -> (زمان چک بعدی، فاصله‌ی فعلی)
        last_full = 0
        while not self.stop_event.is_set():
            try:
                full = now_ts() - last_full >= MEMBERSHIP_FULL_REFRESH_SECONDS
                await self.sync_membership_once(schedule, full)
                if full:
                    last_full = now_ts()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("خطا در ثبت خودکار عضویت ربات‌ها")
            await asyncio.sleep(60)

    async def sync_membership_once(self, schedule: dict[int, tuple[int, int]], full: bool = False) -> None:
        for dest in self.db.all_destinations():
            dest_id = int(dest["id"])
            has_members = bool(self.db.joined_bots(dest_id))
            if not full:
                if has_members:
                    continue
                if now_ts() < schedule.get(dest_id, (0, MEMBERSHIP_RETRY_FIRST_SECONDS))[0]:
                    continue
            joined, newly = await self._sync_destination_membership(dest)
            if joined:
                schedule.pop(dest_id, None)
            else:
                delay = schedule.get(dest_id, (0, MEMBERSHIP_RETRY_FIRST_SECONDS // 2))[1]
                delay = min(max(delay * 2, MEMBERSHIP_RETRY_FIRST_SECONDS), MEMBERSHIP_RETRY_MAX_SECONDS)
                schedule[dest_id] = (now_ts() + delay, delay)
            if newly:
                log.info("مقصد %s: عضویت %s ربات به‌صورت خودکار ثبت شد (جمع ربات‌های عضو: %s).", dest["peer"], newly, joined)

    async def _sync_destination_membership(self, destination) -> tuple[int, int]:
        """(تعداد ربات‌های عضو، تعداد ثبت‌شده‌ی تازه). خطای موقت هیچ ثبتی را عوض نمی‌کند."""
        assert self.pool is not None
        dest_id = int(destination["id"])
        peer = str(destination["peer"]).strip()
        chat: int | str = int(peer) if peer.lstrip("-").isdigit() else "@" + normalize_peer(peer)
        bots = [b for b in self.pool.bots if b.alive]
        results = await asyncio.gather(*(self.pool.is_member(b, chat) for b in bots), return_exceptions=True)
        joined = newly = 0
        for bot, is_member in zip(bots, results):
            if isinstance(is_member, BaseException):
                continue
            previous = self.db.get_membership(bot.username, dest_id)
            if is_member is True:
                joined += 1
                if previous != "joined":
                    self.db.set_membership(bot.username, dest_id, "joined", "auto-sync")
                    newly += 1
            elif is_member is False and previous == "joined":
                # تلگرام صریحاً گفته عضو نیست (خارج شده/بیرون شده)
                self.db.set_membership(bot.username, dest_id, "left", "auto-sync: دیگر عضو نیست")
            # None: گروه برای ربات دیده نمی‌شود؛ وضعیت قبلی دست نمی‌خورد
        return joined, newly

    def _dest_uses_pool(self, destination) -> bool:
        """یک مقصد فقط وقتی با ربات‌ها ارسال می‌شود که:
        ۱) در BOT_POOL_DESTINATIONS باشد (اگر این تنظیم خالی است، همه‌ی مقصدها مجازند)، و
        ۲) دست‌کم یک ربات با bots-join عضو آن ثبت شده باشد.
        وگرنه مثل قبل با خود اکانت — تا ربات‌هایی که عضو نیستند بی‌خود امتحان نشوند
        و اکانت پیام را بی‌جهت به پی‌وی‌شان منتقل نکند."""
        only = self.settings.bot_pool_destinations
        if only and normalize_peer(str(destination["peer"])) not in only:
            return False
        return bool(self.db.joined_bots(int(destination["id"])))

    async def _destination_chat_id(self, destination) -> int | str:
        """شناسه‌ی عددی مقصد (مثل -100...) که Bot API می‌فهمد.
        در روبیکا: guid گروه (g0...)."""
        dest_id = int(destination["id"])
        cached = self._dest_chat_ids.get(dest_id)
        if cached:
            return cached
        peer = str(destination["peer"]).strip()
        if self.settings.is_rubika:
            chat_id = str(await self.client.get_peer_id(peer))
            self._dest_chat_ids[dest_id] = chat_id
            return chat_id
        if peer.lstrip("-").isdigit():
            # شناسه‌ی عددی (مثلاً -100...) — بدون پرس‌وجو
            chat_id = int(peer)
        else:
            try:
                chat_id = int(await self.client.get_peer_id(peer))
            except Exception:  # noqa: BLE001
                # اکانت این گروه را نمی‌شناسد (مثلاً اکانت تازه که عضو مقصد نیست)
                # — ربات‌های عضو با getChat شناسه را پیدا می‌کنند
                resolved = await self.pool.resolve_chat_id("@" + normalize_peer(peer)) if self.pool else None
                if resolved is None:
                    raise
                chat_id = resolved
        self._dest_chat_ids[dest_id] = chat_id
        return chat_id

    def _bot_usable(self, bot: PoolBot | None, chat_id: int, members: set[str] | None = None) -> bool:
        if bot is None or not bot.alive:
            return False
        # اگر عضویت ربات‌ها در این مقصد ثبت شده (bots-join)، فقط همان‌ها
        if members and bot.username.lower() not in members:
            return False
        until = self._bot_blocked.get((bot.index, chat_id), 0)
        return until <= now_ts()

    def _pick_new_owner(self, chat_id: int, exclude: set[int], members: set[str] | None = None) -> PoolBot | None:
        """یک ربات سالم و عضو این مقصد که بلاک نیست؛ اول آن‌هایی که الان در محدودیت 429 نیستند."""
        assert self.pool is not None
        candidates = []
        for _ in range(len(self.pool.bots)):
            bot = self.pool.pick_owner()
            if bot is None:
                return None
            if bot.index in exclude or not self._bot_usable(bot, chat_id, members):
                continue
            if self.pool.flood_remaining(bot, chat_id) <= 0:
                return bot
            candidates.append(bot)
        if candidates:
            return min(candidates, key=lambda b: self.pool.flood_remaining(b, chat_id))
        return None

    def _defer(self, jobs: list, seconds: int, error: str) -> None:
        for job in jobs:
            self.db.finish_job(
                int(job["id"]),
                ok=False,
                error=error,
                run_after=now_ts() + max(1, int(seconds)),
                max_attempts=999999,
            )

    def _fail_permanently(self, jobs: list, error: str) -> None:
        for job in jobs:
            self.db.finish_job(int(job["id"]), ok=False, error=error, max_attempts=1)

    async def send_batch_via_bots(self, jobs: list, group_id: int, source, destination) -> None:
        assert self.pool is not None
        source_id = int(source["id"])
        source_peer = str(source["peer"])
        dest_peer = str(destination["peer"])

        try:
            chat_id = await self._destination_chat_id(destination)
        except Exception as exc:  # noqa: BLE001
            self._defer(jobs, 300, f"شناسه‌ی مقصد {dest_peer} پیدا نشد: {exc}")
            log.warning("شناسه‌ی عددی مقصد %s پیدا نشد: %s", dest_peer, exc)
            return

        message_ids = [int(j["telegram_message_id"]) for j in jobs]
        holders = self.db.get_relays(source_id, message_ids)
        members = self.db.joined_bots(int(destination["id"]))

        # همه‌ی پیام‌های این دسته (یک کانال → یک گروه) را «یک ربات» یک‌جا می‌فرستد،
        # پشت‌سرهم و هرکدام به‌صورت پیام جداگانه — نه اینکه هر پیام را ربات دیگری بفرستد.
        usable = sorted(
            (b for b in self.pool.bots if self._bot_usable(b, chat_id, members)),
            key=lambda b: b.index,
        )
        if not usable:
            self._defer(
                jobs,
                300,
                f"هیچ ربات سالمی برای مقصد {dest_peer} نیست (ربات‌ها عضو این گروه نیستند یا بیرون شده‌اند)",
            )
            log.warning("هیچ ربات قابل‌استفاده‌ای برای مقصد %s نیست.", dest_peer)
            return

        held: dict[int, dict[int, int]] = {}  # bot_index -> {پیام مبدا: شناسه در پی‌وی ربات}
        for mid, rows in holders.items():
            for bot_index, bot_mid in rows:
                held.setdefault(bot_index, {})[mid] = bot_mid

        # «ربات خانگی» هر کانال ثابت است (بر اساس شماره‌ی کانال)، تا پیام‌های تازه‌ی یک
        # کانال همیشه در پی‌وی همان ربات جمع شوند.
        home = usable[source_id % len(usable)]
        free = [b for b in usable if self.pool.flood_remaining(b, chat_id) <= 0]
        if not free:
            wait = min(self.pool.flood_remaining(b, chat_id) for b in usable)
            self._defer(jobs, int(wait) + 1, f"همه‌ی ربات‌های مقصد {dest_peer} در محدودیت ارسال‌اند؛ کمی بعد")
            return
        for b in usable:
            # بعد از یک ساعت دوباره به ربات گیرکرده فرصت داده می‌شود
            if now_ts() - self._flood_last.get((b.index, chat_id), 0) > 3600:
                self._flood_streak.pop((b.index, chat_id), None)
        stuck = {b.index for b in usable if self._flood_streak.get((b.index, chat_id), 0) >= STUCK_STREAK}
        if stuck and len(stuck) < len(usable):
            # ربات‌های گیرکرده نه نگهدارنده حساب می‌شوند نه مقصد انتقال (تا وقتی یک بار موفق بفرستند)
            holders = {mid: [(bi, bm) for bi, bm in rows if bi not in stuck] for mid, rows in holders.items()}
            held = {bi: m for bi, m in held.items() if bi not in stuck}
            free = [b for b in free if b.index not in stuck] or free
            if home.index in stuck:
                home = min(free, key=lambda b: b.index)
        free_idx = {b.index for b in free}

        # هر پیامی که در پی‌وی یک ربات آزاد هست، با همان ربات و «بدون» اکانت می‌رود
        # (ربات خانگی اولویت دارد، بعد رباتی که بیشترِ پیام‌های این دسته را دارد).
        # فقط پیامی که در پی‌وی هیچ رباتی نیست با اکانت منتقل می‌شود. قبلاً اگر
        # پیام‌های یک کانال بین چند ربات پخش شده بودند، در هر دور تکرار دوباره
        # منتقل می‌شدند ← اکانت مدام FloodWait می‌گرفت و کل گروه می‌خوابید.
        by_bot: dict[int, list] = {}
        waiting: list = []
        need_relay: list = []
        waiting_holders: set[int] = set()
        # فقط رباتی که برای «همین مقصد» قابل‌استفاده است نگه‌دارنده حساب می‌شود. اگر نسخه‌ی
        # پیام فقط در پی‌وی رباتی باشد که از این گروه بیرون شده/بلاک شده/عضو ثبت‌نشده است،
        # آن ربات هیچ‌وقت نمی‌فرستد؛ پس پیام باید با اکانت به یک ربات سالم منتقل شود،
        # نه اینکه برای همیشه (هر ۱ ثانیه) عقب بیفتد.
        usable_idx = {b.index for b in usable}
        for job in jobs:
            mid = int(job["telegram_message_id"])
            owners = {bi: bm for bi, bm in holders.get(mid, []) if bi in usable_idx}
            free_owners = [bi for bi in owners if bi in free_idx]
            if free_owners:
                pick = home.index if home.index in free_owners else max(
                    free_owners, key=lambda bi: (len(held.get(bi, {})), -bi)
                )
                by_bot.setdefault(pick, []).append((job, owners[pick]))
            elif owners:
                waiting.append(job)
                waiting_holders.update(owners)
            else:
                need_relay.append(job)

        if waiting:
            wait = min(
                self.pool.flood_remaining(self.pool.bot_by_index(bi), chat_id)
                for bi in waiting_holders
                if self.pool.bot_by_index(bi) is not None
            ) if any(self.pool.bot_by_index(bi) is not None for bi in waiting_holders) else 60
            self._defer(waiting, int(wait) + 1, "ربات‌هایی که این پیام‌ها را دارند در محدودیت ارسال‌اند؛ بعد همان‌ها می‌فرستند")

        if need_relay:
            # FloodWait مال خودِ اکانت است، نه یک گروه: اگر هر گروهی آن را گرفته، صبر می‌کنیم
            blocked_until = max(self._group_flood_until.values(), default=0)
            if blocked_until > now_ts():
                # اکانت در FloodWait است: فقط پیام‌های تازه صبر می‌کنند؛ بقیه همین الان با ربات‌ها می‌روند
                self._defer(need_relay, blocked_until - now_ts(), "اکانت در محدودیت FloodWait است؛ پیام تازه کمی بعد منتقل می‌شود")
                need_relay = []

        if need_relay:
            bot = home if home in free else max(free, key=lambda b: (len(held.get(b.index, {})), -b.index))
            relay_ids = [int(j["telegram_message_id"]) for j in need_relay]
            mapping: dict[int, int] = {}
            gone: set[int] = set()
            try:
                for start in range(0, len(relay_ids), 100):
                    chunk = relay_ids[start : start + 100]
                    try:
                        mapping.update(await self.pool.relay(self.client, source_peer, chunk, source_id, bot))
                    except RelayNothingDelivered as exc:
                        if len(chunk) > 1:
                            # شاید فقط یکی‌دوتا خراب باشند: تک‌تک امتحان می‌شوند (یک بار)
                            for mid in chunk:
                                try:
                                    mapping.update(await self.pool.relay(self.client, source_peer, [mid], source_id, bot))
                                except RelayNothingDelivered:
                                    gone.add(mid)
                        else:
                            gone.update(exc.message_ids)
            except FloodWaitError as exc:
                wait_seconds = int(getattr(exc, "seconds", 60)) + 5
                self._group_flood_until[group_id] = now_ts() + wait_seconds
                log.warning("FloodWait اکانت هنگام انتقال پیام به ربات‌ها: %s ثانیه", wait_seconds)
            except ChatForwardsRestrictedError:
                self._fail_permanently(need_relay, f"مبدا {source_peer} اجازه‌ی فوروارد نمی‌دهد (محتوای محافظت‌شده)")
                need_relay = []
            except MessageIdInvalidError:
                if len(need_relay) == 1:
                    self._fail_permanently(need_relay, "آیدیِ پیامِ مبدا نامعتبره (احتمالاً حذف شده)")
                    need_relay = []
            except (ChannelPrivateError, ValueError) as exc:
                self._defer(need_relay, 600, f"اکانت به مبدا {source_peer} یا ربات {bot.label} دسترسی ندارد: {exc}")
                need_relay = []
            except RPCError as exc:
                log.warning("خطای تلگرام هنگام انتقال پیام به %s: %s", bot.label, exc)
            except Exception as exc:  # noqa: BLE001
                log.exception("خطا هنگام انتقال پیام به %s: %s", bot.label, exc)

            if gone:
                # قبل از حذف دائمی، مطمئن می‌شویم پیام واقعاً در مبدا پاک شده و فقط تایم‌اوت getUpdates نبوده است
                truly_gone: set[int] = set()
                try:
                    gone_list = sorted(gone)
                    found = await self.client.get_messages(source_peer, ids=gone_list)
                    for mid, msg in zip(gone_list, found):
                        if msg is None or getattr(msg, "action", None) is not None:
                            truly_gone.add(mid)
                except Exception as exc:  # noqa: BLE001
                    log.warning("بررسی وجود پیام‌های %s در %s نشد؛ دوباره امتحان می‌شوند: %s", len(gone), source_peer, exc)
                if truly_gone:
                    gone_jobs = [j for j in need_relay if int(j["telegram_message_id"]) in truly_gone]
                    self._fail_permanently(
                        gone_jobs, f"پیام در مبدا {source_peer} قابل فوروارد نیست (احتمالاً حذف شده) — دیگر تلاش نمی‌شود"
                    )
                    need_relay = [j for j in need_relay if int(j["telegram_message_id"]) not in truly_gone]
                    log.warning("%s پیام از %s قابل فوروارد نبود (احتمالاً حذف شده)؛ کنار گذاشته شد.", len(gone_jobs), source_peer)

            unmapped = []
            for job in need_relay:
                mid = int(job["telegram_message_id"])
                if mid in mapping:
                    by_bot.setdefault(bot.index, []).append((job, mapping[mid]))
                else:
                    unmapped.append(job)
            if unmapped:
                # فقط همین پیام‌ها عقب می‌افتند؛ بقیه‌ی دسته معطل آن‌ها نمی‌ماند
                blocked_until = self._group_flood_until.get(group_id, 0)
                delay = max(60, blocked_until - now_ts())
                for job in unmapped:
                    self.db.finish_job(
                        int(job["id"]),
                        ok=False,
                        error="انتقال پیام به پی‌وی ربات انجام نشد؛ دوباره امتحان می‌شود",
                        run_after=now_ts() + delay,
                        max_attempts=self.settings.max_job_attempts * 3,
                    )

        # ترتیب دقیق پیام‌های مبدا حفظ می‌شود: پیام‌ها به ترتیب، و هر تکه‌ی پشت‌سرهمی که
        # در پی‌وی یک ربات است با همان ربات یک‌جا فرستاده می‌شود
        ordered = sorted(
            ((int(job["telegram_message_id"]), bi, job, bm) for bi, items in by_bot.items() for job, bm in items),
            key=lambda x: x[0],
        )
        runs: list[tuple[int, list]] = []
        for _, bi, job, bm in ordered:
            if runs and runs[-1][0] == bi:
                runs[-1][1].append((job, bm))
            else:
                runs.append((bi, [(job, bm)]))
        for bot_index, items in runs:
            await self._send_with_bot(self.pool.bot_by_index(bot_index), items, chat_id, source_id, dest_peer, group_id)

    async def _send_with_bot(self, bot: PoolBot, items: list, chat_id: int, source_id: int, dest_peer: str, group_id: int) -> None:
        assert self.pool is not None
        jobs = [job for job, _ in items]
        remaining = self.pool.flood_remaining(bot, chat_id)
        if remaining > 0:
            self._defer(jobs, int(remaining) + 1, f"{bot.label} در محدودیت ارسال است؛ ارسال کمی عقب افتاد")
            return
        try:
            await self.pool.forward_from_bot(bot, chat_id, [bot_mid for _, bot_mid in items])
            self._flood_streak.pop((bot.index, chat_id), None)
            stamp = now_ts()
            if len(self._relay_ok) > 50000:
                self._relay_ok = {k: v for k, v in self._relay_ok.items() if stamp - v < 3600}
            for job in jobs:
                self._relay_ok[(bot.index, source_id, int(job["telegram_message_id"]))] = stamp
            for job in jobs:
                self.db.finish_job(int(job["id"]), ok=True, max_attempts=self.settings.max_job_attempts)
            log.info("ارسال موفق با %s: گروه %s، %s پیام، مقصد %s", bot.label, group_id, len(jobs), dest_peer)
        except BotApiError as exc:
            bot.error_count += 1
            if exc.is_flood:
                streak = self._flood_streak.get((bot.index, chat_id), 0) + 1
                self._flood_streak[(bot.index, chat_id)] = streak
                self._flood_last[(bot.index, chat_id)] = now_ts()
                # محدودیت پشت‌سرهم ← صبر بیشتر (۱، ۲، ۴، ... برابر؛ حداکثر ۳۰ دقیقه)
                wait_seconds = min(1800, (int(exc.retry_after or 30) + 1) * (2 ** min(streak - 1, 6)))
                self.pool.set_flood(bot, chat_id, wait_seconds)
                self._defer(jobs, wait_seconds, f"{bot.label} محدودیت {wait_seconds} ثانیه گرفت؛ بعد از آن ادامه می‌دهد")
                log.warning("429 برای %s در مقصد %s: %s ثانیه", bot.label, dest_peer, wait_seconds)
            elif exc.is_unauthorized:
                bot.alive = False
                self._defer(jobs, 2, f"توکن {bot.label} باطل شده؛ ربات دیگری می‌فرستد")
                log.error("توکن %s باطل شده؛ از استخر خارج شد.", bot.label)
            elif exc.is_forbidden:
                self._bot_blocked[(bot.index, chat_id)] = now_ts() + 3600
                self._defer(jobs, 2, f"{bot.label} عضو مقصد {dest_peer} نیست یا اجازه‌ی ارسال ندارد؛ ربات دیگری می‌فرستد")
                log.warning("%s در مقصد %s اجازه‌ی ارسال ندارد (%s)؛ یک ساعت کنار گذاشته شد.", bot.label, dest_peer, exc.description)
            elif exc.is_content_forbidden and len(items) == 1:
                # مثلاً CHAT_SEND_WEBPAGE_FORBIDDEN: گروه لینک/پیش‌نمایش را بسته؛
                # قبلاً هر ۲ دقیقه بی‌نهایت دوباره امتحان می‌شد
                self._fail_permanently(
                    jobs,
                    f"گروه {dest_peer} این نوع پیام را اجازه نمی‌دهد ({exc.description}) — در تنظیمات گروه دسترسی را باز کن",
                )
                log.warning("%s: گروه %s این پیام را قبول نمی‌کند (%s)؛ دیگر تلاش نمی‌شود.", bot.label, dest_peer, exc.description)
            elif exc.is_message_gone and any(
                now_ts() - self._relay_ok.get((bot.index, source_id, int(job["telegram_message_id"])), 0) < 1800
                for job, _ in items
            ):
                # همین نسخه‌ها همین تازگی در مقصدهای دیگر رفته‌اند ← مشکل از این مقصد است
                if len(items) == 1:
                    self._fail_permanently(
                        jobs,
                        f"گروه {dest_peer} این پیام را از ربات قبول نمی‌کند ({exc.description}) — "
                        "احتمالاً این نوع پیام (عکس/ویدیو/لینک) در تنظیمات گروه بسته است",
                    )
                    log.warning("%s: گروه %s این پیام را قبول نمی‌کند (%s)؛ کنار گذاشته شد.", bot.label, dest_peer, exc.description)
                else:
                    # دسته نصف می‌شود تا فقط پیامِ مشکل‌دار کنار برود و بقیه بروند
                    log.warning("%s: گروه %s بخشی از دسته را قبول نکرد؛ دسته کوچک‌تر ارسال می‌شود.", bot.label, dest_peer)
                    mid = len(items) // 2
                    await self._send_with_bot(bot, items[:mid], chat_id, source_id, dest_peer, group_id)
                    await self._send_with_bot(bot, items[mid:], chat_id, source_id, dest_peer, group_id)
            elif exc.is_message_gone:
                for job, _ in items:
                    self.db.delete_relay(source_id, int(job["telegram_message_id"]), bot.index)
                self._defer(jobs, 2, f"پیام در پی‌وی {bot.label} پیدا نشد؛ دوباره منتقل می‌شود")
            elif len(items) > 1:
                mid = len(items) // 2
                await self._send_with_bot(bot, items[:mid], chat_id, source_id, dest_peer, group_id)
                await self._send_with_bot(bot, items[mid:], chat_id, source_id, dest_peer, group_id)
            else:
                self.db.finish_job(
                    int(jobs[0]["id"]),
                    ok=False,
                    error=f"خطای ربات {bot.label} در ارسال به {dest_peer}: {exc}",
                    run_after=now_ts() + 120,
                    max_attempts=self.settings.max_job_attempts,
                )
                log.warning("خطای %s در ارسال به %s: %s", bot.label, dest_peer, exc)
        except Exception as exc:  # noqa: BLE001
            bot.error_count += 1
            self._defer(jobs, 30, f"خطای شبکه در ارسال با {bot.label}: {exc}")
            log.warning("خطای شبکه در ارسال با %s: %s", bot.label, exc)

    def _message_date_text(self, value) -> str:
        if value is None:
            return datetime.now(TEHRAN_TZ).isoformat(timespec="seconds")
        try:
            return value.astimezone(TEHRAN_TZ).isoformat(timespec="seconds")
        except Exception:
            return value.isoformat(timespec="seconds")

    def _local_date(self, value):
        if value is None:
            return datetime.now(TEHRAN_TZ).date()
        try:
            return value.astimezone(TEHRAN_TZ).date()
        except Exception:
            return value.date()

    def _is_sticker(self, message) -> bool:
        try:
            return message.sticker is not None
        except Exception:
            return False

    def _has_strike(self, message) -> bool:
        flag = getattr(message, "has_strike", None)
        if isinstance(flag, bool):
            return flag
        try:
            entities = message.entities or []
            return any(isinstance(e, MessageEntityStrike) for e in entities)
        except Exception:
            return False