
import os
import requests
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("TALASANJ_KEY")

URL = "https://talasanj.info/api/v1/prices"

if not API_KEY:
    print("خطا: کلید TALASANJ_KEY در فایل .env پیدا نشد.")
    raise SystemExit(1)

headers = {
    "Authorization": f"Bearer {API_KEY}",
    "X-Client-Name": "DadrasGold",
}

try:
    print("در حال اتصال به طلاسنج...")

    response = requests.get(
        URL,
        headers=headers,
        timeout=20
    )

    print("HTTP Status:", response.status_code)

    if response.status_code != 200:
        print("پاسخ خطا:")
        print(response.text[:1000])
        raise SystemExit(1)

    data = response.json()
    prices = data.get("prices", {})

    if not prices:
        print("اطلاعات قیمت در پاسخ پیدا نشد.")
        print("ساختار پاسخ:")
        print(data)
        raise SystemExit(1)

    def persian_digits(value):
        return str(value).translate(
            str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
        )

    print("\n===== گزارش آزمایشی DadrasGold =====\n")

    for symbol, item in prices.items():
        if not isinstance(item, dict):
            continue

        price = item.get("price")

        if price is None:
            continue

        print(
            f"{symbol}: "
            f"{persian_digits(f'{price:,}')} تومان"
        )

    print("\nزمان به‌روزرسانی:")
    print(data.get("updated_at", "در پاسخ موجود نیست"))

    print("\nوضعیت ذکر منبع:")
    print(data.get("attribution", "در پاسخ موجود نیست"))

    print("\nقیمت‌ها از طلاسنج:")
    print("https://talasanj.info")

    print("\nآزمایش دریافت قیمت با موفقیت انجام شد.")

except requests.exceptions.Timeout:
    print("خطا: زمان اتصال به سرور تمام شد.")

except requests.exceptions.RequestException as error:
    print("خطای ارتباط با سرور:", error)

except ValueError:
    print("پاسخ سرور JSON معتبر نیست.")

