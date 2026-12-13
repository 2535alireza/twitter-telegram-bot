#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram bot that watches Twitter/X pages and forwards their latest posts
(text, photos, videos) to Telegram. Runs every 10 minutes via GitHub Actions.

Accounts and settings live in state.json, which this script commits back to
the repository so state survives between runs.
"""

import json
import os
import re
import sys
import tempfile
import traceback

import requests

TWITTER_API = "https://api.twitterapi.io"
TWITTER_API_KEY = os.environ.get("TWITTER_API_KEY", "")
BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")

STATE_FILE = "state.json"
MAX_NEW_PER_ACCOUNT = 10   # at most this many new posts forwarded per check
MAX_MEDIA_PER_TWEET = 4    # Telegram albums hold up to 10, keep it small
MAX_VIDEO_BYTES = 48 * 1024 * 1024  # Telegram upload limit is 50 MB

session = requests.Session()


def log(*args):
    print(*args, flush=True)


# --------------------------------------------------------------------------
# State helpers
# --------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    state.setdefault("chat_id", None)
    state.setdefault("update_offset", None)
    state.setdefault("accounts", [])
    return state


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------
# Telegram helpers
# --------------------------------------------------------------------------

def tg_call(method, data=None, files=None, timeout=60):
    url = "https://api.telegram.org/bot{}/{}".format(BOT_TOKEN, method)
    if files:
        resp = session.post(url, data=data, files=files, timeout=timeout)
    else:
        resp = session.post(url, json=data, timeout=timeout)
    body = resp.json()
    if not body.get("ok"):
        raise RuntimeError("Telegram {} failed: {}".format(method, body.get("description")))
    return body["result"]


def get_updates(offset):
    """Short-poll pending commands. Returns list of updates."""
    result = tg_call("getUpdates", data={
        "offset": offset,
        "timeout": 1,
        "allowed_updates": ["message"],
    }, timeout=20)
    return result or []


def send_message(chat_id, text, reply_markup=None):
    data = {
        "chat_id": chat_id,
        "text": text[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        data["reply_markup"] = reply_markup
    return tg_call("sendMessage", data=data)


def download_to_temp(url, suffix):
    resp = session.get(url, stream=True, timeout=120)
    resp.raise_for_status()
    size = int(resp.headers.get("content-length") or 0)
    if size and size > MAX_VIDEO_BYTES:
        raise RuntimeError("file too large: {} bytes".format(size))
    path = tempfile.NamedTemporaryFile(suffix=suffix, delete=False).name
    done = 0
    with open(path, "wb") as f:
        for chunk in resp.iter_content(chunk_size=1024 * 256):
            done += len(chunk)
            if done > MAX_VIDEO_BYTES:
                f.close()
                os.unlink(path)
                raise RuntimeError("file too large while downloading")
            f.write(chunk)
    return path


def send_photo(chat_id, caption, photo_url):
    try:
        return tg_call("sendPhoto", data={
            "chat_id": chat_id, "photo": photo_url,
            "caption": caption, "parse_mode": "HTML",
        })
    except Exception:
        # Telegram could not fetch the URL; download and upload it ourselves.
        path = download_to_temp(photo_url, ".jpg")
        try:
            with open(path, "rb") as f:
                return tg_call("sendPhoto", data={
                    "chat_id": chat_id,
                    "caption": caption, "parse_mode": "HTML",
                }, files={"photo": f})
        finally:
            os.unlink(path)


def send_video(chat_id, caption, video_url):
    path = download_to_temp(video_url, ".mp4")
    try:
        with open(path, "rb") as f:
            return tg_call("sendVideo", data={
                "chat_id": chat_id,
                "caption": caption, "parse_mode": "HTML",
                "supports_streaming": True,
            }, files={"video": f}, timeout=300)
    finally:
        os.unlink(path)


def send_album(chat_id, caption, photo_urls):
    """Send up to 4 photos as one album. Falls back to single photos."""
    items = []
    for i, url in enumerate(photo_urls[:MAX_MEDIA_PER_TWEET]):
        item = {"type": "photo", "media": url}
        if i == 0 and caption:
            item["caption"] = caption
            item["parse_mode"] = "HTML"
        items.append(item)
    try:
        return tg_call("sendMediaGroup", data={"chat_id": chat_id, "media": json.dumps(items)})
    except Exception:
        # Fallback: send one by one.
        last = None
        for i, url in enumerate(items):
            cap = caption if i == 0 else None
            try:
                last = send_photo(chat_id, cap, url["media"])
            except Exception:
                pass
        if last is None:
            raise
        return last


def send_tweet(chat_id, tweet):
    caption = build_caption(tweet)
    photos, videos = extract_media(tweet)

    # If nothing worked, at least send the text + link.
    fallback = None

    for v in videos:
        try:
            send_video(chat_id, caption, v["url"])
            return
        except Exception as e:
            log("video send failed: {}".format(e))
            fallback = fallback or lambda: send_message(
                chat_id, caption + "\n🎬 لینک ویدیو: " + v["url"])

    if photos:
        try:
            if len(photos) == 1:
                send_photo(chat_id, caption, photos[0])
            else:
                send_album(chat_id, caption, photos)
            return
        except Exception as e:
            log("photo send failed: {}".format(e))
            fallback = fallback or (lambda: send_message(chat_id, caption))

    if fallback:
        fallback()
        return
    if caption:
        send_message(chat_id, caption)


# --------------------------------------------------------------------------
# Twitter helpers
# --------------------------------------------------------------------------

def fetch_tweets(username):
    headers = {"X-API-Key": TWITTER_API_KEY}
    resp = session.get(TWITTER_API + "/twitter/user/last_tweets",
                       params={"userName": username}, headers=headers, timeout=60)
    resp.raise_for_status()
    body = resp.json()
    if body.get("status") != "success":
        raise RuntimeError("twitterapi.io error: {}".format(body.get("msg") or body))
    data = body.get("data") or {}
    return data.get("tweets") or []


def extract_media(tweet):
    photos, videos = [], []
    for m in tweet.get("mediaPhotos") or []:
        if m.get("url"):
            photos.append(m["url"])
    for v in tweet.get("mediaVideos") or []:
        url = None
        variants = v.get("variants") or []
        mp4s = [x for x in variants
                if str(x.get("contentType") or "").lower() == "video/mp4"]
        if mp4s:
            best = max(mp4s, key=lambda x: x.get("bitrate") or 0)
            url = best.get("url")
        elif v.get("url"):
            url = v.get("url")
        if url:
            videos.append({"url": url})
    return photos, videos


def html_escape(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_caption(tweet):
    author = tweet.get("author") or {}
    name = html_escape(author.get("name") or "")
    username = html_escape(author.get("userName") or "")
    text = html_escape((tweet.get("text") or "").strip())
    if len(text) > 900:
        text = text[:900] + "…"
    url = html_escape(tweet.get("url") or "https://x.com/{}/".format(username))
    parts = []
    if name or username:
        parts.append("🐦 <b>{} (@{})</b>".format(name, username))
    if text:
        parts.append(text)
    if url:
        parts.append('🔗 <a href="{}">مشاهده در توییتر</a>'.format(url))
    return "\n\n".join(parts)


def extract_username(arg):
    """Accept '@name', 'name', 'https://x.com/name', 'https://twitter.com/name'."""
    arg = (arg or "").strip()
    arg = re.sub(r"^https?://(www\.)?(x|twitter)\.com/", "", arg, flags=re.I)
    arg = arg.lstrip("@")
    arg = arg.split("?")[0].split("/")[0].strip()
    if re.fullmatch(r"[A-Za-z0-9_]{1,15}", arg):
        return arg
    return None


def find_account(state, username):
    for acc in state["accounts"]:
        if acc["username"].lower() == username.lower():
            return acc
    return None


# --------------------------------------------------------------------------
# Command handling
# --------------------------------------------------------------------------

HELP_TEXT = (
    "سلام! 👋\n"
    "من هر ۱۰ دقیقه پیج‌های توییتری که اضافه می‌کنی را چک می‌کنم و پست‌های جدید "
    "(متن، عکس و ویدیو) را همین‌جا می‌فرستم.\n\n"
    "دستورها:\n"
    "➕ /add نام_پیج — مثلا: /add cnn یا /add @cnn یا لینک پرفایل\n"
    "➖ /remove نام_پیج — حذف یک پیج\n"
    "📋 /list — نمایش پیج‌های ثبت‌شده\n"
    "❓ /help — همین راهنما"
)


def cmd_start(state, chat_id):
    state["chat_id"] = chat_id
    send_message(chat_id, HELP_TEXT)


def cmd_add(state, chat_id, arg):
    username = extract_username(arg)
    if not username:
        send_message(chat_id, "❌ نام پیج را درست بنویس. مثال:\n/add cnn")
        return
    if find_account(state, username):
        send_message(chat_id, "⚠️ پیج @{} قبلا اضافه شده است.".format(username))
        return
    send_message(chat_id, "⏳ در حال بررسی پیج @{}...".format(username))
    tweets = fetch_tweets(username)
    if not tweets:
        send_message(chat_id, "❌ پیج @{} پیدا نشد یا توییتی ندارد.".format(username))
        return
    newest = tweets[0]
    acc = {
        "username": (newest.get("author") or {}).get("userName") or username,
        "label": (newest.get("author") or {}).get("name") or username,
        "last_id": newest.get("id"),
    }
    state["accounts"].append(acc)
    send_message(
        chat_id,
        "✅ پیج <b>@{}</b> اضافه شد. از این به بعد هر ۱۰ دقیقه چک می‌کنم و پست‌های جدیدش را می‌فرستم.\n"
        "برای دیدن لیست: /list".format(acc["username"]))


def cmd_remove(state, chat_id, arg):
    username = extract_username(arg)
    if not username:
        send_message(chat_id, "❌ نام پیج را درست بنویس. مثال:\n/remove cnn")
        return
    for i, acc in enumerate(state["accounts"]):
        if acc["username"].lower() == username.lower():
            state["accounts"].pop(i)
            send_message(chat_id, "✅ پیج @{} حذف شد.".format(acc["username"]))
            return
    send_message(chat_id, "⚠️ پیج @{} در لیست نیست.".format(username))


def cmd_list(state, chat_id):
    if not state["accounts"]:
        send_message(chat_id, "هنوز پیجی اضافه نشده. با /add نام_پیج شروع کن.")
        return
    lines = ["📋 پیج‌های ثبت‌شده:\n"]
    for acc in state["accounts"]:
        lines.append("• @{} — <a href=\"https://x.com/{}\">پروفایل</a>".format(
            html_escape(acc["username"]), html_escape(acc["username"])))
    send_message(chat_id, "\n".join(lines))


def process_commands(state):
    chat_id = state.get("chat_id")
    updates = get_updates(state.get("update_offset") or 0)
    for upd in updates:
        state["update_offset"] = upd["update_id"] + 1
        msg = upd.get("message") or {}
        text = (msg.get("text") or "").strip()
        from_chat = (msg.get("chat") or {}).get("id")
        if not text.startswith("/"):
            continue
        # Only answer the chat that started the bot.
        if chat_id and from_chat != chat_id:
            continue
        parts = text.split(None, 1)
        command = parts[0].split("@")[0].lower()
        arg = parts[1] if len(parts) > 1 else ""
        try:
            if command in ("/start", "/help"):
                cmd_start(state, from_chat)
            elif command == "/add":
                cmd_add(state, from_chat, arg)
            elif command == "/remove":
                cmd_remove(state, from_chat, arg)
            elif command == "/list":
                cmd_list(state, from_chat)
            else:
                send_message(from_chat, "دستور ناشناخته. /help را بزن.")
        except Exception as e:
            log("command {} failed: {}".format(command, e))
            try:
                send_message(from_chat, "❌ خطا: {}".format(e))
            except Exception:
                pass


# --------------------------------------------------------------------------
# Monitoring
# --------------------------------------------------------------------------

def check_account(state, acc, chat_id):
    tweets = fetch_tweets(acc["username"])
    if not tweets:
        log("no tweets for @{}".format(acc["username"]))
        return
    last_id = acc.get("last_id")
    # Tweets come newest first; keep only those newer than what we sent.
    new_tweets = []
    for t in tweets:
        if last_id and int(t.get("id") or 0) <= int(last_id):
            break
        if t.get("isRetweet"):
            continue  # skip pure retweets
        new_tweets.append(t)
    if last_id is None:
        # Freshly added account: remember the newest tweet, send nothing old.
        acc["last_id"] = tweets[0].get("id")
        log("initialized @{} at tweet {}".format(acc["username"], acc["last_id"]))
        return
    new_tweets = list(reversed(new_tweets))[:MAX_NEW_PER_ACCOUNT]  # oldest first
    for t in new_tweets:
        try:
            send_tweet(chat_id, t)
        except Exception as e:
            log("failed to send tweet {}: {}".format(t.get("id"), e))
        if t.get("id"):
            acc["last_id"] = t["id"]
    if new_tweets:
        log("sent {} new tweets from @{}".format(len(new_tweets), acc["username"]))


def main():
    if not BOT_TOKEN or not TWITTER_API_KEY:
        log("ERROR: TELEGRAM_BOT_TOKEN and TWITTER_API_KEY environment "
            "variables must be set (GitHub repo Secrets).")
        return  # exit cleanly so Actions does not mark every run as failed

    state = load_state()

    # 1) Answer pending commands (/add, /remove, ...).
    process_commands(state)

    # 2) Check every account for new posts.
    chat_id = state.get("chat_id")
    if chat_id:
        for acc in list(state["accounts"]):
            try:
                check_account(state, acc, chat_id)
            except Exception as e:
                log("account @{} check failed: {}".format(acc["username"], e))
                traceback.print_exc()
                try:
                    send_message(chat_id, "⚠️ خطا در بررسی پیج @{}: {}".format(
                        acc["username"], e))
                except Exception:
                    pass

    save_state(state)


if __name__ == "__main__":
    sys.exit(main())
