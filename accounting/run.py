"""اجرای نرم‌افزار حساب‌یار.

    python run.py            -> http://127.0.0.1:5000  (کاربر پیش‌فرض: admin / admin)

متغیرهای محیطی اختیاری:
    HESAB_DATA   پوشه داده‌ها (پیش‌فرض ./data)
    HESAB_DB     مسیر فایل پایگاه داده (پیش‌فرض ./data/hesab.db)
    HESAB_HOST / HESAB_PORT
"""
import os

from hesab.web import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host=os.environ.get("HESAB_HOST", "127.0.0.1"), port=int(os.environ.get("HESAB_PORT", "5000")),
            debug=False)
