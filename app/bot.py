import logging
import os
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

DEFAULT_AUTO_INTERVAL_MINUTES = 30
MIN_AUTO_INTERVAL_MINUTES = 1

MAX_SEND_ATTEMPTS = 3
DEFAULT_RETRY_AFTER = 5

# ایران از سال ۱۴۰۱ ساعت تابستانی ندارد؛ اختلاف ثابت ۳:۳۰ است.
TEHRAN_FALLBACK_OFFSET = timezone(timedelta(hours=3, minutes=30), "Tehran")

ITEMS = [
    ("gram18", "طلای ۱۸ عیار"),
    ("gram24", "طلای ۲۴ عیار"),
    ("mazaneh", "مظنه هر مثقال"),
    ("coin_full", "سکه تمام امامی"),
    ("coin_half", "نیم سکه"),
    ("coin_quarter", "ربع سکه"),
    ("usd", "دلار تهران"),
    ("ounce", "اونس جهانی"),
]

logger = logging.getLogger("dadrasgold")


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
    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    logger.propagate = False


def get_auto_interval_minutes():
    raw_value = os.getenv("AUTO_INTERVAL_MINUTES", "").strip()

    if not raw_value:
        return DEFAULT_AUTO_INTERVAL_MINUTES

    try:
        minutes = float(raw_value)
    except ValueError:
        logger.warning(
            "مقدار AUTO_INTERVAL_MINUTES معتبر نیست (%s). مقدار پیش‌فرض %s دقیقه استفاده می‌شود.",
            raw_value,
            DEFAULT_AUTO_INTERVAL_MINUTES,
        )
        return DEFAULT_AUTO_INTERVAL_MINUTES

    if minutes < MIN_AUTO_INTERVAL_MINUTES:
        logger.warning(
            "AUTO_INTERVAL_MINUTES کمتر از %s دقیقه است. به %s دقیقه تغییر کرد.",
            MIN_AUTO_INTERVAL_MINUTES,
            MIN_AUTO_INTERVAL_MINUTES,
        )
        return MIN_AUTO_INTERVAL_MINUTES

    return minutes


def interval_label(minutes):
    if float(minutes).is_integer():
        return fa_digits(int(minutes))
    return fa_digits(f"{minutes:.1f}")


# -------------------------
# پایگاه داده کاربران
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
            CREATE TABLE IF NOT EXISTS subscribers (
                chat_id TEXT PRIMARY KEY,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)


def subscribe(chat_id):
    with db_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO subscribers (chat_id) VALUES (?)",
            (str(chat_id),)
        )


def unsubscribe(chat_id):
    with db_connection() as conn:
        conn.execute(
            "DELETE FROM subscribers WHERE chat_id = ?",
            (str(chat_id),)
        )


def is_subscribed(chat_id):
    with db_connection() as conn:
        result = conn.execute(
            "SELECT 1 FROM subscribers WHERE chat_id = ?",
            (str(chat_id),)
        ).fetchone()

    return result is not None


def get_subscribers():
    with db_connection() as conn:
        rows = conn.execute(
            "SELECT chat_id FROM subscribers"
        ).fetchall()

    return [row[0] for row in rows]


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

    lines = [
        "📊 گزارش قیمت بازار",
        "🟡 قیمت زنده طلای دادرس",
        "━━━━━━━━━━━━━━",
        ""
    ]

    for symbol, title in ITEMS:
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
            logger.warning(
                "زمان به‌روزرسانی قابل تبدیل نبود: %r", updated_at
            )
            lines.extend(["", f"آخرین به‌روزرسانی: {updated_at}"])

    lines.extend([
        "",
        "طلای دست‌دوم: در منبع فعلی موجود نیست.",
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


def handle_message(message, auto_interval_minutes):
    chat_id = str(message["chat"]["id"])
    command = normalize_command(message.get("text"))

    if command == "/start":
        send_message(
            chat_id,
            "سلام! به ربات قیمت زنده طلای دادرس خوش آمدید.\n\n"
            "دستورات ربات:\n"
            "/price - دریافت فوری قیمت‌ها\n"
            "/subscribe - فعال‌سازی گزارش خودکار\n"
            "/unsubscribe - غیرفعال‌سازی گزارش خودکار\n"
            "/status - وضعیت عضویت\n"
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

    elif command == "/subscribe":
        if is_subscribed(chat_id):
            send_message(
                chat_id,
                "عضویت شما از قبل فعال است."
            )
        else:
            subscribe(chat_id)
            send_message(
                chat_id,
                "عضویت شما با موفقیت فعال شد.\n"
                f"از این پس گزارش قیمت‌ها تقریباً هر {interval_label(auto_interval_minutes)} دقیقه ارسال می‌شود.\n"
                "برای لغو عضویت /unsubscribe را بفرستید."
            )

    elif command == "/unsubscribe":
        if is_subscribed(chat_id):
            unsubscribe(chat_id)
            send_message(
                chat_id,
                "عضویت خودکار شما غیرفعال شد."
            )
        else:
            send_message(
                chat_id,
                "شما عضو گزارش خودکار نیستید."
            )

    elif command == "/status":
        if is_subscribed(chat_id):
            status = "گزارش خودکار برای شما فعال است."
        else:
            status = "گزارش خودکار برای شما غیرفعال است."

        send_message(chat_id, status)

    elif command == "/help":
        send_message(
            chat_id,
            "راهنمای ربات طلای دادرس\n\n"
            "/start - شروع\n"
            "/price - قیمت فوری\n"
            "/subscribe - فعال‌سازی گزارش خودکار\n"
            "/unsubscribe - لغو گزارش خودکار\n"
            "/status - وضعیت عضویت\n"
            "/help - راهنما"
        )


# -------------------------
# ارسال گزارش خودکار
# -------------------------

def send_automatic_report():
    subscribers = get_subscribers()

    if not subscribers:
        return

    logger.info("ارسال گزارش خودکار برای %s کاربر...", len(subscribers))

    try:
        report = build_price_report()
    except Exception as error:
        logger.exception("خطا در تهیه گزارش خودکار: %s", error)
        return

    for chat_id in subscribers:
        try:
            send_message(chat_id, report)
            logger.info("گزارش ارسال شد: %s", chat_id)

        except Exception as error:
            logger.warning("خطا در ارسال به کاربر %s: %s", chat_id, error)


def auto_report_loop(interval_seconds, stop_event):
    """ارسال گزارش خودکار در ترد جدا؛ حلقه دریافت پیام را قفل نمی‌کند."""
    while not stop_event.wait(interval_seconds):
        try:
            send_automatic_report()
        except Exception as error:
            logger.exception("خطا در ارسال گزارش خودکار: %s", error)


# -------------------------
# اجرای اصلی
# -------------------------

def main():
    setup_logging()

    auto_interval_minutes = get_auto_interval_minutes()
    auto_interval = auto_interval_minutes * 60

    init_database()

    logger.info("ربات قیمت زنده طلای دادرس فعال شد.")
    logger.info("سیستم عضویت خودکار آماده است.")
    logger.info("فاصله ارسال خودکار: %s دقیقه.", auto_interval_minutes)
    logger.info("فایل پایگاه داده: %s", DB_PATH)

    stop_event = threading.Event()
    report_thread = threading.Thread(
        target=auto_report_loop,
        args=(auto_interval, stop_event),
        name="auto-report",
        daemon=True,
    )
    report_thread.start()

    logger.info(
        "نخستین گزارش خودکار حدود %s ثانیه دیگر ارسال می‌شود.",
        int(auto_interval),
    )

    offset = None

    try:
        while True:
            try:
                data = get_updates(offset)

                if data.get("ok"):
                    for update in data.get("result", []):
                        offset = update["update_id"] + 1

                        message = update.get("message")

                        if message:
                            try:
                                handle_message(message, auto_interval_minutes)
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
