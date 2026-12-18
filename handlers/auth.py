"""Authentication, session lifecycle, pairing, and fallback text handlers."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes, ConversationHandler

import database as db
from config import LMS_BASE_URL
from handlers.common import (
    STATE_COOKIE,
    STATE_LOGIN_PASS,
    STATE_LOGIN_USER,
    _back_kb,
    _ensure_user_menu_button,
    _is_owner,
    _on_telegram_forbidden,
    _reject_unauthorized,
    _run_blocking,
    _send,
    _track_background_task,
    get_engine,
    get_webapp_url,
    resolve_hook,
)
from handlers.views import _show_main
from lms_scraper import LMSScraper
from telegram_utils import escape_html, html_link, safe_edit_message_text_html
from webapp_server import create_pairing_code

logger = logging.getLogger("bot.handlers.auth")

_DEFAULT_SEND = _send
_DEFAULT_SHOW_MAIN = _show_main
_DEFAULT_LMS_SCRAPER = LMSScraper
_DEFAULT_ENSURE_MENU = _ensure_user_menu_button
_DEFAULT_GET_WEBAPP_URL = get_webapp_url


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        return await _reject_unauthorized(update)
    ctx.user_data.clear()
    show_main_fn = resolve_hook("_show_main", _show_main, _DEFAULT_SHOW_MAIN)
    await show_main_fn(update.message, update.effective_user.id)
    return ConversationHandler.END


async def login_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        return await _reject_unauthorized(update)
    q = update.callback_query
    await q.answer()
    ctx.user_data["login_msg_id"] = q.message.message_id

    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)
    await send_fn(
        q.message,
        "🔑 <b>تسجيل الدخول</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "أرسل <b>رقم الطالب</b> (Student ID):",
        [[InlineKeyboardButton("❌ إلغاء العملية", callback_data="cancel_conv")]],
        edit=True,
    )
    return STATE_LOGIN_USER


async def login_got_user(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    raw_user = update.message.text.strip()
    ctx.user_data["lms_user"] = raw_user.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    try:
        await update.message.delete()
    except Exception as exc:
        logger.debug("Could not delete username message: %s", exc)

    tg_bot = update.get_bot()
    try:
        await safe_edit_message_text_html(
            tg_bot,
            chat_id=update.effective_chat.id,
            message_id=ctx.user_data.get("login_msg_id"),
            text=(
                "🔑 <b>تسجيل الدخول</b>\n"
                "━━━━━━━━━━━━━━━━━━━━━━\n\n"
                f"✅ رقم الطالب: <code>{escape_html(ctx.user_data['lms_user'])}</code>\n\n"
                "الآن أرسل <b>كلمة المرور</b>:"
            ),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("❌ إلغاء العملية", callback_data="cancel_conv")
            ]]),
            on_forbidden=_on_telegram_forbidden,
        )
    except Exception as exc:
        logger.debug("Could not edit login prompt after username: %s", exc)
    return STATE_LOGIN_PASS


async def login_got_pass(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    msg = update.message
    password: str = ""
    msg_deleted = False

    async def _delete_password_message() -> None:
        nonlocal msg_deleted
        if msg_deleted or msg is None:
            return
        msg_deleted = True
        try:
            await msg.delete()
        except Exception as del_err:
            logger.warning(
                "Failed to delete password message for user %s: %s",
                getattr(update.effective_user, "id", None),
                del_err,
            )
            try:
                await msg.reply_text(
                    "⚠️ تعذّر حذف رسالة كلمة المرور تلقائياً. "
                    "يُرجى حذف رسالتك يدوياً فوراً حفاظاً على أمان حسابك."
                )
            except Exception as warn_err:
                logger.error("Failed to send manual password-deletion warning: %s", warn_err)

    try:
        # C10: Read password verbatim (never strip/translate/modify) and delete the message FIRST.
        if msg is not None and msg.text is not None:
            password = msg.text
        await _delete_password_message()

        username = ctx.user_data.get("lms_user", "")
        tid = update.effective_user.id

        if not username:
            tg_bot = update.get_bot()
            try:
                await safe_edit_message_text_html(
                    tg_bot,
                    chat_id=update.effective_chat.id,
                    message_id=ctx.user_data.get("login_msg_id"),
                    text=(
                        "⚠️ <b>انتهت الجلسة المؤقتة!</b>\n\n"
                        "يرجى إعادة المحاولة من جديد بالضغط على الزر أدناه وإدخال رقم الطالب ثم كلمة المرور."
                    ),
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("🔄 البدء من جديد", callback_data="login_start"),
                        InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu"),
                    ]]),
                    on_forbidden=_on_telegram_forbidden,
                )
            except Exception as exc:
                logger.debug("Could not edit expired-session login message: %s", exc)
            return ConversationHandler.END

        tg_bot = update.get_bot()
        try:
            await safe_edit_message_text_html(
                tg_bot,
                chat_id=update.effective_chat.id,
                message_id=ctx.user_data.get("login_msg_id"),
                text="⏳ <b>جارٍ تسجيل الدخول إلى LMS...</b>",
                on_forbidden=_on_telegram_forbidden,
            )
        except Exception as exc:
            logger.debug("Could not edit in-progress login message: %s", exc)

        # Fresh LMSScraper is intentionally used ONLY here to verify new credentials before saving.
        scraper_cls = resolve_hook("LMSScraper", LMSScraper, _DEFAULT_LMS_SCRAPER)
        scraper = scraper_cls(username, password)
        ok = await _run_blocking(scraper.login)

        if ok:
            await _run_blocking(db.save_user, tid, username, password, scraper.user_id, scraper.full_name)
            if hasattr(scraper, "export_session_state") and hasattr(db, "save_lms_session"):
                try:
                    state = scraper.export_session_state()
                    if isinstance(state, dict) and state.get("cookies"):
                        await _run_blocking(db.save_lms_session, tid, state)
                except Exception as sess_err:
                    logger.debug("Could not persist LMS session on login for %s: %s", tid, sess_err)
            ensure_fn = resolve_hook("_ensure_user_menu_button", _ensure_user_menu_button, _DEFAULT_ENSURE_MENU)
            _track_background_task(asyncio.create_task(ensure_fn(tg_bot, tid)))
            engine = get_engine(ctx)
            if engine:
                await engine.resume_user(tid, scraper)
            else:
                await _run_blocking(scraper.close)
            full = escape_html(scraper.full_name or username)
            monitored_courses = await _run_blocking(db.get_user_courses, tid, monitored_only=True)
            registered_courses = await _run_blocking(db.get_user_courses, tid)
            saved_user = await _run_blocking(db.get_user, tid) or {}
            if monitored_courses and saved_user.get("is_monitoring"):
                next_step = "موادك المراقبة محفوظة، وسيستأنف البوت متابعتها قريباً."
                actions = [
                    InlineKeyboardButton("📚 موادي المراقَبة", callback_data="my_courses"),
                    InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu"),
                ]
            elif registered_courses:
                next_step = "موادك المضافة محفوظة. يمكنك مراجعتها أو إضافة مواد جديدة من القائمة أدناه."
                actions = [
                    InlineKeyboardButton("📚 موادي المراقَبة", callback_data="my_courses"),
                    InlineKeyboardButton("➕ إضافة مادة", callback_data="add_course_start"),
                ]
            else:
                next_step = "اضغط على «➕ إضافة مادة للمراقبة» لإدخال رقم أو رابط المواد التي ترغب بمراقبتها:"
                actions = [
                    InlineKeyboardButton("➕ إضافة مادة للمراقبة", callback_data="add_course_start"),
                    InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu"),
                ]

            try:
                await safe_edit_message_text_html(
                    tg_bot,
                    chat_id=update.effective_chat.id,
                    message_id=ctx.user_data.get("login_msg_id"),
                    text=(
                        f"✅ <b>تم تسجيل الدخول بنجاح!</b>\n\n"
                        f"👤 الطالب: <b>{full}</b>\n"
                        f"🆔 الرقم الجامعي: <code>{escape_html(username)}</code>\n\n"
                        f"{next_step}"
                    ),
                    reply_markup=InlineKeyboardMarkup([actions]),
                    on_forbidden=_on_telegram_forbidden,
                )
            except Exception as exc:
                logger.debug("Could not edit login-success message: %s", exc)
        else:
            err_detail = scraper.error_message or "تحقق من رقم الطالب وكلمة المرور وحاول مجدداً."
            is_waf = bool(
                getattr(scraper, "waf_blocked", False)
                or "CAPTCHA" in (err_detail or "")
                or "جدار حماية" in (err_detail or "")
            )
            await _run_blocking(scraper.close)

            fail_buttons: list[list[InlineKeyboardButton]] = []
            if is_waf:
                fail_buttons.append([
                    InlineKeyboardButton("🍪 ربط الجلسة بالكوكيز (تجاوز WAF)", callback_data="cookie_start")
                ])
            fail_buttons.append([
                InlineKeyboardButton("🔄 إعادة المحاولة", callback_data="login_start"),
                InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu"),
            ])

            waf_hint = (
                "\n\n💡 <b>الحل الفوري:</b> اضغط على زر (🍪 ربط الجلسة بالكوكيز) بالأسفل لربط جلستك مباشرة عبر كوكيز المتصفح وتجاوز الـ CAPTCHA نهائياً دون الحاجة لتسجيل الدخول من السيرفر."
                if is_waf
                else ""
            )

            try:
                await safe_edit_message_text_html(
                    tg_bot,
                    chat_id=update.effective_chat.id,
                    message_id=ctx.user_data.get("login_msg_id"),
                    text=(
                        "❌ <b>فشل تسجيل الدخول!</b>\n\n"
                        f"📌 <b>السبب:</b> {escape_html(err_detail)}"
                        f"{waf_hint}\n\n"
                        "يرجى التأكد من البيانات والمحاولة مجدداً."
                    ),
                    reply_markup=InlineKeyboardMarkup(fail_buttons),
                    on_forbidden=_on_telegram_forbidden,
                )
            except Exception as exc:
                logger.debug("Could not edit login-failure message: %s", exc)

        ctx.user_data.clear()
        return ConversationHandler.END
    finally:
        await _delete_password_message()


async def cancel_conv(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    q = update.callback_query
    await q.answer("تم الإلغاء")
    ctx.user_data.clear()
    show_main_fn = resolve_hook("_show_main", _show_main, _DEFAULT_SHOW_MAIN)
    await show_main_fn(q.message, update.effective_user.id, edit=True)
    return ConversationHandler.END


async def handle_logout_prompt(msg_obj: Any, edit: bool = True) -> None:
    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)
    await send_fn(
        msg_obj,
        "⚠️ <b>تأكيد تسجيل الخروج</b>\n\n"
        "عند تسجيل الخروج سيتم حذف:\n"
        "• بيانات اعتماد حسابك من البوت\n"
        "• قائمة المواد المراقبة\n"
        "• سجل المحتويات المرصودة والتنبيهات\n\n"
        "هل أنت متأكد من رغبتك بالخروج؟",
        [
            [
                InlineKeyboardButton("⚠️ نعم، تسجيل الخروج", callback_data="confirm_logout"),
                InlineKeyboardButton("❌ إلغاء", callback_data="main_menu"),
            ]
        ],
        edit=edit,
    )


async def handle_confirm_logout(msg_obj: Any, tid: int, ctx: ContextTypes.DEFAULT_TYPE, edit: bool = True) -> None:
    engine = get_engine(ctx)
    if engine:
        if hasattr(engine, "invalidate_user_session_async"):
            await engine.invalidate_user_session_async(tid)
        else:
            await engine.stop_user(tid)
    await _run_blocking(db.delete_user, tid)
    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)
    await send_fn(
        msg_obj,
        "✅ <b>تم تسجيل الخروج بنجاح.</b>\n\nاضغط الزر أدناه للبدء من جديد:",
        [[InlineKeyboardButton("🔑 تسجيل الدخول إلى LMS", callback_data="login_start")]],
        edit=edit,
    )


async def cmd_logout(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        return await _reject_unauthorized(update)
    ctx.user_data.clear()
    tid = update.effective_user.id
    user = await _run_blocking(db.get_user, tid)
    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)
    if not user:
        await send_fn(
            update.message,
            "ℹ️ <b>أنت غير مسجل الدخول حالياً.</b>\n\nاضغط على الزر أدناه لتسجيل الدخول:",
            [[InlineKeyboardButton("🔑 تسجيل الدخول إلى LMS", callback_data="login_start")]],
        )
        return ConversationHandler.END
    await send_fn(
        update.message,
        "⚠️ <b>تأكيد تسجيل الخروج من الجلسة</b>\n\n"
        "عند تسجيل الخروج سيتم إنهاء جلستك في LMS وحذف بيانات الحساب والمواد من البوت.\n"
        "هل أنت متأكد من رغبتك بتسجيل الخروج؟",
        [
            [
                InlineKeyboardButton("⚠️ نعم، تسجيل الخروج", callback_data="confirm_logout"),
                InlineKeyboardButton("❌ إلغاء", callback_data="main_menu"),
            ]
        ],
    )
    return ConversationHandler.END


async def _send_app_pairing(msg_obj: Any, tid: int, edit: bool = False) -> None:
    """Give the owner a one-time code (and link) to pair the phone app."""
    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)
    url = resolve_hook("get_webapp_url", get_webapp_url, _DEFAULT_GET_WEBAPP_URL)()
    if not url:
        await send_fn(
            msg_obj,
            "📲 <b>تطبيق الهاتف</b>\n\n"
            "رابط الخادم غير مضبوط. على Render يُضبط تلقائياً، أو أضف <code>WEBAPP_URL</code> في الإعدادات.",
            _back_kb("main_menu"),
            edit=edit,
        )
        return
    code = await _run_blocking(create_pairing_code, tid)
    link = f"{url}?code={code}"
    await send_fn(
        msg_obj,
        "📲 <b>ربط تطبيق الهاتف</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"رمز الربط (صالح ١٠ دقائق، يُستخدم مرة واحدة):\n<code>{escape_html(code)}</code>\n\n"
        "<b>الطريقة ١ — الأسرع:</b> افتح الرابط التالي في <b>Chrome</b> (أندرويد) أو <b>Safari</b> (آيفون) "
        "وسيتم الربط تلقائياً، ثم ثبّته من قائمة المتصفح ← «إضافة إلى الشاشة الرئيسية»:\n"
        f"{html_link(link, link)}\n\n"
        f"<b>الطريقة ٢:</b> افتح <code>{escape_html(url)}</code> وأدخل الرمز يدوياً.\n\n"
        "💡 إن فتح تيليجرام الرابط داخل متصفحه الداخلي فاختر «فتح في المتصفح».\n"
        "🔔 التنبيهات ستبقى تصلك هنا في تيليجرام كما هي.",
        _back_kb("main_menu"),
        edit=edit,
    )


async def cmd_app(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        return await _reject_unauthorized(update)
    await _send_app_pairing(update.message, update.effective_user.id)
    return ConversationHandler.END


cmd_pair = cmd_app


async def cmd_unlink(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    if not _is_owner(update):
        return await _reject_unauthorized(update)
    n = await _run_blocking(db.revoke_all_app_sessions, update.effective_user.id)
    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)
    await send_fn(
        update.message,
        f"🔌 تم فصل جميع أجهزة التطبيق ({n}). لإعادة الربط أرسل /app.",
        _back_kb("main_menu"),
    )
    return ConversationHandler.END


def parse_cookie_input(raw_input: str) -> dict[str, str]:
    """Parse pasted cookie string, header, or JSON into a dict of cookie name -> value."""
    text = (raw_input or "").strip()
    if not text:
        return {}

    # 1. Try JSON (e.g. from Cookie-Editor / EditThisCookie extensions)
    if (text.startswith("[") and text.endswith("]")) or (text.startswith("{") and text.endswith("}")):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                res: dict[str, str] = {}
                for item in parsed:
                    if isinstance(item, dict) and "name" in item and "value" in item:
                        k = str(item["name"]).strip()
                        v = str(item["value"]).strip()
                        if k and v:
                            res[k] = v
                if any(k.lower() == "moodlesession" for k in res):
                    return res
            elif isinstance(parsed, dict):
                res = {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(k).strip() and str(v).strip()}
                if any(k.lower() == "moodlesession" for k in res):
                    return res
        except Exception:
            pass

    # 2. Strip 'Cookie:' header prefix if user copied raw HTTP header
    if text.lower().startswith("cookie:"):
        text = text[7:].strip()

    # 3. Look for key=value or key: value pairs (standard HTTP cookie format separated by semicolons/newlines)
    pairs = re.findall(r"([A-Za-z0-9_.-]+)\s*[:=]\s*([^;,\r\n\t]+)", text)
    if pairs:
        cookie_dict: dict[str, str] = {}
        for k, v in pairs:
            clean_k = k.strip()
            clean_v = v.strip().strip('"').strip("'")
            if clean_k and clean_v:
                cookie_dict[clean_k] = clean_v
        if any(k.lower() == "moodlesession" for k in cookie_dict):
            return cookie_dict

    # 4. Tab/multi-space separated DevTools table rows (e.g. "MoodleSession\tvalue\tmulms.mutah.edu.jo\t/")
    table_dict: dict[str, str] = {}
    for line in text.splitlines():
        parts = [p.strip() for p in re.split(r"[\t]+|\s{2,}", line.strip()) if p.strip()]
        if len(parts) >= 2 and re.match(r"^[A-Za-z0-9_.-]+$", parts[0]):
            val = parts[1].strip('"').strip("'")
            if val and not val.startswith(".") and " " not in val:
                table_dict[parts[0]] = val
    if any(k.lower() == "moodlesession" for k in table_dict):
        return table_dict

    # 5. Two-line copy ("MoodleSession\n<value>")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) == 2 and lines[0].lower() == "moodlesession":
        val = lines[1].strip('"').strip("'")
        if len(val) >= 8 and re.match(r"^[A-Za-z0-9_.~%-]+$", val):
            return {"MoodleSession": val}

    # 6. Bare token check (user pasted only the value of MoodleSession)
    bare = text.strip().strip('"').strip("'")
    if len(bare) >= 8 and "\n" not in bare and "\t" not in bare and re.match(r"^[A-Za-z0-9_.~%-]+$", bare):
        return {"MoodleSession": bare}

    return {}


def _cookie_cancel_buttons() -> list[list[InlineKeyboardButton]]:
    return [
        [
            InlineKeyboardButton("❌ إلغاء", callback_data="cancel_conv"),
            InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu"),
        ]
    ]


def _cookie_success_buttons() -> list[list[InlineKeyboardButton]]:
    return [
        [
            InlineKeyboardButton("📚 موادي المراقَبة", callback_data="my_courses"),
            InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu"),
        ]
    ]


def _cookie_fail_buttons() -> list[list[InlineKeyboardButton]]:
    return [
        [
            InlineKeyboardButton("🔄 إعادة المحاولة", callback_data="cookie_start"),
            InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu"),
        ]
    ]


async def _apply_and_verify_cookies(
    update: Update,
    ctx: ContextTypes.DEFAULT_TYPE,
    raw_cookie_input: str,
    target_msg: Any = None,
) -> int:
    tid = update.effective_user.id
    user = await _run_blocking(db.get_user, tid)
    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)

    cookies = parse_cookie_input(raw_cookie_input)
    ms_key = next((k for k in cookies if k.lower() == "moodlesession"), None)
    if ms_key and ms_key != "MoodleSession":
        cookies["MoodleSession"] = cookies.pop(ms_key)

    cancel_btns = _cookie_cancel_buttons()
    cancel_markup = InlineKeyboardMarkup(cancel_btns)

    reply_target = update.message or update.effective_message

    if not cookies or "MoodleSession" not in cookies:
        err_text = (
            "❌ <b>صيغة الكوكيز غير صحيحة أو غير مكتملة!</b>\n\n"
            "لم يتم العثور على رمز <code>MoodleSession</code> صالح.\n"
            "تأكد من نسخ قيمة الكوكيز من المتصفح، أو إرسال سطر الكوكيز كاملاً.\n\n"
            "📌 <b>مثال:</b> <code>MoodleSession=abc123xyz...</code> أو إرسال الرمز مباشرة."
        )
        if target_msg and hasattr(target_msg, "edit_text"):
            try:
                await target_msg.edit_text(err_text, reply_markup=cancel_markup, parse_mode="HTML")
            except Exception:
                await send_fn(reply_target, err_text, cancel_btns)
        else:
            await send_fn(reply_target, err_text, cancel_btns)
        return STATE_COOKIE

    wait_text = "⏳ <b>جارٍ التحقق من صلاحية الجلسة ومطابقتها مع موقع الجامعة...</b>"
    if target_msg and hasattr(target_msg, "edit_text"):
        try:
            wait_msg = target_msg
            await wait_msg.edit_text(wait_text, parse_mode="HTML")
        except Exception:
            wait_msg = await reply_target.reply_text(wait_text, parse_mode="HTML")
    else:
        wait_msg = await reply_target.reply_text(wait_text, parse_mode="HTML")

    username = user.get("lms_username", "") if user else ""
    password = user.get("lms_password", "") if user else ""
    scraper_cls = resolve_hook("LMSScraper", LMSScraper, _DEFAULT_LMS_SCRAPER)
    scraper = scraper_cls(username, password)

    lms_host = urlsplit(LMS_BASE_URL).hostname or "mulms.mutah.edu.jo"
    for c_name, c_val in cookies.items():
        scraper.session.cookies.set(c_name, c_val, domain=lms_host, path="/")

    ok = await _run_blocking(scraper.keep_session_alive)
    if not ok:
        fail_btns = _cookie_fail_buttons()
        fail_markup = InlineKeyboardMarkup(fail_btns)
        waf_blocked = bool(getattr(scraper, "waf_blocked", False))
        session_expired = getattr(scraper, "session_expired", None)
        err_msg = getattr(scraper, "error_message", None) or ""
        if waf_blocked:
            fail_text = (
                "🛡️ <b>حجب جدار الحماية (WAF / CAPTCHA) التحقق من الكوكيز!</b>\n\n"
                "جدار حماية موقع الجامعة طلب تحققاً أمنياً من السيرفر أثناء التحقق من الجلسة.\n\n"
                "📌 <b>الحل:</b>\n"
                "1️⃣ انسخ <b>جميع كوكيز الموقع</b> (بصيغة JSON من Cookie-Editor أو سطر <code>Cookie:</code> الكامل بما يشمل كوكيز <code>BNES_</code> و <code>BNIS_</code>) وليس <code>MoodleSession</code> فقط.\n"
                "2️⃣ إن استمر الحجب، انتظر بضع دقائق حتى ينتهي التهدئة (Cooldown) ثم أعد المحاولة."
            )
        elif session_expired is False:
            detail = f"\n<i>التفاصيل: {escape_html(err_msg)}</i>" if err_msg else ""
            fail_text = (
                "⚠️ <b>تعذّر الاتصال بموقع الجامعة للتحقق من الكوكيز!</b>\n\n"
                f"حدث خطأ مؤقت في الاتصال بالخادم وليس بالضرورة انتهاء الجلسة.{detail}\n\n"
                "📌 <b>الحل:</b> أعد المحاولة بعد لحظات."
            )
        else:
            fail_text = (
                "❌ <b>فشل التحقق من الكوكيز!</b>\n\n"
                "يبدو أن الجلسة منتهية الصلاحية أو أن المتصفح سجّل الخروج.\n\n"
                "📌 <b>الحل:</b> افتح موقع الجامعة في متصفحك وتأكد من الدخول لحسابك، ثم انسخ كود <code>MoodleSession</code> الجديد (أو سطر الكوكيز كاملاً) وأعد المحاولة."
            )
        try:
            await wait_msg.edit_text(fail_text, reply_markup=fail_markup, parse_mode="HTML")
        except Exception:
            await send_fn(reply_target, fail_text, fail_btns)
        await _run_blocking(scraper.close)
        return ConversationHandler.END

    if user:
        await _run_blocking(db.set_monitoring, tid, True)
    else:
        u_name = scraper.username or (f"student_{scraper.user_id}" if scraper.user_id else "student")
        scraper.username = u_name
        await _run_blocking(db.save_user, tid, u_name, "", scraper.user_id, scraper.full_name)
        await _run_blocking(db.set_monitoring, tid, True)
        try:
            ensure_fn = resolve_hook("_ensure_user_menu_button", _ensure_user_menu_button, _DEFAULT_ENSURE_MENU)
            _track_background_task(asyncio.create_task(ensure_fn(update.get_bot(), tid)))
        except Exception as exc:
            logger.debug("Could not schedule menu button update after cookie login for %s: %s", tid, exc)

    state = scraper.export_session_state()
    await _run_blocking(db.save_lms_session, tid, state)

    engine = get_engine(ctx)
    if engine:
        engine.reset_user_backoff(tid)
        await engine.resume_user(tid, scraper)
    else:
        await _run_blocking(scraper.close)

    full_name = escape_html(scraper.full_name or (user.get("full_name") if user else "") or "الطالب")
    success_btns = _cookie_success_buttons()
    success_markup = InlineKeyboardMarkup(success_btns)
    success_text = (
        f"✅ <b>تم استيراد الجلسة وتجاوز جدار الحماية بنجاح!</b>\n\n"
        f"👤 مرحباً بك: <b>{full_name}</b>\n"
        "🟢 أصبحت المراقبة نشطة الآن على السيرفر 24/7.\n"
        "🔄 تم تفعيل التجديد التلقائي (Keepalive) كل دقيقة لإبقاء الجلسة دافئة ومتصلة دائماً دون توقف."
    )
    try:
        await wait_msg.edit_text(success_text, reply_markup=success_markup, parse_mode="HTML")
    except Exception:
        await send_fn(reply_target, success_text, success_btns)
    return ConversationHandler.END


async def cookie_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Prompt owner to paste their MoodleSession cookie to bypass login WAF challenges."""
    if not _is_owner(update):
        return await _reject_unauthorized(update)
    q = update.callback_query
    if q:
        await q.answer()
    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)
    msg_target = q.message if q else (update.message or update.effective_message)

    guide_text = (
        "🍪 <b>ربط جلسة LMS بالكوكيز (تجاوز جدار الحماية WAF)</b>\n"
        "━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "لتجاوز تحقق الـ CAPTCHA وتفعيل المراقبة الدائمة بدون توقف:\n\n"
        "1️⃣ افتح متصفحك وسجّل دخولك في موقع الجامعة:\n"
        f"{LMS_BASE_URL}\n\n"
        "2️⃣ انسخ قيمة كوكيز <code>MoodleSession</code>:\n"
        "• <b>الكمبيوتر:</b> اضغط F12 ⬅️ Application / Storage ⬅️ Cookies ⬅️ موقع الجامعة ⬅️ انسخ قيمة MoodleSession.\n"
        "• <b>أو عبر إضافة للمتصفح:</b> مثل Cookie-Editor أو EditThisCookie (انسخ الرمز أو صدّر JSON).\n\n"
        "3️⃣ <b>أرسل القيمة هنا مباشرة في المحادثة</b> كرسالة عادية.\n\n"
        "💡 <i>سيتولى البوت بعد ذلك تجديد الجلسة تلقائياً كل دقيقة لمنع انتهائها نهائياً!</i>"
    )
    cancel_btns = _cookie_cancel_buttons()
    cancel_markup = InlineKeyboardMarkup(cancel_btns)

    if q:
        try:
            await q.edit_message_text(guide_text, reply_markup=cancel_markup, parse_mode="HTML")
        except Exception:
            await send_fn(msg_target, guide_text, cancel_btns)
    else:
        await send_fn(msg_target, guide_text, cancel_btns)
    return STATE_COOKIE


async def _delete_sensitive_message(msg: Any) -> bool:
    """Best-effort deletion of user messages containing sensitive tokens/cookies."""
    delete_fn = getattr(msg, "delete", None)
    if not callable(delete_fn):
        return False
    try:
        res = delete_fn()
        if asyncio.iscoroutine(res):
            await res
        return True
    except Exception as exc:
        logger.debug("Could not delete sensitive cookie message: %s", exc)
        return False


async def cookie_got_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Handle text input containing MoodleSession cookie token or full header."""
    if not _is_owner(update):
        return await _reject_unauthorized(update)
    msg = update.message
    raw_text = (msg.text or "").strip() if msg else ""
    deleted = False
    try:
        deleted = await _delete_sensitive_message(msg)
        return await _apply_and_verify_cookies(update, ctx, raw_text)
    finally:
        if not deleted:
            await _delete_sensitive_message(msg)


async def cmd_cookie(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> int:
    """Allow owner to directly import or refresh active MoodleSession cookie (bypasses login WAF)."""
    if not _is_owner(update):
        return await _reject_unauthorized(update)
    args = ctx.args or []
    if args:
        msg = update.message
        raw_text = " ".join(args).strip()
        deleted = False
        try:
            deleted = await _delete_sensitive_message(msg)
            return await _apply_and_verify_cookies(update, ctx, raw_text)
        finally:
            if not deleted:
                await _delete_sensitive_message(msg)
    return await cookie_start(update, ctx)


async def handle_check_session(
    msg_obj: Any,
    tid: int,
    ctx: Any = None,
    edit: bool = True,
) -> None:
    """Verify live LMS session status, inspect keepalive health, and report back to user."""
    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)
    user = await _run_blocking(db.get_user, tid)
    session_data = await _run_blocking(db.load_lms_session, tid)

    if not user and not session_data:
        text = (
            "⚠️ <b>لا توجد جلسة مسجلة حالياً!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n\n"
            "لم يتم تسجيل الدخول أو ربط الجلسة في البوت بعد.\n\n"
            "يرجى تسجيل الدخول أو ربط الكوكيز لتفعيل المراقبة التلقائية."
        )
        buttons = [
            [InlineKeyboardButton("🔑 تسجيل الدخول إلى LMS", callback_data="login_start")],
            [InlineKeyboardButton("🍪 ربط الجلسة بالكوكيز (تجاوز WAF)", callback_data="cookie_start")],
            [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu")],
        ]
        await send_fn(msg_obj, text, buttons, edit=edit)
        return

    engine = get_engine(ctx)
    scraper = None
    is_alive = False
    waf_blocked = False
    transient_error = ""
    full_name = (user.get("full_name") if user else "") or ""
    std_id = (user.get("lms_username") if user else "") or ""

    if engine and hasattr(engine, "get_user_scraper"):
        scraper = engine.get_user_scraper(tid)

    if scraper is not None and getattr(scraper, "logged_in", False):
        try:
            is_alive = await _run_blocking(scraper.keep_session_alive)
            if is_alive:
                full_name = scraper.full_name or full_name
                std_id = scraper.username or std_id or scraper.user_id or ""
            else:
                waf_blocked = bool(getattr(scraper, "waf_blocked", False))
                if not waf_blocked and getattr(scraper, "session_expired", None) is False:
                    transient_error = getattr(scraper, "error_message", None) or ""
        except Exception as exc:
            is_alive = False
            transient_error = str(exc)

    # Do NOT fire a second request if WAF already challenged the active scraper
    if not is_alive and not waf_blocked:
        username = user.get("lms_username", "") if user else ""
        password = user.get("lms_password", "") if user else ""
        scraper_cls = resolve_hook("LMSScraper", LMSScraper, _DEFAULT_LMS_SCRAPER)
        test_scraper = scraper_cls(username, password)
        try:
            restored = False
            if session_data and isinstance(session_data, dict):
                restored = bool(test_scraper.restore_session_state(session_data))
            if restored:
                is_alive = await _run_blocking(test_scraper.keep_session_alive)
                if is_alive:
                    full_name = test_scraper.full_name or full_name
                    std_id = test_scraper.username or std_id or test_scraper.user_id or ""
                    state = test_scraper.export_session_state()
                    await _run_blocking(db.save_lms_session, tid, state)
                    if engine and hasattr(engine, "resume_user"):
                        await engine.resume_user(tid, test_scraper)
                    else:
                        await _run_blocking(test_scraper.close)
                else:
                    waf_blocked = bool(getattr(test_scraper, "waf_blocked", False))
                    if not waf_blocked and getattr(test_scraper, "session_expired", None) is False:
                        transient_error = getattr(test_scraper, "error_message", None) or transient_error
                    await _run_blocking(test_scraper.close)
            else:
                await _run_blocking(test_scraper.close)
        except Exception as exc:
            is_alive = False
            transient_error = str(exc)
            await _run_blocking(test_scraper.close)

    amman_tz = ZoneInfo("Asia/Amman")
    now_str = datetime.now(amman_tz).strftime("%I:%M %p - %Y/%m/%d")

    if is_alive:
        student_display = escape_html(full_name or "طالب مسجل")
        std_display = escape_html(std_id or "غير محدد")
        text = (
            "✅ <b>تقرير فحص الجلسة: نشطة وتعمل 100%</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>اسم الطالب:</b> {student_display}\n"
            f"🆔 <b>الرقم الجامعي / المعرّف:</b> <code>{std_display}</code>\n"
            "🟢 <b>حالة الاتصال:</b> متصل بموقع الجامعة بنجاح\n"
            "🛡️ <b>جدار الحماية (WAF):</b> تم تجاوزه وتثبيت الجلسة\n"
            "🔄 <b>التنشيط الدوري:</b> يعمل تلقائياً كل دقيقة (Keepalive)\n"
            f"⏰ <b>تاريخ ووقت الفحص:</b> <code>{now_str}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "💡 نظام المراقبة يتابع واجباتك وكويزاتك وإعلاناتك على مدار الساعة دون أي انقطاع."
        )
        buttons = [
            [InlineKeyboardButton("🔄 إعادة فحص الجلسة", callback_data="check_session")],
            [InlineKeyboardButton("⚡ فحص المواد فوري", callback_data="check_now"),
             InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu")],
        ]
    elif waf_blocked:
        text = (
            "🛡️ <b>تقرير فحص الجلسة: حجب مؤقت من جدار الحماية (WAF)</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "🟡 <b>حالة الاتصال:</b> متوقف مؤقتاً بسبب تحقق أمني (CAPTCHA)\n"
            "📌 <b>السبب:</b> جدار حماية موقع الجامعة طلب تحققاً أمنياً من السيرفر.\n"
            f"⏰ <b>وقت الفحص:</b> <code>{now_str}</code>\n\n"
            "👉 <b>الحل الفوري:</b> انسخ سطر الكوكيز كاملاً (بما يشمل كوكيز <code>BNES_</code> و <code>BNIS_</code>) وأرسله عبر زر الكوكيز أدناه، أو انتظر انتهاء التهدئة التلقائية."
        )
        buttons = [
            [InlineKeyboardButton("🍪 تجديد الجلسة بالكوكيز (تجاوز WAF)", callback_data="cookie_start")],
            [InlineKeyboardButton("🔄 إعادة فحص الجلسة", callback_data="check_session")],
            [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu")],
        ]
    elif transient_error:
        text = (
            "⚠️ <b>تقرير فحص الجلسة: تعذّر الاتصال مؤقتاً بموقع الجامعة</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            f"📌 <b>التفاصيل:</b> {escape_html(transient_error)}\n"
            f"⏰ <b>وقت الفحص:</b> <code>{now_str}</code>\n\n"
            "💡 قد تكون جلستك لا تزال فعالة، أعد الفحص بعد لحظات."
        )
        buttons = [
            [InlineKeyboardButton("🔄 إعادة فحص الجلسة", callback_data="check_session")],
            [InlineKeyboardButton("🍪 تجديد الجلسة بالكوكيز (تجاوز WAF)", callback_data="cookie_start")],
            [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu")],
        ]
    else:
        text = (
            "⚠️ <b>تقرير فحص الجلسة: الجلسة منتهية أو ملغاة!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━\n"
            "❌ <b>حالة الاتصال:</b> غير متصل (Session Expired)\n"
            "📌 <b>السبب:</b> قام خادم الجامعة بإنهاء الجلسة أو لم يتم تجديدها بنجاح.\n"
            f"⏰ <b>وقت الفحص:</b> <code>{now_str}</code>\n\n"
            "⏸️ <i>توقفت المراقبة التلقائية مؤقتاً لحين تجديد الجلسة لضمان استلام التنبيهات.</i>\n\n"
            "👉 <b>الحل الفوري:</b> اضغط على زر الكوكيز لتجديد الجلسة وتخطي الـ CAPTCHA فوراً."
        )
        buttons = [
            [InlineKeyboardButton("🍪 تجديد الجلسة بالكوكيز (تجاوز WAF)", callback_data="cookie_start")],
            [InlineKeyboardButton("🔑 تسجيل الدخول مجدداً", callback_data="login_start")],
            [InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu")],
        ]

    await send_fn(msg_obj, text, buttons, edit=edit)


async def handle_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_owner(update):
        await _reject_unauthorized(update)
        return
    send_fn = resolve_hook("_send", _send, _DEFAULT_SEND)
    await send_fn(
        update.message,
        "💡 <b>استخدم الأزرار للتنقل!</b>\n\nاضغط /start لفتح القائمة الرئيسية.",
        [[InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="main_menu")]],
    )
