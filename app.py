import os
import re
import time
import json
import hashlib
import sqlite3
import logging
import threading
import tempfile
import subprocess
from pathlib import Path
from urllib.parse import urljoin, urlparse
from collections import defaultdict

import requests
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify, render_template
from dotenv import load_dotenv
import yt_dlp
import imageio_ffmpeg

# ==================== إعدادات ====================
load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-7s | %(message)s")
log = logging.getLogger("img-bot")
app = Flask(__name__)

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "my_secret_123").strip()
DB_PATH = os.getenv("DB_PATH", "images.db")

MAX_PER_HOUR = int(os.getenv("MAX_PER_HOUR", "5"))
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "2"))
MAX_IMAGES_PER_USER = int(os.getenv("MAX_IMAGES_PER_USER", "10"))
VIDEO_FRAMES = int(os.getenv("VIDEO_FRAMES", "3"))

download_semaphore = threading.Semaphore(MAX_CONCURRENT)
USER_LIMITS = defaultdict(lambda: {"count": 0, "reset": 0})

# ==================== قاعدة البيانات ====================
def db_init():
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("""CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
        joined_at REAL, last_used REAL, usage_count INTEGER DEFAULT 0,
        is_banned INTEGER DEFAULT 0)""")
    con.execute("""CREATE TABLE IF NOT EXISTS sent_images (
        url_hash TEXT PRIMARY KEY, url TEXT, sent_at REAL)""")
    con.commit(); con.close()

db_init()

def db_upsert_user(user_id, username, first_name):
    con = sqlite3.connect(DB_PATH)
    con.execute("""INSERT INTO users (user_id, username, first_name, joined_at, last_used)
        VALUES (?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET
        username=excluded.username, first_name=excluded.first_name""",
        (user_id, username or "", first_name or "", time.time(), time.time()))
    con.commit(); con.close()

def db_get_user(user_id):
    con = sqlite3.connect(DB_PATH)
    r = con.execute("SELECT is_banned FROM users WHERE user_id=?", (user_id,)).fetchone()
    con.close(); return r

def db_increment_usage(user_id):
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE users SET usage_count=usage_count+1, last_used=? WHERE user_id=?", (time.time(), user_id))
    con.commit(); con.close()

def db_set_ban(user_id, banned):
    con = sqlite3.connect(DB_PATH)
    con.execute("UPDATE users SET is_banned=? WHERE user_id=?", (1 if banned else 0, user_id))
    con.commit(); con.close()

def db_stats():
    con = sqlite3.connect(DB_PATH)
    total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    banned = con.execute("SELECT COUNT(*) FROM users WHERE is_banned=1").fetchone()[0]
    con.close()
    return {"total": total, "banned": banned}

# ==================== تلغرام ====================
def tg_call(method, **kwargs):
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", timeout=30, **kwargs)
        return r.json().get("ok", False)
    except: return False

def tg_send_text(chat_id, text):
    tg_call("sendMessage", data={"chat_id": chat_id, "text": text, "parse_mode": "HTML"})

def tg_send_photo(chat_id, img_bytes, caption=""):
    tg_call("sendPhoto", data={"chat_id": chat_id, "caption": caption}, files={"photo": ("img.jpg", img_bytes, "image/jpeg")})

# ==================== استخراج الصور ====================
def extract_images_from_video(url):
    images = []
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    
    with tempfile.TemporaryDirectory() as tmp:
        out_tpl = os.path.join(tmp, "vid.%(ext)s")
        ydl_opts = {"quiet": True, "outtmpl": out_tpl, "format": "worst[ext=mp4]/worst", "max_filesize": 15*1024*1024}
        
        info = None
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "skip_download": True}) as ydl:
                info = ydl.extract_info(url, download=False)
        except: pass

        # 1. محاولة جلب الصورة المصغرة
        if info and info.get("thumbnail"):
            try:
                r = requests.get(info["thumbnail"], timeout=10)
                if r.ok: images.append(r.content)
            except: pass

        # 2. تحميل الفيديو واستخراج إطارات
        if len(images) < VIDEO_FRAMES:
            try:
                with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                    info = ydl.extract_info(url, download=True)
                    vid_path = ydl.prepare_filename(info)
                
                if os.path.exists(vid_path):
                    for i in range(VIDEO_FRAMES):
                        frame_path = os.path.join(tmp, f"f{i}.jpg")
                        subprocess.run([ffmpeg, "-y", "-ss", str(i+1), "-i", vid_path, "-frames:v", "1", "-q:v", "2", frame_path], capture_output=True)
                        if os.path.exists(frame_path):
                            with open(frame_path, "rb") as f: images.append(f.read())
            except Exception as e:
                log.warning(f"Download error: {e}")
                
    return images

# ==================== معالجة الرسائل ====================
def handle_message(update):
    msg = update.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    user_id = msg.get("from", {}).get("id")
    text = (msg.get("text") or "").strip()
    
    if not chat_id or not user_id: return
    db_upsert_user(user_id, msg.get("from", {}).get("username"), msg.get("from", {}).get("first_name"))

    # أوامر المالك
    if user_id == ADMIN_ID and text.startswith("/"):
        if text == "/stats":
            s = db_stats()
            tg_send_text(chat_id, f"📊 إحصائيات:\nالمستخدمون: {s['total']}\nالمحظورون: {s['banned']}")
        elif text.startswith("/ban"):
            try: db_set_ban(int(text.split()[1]), True); tg_send_text(chat_id, "تم الحظر")
            except: tg_send_text(chat_id, "استخدم: /ban 123456")
        return

    if text in ("/start", "/help"):
        tg_send_text(chat_id, "أهلاً بك! أرسل رابط فيديو (انستغرام/تيك توك/يوتيوب) وسأستخرج لك الصور.")
        return
        
    if not text.startswith("http"):
        tg_send_text(chat_id, "أرسل رابطاً صحيحاً.")
        return

    u = db_get_user(user_id)
    if u and u[0] == 1:
        tg_send_text(chat_id, "⛔ أنت محظور.")
        return

    now = time.time()
    lim = USER_LIMITS[user_id]
    if now > lim["reset"]: lim["count"], lim["reset"] = 0, now + 3600
    if lim["count"] >= MAX_PER_HOUR:
        tg_send_text(chat_id, f"⏳ تجاوزت الحد ({MAX_PER_HOUR}/ساعة).")
        return
    lim["count"] += 1

    if not download_semaphore.acquire(blocking=False):
        tg_send_text(chat_id, "⏳ الخادم مشغول، حاول بعد قليل.")
        return

    try:
        tg_send_text(chat_id, "⏳ جاري المعالجة...")
        images = extract_images_from_video(text)[:MAX_IMAGES_PER_USER]
        if not images:
            tg_send_text(chat_id, "❌ لم أستخرج صوراً.")
        else:
            for i, img in enumerate(images):
                tg_send_photo(chat_id, img, f"صورة {i+1}")
            db_increment_usage(user_id)
            tg_send_text(chat_id, f"✅ تم إرسال {len(images)} صورة.")
    except Exception as e:
        tg_send_text(chat_id, "❌ حدث خطأ أثناء المعالجة.")
    finally:
        download_semaphore.release()

# ==================== مسارات الويب ====================
@app.route("/")
def index():
    return render_template("index.html")

@app.route(f"/webhook/{WEBHOOK_SECRET}", methods=["POST"])
def webhook():
    update = request.get_json(silent=True) or {}
    threading.Thread(target=handle_message, args=(update,), daemon=True).start()
    return "ok", 200
@app.route("/setup-webhook")
def setup():
    base = request.host_url.replace("http://", "https://").rstrip("/")
    url = f"https://api.telegram.org/bot{TOKEN}/setWebhook?url={base}/webhook/{WEBHOOK_SECRET}"
    r = requests.get(url)
    return jsonify(r.json())

if __name__ == "__main__":
    app.run(port=int(os.getenv("PORT", 5000)))