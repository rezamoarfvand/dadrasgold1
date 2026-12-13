import logging
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

load_dotenv(BASE_DIR / ".env")

BALE_TOKEN = os.getenv("BALE_BOT_TOKEN")
TALASANJ_KEY = os.getenv("TALASANJ_KEY")

if not BALE_TOKEN or not TALASANJ_KEY:
    raise SystemExit("خطا: تنظیمات توکن در فایل .env کامل نیست.")

BALE_URL = f"https://tapi.bale.ai/bot{BALE_TOKEN}"
PRICE_URL = "https://talasanj.info/api/v1/prices"

HEADERS = {
    "Authorization": f"Bearer {TALASANJ_KEY}",
    "X-Client-Name": "DadrasGold",
}


def resolve_dir(env_name, default_path):
    """پوشه را از متغیر محیطی می‌خواند؛ اگر نسبی بود، نسبت به ریشه پروژه."""
    raw_value = os.getenv(env_name, "").strip()

    if not raw_value:
        return default_path

    path = Path(raw_value)

    if not path.is_absolute():
        path = BASE_DIR / path

    return path


# روی Railway پوشه data روی volume سوار می‌شود تا با ری‌استارت پاک نشود.
DATA_DIR = resolve_dir("DATA_DIR", BASE_DIR / "data")
LOG_DIR = resolve_dir("LOG_DIR", BASE_DIR / "logs")
DB_PATH = DATA_DIR / "subscribers.db"

OWNER_USERNAME = os.getenv("OWNER_USERNAME", "rezamaarfvand").strip().lstrip("@").lower()
CHANNEL_ID = os.getenv("CHANNEL_ID", "@dadrasgoldprice").strip()

DEFAULT_AUTO_INTERVAL_MINUTES = 2
MIN_AUTO_INTERVAL_MINUTES = 1
MAX_AUTO_INTERVAL_MINUTES = 1440

MAX_SEND_ATTEMPTS = 3
DEFAULT_RETRY_AFTER = 5

# تنظیمات محاسبه قیمت
MITHQAL_GRAMS = 4.331806
MAZANEH_ADJUSTMENT_TOMAN = 100_000
USED_GOLD_PREMIUM = 0.07

# ساعات فعالیت ارسال خودکار (به وقت تهران)
ACTIVE_START_HOUR = 8
ACTIVE_END_HOUR = 24  # تا 23:59:59

# ایران از سال ۱۴۰۱ ساعت تابستانی ندارد؛ اختلاف ثابت ۳:۳۰ است.
TEHRAN_FALLBACK_OFFSET = timezone(timedelta(hours=3, minutes=30), "Tehran")

logger = logging.getLogger("dadrasgold")

# وضعیت انتظار برای دریافت ورودی (فقط در حافظه؛ موقت است)
pending_input = {}


# -------------------------
# گزارش‌گیری
# -------------------------

def setup_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)s | %(message)s"
    )

    file_handler = RotatingFileHandler(
        LOG_DIR / "bot.log",
        maxBytes=1_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)

    try:
        # کنسول ویندوز ممکن است فارسی را نپذیرد.
        import sys
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)

    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    logger.propagate = False


def interval_label(minutes):
    if float(minutes).is_integer():
        return fa_digits(int(minutes))
    return fa_digits(f"{minutes:.2f}".rstrip("0").rstrip("."))


# -------------------------
# پایگاه داده تنظیمات
# -------------------------

@contextmanager
def db_connection():
    """اتصال به پایگاه داده؛ در پایان همیشه بسته می‌شود."""
    conn = sqlite3.connect(DB_PATH, timeout=30)

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_database():
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    with db_connection() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)


def get_setting(key, default=None):
    with db_connection() as conn:
        row = conn.execute(
            "SELECT value FROM settings WHERE key = ?",
            (key,),
        ).fetchone()

    if row is None:
        return default
    return row[0]


def set_setting(key, value):
    with db_connection() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )


def get_auto_enabled():
    value = get_setting("auto_enabled")
    if value is None:
        return True
    return value == "1"


def set_auto_enabled(enabled):
    set_setting("auto_enabled", "1" if enabled else "0")


def get_interval_minutes():
    raw_value = get_setting("interval_minutes")
    if raw_value is None:
        return DEFAULT_AUTO_INTERVAL_MINUTES

    try:
        minutes = float(raw_value)
    except (TypeError, ValueError):
        return DEFAULT_AUTO_INTERVAL_MINUTES

    if not math.isfinite(minutes) or minutes < MIN_AUTO_INTERVAL_MINUTES:
        return DEFAULT_AUTO_INTERVAL_MINUTES

    return minutes


def set_interval_minutes(minutes):
    set_setting("interval_minutes", minutes)


def get_settings():
    return {
        "auto_enabled": get_auto_enabled(),
        "interval_minutes": get_interval_minutes(),
    }


# -------------------------
# دسترسی مالک
# -------------------------

def is_owner(message):
    sender = message.get("from")
    if not isinstance(sender, dict):
        return False

    username = (sender.get("username") or "").strip().lstrip("@").lower()
    if not username:
        return False

    return username == OWNER_USERNAME


# -------------------------
# دریافت و ساخت گزارش قیمت
# -------------------------

def fa_digits(value):
    return str(value).translate(
        str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
    )


def to_number(value):
    """مقدار قیمت را به عدد تبدیل می‌کند؛ اگر ممکن نبود None برمی‌گرداند."""
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        return float(value)

    text = str(value).strip()
    text = text.translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
    )
    text = text.replace(",", "").replace("٬", "").replace("،", "").replace(" ", "")

    if not text:
        return None

    try:
        return float(text)
    except ValueError:
        return None


def parse_interval_minutes(text):
    """ورودی کاربر را به دقیقه تبدیل می‌کند؛ اگر معتبر نبود None برمی‌گرداند."""
    if text is None:
        return None

    raw = str(text).strip().translate(
        str.maketrans("۰۱۲۳۴۵۶۷۸۹", "0123456789")
    )
    raw = raw.replace("٫", ".").replace("،", ".").replace(",", ".")
    raw = raw.replace("\u200c", " ")

    match = re.search(r"(?<!\d)[+-]?\d+(?:\.\d+)?", raw)
    if not match:
        return None

    try:
        value = float(match.group(0))
    except ValueError:
        return None

    if not math.isfinite(value):
        return None

    return value


def format_number(value):
    return fa_digits(f"{value:,.0f}")


def get_tehran_timezone():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Asia/Tehran")
    except Exception:
        # اگر بسته tzdata نصب نباشد، اختلاف ثابت تهران استفاده می‌شود.
        return TEHRAN_FALLBACK_OFFSET


def to_tehran_time(value):
    """زمان ISO منبع (UTC) را به وقت تهران تبدیل می‌کند؛ در صورت خطا None."""
    if not value:
        return None

    text = str(value).strip()

    if not text:
        return None

    if text[-1] in ("Z", "z"):
        text = text[:-1] + "+00:00"

    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None

    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)

    return moment.astimezone(get_tehran_timezone())


def format_tehran_time(moment):
    return fa_digits(moment.strftime("%Y-%m-%d %H:%M"))


def is_within_active_hours(now=None):
    """بررسی می‌کند آیا الان در بازه فعالیت ارسال خودکار هستیم یا نه."""
    if now is None:
        now = datetime.now(get_tehran_timezone())

    return ACTIVE_START_HOUR <= now.hour < ACTIVE_END_HOUR


def get_prices():
    response = requests.get(
        PRICE_URL,
        headers=HEADERS,
        timeout=20
    )
    response.raise_for_status()

    data = response.json()

    if not data.get("prices"):
        raise ValueError("اطلاعات قیمت موجود نیست.")

    return data


def build_price_report():
    data = get_prices()
    prices = data["prices"]

    mazaneh_item = prices.get("mazaneh")
    mazaneh_raw = to_number(mazaneh_item.get("price")) if isinstance(mazaneh_item, dict) else None

    adjusted_mazaneh = None
    gram18 = None
    gram24 = None
    used_gold = None

    if mazaneh_raw is not None:
        adjusted_mazaneh = mazaneh_raw + MAZANEH_ADJUSTMENT_TOMAN
        gram18 = adjusted_mazaneh / MITHQAL_GRAMS
        gram24 = gram18 * 4 / 3
        used_gold = gram18 * (1 + USED_GOLD_PREMIUM)

    lines = [
        "📊 گزارش قیمت بازار",
        "🟡 قیمت زنده طلای دادرس",
        "━━━━━━━━━━━━━━",
        ""
    ]

    # 1) مظنه (با افزودن مبلغ تنظیم)
    if adjusted_mazaneh is not None:
        lines.append(f"🔸 مظنه هر مثقال: {format_number(adjusted_mazaneh)} تومان")
    else:
        lines.append("▫️ مظنه هر مثقال: اطلاعات موجود نیست")

    # 2) طلای ۱۸ عیار (محاسبه‌شده از مظنه جدید)
    if gram18 is not None:
        lines.append(f"🔸 طلای ۱۸ عیار: {format_number(gram18)} تومان")
    else:
        lines.append("▫️ طلای ۱۸ عیار: اطلاعات موجود نیست")

    # 3) طلای ۲۴ عیار (محاسبه‌شده از مظنه جدید)
    if gram24 is not None:
        lines.append(f"🔸 طلای ۲۴ عیار: {format_number(gram24)} تومان")
    else:
        lines.append("▫️ طلای ۲۴ عیار: اطلاعات موجود نیست")

    # بقیه موارد به ترتیب
    rest_items = [
        ("coin_full", "سکه تمام امامی"),
        ("coin_half", "نیم سکه"),
        ("coin_quarter", "ربع سکه"),
        ("usd", "دلار تهران"),
        ("ounce", "اونس جهانی"),
    ]

    for symbol, title in rest_items:
        item = prices.get(symbol)

        if not isinstance(item, dict):
            lines.append(f"▫️ {title}: اطلاعات موجود نیست")
            continue

        price = to_number(item.get("price"))

        if price is None:
            logger.warning("قیمت %s معتبر نیست: %r", symbol, item.get("price"))
            lines.append(f"▫️ {title}: اطلاعات موجود نیست")
            continue

        if symbol == "ounce":
            number = fa_digits(f"{price:,.2f}")
            unit = "دلار"
        else:
            number = format_number(price)
            unit = "تومان"

        lines.append(f"🔸 {title}: {number} {unit}")

    updated_at = data.get("updated_at")

    if updated_at:
        tehran_time = to_tehran_time(updated_at)

        if tehran_time:
            lines.extend([
                "",
                f"آخرین به‌روزرسانی (به وقت تهران): {format_tehran_time(tehran_time)}"
            ])
        else:
            logger.warning("زمان به‌روزرسانی قابل تبدیل نبود: %r", updated_at)
            lines.extend(["", f"آخرین به‌روزرسانی: {updated_at}"])

    if used_gold is not None:
        lines.extend([
            "",
            f"🔸 طلای دست‌دوم (۱۸ عیار +۷٪): {format_number(used_gold)} تومان",
        ])
    else:
        lines.extend([
            "",
            "▫️ طلای دست‌دوم: اطلاعات موجود نیست",
        ])

    lines.extend([
        "━━━━━━━━━━━━━━",
        "منبع: طلاسنج",
        "https://talasanj.info"
    ])

    return "\n".join(lines)


# -------------------------
# ارتباط با بله
# -------------------------

def get_retry_delay(response):
    """مدت انتظار پیشنهادی سرور پس از خطای 429 را برمی‌گرداند."""
    delay = None

    try:
        data = response.json()
    except ValueError:
        data = None

    if isinstance(data, dict):
        parameters = data.get("parameters")

        if isinstance(parameters, dict):
            delay = parameters.get("retry_after")

    if delay is None:
        delay = response.headers.get("Retry-After")

    try:
        seconds = float(delay)
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER

    return max(seconds, 1)


def send_message(chat_id, text):
    for attempt in range(1, MAX_SEND_ATTEMPTS + 1):
        response = requests.post(
            f"{BALE_URL}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text
            },
            timeout=20
        )

        if response.status_code == 429 and attempt < MAX_SEND_ATTEMPTS:
            delay = get_retry_delay(response)
            logger.warning(
                "محدودیت ارسال (429) برای %s. تلاش %s از %s. انتظار %s ثانیه.",
                chat_id,
                attempt,
                MAX_SEND_ATTEMPTS,
                delay,
            )
            time.sleep(delay)
            continue

        response.raise_for_status()
        result = response.json()

        if not result.get("ok"):
            raise RuntimeError("ارسال پیام توسط بله تأیید نشد.")

        return result

    raise RuntimeError("ارسال پیام پس از چند تلاش ناموفق بود.")


def get_updates(offset=None):
    params = {"timeout": 5}

    if offset is not None:
        params["offset"] = offset

    response = requests.get(
        f"{BALE_URL}/getUpdates",
        params=params,
        timeout=15
    )

    response.raise_for_status()
    return response.json()


def set_bot_commands():
    """ثبت دستورات ربات در پنل بله (به‌صورت بهترین تلاش)."""
    commands = [
        {"command": "price", "description": "دریافت فوری قیمت‌ها"},
        {"command": "sendchannel", "description": "ارسال فوری گزارش به کانال"},
        {"command": "subscribe", "description": "فعال‌سازی/تنظیم گزارش خودکار"},
        {"command": "unsubscribe", "description": "غیرفعال‌سازی گزارش خودکار"},
        {"command": "status", "description": "وضعیت ربات"},
        {"command": "help", "description": "راهنما"},
    ]

    try:
        response = requests.post(
            f"{BALE_URL}/setMyCommands",
            json={"commands": commands},
            timeout=20,
        )
        response.raise_for_status()
        result = response.json()
        if result.get("ok"):
            logger.info("دستورات پنل ربات ثبت شد.")
        else:
            logger.warning("ثبت دستورات پنل ربات تأیید نشد: %s", result)
    except Exception as error:
        logger.warning("ثبت دستورات پنل ربات ناموفق بود: %s", error)


# -------------------------
# دستورات کاربران
# -------------------------

def normalize_command(text):
    """دستور را یکدست می‌کند؛ پسوند @نام‌ربات حذف می‌شود."""
    text = (text or "").strip()

    if not text.startswith("/"):
        return ""

    first_word = text.split()[0]
    command = first_word.split("@", 1)[0]

    return command.lower()


def command_argument(text):
    """متن بعد از دستور را برمی‌گرداند."""
    text = (text or "").strip()
    parts = text.split(maxsplit=1)
    if len(parts) < 2:
        return ""
    return parts[1].strip()


def ask_for_interval(chat_id):
    pending_input[chat_id] = "interval"
    send_message(
        chat_id,
        "لطفاً فاصله ارسال خودکار را به دقیقه وارد کنید.\n"
        f"مثال: {fa_digits('2')}\n\n"
        f"حداقل: {interval_label(MIN_AUTO_INTERVAL_MINUTES)} دقیقه\n"
        f"حداکثر: {interval_label(MAX_AUTO_INTERVAL_MINUTES)} دقیقه"
    )


def apply_interval_input(chat_id, text):
    minutes = parse_interval_minutes(text)

    if minutes is None:
        send_message(
            chat_id,
            "مقدار واردشده معتبر نیست.\n"
            f"لطفاً فقط یک عدد بر حسب دقیقه بفرستید (مثلاً {fa_digits('2')})."
        )
        return

    if minutes < MIN_AUTO_INTERVAL_MINUTES or minutes > MAX_AUTO_INTERVAL_MINUTES:
        send_message(
            chat_id,
            "بازه زمانی مجاز نیست.\n"
            f"لطفاً عددی بین {interval_label(MIN_AUTO_INTERVAL_MINUTES)} تا {interval_label(MAX_AUTO_INTERVAL_MINUTES)} دقیقه وارد کنید."
        )
        return

    set_interval_minutes(minutes)
    set_auto_enabled(True)
    pending_input.pop(chat_id, None)

    send_message(
        chat_id,
        "گزارش خودکار فعال شد.\n"
        f"قیمت‌ها هر {interval_label(minutes)} دقیقه یک‌بار در کانال {CHANNEL_ID} ارسال می‌شوند."
    )
    logger.info(
        "گزارش خودکار فعال شد. بازه: %s دقیقه. کانال: %s",
        minutes,
        CHANNEL_ID,
    )


def handle_message(message):
    chat_id = str(message["chat"]["id"])
    text = (message.get("text") or "").strip()
    command = normalize_command(text)

    if command:
        pending_input.pop(chat_id, None)

    if command == "/start":
        settings = get_settings()
        status_line = "فعال" if settings["auto_enabled"] else "غیرفعال"
        send_message(
            chat_id,
            "سلام! ربات قیمت زنده طلای دادرس آماده است.\n\n"
            f"این ربات فقط برای @{OWNER_USERNAME} فعال است.\n"
            f"گزارش خودکار در کانال {CHANNEL_ID} ارسال می‌شود.\n"
            f"وضعیت فعلی گزارش خودکار: {status_line}\n"
            f"بازه فعلی: هر {interval_label(settings['interval_minutes'])} دقیقه\n"
            f"ساعت فعالیت: {fa_digits('08:00')} تا {fa_digits('23:59')} (به وقت تهران)\n\n"
            "دستورات:\n"
            "/price - دریافت فوری قیمت‌ها\n"
            "/sendchannel - ارسال فوری گزارش به کانال\n"
            "/subscribe - فعال‌سازی/تنظیم زمان گزارش خودکار\n"
            "/unsubscribe - غیرفعال‌سازی گزارش خودکار\n"
            "/status - وضعیت ربات\n"
            "/help - راهنما"
        )

    elif command == "/price":
        send_message(chat_id, "در حال دریافت قیمت‌های بازار...")

        try:
            report = build_price_report()
            send_message(chat_id, report)
        except Exception as error:
            logger.exception("خطای دریافت قیمت: %s", error)
            send_message(
                chat_id,
                "دریافت قیمت‌ها با خطا مواجه شد. بعداً دوباره تلاش کنید."
            )

    elif command == "/sendchannel":
        send_message(chat_id, f"در حال دریافت قیمت‌ها و ارسال به کانال {CHANNEL_ID}...")

        try:
            report = build_price_report()
            send_message(CHANNEL_ID, report)
            send_message(chat_id, f"گزارش با موفقیت به کانال {CHANNEL_ID} ارسال شد.")
            logger.info("گزارش تستی/دستی توسط مالک به کانال ارسال شد.")
        except Exception as error:
            logger.exception("خطای ارسال دستی به کانال: %s", error)
            send_message(
                chat_id,
                "ارسال گزارش به کانال با خطا مواجه شد. لاگ را بررسی کنید."
            )

    elif command == "/subscribe":
        argument = command_argument(text)
        if argument:
            apply_interval_input(chat_id, argument)
        else:
            ask_for_interval(chat_id)

    elif command == "/unsubscribe":
        set_auto_enabled(False)
        send_message(
            chat_id,
            "گزارش خودکار غیرفعال شد.\n"
            "برای فعال‌سازی دوباره /subscribe را بفرستید."
        )
        logger.info("گزارش خودکار توسط مالک غیرفعال شد.")

    elif command == "/status":
        settings = get_settings()
        if settings["auto_enabled"]:
            status = "فعال"
        else:
            status = "غیرفعال"

        within_active_hours = is_within_active_hours()
        active_now = "بله" if within_active_hours else "خیر (خارج از ساعت فعالیت)"

        send_message(
            chat_id,
            "وضعیت ربات:\n"
            f"گزارش خودکار: {status}\n"
            f"بازه ارسال: هر {interval_label(settings['interval_minutes'])} دقیقه\n"
            f"ساعت فعالیت: {fa_digits('08:00')} تا {fa_digits('23:59')} (به وقت تهران)\n"
            f"در بازه فعالیت الان: {active_now}\n"
            f"کانال مقصد: {CHANNEL_ID}\n"
            f"مالک مجاز: @{OWNER_USERNAME}"
        )

    elif command == "/help":
        send_message(
            chat_id,
            "راهنمای ربات طلای دادرس\n\n"
            "/start - شروع\n"
            "/price - قیمت فوری\n"
            "/sendchannel - ارسال فوری گزارش به کانال\n"
            "/subscribe - فعال‌سازی/تنظیم زمان گزارش خودکار (ربات زمان را به دقیقه می‌پرسد)\n"
            "/unsubscribe - لغو گزارش خودکار\n"
            "/status - وضعیت ربات\n"
            "/help - راهنما"
        )

    elif pending_input.get(chat_id) == "interval":
        if not text:
            ask_for_interval(chat_id)
            return
        apply_interval_input(chat_id, text)


# -------------------------
# ارسال گزارش خودکار
# -------------------------

def send_automatic_report_to_channel():
    logger.info("ارسال گزارش خودکار به کانال %s ...", CHANNEL_ID)

    report = build_price_report()
    send_message(CHANNEL_ID, report)

    logger.info("گزارش خودکار به کانال ارسال شد.")


def auto_report_loop(stop_event):
    """ارسال گزارش خودکار بر اساس بازه تنظیم‌شده."""
    last_sent_at = time.monotonic()
    was_outside_active_hours = False

    while not stop_event.is_set():
        try:
            settings = get_settings()
            within_active_hours = is_within_active_hours()

            if settings["auto_enabled"] and within_active_hours:
                if was_outside_active_hours:
                    logger.info("بازه فعالیت شروع شد؛ ارسال خودکار فعال است.")
                    was_outside_active_hours = False
                    # در شروع بازه فعالیت، اولین گزارش بلافاصله ارسال شود.
                    last_sent_at = 0.0

                interval_seconds = max(
                    settings["interval_minutes"] * 60,
                    MIN_AUTO_INTERVAL_MINUTES * 60,
                )
                now = time.monotonic()

                if now - last_sent_at >= interval_seconds:
                    try:
                        send_automatic_report_to_channel()
                    except Exception as error:
                        logger.exception("خطا در ارسال گزارش خودکار: %s", error)
                    last_sent_at = time.monotonic()
            else:
                # خارج از ساعات فعالیت یا غیرفعال: تایمر ریست شود تا در شروع بازه بعدی
                # یک فاصله کامل صبر شود.
                if settings["auto_enabled"] and not within_active_hours and not was_outside_active_hours:
                    logger.info("خارج از ساعات فعالیت (۰۸:۰۰ تا ۲۳:۵۹)؛ ارسال خودکار موقتاً متوقف شد.")
                    was_outside_active_hours = True
                if not settings["auto_enabled"]:
                    was_outside_active_hours = False
                last_sent_at = time.monotonic()
        except Exception as error:
            logger.exception("خطا در حلقه گزارش خودکار: %s", error)

        stop_event.wait(5)


# -------------------------
# اجرای اصلی
# -------------------------

def main():
    setup_logging()
    init_database()

    settings = get_settings()

    logger.info("ربات قیمت زنده طلای دادرس فعال شد.")
    logger.info("مالک مجاز: @%s", OWNER_USERNAME)
    logger.info("کانال مقصد: %s", CHANNEL_ID)
    logger.info("وضعیت ارسال خودکار: %s", "فعال" if settings["auto_enabled"] else "غیرفعال")
    logger.info("فاصله ارسال خودکار: %s دقیقه", settings["interval_minutes"])
    logger.info("ساعت فعالیت ارسال خودکار: %02d:00 تا %02d:59 (تهران)", ACTIVE_START_HOUR, ACTIVE_END_HOUR - 1)
    logger.info("فایل پایگاه داده: %s", DB_PATH)

    set_bot_commands()

    stop_event = threading.Event()
    report_thread = threading.Thread(
        target=auto_report_loop,
        args=(stop_event,),
        name="auto-report",
        daemon=True,
    )
    report_thread.start()

    if settings["auto_enabled"]:
        logger.info(
            "نخستین گزارش خودکار حدود %s دقیقه دیگر ارسال می‌شود.",
            interval_label(settings["interval_minutes"]),
        )
    else:
        logger.info("گزارش خودکار غیرفعال است؛ تا فعال‌سازی چیزی به کانال ارسال نمی‌شود.")

    offset = None

    try:
        while True:
            try:
                data = get_updates(offset)

                if data.get("ok"):
                    for update in data.get("result", []):
                        offset = update["update_id"] + 1

                        message = update.get("message")

                        if not message:
                            continue

                        if not is_owner(message):
                            continue

                        try:
                            handle_message(message)
                        except Exception as error:
                            logger.exception("خطای پردازش پیام: %s", error)

            except requests.exceptions.RequestException as error:
                logger.warning("خطای ارتباط با سرور: %s", error)
                time.sleep(5)

            except Exception as error:
                logger.exception("خطای برنامه: %s", error)
                time.sleep(3)

    except KeyboardInterrupt:
        logger.info("ربات متوقف شد.")

    finally:
        stop_event.set()
        report_thread.join(timeout=5)


if __name__ == "__main__":
    main()
