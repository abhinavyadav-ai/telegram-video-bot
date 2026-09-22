"""Single-instance Telegram premium video store bot."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import uuid
from io import BytesIO
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse
from urllib.parse import urlencode

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import BufferedInputFile, CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv
from aiohttp import web
import qrcode

load_dotenv()


def parse_admin_id(value: str | None) -> int:
    try:
        admin_id = int((value or "").strip())
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError("ADMIN_ID must be a numeric Telegram user ID") from error
    if admin_id <= 0:
        raise ValueError("ADMIN_ID must be a positive Telegram user ID")
    return admin_id


TOKEN = os.getenv("BOT_TOKEN")
GATEWAY_NAME = os.getenv("PAYMENT_GATEWAY", "UNCONFIGURED")
GATEWAY_API_KEY = os.getenv("PAYMENT_GATEWAY_API_KEY", "")
GATEWAY_WEBHOOK_SECRET = os.getenv("PAYMENT_GATEWAY_WEBHOOK_SECRET", "")
WEBHOOK_HOST = os.getenv("PAYMENT_WEBHOOK_HOST", "127.0.0.1")
WEBHOOK_PORT = int(os.getenv("PAYMENT_WEBHOOK_PORT", "8080"))
try:
    ADMIN_ID = parse_admin_id(os.getenv("ADMIN_ID"))
except ValueError:
    ADMIN_ID = 0
PROJECT_DIR = Path(__file__).resolve().parent
DB_PATH = PROJECT_DIR / "bot_data.sqlite3"
DEMO_IMAGE_PATH = PROJECT_DIR / "assets" / "demo.jpg"
INSTANCE_LOCK_PATH = PROJECT_DIR / ".bot.lock"
if not TOKEN:
    raise ValueError("BOT_TOKEN is missing. Add it to .env.")
if not ADMIN_ID:
    raise ValueError("ADMIN_ID is missing or invalid. Add ADMIN_ID=5099658065 to .env.")

bot = Bot(token=TOKEN)
dp = Dispatcher()
logging.basicConfig(level=logging.INFO)
log = logging.getLogger(__name__)
STATE: dict[int, tuple[str, int | None, str | None]] = {}
PROVIDER_VERIFIED_PAYMENTS: set[tuple[str, str]] = set()
INSTANCE_LOCK_HANDLE = None
WELCOME_TEXT = "🎬 VIRAL HUB\n\n🔥 Discover popular collections\n📈 Explore trending content\n💎 Unlock premium access\n\nChoose an option below 👇"
CATALOGUE_PRODUCTS = (
    ("basic-pack", "🔥 BASIC PACK", "Basic premium collection", 99),
    ("premium-pack", "💎 PREMIUM PACK", "Premium collection", 199),
    ("all-in-one-pack", "👑 ALL IN ONE PACK", "All in one premium collection", 299),
)
CATALOGUE_SLUGS = tuple(item[0] for item in CATALOGUE_PRODUCTS)


def acquire_instance_lock() -> None:
    """Prevent two independent polling processes from consuming the same bot updates."""
    global INSTANCE_LOCK_HANDLE
    handle = None
    try:
        handle = open(INSTANCE_LOCK_PATH, "a+")
        handle.seek(0)
        if not handle.read(1):
            handle.write("1")
            handle.flush()
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError) as error:
        if handle is not None:
            handle.close()
        raise RuntimeError("Another VIRAL HUB bot instance is already running. Stop it before starting a second poller.") from error
    INSTANCE_LOCK_HANDLE = handle


def release_instance_lock() -> None:
    global INSTANCE_LOCK_HANDLE
    if INSTANCE_LOCK_HANDLE is None:
        return
    try:
        if sys.platform == "win32":
            import msvcrt

            INSTANCE_LOCK_HANDLE.seek(0)
            msvcrt.locking(INSTANCE_LOCK_HANDLE.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(INSTANCE_LOCK_HANDLE.fileno(), fcntl.LOCK_UN)
    finally:
        INSTANCE_LOCK_HANDLE.close()
        INSTANCE_LOCK_HANDLE = None


class DatabaseConnection(sqlite3.Connection):
    """SQLite context manager that also closes connections on Windows."""

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, factory=DatabaseConnection)
    conn.row_factory = sqlite3.Row
    return conn


def column(conn: sqlite3.Connection, table: str, name: str, definition: str) -> None:
    if name not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def init_db() -> None:
    with connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users(user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, last_seen TEXT DEFAULT CURRENT_TIMESTAMP, language TEXT DEFAULT 'en', is_banned INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS products(product_id INTEGER PRIMARY KEY AUTOINCREMENT, slug TEXT UNIQUE NOT NULL, product_name TEXT NOT NULL, description TEXT DEFAULT '', price REAL NOT NULL DEFAULT 0, drive_url TEXT DEFAULT '', is_active INTEGER DEFAULT 1, thumbnail TEXT DEFAULT '', preview_url TEXT DEFAULT '', access_duration TEXT DEFAULT 'lifetime', category_id INTEGER DEFAULT NULL, is_featured INTEGER DEFAULT 0, is_bestseller INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS categories(category_id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, slug TEXT UNIQUE NOT NULL, description TEXT DEFAULT '', is_active INTEGER DEFAULT 1, sort_order INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS product_categories(product_id INTEGER NOT NULL, category_id INTEGER NOT NULL, PRIMARY KEY(product_id, category_id));
            CREATE TABLE IF NOT EXISTS payments(payment_id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT UNIQUE, user_id INTEGER NOT NULL, product_id INTEGER NOT NULL, amount REAL NOT NULL, status TEXT DEFAULT 'PENDING', gateway TEXT DEFAULT 'UNCONFIGURED', payment_id_external TEXT, screenshot_file_id TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP, currency TEXT DEFAULT 'INR', expected_amount REAL, paid_amount REAL, gateway_order_id TEXT, gateway_status TEXT, webhook_event_id TEXT UNIQUE, verified_at TEXT, product_name_snapshot TEXT, username_snapshot TEXT, upi_id_snapshot TEXT, approved_at TEXT, approved_by INTEGER, rejected_at TEXT, rejected_by INTEGER, rejection_reason TEXT);
            CREATE TABLE IF NOT EXISTS purchases(purchase_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, product_id INTEGER NOT NULL, payment_id INTEGER UNIQUE NOT NULL, status TEXT DEFAULT 'APPROVED', purchased_at TEXT DEFAULT CURRENT_TIMESTAMP, expires_at TEXT);
            CREATE TABLE IF NOT EXISTS coupons(coupon_id INTEGER PRIMARY KEY AUTOINCREMENT, code TEXT UNIQUE NOT NULL, discount_type TEXT DEFAULT 'percent', discount_value REAL NOT NULL, expires_at TEXT, max_uses INTEGER DEFAULT 0, used_count INTEGER DEFAULT 0, is_active INTEGER DEFAULT 1, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS admin_settings(setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS broadcasts(broadcast_id INTEGER PRIMARY KEY AUTOINCREMENT, message TEXT NOT NULL, sent_count INTEGER DEFAULT 0, failed_count INTEGER DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS referrals(referral_id INTEGER PRIMARY KEY AUTOINCREMENT, referrer_id INTEGER NOT NULL, referred_user_id INTEGER UNIQUE NOT NULL, referral_code TEXT UNIQUE NOT NULL, reward_status TEXT DEFAULT 'PENDING', created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS offers(offer_id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL, title TEXT NOT NULL, discount_type TEXT NOT NULL, discount_value REAL NOT NULL, expires_at TEXT NOT NULL, is_active INTEGER DEFAULT 1, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS access_tokens(token_id INTEGER PRIMARY KEY AUTOINCREMENT, token_hash TEXT UNIQUE NOT NULL, user_id INTEGER NOT NULL, product_id INTEGER NOT NULL, purchase_id INTEGER NOT NULL, expires_at TEXT NOT NULL, revoked_at TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS access_logs(access_log_id INTEGER PRIMARY KEY AUTOINCREMENT, token_id INTEGER, user_id INTEGER, product_id INTEGER, action TEXT NOT NULL, ip_address TEXT, success INTEGER NOT NULL DEFAULT 0, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS premium_packs(id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, price REAL DEFAULT 0, description TEXT DEFAULT '', drive_url TEXT DEFAULT '', is_active INTEGER DEFAULT 1, created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS product_analytics(analytics_id INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL, product_id INTEGER, user_id INTEGER, payment_id INTEGER, amount REAL, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE TABLE IF NOT EXISTS admin_logs(log_id INTEGER PRIMARY KEY AUTOINCREMENT, admin_id INTEGER NOT NULL, action TEXT NOT NULL, target TEXT, details TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            CREATE INDEX IF NOT EXISTS idx_payments_user ON payments(user_id);
            CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status);
            CREATE INDEX IF NOT EXISTS idx_purchases_user_status ON purchases(user_id,status);
            CREATE INDEX IF NOT EXISTS idx_access_tokens_user ON access_tokens(user_id,product_id);
            CREATE INDEX IF NOT EXISTS idx_access_logs_user ON access_logs(user_id,created_at);
            CREATE INDEX IF NOT EXISTS idx_product_analytics_type ON product_analytics(event_type, created_at);
            CREATE INDEX IF NOT EXISTS idx_admin_logs_admin ON admin_logs(admin_id, created_at);
            """
        )
        # Migrate the starter payment table without deleting existing records.
        for name, definition in (("order_id", "TEXT"), ("product_id", "INTEGER"), ("payment_id", "INTEGER"), ("gateway", "TEXT DEFAULT 'UNCONFIGURED'"), ("payment_id_external", "TEXT"), ("screenshot_file_id", "TEXT"), ("updated_at", "TEXT"), ("currency", "TEXT DEFAULT 'INR'"), ("expected_amount", "REAL"), ("paid_amount", "REAL"), ("gateway_order_id", "TEXT"), ("gateway_status", "TEXT"), ("webhook_event_id", "TEXT"), ("verified_at", "TEXT"), ("product_name_snapshot", "TEXT"), ("username_snapshot", "TEXT"), ("upi_id_snapshot", "TEXT"), ("approved_at", "TEXT"), ("approved_by", "INTEGER"), ("rejected_at", "TEXT"), ("rejected_by", "INTEGER"), ("rejection_reason", "TEXT")):
            column(conn, "payments", name, definition)
        for name, definition in (("currency", "TEXT DEFAULT 'INR'"), ("thumbnail", "TEXT DEFAULT ''"), ("preview_url", "TEXT DEFAULT ''"), ("access_duration", "TEXT DEFAULT 'lifetime'"), ("category_id", "INTEGER DEFAULT NULL"), ("is_featured", "INTEGER DEFAULT 0"), ("is_bestseller", "INTEGER DEFAULT 0"), ("is_banned", "INTEGER DEFAULT 0"), ("language", "TEXT DEFAULT 'en'")):
            column(conn, "products", name, definition)
        conn.execute("UPDATE products SET is_featured=0 WHERE is_featured IS NULL")
        conn.execute("UPDATE products SET is_bestseller=0 WHERE is_bestseller IS NULL")
        column(conn, "users", "referral_code", "TEXT")
        column(conn, "users", "language", "TEXT DEFAULT 'en'")
        column(conn, "users", "is_banned", "INTEGER DEFAULT 0")
        column(conn, "purchases", "expires_at", "TEXT")
        payment_columns = {row[1] for row in conn.execute("PRAGMA table_info(payments)")}
        if "id" in payment_columns:
            conn.execute("UPDATE payments SET payment_id=id WHERE payment_id IS NULL")
        # Recover manual approvals that an older startup migration incorrectly marked failed.
        conn.execute("UPDATE payments SET status='APPROVED',paid_amount=COALESCE(paid_amount,amount) WHERE status='VERIFICATION_FAILED' AND approved_at IS NOT NULL AND approved_by IS NOT NULL")
        conn.execute("UPDATE purchases SET status='APPROVED' WHERE status='REVOKED' AND payment_id IN (SELECT payment_id FROM payments WHERE status='APPROVED' AND approved_at IS NOT NULL AND approved_by IS NOT NULL)")
        defaults = [
            ("viral", "🔥 Viral Videos", "Popular viral collection"),
            ("trending", "📈 Trending Videos", "Fresh trending collection"),
            ("most_viewed", "👀 Most Viewed Videos", "Most watched collection"),
            ("premium", "💎 Premium Videos", "Premium members-only collection"),
        ]
        old = conn.execute("SELECT title,price,description,drive_url,is_active FROM premium_packs ORDER BY id").fetchall()
        for index, item in enumerate(old[:4]):
            slug, name, description = defaults[index]
            conn.execute("INSERT OR IGNORE INTO products(slug,product_name,description,price,drive_url,is_active) VALUES(?,?,?,?,?,?)", (slug, item[0] or name, item[2] or description, item[1] or 0, item[3] or "", item[4] if item[4] is not None else 1))
        for slug, name, description in defaults:
            conn.execute("INSERT OR IGNORE INTO products(slug,product_name,description,price) VALUES(?,?,?,?)", (slug, name, description, 0))
            conn.execute("UPDATE products SET product_name=?,description=? WHERE slug=? AND product_name='New Pack'", (name, description, slug))
        for slug, name, description, price in CATALOGUE_PRODUCTS:
            conn.execute(
                "INSERT OR IGNORE INTO products(slug,product_name,description,price) VALUES(?,?,?,?)",
                (slug, name, description, price),
            )
        catalogue_cleanup = conn.execute(
            "SELECT setting_value FROM admin_settings WHERE setting_key=?",
            ("premium_catalogue_cleanup_v1",),
        ).fetchone()
        if not catalogue_cleanup or catalogue_cleanup[0] != "done":
            conn.execute(
                "UPDATE products SET is_active=0,updated_at=CURRENT_TIMESTAMP WHERE slug NOT IN (?,?,?) AND is_active=1",
                CATALOGUE_SLUGS,
            )
            conn.execute(
                "INSERT INTO admin_settings(setting_key,setting_value) VALUES(?,?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
                ("premium_catalogue_cleanup_v1", "done"),
            )
        for key, value in {"upi_id": "", "upi_name": "", "payment_instructions": "Use the configured payment gateway. Screenshots are not proof of payment.", "support": "Please contact the administrator.", "currency": "₹", "maintenance_mode": "off", "demo_channel_id": "", "demo_channel_link": "", "demo_content_link": "", "demo_enabled": "off"}.items():
            conn.execute("INSERT OR IGNORE INTO admin_settings(setting_key,setting_value) VALUES(?,?)", (key, value))
        conn.execute("UPDATE admin_settings SET setting_value='viralhub@airtel' WHERE setting_key='upi_id' AND (setting_value='' OR setting_value IS NULL)")
        conn.execute("UPDATE admin_settings SET setting_value='ViralHub' WHERE setting_key='upi_name' AND (setting_value='' OR setting_value IS NULL)")


def get_setting(key: str) -> str:
    with connection() as conn:
        row = conn.execute("SELECT setting_value FROM admin_settings WHERE setting_key=?", (key,)).fetchone()
    return row[0] if row else ""


def default_upi_name() -> str:
    return "ViralHub"


def upi_name_value() -> str:
    value = (get_setting("upi_name") or "").strip()
    return value or default_upi_name()


def set_setting(key: str, value: str) -> None:
    with connection() as conn:
        conn.execute("INSERT INTO admin_settings(setting_key,setting_value) VALUES(?,?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value", (key, value))


def demo_settings() -> tuple[str, str, str, bool]:
    return (
        get_setting("demo_channel_id").strip(),
        get_setting("demo_channel_link").strip(),
        get_setting("demo_content_link").strip(),
        get_setting("demo_enabled").strip().lower() == "on",
    )


def demo_channel_settings() -> tuple[str, str]:
    channel_id, invite_link, _, _ = demo_settings()
    return channel_id, invite_link


def demo_configuration_errors() -> list[str]:
    channel_id, invite_link, content_link, enabled = demo_settings()
    errors = []
    if not channel_id or not (channel_id.startswith("@") or re.fullmatch(r"-?\d+", channel_id)):
        errors.append("Demo Channel ID must be a numeric Telegram chat ID or @username.")
    for label, value in (("Demo Channel Invite Link", invite_link), ("Demo Content/Video Link", content_link)):
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            errors.append(f"{label} must be a valid http(s) URL.")
    if not enabled:
        errors.append("Demo is disabled.")
    return errors


async def validate_demo_channel(channel_id: str) -> tuple[bool, str]:
    """Validate a channel ID and confirm this bot is an administrator there."""
    try:
        bot_user = await bot.get_me()
        chat = await bot.get_chat(chat_id=channel_id)
        if chat.type != "channel":
            return False, "The configured chat is not a Telegram channel. Use a channel @username or numeric channel ID."
        membership = await bot.get_chat_member(chat_id=channel_id, user_id=bot_user.id)
    except Exception as error:
        log.warning("Demo channel validation failed: channel=%s error=%s", channel_id, error)
        return False, "Telegram could not access that channel. Check the Channel ID and confirm the bot is an administrator."
    if membership.status not in {"administrator", "creator"}:
        return False, "The bot can access the channel, but it is not an administrator there. Promote the bot and try again."
    return True, "Demo Channel validated. The bot is an administrator."


def forwarded_channel_id(message: Message) -> str | None:
    """Return the real numeric ID exposed by Telegram for a forwarded channel post."""
    origin = getattr(message, "forward_origin", None)
    source_chat = getattr(origin, "chat", None)
    channel_id = getattr(source_chat, "id", None)
    return str(channel_id) if channel_id is not None else None


def demo_channel_configured() -> bool:
    return not demo_configuration_errors()


async def user_has_joined_demo_channel(user_id: int) -> bool:
    channel_id, _, _, _ = demo_settings()
    if not channel_id:
        return False
    try:
        member = await bot.get_chat_member(chat_id=channel_id, user_id=user_id)
    except Exception as error:
        log.warning("Demo channel membership check failed: channel=%s user=%s error=%s", channel_id, user_id, error)
        return False
    return member.status in {"creator", "administrator", "member"} or (member.status == "restricted" and bool(getattr(member, "is_member", False)))


def admin(user_id: int | None) -> bool:
    return user_id == ADMIN_ID


def log_admin_action(admin_id: int, action: str, target: str, details: str | None = None) -> None:
    with connection() as conn:
        conn.execute("INSERT INTO admin_logs(admin_id,action,target,details) VALUES(?,?,?,?)", (admin_id, action, target, details or ""))


def record_analytics(event_type: str, product_id: int | None = None, user_id: int | None = None, payment_id: int | None = None, amount: float | None = None) -> None:
    with connection() as conn:
        duplicate = conn.execute(
            """SELECT 1 FROM product_analytics
               WHERE event_type=? AND COALESCE(product_id,0)=COALESCE(?,0)
                 AND COALESCE(user_id,0)=COALESCE(?,0)
                 AND COALESCE(payment_id,0)=COALESCE(?,0)
                 AND created_at >= datetime('now','-1 minute')
               LIMIT 1""",
            (event_type, product_id, user_id, payment_id),
        ).fetchone()
        if not duplicate:
            conn.execute(
                "INSERT INTO product_analytics(event_type,product_id,user_id,payment_id,amount) VALUES(?,?,?,?,?)",
                (event_type, product_id, user_id, payment_id, amount),
            )


def money(value: float) -> str:
    return f"{get_setting('currency') or '₹'}{value:.2f}".replace(".00", "")


def parse_price(value: str) -> float:
    """Normalize a human-entered price and reject non-positive amounts."""
    cleaned = re.sub(r"(?:₹|rs\.?|inr|usd|\$|€|£|¥|\s|,)", "", value.strip(), flags=re.IGNORECASE)
    if not cleaned:
        raise ValueError("Price is required")
    try:
        amount = Decimal(cleaned)
    except InvalidOperation as error:
        raise ValueError("Price must be numeric") from error
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Price must be greater than zero")
    return float(amount)


PRODUCT_INPUT_FORMAT = "slug|name|description|price"
PRODUCT_INPUT_EXAMPLE = "all-in-one-pack|All in One Pack|🔥 All in One Premium Collection|299"
PRODUCT_ADD_FORMAT = "name|slug|description|price|category|preview_link|content_link|active(1/0)"
PRODUCT_ADD_EXAMPLE = "InstaHub|instahub|Instagram premium collection|199|premium|https://example.com/preview|https://drive.google.com/your-content|1"


def parse_product_input(value: str) -> tuple[str, str, str, float]:
    """Validate and normalize the admin product creation format."""
    parts = [part.strip() for part in value.split("|")]
    if len(parts) != 4:
        raise ValueError(f"Expected exactly 4 fields: {PRODUCT_INPUT_FORMAT}")
    slug, name, description, price_text = parts
    if not slug:
        raise ValueError("Slug is required")
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?", slug):
        raise ValueError("Slug must be lowercase and contain only a-z, 0-9, hyphens, or underscores")
    if not name:
        raise ValueError("Name is required")
    if not description:
        raise ValueError("Description is required")
    return slug, name, description, parse_price(price_text)


def web_url(value: str) -> bool:
    parsed = urlparse(value.strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def resolve_category_id(value: str) -> int | None:
    value = value.strip()
    if not value:
        return None
    with connection() as conn:
        if value.isdigit():
            row = conn.execute("SELECT category_id FROM categories WHERE category_id=? AND is_active=1", (int(value),)).fetchone()
        else:
            row = conn.execute("SELECT category_id FROM categories WHERE slug=? AND is_active=1", (value,)).fetchone()
    if not row:
        raise ValueError("Category must be an active category ID or slug")
    return int(row["category_id"])


def parse_product_admin_input(value: str) -> tuple[str, str, str, float, int | None, str, str, int]:
    parts = [part.strip() for part in value.split("|")]
    if len(parts) != 8:
        raise ValueError(f"Expected exactly 8 fields: {PRODUCT_ADD_FORMAT}")
    name, slug, description, price_text, category, preview_link, content_link, active = parts
    if not name:
        raise ValueError("Product name is required")
    if not slug or not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]*[a-z0-9])?", slug):
        raise ValueError("Slug must be lowercase and contain only a-z, 0-9, hyphens, or underscores")
    if not description:
        raise ValueError("Description is required")
    if not content_link or not web_url(content_link):
        raise ValueError("Content/access link must be a valid http(s) URL")
    if preview_link and not web_url(preview_link):
        raise ValueError("Preview/demo link must be blank or a valid http(s) URL")
    if active not in {"0", "1"}:
        raise ValueError("Active status must be 1 or 0")
    return name, slug, description, parse_price(price_text), resolve_category_id(category), preview_link, content_link, int(active)


def add_product(value: str) -> sqlite3.Row:
    """Create a product in the existing products table and return the saved row."""
    if len(value.split("|")) == 4:
        slug, name, description, price = parse_product_input(value)
        category_id, preview_link, content_link, active = None, "", "", 1
    else:
        name, slug, description, price, category_id, preview_link, content_link, active = parse_product_admin_input(value)
    try:
        with connection() as conn:
            existing = conn.execute("SELECT 1 FROM products WHERE slug=?", (slug,)).fetchone()
            if existing:
                raise ValueError(f"Slug '{slug}' already exists")
            cursor = conn.execute(
                "INSERT INTO products(slug,product_name,description,price,category_id,preview_url,drive_url,is_active) VALUES(?,?,?,?,?,?,?,?)",
                (slug, name, description, price, category_id, preview_link, content_link, active),
            )
            return conn.execute("SELECT * FROM products WHERE product_id=?", (cursor.lastrowid,)).fetchone()
    except sqlite3.IntegrityError as error:
        if "slug" in str(error).lower():
            raise ValueError(f"Slug '{slug}' already exists") from error
        raise


def drive_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and parsed.netloc in {"drive.google.com", "docs.google.com"}


def maintenance_enabled() -> bool:
    return get_setting("maintenance_mode").lower() == "on"


def is_purchase_active(row: sqlite3.Row) -> bool:
    if row["status"] != "APPROVED":
        return False
    return not row["expires_at"] or row["expires_at"] > datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def payment_grants_access_sql() -> str:
    return "pay.status IN ('PAID', 'APPROVED')"


def expiry_for_duration(duration: str | None) -> str | None:
    if not duration or duration.lower() == "lifetime":
        return None
    match = re.fullmatch(r"(\d+)\s*(day|days)", duration.lower())
    if not match:
        return None
    return (datetime.now(timezone.utc) + timedelta(days=int(match[1]))).strftime("%Y-%m-%d %H:%M:%S")


def create_access_token(user_id: int, product_id: int, purchase_id: int, expires_at: str | None) -> str:
    expires = expires_at or (datetime.now(timezone.utc) + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    with connection() as conn:
        conn.execute("INSERT INTO access_tokens(token_hash,user_id,product_id,purchase_id,expires_at) VALUES(?,?,?,?,?)", (token_hash, user_id, product_id, purchase_id, expires))
    return raw_token


def log_access(user_id: int, product_id: int, action: str, success: bool, token_id: int | None = None) -> None:
    with connection() as conn:
        conn.execute("INSERT INTO access_logs(token_id,user_id,product_id,action,success) VALUES(?,?,?,?,?)", (token_id, user_id, product_id, action, int(success)))


def b(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=rows)


def main_menu() -> InlineKeyboardMarkup:
    return kb([
        [b("🎁 Free Demo", "user:demo")],
        [b("💳 Buy Now", "user:premium"), b("📦 My Purchases", "user:purchases")],
        [b("🎟️ Offers", "user:offers"), b("👤 My Account", "user:account")],
        [b("🎁 Refer & Earn", "user:referral"), b("ℹ️ How It Works", "user:how")],
        [b("❓ Help", "user:help")],
    ])


def admin_menu() -> InlineKeyboardMarkup:
    return kb([[b("📊 Dashboard", "admin:dashboard"), b("👥 Users", "admin:users")], [b("📊 Analytics", "admin:analytics:all")], [b("📦 Products", "admin:products"), b("💰 Pricing", "admin:pricing")], [b("🔗 Video Links", "admin:links"), b("💳 Payments", "admin:payment_settings")], [b("📥 Pending", "admin:pending"), b("🧾 Transactions", "admin:transactions")], [b("🎟️ Coupons", "admin:coupons"), b("🔥 Offers", "admin:offers")], [b("🎁 Referrals", "admin:referrals"), b("🔐 Access Control", "admin:access")], [b("📢 Broadcast", "admin:broadcast")], [b("🎁 Demo Settings", "admin:demo_settings")], [b("⚙️ Settings", "admin:settings"), b("💾 Backup", "admin:backup")], [b("⬅️ Back to Menu", "menu")]])


async def edit(callback: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup, *, answer: bool = True) -> None:
    if answer:
        try:
            await callback.answer()
        except TelegramBadRequest as error:
            if "query is too old" not in str(error).lower() and "query id is invalid" not in str(error).lower():
                raise
            log.info("Ignoring expired callback query")
    if not callback.message or not isinstance(callback.message, Message):
        return
    try:
        await callback.message.edit_text(text, reply_markup=keyboard)
    except TelegramBadRequest as error:
        details = str(error).lower()
        if "message is not modified" in details:
            return
        if "there is no text in the message" in details:
            await callback.message.edit_caption(caption=text, reply_markup=keyboard)
            return
        raise


async def edit_message_text_or_caption(message: Message, text: str, keyboard: InlineKeyboardMarkup) -> None:
    try:
        await message.edit_text(text, reply_markup=keyboard)
    except TelegramBadRequest as error:
        if "there is no text" not in str(error).lower():
            raise
        await message.edit_caption(caption=text, reply_markup=keyboard)


async def require_admin(callback: CallbackQuery) -> bool:
    if not admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("❌ Access Denied", show_alert=True)
        return False
    return True


def record_user(message: Message) -> None:
    if not message.from_user:
        return
    user = message.from_user
    with connection() as conn:
        conn.execute("INSERT INTO users(user_id,username,first_name) VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET username=excluded.username,first_name=excluded.first_name,last_seen=CURRENT_TIMESTAMP", (user.id, user.username, user.first_name))


def user_is_banned(user_id: int | None) -> bool:
    if user_id is None:
        return False
    with connection() as conn:
        row = conn.execute("SELECT is_banned FROM users WHERE user_id=?", (user_id,)).fetchone()
    return bool(row and row[0])


def get_product(product_id: int) -> sqlite3.Row | None:
    with connection() as conn:
        return conn.execute("SELECT * FROM products WHERE product_id=?", (product_id,)).fetchone()


def create_internal_order(user_id: int, product_id: int, amount: float) -> int:
    """Create an immutable server-side order snapshot before any user proof exists."""
    internal_order_id = f"ORDER-{uuid.uuid4().hex.upper()}"
    with connection() as conn:
        cursor = conn.execute(
            """INSERT INTO payments(
                order_id,user_id,product_id,amount,expected_amount,currency,status,gateway
            ) VALUES(?,?,?,?,?,?,?,?)""",
            (internal_order_id, user_id, product_id, amount, amount, "INR", "PENDING", GATEWAY_NAME),
        )
        if cursor.lastrowid is None:
            raise RuntimeError("Payment order ID was not generated")
        payment_id = int(cursor.lastrowid)
        conn.execute("UPDATE payments SET payment_id=? WHERE rowid=? AND payment_id IS NULL", (payment_id, payment_id))
    log.info("Payment order created: order=%s payment_id=%s user=%s product=%s amount=%s", internal_order_id, payment_id, user_id, product_id, amount)
    return int(payment_id)


def create_manual_payment_attempt(user_id: int, username: str | None, item: sqlite3.Row) -> int:
    """Snapshot product, amount, and UPI settings before displaying payment controls."""
    internal_order_id = f"UPI-{uuid.uuid4().hex.upper()}"
    upi_id = get_setting("upi_id") or "viralhub@airtel"
    with connection() as conn:
        cursor = conn.execute(
            """INSERT INTO payments(
                order_id,user_id,product_id,amount,expected_amount,currency,status,gateway,
                product_name_snapshot,username_snapshot,upi_id_snapshot
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            (internal_order_id, user_id, item["product_id"], item["price"], item["price"], "INR", "PENDING", "MANUAL_UPI", item["product_name"], username or "", upi_id),
        )
        if cursor.lastrowid is None:
            raise RuntimeError("Manual payment ID was not generated")
        payment_id = int(cursor.lastrowid)
        conn.execute("UPDATE payments SET payment_id=? WHERE rowid=? AND payment_id IS NULL", (payment_id, payment_id))
    log.info("Manual UPI payment created: payment_id=%s user=%s product=%s amount=%s", payment_id, user_id, item["product_id"], item["price"])
    return payment_id


def upi_uri(upi_id: str, amount: float, payment_id: int, product_name: str) -> str:
    params = {
        "pa": upi_id,
        "pn": "ViralHub",
        "am": f"{amount:.2f}".rstrip("0").rstrip("."),
        "cu": "INR",
        "tr": f"VH{payment_id}",
        "tn": product_name[:60],
    }
    return "upi://pay?" + urlencode(params)


def generate_upi_qr(upi_id: str, amount: float, product_name: str, payment_id: int) -> BufferedInputFile:
    uri = upi_uri(upi_id, amount, payment_id, product_name)
    image = qrcode.make(uri)
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return BufferedInputFile(buffer.getvalue(), filename=f"upi_{payment_id}.png")


def url_button(text: str, url: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, url=url)


def payment_options_markup(payment_id: int, product_slug: str, payment_uri: str | None = None) -> InlineKeyboardMarkup:
    """Build the manual-payment controls shown below the generated QR code."""
    return kb([
        [b("📸 I Have Paid", f"payment:paid:{payment_id}")],
        [b("⬅️ Back", "user:premium")],
    ])


def admin_notification_failure_message(error: Exception) -> str:
    details = str(error).lower()
    if ADMIN_ID <= 0:
        return "⚠️ Admin notifications are unavailable because ADMIN_ID is invalid."
    if any(phrase in details for phrase in ("chat not found", "bot can't initiate conversation", "bot was blocked", "user is deactivated", "forbidden")):
        return f"⚠️ Admin notifications are unavailable. The configured admin (Telegram ID {ADMIN_ID}) must open this bot and send /start, and unblock it if necessary."
    if "bad request" in details:
        return f"⚠️ Admin notifications failed because Telegram rejected the configured admin chat (ID {ADMIN_ID}). Verify that ADMIN_ID is the admin's numeric user ID, not a channel ID."
    return "⚠️ Admin notifications failed due to a Telegram error. The technical error was logged; please contact the administrator."


def payment_id_from_callback(data: str) -> int | None:
    if not data:
        return None
    if data.startswith("approve_payment:"):
        raw = data.split(":", 1)[1]
    elif data.startswith("reject_payment:"):
        raw = data.split(":", 1)[1]
    elif data.startswith("payment:"):
        parts = data.split(":")
        if len(parts) >= 3 and parts[1] in {"approve", "reject", "details", "confirm"}:
            raw = parts[2]
        else:
            return None
    else:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def approve_payment_by_admin(admin_id: int, payment_id: int) -> tuple[bool, str]:
    if admin_id != ADMIN_ID:
        return False, "admin_only"
    with connection() as conn:
        payment = conn.execute("SELECT * FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
        if not payment:
            return False, "not_found"
        if payment["status"] == "APPROVED":
            return False, "already_approved"
        if payment["status"] == "REJECTED":
            return False, "already_rejected"
        if payment["status"] != "PENDING":
            return False, "invalid_state"
        if payment["gateway"] != "MANUAL_UPI":
            return False, "gateway_verification_required"
        existing_purchase = conn.execute("SELECT 1 FROM purchases WHERE payment_id=? LIMIT 1", (payment_id,)).fetchone()
        if existing_purchase:
            return False, "duplicate_purchase"
        product = conn.execute("SELECT * FROM products WHERE product_id=?", (payment["product_id"],)).fetchone()
        if not product:
            return False, "product_missing"
        updated = conn.execute(
            "UPDATE payments SET status='APPROVED',paid_amount=amount,approved_at=CURRENT_TIMESTAMP,approved_by=?,updated_at=CURRENT_TIMESTAMP WHERE payment_id=? AND status='PENDING'",
            (admin_id, payment_id),
        ).rowcount
        if not updated:
            return False, "approval_failed"
        expires_at = expiry_for_duration(product["access_duration"])
        conn.execute(
            "INSERT INTO purchases(user_id,product_id,payment_id,status,expires_at) VALUES(?,?,?,'APPROVED',?)",
            (payment["user_id"], payment["product_id"], payment_id, expires_at),
        )
        return True, "approved"


def reject_payment_by_admin(admin_id: int, payment_id: int) -> tuple[bool, str]:
    if admin_id != ADMIN_ID:
        return False, "admin_only"
    with connection() as conn:
        payment = conn.execute("SELECT * FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
        if not payment:
            return False, "not_found"
        if payment["status"] == "APPROVED":
            return False, "already_approved"
        if payment["status"] == "REJECTED":
            return False, "already_rejected"
        if payment["status"] != "PENDING":
            return False, "invalid_state"
        updated = conn.execute(
            "UPDATE payments SET status='REJECTED',rejected_at=CURRENT_TIMESTAMP,rejected_by=?,rejection_reason='Payment rejected by admin',updated_at=CURRENT_TIMESTAMP WHERE payment_id=? AND status='PENDING'",
            (admin_id, payment_id),
        ).rowcount
        if not updated:
            return False, "rejection_failed"
        return True, "rejected"


def webhook_signature_is_valid(raw_body: bytes, signature: str | None) -> bool:
    if not GATEWAY_WEBHOOK_SECRET or not signature:
        return False
    supplied = signature.removeprefix("sha256=")
    expected = hmac.new(GATEWAY_WEBHOOK_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, supplied)


def verify_gateway_webhook(raw_body: bytes, signature: str | None, provider_verified: bool = False) -> tuple[bool, str]:
    """Verify a gateway event without trusting any Telegram/client value."""
    if GATEWAY_NAME == "UNCONFIGURED" or not GATEWAY_API_KEY or not GATEWAY_WEBHOOK_SECRET:
        log.warning("Gateway verification rejected: gateway is not fully configured")
        return False, "gateway_not_configured"
    if not webhook_signature_is_valid(raw_body, signature):
        return False, "invalid_signature"
    try:
        event = json.loads(raw_body)
        payment = event["payment"]
        internal_order_id = str(payment["internal_order_id"])
        gateway_order_id = str(payment["gateway_order_id"])
        gateway_payment_id = str(payment["payment_id"])
        telegram_user_id = int(payment["telegram_user_id"])
        product_id = int(payment["product_id"])
        amount = Decimal(str(payment["amount"]))
        currency = str(payment["currency"]).upper()
        gateway_status = str(payment["status"]).lower()
        event_id = str(event["event_id"])
    except (KeyError, TypeError, ValueError, InvalidOperation, json.JSONDecodeError):
        return False, "malformed_payload"

    with connection() as conn:
        order = conn.execute("SELECT * FROM payments WHERE order_id=?", (internal_order_id,)).fetchone()
        if not order:
            return False, "unknown_order"
        if order["webhook_event_id"] == event_id or order["status"] == "PAID":
            return True, "duplicate"
        expected = Decimal(str(order["expected_amount"] if order["expected_amount"] is not None else order["amount"]))
        checks = {
            "order_mapping": bool(order["gateway_order_id"]) and gateway_order_id == order["gateway_order_id"],
            "user_mapping": telegram_user_id == order["user_id"],
            "product_mapping": product_id == order["product_id"],
            "amount": amount == expected,
            "currency": currency == "INR" and order["currency"] == "INR",
            "captured": gateway_status in {"captured", "paid", "succeeded"},
            "provider_verified": provider_verified or (gateway_order_id, gateway_payment_id) in PROVIDER_VERIFIED_PAYMENTS,
            "not_processed": order["status"] == "PENDING",
        }
        if not all(checks.values()):
            log.warning("Payment verification failed: order=%s checks=%s", internal_order_id, checks)
            terminal_status = gateway_status.upper() if gateway_status.upper() in {"FAILED", "CANCELLED", "REFUNDED"} else "VERIFICATION_FAILED"
            conn.execute("UPDATE payments SET status=?,paid_amount=?,gateway_status=?,payment_id_external=?,webhook_event_id=?,updated_at=CURRENT_TIMESTAMP WHERE payment_id=? AND status='PENDING'", (terminal_status, float(amount), gateway_status, gateway_payment_id, event_id, order["payment_id"]))
            if terminal_status == "REFUNDED":
                conn.execute("UPDATE purchases SET status='REFUNDED' WHERE payment_id=?", (order["payment_id"],))
            return False, "verification_failed"
        conn.execute("UPDATE payments SET status='PAID',paid_amount=?,gateway_order_id=?,gateway_status=?,payment_id_external=?,webhook_event_id=?,verified_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE payment_id=? AND status='PENDING'", (float(amount), gateway_order_id, gateway_status, gateway_payment_id, event_id, order["payment_id"]))
        product_row = conn.execute("SELECT product_name,drive_url,access_duration FROM products WHERE product_id=?", (order["product_id"],)).fetchone()
        conn.execute("INSERT OR IGNORE INTO purchases(user_id,product_id,payment_id,status,expires_at) VALUES(?,?,?,'APPROVED',?)", (order["user_id"], order["product_id"], order["payment_id"], expiry_for_duration(product_row["access_duration"])))
    log.info("Payment verified and purchase created: order=%s payment=%s", internal_order_id, gateway_payment_id)
    return True, json.dumps({"user_id": order["user_id"], "product_name": product_row["product_name"], "drive_url": product_row["drive_url"]})


async def process_gateway_webhook(raw_body: bytes, signature: str | None) -> tuple[int, str]:
    """Process one signed gateway event and deliver only after atomic verification."""
    if not webhook_signature_is_valid(raw_body, signature):
        log.warning("Gateway webhook rejected before provider lookup: reason=invalid_signature")
        return 400, "invalid_signature"
    try:
        payment = json.loads(raw_body)["payment"]
        gateway_order_id = str(payment["gateway_order_id"])
        gateway_payment_id = str(payment["payment_id"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return 400, "malformed_payload"
    if not await payment_gateway.verify_payment(gateway_order_id, gateway_payment_id):
        log.warning("Gateway provider lookup rejected payment=%s", gateway_payment_id)
        return 400, "provider_verification_failed"
    PROVIDER_VERIFIED_PAYMENTS.add((gateway_order_id, gateway_payment_id))
    verified, result = verify_gateway_webhook(raw_body, signature, provider_verified=True)
    if not verified:
        log.warning("Gateway webhook rejected: reason=%s", result)
        return 400, result
    if result == "duplicate":
        log.info("Duplicate gateway webhook ignored")
        return 200, result
    delivery = json.loads(result)
    await bot.send_message(delivery["user_id"], f"✅ Payment Verified!\n\n📦 Product: {delivery['product_name']}\n\nYour premium access is ready:\n🔗 {delivery['drive_url'] or 'Link is not configured yet.'}")
    return 200, "paid"


async def gateway_webhook(request: web.Request) -> web.Response:
    raw_body = await request.read()
    status, result = await process_gateway_webhook(raw_body, request.headers.get("X-Webhook-Signature"))
    return web.json_response({"status": result}, status=status)


async def start_webhook_server() -> None:
    app = web.Application()
    app.router.add_post("/payments/webhook", gateway_webhook)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, WEBHOOK_HOST, WEBHOOK_PORT)
    try:
        await site.start()
    except OSError as error:
        log.error("Payment webhook server could not bind %s:%s: %s", WEBHOOK_HOST, WEBHOOK_PORT, error)
        await runner.cleanup()
        return
    log.info("Payment webhook server listening on %s:%s", WEBHOOK_HOST, WEBHOOK_PORT)


def products(active_only: bool = False) -> list[sqlite3.Row]:
    query = "SELECT * FROM products" + (" WHERE is_active=1" if active_only else "") + " ORDER BY product_id"
    with connection() as conn:
        return conn.execute(query).fetchall()


def catalogue_products() -> list[sqlite3.Row]:
    with connection() as conn:
        return conn.execute("SELECT * FROM products WHERE is_active=1 ORDER BY product_id").fetchall()


def premium_menu() -> InlineKeyboardMarkup:
    catalogue = catalogue_products()
    rows = [[b(item["product_name"] + f" — {money(item['price'])}", f"buy:{item['product_id']}")] for item in catalogue]
    return kb(rows + [[b("⬅️ Back", "menu")]])


def categories(active_only: bool = False) -> list[sqlite3.Row]:
    query = "SELECT * FROM categories" + (" WHERE is_active=1" if active_only else "") + " ORDER BY sort_order, category_id"
    with connection() as conn:
        return conn.execute(query).fetchall()


def product_categories(product_id: int) -> list[int]:
    with connection() as conn:
        rows = conn.execute("SELECT category_id FROM product_categories WHERE product_id=? ORDER BY category_id", (product_id,)).fetchall()
    return [row[0] for row in rows]


def set_product_categories(product_id: int, category_ids: list[int]) -> None:
    with connection() as conn:
        conn.execute("DELETE FROM product_categories WHERE product_id=?", (product_id,))
        for category_id in dict.fromkeys(category_ids):
            if category_id:
                conn.execute("INSERT INTO product_categories(product_id, category_id) VALUES(?, ?)", (product_id, category_id))


def dashboard_stats() -> str:
    with connection() as conn:
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        new_users_today = conn.execute("SELECT COUNT(*) FROM users WHERE date(created_at)=date('now')").fetchone()[0]
        total_purchases = conn.execute("SELECT COUNT(*) FROM purchases WHERE status='APPROVED'").fetchone()[0]
        pending = conn.execute("SELECT COUNT(*) FROM payments WHERE status='PENDING'").fetchone()[0]
        approved = conn.execute("SELECT COUNT(*) FROM payments WHERE status='APPROVED'").fetchone()[0]
        rejected = conn.execute("SELECT COUNT(*) FROM payments WHERE status='REJECTED'").fetchone()[0]
        total_revenue = conn.execute("SELECT COALESCE(SUM(paid_amount), 0) FROM payments WHERE status='PAID' OR status='APPROVED'").fetchone()[0]
        today_revenue = conn.execute("SELECT COALESCE(SUM(paid_amount), 0) FROM payments WHERE (status='PAID' OR status='APPROVED') AND date(updated_at)=date('now')").fetchone()[0]
        weekly_revenue = conn.execute("SELECT COALESCE(SUM(paid_amount), 0) FROM payments WHERE (status='PAID' OR status='APPROVED') AND updated_at>=datetime('now','-7 day')").fetchone()[0]
        monthly_revenue = conn.execute("SELECT COALESCE(SUM(paid_amount), 0) FROM payments WHERE (status='PAID' OR status='APPROVED') AND updated_at>=datetime('now','-30 day')").fetchone()[0]
        top_product = conn.execute("SELECT p.product_name, COUNT(*) AS n FROM purchases pu JOIN products p ON p.product_id=pu.product_id GROUP BY p.product_id ORDER BY n DESC LIMIT 3").fetchall()
        recent = conn.execute("SELECT payment_id,user_id,product_id,amount,status,created_at FROM payments ORDER BY created_at DESC LIMIT 5").fetchall()
        product_views = conn.execute("SELECT COUNT(*) FROM product_analytics WHERE event_type='product_view'").fetchone()[0]
        buy_clicks = conn.execute("SELECT COUNT(*) FROM product_analytics WHERE event_type='buy_click'").fetchone()[0]
        payment_attempts = conn.execute("SELECT COUNT(*) FROM product_analytics WHERE event_type='payment_attempt'").fetchone()[0]
        approved_purchases = conn.execute("SELECT COUNT(*) FROM purchases WHERE status='APPROVED'").fetchone()[0]
        conversion = 0.0
        if buy_clicks:
            conversion = (approved_purchases / buy_clicks) * 100
    top_line = ", ".join(f"{row['product_name']}: {row['n']}" for row in top_product) if top_product else "None"
    recent_line = "\n".join(f"#{r['payment_id']} | User {r['user_id']} | {money(r['amount'])} | {r['status']}" for r in recent) if recent else "No recent payments."
    return (
        "📊 ADMIN DASHBOARD\n\n"
        f"👥 Total Users: {total_users}\n"
        f"🆕 New Users Today: {new_users_today}\n"
        f"📦 Total Purchases: {total_purchases}\n"
        f"⏳ Pending Payments: {pending}\n"
        f"✅ Approved Payments: {approved}\n"
        f"❌ Rejected Payments: {rejected}\n"
        f"💰 Total Revenue: {money(float(total_revenue))}\n"
        f"📅 Today Revenue: {money(float(today_revenue))}\n"
        f"📆 Weekly Revenue: {money(float(weekly_revenue))}\n"
        f"🗓️ Monthly Revenue: {money(float(monthly_revenue))}\n"
        f"🔥 Top Products: {top_line}\n\n"
        f"👀 Product Views: {product_views}\n"
        f"🖱️ Buy Clicks: {buy_clicks}\n"
        f"💳 Payment Attempts: {payment_attempts}\n"
        f"✅ Approved Purchases: {approved_purchases}\n"
        f"📈 Conversion Rate: {conversion:.2f}%\n\n"
        f"🧾 Recent Payments:\n{recent_line}"
    )


@dp.message(CommandStart())
async def start(message: Message) -> None:
    record_user(message)
    if user_is_banned(message.from_user.id if message.from_user else None):
        await message.answer("❌ Your account is not permitted to use this bot.")
        return
    if maintenance_enabled() and not admin(message.from_user.id if message.from_user else None):
        await message.answer("🛠️ Bot is temporarily under maintenance.\nPlease try again later.")
        return
    await message.answer(WELCOME_TEXT, reply_markup=main_menu())


@dp.message(Command("admin"))
async def admin_command(message: Message) -> None:
    if not admin(message.from_user.id if message.from_user else None):
        await message.reply("❌ Access Denied")
        return
    record_user(message)
    await message.answer("👨‍💻 ADMIN PANEL", reply_markup=admin_menu())


@dp.callback_query(F.data == "menu")
async def menu_callback(callback: CallbackQuery) -> None:
    await edit(callback, "What would you like to explore?", main_menu())


@dp.callback_query(F.data == "user:premium")
async def premium_callback(callback: CallbackQuery) -> None:
    await edit(callback, "💎 PREMIUM\n\nChoose a pack:", premium_menu())


@dp.callback_query(F.data.startswith("product:"))
async def product_callback(callback: CallbackQuery) -> None:
    if maintenance_enabled() and not admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("🛠️ Bot is temporarily under maintenance.", show_alert=True)
        return
    slug = (callback.data or "").split(":", 1)[1]
    with connection() as conn:
        item = conn.execute("SELECT * FROM products WHERE slug=? AND is_active=1", (slug,)).fetchone()
    if not item:
        await callback.answer("Product unavailable.", show_alert=True)
        return
    record_analytics("product_view", item["product_id"], callback.from_user.id if callback.from_user else None)
    buttons = [[b("💳 Buy Now", f"buy:{item['product_id']}")]]
    if item["preview_url"]:
        buttons.append([url_button("👁️ Preview", item["preview_url"])])
    buttons.append([b("⬅️ Back", "menu")])
    await edit(callback, f"{item['product_name']}\n\n{item['description']}\n\n💰 Price: {money(item['price'])}", kb(buttons))


@dp.callback_query(F.data == "user:demo")
async def demo_callback(callback: CallbackQuery) -> None:
    if maintenance_enabled() and not admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("🛠️ Bot is temporarily under maintenance.", show_alert=True)
        return
    await callback.answer()
    errors = demo_configuration_errors()
    if errors:
        if callback.message:
            message = "🎁 Free Demo is currently unavailable.\n\n" + ("Demo is disabled." if errors == ["Demo is disabled."] else "The Demo Channel or content is not configured correctly. Please contact the administrator.")
            await callback.message.answer(message, reply_markup=kb([[b("⬅️ Back", "menu")]]))
        return
    _, invite_link, _, _ = demo_settings()
    if callback.message:
        await callback.message.answer("🎁 Free Demo\n\nJoin the Demo Channel, then confirm your membership to unlock the demo.", reply_markup=kb([[url_button("📢 Join Channel", invite_link)], [b("✅ I've Joined", "demo:verify")], [b("⬅️ Back", "menu")]]))


async def deliver_demo(callback: CallbackQuery) -> None:
    _, _, content_link, _ = demo_settings()
    if callback.message:
        await callback.message.answer(f"🎬 Demo unlocked!\n\n🔗 {content_link}", reply_markup=kb([[b("⬅️ Back", "menu")]]))


@dp.callback_query(F.data == "demo:verify")
async def demo_verify_callback(callback: CallbackQuery) -> None:
    if maintenance_enabled() and not admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("🛠️ Bot is temporarily under maintenance.", show_alert=True)
        return
    if not callback.from_user or demo_configuration_errors():
        await callback.answer("Demo is unavailable or disabled. Please contact the administrator.", show_alert=True)
        return
    if not await user_has_joined_demo_channel(callback.from_user.id):
        await callback.answer("Please join the Demo Channel first, then try again.", show_alert=True)
        return
    record_analytics("demo_unlocked", user_id=callback.from_user.id)
    await callback.answer("✅ Membership verified")
    await deliver_demo(callback)


@dp.callback_query(F.data.startswith("buy:"))
async def buy_callback(callback: CallbackQuery) -> None:
    if maintenance_enabled() and not admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("🛠️ Bot is temporarily under maintenance.", show_alert=True)
        return
    if not callback.from_user:
        await callback.answer("Unable to start payment. Please try again.", show_alert=True)
        return
    if user_is_banned(callback.from_user.id):
        await callback.answer("❌ Your account is not permitted to use this bot.", show_alert=True)
        return
    try:
        prefix, raw_product_id = (callback.data or "").split(":", 1)
        if prefix != "buy":
            raise ValueError("unexpected callback prefix")
        product_id = int(raw_product_id)
    except (ValueError, TypeError):
        await callback.answer("Product unavailable.", show_alert=True)
        return
    item = get_product(product_id)
    if not item or not item["is_active"]:
        await callback.answer("Product unavailable.", show_alert=True)
        return
    await callback.answer()
    try:
        payment_id = create_manual_payment_attempt(callback.from_user.id, callback.from_user.username, item)
        record_analytics("payment_attempt", item["product_id"], callback.from_user.id, payment_id, float(item["price"]))
        with connection() as conn:
            payment = conn.execute(
                "SELECT amount,upi_id_snapshot,product_name_snapshot FROM payments WHERE payment_id=? AND user_id=?",
                (payment_id, callback.from_user.id),
            ).fetchone()
        if not payment:
            raise LookupError(f"new payment {payment_id} was not found")

        text = f"{item['product_name']}\n\n💰 Price: {money(payment['amount'])}"
        payment_uri = upi_uri(payment["upi_id_snapshot"], float(payment["amount"]), payment_id, payment["product_name_snapshot"])
        if callback.message:
            await callback.message.answer_photo(
                generate_upi_qr(payment["upi_id_snapshot"], float(payment["amount"]), payment["product_name_snapshot"], payment_id),
                caption=(
                    f"{text}\n\n📱 Scan QR to Pay\n\n💵 Amount: {money(payment['amount'])}"
                    f"\n🏦 UPI: {payment['upi_id_snapshot']}\n🧾 Payment ID: {payment_id}"
                    f"\n\n{get_setting('payment_instructions')}"
                ),
                reply_markup=payment_options_markup(payment_id, item["slug"], payment_uri),
            )
    except Exception:
        log.exception(
            "Buy Now callback failed: user=%s product=%s callback_data=%r",
            callback.from_user.id,
            product_id,
            callback.data,
        )
        if callback.message:
            try:
                await callback.message.answer("Unable to start payment. Please try again.", reply_markup=kb([[b("⬅️ Back", f"product:{item['slug']}")]]))
            except Exception:
                log.exception("Failed to send Buy Now fallback: user=%s product=%s", callback.from_user.id, product_id)


@dp.callback_query(F.data.startswith("payment:submit:"))
async def payment_submit(callback: CallbackQuery) -> None:
    try:
        payment_id = int((callback.data or "").split(":")[-1])
    except (IndexError, TypeError, ValueError):
        await callback.answer("Payment attempt unavailable.", show_alert=True)
        return
    await send_upi_payment(callback, payment_id)


@dp.callback_query(F.data.startswith("payment:qr:"))
async def payment_qr(callback: CallbackQuery) -> None:
    if user_is_banned(callback.from_user.id if callback.from_user else None):
        await callback.answer("❌ Your account is not permitted to use this bot.", show_alert=True)
        return
    try:
        payment_id = int((callback.data or "").split(":")[-1])
    except (IndexError, ValueError):
        await callback.answer("Payment attempt unavailable.", show_alert=True)
        return
    with connection() as conn:
        payment = conn.execute("SELECT pay.*,p.product_name,p.slug FROM payments pay JOIN products p ON p.product_id=pay.product_id WHERE pay.payment_id=? AND pay.user_id=?", (payment_id, callback.from_user.id)).fetchone()
    if not payment or payment["status"] != "PENDING":
        await callback.answer("Payment attempt unavailable.", show_alert=True)
        return
    await callback.answer()
    if callback.message:
        await callback.message.answer_photo(
            generate_upi_qr(payment["upi_id_snapshot"], float(payment["amount"]), payment["product_name"], payment_id),
            caption=f"📱 Scan to Pay\n\n💰 Amount: {money(payment['amount'])}\n📱 UPI: {payment['upi_id_snapshot']}\n🧾 Payment ID: {payment_id}\n\nOpening the UPI app does not verify payment.",
            reply_markup=payment_options_markup(
                payment_id,
                payment["slug"],
                upi_uri(payment["upi_id_snapshot"], float(payment["amount"]), payment_id, payment["product_name"]),
            ),
        )


async def send_upi_payment(callback: CallbackQuery, product_id: int) -> None:
    item = get_product(product_id)
    if not item or not item["is_active"]:
        await callback.answer("Product unavailable.", show_alert=True)
        return
    payment_id = create_manual_payment_attempt(callback.from_user.id, callback.from_user.username, item)
    record_analytics("payment_attempt", item["product_id"], callback.from_user.id, payment_id, float(item["price"]))
    with connection() as conn:
        payment = conn.execute(
            "SELECT amount,upi_id_snapshot,product_name_snapshot FROM payments WHERE payment_id=? AND user_id=?",
            (payment_id, callback.from_user.id),
        ).fetchone()
    if not payment:
        await callback.answer("Payment attempt unavailable.", show_alert=True)
        return
    await callback.answer()
    if callback.message:
        await callback.message.answer_photo(
            generate_upi_qr(payment["upi_id_snapshot"], float(payment["amount"]), payment["product_name_snapshot"], payment_id),
            caption=f"📱 Scan to Pay\n\n💰 Amount: {money(payment['amount'])}\n📱 UPI: {payment['upi_id_snapshot']}\n🧾 Payment ID: {payment_id}\n\nOpening the UPI app does not verify payment.",
            reply_markup=payment_options_markup(
                payment_id,
                item["slug"],
                upi_uri(payment["upi_id_snapshot"], float(payment["amount"]), payment_id, payment["product_name_snapshot"]),
            ),
        )


@dp.callback_query(F.data.startswith("payment:paid:"))
async def payment_paid(callback: CallbackQuery) -> None:
    if user_is_banned(callback.from_user.id if callback.from_user else None):
        await callback.answer("❌ Your account is not permitted to use this bot.", show_alert=True)
        return
    try:
        payment_id = int((callback.data or "").split(":")[-1])
    except (IndexError, ValueError):
        await callback.answer("Payment attempt unavailable.", show_alert=True)
        return
    with connection() as conn:
        payment = conn.execute("SELECT payment_id,user_id,status FROM payments WHERE payment_id=?", (payment_id,)).fetchone()
    if not payment or payment["user_id"] != callback.from_user.id or payment["status"] != "PENDING":
        await callback.answer("Payment attempt unavailable.", show_alert=True)
        return
    STATE[callback.from_user.id] = ("manual_screenshot", payment_id, None)
    await callback.answer()
    if callback.message:
        await callback.message.answer("📸 Please send your payment screenshot here.")


@dp.callback_query(F.data.startswith("manual:submit:"))
async def manual_payment_submit(callback: CallbackQuery) -> None:
    try:
        product_id = int((callback.data or "").split(":")[-1])
    except (IndexError, ValueError):
        await callback.answer("Product unavailable.", show_alert=True)
        return
    item = get_product(product_id)
    if not item or not item["is_active"]:
        await callback.answer("Product unavailable.", show_alert=True)
        return
    await send_upi_payment(callback, product_id)


@dp.message(F.photo)
async def screenshot(message: Message) -> None:
    await process_payment_proof(message, message.photo[-1].file_id if message.photo else None, "photo")


@dp.message(F.document)
async def screenshot_document(message: Message) -> None:
    if message.document and message.document.mime_type and message.document.mime_type.startswith("image/"):
        await process_payment_proof(message, message.document.file_id, "document")
    elif message.from_user and message.from_user.id in STATE:
        await message.answer("📸 Please send an image screenshot or image document.")


async def process_payment_proof(message: Message, file_id: str | None, media_kind: str = "photo") -> None:
    if not file_id:
        return
    if not message.from_user or message.from_user.id not in STATE:
        return
    state, payment_id, _ = STATE[message.from_user.id]
    if state != "manual_screenshot" or not payment_id:
        return
    with connection() as conn:
        payment = conn.execute("SELECT pay.*,p.product_name FROM payments pay JOIN products p ON p.product_id=pay.product_id WHERE pay.payment_id=? AND pay.user_id=?", (payment_id, message.from_user.id)).fetchone()
    if not payment or payment["status"] != "PENDING":
        await message.answer("This payment attempt is no longer pending.")
        return
    with connection() as conn:
        conn.execute("UPDATE payments SET screenshot_file_id=?,updated_at=CURRENT_TIMESTAMP WHERE payment_id=? AND status='PENDING'", (file_id, payment_id))
    admin_caption = f"💰 NEW PAYMENT\n\n👤 User: @{payment['username_snapshot'] or 'unknown'}\n🆔 Telegram ID: {message.from_user.id}\n🎬 Product: {payment['product_name_snapshot'] or payment['product_name']}\n💵 Amount: {money(payment['amount'])}\n🧾 Payment ID: {payment_id}\n🕒 Submitted: {payment['created_at']}\n⏳ Status: PENDING"
    admin_keyboard = kb([[b("✅ APPROVE", f"approve_payment:{payment_id}"), b("❌ REJECT", f"reject_payment:{payment_id}")], [b("🔎 DETAILS", f"payment:details:{payment_id}")]])
    try:
        if media_kind == "document":
            await bot.send_document(ADMIN_ID, file_id, caption=admin_caption, reply_markup=admin_keyboard)
        else:
            await bot.send_photo(ADMIN_ID, file_id, caption=admin_caption, reply_markup=admin_keyboard)
    except Exception as error:
        log.exception("Failed to notify admin about payment proof: payment_id=%s error=%s", payment_id, error)
        try:
            await bot.send_message(ADMIN_ID, f"⚠️ PAYMENT SCREENSHOT ATTACHMENT FAILED\n\n{admin_caption}\n\nTelegram error: {error}", reply_markup=admin_keyboard)
        except Exception as fallback_error:
            log.exception("Failed to send admin payment fallback: payment_id=%s error=%s", payment_id, fallback_error)
            await message.answer(admin_notification_failure_message(fallback_error))
            return
        await message.answer("⚠️ Your screenshot was saved, but Telegram could not deliver the attachment. The payment details were sent to the configured admin as text.")
        return
    STATE.pop(message.from_user.id, None)
    await message.answer("⏳ Payment screenshot received.\nYour payment is pending admin verification.")


@dp.callback_query(F.data == "user:purchases")
async def purchases(callback: CallbackQuery) -> None:
    if maintenance_enabled() and not admin(callback.from_user.id if callback.from_user else None):
        await callback.answer("🛠️ Bot is temporarily under maintenance.", show_alert=True)
        return
    await callback.answer()
    with connection() as conn:
        rows = conn.execute(f"SELECT p.product_name,p.product_id,pu.purchase_id,pu.purchased_at,pu.expires_at,pu.status FROM purchases pu JOIN payments pay ON pay.payment_id=pu.payment_id JOIN products p ON p.product_id=pu.product_id WHERE pu.user_id=? AND pu.status='APPROVED' AND {payment_grants_access_sql()} ORDER BY pu.purchased_at DESC", (callback.from_user.id,)).fetchall()
    text = "📦 MY PURCHASES\n\n" + ("\n".join(f"• {row['product_name']} | {'Active' if is_purchase_active(row) else 'Expired'} | {row['expires_at'] or 'Lifetime'}" for row in rows) if rows else "No approved purchases yet.")
    await edit(callback, text, kb([[b(f"🔐 Open Content: {row['product_name']}", f"restore:{row['product_id']}")] for row in rows] + [[b("🔄 Restore Purchase", "user:restore")], [b("⬅️ Back", "menu")]]))


@dp.callback_query(F.data.startswith("restore:"))
async def restore(callback: CallbackQuery) -> None:
    if user_is_banned(callback.from_user.id if callback.from_user else None):
        await callback.answer("❌ Your account is not permitted to use this bot.", show_alert=True)
        return
    try:
        product_id = int((callback.data or "").split(":")[-1])
    except (IndexError, ValueError):
        await callback.answer("No approved purchase found.", show_alert=True)
        return
    with connection() as conn:
        row = conn.execute(f"SELECT p.product_name,p.drive_url,pu.purchase_id,pu.expires_at,pu.status,p.product_id FROM purchases pu JOIN payments pay ON pay.payment_id=pu.payment_id JOIN products p ON p.product_id=pu.product_id WHERE pu.user_id=? AND pu.product_id=? AND pu.status='APPROVED' AND {payment_grants_access_sql()} LIMIT 1", (callback.from_user.id, product_id)).fetchone()
    if not row:
        log_access(callback.from_user.id, product_id, "open", False)
        await callback.answer("No approved purchase found.", show_alert=True)
        return
    if not is_purchase_active(row):
        log_access(callback.from_user.id, product_id, "open", False)
        await callback.answer("This purchase has expired or been revoked.", show_alert=True)
        return
    create_access_token(callback.from_user.id, product_id, row["purchase_id"], row["expires_at"])
    log_access(callback.from_user.id, product_id, "open", True)
    await callback.answer()
    if callback.message:
        await callback.message.answer(f"✅ {row['product_name']}\n\n🔗 {row['drive_url'] or 'Link not configured yet.'}")


@dp.callback_query(F.data.in_({"user:restore", "user:help", "user:offers", "user:account", "user:referral", "user:how"}))
async def user_help(callback: CallbackQuery) -> None:
    if callback.data == "user:help":
        text = f"❓ HELP\n\n{get_setting('support')}\n\nHow to buy: choose a product, use the configured payment method, and wait for verification."
    elif callback.data == "user:how":
        text = "ℹ️ HOW IT WORKS\n\n1. Choose a product.\n2. Pay the exact displayed amount.\n3. The server verifies payment.\n4. Approved access appears in My Purchases."
    elif callback.data == "user:account":
        with connection() as conn:
            user = conn.execute("SELECT first_name,username,user_id FROM users WHERE user_id=?", (callback.from_user.id,)).fetchone()
            count = conn.execute("SELECT COUNT(*) FROM purchases WHERE user_id=? AND status='APPROVED'", (callback.from_user.id,)).fetchone()[0]
        text = f"👤 MY ACCOUNT\n\nName: {user['first_name'] if user else '-'}\nPurchases: {count}"
    elif callback.data == "user:referral":
        with connection() as conn:
            row = conn.execute("SELECT referral_code FROM users WHERE user_id=?", (callback.from_user.id,)).fetchone()
            code = row[0] if row else f"VH{callback.from_user.id}"
            conn.execute("UPDATE users SET referral_code=? WHERE user_id=?", (code, callback.from_user.id))
        text = f"🎁 REFER & EARN\n\nYour referral code: {code}\nShare it with friends. Self-referrals and duplicate rewards are blocked."
    elif callback.data == "user:offers":
        with connection() as conn:
            rows = conn.execute("SELECT o.title,p.product_name,o.discount_value,o.discount_type,o.expires_at FROM offers o JOIN products p ON p.product_id=o.product_id WHERE o.is_active=1 AND o.expires_at>datetime('now') ORDER BY o.expires_at").fetchall()
        text = "🎟️ OFFERS\n\n" + ("\n".join(f"{r['title']}\n{r['product_name']} - {r['discount_value']}{'%' if r['discount_type']=='percent' else ''} until {r['expires_at']}" for r in rows) if rows else "No active offers right now.")
    else:
        text = "🔄 Use My Purchases to restore approved access."
    await edit(callback, text, kb([[b("🏠 Main Menu", "menu")]]))


async def dashboard() -> str:
    with connection() as conn:
        users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        revenue = conn.execute("SELECT COALESCE(SUM(paid_amount),0) FROM payments WHERE status='PAID'").fetchone()[0]
        purchased = conn.execute("SELECT COUNT(*) FROM purchases WHERE status='APPROVED'").fetchone()[0]
        pending = conn.execute("SELECT COUNT(*) FROM payments WHERE status='PENDING'").fetchone()[0]
        best = conn.execute("SELECT p.product_name,COUNT(*) n FROM purchases pu JOIN products p ON p.product_id=pu.product_id GROUP BY p.product_id ORDER BY n DESC LIMIT 1").fetchone()
    return f"📊 DASHBOARD\n\n👥 Total Users: {users}\n💰 Total Revenue: {money(revenue)}\n📦 Total Purchases: {purchased}\n⏳ Pending Payments: {pending}\n🔥 Best Selling Product: {best['product_name'] if best else 'None'}"


ANALYTICS_PERIODS = {
    "today": "Today",
    "7d": "Last 7 Days",
    "30d": "Last 30 Days",
    "all": "All Time",
}


def analytics_time_clause(column_name: str, period: str) -> str:
    if period == "today":
        return f"date({column_name})=date('now')"
    if period == "7d":
        return f"{column_name} >= datetime('now','-7 day')"
    if period == "30d":
        return f"{column_name} >= datetime('now','-30 day')"
    return "1=1"


def analytics_dashboard(period: str = "all") -> str:
    period = period if period in ANALYTICS_PERIODS else "all"
    created_filter = analytics_time_clause("created_at", period)
    last_seen_filter = analytics_time_clause("last_seen", period)
    with connection() as conn:
        total_users = conn.execute(f"SELECT COUNT(*) FROM users WHERE {created_filter}").fetchone()[0]
        active_users = conn.execute(f"SELECT COUNT(*) FROM users WHERE {last_seen_filter}").fetchone()[0]
        demo_users = conn.execute(f"SELECT COUNT(DISTINCT user_id) FROM product_analytics WHERE event_type='demo_unlocked' AND user_id IS NOT NULL AND {created_filter}").fetchone()[0]
        product_views = conn.execute(f"SELECT COUNT(*) FROM product_analytics WHERE event_type='product_view' AND {created_filter}").fetchone()[0]
        payment_attempts = conn.execute(f"SELECT COUNT(*) FROM payments WHERE {created_filter}").fetchone()[0]
        pending_payments = conn.execute(f"SELECT COUNT(*) FROM payments WHERE status='PENDING' AND {created_filter}").fetchone()[0]
        successful_purchases = conn.execute(f"SELECT COUNT(*) FROM purchases WHERE status='APPROVED' AND {analytics_time_clause('purchased_at', period)}").fetchone()[0]
        rejected_payments = conn.execute(f"SELECT COUNT(*) FROM payments WHERE status='REJECTED' AND {created_filter}").fetchone()[0]
        revenue = conn.execute(
            f"""SELECT COALESCE(SUM(COALESCE(pay.paid_amount,pay.amount)),0)
                FROM purchases pu JOIN payments pay ON pay.payment_id=pu.payment_id
                WHERE pu.status='APPROVED' AND pay.status IN ('PAID','APPROVED')
                  AND {analytics_time_clause('pu.purchased_at', period)}"""
        ).fetchone()[0]
        repeat_customers = conn.execute(
            f"""SELECT COUNT(*) FROM (
                    SELECT pu.user_id FROM purchases pu
                    WHERE pu.status='APPROVED' AND {analytics_time_clause('pu.purchased_at', period)}
                    GROUP BY pu.user_id HAVING COUNT(*) > 1
                )"""
        ).fetchone()[0]

        product_lines = []
        for slug, _, _, _ in CATALOGUE_PRODUCTS:
            product = conn.execute("SELECT product_id,product_name FROM products WHERE slug=?", (slug,)).fetchone()
            if not product:
                continue
            views = conn.execute(
                f"SELECT COUNT(*) FROM product_analytics WHERE event_type='product_view' AND product_id=? AND {created_filter}",
                (product["product_id"],),
            ).fetchone()[0]
            purchases = conn.execute(
                f"SELECT COUNT(*) FROM purchases WHERE product_id=? AND status='APPROVED' AND {analytics_time_clause('purchased_at', period)}",
                (product["product_id"],),
            ).fetchone()[0]
            product_revenue = conn.execute(
                f"""SELECT COALESCE(SUM(COALESCE(pay.paid_amount,pay.amount)),0)
                    FROM purchases pu JOIN payments pay ON pay.payment_id=pu.payment_id
                    WHERE pu.product_id=? AND pu.status='APPROVED' AND pay.status IN ('PAID','APPROVED')
                      AND {analytics_time_clause('pu.purchased_at', period)}""",
                (product["product_id"],),
            ).fetchone()[0]
            product_lines.append(f"{product['product_name']}\n• Views: {views}\n• Purchases: {purchases}\n• Revenue: {money(float(product_revenue))}")

    conversion_rate = (successful_purchases / payment_attempts * 100) if payment_attempts else 0.0
    products_text = "\n\n".join(product_lines) if product_lines else "No catalogue products configured."
    return (
        "📊 VIRAL HUB ANALYTICS\n"
        f"\n🗓️ Period: {ANALYTICS_PERIODS[period]}\n\n"
        f"👥 Total Users: {total_users}\n"
        f"🟢 Active Users: {active_users}\n"
        f"🎁 Demo Users: {demo_users}\n"
        f"💎 Premium/Product Views: {product_views}\n"
        f"💳 Payment Attempts: {payment_attempts}\n"
        f"⏳ Pending Payments: {pending_payments}\n"
        f"✅ Successful Purchases: {successful_purchases}\n"
        f"❌ Rejected Payments: {rejected_payments}\n"
        f"💰 Total Revenue: {money(float(revenue))}\n"
        f"🔄 Repeat Customers: {repeat_customers}\n"
        f"📈 Conversion Rate: {conversion_rate:.2f}%\n\n"
        "PRODUCT PERFORMANCE\n\n"
        f"{products_text}"
    )


def analytics_menu(period: str = "all") -> InlineKeyboardMarkup:
    period = period if period in ANALYTICS_PERIODS else "all"
    buttons = [b(("✅ " if key == period else "") + label, f"admin:analytics:{key}") for key, label in ANALYTICS_PERIODS.items()]
    return kb([buttons[:2], buttons[2:], [b("⬅️ Back", "admin:menu")]])


@dp.callback_query(F.data.startswith("approve_payment:"))
async def approve_payment_callback(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer("❌ Approval failed. Please try again.", show_alert=True)
        return
    payment_id = payment_id_from_callback(callback.data or "")
    if payment_id is None:
        await callback.answer("❌ Approval failed. Please try again.", show_alert=True)
        return
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Admin only", show_alert=True)
        return
    ok, status = approve_payment_by_admin(callback.from_user.id, payment_id)
    if not ok:
        if status == "not_found":
            await callback.answer("❌ Payment not found", show_alert=True)
        elif status == "already_approved":
            await callback.answer("ℹ️ Payment already approved", show_alert=True)
        elif status == "already_rejected":
            await callback.answer("❌ This payment was already rejected", show_alert=True)
        elif status == "admin_only":
            await callback.answer("❌ Admin only", show_alert=True)
        else:
            await callback.answer("❌ Approval failed. Please try again.", show_alert=True)
        return
    with connection() as conn:
        payment = conn.execute("SELECT pay.*,p.product_name,p.drive_url FROM payments pay JOIN products p ON p.product_id=pay.product_id WHERE pay.payment_id=?", (payment_id,)).fetchone()
    if not payment:
        await callback.answer("❌ Payment not found", show_alert=True)
        return
    user_name = f"@{payment['username_snapshot']}" if payment['username_snapshot'] else f"User {payment['user_id']}"
    admin_text = (
        "💰 PAYMENT APPROVED\n\n"
        f"👤 User: {user_name}\n"
        f"🎬 Product: {payment['product_name']}\n"
        f"💵 Amount: {money(payment['amount'])}\n"
        f"🧾 Payment ID: {payment_id}\n"
        "✅ Status: APPROVED"
    )
    try:
        await bot.send_message(
            payment["user_id"],
            f"🎉 Payment Approved!\n\n💎 Product: {payment['product_name']}\n💰 Paid: {money(payment['amount'])}\n\n🔓 Your premium access is now unlocked.\n🔗 {payment['drive_url'] or 'Link not configured yet.'}",
        )
    except Exception as exc:
        log.exception("Failed to notify user after payment approval: payment_id=%s user_id=%s", payment_id, payment["user_id"])
    message = callback.message
    if isinstance(message, Message):
        try:
            await edit_message_text_or_caption(message, admin_text, kb([[b("⬅️ Back", "admin:pending")]]))
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
    await callback.answer("✅ Payment approved successfully.")


@dp.callback_query(F.data.startswith("reject_payment:"))
async def reject_payment_callback(callback: CallbackQuery) -> None:
    if not callback.from_user:
        await callback.answer("❌ Approval failed. Please try again.", show_alert=True)
        return
    payment_id = payment_id_from_callback(callback.data or "")
    if payment_id is None:
        await callback.answer("❌ Approval failed. Please try again.", show_alert=True)
        return
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("❌ Admin only", show_alert=True)
        return
    ok, status = reject_payment_by_admin(callback.from_user.id, payment_id)
    if not ok:
        if status == "not_found":
            await callback.answer("❌ Payment not found", show_alert=True)
        elif status == "already_approved":
            await callback.answer("ℹ️ Payment already approved", show_alert=True)
        elif status == "already_rejected":
            await callback.answer("❌ This payment was already rejected", show_alert=True)
        else:
            await callback.answer("❌ Approval failed. Please try again.", show_alert=True)
        return
    with connection() as conn:
        payment = conn.execute("SELECT pay.*,p.product_name,p.drive_url FROM payments pay JOIN products p ON p.product_id=pay.product_id WHERE pay.payment_id=?", (payment_id,)).fetchone()
    if payment:
        try:
            await bot.send_message(payment["user_id"], "❌ Payment rejected. No premium link was delivered. Please try again with a valid payment.")
        except Exception as exc:
            log.exception("Failed to notify user after payment rejection: payment_id=%s user_id=%s", payment_id, payment["user_id"])
    if payment and isinstance(callback.message, Message):
        try:
            await edit_message_text_or_caption(
                callback.message,
                "💰 PAYMENT REJECTED\n\n"
                f"👤 User: @{payment['username_snapshot']}\n"
                f"🎬 Product: {payment['product_name']}\n"
                f"💵 Amount: {money(payment['amount'])}\n"
                f"🧾 Payment ID: {payment_id}\n"
                "❌ Status: REJECTED",
                kb([[b("⬅️ Back", "admin:pending")]]),
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
    await callback.answer("✅ Payment rejected successfully.")


@dp.callback_query(F.data.startswith("payment:"))
async def payment_admin(callback: CallbackQuery) -> None:
    if not admin(callback.from_user.id):
        await callback.answer("❌ Access Denied", show_alert=True)
        return
    data = (callback.data or "").split(":")
    if len(data) < 3:
        await callback.answer("❌ Approval failed. Please try again.", show_alert=True)
        return
    action = data[1]
    try:
        payment_id = int(data[2])
    except (TypeError, ValueError):
        await callback.answer("❌ Invalid payment ID.", show_alert=True)
        return
    with connection() as conn:
        payment = conn.execute("SELECT pay.*,p.product_name,p.drive_url FROM payments pay JOIN products p ON p.product_id=pay.product_id WHERE pay.payment_id=?", (payment_id,)).fetchone()
    if not payment:
        await callback.answer("Payment not found", show_alert=True)
        return
    if action == "details":
        await edit(callback, f"🧾 TRANSACTION\n\nOrder ID: {payment['order_id']}\nTelegram User ID: {payment['user_id']}\nProduct: {payment['product_name']}\nExpected Amount: {money(payment['expected_amount'] or payment['amount'])}\nPaid Amount: {money(payment['paid_amount']) if payment['paid_amount'] is not None else 'Not verified'}\nPayment ID: {payment['payment_id_external'] or 'Not verified'}\nGateway Status: {payment['gateway_status'] or 'Not received'}\nInternal Status: {payment['status']}\nCreated At: {payment['created_at']}\nVerified At: {payment['verified_at'] or 'Not verified'}", kb([[b("❌ Mark Failed", f"payment:reject:{payment_id}")], [b("⬅️ Back", "admin:pending")]]))
    elif action == "approve":
        ok, status = approve_payment_by_admin(callback.from_user.id, payment_id)
        if not ok:
            await callback.answer({"admin_only": "❌ Admin only", "not_found": "❌ Payment not found", "already_approved": "ℹ️ Payment already approved", "already_rejected": "❌ This payment was already rejected"}.get(status, "❌ Approval failed. Please try again."), show_alert=True)
            return
        try:
            await bot.send_message(payment["user_id"], f"🎉 Payment Approved!\n\n💎 Product: {payment['product_name']}\n💰 Paid: {money(payment['amount'])}\n\n🔓 Your premium access is now unlocked.\n🔗 {payment['drive_url'] or 'Link not configured yet.'}")
        except Exception as exc:
            log.exception("Failed to notify user after payment approval: payment_id=%s user_id=%s", payment_id, payment["user_id"])
        if isinstance(callback.message, Message):
                await edit_message_text_or_caption(
                    callback.message,
                "💰 PAYMENT APPROVED\n\n"
                f"👤 User: @{payment['username_snapshot']}\n"
                f"🎬 Product: {payment['product_name']}\n"
                f"💵 Amount: {money(payment['amount'])}\n"
                f"🧾 Payment ID: {payment_id}\n"
                "✅ Status: APPROVED",
                kb([[b("⬅️ Back", "admin:pending")]]),
            )
        await callback.answer("✅ Payment approved successfully.")
    elif action == "reject":
        ok, status = reject_payment_by_admin(callback.from_user.id, payment_id)
        if not ok:
            await callback.answer({"admin_only": "❌ Admin only", "not_found": "❌ Payment not found", "already_approved": "ℹ️ Payment already approved", "already_rejected": "❌ This payment was already rejected"}.get(status, "❌ Approval failed. Please try again."), show_alert=True)
            return
        try:
            await bot.send_message(payment["user_id"], "❌ Payment rejected. No premium link was delivered. Please try again with a valid payment.")
        except Exception as exc:
            log.exception("Failed to notify user after payment rejection: payment_id=%s user_id=%s", payment_id, payment["user_id"])
        if isinstance(callback.message, Message):
                await edit_message_text_or_caption(
                    callback.message,
                "💰 PAYMENT REJECTED\n\n"
                f"👤 User: @{payment['username_snapshot']}\n"
                f"🎬 Product: {payment['product_name']}\n"
                f"💵 Amount: {money(payment['amount'])}\n"
                f"🧾 Payment ID: {payment_id}\n"
                "❌ Status: REJECTED",
                kb([[b("⬅️ Back", "admin:pending")]]),
            )
        await callback.answer("✅ Payment rejected successfully.")
    elif action == "confirm":
        await callback.answer("❌ Approval failed. Please try again.", show_alert=True)


@dp.callback_query(F.data.startswith("admin:"))
async def admin_callback(callback: CallbackQuery) -> None:
    if not await require_admin(callback):
        return
    data = (callback.data or "").split(":")
    if len(data) < 2:
        await callback.answer("❌ Invalid admin action.", show_alert=True)
        return
    action = data[1]
    if action == "menu":
        await edit(callback, "👨‍💻 ADMIN PANEL", admin_menu())
    elif action == "analytics":
        period = data[2] if len(data) > 2 else "all"
        await edit(callback, analytics_dashboard(period), analytics_menu(period))
    elif action == "dashboard" or action == "sales":
        await edit(callback, dashboard_stats(), kb([[b("⬅️ Back", "admin:menu")]]))
    elif action == "users":
        with connection() as conn:
            values = [conn.execute(query).fetchone()[0] for query in ("SELECT COUNT(*) FROM users", "SELECT COUNT(*) FROM users WHERE last_seen>=datetime('now','-30 day')", f"SELECT COUNT(*) FROM purchases pu JOIN payments pay ON pay.payment_id=pu.payment_id WHERE pu.status='APPROVED' AND {payment_grants_access_sql()}", "SELECT COUNT(*) FROM payments WHERE status='PENDING'", "SELECT COUNT(*) FROM payments WHERE status IN ('PAID','APPROVED')")]
        STATE[callback.from_user.id] = ("user_search", None, None)
        await edit(callback, f"👥 USERS\n\nTotal: {values[0]}\nActive: {values[1]}\nPurchases: {values[2]}\nPending: {values[3]}\nApproved: {values[4]}\n\nSend a Telegram ID to search.", kb([[b("⬅️ Back", "admin:menu")]]))
    elif action in {"products", "pricing", "links"}:
        items = products()
        title = {"products": "📦 MANAGE PRODUCTS", "pricing": "💰 PRICING", "links": "🔗 MANAGE VIDEO LINKS"}[action]
        rows = [[b(("✏️" if action == "products" else "💰" if action == "pricing" else "🔗") + " " + item["product_name"], f"admin:item:{action}:{item['product_id']}")] for item in items]
        if action == "products":
            rows.append([b("➕ Add Product", "admin:product:add")])
        rows.append([b("⬅️ Back", "admin:menu")])
        await edit(callback, title + "\n\n" + "\n".join(f"• {i['product_name']} | {money(i['price'])} | {'Active' if i['is_active'] else 'Inactive'}" for i in items), kb(rows))
    elif action == "categories":
        items = categories()
        rows = [[b(f"📂 {item['name']}", f"admin:category:view:{item['category_id']}")] for item in items]
        rows.append([b("➕ Add Category", "admin:category:add")])
        rows.append([b("⬅️ Back", "admin:menu")])
        await edit(callback, "📂 CATEGORIES\n\n" + ("\n".join(f"• {i['name']} | {'Active' if i['is_active'] else 'Disabled'}" for i in items) if items else "No categories."), kb(rows))
    elif action == "category":
        if len(data) < 3:
            await callback.answer("❌ Invalid category action.", show_alert=True); return
        sub = data[2]
        if sub == "add":
            STATE[callback.from_user.id] = ("category_add", None, None)
            await edit(callback, "📂 Add Category\n\nSend name|slug|description|sort_order", kb([[b("⬅️ Back", "admin:categories")]]))
        elif sub == "view":
            category_id = int(data[3])
            category = conn = None
            with connection() as conn:
                category = conn.execute("SELECT * FROM categories WHERE category_id=?", (category_id,)).fetchone()
            if not category:
                await callback.answer("Category not found.", show_alert=True); return
            await edit(callback, f"📂 {category['name']}\n\nSlug: {category['slug']}\nDescription: {category['description']}\nStatus: {'Active' if category['is_active'] else 'Disabled'}", kb([[b("✏️ Edit", f"admin:category:edit:{category_id}"), b("🟢 Enable" if not category['is_active'] else "🔴 Disable", f"admin:category:{'enable' if not category['is_active'] else 'disable'}:{category_id}")], [b("⬅️ Back", "admin:categories")]]))
        elif sub == "edit":
            category_id = int(data[3])
            STATE[callback.from_user.id] = ("category_edit", category_id, None)
            await edit(callback, "✏️ Edit Category\n\nSend name|slug|description|sort_order", kb([[b("⬅️ Back", "admin:categories")]]))
        elif sub == "enable":
            category_id = int(data[3])
            with connection() as conn: conn.execute("UPDATE categories SET is_active=1,updated_at=CURRENT_TIMESTAMP WHERE category_id=?", (category_id,))
            await edit(callback, "✅ Category enabled.", kb([[b("⬅️ Back", "admin:categories")]]))
        elif sub == "disable":
            category_id = int(data[3])
            with connection() as conn: conn.execute("UPDATE categories SET is_active=0,updated_at=CURRENT_TIMESTAMP WHERE category_id=?", (category_id,))
            await edit(callback, "✅ Category disabled.", kb([[b("⬅️ Back", "admin:categories")]]))
    elif action == "payment_settings":
        await edit(callback, f"💳 PAYMENT SETTINGS\n\n📱 UPI ID: {get_setting('upi_id') or 'viralhub@airtel'}\n👤 UPI Name: {upi_name_value()}\nInstructions: {get_setting('payment_instructions')}", kb([[b("✏️ Change UPI Settings", "admin:settings:upi")], [b("⬅️ Back", "admin:menu")]]))
    elif action in {"demo_channel", "demo_settings"}:
        channel_id, invite_link, content_link, enabled = demo_settings()
        errors = demo_configuration_errors()
        status = "✅ Enabled" if enabled else "❌ Disabled"
        error_text = "\n\n⚠️ " + "\n⚠️ ".join(errors) if errors and errors != ["Demo is disabled."] else ""
        await edit(callback, f"🎁 DEMO SETTINGS\n\n1. Demo Channel ID: {channel_id or 'Not configured'}\n2. Demo Channel Invite Link: {invite_link or 'Not configured'}\n3. Demo Content/Video Link: {content_link or 'Not configured'}\n4. Status: {status}{error_text}", kb([[b("🔍 Detect Demo Channel ID", "admin:demo_detect")], [b("🧪 Test Demo Channel", "admin:demo_test")], [b("✏️ Configure Demo Settings", "admin:settings:demo")], [b("🔴 Disable Demo" if enabled else "🟢 Enable Demo", "admin:demo_toggle")], [b("⬅️ Back", "admin:menu")]]))
    elif action == "settings":
        if len(data) > 2:
            target = data[2]
            state = "upi_settings" if target == "upi" else "demo_channel_id_input" if target == "demo" else "general_settings"
            STATE[callback.from_user.id] = (state, None, None)
            prompt = "Send UPI ID|UPI display name|payment instructions" if target == "upi" else "1/4 Demo Channel ID\n\nSend a numeric Telegram chat ID such as -1001234567890, or an @username for a public channel.\n\nAn invite link is not a Channel ID." if target == "demo" else "Send support message|currency"
            await edit(callback, prompt, kb([[b("⬅️ Back", "admin:settings")]]))
        else:
            await edit(callback, f"⚙️ SETTINGS\n\nSupport: {get_setting('support')}\nCurrency: {get_setting('currency')}\nMaintenance: {get_setting('maintenance_mode')}", kb([[b("✏️ Edit Settings", "admin:settings:general")], [b("🛠️ Toggle Maintenance", "admin:maintenance:toggle")], [b("⬅️ Back", "admin:menu")]]))
    elif action == "pending":
        with connection() as conn:
            rows = conn.execute("SELECT pay.payment_id,pay.user_id,pay.amount,p.product_name FROM payments pay JOIN products p ON p.product_id=pay.product_id WHERE pay.status='PENDING' ORDER BY pay.created_at").fetchall()
        await edit(callback, "📥 PENDING PAYMENTS\n\n" + ("\n".join(f"#{r['payment_id']} | User {r['user_id']} | {r['product_name']} | {money(r['amount'])}" for r in rows) if rows else "No pending payments."), kb([[b(f"#{r['payment_id']} {r['product_name']}", f"payment:details:{r['payment_id']}")] for r in rows] + [[b("⬅️ Back", "admin:menu")]]))
    elif action == "transactions":
        with connection() as conn:
            rows = conn.execute("SELECT pay.*,p.product_name FROM payments pay JOIN products p ON p.product_id=pay.product_id ORDER BY pay.created_at DESC LIMIT 20").fetchall()
        text = "🧾 TRANSACTIONS\n\n" + ("\n".join(f"{r['order_id']} | User {r['user_id']} | {r['product_name']} | Expected {money(r['expected_amount'] or r['amount'])} | Paid {money(r['paid_amount']) if r['paid_amount'] is not None else '-'} | {r['status']}" for r in rows) if rows else "No transactions.")
        await edit(callback, text, kb([[b(f"🔍 {r['order_id']}", f"payment:details:{r['payment_id']}")] for r in rows] + [[b("⬅️ Back", "admin:menu")]]))
    elif action == "coupons":
        with connection() as conn:
            rows = conn.execute("SELECT * FROM coupons ORDER BY coupon_id DESC").fetchall()
        await edit(callback, "🎟️ COUPONS\n\n" + ("\n".join(f"{r['code']} | {r['discount_value']}{'%' if r['discount_type']=='percent' else ''} | {'Active' if r['is_active'] else 'Disabled'}" for r in rows) if rows else "No coupons."), kb([[b("➕ Create Coupon", "admin:coupon:add")]] + [[b(f"🗑️ Disable {r['code']}", f"admin:coupon:disable:{r['coupon_id']}")] for r in rows if r['is_active']] + [[b("⬅️ Back", "admin:menu")]]))
    elif action == "offers":
        with connection() as conn:
            rows = conn.execute("SELECT o.*,p.product_name FROM offers o JOIN products p ON p.product_id=o.product_id ORDER BY o.offer_id DESC").fetchall()
        text = "🔥 OFFERS\n\n" + ("\n".join(f"{r['title']} | {r['product_name']} | {r['discount_value']}{'%' if r['discount_type']=='percent' else ''} | {'Active' if r['is_active'] else 'Disabled'}" for r in rows) if rows else "No offers.")
        await edit(callback, text, kb([[b("➕ Create Offer", "admin:offer:add")]] + [[b(f"🔴 Disable {r['title']}", f"admin:offer:disable:{r['offer_id']}")] for r in rows if r['is_active']] + [[b("⬅️ Back", "admin:menu")]]))
    elif action == "referrals":
        with connection() as conn:
            count = conn.execute("SELECT COUNT(*) FROM referrals").fetchone()[0]
        await edit(callback, f"🎁 REFERRALS\n\nTracked referrals: {count}", kb([[b("⬅️ Back", "admin:menu")]]))
    elif action == "access":
        with connection() as conn:
            active = conn.execute("SELECT COUNT(*) FROM access_tokens WHERE revoked_at IS NULL AND expires_at>datetime('now')").fetchone()[0]
            attempts = conn.execute("SELECT COUNT(*) FROM access_logs WHERE success=0").fetchone()[0]
        await edit(callback, f"🔐 ACCESS CONTROL\n\nActive tokens: {active}\nFailed access attempts: {attempts}", kb([[b("⬅️ Back", "admin:menu")]]))
    elif action == "backup":
        backup_path = PROJECT_DIR / f"bot_data_backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.sqlite3"
        with connection() as source, sqlite3.connect(backup_path) as target:
            source.backup(target)
        log.info("Database backup created: %s", backup_path.name)
        await edit(callback, "💾 Database backup created locally.", kb([[b("⬅️ Back", "admin:menu")]]))
    elif action == "broadcast":
        STATE[callback.from_user.id] = ("broadcast", None, None)
        await edit(callback, "📢 BROADCAST\n\nSend the message. A confirmation will be shown before delivery.", kb([[b("⬅️ Back", "admin:menu")]]))
    elif action == "item":
        item_action, product_id = data[2], int(data[3])
        item = get_product(product_id)
        if not item:
            await callback.answer("Product not found", show_alert=True)
            return
        if item_action == "pricing":
            await edit(callback, f"💰 {item['product_name']}\n\nCurrent price: {money(item['price'])}", kb([[b("✏️ Change Price", f"admin:price:change:{product_id}")], [b("⬅️ Back", "admin:pricing")]]))
        elif item_action == "links":
            await edit(callback, f"🔗 {item['product_name']}\n\nCurrent link: {item['drive_url'] or 'Not set'}", kb([[b("✏️ Change Link", f"admin:link:change:{product_id}"), b("❌ Remove Link", f"admin:link:remove:{product_id}")], [b("👁️ View Current Link", f"admin:link:view:{product_id}")], [b("⬅️ Back", "admin:links")]]))
        else:
            status_button = b("🔴 Disable", f"admin:product:disable:{product_id}") if item["is_active"] else b("🟢 Enable", f"admin:product:enable:{product_id}")
            await edit(callback, f"📦 {item['product_name']}\n\n{item['description']}\n\nPrice: {money(item['price'])}\nStatus: {'Active' if item['is_active'] else 'Inactive'}", kb([[b("✏️ Edit", f"admin:product:edit:{product_id}"), status_button], [b("❌ Delete", f"admin:product:delete:{product_id}")], [b("⬅️ Back", "admin:products")]]))
    elif action == "price":
        if len(data) != 4 or data[2] != "change":
            await callback.answer("Invalid pricing action.", show_alert=True)
            return
        product_id = int(data[3])
        item = get_product(product_id)
        if not item:
            await callback.answer("Product not found", show_alert=True)
            return
        STATE[callback.from_user.id] = ("price", product_id, None)
        log.info("Price input started: admin=%s product_id=%s product=%s", callback.from_user.id, product_id, item["product_name"])
        await edit(callback, "💰 Enter the new price in INR.\nExample: 149", kb([[b("⬅️ Back", "admin:pricing")]]))
    elif action == "product":
        sub = data[2]
        if sub == "add":
            STATE[callback.from_user.id] = ("product_add", None, None)
            await edit(callback, f"➕ Add Product\n\nSend {PRODUCT_ADD_FORMAT}\nCategory may be an active category ID/slug or blank.\nPreview link is optional.\nExample: {PRODUCT_ADD_EXAMPLE}", kb([[b("⬅️ Back", "admin:products")]]))
        else:
            product_id = int(data[3])
            if sub == "edit":
                STATE[callback.from_user.id] = ("product_edit", product_id, None)
                await edit(callback, "✏️ Edit Product\n\nSend name|description|price|active(1/0)|duration(lifetime or 7 days)|thumbnail|category|preview_link|content_link\nThe legacy 6-field format is also accepted.", kb([[b("⬅️ Back", "admin:products")]]))
            elif sub == "disable":
                with connection() as conn:
                    conn.execute("UPDATE products SET is_active=0,updated_at=CURRENT_TIMESTAMP WHERE product_id=?", (product_id,))
                await edit(callback, "✅ Product disabled.", kb([[b("⬅️ Back", "admin:products")]]))
            elif sub == "enable":
                with connection() as conn:
                    conn.execute("UPDATE products SET is_active=1,updated_at=CURRENT_TIMESTAMP WHERE product_id=?", (product_id,))
                await edit(callback, "✅ Product enabled.", kb([[b("⬅️ Back", "admin:products")]]))
            elif sub == "delete":
                item = get_product(product_id)
                if item is None:
                    await callback.answer("Product not found.", show_alert=True)
                    return
                await edit(callback, f"Delete {item['product_name']} permanently?", kb([[b("✅ Confirm Delete", f"admin:product:delete_confirm:{product_id}"), b("❌ Cancel", "admin:products")]]))
            elif sub == "delete_confirm":
                with connection() as conn:
                    dependent = conn.execute("SELECT COUNT(*) FROM payments WHERE product_id=? UNION ALL SELECT COUNT(*) FROM purchases WHERE product_id=?", (product_id, product_id)).fetchall()
                if any(row[0] for row in dependent):
                    await edit(callback, "⚠️ This product has payment or purchase records and cannot be deleted. Disable it instead to preserve transaction history.", kb([[b("⬅️ Back", "admin:products")]]))
                else:
                    with connection() as conn:
                        conn.execute("DELETE FROM products WHERE product_id=?", (product_id,))
                    await edit(callback, "✅ Product deleted.", kb([[b("⬅️ Back", "admin:products")]]))
    elif action == "link":
        sub, product_id = data[2], int(data[3])
        item = get_product(product_id)
        if item is None:
            await callback.answer("Product not found.", show_alert=True)
            return
        if sub == "change":
            STATE[callback.from_user.id] = ("link", product_id, None)
            await edit(callback, "🔗 Send a valid Google Drive URL.", kb([[b("⬅️ Back", "admin:links")]]))
        elif sub == "remove":
            with connection() as conn:
                conn.execute("UPDATE products SET drive_url='',updated_at=CURRENT_TIMESTAMP WHERE product_id=?", (product_id,))
            await edit(callback, "✅ Link removed.", kb([[b("⬅️ Back", "admin:links")]]))
        else:
            await edit(callback, f"👁️ Current link:\n{item['drive_url'] or 'Not set'}", kb([[b("⬅️ Back", "admin:links")]]))
    elif action == "maintenance":
        if data[2] != "toggle":
            await callback.answer("Invalid maintenance action.", show_alert=True)
            return
        new_value = "off" if maintenance_enabled() else "on"
        set_setting("maintenance_mode", new_value)
        log.info("Maintenance mode changed: admin=%s value=%s", callback.from_user.id, new_value)
        await edit(callback, f"🛠️ Maintenance mode: {new_value}", kb([[b("⬅️ Back", "admin:settings")]]))
    elif action == "demo_toggle":
        enabled = demo_settings()[3]
        set_setting("demo_enabled", "off" if enabled else "on")
        await edit(callback, "✅ Demo setting updated.", kb([[b("🎁 Demo Settings", "admin:demo_settings")]]))
    elif action == "demo_detect":
        STATE[callback.from_user.id] = ("demo_detect_channel", None, None)
        await edit(callback, "🔍 DETECT DEMO CHANNEL ID\n\nForward any message from the private Demo Channel to this chat. The bot will read the channel ID and verify that it is an administrator there.", kb([[b("⬅️ Back", "admin:demo_settings")]]))
    elif action == "demo_save_detected":
        state = STATE.get(callback.from_user.id)
        if not state or state[0] != "demo_detect_confirm" or not state[2]:
            await callback.answer("No detected channel ID is waiting to be saved.", show_alert=True)
            return
        set_setting("demo_channel_id", state[2])
        log_admin_action(callback.from_user.id, "demo_channel_detected", state[2], "Saved after admin confirmation")
        STATE.pop(callback.from_user.id, None)
        await edit(callback, f"✅ Demo Channel ID saved: {state[2]}", kb([[b("🎁 Demo Settings", "admin:demo_settings")]]))
    elif action == "demo_cancel_detected":
        STATE.pop(callback.from_user.id, None)
        await edit(callback, "❌ Detected Demo Channel ID was not saved.", kb([[b("🎁 Demo Settings", "admin:demo_settings")]]))
    elif action == "demo_test":
        channel_id, _, _, _ = demo_settings()
        if not channel_id:
            await edit(callback, "❌ Demo Channel ID is not configured. Use Configure Demo Settings or Detect Demo Channel ID first.", kb([[b("⬅️ Back", "admin:demo_settings")]]))
            return
        valid, validation_message = await validate_demo_channel(channel_id)
        await edit(callback, f"{'✅' if valid else '❌'} {validation_message}", kb([[b("🎁 Demo Settings", "admin:demo_settings")]]))
    elif action == "coupon":
        if data[2] == "add":
            STATE[callback.from_user.id] = ("coupon_add", None, None)
            await edit(callback, "🎟️ Send CODE|percent_or_fixed|value|expiry(YYYY-MM-DD or blank)|max_uses", kb([[b("⬅️ Back", "admin:coupons")]]))
        elif data[2] == "disable":
            with connection() as conn:
                conn.execute("UPDATE coupons SET is_active=0 WHERE coupon_id=?", (int(data[3]),))
            await edit(callback, "✅ Coupon disabled.", kb([[b("⬅️ Back", "admin:coupons")]]))
    elif action == "offer":
        if data[2] == "add":
            STATE[callback.from_user.id] = ("offer_add", None, None)
            await edit(callback, "🔥 Create Offer\n\nSend product_id|title|percent_or_fixed|value|expiry(YYYY-MM-DD)", kb([[b("⬅️ Back", "admin:offers")]]))
        elif data[2] == "disable":
            with connection() as conn:
                conn.execute("UPDATE offers SET is_active=0 WHERE offer_id=?", (int(data[3]),))
            await edit(callback, "✅ Offer disabled.", kb([[b("⬅️ Back", "admin:offers")]]))


@dp.message(F.forward_origin)
async def forwarded_demo_channel(message: Message) -> None:
    if not message.from_user or message.from_user.id not in STATE:
        return
    user_id = message.from_user.id
    state, object_id, _ = STATE.get(user_id, ("", None, None))
    if state != "demo_detect_channel" or not admin(user_id):
        return
    channel_id = forwarded_channel_id(message)
    if channel_id is None:
        await message.answer("❌ This is not a forwarded channel message. Forward a post directly from the Demo Channel.")
        return
    valid, validation_message = await validate_demo_channel(channel_id)
    if not valid:
        await message.answer(f"❌ {validation_message}\n\nForward another message from the Demo Channel or use Back.")
        return
    STATE[user_id] = ("demo_detect_confirm", None, channel_id)
    await message.answer(
        f"✅ {validation_message}\n\nDetected Demo Channel ID: {channel_id}\n\nSave this ID to Demo Settings?",
        reply_markup=kb([[b("✅ Save Channel ID", "admin:demo_save_detected"), b("❌ Cancel", "admin:demo_cancel_detected")]]),
    )


@dp.message(F.text)
async def text_input(message: Message) -> None:
    if not message.from_user or message.from_user.id not in STATE:
        return
    user_id = message.from_user.id
    state, object_id, _ = STATE[user_id]
    if state == "manual_screenshot":
        await message.answer("📸 Please send your payment screenshot as an image.")
        return
    STATE.pop(user_id, None)
    text = (message.text or "").strip()
    if not admin(user_id):
        return
    try:
        if state == "user_search":
            with connection() as conn:
                row = conn.execute("SELECT user_id,username,first_name,last_seen FROM users WHERE user_id=?", (int(text),)).fetchone()
            await message.answer(f"👤 {row['user_id']} | @{row['username'] or '-'} | {row['first_name'] or '-'} | {row['last_seen']}" if row else "User not found.")
        elif state == "price":
            log.info("Price input received: admin=%s product_id=%s raw=%r", user_id, object_id, text)
            value = parse_price(text)
            with connection() as conn:
                item = conn.execute("SELECT product_name FROM products WHERE product_id=?", (object_id,)).fetchone()
                if not item:
                    raise ValueError("Product not found")
                conn.execute("UPDATE products SET price=?,updated_at=CURRENT_TIMESTAMP WHERE product_id=?", (value, object_id))
            log.info("Price updated: admin=%s product_id=%s product=%s price=%s", user_id, object_id, item["product_name"], value)
            await message.answer(f"✅ Price Updated\n📦 Product: {item['product_name']}\n💰 New Price: {money(value)}")
        elif state == "link":
            if not drive_url(text): raise ValueError
            with connection() as conn: conn.execute("UPDATE products SET drive_url=?,updated_at=CURRENT_TIMESTAMP WHERE product_id=?", (text, object_id))
            await message.answer("✅ Google Drive link updated.")
        elif state == "product_add":
            name, slug, description, price, category_id, preview_link, content_link, active = parse_product_admin_input(text)
            product = add_product(text)
            log_admin_action(user_id, "product_add", str(product["product_id"]), text)
            await message.answer(
                f"✅ Product Added Successfully\n\n📦 Name: {name}\n🔗 Slug: {slug}\n📝 Description: {description}\n💰 Price: {money(price)}\n📌 Status: {'Active' if active else 'Disabled'}"
            )
        elif state == "product_edit":
            parts = [part.strip() for part in text.split("|")]
            if len(parts) == 6:
                if float(parts[2]) <= 0 or parts[3] not in {"0", "1"} or not re.fullmatch(r"(?:lifetime|\d+\s*days?)", parts[4], re.IGNORECASE): raise ValueError
                with connection() as conn:
                    conn.execute("UPDATE products SET product_name=?,description=?,price=?,is_active=?,access_duration=?,thumbnail=?,updated_at=CURRENT_TIMESTAMP WHERE product_id=?", (parts[0], parts[1], float(parts[2]), int(parts[3]), parts[4], parts[5], object_id))
            elif len(parts) == 9:
                if not parts[0] or not parts[1] or float(parts[2]) <= 0 or parts[3] not in {"0", "1"} or not re.fullmatch(r"(?:lifetime|\d+\s*days?)", parts[4], re.IGNORECASE): raise ValueError
                category_id = resolve_category_id(parts[6])
                if parts[8] and not web_url(parts[8]): raise ValueError("Content/access link must be blank or a valid http(s) URL")
                if parts[7] and not web_url(parts[7]): raise ValueError("Preview/demo link must be blank or a valid http(s) URL")
                with connection() as conn:
                    conn.execute("UPDATE products SET product_name=?,description=?,price=?,is_active=?,access_duration=?,thumbnail=?,category_id=?,preview_url=?,drive_url=?,updated_at=CURRENT_TIMESTAMP WHERE product_id=?", (parts[0], parts[1], float(parts[2]), int(parts[3]), parts[4], parts[5], category_id, parts[7], parts[8], object_id))
            else:
                raise ValueError("Expected 6 legacy fields or 9 dynamic product fields")
            log_admin_action(user_id, "product_edit", str(object_id), text)
            await message.answer("✅ Product updated.")
        elif state == "category_add":
            parts = text.split("|", 3)
            if len(parts) != 4: raise ValueError
            with connection() as conn:
                conn.execute("INSERT INTO categories(name,slug,description,sort_order) VALUES(?,?,?,?)", (parts[0].strip(), parts[1].strip(), parts[2].strip(), int(parts[3].strip())))
            log_admin_action(user_id, "category_add", "categories", text)
            await message.answer("✅ Category created.")
        elif state == "category_edit":
            parts = text.split("|", 3)
            if len(parts) != 4: raise ValueError
            with connection() as conn:
                conn.execute("UPDATE categories SET name=?,slug=?,description=?,sort_order=?,updated_at=CURRENT_TIMESTAMP WHERE category_id=?", (parts[0].strip(), parts[1].strip(), parts[2].strip(), int(parts[3].strip()), object_id))
            log_admin_action(user_id, "category_edit", str(object_id), text)
            await message.answer("✅ Category updated.")
        elif state == "upi_settings":
            parts = text.split("|", 2)
            if len(parts) != 3: raise ValueError
            for key, value in zip(("upi_id", "upi_name", "payment_instructions"), parts): set_setting(key, value.strip())
            log_admin_action(user_id, "upi_settings", "payment_settings", text)
            await message.answer("✅ UPI settings updated.")
        elif state == "demo_channel_id_input":
            if not (text.startswith("@") or re.fullmatch(r"-?\d+", text)):
                raise ValueError("Demo Channel ID must be numeric or start with @. Do not enter the invite link here.")
            valid, validation_message = await validate_demo_channel(text)
            if not valid:
                raise ValueError(validation_message)
            set_setting("demo_channel_id", text)
            STATE[user_id] = ("demo_invite_link_input", None, None)
            await message.answer(f"✅ {validation_message}\n\n2/4 Demo Channel Invite Link\n\nSend an https://t.me/... invite link.")
        elif state == "demo_invite_link_input":
            parsed = urlparse(text)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("Demo Channel Invite Link must be a valid http(s) URL, such as https://t.me/...")
            set_setting("demo_channel_link", text)
            STATE[user_id] = ("demo_content_link_input", None, None)
            await message.answer("✅ Demo Channel Invite Link saved.\n\n3/4 Demo Content/Video Link\n\nSend the http(s) URL users should receive after membership verification.")
        elif state == "demo_content_link_input":
            parsed = urlparse(text)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("Demo Content/Video Link must be a valid http(s) URL.")
            set_setting("demo_content_link", text)
            STATE[user_id] = ("demo_enabled_input", None, None)
            await message.answer("✅ Demo Content/Video Link saved.\n\n4/4 Enable Demo\n\nSend on to enable the Free Demo, or off to keep it disabled.")
        elif state == "demo_enabled_input":
            if text.lower() not in {"on", "off"}:
                raise ValueError("Enable/Disable Demo must be either on or off.")
            set_setting("demo_enabled", text.lower())
            log_admin_action(user_id, "demo_settings", "demo_enabled", text.lower())
            await message.answer("✅ Demo settings updated.", reply_markup=kb([[b("🎁 Demo Settings", "admin:demo_settings")]]))
        elif state == "general_settings":
            parts = text.split("|", 1)
            if len(parts) != 2: raise ValueError
            set_setting("support", parts[0].strip()); set_setting("currency", parts[1].strip())
            await message.answer("✅ General settings updated.")
        elif state == "coupon_add":
            parts = text.split("|", 4)
            if len(parts) != 5 or parts[1] not in {"percent", "fixed"} or float(parts[2]) <= 0 or int(parts[4]) < 0: raise ValueError
            with connection() as conn: conn.execute("INSERT INTO coupons(code,discount_type,discount_value,expires_at,max_uses) VALUES(?,?,?,?,?)", (parts[0].upper(), parts[1], float(parts[2]), parts[3] or None, int(parts[4])))
            await message.answer("✅ Coupon created.")
        elif state == "offer_add":
            parts = text.split("|", 4)
            if len(parts) != 5 or parts[2] not in {"percent", "fixed"} or float(parts[3]) <= 0 or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", parts[4]): raise ValueError
            with connection() as conn:
                product = conn.execute("SELECT product_id FROM products WHERE product_id=? AND is_active=1", (int(parts[0]),)).fetchone()
                if not product: raise ValueError
                conn.execute("INSERT INTO offers(product_id,title,discount_type,discount_value,expires_at) VALUES(?,?,?,?,?)", (int(parts[0]), parts[1], parts[2], float(parts[3]), parts[4] + " 23:59:59"))
            await message.answer("✅ Offer created.")
        elif state == "broadcast":
            STATE[user_id] = ("broadcast_confirm", None, text)
            await message.answer(f"⚠️ Confirm Broadcast\n\nSend this message to all registered users?\n\n{text}", reply_markup=kb([[b("✅ Confirm", "broadcast:confirm"), b("❌ Cancel", "admin:menu")]]))
        elif state == "broadcast_send":
            with connection() as conn: users = [row[0] for row in conn.execute("SELECT user_id FROM users")]
            sent = failed = 0
            for target in users:
                try: await bot.send_message(target, text); sent += 1
                except Exception: failed += 1
            with connection() as conn: conn.execute("INSERT INTO broadcasts(message,sent_count,failed_count) VALUES(?,?,?)", (text, sent, failed))
            await message.answer(f"✅ Sent: {sent}\n❌ Failed: {failed}")
    except (ValueError, sqlite3.IntegrityError) as error:
        if state == "price":
            STATE[user_id] = (state, object_id, None)
        if state == "product_add":
            STATE[user_id] = (state, object_id, None)
            await message.answer(
                f"❌ {error}\n\nExpected format: {PRODUCT_ADD_FORMAT}\nExample: {PRODUCT_ADD_EXAMPLE}"
            )
            return
        if state.startswith("demo_") and state.endswith("_input"):
            STATE[user_id] = (state, object_id, None)
            prompts = {
                "demo_channel_id_input": "Requested field: Demo Channel ID. Send a numeric chat ID or @username, not an invite link.",
                "demo_invite_link_input": "Requested field: Demo Channel Invite Link. Send an https://t.me/... URL.",
                "demo_content_link_input": "Requested field: Demo Content/Video Link. Send an http(s) URL.",
                "demo_enabled_input": "Requested field: Enable/Disable Demo. Send on or off.",
            }
            await message.answer(f"❌ {error or 'Invalid Demo Settings.'}\n\n{prompts[state]}")
        else:
            await message.answer("❌ Invalid input. Please check the requested format and values.")


@dp.callback_query(F.data == "broadcast:confirm")
async def broadcast_confirm(callback: CallbackQuery) -> None:
    if not await require_admin(callback): return
    state = STATE.pop(callback.from_user.id, None)
    if not state or state[0] != "broadcast_confirm":
        await callback.answer("No broadcast pending.", show_alert=True); return
    await callback.answer()
    text = state[2] or ""
    with connection() as conn: users = [row[0] for row in conn.execute("SELECT user_id FROM users")]
    sent = failed = 0
    for target in users:
        try: await bot.send_message(target, text); sent += 1
        except Exception: failed += 1
    with connection() as conn: conn.execute("INSERT INTO broadcasts(message,sent_count,failed_count) VALUES(?,?,?)", (text, sent, failed))
    if callback.message: await callback.message.answer(f"✅ Sent: {sent}\n❌ Failed: {failed}")


class PaymentGateway:
    """Gateway boundary. A real provider must implement both methods."""

    async def create_order(self, internal_order_id: str, amount: float, user_id: int) -> str:
        raise RuntimeError("No payment gateway adapter is configured")

    async def verify_payment(self, gateway_order_id: str, gateway_payment_id: str) -> bool:
        raise RuntimeError("No payment gateway adapter is configured")


payment_gateway = PaymentGateway()


class SecurePaymentVerificationService:
    """Provider-neutral service used by a real signed gateway webhook adapter."""

    def verify_webhook(self, raw_body: bytes, signature: str | None) -> tuple[bool, str]:
        return verify_gateway_webhook(raw_body, signature)


async def main() -> None:
    acquire_instance_lock()
    try:
        init_db()
        log.info("Admin ID loaded from .env: %s", ADMIN_ID)
        await asyncio.gather(dp.start_polling(bot), start_webhook_server())
    finally:
        release_instance_lock()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log.info("Bot stopped by user.")
