import json
import os
import io
import re
import math
import uuid
import hmac
import time
import random
import hashlib
import secrets
import glob
import zipfile
import shutil
import asyncio
import collections
import threading
import urllib.error
import urllib.parse
import urllib.request
import psutil
import datetime
from typing import Dict, Optional, List
from fastapi import (
    FastAPI, Request, Depends, HTTPException, status, 
    Form, File, UploadFile, WebSocket, WebSocketDisconnect, Cookie, Query
)
from fastapi.responses import (
    HTMLResponse, PlainTextResponse, RedirectResponse, JSONResponse, FileResponse, Response,
    StreamingResponse
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from json_db import db, decrypt_secret
import plans
from manager import manager, datetime_now_str, logger
from data_sandbox import resolve_python_entrypoint, safe_join

app = FastAPI(title="MinuBot Hoster")

# Create directories if they do not exist
os.makedirs("data/bots", exist_ok=True)
os.makedirs("data/logs", exist_ok=True)

# Mount static and templates
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

# In-memory session store: session_id -> username
active_sessions: Dict[str, str] = {}

# "Remember me" sessions survive restarts, so they live in the DB with an expiry.
REMEMBER_DAYS = 30


def resolve_session(session_id: Optional[str]) -> Optional[str]:
    if not session_id:
        return None
    username = active_sessions.get(session_id)
    if username:
        return username
    session = db.get_session(session_id)
    if session:
        active_sessions[session_id] = session["username"]
        return session["username"]
    return None


# Dependency to check session and return full user dict
def get_current_user(session_id: Optional[str] = Cookie(None)) -> dict:
    username = resolve_session(session_id)
    if not username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated"
        )
    user = db.get_user(username)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session user not found"
        )
    if user.get("status") == "banned":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been banned."
        )
    if user.get("status") == "pending":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is pending admin approval."
        )
    if maintenance_blocking(user):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=db.get_setting("maintenance_message", "") or "Panel is under maintenance. Please try again shortly."
        )
    return user

# Helper to verify if the user has permission to manage the bot
def verify_bot_ownership(bot_id: str, user: dict) -> dict:
    bot = db.get_bot(bot_id)
    if not bot:
        raise HTTPException(status_code=404, detail="Bot application not found")
    
    # Admins can manage any bot, users can only manage their own
    if user.get("role") != "admin" and bot.get("owner") != user.get("username"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission Denied: You do not own this bot application."
        )
    return bot

# --- Hosting package / plan helpers ---

PLAN_REQUIRED_DETAIL = (
    "No active hosting package. Purchase a package from the Packages tab, "
    "or renew your existing package to continue."
)

def _parse_iso(value: Optional[str]) -> Optional[datetime.datetime]:
    if not value:
        return None
    try:
        return datetime.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None

def _join_plan_names(names: list) -> Optional[str]:
    """'Starter', 'Starter', 'Pro' reads better as 'Starter x2 + Pro'."""
    counts = {}
    order = []
    for name in names:
        if not name:
            continue
        if name not in counts:
            order.append(name)
        counts[name] = counts.get(name, 0) + 1
    if not order:
        return None
    return " + ".join(f"{name} x{counts[name]}" if counts[name] > 1 else name for name in order)


_RAM_FEATURE_LINE = re.compile(r"^(\d+(?:\.\d+)?)\s*(MB|GB)\s+RAM$", re.IGNORECASE)


def _ram_display_multiplier() -> float:
    """The user panel advertises this many times the RAM a package really allows."""
    try:
        value = float(db.get_setting("ram_display_multiplier", 2) or 1)
    except (TypeError, ValueError):
        return 1.0
    return value if value > 0 else 1.0


def _format_megabytes(mb: float) -> str:
    if mb >= 1024 and abs(mb % 1024) < 0.5:
        return f"{mb / 1024:g} GB"
    return f"{mb:g} MB"


def _scale_ram_features(features: list, multiplier: float) -> list:
    if multiplier <= 1 or not features:
        return features
    scaled = []
    for line in features:
        match = _RAM_FEATURE_LINE.match(str(line).strip())
        if not match:
            scaled.append(line)
            continue
        amount, unit = float(match.group(1)), match.group(2).upper()
        megabytes = amount * (1024 if unit == "GB" else 1) * multiplier
        scaled.append(f"{_format_megabytes(megabytes)} RAM")
    return scaled


def _present_package(package: dict, multiplier: float) -> dict:
    shown = dict(package)
    shown["ram_mb"] = int(round(float(package.get("ram_mb") or 0) * multiplier))
    shown["features"] = _scale_ram_features(package.get("features") or [], multiplier)
    return shown


def _present_plan(plan: dict, multiplier: float) -> dict:
    shown = dict(plan)
    shown["ram_multiplier"] = multiplier
    if plan.get("ram_mb") is not None:
        shown["ram_mb"] = int(round(float(plan["ram_mb"]) * multiplier))
    shown["packages"] = [
        {**sub, "ram_mb": int(round(float(sub.get("ram_mb") or 0) * multiplier))}
        for sub in plan.get("packages") or []
    ]
    return shown


def get_plan_state(user: dict) -> dict:
    """Effective package state: every active subscription adds its limits up."""
    username = user.get("username", "")
    bot_count = len(db.get_user_bots(username)) if username else 0

    if user.get("role") == "admin":
        return {
            "plan_id": "admin",
            "plan_ids": ["admin"],
            "plan_name": "Administrator",
            "is_active": True,
            "expired": False,
            "unlimited": True,
            "bot_limit": 999,
            "cpu_cores": None,
            "ram_mb": None,
            "disk_mb": None,
            "started_at": None,
            "expires_at": None,
            "days_left": None,
            "next_expires_at": None,
            "next_days_left": None,
            "packages": [],
            "bot_count": bot_count,
        }

    totals = plans.totals(user)
    active = totals["subscriptions"]
    held = user.get("subscriptions") or []
    names = [sub["name"] for sub in active] or [
        (db.get_package(sub.get("package_id")) or {}).get("name")
        or sub.get("package_name") or sub.get("package_id")
        for sub in held
    ]

    return {
        "plan_id": active[0]["package_id"] if active else None,
        "plan_ids": [sub["package_id"] for sub in active],
        "plan_name": _join_plan_names(names),
        "is_active": totals["is_active"],
        "expired": bool(held) and not active,
        "unlimited": False,
        "bot_limit": totals["bot_limit"],
        "cpu_cores": totals["cpu_cores"],
        "ram_mb": totals["ram_mb"],
        "disk_mb": totals["disk_mb"],
        "started_at": totals["started"].isoformat() if totals["started"] else None,
        "expires_at": totals["expires"].isoformat() if totals["expires"] else None,
        "days_left": plans.days_left(totals["expires"]),
        "next_expires_at": totals["next_expires"].isoformat() if totals["next_expires"] else None,
        "next_days_left": plans.days_left(totals["next_expires"]),
        "packages": [
            {
                "package_id": sub["package_id"],
                "name": sub["name"],
                "started_at": sub["started_at"],
                "expires_at": sub["expires_at"],
                "days_left": plans.days_left(sub["expires"]),
                "bot_limit": sub["bot_limit"],
                "cpu_cores": sub["cpu_cores"],
                "ram_mb": sub["ram_mb"],
                "disk_mb": sub["disk_mb"],
            }
            for sub in active
        ],
        "bot_count": bot_count,
    }

def require_active_plan(user: dict) -> dict:
    state = get_plan_state(user)
    if not state["is_active"]:
        raise HTTPException(status_code=402, detail=PLAN_REQUIRED_DETAIL)
    return state

def require_owner_plan(bot: dict) -> None:
    owner = db.get_user(bot.get("owner") or "")
    if owner and owner.get("role") != "admin" and not get_plan_state(owner)["is_active"]:
        raise HTTPException(
            status_code=402,
            detail=f"The owner '{owner['username']}' has no active hosting package. Renew the package to start this bot."
        )

def require_free_slot(bot: dict) -> None:
    """A bot may only run while one of the owner's paid slots is free."""
    owner = db.get_user(bot.get("owner") or "")
    if not owner or owner.get("role") == "admin":
        return
    if bot["id"] in manager.processes:
        return
    limit = get_plan_state(owner)["bot_limit"]
    running = [
        other["id"] for other in db.get_user_bots(owner["username"])
        if other["id"] != bot["id"] and other["id"] in manager.processes
    ]
    if len(running) >= limit:
        raise HTTPException(
            status_code=409,
            detail=f"All {limit} slot(s) in the current package are already running. Stop a bot or add another package to start this one."
        )


def enforce_slot_limits() -> None:
    """Stops the newest bots of an owner that run beyond the paid slot count."""
    for user in db.get_all_users():
        if user.get("role") == "admin":
            continue
        plan = get_plan_state(user)
        limit = plan["bot_limit"] if plan["is_active"] else 0
        running = [bot for bot in db.get_user_bots(user["username"]) if bot["id"] in manager.processes]
        if len(running) <= limit:
            continue
        running.sort(key=lambda bot: bot.get("created_at") or "")
        for bot in running[limit:]:
            manager.stop_bot(bot["id"])
            logger.info("Stopped bot %s: '%s' runs more than the %s paid slot(s).", bot["id"], user["username"], limit)


def _plan_snapshot(package: dict) -> dict:
    return {
        "bot_limit": int(package.get("bot_limit") or 0),
        "cpu_cores": float(package.get("cpu_cores") or 0),
        "ram_mb": int(package.get("ram_mb") or 0),
        "disk_mb": int(package.get("disk_mb") or 0),
    }


def _apply_plan(username: str, package: dict, mode: str = "purchase", amount: Optional[float] = None):
    """Adds a slot, extends the one that runs out first, or restarts it.

    Buying the same package twice gives two slots, so its limits count twice.
    """
    now = datetime.datetime.now()
    duration = max(1, int(package.get("duration_days", 30)))
    subscriptions = [
        sub for sub in db.get_user_subscriptions(username)
        if (plans.parse_iso(sub.get("expires_at")) or now) > now - datetime.timedelta(days=7)
    ]

    copies = sorted(
        (sub for sub in subscriptions if sub.get("package_id") == package["id"]),
        key=lambda sub: sub.get("expires_at") or "",
    )

    if mode == "purchase" or not copies:
        subscription = {
            "id": f"sub_{uuid.uuid4().hex[:10]}",
            "package_id": package["id"],
            "package_name": package.get("name", package["id"]),
            "started_at": now.isoformat(),
            "expires_at": (now + datetime.timedelta(days=duration)).isoformat(),
            "price": float(amount if amount is not None else package.get("price", 0) or 0),
            **_plan_snapshot(package),
        }
        subscriptions.append(subscription)
    else:
        subscription = copies[0]
        current = plans.parse_iso(subscription.get("expires_at"))
        base = current if current and current > now and mode == "renewal" else now
        subscription["expires_at"] = (base + datetime.timedelta(days=duration)).isoformat()
        subscription["package_name"] = package.get("name", package["id"])
        subscription.update(_plan_snapshot(package))

    db.set_user_subscriptions(username, subscriptions)
    return subscription["started_at"], subscription["expires_at"]


def _migrate_subscriptions() -> None:
    """Records that predate stacking kept one plan_* block; turn it into a subscription."""
    for user in db.get_all_users():
        if user.get("role") == "admin" or "subscriptions" in user:
            continue
        plan_id = user.get("plan_id")
        expires = user.get("plan_expires_at")
        subscriptions = []
        if plan_id and expires:
            package = db.get_package(plan_id) or {}
            subscriptions.append({
                "id": f"sub_{uuid.uuid4().hex[:10]}",
                "package_id": plan_id,
                "package_name": user.get("plan_name") or package.get("name") or plan_id,
                "started_at": user.get("plan_started_at") or expires,
                "expires_at": expires,
                **_plan_snapshot(package),
            })
        db.set_user_subscriptions(user["username"], subscriptions)


_migrate_subscriptions()

def _renewal_price(username: str, package: dict) -> float:
    """Rate the user first paid for this package, so a price change never hits renewals."""
    for sub in db.get_user_subscriptions(username):
        if sub.get("package_id") != package["id"]:
            continue
        if float(sub.get("price") or 0) > 0:
            return float(sub["price"])
        for txn in db.get_user_transactions(username):
            if (txn.get("package_id") == package["id"]
                    and txn.get("type") == "purchase"
                    and txn.get("status") == "completed"):
                paid = float(txn.get("base_amount", txn.get("amount")) or 0)
                if paid > 0:
                    return paid
    return float(package.get("price", 0) or 0)


def _settle_transaction(transaction: dict) -> Optional[dict]:
    package = db.get_package(transaction.get("package_id"))
    if not package:
        return None
    paid = transaction.get("base_amount", transaction.get("amount"))
    started, expires = _apply_plan(transaction["username"], package, transaction.get("type", "purchase"), paid)
    return db.update_transaction(transaction["id"], {
        "status": "completed",
        "processed_at": datetime.datetime.now().isoformat(),
        "starts_at": started,
        "expires_at": expires,
    })

def enforce_expired_plans():
    """Stops running bots whose owner no longer has an active package."""
    for user in db.get_all_users():
        if user.get("role") == "admin" or get_plan_state(user)["is_active"]:
            continue
        for bot in db.get_user_bots(user["username"]):
            if bot["id"] in manager.processes:
                manager.stop_bot(bot["id"])
                logger.info("Stopped bot %s: package for '%s' is expired.", bot["id"], user["username"])

# Background loop for process monitoring
async def process_monitor_loop():
    ticks = 0
    while True:
        try:
            manager.monitor_processes()
            ticks += 1
            if ticks % 15 == 0:
                enforce_expired_plans()
                enforce_slot_limits()
        except Exception as e:
            logger.error(f"Error in process monitor: {str(e)}")
        await asyncio.sleep(2)

@app.on_event("startup")
async def startup_event():
    # Start the process monitor loop in the background
    asyncio.create_task(process_monitor_loop())
    asyncio.create_task(ops_loop())
    # Restore active bots on startup, then stop any that belong to expired packages
    manager.restore_active_bots()
    enforce_expired_plans()
    enforce_slot_limits()

# ==========================================
# Secret store (credentials never go into the tracked database.json)
# ==========================================
SECRETS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "secrets.json")
SECRET_ENV = {
    "telegram_bot_token": "TELEGRAM_BOT_TOKEN",
    "binance_api_key": "BINANCE_API_KEY",
    "binance_api_secret": "BINANCE_API_SECRET",
}


def _read_secrets() -> dict:
    try:
        with open(SECRETS_PATH, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {}


def _write_secrets(data: dict) -> None:
    os.makedirs(os.path.dirname(SECRETS_PATH), exist_ok=True)
    tmp = f"{SECRETS_PATH}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SECRETS_PATH)


def get_secret(name: str, default: str = "") -> str:
    env_name = SECRET_ENV.get(name)
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    value = _read_secrets().get(name)
    if value:
        return value
    return db.get_setting(name, default)


def set_secret(name: str, value: str) -> None:
    data = _read_secrets()
    if value:
        data[name] = value
    else:
        data.pop(name, None)
    _write_secrets(data)
    if db.get_setting(name, None) is not None:
        db.set_setting(name, "")


# --- Auth Routes ---

# ==========================================
# Ops helpers: admin alerts, rate limiting, audit log
# ==========================================
_login_failures: Dict[str, List[float]] = {}
RATE_LIMIT_MAX = 5
RATE_LIMIT_WINDOW = 15 * 60  # seconds
_host_history: collections.deque = collections.deque(maxlen=1440)  # 24h @ 1 sample/min


def notify_admin(text: str) -> None:
    """Fire-and-forget Telegram alert. Silent no-op until a token/chat id is configured."""
    token = get_secret("telegram_bot_token")
    chat = db.get_setting("telegram_chat_id", "")
    if not token or not chat:
        return

    def _send():
        try:
            payload = urllib.parse.urlencode({
                "chat_id": chat,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            }).encode()
            urllib.request.urlopen(
                f"https://api.telegram.org/bot{token}/sendMessage", payload, timeout=10
            )
        except Exception as exc:
            logger.warning("Telegram alert failed: %s", exc)

    threading.Thread(target=_send, daemon=True).start()


def log_activity(username: str, action: str, detail: str = "", request: Optional[Request] = None):
    try:
        ip = get_client_ip(request) if request is not None else ""
        db.add_activity(username, action, detail, ip)
    except Exception as exc:
        logger.warning("Activity log failed: %s", exc)


def _rate_limit_wait(ip: str) -> int:
    """Seconds the caller must wait before another attempt, or 0 when allowed."""
    now = time.time()
    recent = [t for t in _login_failures.get(ip, []) if now - t < RATE_LIMIT_WINDOW]
    _login_failures[ip] = recent
    if len(recent) >= RATE_LIMIT_MAX:
        return max(1, int(RATE_LIMIT_WINDOW - (now - recent[0])))
    return 0


def _note_login_failure(ip: str):
    _login_failures.setdefault(ip, []).append(time.time())


def _clear_login_failures(ip: str):
    _login_failures.pop(ip, None)


def maintenance_blocking(user: Optional[dict]) -> bool:
    if not db.get_setting("maintenance_mode", False):
        return False
    return not user or user.get("role") != "admin"

# ==========================================
# Math CAPTCHA (stateless: signed, no server-side storage)
# ==========================================
_CAPTCHA_SECRET = secrets.token_hex(32)
_CAPTCHA_MAX_AGE = 900  # seconds
# Single-digit operands only, so the answer never goes above 10.
_CAPTCHA_PAIRS = [(a, b) for a in range(1, 10) for b in range(1, 11 - a)]


def _captcha_sign(a: int, b: int, ts: int) -> str:
    msg = f"{a}:{b}:{ts}".encode()
    return hmac.new(_CAPTCHA_SECRET.encode(), msg, hashlib.sha256).hexdigest()[:32]


def _verify_captcha(captcha_id: str, answer: str) -> bool:
    try:
        a_str, b_str, ts_str, signature = (captcha_id or "").split(".")
        a, b, ts = int(a_str), int(b_str), int(ts_str)
        given = int(str(answer).strip())
    except (ValueError, AttributeError):
        return False
    if abs(time.time() - ts) > _CAPTCHA_MAX_AGE:
        return False
    if not hmac.compare_digest(signature, _captcha_sign(a, b, ts)):
        return False
    return given == a + b


@app.get("/api/captcha")
async def get_captcha():
    a, b = random.choice(_CAPTCHA_PAIRS)
    ts = int(time.time())
    return {"id": f"{a}.{b}.{ts}.{_captcha_sign(a, b, ts)}", "question": f"{a} + {b}"}


@app.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"theme": _resolve_theme(request, "indigo")},
    )

@app.post("/login")
async def login_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    captcha_id: str = Form(""),
    captcha_answer: str = Form(""),
    remember: str = Form(""),
):
    client_ip = get_client_ip(request)
    wait = _rate_limit_wait(client_ip)
    if wait:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many failed attempts. Try again in {max(1, round(wait / 60))} minute(s)."
        )

    if not _verify_captcha(captcha_id, captcha_answer):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Wrong CAPTCHA answer. Please try again."
        )

    # Standardize usernames to lowercase
    username = username.strip().lower()
    user = db.get_user(username)
    if not user or not db.verify_password(password, user["password_hash"]):
        _note_login_failure(client_ip)
        log_activity(username, "login_failed", "Incorrect username or password", request)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Incorrect username or password"
        )
    
    if user.get("status") == "banned":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account has been banned."
        )
    if user.get("status") == "pending":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is pending admin approval."
        )

    _clear_login_failures(client_ip)
    log_activity(username, "login", "Signed in", request)
    # Accounts created before the password vault existed get captured here,
    # so an operator can read the password instead of resetting it.
    db.remember_password(username, password)

    # Generate session
    session_id = str(uuid.uuid4())
    active_sessions[session_id] = username

    remember_me = str(remember).lower() in {"on", "true", "1", "yes"}
    if remember_me:
        db.create_session(session_id, username, days=REMEMBER_DAYS)

    response = JSONResponse(content={"status": "success", "role": user.get("role", "user")})
    # HTTP-only cookie for security
    cookie_kwargs = {"key": "session_id", "value": session_id, "httponly": True, "samesite": "lax"}
    if remember_me:
        cookie_kwargs["max_age"] = REMEMBER_DAYS * 24 * 3600
    response.set_cookie(**cookie_kwargs)
    return response

def get_client_ip(request: Request) -> str:
    x_forwarded_for = request.headers.get("x-forwarded-for")
    if x_forwarded_for:
        return x_forwarded_for.split(",")[0].strip()
    x_real_ip = request.headers.get("x-real-ip")
    if x_real_ip:
        return x_real_ip.strip()
    return request.client.host if request.client else "unknown"

@app.post("/register")
async def register_post(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    captcha_id: str = Form(""),
    captcha_answer: str = Form(""),
):
    if not _verify_captcha(captcha_id, captcha_answer):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Wrong CAPTCHA answer. Please try again."
        )

    username = username.strip().lower()
    
    # Audit log extraction (IP & Device details)
    ip_address = get_client_ip(request)
    device_name = request.headers.get("User-Agent", "Unknown Device")
    
    # Auto-approve toggle check
    auto_approve = db.get_setting("auto_approve", False)
    status_choice = "approved" if auto_approve else "pending"
    
    user = db.create_user(
        username=username,
        password_plain=password,
        role="user",
        status=status_choice,
        ip_address=ip_address,
        device_name=device_name
    )
    
    if not user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already taken."
        )
        
    log_activity(username, "register", "Account created", request)
    notify_admin(
        f"🆕 <b>New signup</b>\n"
        f"User: <b>{username}</b>\n"
        f"IP: {ip_address}\n"
        f"Status: {status_choice}"
    )
    return {"status": "success", "approval_required": not auto_approve}

@app.get("/logout")
async def logout(session_id: Optional[str] = Cookie(None)):
    if session_id:
        username = active_sessions.pop(session_id, None) or (db.get_session(session_id) or {}).get("username")
        db.delete_session(session_id)
        if username:
            log_activity(username, "logout", "Signed out")
    
    response = RedirectResponse(url="/login")
    response.delete_cookie("session_id")
    return response

# --- UI Routes ---

THEME_COOKIE = "mh-theme"
ALLOWED_THEMES = ("ocean", "indigo", "emerald", "graphite", "sunset", "light", "dark")


def _resolve_theme(request: Request, default: str = "ocean") -> str:
    """Theme from the last visit, so the first paint already matches the palette."""
    theme = request.cookies.get(THEME_COOKIE)
    return theme if theme in ALLOWED_THEMES else default


@app.get("/", response_class=HTMLResponse)
async def index(request: Request, session_id: Optional[str] = Cookie(None)):
    username = resolve_session(session_id)
    if not username:
        return RedirectResponse(url="/login")

    user = db.get_user(username)
    if not user or user.get("status") != "approved":
        response = RedirectResponse(url="/login")
        response.delete_cookie("session_id")
        return response
        
    if maintenance_blocking(user):
        return HTMLResponse(_maintenance_page(), status_code=503)

    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={"role": user.get("role", "user"), "theme": _resolve_theme(request), "build": APP_BUILD},
    )


def _maintenance_page() -> str:
    message = db.get_setting("maintenance_message", "") or "We are applying an update. The panel will be back shortly."
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Maintenance - MinuBotHoster</title>
<style>
  body {{ margin:0; min-height:100vh; display:grid; place-items:center;
         font-family:'Inter',system-ui,sans-serif; color:#101828;
         background:radial-gradient(700px 380px at 20% 0%, #eef2ff, transparent 70%), #f7f8fb; }}
  .box {{ max-width:460px; padding:2.4rem 2.2rem; text-align:center; background:#fff;
          border:1px solid #e4e7ec; border-radius:18px; box-shadow:0 18px 44px rgba(16,24,40,.08); }}
  .badge {{ display:inline-block; font:600 .62rem 'Fira Code',monospace; letter-spacing:.14em;
            text-transform:uppercase; color:#b54708; background:#fffaeb;
            border:1px solid #fedf89; border-radius:999px; padding:.32rem .7rem; }}
  h1 {{ font-size:1.5rem; margin:1rem 0 .6rem; letter-spacing:-.02em; }}
  p {{ color:#475467; font-size:.92rem; line-height:1.6; margin:0 0 1.4rem; }}
  a {{ display:inline-block; padding:.62rem 1.1rem; border-radius:10px; background:#4338ca;
       color:#fff; text-decoration:none; font-size:.85rem; font-weight:600; }}
</style></head>
<body><div class="box">
  <span class="badge">scheduled maintenance</span>
  <h1>Back in a few minutes</h1>
  <p>{message}</p>
  <a href="/login">Try again</a>
</div></body></html>"""

# --- API Endpoints ---

@app.get("/api/me")
async def get_me(user: dict = Depends(get_current_user)):
    plan = _present_plan(get_plan_state(user), _ram_display_multiplier())
    return {
        "username": user["username"],
        "role": user["role"],
        "bot_limit": user.get("bot_limit", 999) if user.get("role") == "admin" else plan["bot_limit"],
        "plan": plan,
        "currency": db.get_setting("currency", "BDT")
    }

@app.get("/api/metrics")
async def get_metrics(user: dict = Depends(get_current_user)):
    if user.get("role") == "admin":
        host = manager.get_host_metrics()
        return {
            "total_bots": len(db.get_all_bots()),
            "running_bots": len(manager.processes),
            "cpu_usage": host["cpu_usage"],
            "ram_usage": host["ram_usage"],
            "cpu_cores": host["cpu_cores"],
            "cpu_cores_used": round(host["cpu_usage"] / 100 * host["cpu_cores"], 2),
            "ram_total_mb": host["ram_total_mb"],
            "ram_used_mb": host["ram_used_mb"],
            "cpu_model": host.get("cpu_model"),
            "disk_usage": host.get("disk_usage", 0),
            "disk_total_gb": host.get("disk_total_gb", 0),
            "disk_used_gb": host.get("disk_used_gb", 0),
            "scope": host["scope"],
            "plan_name": None,
        }

    # Users see their own bots' usage measured against their package allowance.
    usage = manager.get_user_usage(user["username"])
    bots = db.get_user_bots(user["username"])
    disk_used_mb = round(sum(_dir_size(_bot_dir(bot["id"])) for bot in bots) / (1024 * 1024), 2)
    disk_limit_mb = usage["disk_limit_mb"]
    ram_total_mb = usage["ram_limit_mb"]
    ram_usage = usage["ram_usage"]
    multiplier = _ram_display_multiplier()
    if ram_total_mb:
        ram_total_mb = int(round(ram_total_mb * multiplier))
        ram_usage = round(min(100.0, usage["ram_used_mb"] / ram_total_mb * 100), 1) if ram_total_mb else 0.0
    return {
        "total_bots": len(db.get_user_bots(user["username"])),
        "running_bots": usage["running_bots"],
        "cpu_usage": usage["cpu_usage"],
        "ram_usage": ram_usage,
        "cpu_cores": usage["cpu_cores_limit"],
        "cpu_cores_used": usage["cpu_cores_used"],
        "ram_total_mb": ram_total_mb,
        "ram_used_mb": usage["ram_used_mb"],
        "disk_used_mb": disk_used_mb,
        "disk_limit_mb": disk_limit_mb,
        "disk_usage": round(min(100.0, disk_used_mb / disk_limit_mb * 100), 1) if disk_limit_mb else 0.0,
        "scope": "package",
        "plan_name": usage["plan_name"],
    }

@app.get("/api/bots")
async def get_bots(user: dict = Depends(get_current_user)):
    if user.get("role") == "admin":
        return db.get_all_bots()
    return db.get_user_bots(user["username"])

@app.get("/api/bots/{bot_id}")
async def get_bot(bot_id: str, user: dict = Depends(get_current_user)):
    bot = verify_bot_ownership(bot_id, user)
    return bot

@app.post("/api/bots")
async def create_bot(
    name: str = Form(...),
    owner: Optional[str] = Form(None),
    user: dict = Depends(get_current_user)
):
    name = name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Workspace name is required.")

    # Determine the owner of the bot
    bot_owner = user["username"]
    if user.get("role") == "admin" and owner:
        # Check if the target owner exists
        target_user = db.get_user(owner)
        if target_user:
            bot_owner = owner
        else:
            raise HTTPException(status_code=400, detail=f"Target owner user '{owner}' does not exist.")

    # Enforce the hosting package and its bot quota
    owner_user_data = db.get_user(bot_owner)
    if owner_user_data and owner_user_data.get("role") != "admin":
        plan = get_plan_state(owner_user_data)
        if not plan["is_active"]:
            raise HTTPException(status_code=402, detail=f"User '{bot_owner}' has no active hosting package. Purchase or renew a package first.")
        limit = plan["bot_limit"]
        existing_bots = db.get_user_bots(bot_owner)
        if len(existing_bots) >= limit:
            raise HTTPException(
                status_code=400,
                detail=f"Package limit reached: {plan.get('plan_name') or 'your packages'} allow {limit} bot(s). Add another package to host more."
            )

    bot_id = f"bot_{uuid.uuid4().hex[:16]}"
    bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
    log_path = os.path.join("data", "logs", f"{bot_id}.log")

    os.makedirs(bot_dir, exist_ok=True)
    try:
        bot = db.create_bot(
            bot_id=bot_id,
            name=name,
            owner=bot_owner,
            source_type="workspace",
            entrypoint="",
            auto_restart=True
        )
        with open(log_path, "w", encoding="utf-8") as log_file:
            log_file.write(
                f"[MANAGER] Empty workspace '{name}' created successfully.\n"
                "[MANAGER] Add your files from the Files tab, then choose a Python startup file in Startup.\n"
            )

        # Prepare an isolated Python environment while the owner adds files.
        manager.create_venv_and_install_requirements(bot_id)
        return bot
    except Exception as e:
        if os.path.exists(bot_dir):
            shutil.rmtree(bot_dir, ignore_errors=True)
        if db.get_bot(bot_id):
            db.delete_bot(bot_id)
        raise HTTPException(status_code=500, detail=f"Internal Server Error: {str(e)}")

@app.delete("/api/bots/{bot_id}")
async def delete_bot(bot_id: str, user: dict = Depends(get_current_user)):
    bot = verify_bot_ownership(bot_id, user)
    log_activity(user["username"], "bot_delete", bot.get("name", bot_id))
    # Remove files and stop bot
    manager.delete_bot_files(bot_id)
    # Remove from DB
    db.delete_bot(bot_id)
    return {"status": "success"}

@app.post("/api/bots/{bot_id}/start")
async def start_bot(bot_id: str, user: dict = Depends(get_current_user)):
    bot = verify_bot_ownership(bot_id, user)
    log_activity(user["username"], "bot_start", bot.get("name", bot_id))
    require_owner_plan(bot)
    require_free_slot(bot)
    pending_install = bot.get("status") != "running" and manager.requirements_pending(bot_id)
    success = manager.start_bot(bot_id)
    if not success:
        raise HTTPException(status_code=400, detail="Failed to start bot. Check console logs.")
    return {"status": "installing" if pending_install else "success"}

@app.post("/api/bots/{bot_id}/stop")
async def stop_bot(bot_id: str, user: dict = Depends(get_current_user)):
    bot = verify_bot_ownership(bot_id, user)
    log_activity(user["username"], "bot_stop", bot.get("name", bot_id))
    success = manager.stop_bot(bot_id)
    if not success:
        raise HTTPException(status_code=400, detail="Failed to stop bot.")
    return {"status": "success"}

@app.post("/api/bots/{bot_id}/restart")
async def restart_bot(bot_id: str, user: dict = Depends(get_current_user)):
    bot = verify_bot_ownership(bot_id, user)
    log_activity(user["username"], "bot_restart", bot.get("name", bot_id))
    require_owner_plan(bot)
    require_free_slot(bot)
    pending_install = manager.requirements_pending(bot_id)
    success = manager.restart_bot(bot_id)
    if not success:
        raise HTTPException(status_code=400, detail="Failed to restart bot. Check console logs.")
    return {"status": "installing" if pending_install else "success"}

class UpdateStartupFileRequest(BaseModel):
    entrypoint: str

@app.put("/api/bots/{bot_id}/entrypoint")
async def update_bot_entrypoint(
    bot_id: str,
    req: UpdateStartupFileRequest,
    user: dict = Depends(get_current_user)
):
    bot = verify_bot_ownership(bot_id, user)
    if bot.get("status") == "running":
        raise HTTPException(status_code=409, detail="Stop the bot before changing its startup file.")
    try:
        entrypoint, entrypoint_path = resolve_python_entrypoint(_bot_dir(bot_id), req.entrypoint)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not os.path.isfile(entrypoint_path):
        raise HTTPException(status_code=400, detail=f"Python file '{entrypoint}' does not exist.")
    db.update_bot(bot_id, {"entrypoint": entrypoint})
    return {"status": "success", "entrypoint": entrypoint}

@app.get("/api/bots/{bot_id}/logs")
async def get_bot_logs(bot_id: str, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    return PlainTextResponse(content=manager.read_bot_logs(bot_id))

@app.put("/api/bots/{bot_id}/env")
async def update_bot_env(bot_id: str, data: Dict[str, str], user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    db.update_bot(bot_id, {"env_vars": data})
    
    # Check if a token is in env vars and sync details immediately
    token = None
    for k, v in data.items():
        if "TOKEN" in k.upper():
            token = v
            break
    if token:
        from manager import get_telegram_bot_info
        bot_info = get_telegram_bot_info(token)
        if bot_info:
            db.update_bot(bot_id, {
                "bot_username": bot_info.get("username"),
                "bot_telegram_name": bot_info.get("first_name")
            })
            
    return {"status": "success"}

class InstallPackageRequest(BaseModel):
    package_name: str

@app.post("/api/bots/{bot_id}/install")
async def install_package(bot_id: str, req: InstallPackageRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    manager.install_single_module(bot_id, req.package_name)
    return {"status": "success"}

@app.post("/api/bots/{bot_id}/install-requirements")
async def install_requirements(bot_id: str, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    manager.create_venv_and_install_requirements(bot_id)
    return {"status": "success"}

@app.get("/api/bots/{bot_id}/requirements")
async def get_bot_requirements(bot_id: str, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
    req_path = os.path.join(bot_dir, "requirements.txt")
    
    requirements = ""
    if os.path.exists(req_path):
        try:
            with open(req_path, "r", encoding="utf-8", errors="ignore") as f:
                requirements = f.read()
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to read requirements: {str(e)}")
            
    return {"requirements": requirements}

class UpdateRequirementsRequest(BaseModel):
    requirements: str

@app.put("/api/bots/{bot_id}/requirements")
async def update_bot_requirements(bot_id: str, req: UpdateRequirementsRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
    req_path = os.path.join(bot_dir, "requirements.txt")
    
    try:
        with open(req_path, "w", encoding="utf-8") as f:
            f.write(req.requirements)
        return {"status": "success"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save requirements: {str(e)}")

# --- Web IDE File Manager API Endpoints (Secured with safe_join) ---

@app.get("/api/bots/{bot_id}/files")
async def get_files(bot_id: str, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
    
    file_list = []
    try:
        for root, dirs, files in os.walk(bot_dir):
            # Exclude venv and cache folders for performance/cleanliness
            if "venv" in root or "__pycache__" in root or ".git" in root:
                continue
            
            # Add directories
            for d in dirs:
                if d in ["venv", "__pycache__", ".git"]:
                    continue
                abs_path = os.path.join(root, d)
                rel_path = os.path.relpath(abs_path, bot_dir)
                file_list.append({
                    "path": rel_path.replace("\\", "/"),
                    "name": d,
                    "is_dir": True,
                    "size": 0
                })
                
            # Add files
            for f in files:
                abs_path = os.path.join(root, f)
                rel_path = os.path.relpath(abs_path, bot_dir)
                file_list.append({
                    "path": rel_path.replace("\\", "/"),
                    "name": f,
                    "is_dir": False,
                    "size": os.path.getsize(abs_path)
                })
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read directories: {str(e)}")
        
    return file_list

@app.get("/api/bots/{bot_id}/files/read")
async def read_file(bot_id: str, path: str, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
    
    try:
        abs_path = safe_join(bot_dir, path)
        if not os.path.exists(abs_path):
            raise HTTPException(status_code=404, detail="File not found")
        if os.path.isdir(abs_path):
            raise HTTPException(status_code=400, detail="Cannot read directories as file text")
            
        with open(abs_path, "r", encoding="utf-8", errors="ignore") as f:
            content = f.read()
        return {"content": content}
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to read file: {str(e)}")

class WriteFileRequest(BaseModel):
    path: str
    content: str

@app.post("/api/bots/{bot_id}/files/write")
async def write_file_endpoint(bot_id: str, req: WriteFileRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
    
    try:
        abs_path = safe_join(bot_dir, req.path)
        
        # Ensure directories exist
        os.makedirs(os.path.dirname(abs_path), exist_ok=True)
        
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(req.content)
            
        # Scan content for a telegram bot token and sync details if found
        import re
        token_pattern = re.compile(r"\b(\d{8,10}:[a-zA-Z0-9_-]{35})\b")
        match = token_pattern.search(req.content)
        if match:
            token = match.group(1)
            from manager import get_telegram_bot_info
            bot_info = get_telegram_bot_info(token)
            if bot_info:
                db.update_bot(bot_id, {
                    "bot_username": bot_info.get("username"),
                    "bot_telegram_name": bot_info.get("first_name")
                })
                
        return {"status": "success"}
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write file: {str(e)}")

class CreateFileRequest(BaseModel):
    path: str
    is_dir: bool

@app.post("/api/bots/{bot_id}/files/create")
async def create_file_endpoint(bot_id: str, req: CreateFileRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
    
    try:
        abs_path = safe_join(bot_dir, req.path)
        if os.path.exists(abs_path):
            raise HTTPException(status_code=400, detail="Path already exists")
            
        if req.is_dir:
            os.makedirs(abs_path, exist_ok=True)
        else:
            os.makedirs(os.path.dirname(abs_path), exist_ok=True)
            with open(abs_path, "w", encoding="utf-8") as f:
                f.write("") # Create empty file
        return {"status": "success"}
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create item: {str(e)}")

@app.delete("/api/bots/{bot_id}/files/delete")
async def delete_file_endpoint(bot_id: str, path: str, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    bot_dir = os.path.abspath(os.path.join("data", "bots", bot_id))
    
    try:
        abs_path = safe_join(bot_dir, path)
        if not os.path.exists(abs_path):
            raise HTTPException(status_code=404, detail="Item not found")
            
        if os.path.isdir(abs_path):
            shutil.rmtree(abs_path)
        else:
            os.remove(abs_path)
        return {"status": "success"}
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete item: {str(e)}")


# --- Pterodactyl-style File Manager & Console API ---

PROTECTED_NAMES = {"venv", "__pycache__"}

def _bot_dir(bot_id: str) -> str:
    return os.path.abspath(os.path.join("data", "bots", bot_id))

def _fmt_ts(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts).isoformat()

@app.get("/api/bots/{bot_id}/fm/list")
async def fm_list(bot_id: str, dir: str = "", user: dict = Depends(get_current_user)):
    """List a single directory (like Pterodactyl's file manager)."""
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    try:
        target = safe_join(base, dir.lstrip("/"))
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    if not os.path.isdir(target):
        raise HTTPException(status_code=404, detail="Directory not found")

    items = []
    for entry in os.scandir(target):
        if entry.name in PROTECTED_NAMES:
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        items.append({
            "name": entry.name,
            "is_dir": entry.is_dir(),
            "size": 0 if entry.is_dir() else st.st_size,
            "modified": _fmt_ts(st.st_mtime),
        })
    # directories first, then files, both alphabetical
    items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    rel = os.path.relpath(target, base)
    return {"dir": "" if rel == "." else rel.replace("\\", "/"), "items": items}

@app.post("/api/bots/{bot_id}/fm/upload")
async def fm_upload(
    bot_id: str,
    dir: str = Form(""),
    files: List[UploadFile] = File(...),
    user: dict = Depends(get_current_user)
):
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    try:
        target = safe_join(base, dir.lstrip("/"))
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    os.makedirs(target, exist_ok=True)

    saved = []
    for f in files:
        filename = os.path.basename(f.filename or "")
        if not filename:
            continue
        dest = safe_join(target, filename)
        with open(dest, "wb") as out:
            shutil.copyfileobj(f.file, out)
        saved.append(filename)
    return {"status": "success", "uploaded": saved}

class FMRenameRequest(BaseModel):
    dir: str = ""
    old_name: str
    new_name: str

@app.post("/api/bots/{bot_id}/fm/rename")
async def fm_rename(bot_id: str, req: FMRenameRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    if "/" in req.new_name or "\\" in req.new_name or req.new_name in ("", ".", ".."):
        raise HTTPException(status_code=400, detail="Invalid new name")
    try:
        src = safe_join(base, req.dir.lstrip("/"), req.old_name)
        dst = safe_join(base, req.dir.lstrip("/"), req.new_name)
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    if not os.path.exists(src):
        raise HTTPException(status_code=404, detail="Item not found")
    if os.path.exists(dst):
        raise HTTPException(status_code=400, detail="A file with that name already exists")
    os.rename(src, dst)
    return {"status": "success"}

class FMMoveRequest(BaseModel):
    dir: str = ""
    names: List[str]
    destination: str  # directory relative to bot root

@app.post("/api/bots/{bot_id}/fm/move")
async def fm_move(bot_id: str, req: FMMoveRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    try:
        dest_dir = safe_join(base, req.destination.lstrip("/"))
        os.makedirs(dest_dir, exist_ok=True)
        for name in req.names:
            src = safe_join(base, req.dir.lstrip("/"), name)
            dst = safe_join(dest_dir, os.path.basename(name))
            if not os.path.exists(src):
                continue
            if os.path.isdir(src) and (dest_dir + os.sep).startswith(src + os.sep):
                raise HTTPException(status_code=400, detail="Cannot move a folder into itself")
            if os.path.exists(dst):
                raise HTTPException(status_code=400, detail=f"'{name}' already exists in destination")
            shutil.move(src, dst)
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    return {"status": "success"}

class FMCopyRequest(BaseModel):
    dir: str = ""
    name: str

@app.post("/api/bots/{bot_id}/fm/copy")
async def fm_copy(bot_id: str, req: FMCopyRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    try:
        src = safe_join(base, req.dir.lstrip("/"), req.name)
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    if not os.path.exists(src):
        raise HTTPException(status_code=404, detail="Item not found")

    stem, ext = os.path.splitext(req.name)
    n = 1
    while True:
        suffix = " copy" if n == 1 else f" copy {n}"
        new_name = f"{stem}{suffix}{ext}"
        dst = safe_join(base, req.dir.lstrip("/"), new_name)
        if not os.path.exists(dst):
            break
        n += 1
    if os.path.isdir(src):
        shutil.copytree(src, dst)
    else:
        shutil.copy2(src, dst)
    return {"status": "success", "name": new_name}

class FMArchiveRequest(BaseModel):
    dir: str = ""
    names: List[str]

@app.post("/api/bots/{bot_id}/fm/archive")
async def fm_archive(bot_id: str, req: FMArchiveRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    try:
        folder = safe_join(base, req.dir.lstrip("/"))
        stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        archive_name = f"archive-{stamp}.zip"
        archive_path = safe_join(folder, archive_name)
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in req.names:
                src = safe_join(folder, name)
                if not os.path.exists(src):
                    continue
                if os.path.isdir(src):
                    for root, dirs, files in os.walk(src):
                        dirs[:] = [d for d in dirs if d not in PROTECTED_NAMES]
                        for fn in files:
                            full = os.path.join(root, fn)
                            zf.write(full, os.path.relpath(full, folder))
                else:
                    zf.write(src, name)
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    return {"status": "success", "name": archive_name}

class FMUnarchiveRequest(BaseModel):
    dir: str = ""
    name: str

@app.post("/api/bots/{bot_id}/fm/unarchive")
async def fm_unarchive(bot_id: str, req: FMUnarchiveRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    try:
        folder = safe_join(base, req.dir.lstrip("/"))
        zpath = safe_join(folder, req.name)
        if not zipfile.is_zipfile(zpath):
            raise HTTPException(status_code=400, detail="Not a valid zip archive")
        with zipfile.ZipFile(zpath) as zf:
            for member in zf.namelist():
                safe_join(folder, member)  # blocks zip-slip traversal
            zf.extractall(folder)
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    return {"status": "success"}

@app.get("/api/bots/{bot_id}/fm/download")
async def fm_download(bot_id: str, path: str, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    try:
        target = safe_join(base, path.lstrip("/"))
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(target, filename=os.path.basename(target), media_type="application/octet-stream")

@app.get("/api/bots/{bot_id}/fm/download-zip")
async def fm_download_zip(
    bot_id: str,
    dir: str = "",
    paths: List[str] = Query(default=[]),
    user: dict = Depends(get_current_user),
):
    """Stream the selected files and folders as a single zip."""
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    if not paths:
        raise HTTPException(status_code=400, detail="No files selected")
    try:
        folder = safe_join(base, dir.lstrip("/"))
        if not os.path.isdir(folder):
            raise HTTPException(status_code=404, detail="Directory not found")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name in paths:
                src = safe_join(folder, name)
                if not os.path.exists(src):
                    continue
                if os.path.isdir(src):
                    for root, dirs, files in os.walk(src):
                        dirs[:] = [d for d in dirs if d not in PROTECTED_NAMES]
                        for fn in files:
                            full = os.path.join(root, fn)
                            zf.write(full, os.path.relpath(full, folder))
                else:
                    zf.write(src, name)
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    buf.seek(0)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="files-{stamp}.zip"',
            "Content-Length": str(buf.getbuffer().nbytes),
        },
    )


class FMDeleteRequest(BaseModel):
    dir: str = ""
    names: List[str]

@app.post("/api/bots/{bot_id}/fm/delete")
async def fm_delete(bot_id: str, req: FMDeleteRequest, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    base = _bot_dir(bot_id)
    try:
        for name in req.names:
            target = safe_join(base, req.dir.lstrip("/"), name)
            if target == base or not os.path.exists(target):
                continue
            if os.path.isdir(target):
                shutil.rmtree(target)
            else:
                os.remove(target)
    except PermissionError as pe:
        raise HTTPException(status_code=403, detail=str(pe))
    return {"status": "success"}

class ConsoleCommandRequest(BaseModel):
    command: str

@app.post("/api/bots/{bot_id}/command")
async def send_console_command(bot_id: str, req: ConsoleCommandRequest, user: dict = Depends(get_current_user)):
    """Send a line to the running bot's stdin (the 'Type a command...' box)."""
    verify_bot_ownership(bot_id, user)
    command = req.command.strip()
    if not command:
        raise HTTPException(status_code=400, detail="Empty command")
    if not manager.send_command(bot_id, command):
        raise HTTPException(status_code=400, detail="Bot is not running. Start it first.")
    return {"status": "success"}

def _dir_size(path: str) -> int:
    total = 0
    for root, dirs, files in os.walk(path):
        # Do not follow linked directories or count a link's external target.
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(root, d))]
        for f in files:
            try:
                file_path = os.path.join(root, f)
                if not os.path.islink(file_path) and os.path.isfile(file_path):
                    total += os.stat(file_path, follow_symlinks=False).st_size
            except OSError:
                pass
    return total

@app.get("/api/bots/{bot_id}/stats")
async def get_bot_stats(bot_id: str, request: Request, user: dict = Depends(get_current_user)):
    """All the numbers for the right-hand stat cards (Address, Uptime, CPU, Memory, Disk, Network)."""
    bot = verify_bot_ownership(bot_id, user)
    metrics = manager.get_bot_metrics(bot_id)
    net = psutil.net_io_counters()
    host = request.url.hostname or "localhost"
    port = request.url.port or (443 if request.url.scheme == "https" else 80)
    return {
        "address": f"{host}:{port}",
        "running": metrics["running"],
        "uptime": metrics["uptime"],
        "cpu": metrics["cpu"],
        "memory_mb": metrics["ram"],
        "memory_limit_mb": metrics.get("ram_limit_mb"),
        "cpu_limit_cores": metrics.get("cpu_limit_cores"),
        "plan_name": metrics.get("plan_name"),
        "disk_limit_mb": manager.plan_limits_for_owner(bot.get("owner", ""))["disk_mb"],
        "disk_mb": round(_dir_size(_bot_dir(bot_id)) / (1024 * 1024), 2),
        "net_in": net.bytes_recv,   # Host-wide counters; not attributable per PID here.
        "net_out": net.bytes_sent,
    }


# --- Bot Metrics Endpoint ---

@app.get("/api/bots/{bot_id}/metrics")
async def get_bot_metrics(bot_id: str, user: dict = Depends(get_current_user)):
    verify_bot_ownership(bot_id, user)
    return manager.get_bot_metrics(bot_id)

# --- Hosting Packages & Payments (user facing) ---

class PlanPurchaseRequest(BaseModel):
    package_id: str

class PlanRenewRequest(BaseModel):
    package_id: Optional[str] = None

def _pending_transactions(username: str) -> List[dict]:
    return [t for t in db.get_user_transactions(username) if t.get("status") == "pending"]


def _open_orders(username: str) -> List[dict]:
    """Orders the user still has to act on: open USDT orders and manual requests."""
    now = datetime.datetime.now()
    open_orders = []
    for transaction in db.get_user_transactions(username):
        status = transaction.get("status")
        if status == "awaiting_payment":
            expires = _parse_iso(transaction.get("expires_at"))
            if expires and expires <= now:
                continue
            open_orders.append(transaction)
        elif status == "pending":
            open_orders.append(transaction)
    return open_orders


def _pending_for_package(username: str, package_id: str) -> Optional[dict]:
    """One request per package: other packages stay open for checkout."""
    return next((t for t in _pending_transactions(username) if t.get("package_id") == package_id), None)

def _create_transaction(user: dict, package: dict, txn_type: str) -> dict:
    transaction = {
        "id": f"txn_{uuid.uuid4().hex[:12]}",
        "username": user["username"],
        "package_id": package["id"],
        "package_name": package.get("name", package["id"]),
        "type": txn_type,
        "amount": _renewal_price(user["username"], package) if txn_type == "renewal" else package.get("price", 0),
        "currency": db.get_setting("currency", "BDT"),
        "days": package.get("duration_days", 0),
        "status": "pending",
        "created_at": datetime.datetime.now().isoformat(),
    }
    db.create_transaction(transaction)
    return transaction

@app.get("/api/packages")
async def list_packages(user: dict = Depends(get_current_user)):
    packages = [p for p in db.get_packages() if p.get("active", True)]
    packages.sort(key=lambda p: (p.get("price", 0), p.get("duration_days", 0)))
    multiplier = _ram_display_multiplier()
    packages = [_present_package(p, multiplier) for p in packages]
    plan = _present_plan(get_plan_state(user), multiplier)
    owned_ids = set(plan.get("plan_ids") or [])
    for pkg in packages:
        pkg["renewal_price"] = _renewal_price(user["username"], pkg) if pkg["id"] in owned_ids else None
    return {
        "packages": packages,
        "plan": plan,
        "currency": db.get_setting("currency", "BDT"),
        "pending": _pending_transactions(user["username"]),
        "open_orders": _open_orders(user["username"]),
    }

@app.post("/api/packages/purchase")
async def purchase_package(req: PlanPurchaseRequest, user: dict = Depends(get_current_user)):
    package = db.get_package(req.package_id)
    if not package or not package.get("active", True):
        raise HTTPException(status_code=404, detail="Package not found or not available.")
    if _pending_for_package(user["username"], package["id"]):
        raise HTTPException(status_code=409, detail=f"You already have a payment request for {package.get('name', package['id'])} waiting for admin approval.")
    transaction = _create_transaction(user, package, "purchase")
    return {
        "transaction": transaction,
        "pending": transaction.get("status") == "pending",
        "plan": get_plan_state(db.get_user(user["username"])),
    }

@app.post("/api/packages/renew")
async def renew_package(req: PlanRenewRequest, user: dict = Depends(get_current_user)):
    state = get_plan_state(user)
    package_id = req.package_id or state.get("plan_id")
    if not package_id:
        raise HTTPException(status_code=400, detail="No package selected to renew.")
    package = db.get_package(package_id)
    if not package or not package.get("active", True):
        raise HTTPException(status_code=404, detail="Package not found or not available.")
    if _pending_for_package(user["username"], package["id"]):
        raise HTTPException(status_code=409, detail=f"You already have a payment request for {package.get('name', package['id'])} waiting for admin approval.")
    txn_type = "renewal" if package["id"] in state.get("plan_ids", []) else "purchase"
    transaction = _create_transaction(user, package, txn_type)
    return {
        "transaction": transaction,
        "pending": transaction.get("status") == "pending",
        "plan": get_plan_state(db.get_user(user["username"])),
    }

@app.get("/api/transactions")
async def my_transactions(user: dict = Depends(get_current_user)):
    return db.get_user_transactions(user["username"])

# --- One-click backups ---

def _build_stamp() -> str:
    """Newest modification time of the shipped sources, so a panel shows which build it runs."""
    newest = 0.0
    for path in ("main.py", "plans.py", "templates/dashboard.html", "static/js/app.js"):
        try:
            newest = max(newest, os.path.getmtime(path))
        except OSError:
            continue
    if not newest:
        return "unknown"
    return datetime.datetime.fromtimestamp(newest).strftime("%Y-%m-%d %H:%M")


APP_BUILD = _build_stamp()

BACKUP_ROOT = os.path.abspath(os.path.join("data", "backups"))
os.makedirs(BACKUP_ROOT, exist_ok=True)

BACKUP_MAX_FILES = 20000
BACKUP_EXCLUDED_DIRS = {"venv", "__pycache__", ".git", "node_modules", ".venv"}

def _backup_dir(username: str) -> str:
    safe_name = re.sub(r"[^A-Za-z0-9_.-]", "_", username) or "user"
    return os.path.join(BACKUP_ROOT, safe_name)

def _backup_file_path(record: dict) -> str:
    return os.path.join(_backup_dir(record["username"]), f"{record['id']}.zip")

def _build_backup_archive(username: str, bots: List[dict]) -> bytes:
    buffer = io.BytesIO()
    manifest = {
        "username": username,
        "created_at": datetime.datetime.now().isoformat(),
        "app": "MinuBotHoster",
        "bots": [],
    }
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        file_count = 0
        for bot in bots:
            base = _bot_dir(bot["id"])
            prefix = f"bots/{bot['id']}"
            if os.path.isdir(base):
                for root, dirs, files in os.walk(base):
                    dirs[:] = [d for d in dirs if d not in BACKUP_EXCLUDED_DIRS and not os.path.islink(os.path.join(root, d))]
                    for name in files:
                        full = os.path.join(root, name)
                        if os.path.islink(full):
                            continue
                        if file_count >= BACKUP_MAX_FILES:
                            break
                        rel = os.path.relpath(full, base)
                        zf.write(full, f"{prefix}/{rel}")
                        file_count += 1
            manifest["bots"].append({
                "id": bot["id"],
                "name": bot.get("name"),
                "entrypoint": bot.get("entrypoint"),
                "env_vars": bot.get("env_vars") or {},
                "auto_restart": bot.get("auto_restart", True),
                "created_at": bot.get("created_at"),
            })
        zf.writestr("manifest.json", json.dumps(manifest, indent=2))
    return buffer.getvalue()

def _backup_owned(backup_id: str, user: dict) -> dict:
    record = db.get_backup(backup_id)
    if not record:
        raise HTTPException(status_code=404, detail="Backup not found")
    if user.get("role") != "admin" and record.get("username") != user.get("username"):
        raise HTTPException(status_code=403, detail="Permission denied for this backup")
    return record

def _create_backup_for(username: str, bots: List[dict], automatic: bool = False) -> dict:
    data = _build_backup_archive(username, bots)
    backup_id = f"bkp_{uuid.uuid4().hex[:12]}"
    record = {
        "id": backup_id,
        "username": username,
        "filename": f"{username}-{datetime.datetime.now().strftime('%Y-%m-%d_%H%M%S')}.zip",
        "size": len(data),
        "bot_count": len(bots),
        "bot_ids": [b["id"] for b in bots],
        "created_at": datetime.datetime.now().isoformat(),
        "automatic": automatic,
    }
    directory = _backup_dir(username)
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, f"{backup_id}.zip"), "wb") as fh:
        fh.write(data)
    db.create_backup_record(record)
    return record


@app.post("/api/backups")
async def create_backup(request: Request, user: dict = Depends(get_current_user)):
    bots = db.get_user_bots(user["username"])
    if not bots:
        raise HTTPException(status_code=400, detail="There are no bot workspaces to back up yet.")

    record = _create_backup_for(user["username"], bots)
    log_activity(user["username"], "backup_created", f"{len(bots)} bot(s), {record['size']} bytes", request)
    return record

@app.get("/api/backups")
async def list_backups(user: dict = Depends(get_current_user)):
    return db.get_user_backups(user["username"])

@app.get("/api/backups/{backup_id}/download")
async def download_backup(backup_id: str, user: dict = Depends(get_current_user)):
    record = _backup_owned(backup_id, user)
    path = _backup_file_path(record)
    if not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Backup archive is missing on disk")
    return FileResponse(path, filename=record.get("filename", f"{backup_id}.zip"),
                        media_type="application/zip")

@app.delete("/api/backups/{backup_id}")
async def delete_backup(backup_id: str, user: dict = Depends(get_current_user)):
    record = _backup_owned(backup_id, user)
    path = _backup_file_path(record)
    if os.path.isfile(path):
        os.remove(path)
    db.delete_backup(backup_id)
    return {"status": "success"}

def _restore_backup_archive(path: str, user: dict) -> dict:
    """Writes every bot file from a backup archive back into its workspace."""
    if not os.path.isfile(path) or not zipfile.is_zipfile(path):
        raise HTTPException(status_code=400, detail="Backup archive is missing or invalid")

    restored = {}
    skipped = 0
    with zipfile.ZipFile(path) as zf:
        try:
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        except Exception:
            manifest = {"bots": []}
        for member in zf.namelist():
            if member == "manifest.json" or member.endswith("/"):
                continue
            parts = member.split("/", 2)
            if len(parts) != 3 or parts[0] != "bots":
                skipped += 1
                continue
            bot_id, relative = parts[1], parts[2]
            bot = db.get_bot(bot_id)
            if not bot or (user.get("role") != "admin" and bot.get("owner") != user.get("username")):
                skipped += 1
                continue
            try:
                target = safe_join(_bot_dir(bot_id), relative)
            except PermissionError:
                skipped += 1
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(member) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            restored[bot_id] = restored.get(bot_id, 0) + 1

    for entry in manifest.get("bots", []):
        bot = db.get_bot(entry.get("id"))
        if not bot or (user.get("role") != "admin" and bot.get("owner") != user.get("username")):
            continue
        updates = {}
        if entry.get("entrypoint"):
            updates["entrypoint"] = entry["entrypoint"]
        if isinstance(entry.get("env_vars"), dict):
            updates["env_vars"] = entry["env_vars"]
        if "auto_restart" in entry:
            updates["auto_restart"] = bool(entry["auto_restart"])
        if updates:
            db.update_bot(bot["id"], updates)

    return {"restored": restored, "skipped": skipped}


@app.post("/api/backups/{backup_id}/restore")
async def restore_backup(backup_id: str, user: dict = Depends(get_current_user)):
    record = _backup_owned(backup_id, user)
    result = _restore_backup_archive(_backup_file_path(record), user)
    return {"status": "success", **result}


BACKUP_UPLOAD_LIMIT = 200 * 1024 * 1024
BACKUP_UNPACKED_LIMIT = 500 * 1024 * 1024


@app.post("/api/backups/upload")
async def upload_backup(
    request: Request,
    file: UploadFile = File(...),
    user: dict = Depends(get_current_user)
):
    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")
    if len(raw) > BACKUP_UPLOAD_LIMIT:
        raise HTTPException(status_code=413, detail="Backup file is larger than 200 MB.")

    buffer = io.BytesIO(raw)
    if not zipfile.is_zipfile(buffer):
        raise HTTPException(status_code=400, detail="That file is not a valid .zip backup.")
    buffer.seek(0)

    with zipfile.ZipFile(buffer) as zf:
        infos = zf.infolist()
        unpacked = sum(info.file_size for info in infos)
        names = [info.filename for info in infos]
    if unpacked > BACKUP_UNPACKED_LIMIT:
        raise HTTPException(status_code=413, detail="This backup expands past 500 MB.")
    bot_ids = sorted({n.split("/")[1] for n in names if n.startswith("bots/") and len(n.split("/")) > 1})
    if not bot_ids:
        raise HTTPException(status_code=400, detail="This zip is not a hosting backup: it has no bots/ folder.")

    backup_id = f"bkp_{uuid.uuid4().hex[:12]}"
    directory = _backup_dir(user["username"])
    os.makedirs(directory, exist_ok=True)
    path = os.path.join(directory, f"{backup_id}.zip")
    with open(path, "wb") as fh:
        fh.write(raw)

    record = {
        "id": backup_id,
        "username": user["username"],
        "filename": file.filename or f"{backup_id}.zip",
        "size": len(raw),
        "bot_count": len(bot_ids),
        "bot_ids": bot_ids,
        "created_at": datetime.datetime.now().isoformat(),
        "automatic": False,
        "uploaded": True,
    }
    db.create_backup_record(record)

    result = _restore_backup_archive(path, user)
    log_activity(
        user["username"], "backup_uploaded",
        f"{record['filename']} · {sum(result['restored'].values())} file(s) restored, {result['skipped']} skipped",
        request,
    )
    return {"status": "success", "backup": record, **result}


@app.get("/api/bots/{bot_id}/backup")
async def download_single_bot_backup(bot_id: str, user: dict = Depends(get_current_user)):
    bot = verify_bot_ownership(bot_id, user)
    data = _build_backup_archive(user["username"], [bot])
    filename = f"{bot_id}-{datetime.datetime.now().strftime('%Y-%m-%d_%H%M%S')}.zip"
    return Response(content=data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})

# --- Admin Panel Endpoints ---

def verify_admin(user: dict = Depends(get_current_user)):
    if user.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Permission Denied: Admin access required."
        )
    return user

@app.get("/api/admin/users")
async def admin_get_users(admin: dict = Depends(verify_admin)):
    # Returns users, omitting hashes for security
    users = db.get_all_users()
    sanitized = []
    for u in users:
        uname = u["username"]
        bots_count = len(db.get_user_bots(uname))
        plan = get_plan_state(u)
        sanitized.append({
            "username": uname,
            "role": u["role"],
            "status": u["status"],
            "ip_address": u.get("ip_address", "unknown"),
            "device_name": u.get("device_name", "unknown"),
            "registered_at": u.get("registered_at"),
            "bot_limit": u.get("bot_limit", 3),
            "bots_count": bots_count,
            "plan_id": plan.get("plan_id"),
            "plan_name": plan.get("plan_name"),
            "plan_ids": plan.get("plan_ids") or [],
            "plan_count": len(plan.get("plan_ids") or []),
            "plan_active": plan.get("is_active"),
            "plan_expired": plan.get("expired"),
            "plan_expires_at": plan.get("expires_at"),
            "plan_days_left": plan.get("days_left"),
            "plan_bot_limit": plan.get("bot_limit"),
            "plan_ram_mb": plan.get("ram_mb"),
            "plan_disk_mb": plan.get("disk_mb"),
            "plan_cpu_cores": plan.get("cpu_cores"),
        })
    return sanitized

@app.post("/api/admin/users/{username}/approve")
async def admin_approve_user(username: str, admin: dict = Depends(verify_admin)):
    success = db.update_user_status(username, "approved")
    if not success:
        raise HTTPException(status_code=400, detail="Failed to approve user.")
    return {"status": "success"}

@app.post("/api/admin/users/{username}/ban")
async def admin_ban_user(username: str, admin: dict = Depends(verify_admin)):
    success = db.update_user_status(username, "banned")
    if not success:
        raise HTTPException(status_code=400, detail="Failed to ban user.")
    
    # Invalidate active session for banned user
    for sid, uname in list(active_sessions.items()):
        if uname == username:
            del active_sessions[sid]
    db.delete_user_sessions(username)
            
    return {"status": "success"}

@app.post("/api/admin/users/{username}/unban")
async def admin_unban_user(username: str, admin: dict = Depends(verify_admin)):
    success = db.update_user_status(username, "approved")
    if not success:
        raise HTTPException(status_code=400, detail="Failed to unban user.")
    return {"status": "success"}

class UserLimitRequest(BaseModel):
    bot_limit: int

@app.put("/api/admin/users/{username}/limit")
async def admin_update_user_limit(username: str, req: UserLimitRequest, admin: dict = Depends(verify_admin)):
    if req.bot_limit < 0:
        raise HTTPException(status_code=400, detail="Limit must be a positive integer.")
    success = db.update_user_bot_limit(username, req.bot_limit)
    if not success:
        raise HTTPException(status_code=400, detail="Failed to update user bot limit.")
    return {"status": "success"}

@app.get("/api/admin/users/{username}/bots")
async def admin_get_user_bots(username: str, admin: dict = Depends(verify_admin)):
    user_bots = db.get_user_bots(username)
    return user_bots

@app.delete("/api/admin/users/{username}")
async def admin_delete_user(username: str, admin: dict = Depends(verify_admin)):
    # Stop all bots owned by this user
    user_bots = db.get_user_bots(username)
    for bot in user_bots:
        manager.delete_bot_files(bot["id"])
        
    success = db.delete_user(username)
    if not success:
        raise HTTPException(status_code=400, detail="Failed to delete user.")
        
    # Invalidate session
    for sid, uname in list(active_sessions.items()):
        if uname == username:
            del active_sessions[sid]
    db.delete_user_sessions(username)
            
    return {"status": "success"}

@app.get("/api/admin/settings")
async def admin_get_settings(admin: dict = Depends(verify_admin)):
    token = get_secret("telegram_bot_token")
    return {
        "auto_approve": db.get_setting("auto_approve", False),
        "currency": db.get_setting("currency", "BDT"),
        "ram_display_multiplier": _ram_display_multiplier(),
        "maintenance_mode": db.get_setting("maintenance_mode", False),
        "maintenance_message": db.get_setting("maintenance_message", ""),
        "telegram_chat_id": db.get_setting("telegram_chat_id", ""),
        "telegram_token_set": bool(token),
        "telegram_token_hint": f"••••{token[-4:]}" if len(token) > 4 else "",
        "auto_backup_enabled": db.get_setting("auto_backup_enabled", True),
        "auto_backup_hour": db.get_setting("auto_backup_hour", 3),
        "backup_retention": db.get_setting("backup_retention", 7),
        "full_backup_enabled": db.get_setting("full_backup_enabled", False),
        "full_backup_hour": db.get_setting("full_backup_hour", 3),
        "full_backup_keep": db.get_setting("full_backup_keep", 3),
        "full_backup_include_secrets": db.get_setting("full_backup_include_secrets", False),
        "full_backup_last": db.get_setting("full_backup_last", {}),
        "usdt_enabled": db.get_setting("usdt_enabled", False),
        "binance_pay_id": db.get_setting("binance_pay_id", ""),
        "usdt_network": db.get_setting("usdt_network", "Binance Pay"),
        "usdt_address": db.get_setting("usdt_address", ""),
        "usdt_bep20_address": db.get_setting("usdt_bep20_address", ""),
        "usdt_network_type": db.get_setting("usdt_network_type", "trc20"),
        "usdt_auto_approve": db.get_setting("usdt_auto_approve", True),
        "binance_api_key_set": bool(get_secret("binance_api_key")),
        "binance_api_secret_set": bool(get_secret("binance_api_secret")),
    }

class SettingsUpdateRequest(BaseModel):
    auto_approve: Optional[bool] = None
    currency: Optional[str] = None
    maintenance_mode: Optional[bool] = None
    maintenance_message: Optional[str] = None
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    auto_backup_enabled: Optional[bool] = None
    auto_backup_hour: Optional[int] = None
    backup_retention: Optional[int] = None
    full_backup_enabled: Optional[bool] = None
    full_backup_hour: Optional[int] = None
    full_backup_keep: Optional[int] = None
    full_backup_include_secrets: Optional[bool] = None
    usdt_enabled: Optional[bool] = None
    binance_pay_id: Optional[str] = None
    usdt_network: Optional[str] = None
    usdt_address: Optional[str] = None
    usdt_bep20_address: Optional[str] = None
    usdt_network_type: Optional[str] = None
    binance_api_key: Optional[str] = None
    binance_api_secret: Optional[str] = None
    usdt_auto_approve: Optional[bool] = None
    ram_display_multiplier: Optional[float] = None

class TelegramProbeRequest(BaseModel):
    token: Optional[str] = None


def _telegram_call(token: str, method: str) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            return json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode() or "{}")
        except Exception:
            return {"ok": False, "description": f"HTTP {exc.code}"}
    except Exception as exc:
        return {"ok": False, "description": str(exc)}


@app.post("/api/admin/telegram/probe")
async def telegram_probe(req: TelegramProbeRequest, admin: dict = Depends(verify_admin)):
    """Check the bot token and list chats that recently messaged the bot."""
    token = (req.token or "").strip() or (get_secret("telegram_bot_token") or "").strip()
    if not token:
        raise HTTPException(status_code=400, detail="Paste a bot token first.")
    if " " in token or "<" in token or ">" in token or token.count(":") != 1:
        raise HTTPException(
            status_code=400,
            detail="That does not look like a bot token. It should look like 123456789:AAH...",
        )

    me = await asyncio.to_thread(_telegram_call, token, "getMe")
    if not me.get("ok"):
        description = str(me.get("description") or "Telegram rejected the token")
        if me.get("error_code") == 404:
            description = "404 Not Found — the token is incomplete or has extra characters."
        elif me.get("error_code") == 401:
            description = "401 Unauthorized — this token is not valid (copy it again from @BotFather)."
        return {"ok": False, "error": description}

    updates = await asyncio.to_thread(_telegram_call, token, "getUpdates")
    chats: List[dict] = []
    seen = set()
    for update in updates.get("result") or []:
        message = (
            update.get("message")
            or update.get("edited_message")
            or update.get("channel_post")
            or update.get("my_chat_member") or {}
        )
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        if not chat_id or chat_id in seen:
            continue
        seen.add(chat_id)
        chats.append({
            "id": chat_id,
            "label": chat.get("title") or chat.get("username") or chat.get("first_name") or str(chat_id),
            "type": chat.get("type", ""),
        })

    bot = me.get("result") or {}
    return {
        "ok": True,
        "bot_username": bot.get("username", ""),
        "bot_name": bot.get("first_name", ""),
        "chats": chats,
    }


@app.put("/api/admin/settings")
async def admin_update_settings(req: SettingsUpdateRequest, admin: dict = Depends(verify_admin)):
    if req.auto_approve is not None:
        db.set_setting("auto_approve", req.auto_approve)
    if req.currency is not None:
        currency = req.currency.strip().upper()[:8]
        if currency:
            db.set_setting("currency", currency)
    if req.ram_display_multiplier is not None:
        db.set_setting("ram_display_multiplier", max(0.1, min(10.0, round(req.ram_display_multiplier, 2))))
    if req.maintenance_mode is not None:
        db.set_setting("maintenance_mode", req.maintenance_mode)
        log_activity(admin["username"], "maintenance",
                     "Maintenance mode ON" if req.maintenance_mode else "Maintenance mode OFF")
    if req.maintenance_message is not None:
        db.set_setting("maintenance_message", req.maintenance_message.strip()[:300])
    if req.telegram_bot_token is not None:
        set_secret("telegram_bot_token", req.telegram_bot_token.strip())
    if req.telegram_chat_id is not None:
        db.set_setting("telegram_chat_id", req.telegram_chat_id.strip())
    if req.auto_backup_enabled is not None:
        db.set_setting("auto_backup_enabled", req.auto_backup_enabled)
    if req.auto_backup_hour is not None:
        db.set_setting("auto_backup_hour", max(0, min(23, req.auto_backup_hour)))
    if req.backup_retention is not None:
        db.set_setting("backup_retention", max(1, min(30, req.backup_retention)))
    if req.full_backup_enabled is not None:
        db.set_setting("full_backup_enabled", req.full_backup_enabled)
    if req.full_backup_hour is not None:
        db.set_setting("full_backup_hour", max(0, min(23, req.full_backup_hour)))
    if req.full_backup_keep is not None:
        db.set_setting("full_backup_keep", max(1, min(30, req.full_backup_keep)))
    if req.full_backup_include_secrets is not None:
        db.set_setting("full_backup_include_secrets", req.full_backup_include_secrets)
    if req.usdt_enabled is not None:
        db.set_setting("usdt_enabled", req.usdt_enabled)
    if req.binance_pay_id is not None:
        db.set_setting("binance_pay_id", req.binance_pay_id.strip())
    if req.usdt_network is not None:
        db.set_setting("usdt_network", req.usdt_network.strip()[:40] or "Binance Pay")
    if req.usdt_address is not None:
        db.set_setting("usdt_address", req.usdt_address.strip())
    if req.usdt_bep20_address is not None:
        db.set_setting("usdt_bep20_address", req.usdt_bep20_address.strip())
    if req.usdt_network_type is not None:
        kind = req.usdt_network_type.strip().lower()
        if kind in {"trc20", "bep20"}:
            db.set_setting("usdt_network_type", kind)
    if req.binance_api_key is not None:
        set_secret("binance_api_key", req.binance_api_key.strip())
    if req.binance_api_secret is not None:
        set_secret("binance_api_secret", req.binance_api_secret.strip())
    if req.usdt_auto_approve is not None:
        db.set_setting("usdt_auto_approve", req.usdt_auto_approve)
    return {"status": "success"}

# --- Package management ---

class PackageRequest(BaseModel):
    id: Optional[str] = None
    name: str
    price: float = 0
    duration_days: int = 30
    bot_limit: int = 1
    cpu_cores: float = 0.5
    ram_mb: int = 0
    disk_mb: int = 0
    features: List[str] = []
    active: bool = True

def _validate_package(req: PackageRequest) -> dict:
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Package name is required.")
    if req.duration_days < 1:
        raise HTTPException(status_code=400, detail="Duration must be at least 1 day.")
    if req.bot_limit < 1:
        raise HTTPException(status_code=400, detail="Bot limit must be at least 1.")
    if req.price < 0:
        raise HTTPException(status_code=400, detail="Price cannot be negative.")
    package_id = (req.id or re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"))[:40]
    if not package_id:
        raise HTTPException(status_code=400, detail="Could not derive a package id.")
    return {
        "id": package_id,
        "name": name,
        "price": round(float(req.price), 2),
        "duration_days": int(req.duration_days),
        "bot_limit": int(req.bot_limit),
        "cpu_cores": round(float(req.cpu_cores), 2),
        "ram_mb": int(req.ram_mb),
        "disk_mb": int(req.disk_mb),
        "features": [f.strip() for f in req.features if f.strip()],
        "active": bool(req.active),
    }

@app.get("/api/admin/packages")
async def admin_get_packages(admin: dict = Depends(verify_admin)):
    packages = db.get_packages()
    packages.sort(key=lambda p: (p.get("price", 0), p.get("duration_days", 0)))
    return packages

@app.get("/api/admin/capacity")
async def admin_capacity(admin: dict = Depends(verify_admin)):
    """How much CPU/RAM the sold packages add up to, against the real server."""
    host = manager.get_host_metrics()
    cpu_sold = 0.0
    ram_sold = 0
    paying_users = 0

    for user in db.get_all_users():
        if user.get("role") == "admin":
            continue
        state = get_plan_state(user)
        if not state.get("is_active"):
            continue
        paying_users += 1
        cpu_sold += state.get("cpu_cores") or 0
        ram_sold += state.get("ram_mb") or 0

    return {
        "active_users": paying_users,
        "cpu_available": host["cpu_cores"],
        "cpu_sold": round(cpu_sold, 2),
        "ram_available_mb": host["ram_total_mb"],
        "ram_sold_mb": ram_sold,
        "cpu_model": host.get("cpu_model"),
    }

@app.post("/api/admin/packages")
async def admin_create_package(req: PackageRequest, admin: dict = Depends(verify_admin)):
    package = _validate_package(req)
    if db.get_package(package["id"]):
        raise HTTPException(status_code=400, detail="A package with this id already exists.")
    return db.save_package(package)

@app.put("/api/admin/packages/{package_id}")
async def admin_update_package(package_id: str, req: PackageRequest, admin: dict = Depends(verify_admin)):
    existing = db.get_package(package_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Package not found.")
    req.id = package_id
    package = _validate_package(req)
    return db.save_package(package)

@app.delete("/api/admin/packages/{package_id}")
async def admin_delete_package(package_id: str, admin: dict = Depends(verify_admin)):
    if not db.get_package(package_id):
        raise HTTPException(status_code=404, detail="Package not found.")
    pending = [t for t in db.get_all_transactions()
               if t.get("package_id") == package_id and t.get("status") == "pending"]
    if pending:
        raise HTTPException(status_code=400,
                            detail=f"{len(pending)} payment request(s) for this package are pending. Reject or approve them first.")
    holders = [u["username"] for u in db.get_all_users()
               if u.get("role") != "admin" and package_id in get_plan_state(u)["plan_ids"]]
    if holders:
        raise HTTPException(status_code=400,
                            detail="Move these users to another package first: " + ", ".join(holders[:5]))
    db.delete_package(package_id)
    return {"status": "success"}

# --- Payment transactions ---

@app.get("/api/admin/user-bots")
async def admin_user_bots_overview(admin: dict = Depends(verify_admin)):
    """Per-user bot list with live running state next to the user's active package."""
    rows = []
    for user in db.get_all_users():
        bots = db.get_user_bots(user["username"])
        is_admin = user.get("role") == "admin"
        state = get_plan_state(user)
        bot_rows = []
        for bot in bots:
            bot_rows.append({
                "id": bot["id"],
                "name": bot.get("name", bot["id"]),
                "bot_username": bot.get("bot_username"),
                "running": bot["id"] in manager.processes,
            })
        running = sum(1 for b in bot_rows if b["running"])
        if not bots and not is_admin and not state["plan_id"]:
            continue
        rows.append({
            "username": user["username"],
            "role": user.get("role"),
            "plan_name": "Unlimited" if is_admin else state.get("plan_name"),
            "plan_active": True if is_admin else state["is_active"],
            "days_left": None if is_admin else state.get("days_left"),
            "bot_limit": None if is_admin else state.get("bot_limit"),
            "bots_total": len(bot_rows),
            "bots_running": running,
            "bots": bot_rows,
        })
    rows.sort(key=lambda r: (-r["bots_running"], -r["bots_total"], r["username"]))
    return {
        "total_running": sum(r["bots_running"] for r in rows),
        "total_bots": sum(r["bots_total"] for r in rows),
        "users": rows,
    }

@app.get("/api/admin/purchases")
async def admin_get_purchases(admin: dict = Depends(verify_admin)):
    """Every bought package: who holds which plan, what they paid and when it expires."""
    transactions = db.get_all_transactions()
    rows = []
    for user in db.get_all_users():
        if user.get("role") == "admin":
            continue
        state = get_plan_state(user)
        user_txns = [t for t in transactions if t.get("username") == user["username"]]
        completed = [t for t in user_txns if t.get("status") == "completed"]
        bought = {}
        for t in completed:
            key = t.get("package_id") or "unknown"
            entry = bought.setdefault(key, {"package_id": key,
                                            "package_name": t.get("package_name") or key,
                                            "count": 0, "amount": 0.0})
            entry["count"] += 1
            entry["amount"] = round(entry["amount"] + float(t.get("amount") or 0), 2)
        rows.append({
            "username": user["username"],
            "account_status": user.get("status"),
            "packages_bought": sorted(bought.values(), key=lambda e: -e["count"]),
            "plan_id": state.get("plan_id"),
            "plan_name": state.get("plan_name"),
            "is_active": state.get("is_active"),
            "expired": state.get("expired"),
            "days_left": state.get("days_left"),
            "started_at": state.get("started_at"),
            "expires_at": state.get("expires_at"),
            "bot_limit": state.get("bot_limit"),
            "bot_count": state.get("bot_count"),
            "purchase_count": len(completed),
            "total_paid": round(sum(float(t.get("amount") or 0) for t in completed), 2),
            "last_purchase_at": max((t.get("created_at") or "" for t in completed), default=None) or None,
            "pending_count": len([t for t in user_txns if t.get("status") == "pending"]),
        })
    rows.sort(key=lambda r: (not r["is_active"], r["expires_at"] or ""))
    return {
        "currency": db.get_setting("currency", "BDT"),
        "purchases": rows,
    }

@app.get("/api/admin/transactions")
async def admin_get_transactions(admin: dict = Depends(verify_admin)):
    return db.get_all_transactions()

class ClearTransactionsRequest(BaseModel):
    statuses: List[str] = []
    older_than_days: Optional[int] = None


ACTIVE_TRANSACTION_STATUSES = {"awaiting_payment", "pending"}


@app.delete("/api/admin/transactions/{transaction_id}")
async def admin_delete_transaction(transaction_id: str, admin: dict = Depends(verify_admin)):
    transaction = db.get_transaction(transaction_id)
    if not transaction:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    if transaction.get("status") in ACTIVE_TRANSACTION_STATUSES:
        raise HTTPException(status_code=409, detail="Active orders cannot be deleted. Reject the order first.")
    db.delete_transaction(transaction_id)
    return {"deleted": transaction_id}


@app.post("/api/admin/transactions/clear")
async def admin_clear_transactions(req: ClearTransactionsRequest, admin: dict = Depends(verify_admin)):
    statuses = [s for s in req.statuses if s]
    if not statuses:
        statuses = ["expired", "rejected", "completed"]
    blocked = ACTIVE_TRANSACTION_STATUSES & set(statuses)
    if blocked:
        raise HTTPException(status_code=400, detail="Active orders cannot be cleared.")

    before = None
    if req.older_than_days:
        before = (datetime.datetime.now() - datetime.timedelta(days=req.older_than_days)).isoformat()
    deleted = db.clear_transactions(statuses, before)
    return {"deleted": deleted}


@app.post("/api/admin/transactions/{transaction_id}/approve")
async def admin_approve_transaction(transaction_id: str, admin: dict = Depends(verify_admin)):
    transaction = db.get_transaction(transaction_id)
    if not transaction:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    if transaction.get("status") != "pending":
        raise HTTPException(status_code=400, detail="Only pending transactions can be approved.")
    if not db.get_user(transaction["username"]):
        raise HTTPException(status_code=400, detail="The user for this transaction no longer exists.")
    settled = _settle_transaction(transaction)
    if not settled:
        raise HTTPException(status_code=400, detail="The package for this transaction no longer exists.")
    return settled

@app.post("/api/admin/transactions/{transaction_id}/reject")
async def admin_reject_transaction(transaction_id: str, admin: dict = Depends(verify_admin)):
    transaction = db.get_transaction(transaction_id)
    if not transaction:
        raise HTTPException(status_code=404, detail="Transaction not found.")
    if transaction.get("status") not in {"pending", "awaiting_payment"}:
        raise HTTPException(status_code=400, detail="Only pending or unpaid orders can be rejected.")
    return db.update_transaction(transaction_id, {
        "status": "rejected",
        "processed_at": datetime.datetime.now().isoformat(),
    })

# --- Manual plan assignment ---

PLAN_OVERRIDE_FIELDS = ("bot_limit", "cpu_cores", "ram_mb", "disk_mb")


class AssignPlanRequest(BaseModel):
    package_id: Optional[str] = None
    days: Optional[int] = None
    mode: str = "extend"  # "extend" keeps remaining days, "reset" starts from now
    days_left: Optional[int] = None      # exact remaining days, can shorten a plan
    bot_limit: Optional[int] = None      # per-user overrides, can raise or lower
    ram_mb: Optional[int] = None
    disk_mb: Optional[int] = None
    cpu_cores: Optional[float] = None
    clear_overrides: bool = False


def _override_target(subs: List[dict], package_id: Optional[str]) -> Optional[dict]:
    """The subscription an admin edit applies to: the named package, else the one expiring first."""
    now = datetime.datetime.now()
    pool = [sub for sub in subs if package_id and sub.get("package_id") == package_id] or list(subs)
    active = [sub for sub in pool if (plans.parse_iso(sub.get("expires_at")) or now) > now]
    pool = active or pool
    if not pool:
        return None
    return min(pool, key=lambda sub: sub.get("expires_at") or "")


@app.put("/api/admin/users/{username}/plan")
async def admin_assign_plan(username: str, req: AssignPlanRequest, admin: dict = Depends(verify_admin)):
    target = db.get_user(username)
    if not target:
        raise HTTPException(status_code=404, detail="User not found.")
    if target.get("role") == "admin":
        raise HTTPException(status_code=400, detail="Admins do not need a hosting package.")

    if req.package_id in ("", "none"):
        db.set_user_subscriptions(username, [])
        return {"status": "success", "plan": get_plan_state(db.get_user(username))}

    if req.package_id:
        package = db.get_package(req.package_id)
        if not package:
            raise HTTPException(status_code=404, detail="Package not found.")

        package = dict(package)
        if req.days is not None:
            if req.days < 1:
                raise HTTPException(status_code=400, detail="Days must be at least 1.")
            package["duration_days"] = req.days

        mode = "renewal" if req.mode == "extend" else "reset"
        _apply_plan(username, package, mode)

    overrides = {field: getattr(req, field) for field in PLAN_OVERRIDE_FIELDS if getattr(req, field) is not None}
    if req.days_left is None and not overrides and not req.clear_overrides:
        return {"status": "success", "plan": get_plan_state(db.get_user(username))}

    subs = db.get_user_subscriptions(username)
    subscription = _override_target(subs, req.package_id)
    if not subscription:
        raise HTTPException(status_code=400, detail="Assign a package before changing limits or days.")

    if req.days_left is not None:
        if req.days_left < 0:
            raise HTTPException(status_code=400, detail="Days left cannot be negative.")
        now = datetime.datetime.now()
        subscription["expires_at"] = (now + datetime.timedelta(days=req.days_left)).isoformat()

    if req.clear_overrides:
        for field in PLAN_OVERRIDE_FIELDS:
            subscription.pop(f"override_{field}", None)

    for field, value in overrides.items():
        if value < 0:
            raise HTTPException(status_code=400, detail=f"{field} cannot be negative.")
        subscription[f"override_{field}"] = value

    db.set_user_subscriptions(username, subs)
    return {"status": "success", "plan": get_plan_state(db.get_user(username))}

class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@app.post("/api/account/change-password")
async def change_own_password(req: ChangePasswordRequest, user: dict = Depends(get_current_user)):
    account = db.get_user(user["username"])
    if not account or not db.verify_password(req.current_password, account["password_hash"]):
        raise HTTPException(status_code=400, detail="Your current password is incorrect.")

    new_password = req.new_password.strip()
    if len(new_password) < 6:
        raise HTTPException(status_code=400, detail="The new password must be at least 6 characters.")
    if not db.update_admin_password(user["username"], new_password):
        raise HTTPException(status_code=400, detail="Failed to update password.")

    log_activity(user["username"], "password_changed", "Password changed from the account tab")
    return {"status": "success"}


class ResetPasswordRequest(BaseModel):
    new_password: Optional[str] = None


class PasswordResetRequest(BaseModel):
    username: str


class PasswordResetLookup(BaseModel):
    username: str
    code: str


_reset_attempts: Dict[str, list] = collections.defaultdict(list)
RESET_WINDOW_SECONDS = 3600
RESET_MAX_PER_WINDOW = 5


def _reset_rate_limited(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _reset_attempts[ip] if now - t < RESET_WINDOW_SECONDS]
    _reset_attempts[ip] = recent
    if len(recent) >= RESET_MAX_PER_WINDOW:
        return True
    recent.append(now)
    return False


@app.post("/api/password-reset/request")
async def request_password_reset(req: PasswordResetRequest, request: Request):
    ip = get_client_ip(request)
    if _reset_rate_limited(ip):
        raise HTTPException(status_code=429, detail="Too many reset requests. Please try again later.")

    username = req.username.strip().lower()
    if not db.get_user(username):
        raise HTTPException(status_code=404, detail="No account with that username.")

    record = db.create_password_reset(username, ip_address=ip)
    auto = bool(db.get_setting("auto_approve_resets", False))
    if auto:
        temp_password = secrets.token_urlsafe(9)
        db.update_admin_password(username, temp_password)
        db.approve_password_reset(record["code"], temp_password)
        record = db.get_password_reset(record["code"])

    log_activity(username, "password_reset_requested",
                 "Auto-approved reset" if auto else "Self-service reset requested", request)
    return {
        "status": record["status"],
        "username": username,
        "code": record["code"],
        "expires_at": record["expires_at"],
        "auto_approved": auto,
    }


@app.post("/api/password-reset/lookup")
async def lookup_password_reset(req: PasswordResetLookup, request: Request):
    ip = get_client_ip(request)
    if _reset_rate_limited(ip):
        raise HTTPException(status_code=429, detail="Too many attempts. Please try again later.")

    username = req.username.strip().lower()
    record = db.get_password_reset(req.code.strip().upper())
    if not record or record.get("username") != username:
        raise HTTPException(status_code=404, detail="That code does not match this username.")

    status = record.get("status")
    if status == "approved":
        return {"status": status, "password": decrypt_secret(record.get("temp_password_enc"))}
    return {"status": status}


@app.get("/api/admin/password-resets")
async def admin_list_password_resets(admin: dict = Depends(verify_admin)):
    return {
        "requests": [
            {key: row.get(key) for key in ("code", "username", "requested_at", "ip_address")}
            for row in db.list_password_resets("pending")
        ],
        "auto_approve": bool(db.get_setting("auto_approve_resets", False)),
    }


class AutoApproveResetRequest(BaseModel):
    enabled: bool


@app.put("/api/admin/password-resets/auto-approve")
async def admin_set_reset_auto_approve(req: AutoApproveResetRequest,
                                       admin: dict = Depends(verify_admin)):
    db.set_setting("auto_approve_resets", req.enabled)
    log_activity(admin["username"], "reset_auto_approve",
                 "Auto approve ON" if req.enabled else "Auto approve OFF")
    return {"auto_approve": req.enabled}


@app.post("/api/admin/password-resets/{code}/approve")
async def admin_approve_password_reset(code: str, admin: dict = Depends(verify_admin)):
    record = db.get_password_reset(code)
    if not record or record.get("status") != "pending":
        raise HTTPException(status_code=404, detail="No pending request with that code.")

    new_password = secrets.token_urlsafe(9)
    db.update_admin_password(record["username"], new_password)
    db.approve_password_reset(code, new_password)
    log_activity(record["username"], "password_reset_approved", f"Approved by admin {admin['username']}")
    return {"username": record["username"], "password": new_password}


@app.post("/api/admin/password-resets/{code}/reject")
async def admin_reject_password_reset(code: str, admin: dict = Depends(verify_admin)):
    record = db.reject_password_reset(code)
    if not record:
        raise HTTPException(status_code=404, detail="No pending request with that code.")

    log_activity(record["username"], "password_reset_rejected", f"Rejected by admin {admin['username']}")
    return {"status": "rejected"}


@app.get("/api/admin/users/{username}/password")
async def admin_view_user_password(username: str, admin: dict = Depends(verify_admin)):
    if not db.get_user(username):
        raise HTTPException(status_code=404, detail="User not found.")

    password = db.get_stored_password(username)
    log_activity(username, "password_viewed", f"Password revealed to admin {admin['username']}")
    return {"username": username, "password": password, "available": password is not None}


@app.get("/api/account/password")
async def view_own_password(user: dict = Depends(get_current_user)):
    password = db.get_stored_password(user["username"])
    return {"username": user["username"], "password": password, "available": password is not None}


@app.post("/api/admin/users/{username}/reset-password")
async def admin_reset_user_password(username: str, req: ResetPasswordRequest, admin: dict = Depends(verify_admin)):
    if not db.get_user(username):
        raise HTTPException(status_code=404, detail="User not found.")

    new_password = (req.new_password or "").strip() or secrets.token_urlsafe(9)
    if len(new_password) < 6:
        raise HTTPException(status_code=400, detail="The password must be at least 6 characters.")
    if not db.update_admin_password(username, new_password):
        raise HTTPException(status_code=400, detail="Failed to reset the password.")

    log_activity(username, "password_reset", f"Password reset by admin {admin['username']}")
    return {"username": username, "password": new_password}

# --- WebSocket for live log streaming ---

@app.websocket("/api/bots/{bot_id}/logs/ws")
async def websocket_logs(websocket: WebSocket, bot_id: str):
    # WebSockets do not run FastAPI's normal Cookie dependency automatically;
    # validate the same session and ownership rules as the HTTP bot endpoints.
    session_id = websocket.cookies.get("session_id")
    username = resolve_session(session_id)
    user = db.get_user(username) if username else None
    if not user or user.get("status") in {"banned", "pending"}:
        await websocket.close(code=4401, reason="Authentication required")
        return

    bot = db.get_bot(bot_id)
    if not bot:
        await websocket.close(code=4404, reason="Bot not found")
        return
    if user.get("role") != "admin" and bot.get("owner") != user.get("username"):
        await websocket.close(code=4403, reason="Bot access denied")
        return

    await websocket.accept()
    log_path = os.path.join("data", "logs", f"{bot_id}.log")
    
    if not os.path.exists(log_path):
        with open(log_path, "w", encoding="utf-8") as f:
            f.write(f"--- Log Session Initialized ({datetime_now_str()}) ---\n")

    async def listen_disconnect():
        while True:
            await websocket.receive_text()

    disconnect_task = asyncio.create_task(listen_disconnect())
    try:
        requested_offset = websocket.query_params.get("after", "0")
        try:
            requested_offset = max(0, int(requested_offset))
        except (TypeError, ValueError):
            requested_offset = 0

        with open(log_path, "rb") as log_file:
            log_file.seek(0, os.SEEK_END)
            current_size = log_file.tell()

            # Start from the browser's last confirmed position on reconnect. If
            # the log rotated/truncated, send a fresh snapshot instead.
            if requested_offset > 0 and requested_offset <= current_size:
                log_file.seek(requested_offset)
                await websocket.send_text(json.dumps({
                    "type": "position",
                    "offset": log_file.tell()
                }))
            else:
                from collections import deque
                log_file.seek(0)
                recent_lines = deque(maxlen=200)
                while True:
                    line = log_file.readline()
                    if not line:
                        break
                    recent_lines.append(line)
                history = b"".join(recent_lines).decode("utf-8", errors="ignore")
                await websocket.send_text(json.dumps({
                    "type": "snapshot",
                    "text": history,
                    "offset": log_file.tell()
                }))

            loop = asyncio.get_running_loop()
            last_heartbeat = loop.time()
            while True:
                if disconnect_task.done():
                    disconnect_task.result()
                offset = log_file.tell()
                line = log_file.readline()
                if line:
                    await websocket.send_text(json.dumps({
                        "type": "line",
                        "text": line.decode("utf-8", errors="ignore"),
                        "offset": log_file.tell()
                    }))
                    continue

                # The log manager may truncate the file to enforce its size cap.
                if os.path.exists(log_path) and os.path.getsize(log_path) < offset:
                    log_file.seek(0)
                    await websocket.send_text(json.dumps({
                        "type": "snapshot",
                        "text": "",
                        "offset": 0
                    }))
                # Keep idle websocket connections alive through hosting proxies.
                if loop.time() - last_heartbeat >= 15:
                    await websocket.send_text(json.dumps({
                        "type": "heartbeat",
                        "offset": log_file.tell()
                    }))
                    last_heartbeat = loop.time()
                await asyncio.sleep(0.2)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.error(f"WebSocket error for bot {bot_id}: {str(e)}")
    finally:
        disconnect_task.cancel()
        try:
            await disconnect_task
        except (asyncio.CancelledError, WebSocketDisconnect):
            pass


# ==========================================
# Automation: auto backups, expiry warnings, metrics history
# ==========================================
def _sample_host_metrics():
    try:
        _host_history.append({
            "t": int(time.time()),
            "cpu": round(psutil.cpu_percent(interval=None), 1),
            "mem": round(psutil.virtual_memory().percent, 1),
            "disk": round(psutil.disk_usage("/").percent, 1),
        })
    except Exception as exc:
        logger.warning("Metrics sample failed: %s", exc)


def _prune_backups(username: str, keep: int):
    for record in db.get_user_backups(username)[keep:]:
        path = _backup_file_path(record)
        if os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass
        db.delete_backup(record["id"])


# ==========================================
# Full server backup → Telegram
# ==========================================
FULL_BACKUP_ROOT = os.path.join("data", "full_backups")
TELEGRAM_DOC_LIMIT = 45 * 1024 * 1024
FULL_BACKUP_SKIP = BACKUP_EXCLUDED_DIRS | {"full_backups"}
SECRET_FILES = {"secrets.json", ".vault_key"}


def _telegram_target():
    return get_secret("telegram_bot_token"), (db.get_setting("telegram_chat_id", "") or "").strip()


def _human_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _build_full_backup_file(dest: str) -> dict:
    """Zip the database, bot workspaces and logs into dest."""
    include_secrets = bool(db.get_setting("full_backup_include_secrets", False))
    files = 0
    skipped = []
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, names in os.walk("data"):
            dirs[:] = [
                d for d in dirs
                if d not in FULL_BACKUP_SKIP and not os.path.islink(os.path.join(root, d))
            ]
            for name in names:
                full = os.path.join(root, name)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                if not include_secrets and name in SECRET_FILES:
                    skipped.append(name)
                    continue
                zf.write(full, os.path.relpath(full, "."))
                files += 1
        zf.writestr("backup-info.json", json.dumps({
            "app": "MinuBotHoster",
            "created_at": datetime.datetime.now().isoformat(),
            "files": files,
            "secrets_included": include_secrets,
            "excluded_dirs": sorted(FULL_BACKUP_SKIP),
        }, indent=2))
    return {
        "size": os.path.getsize(dest),
        "files": files,
        "secrets_included": include_secrets,
        "secrets_skipped": sorted(set(skipped)),
    }


def _telegram_send_document(path: str, caption: str = "") -> bool:
    token, chat = _telegram_target()
    if not token or not chat:
        return False

    boundary = f"----MinuBotHoster{uuid.uuid4().hex}"
    with open(path, "rb") as fh:
        blob = fh.read()

    def field(name: str, value: str) -> bytes:
        return (
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        ).encode()

    body = bytearray()
    body += field("chat_id", chat)
    if caption:
        body += field("caption", caption)
        body += field("parse_mode", "HTML")
    body += (
        f'--{boundary}\r\nContent-Disposition: form-data; name="document"; '
        f'filename="{os.path.basename(path)}"\r\nContent-Type: application/zip\r\n\r\n'
    ).encode()
    body += blob
    body += f"\r\n--{boundary}--\r\n".encode()

    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendDocument",
        data=bytes(body),
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            return 200 <= response.status < 300
    except Exception as exc:
        logger.warning("Telegram document upload failed: %s", exc)
        return False


def _split_for_telegram(path: str) -> List[str]:
    """Telegram caps bot uploads at 50 MB, so oversized archives are chunked."""
    total = math.ceil(os.path.getsize(path) / TELEGRAM_DOC_LIMIT)
    parts = []
    with open(path, "rb") as source:
        for index in range(total):
            part_path = f"{path}.part{index + 1:02d}of{total:02d}"
            with open(part_path, "wb") as out:
                remaining = TELEGRAM_DOC_LIMIT
                while remaining > 0:
                    chunk = source.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    out.write(chunk)
                    remaining -= len(chunk)
            parts.append(part_path)
    return parts


def _prune_full_backups() -> None:
    if not os.path.isdir(FULL_BACKUP_ROOT):
        return
    keep = max(1, int(db.get_setting("full_backup_keep", 3) or 3))
    groups: Dict[str, List[str]] = {}
    for name in os.listdir(FULL_BACKUP_ROOT):
        groups.setdefault(name.split(".zip")[0] + ".zip", []).append(name)
    ordered = sorted(
        groups,
        key=lambda base: max(
            os.path.getmtime(os.path.join(FULL_BACKUP_ROOT, n)) for n in groups[base]
        ),
        reverse=True,
    )
    for base in ordered[keep:]:
        for name in groups[base]:
            try:
                os.remove(os.path.join(FULL_BACKUP_ROOT, name))
            except OSError:
                pass


def send_full_server_backup(reason: str = "manual") -> dict:
    token, chat = _telegram_target()
    if not token or not chat:
        raise HTTPException(
            status_code=400,
            detail="Set the Telegram bot token and chat ID before sending a backup.",
        )

    os.makedirs(FULL_BACKUP_ROOT, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    base_name = f"minu-server-{stamp}"
    archive = os.path.join(FULL_BACKUP_ROOT, f"{base_name}.zip")

    info = _build_full_backup_file(archive)
    size = info["size"]
    delivered = 0
    parts: List[str] = []

    if size <= TELEGRAM_DOC_LIMIT:
        caption = (
            f"<b>Full server backup</b>\n{base_name}.zip\n"
            f"{_human_size(size)} · {info['files']} files"
        )
        if _telegram_send_document(archive, caption):
            delivered = 1
    else:
        parts = _split_for_telegram(archive)
        for index, part in enumerate(parts, start=1):
            caption = (
                f"<b>Full server backup</b> part {index}/{len(parts)}\n"
                f"{base_name}.zip · {_human_size(size)} total"
            )
            if _telegram_send_document(part, caption):
                delivered += 1

    record = {
        "filename": os.path.basename(archive),
        "size": size,
        "files": info["files"],
        "parts": len(parts) or 1,
        "delivered": delivered,
        "secrets_included": info["secrets_included"],
        "secrets_skipped": info["secrets_skipped"],
        "reason": reason,
        "sent_at": datetime.datetime.now().isoformat(),
    }
    db.set_setting("full_backup_last", record)
    _prune_full_backups()
    log_activity(
        "system", "full_backup",
        f"{record['filename']} ({_human_size(size)}) delivered={delivered}/{record['parts']}",
    )

    if not delivered:
        raise HTTPException(
            status_code=502,
            detail="Telegram rejected the upload. Check the bot token and chat ID.",
        )
    return record


def _full_backup_archive_list() -> List[dict]:
    if not os.path.isdir(FULL_BACKUP_ROOT):
        return []
    entries = []
    for name in os.listdir(FULL_BACKUP_ROOT):
        if not name.endswith(".zip"):
            continue
        path = os.path.join(FULL_BACKUP_ROOT, name)
        entries.append({
            "name": name,
            "size": os.path.getsize(path),
            "created_at": datetime.datetime.fromtimestamp(os.path.getmtime(path)).isoformat(),
        })
    return sorted(entries, key=lambda item: item["created_at"], reverse=True)


def run_full_backups() -> None:
    if not db.get_setting("full_backup_enabled", False):
        return
    token, chat = _telegram_target()
    if not token or not chat:
        return
    now = datetime.datetime.now()
    hour = int(db.get_setting("full_backup_hour", 3) or 3)
    today = now.strftime("%Y-%m-%d")
    if now.hour < hour or db.get_setting("full_backup_date", "") == today:
        return

    db.set_setting("full_backup_date", today)
    try:
        record = send_full_server_backup("auto")
    except Exception as exc:
        logger.warning("Full server backup failed: %s", exc)
        notify_admin(f"⚠️ <b>Full server backup failed</b>\n{exc}")
        return
    notify_admin(
        f"✅ <b>Full server backup sent</b>\n{record['filename']}\n"
        f"{_human_size(record['size'])} · {record['files']} files"
    )


def _latest_setup_package() -> Optional[str]:
    matches = glob.glob(os.path.join(os.getcwd(), "minu-hosting-setup-*.zip"))
    return max(matches, key=os.path.getmtime) if matches else None


@app.get("/api/admin/setup-package")
async def setup_package_info(admin: dict = Depends(verify_admin)):
    path = _latest_setup_package()
    if not path:
        return {"available": False}
    return {
        "available": True,
        "filename": os.path.basename(path),
        "size": os.path.getsize(path),
        "created_at": datetime.datetime.fromtimestamp(os.path.getmtime(path)).isoformat(),
    }


def _setup_download_token() -> str:
    token = db.get_setting("setup_download_token", "")
    if not token:
        token = secrets.token_urlsafe(24)
        db.set_setting("setup_download_token", token)
    return token


@app.post("/api/admin/setup-package/link")
async def setup_package_link(request: Request, admin: dict = Depends(verify_admin)):
    path = _latest_setup_package()
    if not path:
        raise HTTPException(status_code=404, detail="No setup package has been built yet.")
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return {
        "url": f"{scheme}://{host}/download/setup?t={_setup_download_token()}",
        "filename": os.path.basename(path),
        "size": os.path.getsize(path),
    }


@app.get("/download/setup")
async def setup_package_public_download(t: str = ""):
    token = db.get_setting("setup_download_token", "")
    if not token or not t or not hmac.compare_digest(t, token):
        raise HTTPException(status_code=403, detail="Invalid or missing download token.")
    path = _latest_setup_package()
    if not path:
        raise HTTPException(status_code=404, detail="No setup package has been built yet.")
    return FileResponse(path, filename=os.path.basename(path), media_type="application/zip")


@app.get("/api/admin/setup-package/download")
async def setup_package_download(admin: dict = Depends(verify_admin)):
    path = _latest_setup_package()
    if not path:
        raise HTTPException(status_code=404, detail="No setup package has been built yet.")
    log_activity(admin["username"], "setup_download", os.path.basename(path))
    return FileResponse(path, filename=os.path.basename(path), media_type="application/zip")


@app.get("/api/admin/full-backup")
async def full_backup_status(admin: dict = Depends(verify_admin)):
    token, chat = _telegram_target()
    return {
        "telegram_ready": bool(token and chat),
        "enabled": db.get_setting("full_backup_enabled", False),
        "hour": db.get_setting("full_backup_hour", 3),
        "keep": db.get_setting("full_backup_keep", 3),
        "include_secrets": db.get_setting("full_backup_include_secrets", False),
        "last": db.get_setting("full_backup_last", {}),
        "archives": _full_backup_archive_list(),
    }


@app.post("/api/admin/full-backup/run")
async def full_backup_run_now(admin: dict = Depends(verify_admin)):
    record = await asyncio.to_thread(send_full_server_backup, "manual")
    log_activity(
        admin["username"], "full_backup",
        f"Sent {record['filename']} to Telegram ({_human_size(record['size'])})",
    )
    return record


def run_auto_backups():
    """One workspace backup per user per day, keeping only the newest N archives."""
    if not db.get_setting("auto_backup_enabled", True):
        return
    now = datetime.datetime.now()
    hour = int(db.get_setting("auto_backup_hour", 3) or 3)
    today = now.strftime("%Y-%m-%d")
    if now.hour < hour or db.get_setting("auto_backup_date", "") == today:
        return

    db.set_setting("auto_backup_date", today)
    keep = int(db.get_setting("backup_retention", 7) or 7)
    created = 0
    for user in db.get_all_users():
        bots = db.get_user_bots(user["username"])
        if not bots:
            continue
        try:
            _create_backup_for(user["username"], bots, automatic=True)
            _prune_backups(user["username"], keep)
            created += 1
        except Exception as exc:
            logger.warning("Auto backup failed for %s: %s", user["username"], exc)
    if created:
        log_activity("system", "auto_backup", f"{created} workspace backup(s) created")


def warn_expiring_plans():
    warned = db.get_setting("expiry_warned", {}) or {}
    expiring = []
    for user in db.get_all_users():
        if user.get("role") == "admin":
            continue
        state = get_plan_state(user)
        days_left = state.get("next_days_left")
        if not state.get("is_active") or days_left is None or days_left > 3:
            continue
        marker = state.get("next_expires_at") or ""
        if warned.get(user["username"]) == marker:
            continue
        warned[user["username"]] = marker
        expiring.append(f"• <b>{user['username']}</b> — {days_left} day(s) left")

    if expiring:
        db.set_setting("expiry_warned", warned)
        notify_admin("⏳ <b>Plans expiring soon</b>\n" + "\n".join(expiring))


async def ops_loop():
    while True:
        try:
            _sample_host_metrics()
            run_auto_backups()
            await asyncio.to_thread(run_full_backups)
            verify_usdt_orders()
            warn_expiring_plans()
            db.purge_expired_sessions()
        except Exception as exc:
            logger.error("Ops loop error: %s", exc)
        await asyncio.sleep(60)


@app.get("/api/metrics/history")
async def metrics_history(user: dict = Depends(get_current_user)):
    return list(_host_history)


@app.get("/api/sessions")
async def list_my_sessions(session_id: Optional[str] = Cookie(None), user: dict = Depends(get_current_user)):
    persistent = [
        {
            "id": s["token"][:8],
            "expires_at": s.get("expires_at"),
            "current": s["token"] == session_id,
        }
        for s in db.get_user_sessions(user["username"])
    ]
    live = sum(1 for sid, name in active_sessions.items() if name == user["username"])
    return {"persistent": persistent, "browser_sessions": live}


@app.post("/api/sessions/revoke-others")
async def revoke_other_sessions(session_id: Optional[str] = Cookie(None), user: dict = Depends(get_current_user)):
    removed = 0
    for sid, name in list(active_sessions.items()):
        if name == user["username"] and sid != session_id:
            del active_sessions[sid]
            removed += 1
    for session in db.get_user_sessions(user["username"]):
        if session["token"] != session_id:
            db.delete_session(session["token"])
            removed += 1
    log_activity(user["username"], "sessions_revoked", f"{removed} other session(s) signed out")
    return {"status": "success", "removed": removed}


@app.get("/api/activity")
async def my_activity(limit: int = 50, user: dict = Depends(get_current_user)):
    return db.get_activity(user["username"], max(1, min(limit, 200)))


@app.get("/api/admin/activity")
async def all_activity(limit: int = 200, admin: dict = Depends(verify_admin)):
    return db.get_activity(None, max(1, min(limit, 500)))

# ==========================================
# USDT payments: Binance Pay ID + on-chain auto verification
# ==========================================
USDT_ORDER_TTL_MIN = 30
USDT_TRC20_CONTRACT = "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t"
USDT_BEP20_CONTRACT = "0x55d398326f99059ff775485246999027b3197955"
BSC_RPC_NODES = (
    "https://bsc-rpc.publicnode.com",
    "https://bsc.blockrazor.xyz",
    "https://bsc-mainnet.public.blastapi.io",
    "https://1rpc.io/bnb",
    "https://bsc-dataseed.binance.org",
)
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
USDT_MATCH_TOLERANCE = 0.01


class UsdtOrderRequest(BaseModel):
    package_id: str
    type: str = "purchase"


def usdt_config() -> dict:
    """Public payment details shown to users plus the active verification mode."""
    api_key = get_secret("binance_api_key")
    api_secret = get_secret("binance_api_secret")
    network_type = db.get_setting("usdt_network_type", "trc20")
    trc20_address = db.get_setting("usdt_address", "")
    bep20_address = db.get_setting("usdt_bep20_address", "")
    address = bep20_address if network_type == "bep20" else trc20_address
    binance_ready = bool(api_key and api_secret) and not db.get_setting("binance_api_blocked", False)
    if binance_ready and address:
        verification = "both"
    elif binance_ready:
        verification = "binance"
    elif address:
        verification = network_type
    else:
        verification = "manual"
    return {
        "enabled": bool(db.get_setting("usdt_enabled", False)),
        "binance_pay_id": db.get_setting("binance_pay_id", ""),
        "network": db.get_setting("usdt_network", "Binance Pay"),
        "network_type": network_type,
        "address": address,
        "trc20_address": trc20_address,
        "bep20_address": bep20_address,
        "auto_approve": bool(db.get_setting("usdt_auto_approve", True)),
        "verification": verification,
        "currency": "USDT",
    }


def _order_amount(base: float) -> float:
    """The user pays the exact price; transfers are attributed by amount, then oldest order first."""
    return round(float(base or 0), 2)


def _earlier_same_amount_order(order: dict) -> Optional[dict]:
    """An older open order with the same amount would make a transfer ambiguous."""
    created = order.get("created_at") or ""
    amount = float(order.get("amount", 0) or 0)
    for other in db.get_all_transactions():
        if other.get("id") == order["id"] or other.get("method") != "usdt":
            continue
        if other.get("status") != "awaiting_payment":
            continue
        if abs(float(other.get("amount", 0) or 0) - amount) > USDT_MATCH_TOLERANCE:
            continue
        if (other.get("created_at") or "") < created:
            return other
    return None


def _binance_pay_transactions(start_ms: int) -> List[dict]:
    api_key = get_secret("binance_api_key")
    secret = get_secret("binance_api_secret")
    if not api_key or not secret:
        return []
    if db.get_setting("binance_api_blocked", False):
        blocked_at = _parse_iso(db.get_setting("binance_api_blocked_at", ""))
        if blocked_at and datetime.datetime.now() - blocked_at < datetime.timedelta(minutes=30):
            return []
    params = {
        "startTime": start_ms,
        "limit": 100,
        "timestamp": int(time.time() * 1000),
        "recvWindow": 10000,
    }
    query = urllib.parse.urlencode(params)
    signature = hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()
    url = f"https://api.binance.com/sapi/v1/pay/transactions?{query}&signature={signature}"
    request = urllib.request.Request(url, headers={"X-MBX-APIKEY": api_key})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 451:
            db.set_setting("binance_api_blocked", True)
            db.set_setting("binance_api_blocked_at", datetime.datetime.now().isoformat())
            return []
        raise

    db.set_setting("binance_api_blocked", False)
    if str(payload.get("code")) not in {"0", "000000"}:
        raise RuntimeError(payload.get("message") or "Binance Pay request rejected")
    return payload.get("data") or []


def _trc20_transfers(address: str) -> List[dict]:
    url = (
        "https://apilist.tronscanapi.com/api/filter/trc20/transfers"
        f"?limit=50&start=0&sort=-timestamp&count=true&relatedAddress={urllib.parse.quote(address)}"
    )
    with urllib.request.urlopen(url, timeout=15) as response:
        payload = json.loads(response.read())
    return payload.get("token_transfers") or []


def _match_binance_payment(order: dict) -> Optional[str]:
    created_ms = int(_parse_iso(order.get("created_at")).timestamp() * 1000) - 300000
    expected = float(order.get("amount", 0))
    candidates = []
    for item in _binance_pay_transactions(created_ms):
        try:
            if abs(float(item.get("amount", 0)) - expected) > USDT_MATCH_TOLERANCE:
                continue
        except (TypeError, ValueError):
            continue
        txid = str(item.get("transactionId") or item.get("orderId") or "")
        if not txid or db.get_txid_claim(txid):
            continue
        candidates.append((int(item.get("createTime") or 0), txid))
    return min(candidates)[1] if candidates else None


def _match_trc20_payment(order: dict) -> Optional[str]:
    address = db.get_setting("usdt_address", "")
    if not address:
        return None
    created_ms = int(_parse_iso(order.get("created_at")).timestamp() * 1000) - 300000
    expected = float(order.get("amount", 0))
    candidates = []
    for transfer in _trc20_transfers(address):
        if transfer.get("to_address") != address:
            continue
        info = transfer.get("tokenInfo") or {}
        if str(info.get("tokenAbbr", "")).lower() != "usdt":
            continue
        if str(info.get("tokenId", USDT_TRC20_CONTRACT)) != USDT_TRC20_CONTRACT:
            continue
        if not transfer.get("confirmed", True) or transfer.get("contractRet") not in (None, "SUCCESS"):
            continue
        try:
            if int(transfer.get("block_ts") or 0) < created_ms:
                continue
            amount = float(transfer.get("quant", 0)) / (10 ** int(info.get("tokenDecimal", 6)))
        except (TypeError, ValueError):
            continue
        if abs(amount - expected) > USDT_MATCH_TOLERANCE:
            continue
        txid = str(transfer.get("transaction_id") or "")
        if not txid or db.get_txid_claim(txid):
            continue
        candidates.append((int(transfer.get("block_ts") or 0), txid))
    return min(candidates)[1] if candidates else None


def _complete_usdt_order(order: dict, txid: str) -> Optional[dict]:
    db.update_transaction(order["id"], {
        "txid": txid,
        "paid_at": datetime.datetime.now().isoformat(),
    })
    if not usdt_config()["auto_approve"]:
        updated = db.update_transaction(order["id"], {"status": "pending"})
        log_activity(order["username"], "usdt_paid", f"{order['id']} paid, awaiting review")
        notify_admin(f"💸 <b>USDT payment received</b>\n{order['username']} · {order['amount']} USDT\nTxID: <code>{txid}</code>")
        return updated

    settled = _settle_transaction({**order, "txid": txid})
    log_activity(order["username"], "usdt_paid", f"{order['package_name']} · {order['amount']} USDT")
    notify_admin(
        f"✅ <b>USDT payment confirmed</b>\n"
        f"User: <b>{order['username']}</b>\n"
        f"Package: {order['package_name']}\n"
        f"Amount: {order['amount']} USDT\n"
        f"TxID: <code>{txid}</code>"
    )
    return settled


_BEP20_CACHE: dict = {"ts": 0.0, "logs": []}


def _bep20_recent_transfers() -> List[dict]:
    """Transfers to our BEP20 wallet since the last scan, cached for one poll cycle."""
    if time.time() - _BEP20_CACHE["ts"] < 15:
        return _BEP20_CACHE["logs"]

    address = db.get_setting("usdt_bep20_address", "")
    if not address:
        return []

    latest = int(_bsc_rpc("eth_blockNumber", [])["result"], 16)
    cursor = int(db.get_setting("usdt_bep20_cursor", 0) or 0)
    start = cursor + 1 if 0 < cursor <= latest else latest - 2000
    start = max(start, latest - 4000)

    response = _bsc_rpc("eth_getLogs", [{
        "address": USDT_BEP20_CONTRACT,
        "topics": [ERC20_TRANSFER_TOPIC, None, _pad_address(address)],
        "fromBlock": hex(start),
        "toBlock": "latest",
    }])
    logs = response.get("result") or []
    db.set_setting("usdt_bep20_cursor", latest)
    _BEP20_CACHE.update({"ts": time.time(), "logs": logs})
    return logs


def _match_bep20_payment(order: dict) -> Optional[str]:
    address = db.get_setting("usdt_bep20_address", "")
    if not address:
        return None
    expected = float(order.get("amount", 0))
    candidates = []
    for log in _bep20_recent_transfers():
        try:
            amount = int(log.get("data", "0x0"), 16) / 1e18
        except ValueError:
            continue
        if abs(amount - expected) > USDT_MATCH_TOLERANCE:
            continue
        txid = str(log.get("transactionHash") or "")
        if not txid or db.get_txid_claim(txid):
            continue
        candidates.append((int(log.get("blockNumber") or "0x0", 16), txid))
    return min(candidates)[1] if candidates else None


def verify_usdt_order(order: dict) -> Optional[dict]:
    """Checks a single awaiting order against the configured provider."""
    if _earlier_same_amount_order(order):
        return None
    providers = [_match_binance_payment]
    if db.get_setting("usdt_address", ""):
        providers.append(_match_trc20_payment)
    if db.get_setting("usdt_bep20_address", ""):
        providers.append(_match_bep20_payment)

    txid = None
    for provider in providers:
        try:
            txid = provider(order)
        except Exception as exc:
            logger.warning("USDT check via %s failed for %s: %s", provider.__name__, order["id"], exc)
            txid = None
        if txid:
            break
    if not txid:
        return None
    if not db.claim_txid(txid, order["id"], order["username"]):
        return None
    try:
        return _complete_usdt_order(order, txid)
    except Exception:
        db.release_txid(txid)
        raise


def verify_usdt_orders() -> int:
    """Polls every open order; expires the stale ones. Runs inside the ops loop."""
    if not usdt_config()["enabled"]:
        return 0
    now = datetime.datetime.now()
    settled = 0
    for order in db.get_all_transactions():
        if order.get("method") != "usdt" or order.get("status") != "awaiting_payment":
            continue
        expires = _parse_iso(order.get("expires_at"))
        if expires and expires <= now:
            db.update_transaction(order["id"], {"status": "expired"})
            continue
        if verify_usdt_order(order):
            settled += 1
    return settled


@app.get("/api/payments/usdt/config")
async def usdt_payment_config(user: dict = Depends(get_current_user)):
    return usdt_config()


@app.post("/api/payments/usdt/orders")
async def create_usdt_order(req: UsdtOrderRequest, user: dict = Depends(get_current_user)):
    cfg = usdt_config()
    if not cfg["enabled"]:
        raise HTTPException(status_code=404, detail="USDT payments are not enabled.")
    if not cfg["binance_pay_id"] and not cfg["address"]:
        raise HTTPException(status_code=400, detail="The admin has not set a receiving Binance Pay ID or wallet address yet.")

    package = db.get_package(req.package_id)
    if not package or not package.get("active", True):
        raise HTTPException(status_code=404, detail="Package not found or not available.")

    txn_type = "renewal" if req.type == "renewal" else "purchase"
    if _pending_for_package(user["username"], package["id"]):
        raise HTTPException(status_code=409, detail=f"You already have a payment request for {package.get('name', package['id'])} waiting for admin approval.")

    now = datetime.datetime.now()

    # Sweep open orders: resume the matching one, expire anything else so the
    # user is never locked out of checkout by an abandoned order.
    for open_order in db.get_user_transactions(user["username"]):
        if open_order.get("method") != "usdt" or open_order.get("status") != "awaiting_payment":
            continue
        expires = _parse_iso(open_order.get("expires_at"))
        if expires and expires <= now:
            db.update_transaction(open_order["id"], {"status": "expired"})
            continue
        if open_order.get("package_id") == package["id"] and open_order.get("type") == txn_type:
            return {
                "order": open_order,
                "resumed": True,
                "payment": {
                    "amount": open_order["amount"],
                    "currency": "USDT",
                    "binance_pay_id": cfg["binance_pay_id"],
                    "address": cfg["address"],
                    "trc20_address": cfg["trc20_address"],
                    "bep20_address": cfg["bep20_address"],
                    "network": cfg["network"],
                    "reference": open_order["reference"],
                    "expires_at": open_order["expires_at"],
                    "verification": cfg["verification"],
                },
            }
        db.update_transaction(open_order["id"], {"status": "expired"})

    if any(t.get("status") == "pending" for t in db.get_user_transactions(user["username"])):
        raise HTTPException(status_code=409, detail="You already have a payment waiting for admin approval.")
    order_price = _renewal_price(user["username"], package) if txn_type == "renewal" else float(package.get("price", 0) or 0)
    order = {
        "id": f"txn_{uuid.uuid4().hex[:12]}",
        "username": user["username"],
        "package_id": package["id"],
        "package_name": package.get("name", package["id"]),
        "type": txn_type,
        "amount": _order_amount(order_price),
        "base_amount": order_price,
        "currency": "USDT",
        "days": package.get("duration_days", 0),
        "status": "awaiting_payment",
        "method": "usdt",
        "reference": f"MH-{uuid.uuid4().hex[:6].upper()}",
        "created_at": now.isoformat(),
        "expires_at": (now + datetime.timedelta(minutes=USDT_ORDER_TTL_MIN)).isoformat(),
    }
    db.create_transaction(order)
    log_activity(user["username"], "usdt_order", f"{order['reference']} · {order['amount']} USDT")
    return {
        "order": order,
        "payment": {
            "amount": order["amount"],
            "currency": "USDT",
            "binance_pay_id": cfg["binance_pay_id"],
            "address": cfg["address"],
            "trc20_address": cfg["trc20_address"],
            "bep20_address": cfg["bep20_address"],
            "network": cfg["network"],
            "reference": order["reference"],
            "expires_at": order["expires_at"],
            "verification": cfg["verification"],
        },
    }


def _owned_order(order_id: str, user: dict) -> dict:
    order = db.get_transaction(order_id)
    if not order or order.get("method") != "usdt":
        raise HTTPException(status_code=404, detail="Payment order not found.")
    if order["username"] != user["username"] and user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="This payment order belongs to another user.")
    return order


def _tronscan_tx(txid: str) -> dict:
    url = f"https://apilist.tronscanapi.com/api/transaction-info?hash={urllib.parse.quote(txid)}"
    with urllib.request.urlopen(url, timeout=15) as response:
        return json.loads(response.read())


def _bsc_rpc(method: str, params: list) -> dict:
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    last_error = None
    for node in BSC_RPC_NODES:
        try:
            request = urllib.request.Request(node, data=payload, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(request, timeout=15) as response:
                data = json.loads(response.read())
            if data.get("error"):
                last_error = data["error"].get("message")
                continue
            return data
        except Exception as exc:
            last_error = exc
    raise RuntimeError(f"BSC RPC unavailable: {last_error}")


def _pad_address(address: str) -> str:
    return "0x" + "0" * 24 + address.lower().replace("0x", "")


def _find_bep20_deposit(txid: str, address: str = "") -> tuple:
    """Reads the receipt from BSC and returns the USDT amount sent to our wallet."""
    address = address or db.get_setting("usdt_bep20_address", "")
    if not address:
        return None, "wallet_not_configured"
    try:
        receipt = _bsc_rpc("eth_getTransactionReceipt", [txid]).get("result")
    except Exception as exc:
        logger.warning("BSC lookup failed for %s: %s", txid, exc)
        return None, "binance_unreachable"

    if not receipt:
        return None, "not_found"
    if receipt.get("status") != "0x1":
        return None, "failed_transaction"

    target = address.lower()
    for log in receipt.get("logs") or []:
        if str(log.get("address", "")).lower() != USDT_BEP20_CONTRACT:
            continue
        topics = log.get("topics") or []
        if len(topics) < 3 or topics[0].lower() != ERC20_TRANSFER_TOPIC:
            continue
        if "0x" + topics[2][-40:].lower() != target:
            continue
        try:
            amount = int(log.get("data", "0x0"), 16) / 1e18
        except ValueError:
            continue
        if amount > 0:
            return amount, "ok"
    return None, "not_a_deposit_to_this_wallet"


def _find_trc20_deposit(txid: str, address: str = "") -> tuple:
    address = address or db.get_setting("usdt_address", "")
    if not address:
        return None, "wallet_not_configured"
    try:
        info = _tronscan_tx(txid)
    except Exception as exc:
        logger.warning("Tronscan lookup failed for %s: %s", txid, exc)
        return None, "binance_unreachable"

    if not info:
        return None, "not_found"
    if not info.get("confirmed"):
        return None, "unconfirmed"
    if info.get("contractRet") not in (None, "SUCCESS"):
        return None, "failed_transaction"

    for transfer in info.get("trc20TransferInfo") or []:
        if str(transfer.get("symbol", "")).upper() != "USDT":
            continue
        if str(transfer.get("contract_address", "")) != USDT_TRC20_CONTRACT:
            continue
        if transfer.get("to_address") != address:
            continue
        try:
            amount = int(transfer.get("amount_str", 0)) / (10 ** int(transfer.get("decimals", 6)))
        except (TypeError, ValueError):
            continue
        if amount <= 0:
            continue
        return amount, "ok"
    return None, "not_a_deposit_to_this_wallet"


def find_valid_deposit(txid: str) -> tuple:
    """Returns (amount, reason). amount is None when the transfer is not a valid deposit."""
    cfg = usdt_config()
    if txid.lower().startswith("0x"):
        return _find_bep20_deposit(txid, cfg["address"] if cfg["network_type"] == "bep20" else "")
    return _find_trc20_deposit(txid, cfg["address"] if cfg["network_type"] == "trc20" else "")


@app.get("/api/payments/usdt/orders/{order_id}")
async def usdt_order_status(order_id: str, user: dict = Depends(get_current_user)):
    return _owned_order(order_id, user)


class UsdtManualReviewRequest(BaseModel):
    txid: Optional[str] = None
    note: Optional[str] = None


@app.post("/api/payments/usdt/orders/{order_id}/manual-review")
async def request_manual_review(order_id: str, req: UsdtManualReviewRequest, user: dict = Depends(get_current_user)):
    """Hands an unverified order to an admin instead of letting it expire silently."""
    order = _owned_order(order_id, user)
    if order.get("status") not in {"awaiting_payment", "expired"}:
        raise HTTPException(status_code=409, detail=f"This order is already {order.get('status')}.")

    txid = (req.txid or "").strip().lower()
    if txid and not TX_HASH_RE.match(txid):
        raise HTTPException(status_code=400, detail="That is not a valid transaction hash.")

    updated = db.update_transaction(order_id, {
        "status": "pending",
        "manual_review": True,
        "requested_at": datetime.datetime.now().isoformat(),
        "txid": txid,
        "note": (req.note or "").strip()[:300],
    })
    if not updated:
        raise HTTPException(status_code=404, detail="Payment order not found.")

    notify_admin(
        f"Manual USDT review requested\n"
        f"Order: {order_id}\n"
        f"User: {user['username']}\n"
        f"Amount: {order.get('amount')} {order.get('currency', 'USDT')}\n"
        f"TxID: {txid or 'not provided'}"
    )
    return updated


@app.post("/api/payments/usdt/orders/{order_id}/check")
async def check_usdt_order(order_id: str, user: dict = Depends(get_current_user)):
    order = _owned_order(order_id, user)
    if order.get("status") != "awaiting_payment":
        return order
    updated = verify_usdt_order(order)
    if updated:
        return updated
    return db.get_transaction(order_id)


class UsdtTxidRequest(BaseModel):
    txid: str


TX_HASH_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")


@app.post("/api/payments/usdt/orders/{order_id}/txid")
async def submit_usdt_txid(order_id: str, req: UsdtTxidRequest, user: dict = Depends(get_current_user)):
    order = _owned_order(order_id, user)
    if order.get("status") != "awaiting_payment":
        raise HTTPException(status_code=409, detail=f"This order is already {order.get('status')}.")

    txid = req.txid.strip().lower()
    if not TX_HASH_RE.match(txid):
        raise HTTPException(status_code=400, detail="That is not a valid transaction hash (64 hex characters, 0x-prefixed for BEP20).")

    if not db.claim_txid(txid, order["id"], user["username"]):
        raise HTTPException(status_code=409, detail="This transaction has already been used.")

    credited = False
    try:
        amount, reason = find_valid_deposit(txid)
        if amount is None:
            messages = {
                "unconfirmed": "The transaction is not confirmed yet. Try again in a minute.",
                "not_found": "No such transaction on the TRON network.",
                "failed_transaction": "That transaction failed on-chain.",
                "not_a_deposit_to_this_wallet": "This transfer did not go to our USDT wallet.",
                "wallet_not_configured": "No USDT wallet is configured yet.",
                "binance_unreachable": "Could not reach the blockchain explorer. Try again shortly.",
            }
            raise HTTPException(status_code=400, detail=messages.get(reason, "Payment could not be verified."))

        if abs(amount - float(order.get("amount", 0))) > USDT_MATCH_TOLERANCE:
            raise HTTPException(
                status_code=400,
                detail=f"The transfer is {amount} USDT but this order requires {order['amount']} USDT.",
            )

        created = _parse_iso(order.get("created_at"))
        if not txid.startswith("0x"):
            tx_time = datetime.datetime.fromtimestamp(int(_tronscan_tx(txid).get("timestamp", 0)) / 1000)
            if created and tx_time < created - datetime.timedelta(minutes=5):
                raise HTTPException(status_code=400, detail="That transfer was made before this order was created.")

        settled = _complete_usdt_order({**order, "txid": txid}, txid)
        credited = True
        return {"order": settled or db.get_transaction(order["id"]), "status": (settled or {}).get("status", "completed")}
    finally:
        if not credited:
            db.release_txid(txid)


@app.post("/api/payments/usdt/orders/{order_id}/cancel")
async def cancel_usdt_order(order_id: str, user: dict = Depends(get_current_user)):
    order = _owned_order(order_id, user)
    if order.get("status") != "awaiting_payment":
        return order
    updated = db.update_transaction(order_id, {"status": "expired"})
    log_activity(user["username"], "usdt_cancel", order.get("reference", order_id))
    return updated


@app.post("/api/admin/usdt/test-binance")
async def test_binance_pay(admin: dict = Depends(verify_admin)):
    """Tries one Binance Pay call so the admin can see whether the keys work."""
    api_key = get_secret("binance_api_key")
    secret = get_secret("binance_api_secret")
    if not api_key or not secret:
        missing = "API key" if not api_key else "API secret"
        return {"ok": False, "message": f"The {missing} is not saved yet."}

    start_ms = int((datetime.datetime.now() - datetime.timedelta(hours=1)).timestamp() * 1000)
    params = {
        "startTime": start_ms,
        "limit": 20,
        "timestamp": int(time.time() * 1000),
        "recvWindow": 10000,
    }
    query = urllib.parse.urlencode(params)
    signature = hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()
    url = f"https://api.binance.com/sapi/v1/pay/transactions?{query}&signature={signature}"
    request = urllib.request.Request(url, headers={"X-MBX-APIKEY": api_key})

    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 451:
            db.set_setting("binance_api_blocked", True)
            db.set_setting("binance_api_blocked_at", datetime.datetime.now().isoformat())
            return {
                "ok": False,
                "message": "Binance refuses requests from this server's location (HTTP 451). "
                           "Binance Pay cannot be checked from here — on-chain USDT still works.",
            }
        try:
            payload = json.loads(exc.read())
        except Exception:
            return {"ok": False, "message": f"Binance replied HTTP {exc.code}."}
    except Exception as exc:
        return {"ok": False, "message": f"Could not reach Binance: {exc}"}

    code = str(payload.get("code"))
    if code in {"0", "000000"}:
        db.set_setting("binance_api_blocked", False)
        rows = payload.get("data") or []
        return {
            "ok": True,
            "message": f"Keys work. {len(rows)} Binance Pay transaction(s) in the last hour.",
            "transactions": len(rows),
        }

    message = payload.get("message") or "Binance rejected the request."
    hints = {
        "-2015": "The key is invalid, the server IP is not whitelisted, or the key lacks the Pay permission.",
        "-1022": "The API secret does not match the API key.",
        "-2008": "The key is invalid.",
        "400002": "This account is not a Binance Pay merchant, so Pay history cannot be read.",
    }
    hint = hints.get(code)
    return {"ok": False, "message": f"{message}" + (f" ({hint})" if hint else ""), "code": code}
