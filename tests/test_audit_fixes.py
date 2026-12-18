"""Regression tests for all issues identified and fixed in the full codebase audit."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from bs4 import BeautifulSoup
from cryptography.fernet import Fernet

# Isolated test env BEFORE importing project modules
_TEST_KEY = Fernet.generate_key().decode("utf-8")
os.environ["DATABASE_URL"] = ""
os.environ["DIRECT_URL"] = ""
os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_AUDIT_FIXES"
os.environ["OWNER_TELEGRAM_ID"] = "1"
os.environ["ENCRYPTION_KEY"] = _TEST_KEY

import config
import database as db
from handlers import auth as h_auth
from handlers import callbacks as h_callbacks
from handlers import courses as h_courses
from monitor import MonitorEngine
from reminder import ReminderEngine
from scraper.client import LMSHttpClient
from scraper.dates import normalize_due_date_year
from scraper.parsers import parse_assignment_status_soup, parse_grades_soup
from services.observability import ObservabilityState, get_observability

REPO_ROOT = Path(__file__).resolve().parent.parent
NODE_BIN = shutil.which("node")
requires_node = pytest.mark.skipif(NODE_BIN is None, reason="node binary not found")


@pytest.fixture()
def isolated_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = str(tmp_path / "audit_fixes.db")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("DIRECT_URL", "")
    monkeypatch.setenv("ENCRYPTION_KEY", _TEST_KEY)
    monkeypatch.setattr(db, "DATABASE_PATH", db_file)
    monkeypatch.setattr(db, "DATABASE_URL", "")
    monkeypatch.setattr(db, "DIRECT_URL", "")
    db.close()
    db.init_db()
    get_observability().reset()
    yield db_file
    get_observability().reset()
    db.close()


# ── 1. Database Fixes ────────────────────────────────────────────────────────


def test_db_undecryptable_legacy_password_not_overwritten(isolated_db, monkeypatch):
    tid = 1001
    db.save_user(tid, "20240001", "initial_pw")
    # Inject a valid-looking Fernet token encrypted with an unknown key (unprefixed legacy)
    wrong_key_token = Fernet(Fernet.generate_key()).encrypt(b"secret").decode("utf-8")
    with db.DBContext() as ctx:
        ctx.execute("UPDATE users SET lms_password=? WHERE telegram_id=?", (wrong_key_token, tid))

    user = db.get_user(tid)
    assert user is not None
    assert user["lms_password"] == ""

    # Stored ciphertext must remain untouched (not re-encrypted garbage)
    with db.DBContext() as ctx:
        row = ctx.fetchone("SELECT lms_password FROM users WHERE telegram_id=?", (tid,))
    assert row["lms_password"] == wrong_key_token


def test_db_update_seen_content_preserves_existing_name_and_url(isolated_db):
    tid = 1002
    db.save_user(tid, "u1", "pw1")
    db.add_course(tid, 50, "Algorithms")
    db.mark_seen(tid, 50, "assign_1", "assign", "HW 1", "https://mulms.mutah.edu.jo/a/1", "2026-12-01")

    db.update_seen_content(tid, "assign_1", "assign", is_submitted=1)
    row = db.get_seen_content(tid, "assign_1", "assign")
    assert row["content_name"] == "HW 1"
    assert row["content_url"] == "https://mulms.mutah.edu.jo/a/1"
    assert row["is_submitted"] == 1


def test_db_set_notifications_false_disables_digest_and_absence_risk(isolated_db):
    tid = 1003
    db.save_user(tid, "u3", "pw3")
    db.set_monitoring(tid, True)
    db.set_user_notifications_enabled(tid, False)
    u = db.get_user_settings(tid)
    assert u["is_monitoring"] == 0
    assert u["digest_enabled"] == 0
    assert u["notify_absence_risk"] == 0
    assert db.get_digest_users() == []


def test_db_list_app_sessions_cleans_orphaned_push_subscriptions(isolated_db):
    tid = 1004
    db.save_user(tid, "u4", "pw4")
    tok = db.create_app_session(tid, "Phone", ttl_seconds=-10)
    db.save_push_subscription(tid, "https://push.example/expired-dev", "p1", "a1", device_token=tok)
    assert len(db.get_push_subscriptions(tid)) == 1

    sessions = db.list_app_sessions(tid)
    assert sessions == []
    assert db.get_push_subscriptions(tid) == []


def test_db_pg_merge_user_meta_both_nested_keys_exact_placeholders(monkeypatch):
    captured: list[tuple[str, tuple]] = []

    class _FakeCtx:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def fetchone(self, sql, params=()):
            captured.append((sql, params))
            return {"user_meta": json.dumps({"notes": {"a": "1"}, "course_meta": {"10": {"room": "B"}}})}

    monkeypatch.setattr(db, "_get_pg_url", lambda *a, **k: "postgresql://fake/db")
    monkeypatch.setattr(db, "psycopg", object())
    monkeypatch.setattr(db, "ConnectionPool", object())
    monkeypatch.setattr(db, "DBContext", lambda *a, **k: _FakeCtx())

    res = db.merge_user_meta(
        99,
        {"notes": {"a": "1"}, "course_meta": {"10": {"room": "B"}}, "absence_limit": 15},
    )
    assert res["notes"] == {"a": "1"}
    assert len(captured) == 1
    sql, params = captured[0]
    assert sql.count("%s") == len(params), f"SQL placeholders ({sql.count('%s')}) != params ({len(params)})"


# ── 2. Observability, Monitor & Reminder Fixes ───────────────────────────────


def test_observability_heartbeat_and_atomic_claim_stale_alert():
    obs = ObservabilityState(started_at=1000.0)
    obs.set_monitor_running(True)
    obs.record_check_success(now_ts=1000.0)

    # Heartbeat at t=4500 keeps monitor fresh at t=5000 even though last_successful_check_at is 4000s ago
    obs.record_heartbeat(now_ts=4500.0)
    assert obs.is_stale(threshold_seconds=3600, now_ts=5000.0) is False
    assert obs.snapshot(now_ts=5000.0)["total_checks"] == 1  # heartbeat does not inflate total_checks

    # After 3600s without heartbeat -> claim_stale_alert succeeds ONCE atomically
    assert obs.claim_stale_alert(threshold_seconds=3600, now_ts=8200.0) is True
    assert obs.claim_stale_alert(threshold_seconds=3600, now_ts=8201.0) is False


def test_monitor_first_seed_suppresses_assign_quiz_resource_notifications(isolated_db):
    db.save_user(1, "20240001", "pw", "42", "Student")
    db.add_course(1, 201, "Compiler Design")
    # Course is NOT seeded yet (`is_seeded = 0`)
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=True)
    eng = MonitorEngine(bot)
    eng._send = AsyncMock(return_value=True)

    content = {
        "assignments": [{"id": "assign_1", "name": "Old HW", "url": "https://mulms.mutah.edu.jo/a/1", "due_date": "2027-01-10", "is_submitted": False}],
        "quizzes": [{"id": "quiz_2", "name": "Old Quiz", "url": "https://mulms.mutah.edu.jo/q/2", "due_date": "2027-01-11", "is_submitted": False}],
        "resources": [{"id": "res_3", "name": "Old Slides.pdf", "url": "https://mulms.mutah.edu.jo/r/3"}],
        "grades": [],
        "announcements": [],
        "attendance": [],
    }
    events, ok, _, _ = asyncio.run(
        eng._check_course_result(1, db.get_user(1), MagicMock(), db.get_course(1, 201), bypass_cache=True, prefetched_content=content)
    )
    assert ok is True
    assert events == [], "First seed must NOT emit change events for existing items"
    assert eng._send.await_count == 0
    assert db.is_course_seeded(1, 201) is True
    assert db.is_seen(1, "assign_1", "assign") is True
    assert db.is_seen(1, "quiz_2", "quiz") is True
    assert db.is_seen(1, "res_3", "resource") is True


def test_monitor_attendance_same_date_two_sessions_no_repeat_alerts(isolated_db):
    db.save_user(1, "20240001", "pw", "42", "Student")
    db.add_course(1, 202, "Lab Course")
    db.mark_course_seeded(1, 202, True)

    sessions = [
        {"date": "Sun 22 Nov 2026", "description": "Lecture 1", "status": "Present"},
        {"date": "Sun 22 Nov 2026", "description": "Lab 1", "status": "Absent"},
    ]
    db.upsert_attendance(
        1, 202, "att_202",
        taken_sessions=2, total_sessions=2, present_count=1, absent_count=1,
        sessions_json=json.dumps(sessions),
    )

    bot = MagicMock()
    bot.send_message = AsyncMock(return_value=True)
    eng = MonitorEngine(bot)
    eng._send = AsyncMock(return_value=True)

    content = {
        "assignments": [], "quizzes": [], "resources": [], "grades": [], "announcements": [],
        "attendance": [{
            "att_id": "att_202", "taken_sessions": 2, "total_sessions": 2,
            "present_count": 1, "absent_count": 1, "sessions": sessions,
            "url": "https://mulms.mutah.edu.jo/mod/attendance/view.php?id=202",
        }],
    }
    asyncio.run(
        eng._check_course_result(1, db.get_user(1), MagicMock(), db.get_course(1, 202), bypass_cache=True, prefetched_content=content)
    )
    assert eng._send.await_count == 0, "Unchanged same-date sessions must not re-alert"


def test_reminder_send_respects_user_web_push_opt_out(isolated_db, monkeypatch):
    db.save_user(1, "20240001", "pw", "42", "Student")
    db.add_course(1, 101, "Networks")
    db.update_settings(1, enable_web_push=0)
    monkeypatch.setattr(config, "ENABLE_WEB_PUSH", True)

    push_calls = []
    import reminder as rem_mod
    monkeypatch.setattr(rem_mod, "send_web_push_to_user", lambda *a, **k: push_calls.append(a))

    tg_bot = MagicMock()
    tg_bot.send_message = AsyncMock(return_value=True)
    rem = ReminderEngine(tg_bot)
    sent = asyncio.run(
        rem._send_reminder(1, {"course_id": 101, "content_name": "HW 1", "content_url": "", "due_str": "2026-12-01"}, "24h")
    )
    assert sent is True
    assert push_calls == [], "ReminderEngine must respect user enable_web_push=0"


# ── 3. Scraper Fixes ─────────────────────────────────────────────────────────


def test_scraper_preflight_redirect_ssrf_blocked():
    client = LMSHttpClient(min_interval=0.0, jitter=(0.0, 0.0))
    fake_resp = MagicMock()
    fake_resp.url = "https://mulms.mutah.edu.jo/course/view.php?id=1"
    fake_resp.headers = {"location": "https://evil.example.com/steal"}
    fake_req = MagicMock()
    fake_req.url = fake_resp.url

    with pytest.raises(ValueError):
        list(client.session.resolve_redirects(fake_resp, fake_req))
    fake_resp.close.assert_called()


def test_scraper_parsers_assignment_no_files_and_grades_non_mutating():
    html_assign = """
    <table class="generaltable">
      <tr><th>File submissions</th><td>No files</td></tr>
      <tr><th>Online text</th><td>لا توجد ملفات</td></tr>
    </table>
    """
    st = parse_assignment_status_soup(BeautifulSoup(html_assign, "html.parser"))
    assert st["is_submitted"] is False

    html_grade = """
    <table class="user-grade">
      <thead><tr><th>Grade item</th><th>Grade</th><th>Range</th></tr></thead>
      <tbody>
        <tr>
          <th class="column-itemname"><a href="https://mulms.mutah.edu.jo/mod/assign/view.php?id=9">HW 1</a></th>
          <td class="column-grade">18.5<div class="action-menu">Actions</div></td>
          <td class="column-range">0–20</td>
        </tr>
      </tbody>
    </table>
    """
    soup = BeautifulSoup(html_grade, "html.parser")
    g1 = parse_grades_soup(soup, 101)
    assert g1[0]["grade_val"] == "18.5"
    # Soup must NOT have been mutated via .decompose()
    assert soup.find(class_="action-menu") is not None


def test_dates_normalize_kanoon_thani_rollover_and_unix_locale_free(monkeypatch):
    from scraper import dates as s_dates
    monkeypatch.setattr(s_dates, "_now_amman", lambda: datetime(2026, 11, 20, 12, 0, tzinfo=s_dates.JORDAN_TZ))
    assert "2027" in normalize_due_date_year("15 كانون ثاني, 11:59 PM")
    unix_fmt = normalize_due_date_year("1795700000")
    assert "2026" in unix_fmt and ("AM" in unix_fmt or "PM" in unix_fmt)


# ── 4. Telegram Handlers Fixes ───────────────────────────────────────────────


def test_handlers_invalid_callback_course_id_and_cookie_msg_deleted(isolated_db, monkeypatch):
    q = MagicMock()
    q.data = "view_notanumber"
    q.message = MagicMock()
    q.answer = AsyncMock()
    upd = SimpleNamespace(effective_user=SimpleNamespace(id=1), effective_chat=SimpleNamespace(id=1), callback_query=q, message=None)
    ctx = SimpleNamespace(bot_data={}, user_data={})

    asyncio.run(h_callbacks.handle_callback(upd, ctx))
    assert q.answer.await_count == 1
    assert "غير صالح" in (q.answer.await_args.args[0] if q.answer.await_args.args else "")

    # Cookie message deleted in cookie_got_text
    del_mock = AsyncMock()
    msg = SimpleNamespace(text="MoodleSession=tok_secret_123456", delete=del_mock, reply_text=AsyncMock())
    upd_c = SimpleNamespace(effective_user=SimpleNamespace(id=1), message=msg, effective_message=msg)
    monkeypatch.setattr(h_auth, "_apply_and_verify_cookies", AsyncMock(return_value=-1))
    asyncio.run(h_auth.cookie_got_text(upd_c, ctx))
    assert del_mock.await_count == 1

    # handle_check_now handles engine is None gracefully
    sent_texts = []
    monkeypatch.setattr(h_courses, "_send", AsyncMock(side_effect=lambda obj, text, *a, **k: sent_texts.append(text)))
    db.save_user(1, "20240001", "pw")
    db.add_course(1, 10, "CS")
    asyncio.run(h_courses.handle_check_now(MagicMock(), 1, db.get_user(1), SimpleNamespace(bot_data={}), AsyncMock()))
    assert any("غير متاح" in t for t in sent_texts)


# ── 5. Frontend Fixes (Node) ─────────────────────────────────────────────────


@requires_node
def test_frontend_login_401_preserves_pwa_session_and_sw_v6():
    js = r"""
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');

const html = fs.readFileSync('webapp.html', 'utf8');
const scriptPaths = [...html.matchAll(/<script[^>]*\bsrc=["'](\/static\/js\/[^"']+)["'][^>]*>/gi)]
  .map(m => m[1].replace(/^\//, ''));
const code = scriptPaths.map(p => fs.readFileSync(p, 'utf8')).join('\n\n');

const storage = new Map([['mutahStudentNotebook', JSON.stringify({ notes: { keep: 'yes' } })]]);
let pairingShown = false;

const makeEl = (id = '') => ({
  id, style: {}, textContent: '', innerHTML: '', value: '', checked: false, disabled: false, title: '', dataset: {},
  classList: { add() {}, remove() {}, contains() { return false; } },
  setAttribute() {}, getAttribute() { return null; }, focus() {}, querySelector() { return null; }, closest() { return null; }
});
const elements = new Map();
const document = {
  cookie: 'mutah_csrf=tok1',
  readyState: 'complete',
  getElementById(id) { if (!elements.has(id)) elements.set(id, makeEl(id)); return elements.get(id); },
  createElement: makeEl,
  addEventListener() {},
};
const windowObj = {
  location: { origin: 'https://app.example', search: '', pathname: '/webapp', protocol: 'https:', reload() {} },
  navigator: { userAgent: 'NodeTest', onLine: true },
  matchMedia: () => ({ matches: false }),
  fetch: async (url) => {
    if (String(url).startsWith('/api/login')) {
      return {
        ok: false, status: 401, clone() { return this; },
        async json() { return { success: false, error: 'كلمة المرور غير صحيحة' }; }
      };
    }
    return { ok: true, status: 200, clone() { return this; }, async json() { return { success: true, not_registered: true }; } };
  },
  open() {}, addEventListener() {}, scrollTo() {},
};
const ctx = {
  window: windowObj, self: windowObj, document,
  localStorage: { getItem: k => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, String(v)), removeItem: k => storage.delete(k) },
  location: windowObj.location, navigator: windowObj.navigator,
  history: { replaceState() {} },
  fetch: (...a) => windowObj.fetch(...a),
  Headers, URL, URLSearchParams, Blob,
  console: { log() {}, warn() {}, error() {} },
  setTimeout: () => 1, clearTimeout() {}, setInterval: () => 1, clearInterval() {},
};
vm.createContext(ctx);
vm.runInContext(code, ctx);
ctx.showPairing = () => { pairingShown = true; };

(async () => {
  await ctx.apiFetch('/api/login', { method: 'POST', body: '{}' });
  assert.strictEqual(storage.has('mutahStudentNotebook'), true, '/api/login 401 without auth_required must NOT wipe localStorage');
  assert.strictEqual(pairingShown, false, '/api/login bad LMS creds must NOT show pairing screen');
  assert.strictEqual(typeof ctx.saveCourseCredits, 'function', 'saveCourseCredits helper must exist');

  const sw = fs.readFileSync('sw.js', 'utf8');
  assert(sw.includes("const VERSION = 'v6';"), 'sw.js must be bumped to v6');
  console.log('FRONTEND_AUDIT_OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
    res = subprocess.run([NODE_BIN, "-e", js], cwd=str(REPO_ROOT), capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert res.returncode == 0, f"Node test failed:\n{res.stdout}\n{res.stderr}"
    assert "FRONTEND_AUDIT_OK" in res.stdout
