
import os
import requests
from dotenv import load_dotenv

load_dotenv()

token = os.getenv("BALE_BOT_TOKEN", "").strip()

if not token:
    print("خطا: توکن پیدا نشد.")
    raise SystemExit

url = f"https://tapi.bale.ai/bot{token}/getMe"

try:
    response = requests.get(url, timeout=20)

    print("HTTP Status:", response.status_code)

    try:
        data = response.json()
    except ValueError:
        print("پاسخ سرور JSON نیست.")
        raise SystemExit

    if data.get("ok"):
        print("اتصال موفق است!")
        print("نام ربات:", data["result"].get("first_name"))
        print("نام کاربری:", data["result"].get("username"))
    else:
        print("شرح خطا:", data.get("description"))
        print("کد خطا:", data.get("error_code"))

except requests.exceptions.RequestException as error:
    print("خطای ارتباطی:", type(error).__name__)
