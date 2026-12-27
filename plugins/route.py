import time
import os
import hmac
import hashlib
import aiohttp
from aiohttp import web

routes = web.RouteTableDef()

# In-memory store for active login sessions
# Format: session_id -> { "status": "pending" | "confirmed", "user": dict, "code": str, "created_at": int }
AUTH_SESSIONS = {}

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization, x-internal-secret",
}

# Active Pyrogram Bot client reference injected by bot.py on startup
_ACTIVE_BOT_CLIENT = None


def set_active_bot_client(client):
    global _ACTIVE_BOT_CLIENT
    _ACTIVE_BOT_CLIENT = client


def _verify_internal_secret(request):
    from config import INTERNAL_API_SECRET
    expected = (INTERNAL_API_SECRET or "").strip()
    if not expected:
        return False, web.json_response(
            {"error": "INTERNAL_API_SECRET is not configured on File-Sharing-Bot"},
            status=503,
            headers=CORS_HEADERS,
        )
    provided = (
        request.headers.get("x-internal-secret")
        or request.headers.get("Authorization", "").replace("Bearer ", "")
    ).strip()
    if not hmac.compare_digest(provided, expected):
        return False, web.json_response(
            {"error": "Unauthorized: invalid x-internal-secret"},
            status=401,
            headers=CORS_HEADERS,
        )
    return True, None

def clean_expired_sessions():
    now = int(time.time())
    expired = [s for s, data in AUTH_SESSIONS.items() if now - data.get("created_at", 0) > 600]
    for s in expired:
        AUTH_SESSIONS.pop(s, None)

def register_auth_session(session_id: str, code: str):
    clean_expired_sessions()
    AUTH_SESSIONS[session_id] = {
        "status": "pending",
        "code": code,
        "created_at": int(time.time()),
        "user": None
    }

def confirm_auth_session(session_id: str, user_dict: dict):
    if session_id in AUTH_SESSIONS:
        AUTH_SESSIONS[session_id]["status"] = "confirmed"
        AUTH_SESSIONS[session_id]["user"] = user_dict
        return True
    return False

@routes.options("/{tail:.*}")
async def options_handler(request):
    return web.Response(status=204, headers=CORS_HEADERS)

@routes.get("/", allow_head=True)
async def root_route_handler(request):
    return web.json_response("CodeXBotz", headers=CORS_HEADERS)

@routes.get("/health", allow_head=True)
async def health_route_handler(request):
    return web.json_response({"status": "ok", "service": "FileSharingBot"}, headers=CORS_HEADERS)

@routes.get("/auth/status")
async def auth_status_handler(request):
    session_id = request.query.get("session")
    if not session_id:
        return web.json_response({"error": "Missing session id"}, status=400, headers=CORS_HEADERS)

    session = AUTH_SESSIONS.get(session_id)
    if not session:
        # Check Supabase Cloud fallback
        try:
            from config import USE_SUPABASE, SUPABASE_URL, SUPABASE_KEY
            if USE_SUPABASE and SUPABASE_URL and SUPABASE_KEY:
                import json
                sb_url = f"{SUPABASE_URL.rstrip('/')}/rest/v1/token_events?token=eq.{session_id}&event_type=eq.auth_login&select=*&limit=1"
                async with aiohttp.ClientSession() as s:
                    async with s.get(sb_url, headers={"apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}"}, timeout=3) as resp:
                        if resp.status == 200:
                            rows = await resp.json()
                            if rows and len(rows) > 0:
                                row = rows[0]
                                metadata = json.loads(row["metadata"]) if isinstance(row["metadata"], str) else row["metadata"]
                                return web.json_response({
                                    "status": "confirmed",
                                    "user": metadata
                                }, headers=CORS_HEADERS)
        except Exception:
            pass
        return web.json_response({"status": "pending"}, headers=CORS_HEADERS)

    # Check 10-minute expiry
    if int(time.time()) - session.get("created_at", 0) > 600:
        AUTH_SESSIONS.pop(session_id, None)
        return web.json_response({"status": "expired"}, headers=CORS_HEADERS)

    return web.json_response({
        "status": session["status"],
        "user": session.get("user"),
        "code": session.get("code")
    }, headers=CORS_HEADERS)

@routes.post("/auth/verify-code")
async def verify_code_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400, headers=CORS_HEADERS)

    code = str(data.get("code", "")).strip()
    session_id = data.get("session", "")

    if not code:
        return web.json_response({"error": "Code required"}, status=400, headers=CORS_HEADERS)

    # Search for matching session by code or session_id
    matched_session = None
    for s_id, s_data in list(AUTH_SESSIONS.items()):
        if s_data.get("code") == code:
            if not session_id or s_id == session_id:
                matched_session = s_data
                break

    if matched_session and matched_session.get("status") == "confirmed":
        return web.json_response({
            "success": True,
            "user": matched_session.get("user")
        }, headers=CORS_HEADERS)

    return web.json_response({
        "success": False,
        "error": "Invalid or unconfirmed code."
    }, status=400, headers=CORS_HEADERS)

# ── RAZORPAY STANDARD CHECKOUT BACKEND ENDPOINTS ──
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")

@routes.post("/api/create-order")
async def create_order_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400, headers=CORS_HEADERS)

    amount = data.get("amount")
    try:
        amount = int(amount)
    except (TypeError, ValueError):
        return web.json_response({"error": "Invalid amount"}, status=400, headers=CORS_HEADERS)

    if amount < 100:
        return web.json_response({"error": "Amount must be at least 100 paise"}, status=400, headers=CORS_HEADERS)

    currency = data.get("currency", "INR")
    receipt = data.get("receipt", f"rcpt_{int(time.time())}")

    auth = aiohttp.BasicAuth(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET)
    payload = {
        "amount": amount,
        "currency": currency,
        "receipt": receipt,
        "notes": data.get("notes", {})
    }

    try:
        async with aiohttp.ClientSession(auth=auth) as session:
            async with session.post("https://api.razorpay.com/v1/orders", json=payload) as resp:
                result = await resp.json()
                if resp.status in (200, 201):
                    return web.json_response({
                        "order_id": result.get("id"),
                        "amount": result.get("amount"),
                        "currency": result.get("currency")
                    }, headers=CORS_HEADERS)
                elif resp.status == 401:
                    return web.json_response({"error": "Razorpay authentication failed"}, status=401, headers=CORS_HEADERS)
                else:
                    return web.json_response({
                        "error": result.get("error", {}).get("description", "Failed to create Razorpay order")
                    }, status=resp.status, headers=CORS_HEADERS)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500, headers=CORS_HEADERS)

@routes.post("/api/verify-payment")
async def verify_payment_handler(request):
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400, headers=CORS_HEADERS)

    order_id = data.get("razorpay_order_id")
    payment_id = data.get("razorpay_payment_id")
    signature = data.get("razorpay_signature")

    if not order_id or not payment_id or not signature:
        return web.json_response({
            "success": False,
            "error": "Missing required verification fields: razorpay_order_id, razorpay_payment_id, or razorpay_signature"
        }, status=400, headers=CORS_HEADERS)

    msg = f"{order_id}|{payment_id}".encode()
    gen_signature = hmac.new(RAZORPAY_KEY_SECRET.encode(), msg, hashlib.sha256).hexdigest()

    if hmac.compare_digest(gen_signature, signature):
        return web.json_response({
            "success": True,
            "message": "Payment verified successfully",
            "order_id": order_id,
            "payment_id": payment_id
        }, headers=CORS_HEADERS)
    else:
        return web.json_response({
            "success": False,
            "error": "Payment signature verification failed"
        }, status=400, headers=CORS_HEADERS)


# ── INTERNAL CLIENT-OFFLOAD ENDPOINTS (Protected by x-internal-secret) ──
@routes.get("/internal/bot-chat-status")
async def internal_bot_chat_status(request):
    ok, err_resp = _verify_internal_secret(request)
    if not ok:
        return err_resp

    raw_user_id = request.query.get("user_id", "").strip()
    if not raw_user_id.isdigit():
        return web.json_response(
            {"error": "Valid numeric user_id query param is required"},
            status=400,
            headers=CORS_HEADERS,
        )
    user_id = int(raw_user_id)
    client = _ACTIVE_BOT_CLIENT
    if client is None:
        return web.json_response(
            {"error": "Bot client is still starting up"},
            status=503,
            headers=CORS_HEADERS,
        )

    bot_username = getattr(client, "username", "") or ""
    start_url = f"https://t.me/{bot_username}?start=ready" if bot_username else ""

    try:
        from pyrogram.enums import ChatAction
        await client.send_chat_action(chat_id=user_id, action=ChatAction.TYPING)
        return web.json_response(
            {
                "ready": True,
                "user_id": user_id,
                "bot_username": bot_username,
                "start_url": start_url,
            },
            headers=CORS_HEADERS,
        )
    except Exception as e:
        return web.json_response(
            {
                "ready": False,
                "user_id": user_id,
                "bot_username": bot_username,
                "start_url": start_url,
                "reason": type(e).__name__,
            },
            headers=CORS_HEADERS,
        )


@routes.post("/internal/copy-to-dm")
async def internal_copy_to_dm(request):
    ok, err_resp = _verify_internal_secret(request)
    if not ok:
        return err_resp

    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400, headers=CORS_HEADERS)

    try:
        user_id = int(data.get("user_id", 0))
        message_id = int(data.get("message_id", 0))
    except (TypeError, ValueError):
        return web.json_response(
            {"error": "Numeric user_id and message_id are required"},
            status=400,
            headers=CORS_HEADERS,
        )

    if user_id <= 0 or message_id <= 0:
        return web.json_response(
            {"error": "Positive user_id and message_id are required"},
            status=400,
            headers=CORS_HEADERS,
        )

    client = _ACTIVE_BOT_CLIENT
    if client is None:
        return web.json_response(
            {"error": "Bot client is still starting up"},
            status=503,
            headers=CORS_HEADERS,
        )

    from config import CHANNEL_ID, DM_VIDEO_TTL_SECONDS
    from database.dm_deletions import get_active_dm_copy, schedule_dm_deletion

    ttl_seconds = max(300, min(86400, int(data.get("ttl_seconds") or DM_VIDEO_TTL_SECONDS or 21600)))
    bot_username = getattr(client, "username", "") or ""
    start_url = f"https://t.me/{bot_username}?start=ready" if bot_username else ""

    match_tag = f"#EV-{message_id}"

    # Reuse existing unexpired DM copy (eliminates redundant copies & FloodWait risk!)
    existing = get_active_dm_copy(user_id, message_id, min_remaining_seconds=300)
    if existing:
        dm_msg_id, delete_at = existing
        return web.json_response(
            {
                "success": True,
                "dm_message_id": dm_msg_id,
                "lecture_msg_id": message_id,
                "match_tag": match_tag,
                "bot_username": bot_username,
                "expires_at": int(delete_at),
                "protected": True,
                "reused": True,
            },
            headers=CORS_HEADERS,
        )

    try:
        # Always enforce protect_content=True (blocks forwarding, saving, & Android screenshots in Telegram)
        # Include match_tag in caption so the user's own MTProto client finds its OWN local DM message ID
        # (Telegram private 1:1 DM message IDs differ between the bot's inbox and the user's inbox!).
        copied = await client.copy_message(
            chat_id=user_id,
            from_chat_id=CHANNEL_ID,
            message_id=message_id,
            caption=f"🎬 EduVault Lecture · {match_tag}",
            protect_content=True,
        )
        media_obj = getattr(copied, "video", None) or getattr(copied, "document", None)
        file_size = int(getattr(media_obj, "file_size", 0) or 0)
        delete_at = schedule_dm_deletion(
            chat_id=user_id,
            message_id=copied.id,
            ttl_seconds=ttl_seconds,
            lecture_msg_id=message_id,
        )
        return web.json_response(
            {
                "success": True,
                "dm_message_id": int(copied.id),
                "lecture_msg_id": message_id,
                "match_tag": match_tag,
                "file_size": file_size,
                "bot_username": bot_username,
                "expires_at": int(delete_at),
                "protected": True,
                "reused": False,
            },
            headers=CORS_HEADERS,
        )
    except Exception as e:
        err_name = type(e).__name__
        # FloodWait retry guidance
        retry_after = getattr(e, "value", None)
        if err_name == "FloodWait" and retry_after:
            return web.json_response(
                {"error": "rate_limited", "retry_after": int(retry_after)},
                status=429,
                headers=CORS_HEADERS,
            )
        # User hasn't started or blocked the transfer bot
        if err_name in ("PeerIdInvalid", "UserIsBlocked", "InputUserDeactivated"):
            return web.json_response(
                {
                    "error": "bot_chat_required",
                    "reason": err_name,
                    "start_url": start_url,
                    "bot_username": bot_username,
                },
                status=403,
                headers=CORS_HEADERS,
            )
        return web.json_response(
            {"error": err_name, "details": str(e)},
            status=500,
            headers=CORS_HEADERS,
        )

