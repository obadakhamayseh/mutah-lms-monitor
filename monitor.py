import asyncio
import functools
import io
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import Forbidden, RetryAfter, TelegramError

import config
from config import LMS_BASE_URL
import database as db
from lms_scraper import FetchResult, LMSAuthError, LMSScraper, LMSWafError
from reminder import _parse_due_date
from scraper.moodle_api import ApiCycleMetrics, MoodleApiClient, MoodleApiError
from services.absence_risk import calculate_absence_risk
from services.observability import get_observability
from services.sync_service import seed_course_snapshot
from services.web_push import send_web_push_to_user
from telegram_utils import escape_html, html_link, send_html_message

logger = logging.getLogger(__name__)
JORDAN_TZ = ZoneInfo("Asia/Amman")

_RISK_LEVEL_RANK: dict[str, int] = {
    "": 0,
    "safe": 0,
    "warning": 1,
    "critical": 2,
    "deprived": 3,
}


def _canonical_content_url(url: str) -> str:
    """Normalize volatile Moodle link parameters before checking for updates."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        query = sorted(
            (key, value)
            for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key.casefold() != "__ncforminfo"
        )
        return urlunsplit((
            parts.scheme.casefold(),
            parts.netloc.casefold(),
            parts.path,
            urlencode(query, doseq=True),
            "",
        ))
    except ValueError:
        return url.strip()


class MonitorEngine:

    MAX_AUTO_DOWNLOAD_COUNT = 3
    MAX_AUTO_DOWNLOAD_MB = 20
    INCOMPLETE_BACKOFF_BASE = 120   # 2 minutes initial exponential backoff on incomplete scans
    INCOMPLETE_BACKOFF_MAX = 1800   # 30 minutes cap on exponential backoff
    MIN_REQUEST_COOLDOWN_SECONDS = 1.0
    POLL_INTERVAL_SECONDS = 60
    STALE_WATCHDOG_INTERVAL_SECONDS = 60
    TICK_TIMEOUT_SECONDS = 300.0
    MISFIRE_GRACE_TIME = 30
    TICK_BACKOFF_BASE = 30.0
    TICK_BACKOFF_MAX = 300.0
    JOB_ID = "monitor_poll_tick"
    STALE_WATCHDOG_JOB_ID = "monitor_stale_watchdog"
    KEEPALIVE_INTERVAL_SECONDS = getattr(config, "KEEPALIVE_INTERVAL_SECONDS", 60)
    KEEPALIVE_JOB_ID = "monitor_session_keepalive"

    def __init__(self, bot: Bot, reminder_engine=None):
        self.bot = bot
        self.reminder_engine = reminder_engine
        self._running = False
        self._scheduler: Optional[AsyncIOScheduler] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._state_lock = threading.RLock()
        self._active_tasks: set[asyncio.Task] = set()
        self._sessions = {}
        self._api_clients: dict[int, MoodleApiClient] = {}
        self._last_cycle_metrics: dict[int, ApiCycleMetrics] = {}
        self._user_locks = {}
        self._check_slots = asyncio.Semaphore(5)
        self._auth_required = set()
        self._auth_alerted = set()
        self._waf_backoff_until = {}  # tid -> monotonic timestamp
        self._transient_backoff_until = {}  # tid -> monotonic timestamp (timeouts/503/incomplete)
        self._incomplete_failures = {}  # tid -> consecutive complete=False count
        self._last_scan_waf = {}  # tid -> bool from latest FetchResult scan
        self._last_scan_expired = {}  # tid -> bool from latest FetchResult scan
        self._course_cache = {}  # (tid, course_id) -> (timestamp, content)
        self._tick_error_count: int = 0
        self._tick_backoff_until: float = 0.0
        self.COURSE_CACHE_TTL = 120  # 2 minutes shared cache TTL (< 3m periodic check interval)
        self.WAF_BACKOFF_SECONDS = 900  # 15 minutes polite cooldown if WAF triggers
        self.TRANSIENT_BACKOFF_SECONDS = 300  # 5 minutes retry backoff on temporary login errors

    # ------------------------------------------------------------------
    # H4 + H13: Thread-safe public lifecycle & session management API
    # ------------------------------------------------------------------

    def attach_loop(self, loop: Optional[asyncio.AbstractEventLoop]) -> None:
        """Attach the asyncio event loop used for cross-thread dispatch."""
        with self._state_lock:
            self._loop = loop

    def _track_task(self, coro) -> asyncio.Task:
        """Create and track an in-flight asyncio task so stop() awaits it before closing resources."""
        task = asyncio.create_task(coro)
        self._active_tasks.add(task)
        task.add_done_callback(self._active_tasks.discard)
        return task

    async def _run_db(self, fn, *args, **kwargs):
        """Run a blocking database call in the default thread executor."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, functools.partial(fn, *args, **kwargs))

    def _clear_user_state_locked(self, tid: int) -> None:
        """Clear all per-user auth/backoff/cache state (caller must hold self._state_lock)."""
        self._auth_required.discard(tid)
        self._auth_alerted.discard(tid)
        self._waf_backoff_until.pop(tid, None)
        self._transient_backoff_until.pop(tid, None)
        self._incomplete_failures.pop(tid, None)
        self._last_scan_waf.pop(tid, None)
        self._last_scan_expired.pop(tid, None)
        self._api_clients.pop(tid, None)
        self._last_cycle_metrics.pop(tid, None)
        for key in [k for k in self._course_cache if isinstance(k, tuple) and k[0] == tid]:
            self._course_cache.pop(key, None)

    @staticmethod
    def _close_scraper_sync(scraper: LMSScraper, logout: bool = False) -> None:
        if logout:
            try:
                scraper.logout()
                return
            except Exception as exc:
                logger.debug("Scraper logout error during cleanup: %s", exc)
        try:
            scraper.close()
        except Exception as exc:
            logger.debug("Scraper close error during cleanup: %s", exc)

    async def _discard_session_async(self, tid: int, logout: bool = False) -> None:
        with self._state_lock:
            current = self._sessions.pop(int(tid), None)
        if current:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, self._close_scraper_sync, current[2], logout)

    def _discard_session(self, tid: int, logout: bool = False) -> None:
        """Synchronous helper (safe when called outside an event loop or from fallback lock)."""
        with self._state_lock:
            current = self._sessions.pop(int(tid), None)
        if current:
            self._close_scraper_sync(current[2], logout=logout)

    @staticmethod
    def _persist_scraper_session_sync(tid: int, scraper: Any) -> None:
        """Persist active LMS cookies encrypted in DB so restarts resume without re-logging in."""
        if not scraper or not getattr(scraper, "logged_in", False):
            return
        export_fn = getattr(scraper, "export_session_state", None)
        save_fn = getattr(db, "save_lms_session", None)
        if not callable(export_fn) or not callable(save_fn):
            return
        try:
            state = export_fn()
            if isinstance(state, dict) and state.get("cookies"):
                save_fn(int(tid), state)
        except Exception as exc:
            logger.debug("Ignoring LMS session persist error for %s: %s", tid, exc)

    async def _persist_scraper_session_async(self, tid: int, scraper: Any) -> None:
        if not scraper or not getattr(scraper, "logged_in", False):
            return
        await self._run_db(self._persist_scraper_session_sync, int(tid), scraper)

    async def invalidate_user_session_async(self, telegram_id: int, logout: bool = True) -> None:
        """Async locked session invalidation: discards scraper (via executor) and clears user state."""
        tid = int(telegram_id)
        lock = self._user_locks.setdefault(tid, asyncio.Lock())
        async with lock:
            with self._state_lock:
                self._clear_user_state_locked(tid)
            if logout and hasattr(db, "clear_lms_session"):
                await self._run_db(db.clear_lms_session, tid)
            await self._discard_session_async(tid, logout=logout)
        with self._state_lock:
            if not lock.locked():
                self._user_locks.pop(tid, None)

    def invalidate_user_session(
        self, telegram_id: int, logout: bool = True, timeout: float = 10.0
    ) -> None:
        """Thread-safe public API to invalidate a user's LMS session and clear auth/backoff/cache state.

        Dispatches onto the attached asyncio event loop via run_coroutine_threadsafe when running,
        or falls back to self._state_lock when no event loop is active.
        """
        tid = int(telegram_id)
        with self._state_lock:
            loop = self._loop

        if loop is not None and loop.is_running():
            try:
                current_loop = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None

            if current_loop is loop:
                self._track_task(self.invalidate_user_session_async(tid, logout=logout))
                return

            fut = asyncio.run_coroutine_threadsafe(
                self.invalidate_user_session_async(tid, logout=logout), loop
            )
            fut.result(timeout=timeout)
            return

        # Fallback when no running event loop is attached
        with self._state_lock:
            current = self._sessions.pop(tid, None)
            self._clear_user_state_locked(tid)
            self._user_locks.pop(tid, None)
        if logout and hasattr(db, "clear_lms_session"):
            try:
                db.clear_lms_session(tid)
            except Exception as exc:
                logger.debug("Ignoring DB LMS session clear error for %s: %s", tid, exc)
        if current:
            self._close_scraper_sync(current[2], logout=logout)

    def reset_user_backoff(self, telegram_id: int) -> None:
        """Thread-safe public API to clear auth flags and retry/WAF backoffs for a user."""
        tid = int(telegram_id)
        with self._state_lock:
            self._auth_required.discard(tid)
            self._auth_alerted.discard(tid)
            self._waf_backoff_until.pop(tid, None)
            self._transient_backoff_until.pop(tid, None)
            self._incomplete_failures.pop(tid, None)

    async def start(self):
        if self._running:
            return
        loop = asyncio.get_running_loop()
        self.attach_loop(loop)
        self._running = True
        self._tick_error_count = 0
        self._tick_backoff_until = 0.0

        scheduler = AsyncIOScheduler(
            timezone=JORDAN_TZ,
            event_loop=loop,
            job_defaults={
                "coalesce": True,
                "max_instances": 1,
                "misfire_grace_time": self.MISFIRE_GRACE_TIME,
            },
        )
        scheduler.add_job(
            self._scheduled_tick,
            trigger="interval",
            seconds=self.POLL_INTERVAL_SECONDS,
            id=self.JOB_ID,
            name="MonitorEngine periodic check",
            coalesce=True,
            max_instances=1,
            misfire_grace_time=self.MISFIRE_GRACE_TIME,
            replace_existing=True,
            next_run_time=datetime.now(JORDAN_TZ),
        )
        if getattr(config, "ENABLE_STALE_ALERT", False):
            scheduler.add_job(
                self._scheduled_stale_watchdog,
                trigger="interval",
                seconds=self.STALE_WATCHDOG_INTERVAL_SECONDS,
                id=self.STALE_WATCHDOG_JOB_ID,
                name="MonitorEngine stale-monitor watchdog",
                coalesce=True,
                max_instances=1,
                misfire_grace_time=self.MISFIRE_GRACE_TIME,
                replace_existing=True,
            )
        keepalive_interval = max(
            15,
            int(getattr(config, "KEEPALIVE_INTERVAL_SECONDS", self.KEEPALIVE_INTERVAL_SECONDS)),
        )
        scheduler.add_job(
            self._scheduled_keepalive,
            trigger="interval",
            seconds=keepalive_interval,
            id=self.KEEPALIVE_JOB_ID,
            name="MonitorEngine session keepalive",
            coalesce=True,
            max_instances=1,
            misfire_grace_time=self.MISFIRE_GRACE_TIME,
            replace_existing=True,
        )
        scheduler.start()
        self._scheduler = scheduler
        get_observability().set_monitor_running(True)
        logger.info("Monitor engine started (APScheduler AsyncIOScheduler, tz=Asia/Amman)")

    async def stop(self):
        self._running = False
        get_observability().set_monitor_running(False)
        scheduler = self._scheduler
        self._scheduler = None
        if scheduler is not None:
            try:
                if scheduler.running:
                    scheduler.shutdown(wait=False)
            except Exception as exc:
                logger.debug("Monitor scheduler shutdown error: %s", exc)
            # Yield once so AsyncIOScheduler's call_soon_threadsafe shutdown callback finishes
            await asyncio.sleep(0)

        # H13: Await ALL in-flight tasks BEFORE closing any scraper sessions/resources
        in_flight = [t for t in list(self._active_tasks) if not t.done()]
        if in_flight:
            await asyncio.gather(*in_flight, return_exceptions=True)

        with self._state_lock:
            remaining = list(self._sessions.values())
            self._sessions.clear()

        if remaining:
            loop = asyncio.get_running_loop()
            await asyncio.gather(
                *(
                    loop.run_in_executor(None, self._close_scraper_sync, scraper, False)
                    for _, _, scraper in remaining
                ),
                return_exceptions=True,
            )
        logger.info("Monitor engine stopped")

    async def _scheduled_tick(self):
        if not self._running:
            return
        now_mono = time.monotonic()
        if now_mono < self._tick_backoff_until:
            logger.debug("Monitor tick skipped due to backoff (%.1fs remaining)", self._tick_backoff_until - now_mono)
            return

        tick_task = self._track_task(self._run_tick())
        try:
            await asyncio.wait_for(asyncio.shield(tick_task), timeout=self.TICK_TIMEOUT_SECONDS)
            self._tick_error_count = 0
            self._tick_backoff_until = 0.0
        except asyncio.TimeoutError:
            tick_task.cancel()
            try:
                await tick_task
            except (asyncio.CancelledError, Exception):
                pass
            self._record_tick_failure("Monitor tick timed out after %.1fs" % self.TICK_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            tick_task.cancel()
            raise
        except Exception as exc:
            self._record_tick_failure(f"Monitor tick error: {exc}")

    def _record_tick_failure(self, message: str) -> None:
        self._tick_error_count += 1
        delay = min(
            self.TICK_BACKOFF_BASE * (2 ** (self._tick_error_count - 1)),
            self.TICK_BACKOFF_MAX,
        )
        self._tick_backoff_until = time.monotonic() + delay
        get_observability().record_check_error(message)
        logger.error("%s (consecutive=%d; backing off %.1fs)", message, self._tick_error_count, delay)

    async def _scheduled_keepalive(self) -> None:
        """Lightweight background keepalive to keep Moodle sessions continuously warm (runs every 1m)."""
        if not self._running:
            return
        task = self._track_task(self._run_keepalive())
        try:
            await task
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Scheduled keepalive error: %s", exc)

    async def _run_keepalive(self) -> None:
        if not self._running:
            return
        users = await self._run_db(db.get_all_monitoring_users)
        keepalive_sec = max(
            15,
            int(getattr(config, "KEEPALIVE_INTERVAL_SECONDS", getattr(self, "KEEPALIVE_INTERVAL_SECONDS", 60))),
        )
        idle_threshold = max(10, min(keepalive_sec - 15, 45))
        for user in users:
            tid = int(user["telegram_id"])
            with self._state_lock:
                current = self._sessions.get(tid)
                waf_until = self._waf_backoff_until.get(tid, 0.0)
                transient_until = self._transient_backoff_until.get(tid, 0.0)
                auth_needed = tid in self._auth_required
            now = time.monotonic()
            if auth_needed or now < waf_until or now < transient_until:
                continue
            lock = self._user_locks.setdefault(tid, asyncio.Lock())
            async with lock:
                with self._state_lock:
                    current = self._sessions.get(tid)
                if current is None:
                    # After a restart, restore any persisted LMS session so keepalive keeps it warm immediately
                    restored = await self._run_db(self._get_session, user)
                    if not getattr(restored, "logged_in", False):
                        continue
                    scraper = restored
                elif not getattr(current[2], "logged_in", False):
                    continue
                else:
                    scraper = current[2]
                # Clear a previous WAF cooldown only after its backoff has elapsed, then
                # let the normal keepalive check determine whether the session survived.
                if getattr(scraper, "waf_blocked", False) is True:
                    with getattr(scraper, "_state_lock", threading.RLock()):
                        scraper.waf_blocked = False
                    clear_cooldown = getattr(getattr(scraper, "http", None), "clear_waf_cooldown", None)
                    if callable(clear_cooldown):
                        clear_cooldown()
                # Ping if idle for more than idle_threshold (default 45s) to avoid 1-minute server disconnect
                if time.monotonic() - getattr(scraper, "last_request_at", 0.0) >= idle_threshold:
                    try:
                        loop = asyncio.get_running_loop()
                        ok = await loop.run_in_executor(None, scraper.keep_session_alive)
                        if ok:
                            logger.debug("Keepalive ping successful for user %s", tid)
                            get_observability().record_heartbeat()
                            await self._persist_scraper_session_async(tid, scraper)
                        else:
                            session_expired = getattr(scraper, "session_expired", None)
                            waf_blocked = getattr(scraper, "waf_blocked", None)
                            if session_expired is True and waf_blocked is not True:
                                username = str(user.get("lms_username") or "").strip()
                                password = user.get("lms_password") or ""
                                if username and password:
                                    logger.info("Keepalive found an expired LMS session for %s; renewing automatically", tid)
                                    renewed, renewal_error = await self._ensure_logged_in(
                                        user,
                                        force_fresh=True,
                                        notify_on_invalid=False,
                                    )
                                    if renewed:
                                        logger.info("Automatically renewed LMS session for %s", tid)
                                        continue

                                    with self._state_lock:
                                        auth_required = tid in self._auth_required
                                        waf_retry_pending = time.monotonic() < self._waf_backoff_until.get(tid, 0.0)
                                    if waf_retry_pending:
                                        logger.warning("Automatic renewal for %s is waiting for the university WAF cooldown", tid)
                                        await self._notify_auth_stopped(
                                            tid,
                                            "⚠️ <b>تجديد الجلسة تلقائياً متعذر مؤقتاً</b>\n\n"
                                            "انتهت جلسة الجامعة، وحاول البوت تسجيل الدخول تلقائياً لكن جدار الحماية طلب تحققاً أمنياً.\n"
                                            "سيعيد المحاولة تلقائياً؛ إذا استمر طلب CAPTCHA، سجّل الدخول من الزر أدناه مرة واحدة.",
                                        )
                                    elif auth_required:
                                        await self._notify_auth_stopped(
                                            tid,
                                            "⚠️ <b>تعذّر تجديد الجلسة تلقائياً</b>\n\n"
                                            "رفض موقع الجامعة بيانات الدخول المحفوظة. حدّث بياناتك من زر إعادة تسجيل الدخول أدناه.",
                                        )
                                    else:
                                        logger.warning("Automatic renewal for %s was deferred: %s", tid, renewal_error)
                                    continue

                                logger.warning("Cannot renew LMS session for %s automatically; no saved password", tid)
                                with self._state_lock:
                                    self._auth_required.add(tid)
                                await self._notify_auth_stopped(
                                    tid,
                                    "⚠️ <b>انتهت جلسة الجامعة ولا توجد كلمة مرور محفوظة للتجديد التلقائي.</b>\n\n"
                                    "سجّل الدخول مرة واحدة من الزر أدناه؛ بعدها سيجدد البوت الجلسة تلقائياً باستخدام بيانات الدخول المحفوظة.",
                                )
                            elif waf_blocked is True:
                                with self._state_lock:
                                    self._waf_backoff_until[tid] = time.monotonic() + self.WAF_BACKOFF_SECONDS
                                get_observability().record_waf_state(
                                    True,
                                    until_ts=time.time() + self.WAF_BACKOFF_SECONDS,
                                )
                                logger.warning("Keepalive for %s hit a WAF challenge; will retry after cooldown", tid)
                            elif session_expired is False and waf_blocked is False:
                                with self._state_lock:
                                    self._transient_backoff_until[tid] = (
                                        time.monotonic() + self.TRANSIENT_BACKOFF_SECONDS
                                    )
                                logger.warning("Keepalive for %s failed temporarily; will retry automatically", tid)
                            else:
                                # Preserve a clear diagnostic for older/custom scraper
                                # implementations that do not expose auth state flags.
                                logger.warning("Keepalive could not classify session state for user %s", tid)
                                with self._state_lock:
                                    self._auth_required.add(tid)
                                await self._notify_auth_stopped(tid)
                    except Exception as exc:
                        logger.debug("Keepalive ping skipped for user %s: %s", tid, exc)

    async def _scheduled_stale_watchdog(self) -> None:
        if not self._running:
            return
        task = self._track_task(self._check_stale_monitor())
        try:
            await task
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Stale monitor watchdog error: %s", exc)

    async def _check_stale_monitor(self, *, now_ts: Optional[float] = None) -> bool:
        """Alert OWNER_TELEGRAM_ID once if monitoring has gone stale while active users exist (F8)."""
        if not getattr(config, "ENABLE_STALE_ALERT", False):
            return False
        obs = get_observability()
        threshold = int(getattr(config, "STALE_MONITOR_SECONDS", 3600))
        if not obs.should_send_stale_alert(threshold, now_ts=now_ts):
            return False
        users = await self._run_db(db.get_all_monitoring_users)
        if not users:
            return False
        owner_id = int(getattr(config, "OWNER_TELEGRAM_ID", 0))
        if owner_id <= 0:
            return False
        if not obs.claim_stale_alert(threshold, now_ts=now_ts):
            return False

        snap = obs.snapshot(now_ts=now_ts)
        last_ok = escape_html(snap.get("last_successful_check_at") or "لم ينجح أي فحص منذ بدء التشغيل")
        waf_txt = "🔴 محظور (WAF)" if snap.get("waf_blocked") else "🟢 طبيعي"
        mins = max(1, threshold // 60)
        alert_html = (
            "⚠️ <b>تنبيه توقف/تأخر المراقب التلقائي (Stale Monitor)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"لم يسجل النظام أي فحص ناجح منذ أكثر من <b>{mins}</b> دقيقة.\n"
            f"⏰ آخر فحص ناجح (UTC): <code>{last_ok}</code>\n"
            f"🛡️ حالة WAF: <b>{waf_txt}</b>\n"
            f"❌ عدد الأخطاء: <b>{int(snap.get('error_count', 0))}</b>\n"
            "💡 استخدم /status لمراجعة التفاصيل أو /start لإعادة فحص الجلسة."
        )
        sent = await send_html_message(
            self.bot,
            owner_id,
            alert_html,
            disable_web_page_preview=True,
            on_forbidden=self._on_forbidden,
        )
        if sent:
            logger.warning("Stale monitor alert delivered to owner %s", owner_id)
            return True
        obs.mark_stale_alerted(False)
        return False

    async def _fire_web_push(
        self,
        user: Optional[dict],
        tid: int,
        title: str,
        body: str,
        url: str = "/webapp",
    ) -> None:
        """Secondary Web Push channel (F7): non-blocking, strictly isolated from Telegram."""
        if not getattr(config, "ENABLE_WEB_PUSH", False):
            return
        if user is not None and not user.get("enable_web_push", 1):
            return
        try:
            await asyncio.to_thread(send_web_push_to_user, db, tid, title, body, url)
        except Exception as exc:
            logger.warning("Web Push secondary channel error for user %s: %s", tid, exc)

    @staticmethod
    def _should_use_moodle_api(user: dict) -> bool:
        return bool(getattr(config, "ENABLE_MOODLE_API", False) or bool(user.get("use_moodle_api", 0)))

    def _get_api_client(self, tid: int, scraper: LMSScraper) -> MoodleApiClient:
        http_client = getattr(scraper, "http", None)
        with self._state_lock:
            existing = self._api_clients.get(tid)
            if existing is not None and existing.http is http_client:
                return existing
            client = MoodleApiClient(http_client, base_url=getattr(config, "LMS_BASE_URL", LMS_BASE_URL))
            self._api_clients[tid] = client
            return client

    def _run_api_prefetch_sync(
        self,
        tid: int,
        user: dict,
        courses: list,
        scraper: LMSScraper,
    ) -> tuple[Optional[dict[int, dict]], ApiCycleMetrics]:
        api = self._get_api_client(tid, scraper)
        if api.is_disabled:
            return None, ApiCycleMetrics(
                used_api=False,
                api_requests=0,
                scrape_requests=0,
                estimated_requests_saved=0,
                fallback_reason=api.disable_reason or "circuit_open",
            )

        api.reset_request_count()
        course_ids = [int(c["course_id"]) for c in courses]
        try:
            if not api.token:
                api.obtain_mobile_token(
                    user.get("lms_username", ""),
                    user.get("lms_password", ""),
                )
            sesskey = getattr(scraper, "sesskey", None)
            if not api.token and not sesskey:
                return None, ApiCycleMetrics(
                    used_api=False,
                    api_requests=api.request_count,
                    scrape_requests=0,
                    estimated_requests_saved=0,
                    fallback_reason=api.disable_reason or "no_api_auth",
                )

            now_ts = int(time.time())
            cal_events = api.fetch_calendar_events(
                now_ts - 86400,
                now_ts + 30 * 86400,
                sesskey=sesskey,
            )
            assigns = api.fetch_assignments(course_ids, sesskey=sesskey)

            uid = getattr(scraper, "user_id", None) or user.get("lms_user_id")
            grades_by_course: dict[int, list[dict[str, Any]]] = {}
            if uid:
                for cid in course_ids:
                    grades_by_course[cid] = api.fetch_grades(cid, uid, sesskey=sesskey)

            per_course: dict[int, dict[str, list[dict[str, Any]]]] = {}
            for cid in course_ids:
                c_assigns = [a for a in assigns if int(a.get("course_id") or 0) == cid]
                seen_assign_ids = {a["id"] for a in c_assigns}
                c_quizzes: list[dict[str, Any]] = []
                for ev in cal_events:
                    if int(ev.get("course_id") or 0) != cid:
                        continue
                    if ev.get("type") == "quiz":
                        c_quizzes.append(ev)
                    elif ev.get("type") == "assign" and ev["id"] not in seen_assign_ids:
                        seen_assign_ids.add(ev["id"])
                        c_assigns.append(ev)

                per_course[cid] = {
                    "assignments": c_assigns,
                    "quizzes": c_quizzes,
                    "resources": [],
                    "grades": grades_by_course.get(cid, []),
                    "announcements": [],
                    "attendance": [],
                }

            api_reqs = api.request_count
            baseline_scrape_reqs = len(course_ids) * 6
            saved = max(0, baseline_scrape_reqs - api_reqs)
            return per_course, ApiCycleMetrics(
                used_api=True,
                api_requests=api_reqs,
                scrape_requests=0,
                estimated_requests_saved=saved,
                fallback_reason="",
            )
        except LMSWafError:
            raise
        except (MoodleApiError, LMSAuthError, Exception) as exc:
            reason = getattr(exc, "errorcode", "") or str(exc) or "api_error"
            logger.info("Moodle API fallback to HTML scraper for user %s (reason=%s)", tid, reason)
            return None, ApiCycleMetrics(
                used_api=False,
                api_requests=api.request_count,
                scrape_requests=0,
                estimated_requests_saved=0,
                fallback_reason=reason,
            )

    async def _run_tick(self):
        """Execute a single monitoring tick across all active users."""
        users = await self._run_db(db.get_all_monitoring_users)
        active_ids = {int(user["telegram_id"]) for user in users}
        with self._state_lock:
            stale_ids = set(self._sessions) - active_ids
        for tid in stale_ids:
            lock = self._user_locks.setdefault(tid, asyncio.Lock())
            async with lock:
                await self._discard_session_async(tid, logout=False)
                with self._state_lock:
                    self._auth_required.discard(tid)
                    self._auth_alerted.discard(tid)
            with self._state_lock:
                if not lock.locked():
                    self._user_locks.pop(tid, None)
        tasks = [self._track_task(self._safe_check_user(user)) for user in users]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
            # Record a healthy scheduler heartbeat when at least one active user is
            # healthy and simply waiting for their next scheduled interval (e.g. 5h),
            # preventing false-positive Stale Monitor alerts between long check intervals.
            now_mono = time.monotonic()
            with self._state_lock:
                has_healthy_idle = any(
                    tid not in self._auth_required
                    and now_mono >= self._waf_backoff_until.get(tid, 0.0)
                    and now_mono >= self._transient_backoff_until.get(tid, 0.0)
                    for tid in active_ids
                )
            if has_healthy_idle:
                get_observability().record_heartbeat()

    async def _safe_check_user(self, user: dict):
        async with self._check_slots:
            try:
                await self._check_user(user)
            except Exception as e:
                get_observability().record_check_error(f"Error checking user {user['telegram_id']}: {e}")
                logger.error("Error checking user %s: %s", user["telegram_id"], e)

    @staticmethod
    def _is_user_due(user: dict) -> bool:
        """Determine whether a user's scheduled monitoring interval has elapsed."""
        last_check = user.get("last_check")
        if not last_check:
            return True
        try:
            if isinstance(last_check, datetime):
                last_dt = last_check
            else:
                lc_str = str(last_check).strip()
                if not lc_str:
                    return True
                try:
                    last_dt = datetime.fromisoformat(lc_str.replace("Z", "+00:00").replace("z", "+00:00"))
                except ValueError:
                    last_dt = datetime.strptime(lc_str[:19], "%Y-%m-%d %H:%M:%S")
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
            elapsed = (datetime.now(timezone.utc) - last_dt.astimezone(timezone.utc)).total_seconds()
            interval_min = max(1, int(user.get("check_interval", 3)))
            return elapsed >= interval_min * 60
        except (TypeError, ValueError):
            return True

    async def _respect_request_cooldown(self, scraper: LMSScraper) -> None:
        """Respect LMSHttpClient / scraper.last_request_at cooldown before issuing a new request."""
        if self.MIN_REQUEST_COOLDOWN_SECONDS <= 0:
            return
        last_req = getattr(scraper, "last_request_at", 0.0)
        if isinstance(last_req, (int, float)) and last_req > 0:
            elapsed = time.monotonic() - last_req
            remaining = self.MIN_REQUEST_COOLDOWN_SECONDS - elapsed
            if remaining > 0:
                await asyncio.sleep(remaining)

    async def _ensure_logged_in(
        self,
        user: dict,
        *,
        force_fresh: bool = False,
        notify_on_invalid: bool = True,
    ) -> tuple[Optional[LMSScraper], Optional[str]]:
        """Ensure the cached per-user LMSScraper is logged in (caller MUST hold per-user lock)."""
        tid = int(user["telegram_id"])
        loop = asyncio.get_running_loop()
        if force_fresh:
            if hasattr(db, "clear_lms_session"):
                await self._run_db(db.clear_lms_session, tid)
            await self._discard_session_async(tid, logout=False)
        scraper = await self._run_db(self._get_session, user)
        if scraper.logged_in:
            return scraper, None

        username = str(user.get("lms_username") or "").strip()
        password = user.get("lms_password") or ""
        if not username or not password:
            # Cookie-only user without saved password: never hammer /login/index.php with empty credentials (trips WAF)
            logger.info("Skipping password login for cookie-only user %s (no saved password)", tid)
            with self._state_lock:
                self._auth_required.add(tid)
            err_msg = "انتهت جلسة LMS ولا توجد كلمة مرور محفوظة؛ يرجى تجديد الجلسة بالكوكيز (/cookie) أو تسجيل الدخول."
            if notify_on_invalid:
                await self._notify_auth_stopped(tid, err_msg)
            return None, err_msg

        await self._respect_request_cooldown(scraper)
        ok_login = await loop.run_in_executor(None, scraper.login)
        if ok_login:
            with self._state_lock:
                self._auth_required.discard(tid)
                self._auth_alerted.discard(tid)
                self._transient_backoff_until.pop(tid, None)
            await self._persist_scraper_session_async(tid, scraper)
            return scraper, None

        if scraper.waf_blocked:
            logger.warning("WAF challenge during login for %s; pausing checks for %ss", tid, self.WAF_BACKOFF_SECONDS)
            with self._state_lock:
                self._waf_backoff_until[tid] = time.monotonic() + self.WAF_BACKOFF_SECONDS
            get_observability().record_waf_state(True, until_ts=time.time() + self.WAF_BACKOFF_SECONDS)
            get_observability().record_check_error(scraper.error_message or "WAF challenge during login")
            return None, scraper.error_message or (
                "جدار حماية موقع الجامعة طلب تحققاً أمنياً مؤقتاً؛ حاول مجدداً بعد عدة دقائق"
            )

        if scraper.credentials_invalid:
            logger.warning("Invalid credentials for %s: %s", tid, scraper.error_message)
            with self._state_lock:
                self._auth_required.add(tid)
            get_observability().record_check_error(scraper.error_message or "Invalid LMS credentials")
            if notify_on_invalid:
                await self._notify_auth_stopped(
                    tid,
                    "بيانات تسجيل الدخول إلى نظام الجامعة لم تعد صالحة. أعد تسجيل الدخول من الزر أدناه؛ موادك المراقبة ستبقى محفوظة.",
                )
            return None, scraper.error_message or "بيانات تسجيل الدخول إلى LMS غير صالحة"

        logger.warning(
            "Transient login failure for %s: %s; retrying in %ss",
            tid,
            scraper.error_message,
            self.TRANSIENT_BACKOFF_SECONDS,
        )
        with self._state_lock:
            self._transient_backoff_until[tid] = time.monotonic() + self.TRANSIENT_BACKOFF_SECONDS
        get_observability().record_check_error(scraper.error_message or "Transient LMS login failure")
        return None, scraper.error_message or "فشل تسجيل الدخول إلى LMS"

    async def run_with_user_scraper(
        self,
        telegram_id: int,
        func: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Acquire per-user lock, ensure a logged-in cached scraper, and run `func(scraper, *args, **kwargs)` in executor.

        Automatically retries once with a fresh login if `LMSAuthError` is raised by `func`.
        Raises `RuntimeError` if user is missing or login fails transiently, `LMSWafError` on WAF,
        or `LMSAuthError` on invalid/expired credentials.
        """
        tid = int(telegram_id)
        user = await self._run_db(db.get_user, tid)
        if not user:
            raise RuntimeError("المستخدم غير مسجّل")

        lock = self._user_locks.setdefault(tid, asyncio.Lock())
        loop = asyncio.get_running_loop()

        async with lock:
            scraper, err = await self._ensure_logged_in(user, force_fresh=False, notify_on_invalid=False)
            if scraper is None:
                with self._state_lock:
                    waf_active = time.monotonic() < self._waf_backoff_until.get(tid, 0.0)
                    auth_needed = tid in self._auth_required
                if waf_active:
                    raise LMSWafError(err or "جدار حماية موقع الجامعة طلب تحققاً أمنياً مؤقتاً؛ حاول مجدداً بعد عدة دقائق")
                if auth_needed:
                    raise LMSAuthError(err or "بيانات تسجيل الدخول إلى LMS غير صالحة؛ أعد تسجيل الدخول من البوت")
                raise RuntimeError(err or "فشل تسجيل الدخول إلى LMS")

            await self._respect_request_cooldown(scraper)
            try:
                return await loop.run_in_executor(None, functools.partial(func, scraper, *args, **kwargs))
            except LMSAuthError:
                logger.info("Session expired during run_with_user_scraper for %s; retrying once with fresh login", tid)
                scraper, err = await self._ensure_logged_in(user, force_fresh=True, notify_on_invalid=False)
                if scraper is None:
                    with self._state_lock:
                        waf_active = time.monotonic() < self._waf_backoff_until.get(tid, 0.0)
                    if waf_active:
                        raise LMSWafError(err or "جدار حماية موقع الجامعة طلب تحققاً أمنياً مؤقتاً")
                    raise LMSAuthError(err or "انتهت جلسة LMS وتعذّر تجديدها")
                await self._respect_request_cooldown(scraper)
                return await loop.run_in_executor(None, functools.partial(func, scraper, *args, **kwargs))

    async def _check_user(self, user: dict):
        tid = int(user["telegram_id"])
        lock = self._user_locks.setdefault(tid, asyncio.Lock())
        async with lock:
            courses = await self._run_db(db.get_user_courses, tid, True)
            if not courses:
                # Keep active session alive even before the user adds their first course,
                # so keepalive warms the session and adding courses works immediately.
                await self._run_db(db.update_last_check, tid)
                return

            with self._state_lock:
                auth_needed = tid in self._auth_required
                waf_until = self._waf_backoff_until.get(tid, 0.0)
                transient_until = self._transient_backoff_until.get(tid, 0.0)

            if auth_needed:
                await self._notify_auth_stopped(tid)
                return

            now_mono = time.monotonic()
            if now_mono < waf_until or now_mono < transient_until:
                return

            # H7: Check whether the user is due BEFORE calling _ensure_logged_in (no unconditional 120s keepalive)
            if not self._is_user_due(user):
                return

            scraper, _ = await self._ensure_logged_in(user, force_fresh=False, notify_on_invalid=True)
            if scraper is None:
                return

            await self._respect_request_cooldown(scraper)
            logger.info("Checking user %s", tid)
            count, complete = await self._scan_user(user, courses, scraper)
            if self._last_scan_waf.get(tid) or scraper.waf_blocked:
                logger.warning("WAF challenge during scan for %s; pausing checks for %ss", tid, self.WAF_BACKOFF_SECONDS)
                with self._state_lock:
                    self._waf_backoff_until[tid] = time.monotonic() + self.WAF_BACKOFF_SECONDS
                get_observability().record_waf_state(True, until_ts=time.time() + self.WAF_BACKOFF_SECONDS)
                get_observability().record_check_error("WAF challenge during scan")
                return
            if self._last_scan_expired.get(tid) or scraper.session_expired:
                logger.info("Session expired during scan for %s; auto-relogging in and retrying once", tid)
                scraper, _ = await self._ensure_logged_in(user, force_fresh=True, notify_on_invalid=True)
                if scraper is None:
                    return
                await self._respect_request_cooldown(scraper)
                count, complete = await self._scan_user(user, courses, scraper)
                if self._last_scan_waf.get(tid) or scraper.waf_blocked:
                    with self._state_lock:
                        self._waf_backoff_until[tid] = time.monotonic() + self.WAF_BACKOFF_SECONDS
                    get_observability().record_waf_state(True, until_ts=time.time() + self.WAF_BACKOFF_SECONDS)
                    get_observability().record_check_error("WAF challenge during scan retry")
                    return
                if self._last_scan_expired.get(tid) or scraper.session_expired:
                    with self._state_lock:
                        self._transient_backoff_until[tid] = time.monotonic() + self.TRANSIENT_BACKOFF_SECONDS
                    get_observability().record_check_error("Session expired repeatedly during scan")
                    return
            if complete:
                with self._state_lock:
                    self._incomplete_failures.pop(tid, None)
                    self._transient_backoff_until.pop(tid, None)
                    cycle_m = self._last_cycle_metrics.get(tid)
                obs = get_observability()
                obs.record_waf_state(False)
                obs.record_check_success(
                    {
                        "api_requests": cycle_m.api_requests if cycle_m else 0,
                        "scrape_requests": cycle_m.scrape_requests if cycle_m else 0,
                        "requests_saved": cycle_m.estimated_requests_saved if cycle_m else 0,
                    }
                )
                await self._persist_scraper_session_async(tid, scraper)
                await self._run_db(db.update_last_check, tid)
                try:
                    await self._run_db(
                        db.append_sync_log,
                        tid,
                        "فحص دوري ناجح",
                        f"تم فحص {len(courses)} مقررات"
                        + (f" · {count} تحديث جديد" if count > 0 else " · لا تحديثات جديدة"),
                    )
                except Exception:
                    pass
            else:
                # H7: Exponential backoff on complete=False (capped, resets on success)
                with self._state_lock:
                    failures = self._incomplete_failures.get(tid, 0) + 1
                    self._incomplete_failures[tid] = failures
                    delay = min(
                        self.INCOMPLETE_BACKOFF_BASE * (2 ** (failures - 1)),
                        self.INCOMPLETE_BACKOFF_MAX,
                    )
                    self._transient_backoff_until[tid] = time.monotonic() + delay
                get_observability().record_check_error(f"Incomplete scan for user {tid}")
                logger.warning(
                    "Scan incomplete for %s (consecutive=%d); backing off for %ss",
                    tid,
                    failures,
                    delay,
                )

    def _get_session(self, user: dict) -> LMSScraper:
        tid = int(user["telegram_id"])
        username = user["lms_username"]
        password = user["lms_password"]
        with self._state_lock:
            current = self._sessions.get(tid)
            if current and current[0] == username and current[1] == password:
                return current[2]
            old_scraper = current[2] if current else None
            scraper = LMSScraper(username, password)
            load_fn = getattr(db, "load_lms_session", None)
            restore_fn = getattr(scraper, "restore_session_state", None)
            if callable(load_fn) and callable(restore_fn):
                try:
                    saved = load_fn(tid)
                    if saved and restore_fn(saved):
                        logger.info("Restored persisted LMS session for user %s (no re-login needed)", tid)
                except Exception as exc:
                    logger.debug("Could not restore persisted LMS session for %s: %s", tid, exc)
            self._sessions[tid] = (username, password, scraper)
        if old_scraper is not None:
            self._close_scraper_sync(old_scraper, logout=False)
        return scraper

    async def resume_user(self, telegram_id: int, scraper: LMSScraper = None):
        """Resume monitoring with the fresh LMS session created by the login flow."""
        tid = int(telegram_id)
        lock = self._user_locks.setdefault(tid, asyncio.Lock())
        async with lock:
            await self._discard_session_async(tid, logout=False)
            with self._state_lock:
                self._clear_user_state_locked(tid)
                if scraper:
                    self._sessions[tid] = (scraper.username, scraper.password, scraper)
            if scraper:
                await self._persist_scraper_session_async(tid, scraper)

    def get_user_scraper(self, telegram_id: int) -> Optional[LMSScraper]:
        """Return the active cached scraper for a user if logged in, else None."""
        tid = int(telegram_id)
        with self._state_lock:
            current = self._sessions.get(tid)
            if current and getattr(current[2], "logged_in", False):
                return current[2]
        return None

    async def stop_user(self, telegram_id: int):
        """Clean up active scraper session and cache when a user logs out."""
        await self.invalidate_user_session_async(telegram_id, logout=True)

    async def _notify_auth_stopped(self, telegram_id: int, message: str = None):
        tid = int(telegram_id)
        with self._state_lock:
            if tid in self._auth_alerted:
                return True
        text = message or (
            "🚨 <b>تنبيه: انتهت جلسة موقع الجامعة (LMS)!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "⚠️ انتهت جلسة نظام الجامعة وتوقفت مراقبة المواد مؤقتاً.\n\n"
            "أعد تسجيل الدخول أو حدّث الكوكيز من الأزرار أدناه. ستبقى المواد المراقبة وإعداداتها محفوظة، "
            "وسيتابع البوت الفحص فور تجديد الجلسة."
        )
        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton("🍪 تجديد الجلسة بالكوكيز (تجاوز WAF)", callback_data="cookie_start")],
            [InlineKeyboardButton("🔑 إعادة تسجيل الدخول", callback_data="login_start")],
            [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu")],
        ])
        sent = await self._send(tid, text, keyboard=keyboard, plain=False)
        if sent:
            with self._state_lock:
                self._auth_alerted.add(tid)
        return sent

    @staticmethod
    def _is_auto_downloadable_resource(event: dict) -> bool:
        """Allow automatic file download ONLY for Moodle /mod/resource/ files on the LMS host.

        Explicitly excludes /mod/url/ (SSRF/redirect risk) and non-file modules (/mod/page/, /mod/folder/, etc.).
        """
        if not event.get("is_new") or event.get("content_type") != "resource":
            return False
        url = (event.get("url") or "").strip()
        if not url:
            return False
        parts = urlsplit(url)
        allowed_host = urlsplit(LMS_BASE_URL).netloc.lower()
        if parts.scheme.lower() != "https" or parts.netloc.lower() != allowed_host:
            return False
        path_low = parts.path.lower()
        if "/mod/url/" in path_low:
            return False
        return "/mod/resource/" in path_low

    async def _send_document_html(
        self, tid: int, filename: str, file_bytes: bytes, caption_html: str
    ) -> bool:
        """Send a document with HTML caption, respecting RetryAfter and Forbidden."""
        for attempt in range(4):
            try:
                await self.bot.send_document(
                    chat_id=tid,
                    document=io.BytesIO(file_bytes),
                    filename=filename,
                    caption=caption_html,
                    parse_mode=ParseMode.HTML,
                )
                return True
            except RetryAfter as exc:
                if attempt >= 3:
                    return False
                raw_retry = exc.retry_after
                delay = (raw_retry.total_seconds() if hasattr(raw_retry, "total_seconds") else float(raw_retry)) + 0.5
                await asyncio.sleep(delay)
            except Forbidden:
                await self._on_forbidden(tid)
                return False
            except TelegramError as exc:
                logger.warning("Document HTML send failed for %s; retrying plain: %s", tid, exc)
                try:
                    await self.bot.send_document(
                        chat_id=tid,
                        document=io.BytesIO(file_bytes),
                        filename=filename,
                        caption=caption_html,
                        parse_mode=None,
                    )
                    return True
                except Forbidden:
                    await self._on_forbidden(tid)
                    return False
                except Exception:
                    return False
        return False

    async def _scan_user(self, user: dict, courses: list, scraper: LMSScraper, bypass_cache: bool = False):
        tid = int(user["telegram_id"])
        sent_count = 0
        complete = True
        events = []
        self._last_scan_waf[tid] = False
        self._last_scan_expired[tid] = False
        loop = asyncio.get_running_loop()

        cycle_metrics = ApiCycleMetrics(
            used_api=False,
            api_requests=0,
            scrape_requests=0,
            estimated_requests_saved=0,
            fallback_reason="",
        )
        api_prefetched: Optional[dict[int, dict]] = None

        if self._should_use_moodle_api(user) and courses and getattr(scraper, "http", None) is not None:
            try:
                api_prefetched, cycle_metrics = await loop.run_in_executor(
                    None,
                    self._run_api_prefetch_sync,
                    tid,
                    user,
                    courses,
                    scraper,
                )
            except LMSWafError:
                self._last_scan_waf[tid] = True
                cycle_metrics.fallback_reason = "waf_blocked"
                with self._state_lock:
                    self._last_cycle_metrics[tid] = cycle_metrics
                return 0, False

        # Scan courses strictly sequentially per user (thread-safe on LMSScraper and polite to NetScaler WAF)
        for course in courses:
            if (
                self._last_scan_waf[tid]
                or self._last_scan_expired[tid]
                or scraper.session_expired
                or scraper.waf_blocked
            ):
                complete = False
                break
            cid_int = int(course["course_id"])
            prefetched_for_course = api_prefetched.get(cid_int) if api_prefetched is not None else None
            try:
                if prefetched_for_course is not None:
                    course_events, course_complete, sess_expired, waf_blocked = await self._check_course_result(
                        tid,
                        user,
                        scraper,
                        course,
                        bypass_cache=bypass_cache,
                        prefetched_content=prefetched_for_course,
                    )
                else:
                    cycle_metrics.scrape_requests += 1
                    course_events, course_complete, sess_expired, waf_blocked = await self._check_course_result(
                        tid, user, scraper, course, bypass_cache=bypass_cache
                    )
            except Exception as e:
                logger.error("Error checking course %s for %s: %s", course.get("course_id"), tid, e)
                course_events, course_complete, sess_expired, waf_blocked = [], False, False, False

            if waf_blocked:
                self._last_scan_waf[tid] = True
                complete = False
                break
            if sess_expired:
                self._last_scan_expired[tid] = True
                complete = False
                break
            events.extend(course_events)
            complete = complete and course_complete

        with self._state_lock:
            self._last_cycle_metrics[tid] = cycle_metrics

        for chunk_events, message in self._build_change_chunks(events):
            # H6: NEVER persist notified/seen state before _send returns True!
            sent = await self._send(tid, message, plain=True)
            if sent:
                for event in chunk_events:
                    if event["is_new"]:
                        await self._run_db(self._mark_new_seen, event)
                    else:
                        await self._run_db(self._save_change, event)
                sent_count += len(chunk_events)
                first_ev = chunk_events[0]
                push_body = (
                    f"{first_ev['course_name']}: {first_ev['name']}"
                    if len(chunk_events) == 1
                    else f"{len(chunk_events)} تحديثات جديدة في موادك"
                )
                await self._fire_web_push(user, tid, "🔔 تحديث جديد في LMS", push_body, "/webapp")

                # Direct document dispatch ONLY for newly added /mod/resource/ files (bounded count & size)
                if user.get("notify_resource", 1):
                    new_resources = [e for e in chunk_events if self._is_auto_downloadable_resource(e)]
                    for res_ev in new_resources[:self.MAX_AUTO_DOWNLOAD_COUNT]:
                        try:
                            course_ref = f"{LMS_BASE_URL}/course/view.php?id={res_ev['course_id']}"
                            file_info = await loop.run_in_executor(
                                None,
                                lambda u=res_ev["url"], ru=res_ev.get("raw_url"), ref=course_ref: (
                                    scraper.download_resource(
                                        u,
                                        max_mb=self.MAX_AUTO_DOWNLOAD_MB,
                                        raw_url=ru,
                                        referer=ref,
                                    )
                                ),
                            )
                            if file_info:
                                filename, file_bytes = file_info
                                caption_html = (
                                    f"📎 <b>ملف جديد:</b> {escape_html(res_ev['name'])}\n"
                                    f"📖 <b>المادة:</b> {escape_html(res_ev['course_name'])}"
                                )
                                doc_ok = await self._send_document_html(tid, filename, file_bytes, caption_html)
                                if doc_ok:
                                    logger.info("Direct file delivered: %s to %s", filename, tid)
                                    await asyncio.sleep(0.5)
                        except Exception as dl_err:
                            logger.warning("Direct file send error for %s: %s", tid, dl_err)
            else:
                complete = False
        return sent_count, complete

    async def _is_course_seeded(self, tid: int, cid: int) -> bool:
        fn = getattr(db, "is_course_seeded", None)
        if not callable(fn):
            return False
        try:
            return bool(await self._run_db(fn, tid, cid))
        except Exception as exc:
            logger.debug("is_course_seeded fallback for (%s, %s): %s", tid, cid, exc)
            return False

    async def _check_course(self, tid, user, scraper, course, bypass_cache: bool = False):
        events, ok, _, _ = await self._check_course_result(
            tid, user, scraper, course, bypass_cache=bypass_cache
        )
        return events, ok

    async def _check_course_result(
        self,
        tid,
        user,
        scraper,
        course,
        bypass_cache: bool = False,
        prefetched_content: Optional[dict] = None,
    ):
        loop = asyncio.get_running_loop()
        cid = course["course_id"]
        cname = course["course_name"]

        now = time.monotonic()
        content = prefetched_content
        cache_key = (tid, cid)

        if content is None and not bypass_cache:
            with self._state_lock:
                cached = self._course_cache.get(cache_key)
            if cached and (now - cached[0] < self.COURSE_CACHE_TTL):
                content = cached[1]
                logger.debug("Using course cache for course %s (user %s)", cid, tid)

        if content is None:
            fetch_res = await loop.run_in_executor(
                None, scraper.fetch_course_content, cid
            )
            if isinstance(fetch_res, FetchResult):
                if fetch_res.waf_blocked:
                    logger.warning("WAF blocked LMS fetch for user %s, course %s: %s", tid, cid, fetch_res.error)
                    return [], False, False, True
                if fetch_res.session_expired:
                    logger.info("Session expired during LMS fetch for user %s, course %s", tid, cid)
                    return [], False, True, False
                if not fetch_res.ok:
                    logger.warning("Incomplete LMS content response for user %s, course %s: %s", tid, cid, fetch_res.error)
                    return [], False, False, False
                content = fetch_res.content
            else:
                # Defensive fallback if an external caller passed a mock returning a raw dict
                if not getattr(scraper, "last_fetch_ok", True):
                    logger.warning("Incomplete LMS content response for user %s, course %s", tid, cid)
                    return (
                        [],
                        False,
                        bool(getattr(scraper, "session_expired", False)),
                        bool(getattr(scraper, "waf_blocked", False)),
                    )
                content = fetch_res
            with self._state_lock:
                self._course_cache[cache_key] = (now, content)

        # H6: Use explicit courses.is_seeded instead of len(existing_*) == 0
        course_seeded = await self._is_course_seeded(tid, cid)
        is_first_seed = not course_seeded
        all_sends_ok = True

        assignments = content.get("assignments", [])
        quizzes = content.get("quizzes", [])
        if self.reminder_engine:
            await self._run_db(self.reminder_engine.register_assignments, tid, cid, assignments + quizzes)

        # Auto-detect solved/completed assignments & quizzes from LMS and update DB
        now_ts = int(time.time())
        for task_item in assignments + quizzes:
            if task_item.get("is_submitted"):
                t_type = task_item.get("type", "assign")
                existing_seen = await self._run_db(db.get_seen_content, tid, task_item["id"], t_type)
                was_previously_unsubmitted = existing_seen is not None and not bool(existing_seen.get("is_submitted", 0))
                if was_previously_unsubmitted:
                    due_ts = _parse_due_date(
                        task_item.get("due_date") or (existing_seen.get("due_date") if existing_seen else "")
                    )
                    if due_ts and due_ts < now_ts - 172800:
                        await self._run_db(db.mark_assignment_submitted, tid, task_item["id"], 1)
                        continue
                    t_label = "الواجب" if t_type == "assign" else "الاختبار/المهمة"
                    done_msg = (
                        f"✅ <b>تم رصد إنجاز {escape_html(t_label)} تلقائياً في LMS!</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📖 المادة: <b>{escape_html(cname)}</b>\n"
                        f"📝 المهمة: <b>{escape_html(task_item.get('name', ''))}</b>\n"
                        f"🔕 <i>تم تحديث حالتها إلى (منجز) وإيقاف التذكيرات الزمنية الخاصة بها تلقائياً.</i>"
                    )
                    sent = await self._send(tid, done_msg)
                    if sent:
                        await self._run_db(db.mark_assignment_submitted, tid, task_item["id"], 1)
                        await self._fire_web_push(
                            user, tid, f"✅ تم إنجاز {t_label}", f"{cname}: {task_item.get('name', '')}", "/webapp"
                        )
                    else:
                        all_sends_ok = False
                else:
                    await self._run_db(db.mark_assignment_submitted, tid, task_item["id"], 1)

        events = []

        if is_first_seed:
            # H9: Delegate silent initial persistence of seen_content, grades, announcements,
            # attendance & is_seeded to sync_service without flooding notifications on first scan.
            await self._run_db(
                seed_course_snapshot,
                db,
                tid,
                cid,
                content,
                course_name=cname,
                mark_seeded=True,
                reminder_engine=None,
                include_seen=True,
            )
            return events, all_sends_ok, False, False

        for item in assignments:
            event = await self._run_db(
                self._collect_change, tid, cid, cname, item, "assign", user.get("notify_assign", 1)
            )
            if event:
                events.append(event)

        for item in quizzes:
            event = await self._run_db(
                self._collect_change, tid, cid, cname, item, "quiz", user.get("notify_quiz", 1)
            )
            if event:
                events.append(event)

        for item in content.get("resources", []):
            event = await self._run_db(
                self._collect_change, tid, cid, cname, item, "resource", user.get("notify_resource", 1)
            )
            if event:
                events.append(event)

        # 4. Gradebook & Quiz Marks Radar (seeded course)
        try:
            grades_list = content.get("grades", [])
            quiz_cmids = {str(q["id"]).replace("quiz_", "") for q in quizzes}

            def _same_grade_val(v1: str, v2: str) -> bool:
                s1 = " ".join(str(v1 or "").split()).strip()
                s2 = " ".join(str(v2 or "").split()).strip()
                if s1 == s2:
                    return True
                if not s1 or not s2:
                    return False
                try:
                    n1 = float(s1.replace("٫", ".").replace(",", "."))
                    n2 = float(s2.replace("٫", ".").replace(",", "."))
                    return abs(n1 - n2) < 1e-6
                except ValueError:
                    return s1.casefold() == s2.casefold()

            for g in grades_list:
                item_id = g["item_id"]
                item_name = g.get("item_name", "تقييم")
                grade_val = (g.get("grade_val") or "").strip()
                grade_max = (g.get("grade_max") or "").strip()
                pct = (g.get("percentage") or "").strip()
                fb = (g.get("feedback") or "").strip()
                g_url = g.get("url", "")
                g_cmid = str(item_id).replace("mod_", "")
                is_quiz_grade = bool(g.get("is_quiz")) or g_cmid in quiz_cmids or "/mod/quiz/" in g_url

                old_g = await self._run_db(db.get_grade, tid, cid, item_id)
                old_val = (old_g.get("grade_val") or "").strip() if old_g else ""

                should_notify = (
                    bool(grade_val)
                    and not _same_grade_val(grade_val, old_val)
                    and bool(user.get("notify_grade", 1))
                )

                if should_notify:
                    if is_quiz_grade:
                        header_line = (
                            "🔄 <b>تم تحديث علامة الكويز في LMS!</b>"
                            if old_val else
                            "🎓 <b>تم إصدار علامة الكويز في LMS!</b>"
                        )
                        item_label = "الكويز"
                        link_label = "فتح الكويز في LMS"
                    else:
                        header_line = "🎯 <b>تم رصد علامة جديدة في LMS!</b>"
                        item_label = "التقييم"
                        link_label = "عرض سجل العلامات"

                    g_lines = [
                        header_line,
                        "━━━━━━━━━━━━━━━━━━━━━━",
                        f"📖 المادة: <b>{escape_html(cname)}</b>",
                        f"📝 {item_label}: <b>{escape_html(item_name)}</b>",
                        f"🏆 العلامة: <code>{escape_html(grade_val)}</code>"
                        + (f" <i>(المدى: {escape_html(grade_max)})</i>" if grade_max else ""),
                    ]
                    if old_val:
                        g_lines.append(f"↩️ <i>(العلامة السابقة: <code>{escape_html(old_val)}</code>)</i>")
                    if pct:
                        g_lines.append(f"📊 النسبة: <code>{escape_html(pct)}</code>")
                    if fb:
                        g_lines.append(f"💬 ملاحظات الدكتور: <i>{escape_html(fb[:300])}</i>")
                    if g_url:
                        g_lines.append(f"🔗 {html_link(link_label, g_url)}")

                    # H6: Persist notified grade ONLY AFTER _send returns True
                    sent = await self._send(tid, "\n".join(g_lines))
                    if sent:
                        await self._run_db(
                            db.upsert_grade, tid, cid, item_id, item_name, grade_val, grade_max, pct, fb, g_url
                        )
                        await self._fire_web_push(
                            user, tid, f"🎯 علامة جديدة: {cname}", f"{item_name}: {grade_val}", "/webapp"
                        )
                    else:
                        all_sends_ok = False
                else:
                    await self._run_db(
                        db.upsert_grade, tid, cid, item_id, item_name, grade_val, grade_max, pct, fb, g_url
                    )
        except Exception as ge:
            logger.warning("Error checking grades for course %s (user %s): %s", cid, tid, ge)

        # 5. Course Announcements & Forum Radar (seeded course)
        try:
            announcements_list = content.get("announcements", [])
            for ann in announcements_list:
                discuss_id = ann["discuss_id"]
                existing_ann = await self._run_db(db.get_announcement, tid, discuss_id)
                if existing_ann is not None:
                    continue

                body_text = ""
                author = ann.get("author", "")
                posted_date = ann.get("posted_date", "")

                if ann.get("url"):
                    details = await loop.run_in_executor(None, scraper.get_announcement_details, ann["url"])
                    body_text = details.get("body", "")
                    author = author or details.get("author", "")
                    posted_date = posted_date or details.get("date", "")

                if user.get("notify_announcement", 1):
                    a_lines = [
                        "📢 <b>إعلان جديد من مدرس المساق!</b>",
                        "━━━━━━━━━━━━━━━━━━━━━━",
                        f"📖 المادة: <b>{escape_html(cname)}</b>",
                        f"📌 الموضوع: <b>{escape_html(ann.get('title', 'إعلان'))}</b>",
                    ]
                    if author:
                        a_lines.append(f"👨‍🏫 الناشر: {escape_html(author)}")
                    if posted_date:
                        a_lines.append(f"🕒 التاريخ: <code>{escape_html(posted_date)}</code>")
                    if body_text:
                        a_lines.append(f"\n📝 <b>نص الإعلان:</b>\n{escape_html(body_text[:600])}")
                    if ann.get("url"):
                        a_lines.append(f"\n🔗 {html_link('فتح الإعلان في LMS', ann['url'])}")

                    # H6: Save announcement ONLY AFTER _send returns True
                    sent = await self._send(tid, "\n".join(a_lines))
                    if sent:
                        await self._run_db(
                            db.upsert_announcement,
                            tid,
                            cid,
                            discuss_id,
                            ann.get("forum_name", "منتدى المقرر"),
                            ann.get("title", "إعلان جديد"),
                            author,
                            posted_date,
                            body_text,
                            ann.get("url", ""),
                        )
                        await self._fire_web_push(
                            user,
                            tid,
                            f"📢 إعلان جديد: {cname}",
                            str(ann.get("title", "إعلان جديد")),
                            "/webapp",
                        )
                    else:
                        all_sends_ok = False
                else:
                    await self._run_db(
                        db.upsert_announcement,
                        tid,
                        cid,
                        discuss_id,
                        ann.get("forum_name", "منتدى المقرر"),
                        ann.get("title", "إعلان جديد"),
                        author,
                        posted_date,
                        body_text,
                        ann.get("url", ""),
                    )
        except Exception as ane:
            logger.warning("Error checking announcements for course %s (user %s): %s", cid, tid, ane)

        # 6. Attendance & Absence Radar (seeded course)
        try:
            attendance_list = content.get("attendance", [])
            for att in attendance_list:
                att_id = att["att_id"]
                old_att = await self._run_db(db.get_attendance, tid, cid, att_id)

                old_sessions_map = {}
                old_date_counts: dict[str, int] = {}
                if old_att and old_att.get("sessions_json"):
                    try:
                        for s in json.loads(old_att["sessions_json"]):
                            s_date = s.get("date")
                            if s_date:
                                occ = old_date_counts.get(s_date, 0)
                                old_date_counts[s_date] = occ + 1
                                old_sessions_map[(s_date, occ)] = s.get("status", "")
                    except Exception:
                        pass

                new_sessions = att.get("sessions", [])
                changed_sessions = []
                new_date_counts: dict[str, int] = {}
                if user.get("notify_attendance", 1):
                    for s in new_sessions:
                        s_date = s.get("date", "")
                        s_status = s.get("status", "")
                        if not s_date or not s_status:
                            continue
                        occ = new_date_counts.get(s_date, 0)
                        new_date_counts[s_date] = occ + 1
                        prev_st = old_sessions_map.get((s_date, occ))
                        if prev_st != s_status:
                            changed_sessions.append((s, prev_st))

                att_sent_ok = True
                if changed_sessions:
                    for s, prev_st in changed_sessions:
                        cat = LMSScraper._parse_attendance_status_category(s.get("status", ""))
                        if cat == "present":
                            st_badge = "✅ حاضر (Present)"
                        elif cat == "absent":
                            st_badge = "❌ غائب (Absent)"
                        elif cat == "late":
                            st_badge = "⏳ متأخر (Late)"
                        elif cat == "excused":
                            st_badge = "📝 معذور (Excused)"
                        else:
                            st_badge = f"📌 {escape_html(s.get('status', ''))}"

                        att_lines = [
                            "📋 <b>تحديث سجل الحضور والغياب في LMS!</b>",
                            "━━━━━━━━━━━━━━━━━━━━━━",
                            f"📖 المادة: <b>{escape_html(cname)}</b>",
                            f"📅 تاريخ المحاضرة: <code>{escape_html(s.get('date', ''))}</code>",
                            f"📌 الحالة المسجلة: <b>{st_badge}</b>",
                        ]
                        if prev_st:
                            att_lines.append(f"🔄 <i>(تغيرت من: {escape_html(prev_st)})</i>")
                        if s.get("points"):
                            att_lines.append(f"🎯 النقاط: <code>{escape_html(s['points'])}</code>")
                        if s.get("remarks"):
                            att_lines.append(f"💬 ملاحظات: <i>{escape_html(s['remarks'])}</i>")

                        att_lines.append(
                            f"\n📊 <b>ملخص حضورك في المادة:</b>\n"
                            f"✅ حاضر: <code>{att.get('present_count', 0)}</code>  |  "
                            f"❌ غائب: <code>{att.get('absent_count', 0)}</code>  |  "
                            f"📈 النسبة: <code>{escape_html(att.get('percentage_str') or '—')}</code>"
                        )
                        if att.get("url"):
                            att_lines.append(f"🔗 {html_link('فتح سجل الحضور في LMS', att['url'])}")
                        if not await self._send(tid, "\n".join(att_lines)):
                            att_sent_ok = False
                            all_sends_ok = False
                        else:
                            await self._fire_web_push(
                                user,
                                tid,
                                f"📋 تحديث الحضور: {cname}",
                                f"{s.get('date', '')} — {s.get('status', '')}",
                                "/webapp",
                            )

                # H6: Only persist attendance snapshot if no notification failed
                if att_sent_ok:
                    await self._run_db(
                        db.upsert_attendance,
                        tid,
                        cid,
                        att_id,
                        taken_sessions=att.get("taken_sessions", 0),
                        total_sessions=att.get("total_sessions", 0),
                        present_count=att.get("present_count", 0),
                        absent_count=att.get("absent_count", 0),
                        late_count=att.get("late_count", 0),
                        excused_count=att.get("excused_count", 0),
                        points_str=att.get("points_str", ""),
                        percentage_str=att.get("percentage_str", ""),
                        sessions_json=json.dumps(new_sessions, ensure_ascii=False),
                        url=att.get("url", ""),
                    )

            # F6: Absence Risk Alert (triggered on warning/critical/deprived when risk worsens)
            if (
                attendance_list
                and getattr(config, "ENABLE_ABSENCE_RISK", True)
                and user.get("notify_absence_risk", 1)
            ):
                total_abs = sum(max(0, int(a.get("absent_count") or 0)) for a in attendance_list)
                total_sess = sum(
                    max(int(a.get("total_sessions") or 0), int(a.get("taken_sessions") or 0))
                    for a in attendance_list
                )
                latest_course = None
                get_course_fn = getattr(db, "get_course", None)
                if callable(get_course_fn):
                    try:
                        latest_course = await self._run_db(get_course_fn, tid, cid)
                    except Exception:
                        latest_course = None
                effective_course = latest_course or course
                credit_hours = max(1, int(effective_course.get("credit_hours") or 3))
                max_pct = float(
                    user.get("max_absence_pct")
                    or getattr(config, "DEFAULT_MAX_ABSENCE_PCT", 15.0)
                )
                risk = calculate_absence_risk(
                    total_abs,
                    total_sess,
                    credit_hours=credit_hours,
                    max_absence_pct=max_pct,
                    course_name=cname,
                )
                prev_level = str(effective_course.get("last_risk_level") or "").strip().lower()
                new_level = str(risk.get("risk_level") or "safe").strip().lower()
                prev_rank = _RISK_LEVEL_RANK.get(prev_level, 0)
                new_rank = _RISK_LEVEL_RANK.get(new_level, 0)
                set_risk_fn = getattr(db, "set_course_risk_level", None)

                if risk.get("at_risk") and new_rank > prev_rank:
                    risk_html = (
                        f"{escape_html(risk['message'])}\n"
                        "━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"📖 المادة: <b>{escape_html(cname)}</b>\n"
                        f"❌ الغيابات: <code>{risk['absent_count']}</code> من <code>{risk['max_allowed']}</code>\n"
                        f"⏳ المتبقي قبل الحرمان: <code>{risk['remaining']}</code>\n"
                        f"📊 نسبة الغياب: <code>{risk['absence_pct']}%</code> (الحد: <code>{risk['max_absence_pct']:g}%</code>)"
                    )
                    sent_risk = await self._send(tid, risk_html)
                    if sent_risk:
                        if callable(set_risk_fn):
                            await self._run_db(set_risk_fn, tid, cid, new_level)
                        await self._fire_web_push(
                            user, tid, f"⚠️ خطر الغياب: {cname}", risk["message"], "/webapp"
                        )
                    else:
                        all_sends_ok = False
                elif not risk.get("at_risk") and prev_rank > 0 and callable(set_risk_fn):
                    await self._run_db(set_risk_fn, tid, cid, "safe")
        except Exception as atte:
            logger.warning("Error checking attendance for course %s (user %s): %s", cid, tid, atte)

        return events, all_sends_ok, False, False

    @staticmethod
    def _normalize_name(value: str) -> str:
        s = " ".join(str(value or "").split()).strip().casefold()
        # Moodle switches default forum name between English and Arabic depending on session language
        if s in ("announcements", "الإعلانات", "الاعلانات", "إعلانات", "اعلانات"):
            return "__default_announcements__"
        return s

    @staticmethod
    def _same_due_date(old_due: str, new_due: str) -> bool:
        o = " ".join(str(old_due or "").split()).strip()
        n = " ".join(str(new_due or "").split()).strip()
        if o.casefold() == n.casefold():
            return True
        if not o or not n:
            return False
        ts_o = _parse_due_date(o)
        ts_n = _parse_due_date(n)
        if ts_o is not None and ts_n is not None:
            return abs(ts_o - ts_n) < 120
        return False

    def _collect_change(self, tid, cid, cname, item, content_type, enabled):
        content_id = str(item["id"])
        name = (item.get("name") or "").strip()
        url = (item.get("url") or "").strip()
        due = (item.get("due_date") or "").strip()
        new_sub = bool(item.get("is_submitted", False))
        existing = db.get_seen_content(tid, content_id, content_type)
        now_ts = int(time.time())

        if existing:
            old_name = (existing.get("content_name") or "").strip()
            old_url = (existing.get("content_url") or "").strip()
            old_due = (existing.get("due_date") or "").strip()
            old_sub = bool(existing.get("is_submitted", 0))

            effective_sub = 1 if (old_sub or new_sub) else 0
            effective_name = name or old_name
            # Never erase a known due_date with an empty string on a transient scrape miss
            effective_due = due or old_due

            # 1. Already-seen resources: silently refresh metadata/clean URLs, never spam repeat summaries
            if content_type == "resource":
                if effective_name != old_name or url != old_url:
                    db.update_seen_content(tid, content_id, content_type, effective_name, url, effective_due)
                return None

            # 2. Already-completed assignments & quizzes: silently sync metadata, never notify again
            if effective_sub == 1:
                if effective_name != old_name or url != old_url or effective_due != old_due or not old_sub:
                    db.update_seen_content(
                        tid, content_id, content_type,
                        effective_name, url, effective_due, is_submitted=1,
                    )
                return None

            # 3. Check for genuine, actionable changes on OPEN/UNSUBMITTED assignments & quizzes
            changes = []
            if name and self._normalize_name(old_name) != self._normalize_name(name):
                changes.append(
                    f"تغيّر الاسم: «{self._one_line(old_name)}» ← «{self._one_line(name)}»"
                )

            if due and not self._same_due_date(old_due, due):
                new_due_ts = _parse_due_date(due)
                old_due_ts = _parse_due_date(old_due) if old_due else None
                # Only notify about deadline discovery/changes if the new deadline is still in the future
                is_future_deadline = (new_due_ts is None) or (new_due_ts > now_ts)
                if is_future_deadline:
                    if old_due:
                        changes.append(
                            f"تغيّر موعد التسليم: «{self._one_line(old_due)}» ← "
                            f"«{self._one_line(due)}»"
                        )
                    elif old_due_ts is None:
                        changes.append(f"تم تحديد موعد التسليم: «{self._one_line(due)}»")

            # Note: Never trigger notifications for URL-only parameter changes on the same cmid
            if not changes:
                if effective_name != old_name or url != old_url or effective_due != old_due:
                    db.update_seen_content(
                        tid, content_id, content_type,
                        effective_name, url, effective_due, is_submitted=effective_sub,
                    )
                return None

            if not enabled:
                db.update_seen_content(
                    tid, content_id, content_type,
                    effective_name, url, effective_due, is_submitted=effective_sub,
                )
                return None

            return {
                "telegram_id": tid,
                "course_id": cid,
                "course_name": cname,
                "content_id": content_id,
                "content_type": content_type,
                "name": effective_name,
                "url": url,
                "raw_url": item.get("raw_url", ""),
                "due": effective_due,
                "is_submitted": effective_sub,
                "is_new": False,
                "changes": changes,
            }

        # Brand new item (existing is None)
        is_sub_val = 1 if new_sub else 0
        # Do not notify about newly-discovered assignments/quizzes that are ALREADY submitted or ALREADY past due
        if content_type in ("assign", "quiz"):
            due_ts = _parse_due_date(due) if due else None
            if is_sub_val == 1 or (due_ts is not None and due_ts < now_ts):
                db.mark_seen(tid, cid, content_id, content_type, name, url, due, is_submitted=is_sub_val)
                return None

        if not enabled:
            db.mark_seen(tid, cid, content_id, content_type, name, url, due, is_submitted=is_sub_val)
            return None

        return {
            "telegram_id": tid,
            "course_id": cid,
            "course_name": cname,
            "content_id": content_id,
            "content_type": content_type,
            "name": name,
            "url": url,
            "raw_url": item.get("raw_url", ""),
            "due": due,
            "is_submitted": is_sub_val,
            "is_new": True,
            "changes": [],
        }

    @staticmethod
    def _one_line(value):
        return " ".join(str(value or "غير محدد").split())

    def _build_change_chunks(self, events, max_chars=3400):
        if not events:
            return []

        labels = {"assign": "واجب", "quiz": "كويز", "resource": "مورد"}
        grouped = {}
        for event in events:
            grouped.setdefault(
                (event["course_id"], event["course_name"]), []
            ).append(event)

        chunks = []
        current_events = []
        current_lines = []
        current_course = None

        for (course_id, course_name), course_events in grouped.items():
            for event in course_events:
                course_key = (course_id, course_name)
                item_label = labels.get(event["content_type"], "محتوى")
                status = "🆕 جديد" if event["is_new"] else "✏️ تحديث"
                block = []
                if current_course != course_key:
                    block.append(f"📚 المادة: {self._one_line(course_name)}")
                block.append(
                    f"{status} {item_label}: {self._one_line(event['name'])}"
                )
                if event["is_new"]:
                    block.append(f"   التغيير: إضافة {item_label} جديد للمادة")
                else:
                    block.extend(f"   • {change}" for change in event["changes"])
                if event["is_new"] and event["due"]:
                    block.append(f"   • موعد التسليم: {self._one_line(event['due'])}")
                if event["url"]:
                    block.append(f"   🔗 {event['url']}")

                proposed = "\n".join(current_lines + block)
                if current_events and len(proposed) > max_chars:
                    chunks.append((current_events, "\n".join(current_lines)))
                    current_events = []
                    current_lines = []
                    current_course = None
                    if not block or not block[0].startswith("📚 المادة:"):
                        block.insert(0, f"📚 المادة: {self._one_line(course_name)}")

                current_lines.extend(block)
                current_events.append(event)
                current_course = course_key

        if current_events:
            chunks.append((current_events, "\n".join(current_lines)))

        total = len(events)
        return [
            (
                chunk_events,
                f"🔔 ملخص تغييرات المواد ({index}/{len(chunks)})\n"
                f"عدد التغييرات: {total}\n\n{body}",
            )
            for index, (chunk_events, body) in enumerate(chunks, start=1)
        ]

    @staticmethod
    def _mark_new_seen(event):
        db.mark_seen(
            event["telegram_id"], event["course_id"], event["content_id"],
            event["content_type"], event["name"], event["url"], event["due"],
            is_submitted=event.get("is_submitted", 0),
        )

    @staticmethod
    def _save_change(event):
        if not event["is_new"]:
            db.update_seen_content(
                event["telegram_id"], event["content_id"], event["content_type"],
                event["name"], event["url"], event["due"],
                is_submitted=event.get("is_submitted", 0),
            )

    async def _on_forbidden(self, chat_id: int) -> None:
        """Disable notifications in DB when Telegram returns Forbidden (user blocked the bot)."""
        fn = getattr(db, "set_user_notifications_enabled", None)
        if callable(fn):
            try:
                await self._run_db(fn, int(chat_id), False)
            except Exception as exc:
                logger.warning("Failed to disable notifications after Forbidden for %s: %s", chat_id, exc)

    async def _send(
        self,
        chat_id: int,
        text: str,
        keyboard: InlineKeyboardMarkup = None,
        plain: bool = False,
    ) -> bool:
        html_text = escape_html(text) if plain else text
        ok = await send_html_message(
            self.bot,
            chat_id,
            html_text,
            reply_markup=keyboard,
            disable_web_page_preview=True,
            on_forbidden=self._on_forbidden,
        )
        if ok:
            await asyncio.sleep(0.3)
        return ok

    async def force_check(self, telegram_id: int):
        user = await self._run_db(db.get_user, telegram_id)
        if not user:
            return 0, "المستخدم غير مسجّل"

        courses = await self._run_db(db.get_user_courses, telegram_id, True)
        if not courses:
            return 0, "لا توجد مواد مراقَبة"

        tid = int(telegram_id)
        lock = self._user_locks.setdefault(tid, asyncio.Lock())
        async with lock:
            scraper = await self._run_db(self._get_session, user)
            with self._state_lock:
                needs_relogin = (not scraper.logged_in) or (tid in self._auth_required)
            if needs_relogin:
                scraper, err = await self._ensure_logged_in(user, force_fresh=True, notify_on_invalid=False)
                if scraper is None:
                    with self._state_lock:
                        if tid in self._auth_required:
                            return 0, "بيانات تسجيل الدخول إلى LMS غير صالحة؛ أعد تسجيل الدخول من البوت"
                    return 0, err or "فشل تسجيل الدخول إلى LMS"
            with self._state_lock:
                self._auth_required.discard(tid)
                self._auth_alerted.discard(tid)
                # Invalidate course cache for this user's courses to ensure fresh data
                for c in courses:
                    self._course_cache.pop((tid, c["course_id"]), None)
            count, complete = await self._scan_user(user, courses, scraper, bypass_cache=True)
            if self._last_scan_waf.get(tid) or scraper.waf_blocked:
                with self._state_lock:
                    self._waf_backoff_until[tid] = time.monotonic() + self.WAF_BACKOFF_SECONDS
                get_observability().record_waf_state(True, until_ts=time.time() + self.WAF_BACKOFF_SECONDS)
                get_observability().record_check_error("WAF challenge during force_check")
                return count, "جدار حماية موقع الجامعة طلب تحققاً أمنياً مؤقتاً؛ تم إيقاف الفحص مؤقتاً"
            if self._last_scan_expired.get(tid) or scraper.session_expired:
                scraper, err = await self._ensure_logged_in(user, force_fresh=True, notify_on_invalid=False)
                if scraper is None:
                    return count, err or "انتهت جلسة LMS وتعذّر تجديدها مؤقتاً"
                count, complete = await self._scan_user(user, courses, scraper, bypass_cache=True)
                if self._last_scan_expired.get(tid) or scraper.session_expired:
                    get_observability().record_check_error("Session expired during force_check retry")
                    return count, "انتهت جلسة LMS؛ حاول مجدداً بعد قليل"
            if complete:
                with self._state_lock:
                    self._incomplete_failures.pop(tid, None)
                    self._transient_backoff_until.pop(tid, None)
                    cycle_m = self._last_cycle_metrics.get(tid)
                obs = get_observability()
                obs.record_waf_state(False)
                obs.record_check_success(
                    {
                        "api_requests": cycle_m.api_requests if cycle_m else 0,
                        "scrape_requests": cycle_m.scrape_requests if cycle_m else 0,
                        "requests_saved": cycle_m.estimated_requests_saved if cycle_m else 0,
                    }
                )
                await self._persist_scraper_session_async(tid, scraper)
                await self._run_db(db.update_last_check, tid)
                try:
                    await self._run_db(
                        db.append_sync_log,
                        tid,
                        "فحص فوري (تيليجرام)",
                        f"تم فحص {len(courses)} مقررات"
                        + (f" · {count} تحديث جديد" if count > 0 else " · لا تحديثات جديدة"),
                    )
                except Exception:
                    pass
                return count, "ok"
            get_observability().record_check_error(f"Incomplete force_check for user {tid}")
            return count, "تعذر إكمال الفحص؛ ستتم إعادة المحاولة"
