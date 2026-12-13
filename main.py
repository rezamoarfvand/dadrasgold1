"""نقطه شروع ربات برای Railway.

Nixpacks فایل main.py را خودکار پیدا می‌کند و اجرا می‌کند.
پس اگر railway.json خوانده نشود هم ربات بالا می‌آید.
"""

import runpy
from pathlib import Path

BOT_PATH = Path(__file__).resolve().parent / "app" / "bot.py"

runpy.run_path(str(BOT_PATH), run_name="__main__")
