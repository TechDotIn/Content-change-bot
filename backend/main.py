import os
import sys
import re
import asyncio
from typing import Optional, List, Dict, Any, Set
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Depends, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel

import hmac
import hashlib
import base64
import requests

from config import (
    API_ID,
    API_HASH,
    SESSION_NAME,
    PORT,
    IS_SUPABASE_CONFIGURED,
    RAZORPAY_KEY_ID,
    RAZORPAY_KEY_SECRET,
    SUPABASE_EDGE_FUNCTION_URL,
    NOTIFICATION_BOT_TOKEN,
    NOTIFICATION_BOT_USERNAME,
    APP_URL,
    load_settings,
    save_settings
)
from supabase_client import (
    get_current_user,
    sign_up_user,
    sign_in_user,
    get_user_settings_from_db,
    save_user_settings_to_db,
    get_user_profile_from_db,
    get_user_sync_logs_from_db,
    get_user_subscription_from_db,
    update_user_subscription_in_db,
    check_and_expire_all_subscriptions,
    send_bot_notification,
    get_telegram_user_id_for_sub_user
)
from telegram_manager import (
    telegram_manager,
    get_user_messages,
    get_user_stats,
    update_settings_cache
)
from telethon.errors import AuthKeyDuplicatedError, AuthKeyUnregisteredError, UserDeactivatedError, UnauthorizedError

# Fix Windows terminal UTF-8 encoding
if sys.platform.startswith("win"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except AttributeError:
        pass


# Tracked background tasks to ensure clean shutdown without 'Task destroyed but pending' warnings
app_background_tasks: Set[asyncio.Task] = set()


def create_tracked_task(coro):
    task = asyncio.create_task(coro)
    app_background_tasks.add(task)
    task.add_done_callback(app_background_tasks.discard)
    return task


# --- Request Schemas ---
class UserAuthRequest(BaseModel):
    email: str
    password: str


class SendMessageRequest(BaseModel):
    chat_id: str | int
    text: str


class UpdateSettingsRequest(BaseModel):
    webhook_url: Optional[str] = None
    source_channel_id: Optional[str] = None
    destination_channel_id: Optional[str] = None
    auto_post_telegram: Optional[bool] = None
    auto_post_n8n: Optional[bool] = None
    text_prefix: Optional[str] = None
    text_suffix: Optional[str] = None
    find_text: Optional[str] = None
    replace_text: Optional[str] = None
    replacement_rules: Optional[List[Dict[str, Any]]] = None
    override_all_links: Optional[bool] = None
    custom_link_url: Optional[str] = None
    remove_all_links: Optional[bool] = None
    override_media_image: Optional[bool] = None
    custom_image_url: Optional[str] = None
    strip_media_images: Optional[bool] = None
    keyword_filter: Optional[str] = None
    filter_mode: Optional[str] = None
    bold_text: Optional[bool] = None
    routing_pipelines: Optional[List[Dict[str, Any]]] = None
    enabled: Optional[bool] = None


class SendCodeRequest(BaseModel):
    phone_number: str


class VerifyCodeRequest(BaseModel):
    phone_number: str
    code: str
    password: Optional[str] = None


class CreateOrderRequest(BaseModel):
    plan_id: str


class VerifyPaymentRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    plan_id: str


class VerifyPaymentLinkRequest(BaseModel):
    payment_link_id: str
    plan_id: Optional[str] = None


class TestTransformRequest(BaseModel):
    sample_text: str
    text_prefix: Optional[str] = ""
    text_suffix: Optional[str] = ""
    find_text: Optional[str] = ""
    replace_text: Optional[str] = ""
    replacement_rules: Optional[List[Dict[str, Any]]] = []
    override_all_links: Optional[bool] = False
    custom_link_url: Optional[str] = ""
    remove_all_links: Optional[bool] = False
    keyword_filter: Optional[str] = ""
    filter_mode: Optional[str] = "all"
    enable_translation: Optional[bool] = False
    target_language: Optional[str] = "English"
    source_language: Optional[str] = "Auto-Detect"
    bold_text: Optional[bool] = False


class CreateRazorpayOrderRequest(BaseModel):
    plan_id: str  # "plan_599", "plan_799", or "plan_1499"


class VerifyRazorpayPaymentRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    plan_id: str
    user_id: Optional[str] = None


def case_insensitive_replace(source_text: str, find_pattern: str, replacement_text: str) -> str:
    if not find_pattern:
        return source_text
    escaped_find = re.escape(find_pattern)
    return re.sub(escaped_find, lambda m: replacement_text, source_text, flags=re.IGNORECASE)


# --- Text Transformation & Filtering Engine ---
async def apply_text_transformation(text: str, settings: dict) -> tuple[str, bool, str]:
    if not text:
        text = ""

    filter_mode = settings.get("filter_mode", "all")
    keyword_filter = settings.get("keyword_filter", "").strip()

    # Keyword Filter logic
    if filter_mode == "allow_only" and keyword_filter:
        keywords = [k.strip().lower() for k in keyword_filter.split(",") if k.strip()]
        if not any(k in text.lower() for k in keywords):
            return text, False, f"Message does not contain allowed keywords ({keyword_filter})"

    elif filter_mode == "block_if" and keyword_filter:
        keywords = [k.strip().lower() for k in keyword_filter.split(",") if k.strip()]
        if any(k in text.lower() for k in keywords):
            return text, False, f"Message contains blocked keyword from ({keyword_filter})"

    transformed = text

    # AI Language Conversion (if enabled)
    if settings.get("enable_translation", False):
        try:
            from translation_service import translate_text
            target_lang = settings.get("target_language", "English")
            source_lang = settings.get("source_language", "Auto-Detect")
            trans_result, ok, msg = await translate_text(transformed, target_lang, source_lang)
            if ok and trans_result:
                transformed = trans_result
        except Exception as trans_err:
            print(f"⚠️ [TRANSLATION NOTICE] Translation fallback: {trans_err}. Using original text.")

    # Multi-rule replacement (Case-Insensitive)
    replacement_rules = settings.get("replacement_rules")
    if replacement_rules and isinstance(replacement_rules, list):
        for rule in replacement_rules:
            if isinstance(rule, dict):
                f_str = rule.get("find", "")
                r_str = rule.get("replace", "")
                if f_str:
                    transformed = case_insensitive_replace(transformed, f_str, r_str)

    # Legacy / Quick Mode Bulk Find/Replace (comma-separated support, Case-Insensitive)
    find_str = settings.get("find_text", "").strip()
    replace_str = settings.get("replace_text", "").strip()

    if find_str:
        find_list = [f.strip() for f in find_str.split(",") if f.strip()]
        replace_list = [r.strip() for r in replace_str.split(",")]
        for idx, target in enumerate(find_list):
            rep = replace_list[idx] if idx < len(replace_list) else (replace_list[-1] if replace_list else "")
            transformed = case_insensitive_replace(transformed, target, rep)

    # Link modification
    url_pattern = r'https?://[^\s]+'
    if settings.get("remove_all_links", False):
        transformed = re.sub(url_pattern, '', transformed)
    elif settings.get("override_all_links", False):
        custom_url = settings.get("custom_link_url", "").strip()
        if custom_url:
            transformed = re.sub(url_pattern, custom_url, transformed)

    # Prefix & Suffix
    prefix = settings.get("text_prefix", "").strip()
    suffix = settings.get("text_suffix", "").strip()

    if prefix:
        transformed = f"{prefix}\n{transformed}"
    if suffix:
        transformed = f"{transformed}\n{suffix}"

    return transformed.strip(), True, "Passed all filters"



# --- Subscription Expiry Reminder Background Loop ---
async def subscription_reminder_loop():
    """
    Runs every 6 hours. Sends a Telegram bot DM to users whose paid subscription
    expires within the next 3 days, reminding them to renew.
    Skips users whose telegram_user_id is not stored in profiles.
    Requires NOTIFICATION_BOT_TOKEN to be set.
    """
    REMINDER_INTERVAL_HOURS = 6
    REMINDER_DAYS_BEFORE = 3  # Send reminder when expiry is <= 3 days away

    while True:
        await asyncio.sleep(REMINDER_INTERVAL_HOURS * 3600)
        if not IS_SUPABASE_CONFIGURED or not NOTIFICATION_BOT_TOKEN:
            continue
        try:
            from datetime import datetime, timezone, timedelta
            from supabase_client import supabase as _sb
            if not _sb:
                continue

            now_dt = datetime.now(timezone.utc)
            remind_before = now_dt + timedelta(days=REMINDER_DAYS_BEFORE)
            now_iso = now_dt.isoformat()
            remind_iso = remind_before.isoformat()

            # Query active paid subscriptions expiring within REMINDER_DAYS_BEFORE days
            res = (
                _sb.table("subscriptions")
                .select("user_id, plan_name, plan_id, current_period_end")
                .eq("status", "active")
                .neq("plan_id", "free")
                .gt("current_period_end", now_iso)
                .lt("current_period_end", remind_iso)
                .execute()
            )

            if not res.data:
                continue

            for sub in res.data:
                uid = sub.get("user_id")
                plan_name = sub.get("plan_name", "Paid Plan")
                expiry_str = sub.get("current_period_end", "")
                if not uid:
                    continue

                tg_uid = get_telegram_user_id_for_sub_user(uid)
                if not tg_uid or tg_uid == "None" or tg_uid == "":
                    continue

                # Compute days remaining
                try:
                    from dateutil import parser as dt_parser
                    exp_dt = dt_parser.parse(expiry_str)
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                    days_left = max(0, (exp_dt - now_dt).days)
                    expiry_display = exp_dt.strftime("%d %b %Y")
                except Exception:
                    days_left = REMINDER_DAYS_BEFORE
                    expiry_display = "soon"

                msg = (
                    f"\u23f0 <b>Your Telegram Sync Hub plan expires in {days_left} day{'s' if days_left != 1 else ''}!</b>\n\n"
                    f"Plan: <b>{plan_name}</b>\n"
                    f"Expires: <b>{expiry_display}</b>\n\n"
                    f"Renew now to keep your channels syncing without interruption:\n"
                    f"\U0001f449 <a href='{APP_URL}'>{APP_URL}</a>"
                )
                sent = send_bot_notification(tg_uid, msg)
                if sent:
                    print(f"[REMINDER LOOP] Sent {days_left}-day expiry reminder to user {uid} (tg: {tg_uid})")

        except Exception as e:
            print(f"[REMINDER LOOP] Error in subscription reminder loop: {e}")


# --- Telegram Notification Bot Interactive Listener ---

def reply_to_bot_chat(chat_id: int | str, text: str):
    try:
        if not NOTIFICATION_BOT_TOKEN:
            return
        url = f"https://api.telegram.org/bot{NOTIFICATION_BOT_TOKEN}/sendMessage"
        requests.post(url, json={
            "chat_id": str(chat_id),
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        }, timeout=10)
    except Exception as e:
        print(f"[BOT] Error sending reply to {chat_id}: {e}")


async def handle_bot_command(chat_id: int | str, tg_user_id: int | str, first_name: str, raw_text: str):
    cmd_parts = raw_text.strip().split()
    cmd = cmd_parts[0].lower() if cmd_parts else ""
    arg = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""

    from supabase_client import supabase as _sb

    if cmd in ("/start", "start"):
        # If deep link argument provided: /start <userId or email>
        if arg and _sb:
            target = arg.strip()
            try:
                res = _sb.table("profiles").select("id, email").or_(f"id.eq.{target},email.eq.{target}").execute()
                if res.data and len(res.data) > 0:
                    matched = res.data[0]
                    _sb.table("profiles").update({"telegram_user_id": str(tg_user_id)}).eq("id", matched["id"]).execute()
                    reply_to_bot_chat(chat_id, (
                        f"👋 <b>Hello, {first_name}!</b>\n\n"
                        f"✅ Your Telegram account is now linked to <b>{matched.get('email', 'your account')}</b>!\n\n"
                        f"You will receive automatic alerts before your subscription expires.\n\n"
                        f"Commands:\n"
                        f"• /status - View subscription status\n"
                        f"• /help - Help & info"
                    ))
                    return
            except Exception as link_err:
                print(f"[BOT] Deep link error: {link_err}")

        # Check if already linked in profiles
        linked_email = None
        if _sb:
            try:
                res = _sb.table("profiles").select("email").eq("telegram_user_id", str(tg_user_id)).execute()
                if res.data and len(res.data) > 0:
                    linked_email = res.data[0].get("email")
            except Exception:
                pass

        if linked_email:
            reply_to_bot_chat(chat_id, (
                f"👋 <b>Welcome back, {first_name}!</b>\n\n"
                f"✅ Connected to TelegramSync Hub account: <b>{linked_email}</b>\n\n"
                f"📋 <b>Commands:</b>\n"
                f"• /status - Check active plan & expiration\n"
                f"• /help - How to use this bot\n"
                f"• /link &lt;email&gt; - Relink with a different email\n\n"
                f"🌐 Dashboard: <a href='{APP_URL}'>{APP_URL}</a>"
            ))
        else:
            reply_to_bot_chat(chat_id, (
                f"👋 <b>Hello, {first_name}!</b>\n\n"
                f"Welcome to <b>TelegramSync Hub Subscription Bot</b>! 🚀\n\n"
                f"I will send you real-time reminders before your subscription expires so your Telegram channels keep syncing without downtime.\n\n"
                f"🔗 <b>To connect your account</b>, reply with your registered email:\n"
                f"<code>/link your_email@example.com</code>\n\n"
                f"🌐 Or open your dashboard:\n"
                f"👉 <a href='{APP_URL}'>{APP_URL}</a>"
            ))

    elif cmd in ("/link", "link"):
        if not arg or "@" not in arg:
            reply_to_bot_chat(chat_id, (
                f"⚠️ Please provide your registered account email.\n\n"
                f"Example: <code>/link user@gmail.com</code>"
            ))
            return

        email_to_link = arg.strip().lower()
        if not _sb:
            reply_to_bot_chat(chat_id, "⚠️ Database is temporarily unavailable. Please try again shortly.")
            return

        try:
            res = _sb.table("profiles").select("id, email").ilike("email", email_to_link).execute()
            if res.data and len(res.data) > 0:
                user_record = res.data[0]
                _sb.table("profiles").update({"telegram_user_id": str(tg_user_id)}).eq("id", user_record["id"]).execute()
                reply_to_bot_chat(chat_id, (
                    f"✅ <b>Successfully Linked!</b>\n\n"
                    f"Your Telegram account has been linked to <b>{user_record.get('email')}</b>.\n"
                    f"You will now receive subscription notifications and expiry reminders directly here!\n\n"
                    f"Type /status anytime to inspect your current plan."
                ))
            else:
                reply_to_bot_chat(chat_id, (
                    f"❌ <b>Account Not Found</b>\n\n"
                    f"No registered account was found with email <code>{email_to_link}</code>.\n\n"
                    f"Please make sure you registered at <a href='{APP_URL}'>{APP_URL}</a> with this email."
                ))
        except Exception as e:
            reply_to_bot_chat(chat_id, f"⚠️ Error linking account: {e}")

    elif cmd in ("/status", "status"):
        if not _sb:
            reply_to_bot_chat(chat_id, "⚠️ Database is temporarily unavailable.")
            return

        try:
            res = _sb.table("profiles").select("id, email").eq("telegram_user_id", str(tg_user_id)).execute()
            if not res.data or len(res.data) == 0:
                reply_to_bot_chat(chat_id, (
                    f"ℹ️ Your Telegram is not linked to any TelegramSync Hub account yet.\n\n"
                    f"Reply with: <code>/link your_registered_email@example.com</code>"
                ))
                return

            p_id = res.data[0]["id"]
            p_email = res.data[0].get("email", "")
            sub = get_user_subscription_from_db(p_id)
            plan_name = sub.get("plan_name", "Free Plan")
            status_text = (sub.get("status") or "inactive").upper()
            end_date = sub.get("current_period_end") or "N/A"

            reply_to_bot_chat(chat_id, (
                f"📊 <b>Subscription Status</b>\n\n"
                f"👤 Account: <b>{p_email}</b>\n"
                f"📦 Plan: <b>{plan_name}</b>\n"
                f"⚡ Status: <b>{status_text}</b>\n"
                f"📅 Expiry Date: <b>{str(end_date)[:19]}</b>\n\n"
                f"Manage or renew your plan:\n"
                f"👉 <a href='{APP_URL}'>{APP_URL}</a>"
            ))
        except Exception as e:
            reply_to_bot_chat(chat_id, f"⚠️ Error fetching subscription: {e}")

    elif cmd in ("/help", "help"):
        reply_to_bot_chat(chat_id, (
            f"ℹ️ <b>TelegramSync Hub Bot Help</b>\n\n"
            f"• <code>/start</code> - Start bot and view status\n"
            f"• <code>/link your_email@example.com</code> - Connect your account\n"
            f"• <code>/status</code> - View current plan & expiration\n"
            f"• <code>/help</code> - Show this menu\n\n"
            f"🌐 Website: <a href='{APP_URL}'>{APP_URL}</a>"
        ))


async def notification_bot_listener():
    """
    Active polling loop for Telegram Bot (@contentchangesubsreminderbot).
    Listens for /start, /link, /status, /help commands.
    """
    if not NOTIFICATION_BOT_TOKEN:
        print("[BOT LISTENER] No NOTIFICATION_BOT_TOKEN configured. Polling listener idle.")
        return

    print("🤖 [BOT LISTENER] Starting polling loop for Telegram Notification Bot...")
    offset = 0

    while True:
        try:
            url = f"https://api.telegram.org/bot{NOTIFICATION_BOT_TOKEN}/getUpdates"
            params = {"offset": offset, "timeout": 20}

            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(None, lambda: requests.get(url, params=params, timeout=25))

            if res.status_code == 200:
                data = res.json()
                if data.get("ok"):
                    updates = data.get("result", [])
                    for upd in updates:
                        offset = max(offset, upd["update_id"] + 1)
                        msg = upd.get("message")
                        if not msg:
                            continue

                        text = (msg.get("text") or "").strip()
                        chat = msg.get("chat", {})
                        chat_id = chat.get("id")
                        from_user = msg.get("from", {})
                        tg_user_id = from_user.get("id")
                        first_name = from_user.get("first_name", "User")

                        if chat_id and text:
                            create_tracked_task(handle_bot_command(chat_id, tg_user_id, first_name, text))
            else:
                await asyncio.sleep(5)

        except asyncio.CancelledError:
            print("🤖 [BOT LISTENER] Bot listener shutting down.")
            break
        except Exception as e:
            await asyncio.sleep(5)


# --- Lifespan Context Manager ---
@asynccontextmanager
async def lifespan(app_instance: FastAPI):
    if IS_SUPABASE_CONFIGURED:
        try:
            check_and_expire_all_subscriptions()
        except Exception as e:
            print(f"[STARTUP] Error checking expired subscriptions: {e}")
    await telegram_manager.start()
    create_tracked_task(telegram_manager.connection_watchdog())
    create_tracked_task(subscription_reminder_loop())
    create_tracked_task(notification_bot_listener())
    yield
    print("🔌 Graceful Shutdown: Disconnecting Telegram clients & cleaning tasks...")
    await telegram_manager.disconnect_all()
    for task in list(app_background_tasks):
        if not task.done():
            task.cancel()
    if app_background_tasks:
        await asyncio.gather(*app_background_tasks, return_exceptions=True)
    app_background_tasks.clear()
    print("✅ Application shutdown complete.")


# --- FastAPI App ---
app = FastAPI(title="Telegram Sync Hub VPS Backend API", lifespan=lifespan)

default_origins = [
    "https://telegram.adshatke.site",
    "http://telegram.adshatke.site",
    "https://tg.adshatke.site",
    "http://tg.adshatke.site",
    "http://localhost:5173",
    "http://localhost:5174",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:5174",
]

cors_origins_env = os.getenv("CORS_ORIGINS", "")
if cors_origins_env:
    env_origins = [o.strip() for o in cors_origins_env.split(",") if o.strip()]
    origins = list(set(default_origins + env_origins))
else:
    origins = default_origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_origin_regex=r"https?://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def log_cors_and_requests(request: Request, call_next):
    origin = request.headers.get("origin", "N/A")
    method = request.method
    path = request.url.path

    if method == "OPTIONS":
        response = await call_next(request)
        return response

    response = await call_next(request)
    return response


@app.get("/")
async def root():
    return {
        "status": "online",
        "service": "Telegram Sync Hub VPS Backend API",
        "docs": "/docs"
    }


@app.get("/api/auth/debug")
async def auth_debug(current_user: dict = Depends(get_current_user)):
    return {
        "authenticated": True,
        "user_id": current_user.get("id"),
        "email": current_user.get("email"),
    }


# --- User Authentication Endpoints ---

@app.post("/api/user/signup")
async def user_signup(data: UserAuthRequest):
    return sign_up_user(data.email, data.password)


@app.post("/api/user/login")
async def user_login(data: UserAuthRequest):
    return sign_in_user(data.email, data.password)


@app.get("/api/user/me")
async def get_user_me(current_user: dict = Depends(get_current_user)):
    user_id = current_user["id"]
    profile = get_user_profile_from_db(user_id) if IS_SUPABASE_CONFIGURED else {}
    # Zero-shortcut credential sanitization: Never leak MTProto session string to wire
    safe_profile = {k: v for k, v in profile.items() if k != "telegram_session_string"}
    safe_profile["has_telegram_session"] = bool(profile.get("telegram_session_string"))
    return {
        "user": current_user,
        "profile": safe_profile,
        "supabase_configured": IS_SUPABASE_CONFIGURED
    }


# --- Telegram Sync & Studio API Endpoints ---

@app.get("/api/status")
async def get_status(current_user: dict = Depends(get_current_user)):
    """
    Returns application and Telegram connection status.
    Uses non-destructive status inspection (CONNECTED | RECONNECTING | DISCONNECTED_TEMPORARILY | SESSION_REVOKED | NO_SESSION).
    """
    user_id = current_user["id"]
    profile = get_user_profile_from_db(user_id) if IS_SUPABASE_CONFIGURED else {}

    status_info = await telegram_manager.get_user_session_status(user_id)
    is_authorized = status_info["authorized"]
    is_connected = status_info["connected"]

    tg_user = None
    if is_connected:
        client = telegram_manager.get_existing_client(user_id)
        if client and client.is_connected():
            try:
                me = await client.get_me()
                tg_user = {
                    "id": me.id,
                    "first_name": me.first_name or profile.get("telegram_first_name") or "Telegram User",
                    "username": me.username or profile.get("telegram_username") or "",
                    "phone": me.phone or profile.get("telegram_phone") or ""
                }
            except Exception:
                pass

    if not tg_user and (profile.get("telegram_phone") or profile.get("telegram_first_name")):
        tg_user = {
            "id": profile.get("telegram_user_id") or profile.get("telegram_phone") or user_id[:8],
            "first_name": profile.get("telegram_first_name") or "Telegram User",
            "username": profile.get("telegram_username") or "",
            "phone": profile.get("telegram_phone") or ""
        }

    settings = get_user_settings_from_db(user_id) if IS_SUPABASE_CONFIGURED else load_settings()
    stats = get_user_stats(user_id)
    subscription = get_user_subscription_from_db(user_id)

    return {
        "connected": is_connected,
        "authorized": is_authorized,
        "requires_login": status_info["requires_login"],
        "session_expired": status_info["session_expired"],
        "status_code": status_info["status_code"],
        "status_message": status_info["status_message"],
        "user": tg_user,
        "account": current_user,
        "stats": stats,
        "settings": settings,
        "subscription": subscription,
        "razorpay_key_id": RAZORPAY_KEY_ID,
        "edge_function_url": "",  # White-label: raw infra URLs withheld from wire
        "notification_bot_username": NOTIFICATION_BOT_USERNAME,
        "supabase_configured": IS_SUPABASE_CONFIGURED
    }


def check_user_has_paid_subscription(user_id: str):
    # Allow all registered users (Free Tier and Paid Tier) to connect Telegram cleanly
    return True


@app.post("/api/auth/send-code")
async def send_auth_code(data: SendCodeRequest, current_user: dict = Depends(get_current_user)):
    user_id = current_user["id"]
    check_user_has_paid_subscription(user_id)
    try:
        res = await telegram_manager.send_auth_code(user_id, data.phone_number)
        return res
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/auth/verify-code")
async def verify_auth_code(data: VerifyCodeRequest, current_user: dict = Depends(get_current_user)):
    user_id = current_user["id"]
    check_user_has_paid_subscription(user_id)
    try:
        res = await telegram_manager.verify_auth_code(
            user_id=user_id,
            phone_number=data.phone_number,
            code=data.code,
            password=data.password
        )
        return res
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/auth/logout")
async def logout_telegram(current_user: dict = Depends(get_current_user)):
    user_id = current_user["id"]
    try:
        res = await telegram_manager.logout_user(user_id)
        return res
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


user_channels_cache: Dict[str, List[dict]] = {}

@app.get("/api/channels")
async def get_channels(
    refresh: bool = False,
    current_user: dict = Depends(get_current_user)
):
    user_id = current_user["id"]
    try:
        channels = await telegram_manager.get_user_dialogs(user_id, force_refresh=refresh)
        return {"success": True, "channels": channels, "requires_login": False}
    except Exception as e:
        print(f"❌ Error fetching channels for user {user_id[:8]}: {e}")
        if isinstance(e, (AuthKeyUnregisteredError, UserDeactivatedError, UnauthorizedError)):
            await telegram_manager.invalidate_session(user_id, reason=str(e))
            return {"success": False, "channels": [], "requires_login": True, "detail": str(e)}
        elif isinstance(e, AuthKeyDuplicatedError):
            print(f"🚨 [TELEGRAM_SESSION_CONFLICT] AuthKeyDuplicatedError in get_channels for user {user_id[:8]}. DB session preserved.")
            return {"success": False, "channels": [], "requires_login": False, "detail": str(e)}
        return {"success": False, "channels": [], "detail": str(e)}


from telethon.tl.types import PeerUser, PeerChat, PeerChannel, MessageEntityBold

RESOLVED_ENTITIES_CACHE: Dict[str, Any] = {}


async def resolve_telegram_entity(client, channel_id: str, force_refresh: bool = False):
    if not client or not channel_id:
        return None

    ch_str = str(channel_id).strip()
    client_key = getattr(client, "_user_id_ref", None) or id(client)
    cache_key = f"{client_key}_{ch_str}"
    if not force_refresh and cache_key in RESOLVED_ENTITIES_CACHE:
        return RESOLVED_ENTITIES_CACHE[cache_key]
    if force_refresh:
        RESOLVED_ENTITIES_CACHE.pop(cache_key, None)

    clean_id = ch_str.replace("-100", "").replace("-", "").strip()

    # 1. Try direct get_entity with candidate ID, Peer objects, & username representations (skip on force_refresh)
    if not force_refresh:
        candidates = []
        if ch_str.startswith("-100"):
            candidates.append(int(ch_str))
            if clean_id.isdigit():
                candidates.append(PeerChannel(int(clean_id)))
        elif ch_str.startswith("-"):
            candidates.append(int(ch_str))
            if clean_id.isdigit():
                candidates.append(PeerChat(int(clean_id)))
                candidates.append(PeerChannel(int(clean_id)))
                candidates.append(int(f"-100{clean_id}"))
        elif clean_id.isdigit():
            num_id = int(clean_id)
            candidates.append(PeerUser(num_id))
            candidates.append(PeerChat(num_id))
            candidates.append(PeerChannel(num_id))
            candidates.append(int(f"-100{clean_id}"))
            candidates.append(-num_id)
            candidates.append(num_id)
        else:
            if not ch_str.startswith("@") and " " not in ch_str:
                candidates.append(f"@{ch_str}")
            candidates.append(ch_str)

        for cand in candidates:
            try:
                entity = await client.get_entity(cand)
                if entity:
                    # Skip partial 'min' entities or channels with missing access_hash; dialogs lookup has full hash
                    if getattr(entity, "min", False):
                        continue
                    if hasattr(entity, "access_hash") and not getattr(entity, "access_hash", None):
                        continue
                    RESOLVED_ENTITIES_CACHE[cache_key] = entity
                    return entity
            except Exception:
                pass

    # 2. Fallback: Search in user dialogs (by clean numeric ID, title, or username)
    try:
        dialogs = await client.get_dialogs(limit=300)
        # Search by clean numeric ID
        for d in dialogs:
            d_clean = str(d.id).replace("-100", "").replace("-", "").strip()
            if d_clean and clean_id and d_clean == clean_id:
                RESOLVED_ENTITIES_CACHE[cache_key] = d.entity
                return d.entity

        # Search by chat title / display name (case insensitive)
        ch_lower = ch_str.lower()
        for d in dialogs:
            d_name = (d.name or getattr(d.entity, "title", None) or getattr(d.entity, "first_name", None) or "").lower()
            if d_name and (d_name == ch_lower or ch_lower in d_name or d_name in ch_lower):
                RESOLVED_ENTITIES_CACHE[cache_key] = d.entity
                return d.entity

        # Search by username
        for d in dialogs:
            d_user = (getattr(d.entity, "username", None) or "").lower()
            if d_user and d_user == ch_lower.replace("@", ""):
                RESOLVED_ENTITIES_CACHE[cache_key] = d.entity
                return d.entity
    except Exception as dialog_err:
        print(f"⚠️ Dialogs search fallback error for {channel_id}: {dialog_err}")

    raise ValueError(f"Could not resolve Telegram entity for channel: {channel_id}")


def is_same_channel(val1: Any, val2: Any) -> bool:
    if not val1 or not val2:
        return False
    s1 = str(val1).strip().lower()
    s2 = str(val2).strip().lower()
    if s1 == s2:
        return True
    c1 = s1.replace("-100", "").replace("-", "").strip()
    c2 = s2.replace("-100", "").replace("-", "").strip()
    if c1 and c2 and c1 == c2:
        return True
    if s1.replace("@", "") == s2.replace("@", ""):
        return True
    return False


@app.get("/api/messages")
async def get_messages(
    channel_id: Optional[str] = None,
    current_user: dict = Depends(get_current_user)
):
    user_id = current_user["id"]
    settings = get_user_settings_from_db(user_id) if IS_SUPABASE_CONFIGURED else load_settings()

    target_channel = channel_id if (channel_id is not None and channel_id.strip() != "") else settings.get("source_channel_id", "all")
    if not target_channel:
        target_channel = "all"

    client = await telegram_manager.get_client(user_id)

    is_authed = False
    if client and client.is_connected():
        try:
            is_authed = await client.is_user_authorized()
        except Exception:
            is_authed = False

    # 1. Fetch live messages directly from Telegram if target_channel is specific channel
    if client and is_authed and target_channel and target_channel != "all":
        try:
            entity = await resolve_telegram_entity(client, target_channel)
            try:
                history = await client.get_messages(entity, limit=30)
            except Exception as hist_err:
                if "ChannelInvalidError" in type(hist_err).__name__ or "Invalid channel object" in str(hist_err):
                    entity = await resolve_telegram_entity(client, target_channel, force_refresh=True)
                    history = await client.get_messages(entity, limit=30)
                else:
                    raise hist_err
            channel_title = getattr(entity, "title", None) or getattr(entity, "first_name", None) or f"Channel ({target_channel})"
            batch_map = {m.id: m for m in history}
            fetched_msgs = []

            source_setting = settings.get("source_channel_id", "all")
            dest_setting = settings.get("destination_channel_id", "")

            # Resolve pipeline settings if matching routing_pipelines
            active_transform_settings = settings.copy()
            pipelines = [p for p in settings.get("routing_pipelines", []) if p.get("enabled", True)]
            target_clean = str(target_channel).replace("-100", "").replace("-", "").strip()
            for p in pipelines:
                p_sources = p.get("source_channels") or p.get("source_channel_ids") or p.get("source_channel_id", "all")
                if isinstance(p_sources, str):
                    p_sources = [p_sources]
                p_sources_clean = [str(s).replace("-100", "").replace("-", "").strip() for s in p_sources]
                if "all" in p_sources or target_clean in p_sources_clean:
                    active_transform_settings.update({k: v for k, v in p.items() if v is not None})
                    if isinstance(p.get("settings"), dict):
                        active_transform_settings.update(p["settings"])
                    break

            # Tier Gate: AI translation requires plan_1499
            if active_transform_settings.get("enable_translation", False):
                from supabase_client import get_cached_user_subscription
                sub = get_cached_user_subscription(user_id) if IS_SUPABASE_CONFIGURED else {}
                user_plan = str(sub.get("plan_id", "free")).lower()
                if user_plan != "plan_1499":
                    active_transform_settings["enable_translation"] = False

            is_source = (str(target_channel).strip() == "all") or is_same_channel(target_channel, source_setting) or is_same_channel(getattr(entity, "id", None), source_setting)
            is_dest = is_same_channel(target_channel, dest_setting) or is_same_channel(getattr(entity, "id", None), dest_setting)

            for msg in history:
                if not msg.text and not msg.message and not msg.media:
                    continue
                raw_text = msg.text or msg.message or ""

                if is_dest or not is_source:
                    transformed_text = raw_text
                    should_forward = True
                    reason = "Destination message"
                else:
                    transformed_text, should_forward, reason = await apply_text_transformation(raw_text, active_transform_settings)

                has_media = bool(msg.media)
                media_type = "photo" if getattr(msg, "photo", None) else ("video" if getattr(msg, "video", None) else ("document" if getattr(msg, "document", None) else ("media" if msg.media else None)))

                is_reply = bool(msg.is_reply)
                reply_to_msg_id = getattr(msg, "reply_to_msg_id", None) or (msg.reply_to.reply_to_msg_id if getattr(msg, "reply_to", None) else None)
                reply_text = ""
                reply_sender = ""

                if is_reply and reply_to_msg_id:
                    parent = batch_map.get(reply_to_msg_id)
                    if parent:
                        reply_text = parent.raw_text or parent.message or ""
                        if not reply_text and parent.media:
                            p_media = "VIDEO" if getattr(parent, "video", None) else ("PHOTO" if getattr(parent, "photo", None) else ("DOCUMENT" if getattr(parent, "document", None) else "MEDIA"))
                            reply_text = f"[{p_media} Attachment]"
                        if parent.sender:
                            reply_sender = getattr(parent.sender, "first_name", "") or getattr(parent.sender, "title", "") or getattr(parent.sender, "username", "") or ""
                    else:
                        try:
                            parent_msg = await msg.get_reply_message()
                            if parent_msg:
                                reply_text = parent_msg.raw_text or parent_msg.message or ""
                                if not reply_text and parent_msg.media:
                                    p_media = "VIDEO" if getattr(parent_msg, "video", None) else ("PHOTO" if getattr(parent_msg, "photo", None) else ("DOCUMENT" if getattr(parent_msg, "document", None) else "MEDIA"))
                                    reply_text = f"[{p_media} Attachment]"
                                if parent_msg.sender:
                                    reply_sender = getattr(parent_msg.sender, "first_name", "") or getattr(parent_msg.sender, "title", "") or getattr(parent_msg.sender, "username", "") or ""
                        except Exception:
                            pass

                is_bold = any(isinstance(e, MessageEntityBold) for e in (getattr(msg, "entities", None) or []))

                fetched_msgs.append({
                    "id": msg.id,
                    "chat_id": str(target_channel),
                    "chat_name": channel_title,
                    "raw_message": raw_text,
                    "transformed_message": transformed_text,
                    "is_bold": is_bold,
                    "bold_text": bool(active_transform_settings.get("bold_text", False)),
                    "has_media": has_media,
                    "media_type": media_type,
                    "is_reply": is_reply,
                    "reply_to_msg_id": reply_to_msg_id,
                    "reply_text": reply_text,
                    "reply_sender": reply_sender,
                    "date": msg.date.strftime("%Y-%m-%d %H:%M:%S") if msg.date else "",
                    "status": "synced" if should_forward else f"skipped ({reason})",
                    "telegram_posted": False
                })

            return {
                "success": True,
                "channel_id": str(target_channel),
                "chat_name": channel_title,
                "messages": fetched_msgs,
                "count": len(fetched_msgs)
            }
        except Exception as err:
            err_detail = f"Telegram error fetching channel {target_channel}: ({type(err).__name__}) {str(err)}"
            print(f"⚠️ {err_detail}")

    # 2. Fallback to Supabase sync logs strictly filtered by target_channel
    if IS_SUPABASE_CONFIGURED:
        db_logs = get_user_sync_logs_from_db(user_id, limit=100)
        if db_logs:
            formatted_logs = []
            for log in db_logs:
                if target_channel and target_channel != "all":
                    log_chat_id = str(log.get("chat_id", "")).replace("-100", "").replace("-", "")
                    clean_target = str(target_channel).replace("-100", "").replace("-", "")
                    if log_chat_id != clean_target:
                        continue
                formatted_logs.append({
                    "id": log.get("telegram_message_id"),
                    "chat_id": str(log.get("chat_id", "")),
                    "chat_name": log.get("chat_name", ""),
                    "raw_message": log.get("raw_message", ""),
                    "transformed_message": log.get("transformed_message", ""),
                    "date": str(log.get("created_at", ""))[:19].replace("T", " "),
                    "status": log.get("status", "synced"),
                    "webhook_url": log.get("webhook_url", "")
                })
            return {
                "success": True,
                "channel_id": str(target_channel),
                "chat_name": "Sync Logs",
                "messages": formatted_logs,
                "count": len(formatted_logs)
            }

    # 3. Fallback to in-memory messages
    messages = get_user_messages(user_id)
    if target_channel and target_channel != "all":
        clean_target = str(target_channel).replace("-100", "").replace("-", "")
        messages = [
            m for m in messages
            if str(m.get("chat_id", "")).replace("-100", "").replace("-", "") == clean_target
        ]

    return {
        "success": True,
        "channel_id": str(target_channel),
        "chat_name": "Local Cache",
        "messages": messages,
        "count": len(messages)
    }


@app.post("/api/settings")
async def update_settings(data: UpdateSettingsRequest, current_user: dict = Depends(get_current_user)):
    user_id = current_user["id"]
    new_data = {k: v for k, v in data.model_dump().items() if v is not None}

    print(f"[DEBUG] Saving configuration: Selected source={new_data.get('source_channel_id')}, Selected destination={new_data.get('destination_channel_id')}")

    if IS_SUPABASE_CONFIGURED:
        saved = save_user_settings_to_db(user_id, new_data)
    else:
        saved = save_settings(new_data)

    update_settings_cache(user_id, saved)
    return {"success": True, "settings": saved}


@app.post("/api/send-message")
async def send_manual_message(data: SendMessageRequest, current_user: dict = Depends(get_current_user)):
    user_id = current_user["id"]
    client = await telegram_manager.get_client(user_id)

    if not client or not client.is_connected():
        raise HTTPException(status_code=400, detail="Telegram account not connected.")

    try:
        target_chat = int(data.chat_id) if (str(data.chat_id).isdigit() or str(data.chat_id).startswith("-")) else data.chat_id
        entity = await client.get_entity(target_chat)
        msg = await client.send_message(entity, data.text)
        return {
            "success": True,
            "message_id": msg.id,
            "chat_id": data.chat_id
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to send Telegram message: {str(e)}")


@app.post("/api/test-transform")
async def test_transform_endpoint(data: TestTransformRequest, request: Request):
    settings = data.model_dump()

    # Tier Gate: AI translation requires plan_1499
    if settings.get("enable_translation", False):
        user_id = None
        auth_header = request.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            try:
                import jwt
                from config import SUPABASE_JWT_SECRET
                token = auth_header.split(" ")[1]
                payload = jwt.decode(token, SUPABASE_JWT_SECRET, algorithms=["HS256"], audience="authenticated")
                user_id = payload.get("sub")
            except Exception:
                pass

        if user_id and IS_SUPABASE_CONFIGURED:
            from supabase_client import get_cached_user_subscription
            sub = get_cached_user_subscription(user_id)
            user_plan = str(sub.get("plan_id", "free")).lower()
            if user_plan != "plan_1499":
                settings["enable_translation"] = False
                transformed, should_forward, reason = await apply_text_transformation(data.sample_text, settings)
                return {
                    "raw_text": data.sample_text,
                    "transformed_text": transformed,
                    "should_forward": should_forward,
                    "bold_text": bool(settings.get("bold_text", False)),
                    "reason": "AI Translation is locked (Requires AI Translation Plan ₹1499)",
                    "plan_locked": True,
                    "required_plan": "plan_1499"
                }

    transformed, should_forward, reason = await apply_text_transformation(data.sample_text, settings)
    return {
        "raw_text": data.sample_text,
        "transformed_text": transformed,
        "should_forward": should_forward,
        "bold_text": bool(settings.get("bold_text", False)),
        "reason": reason
    }


PLAN_DETAILS = {
    "plan_599": {"amount": 59900, "price": 599, "name": "Basic Plan (₹599)"},
    "plan_799": {"amount": 79900, "price": 799, "name": "Pro Plan (₹799)"},
    "plan_1499": {"amount": 149900, "price": 1499, "name": "AI Translation & Multi-Channel Plan (₹1499)"}
}


@app.post("/api/subscription/create-order")
async def create_subscription_order(
    data: CreateOrderRequest,
    current_user: dict = Depends(get_current_user)
):
    plan_id = data.plan_id.lower().strip()
    if plan_id not in PLAN_DETAILS:
        raise HTTPException(status_code=400, detail="Invalid plan selected. Choose 'plan_599', 'plan_799', or 'plan_1499'.")

    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        raise HTTPException(status_code=500, detail="Razorpay payment keys are not configured on server.")

    plan_info = PLAN_DETAILS[plan_id]
    user_id = current_user["id"]
    user_email = current_user.get("email", "")

    try:
        import time
        auth = (RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)
        
        # 1. Primary: Generate Hosted Razorpay Payment Link (Works with live UPI QR on ANY domain with 0 restrictions)
        plink_payload = {
            "amount": plan_info["amount"],
            "currency": "INR",
            "accept_partial": False,
            "description": f"{plan_info['name']} - TelegramSync Hub",
            "customer": {
                "name": user_email.split("@")[0] if user_email else "Subscriber",
                "email": user_email
            },
            "notify": {
                "sms": False,
                "email": False
            },
            "reminder_enable": False,
            "notes": {
                "user_id": user_id,
                "email": user_email,
                "plan_id": plan_id,
                "plan_name": plan_info["name"]
            },
            "callback_url": f"{APP_URL}/?payment=success&plan_id={plan_id}",
            "callback_method": "get"
        }
        
        try:
            res = requests.post("https://api.razorpay.com/v1/payment_links", json=plink_payload, auth=auth, timeout=10)
            res_data = res.json()
            if res.status_code == 200 and "short_url" in res_data:
                return {
                    "success": True,
                    "order_id": res_data["id"],
                    "payment_url": res_data["short_url"],
                    "short_url": res_data["short_url"],
                    "amount": res_data["amount"],
                    "currency": res_data["currency"],
                    "key_id": RAZORPAY_KEY_ID,
                    "plan_id": plan_id,
                    "plan_name": plan_info["name"]
                }
        except Exception as plink_err:
            logger.warning(f"Payment Link API notice: {plink_err}. Falling back to standard order.")

        # 2. Fallback: Standard Orders API
        order_payload = {
            "amount": plan_info["amount"],
            "currency": "INR",
            "receipt": f"rcpt_{int(time.time())}_{user_id[:8]}",
            "notes": {
                "user_id": user_id,
                "email": user_email,
                "plan_id": plan_id,
                "plan_name": plan_info["name"]
            }
        }
        res_order = requests.post("https://api.razorpay.com/v1/orders", json=order_payload, auth=auth, timeout=10)
        order_data = res_order.json()
        if res_order.status_code != 200 or "id" not in order_data:
            err_msg = order_data.get("error", {}).get("description") or "Razorpay order creation failed"
            raise HTTPException(status_code=400, detail=err_msg)

        return {
            "success": True,
            "order_id": order_data["id"],
            "amount": order_data["amount"],
            "currency": order_data["currency"],
            "key_id": RAZORPAY_KEY_ID,
            "plan_id": plan_id,
            "plan_name": plan_info["name"]
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=f"Order generation error: {str(e)}")


@app.post("/api/subscription/verify-payment-link")
async def verify_subscription_payment_link(
    data: VerifyPaymentLinkRequest,
    current_user: dict = Depends(get_current_user)
):
    user_id = current_user["id"]
    plink_id = data.payment_link_id.strip()

    if not RAZORPAY_KEY_ID or not RAZORPAY_KEY_SECRET:
        raise HTTPException(status_code=500, detail="Razorpay payment keys are not configured on server.")

    try:
        auth = (RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)
        res = requests.get(f"https://api.razorpay.com/v1/payment_links/{plink_id}", auth=auth, timeout=10)
        if res.status_code != 200:
            raise HTTPException(status_code=400, detail="Could not verify payment link with Razorpay.")

        link_data = res.json()
        status_val = link_data.get("status")
        if status_val != "paid":
            raise HTTPException(status_code=400, detail=f"Payment status is '{status_val}', not 'paid'.")

        notes = link_data.get("notes", {})
        plan_id = (data.plan_id or notes.get("plan_id") or "plan_599").lower().strip()
        plan_info = PLAN_DETAILS.get(plan_id, {"amount": 59900, "price": 599, "name": "Basic Plan (₹599)"})

        from datetime import datetime, timezone, timedelta
        now_dt = datetime.now(timezone.utc)
        period_end_dt = now_dt + timedelta(days=30)

        payments = link_data.get("payments") or []
        payment_id = payments[0].get("payment_id") if payments else None

        sub_record = {
            "user_id": user_id,
            "plan_id": plan_id,
            "plan_name": plan_info["name"],
            "amount_paid": plan_info["price"],
            "status": "active",
            "razorpay_order_id": plink_id,
            "razorpay_payment_id": payment_id,
            "current_period_start": now_dt.isoformat(),
            "current_period_end": period_end_dt.isoformat(),
            "updated_at": now_dt.isoformat()
        }

        saved_sub = update_user_subscription_in_db(user_id, sub_record)
        return {
            "success": True,
            "message": f"🎉 Payment verified! {plan_info['name']} activated successfully.",
            "subscription": saved_sub
        }
    except Exception as e:
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=f"Payment link verification error: {str(e)}")


@app.post("/api/subscription/verify-payment")
async def verify_subscription_payment(
    data: VerifyPaymentRequest,
    current_user: dict = Depends(get_current_user)
):
    user_id = current_user["id"]
    plan_id = data.plan_id.lower().strip()
    plan_info = PLAN_DETAILS.get(plan_id, {"amount": 59900, "price": 599, "name": "Basic Plan (₹599)"})

    if not RAZORPAY_KEY_SECRET:
        raise HTTPException(status_code=500, detail="Razorpay secret key not configured on server.")

    # Verify HMAC SHA256 Signature
    msg = f"{data.razorpay_order_id}|{data.razorpay_payment_id}"
    expected_sig = hmac.new(
        RAZORPAY_KEY_SECRET.encode("utf-8"),
        msg.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()

    if expected_sig != data.razorpay_signature:
        raise HTTPException(status_code=400, detail="Invalid Razorpay signature. Payment verification failed.")

    from datetime import datetime, timezone, timedelta
    now_dt = datetime.now(timezone.utc)
    period_end_dt = now_dt + timedelta(days=30)

    sub_record = {
        "user_id": user_id,
        "plan_id": plan_id,
        "plan_name": plan_info["name"],
        "amount_paid": plan_info["price"],
        "status": "active",
        "razorpay_order_id": data.razorpay_order_id,
        "razorpay_payment_id": data.razorpay_payment_id,
        "current_period_start": now_dt.isoformat(),
        "current_period_end": period_end_dt.isoformat(),
        "updated_at": now_dt.isoformat()
    }

    saved_sub = update_user_subscription_in_db(user_id, sub_record)
    return {
        "success": True,
        "message": f"🎉 Payment verified! {plan_info['name']} activated successfully.",
        "subscription": saved_sub
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(PORT), reload=True)
