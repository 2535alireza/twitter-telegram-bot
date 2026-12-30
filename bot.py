#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram bot that watches Twitter/X pages and forwards their latest posts
(text, photos, videos) to Telegram. Runs every 10 minutes via GitHub Actions.

FREE: no Twitter API key and no payment needed. Tweets come from free public
mirror services (nitter RSS feeds). If you later add a TWITTER_API_KEY secret
(twitterapi.io), the bot uses it as the preferred source.

Accounts and settings live in state.json, which this script commits back to
the repository so state survives between runs.
"""

import base64
import email.utils
import hashlib
import html as html_mod
import json
import math
import os
import re
import sys
import tempfile
import time
import traceback
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime

from cryptography.fernet import Fernet

import requests

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TWITTER_API_KEY = os.environ.get("TWITTER_API_KEY", "")  # optional

STATE_FILE = "state.json"       # legacy, plain (only used to migrate old data)
STATE_FILE_ENC = "state.bin"    # encrypted state (key derived from the bot token)
MAX_NEW_PER_ACCOUNT = 10   # at most this many new posts forwarded per check
MAX_MEDIA_PER_TWEET = 4    # Telegram albums hold up to 10, keep it small
MAX_VIDEO_BYTES = 49 * 1024 * 1024  # Telegram bots cannot upload more than 50 MB

# Free public nitter mirrors (checked healthy, RSS enabled). If one stops
# working the bot automatically tries the next ones.
NITTER_INSTANCES = [
    "https://nitter.netbub.com",
    "https://shitter.privacy2026.st",
    "https://nitter.mizuki.st",
    "https://xcopy.uk",
]
_preferred_nitter = [None]  # remembered across sources during one run

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

session = requests.Session()
session.headers["User-Agent"] = UA


def log(*args):
    print(*args, flush=True)


# --------------------------------------------------------------------------
# State helpers
# --------------------------------------------------------------------------

def _fernet():
    """Encryption key derived from the bot token (never stored anywhere)."""
    digest = hashlib.sha256(("tgmon:" + BOT_TOKEN).encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


_state_marker = {"json": None}  # last serialized state; to skip no-op writes


def _set_state_marker(state):
    _state_marker["json"] = json.dumps(state, ensure_ascii=False, sort_keys=True)


def load_state():
    state = None
    if BOT_TOKEN:
        try:
            with open(STATE_FILE_ENC, "rb") as f:
                state = json.loads(_fernet().decrypt(f.read()).decode("utf-8"))
        except Exception:
            state = None
    if state is None:
        try:  # migrate an old plain state.json if it exists
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
    state.setdefault("chat_id", None)
    state.setdefault("update_offset", None)
    state.setdefault("nitter", None)
    state.setdefault("accounts", [])
    for acc in state["accounts"]:
        acc.setdefault("seen", [])
        acc.setdefault("events", [])
        if not acc.get("added_at"):
            # Legacy accounts (added before this feature): count membership
            # from now onward. New /add commands record the exact time.
            acc["added_at"] = int(time.time())
    if state.get("nitter"):
        _preferred_nitter[0] = state["nitter"]
    _set_state_marker(state)
    return state


def save_state(state):
    blob = json.dumps(state, ensure_ascii=False, sort_keys=True)
    if _state_marker["json"] == blob:
        return  # nothing changed; keep the old file so git sees no change
    _state_marker["json"] = blob
    if BOT_TOKEN:
        data = _fernet().encrypt(json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8"))
        with open(STATE_FILE_ENC, "wb") as f:
            f.write(data)
        try:
            os.unlink(STATE_FILE)
        except OSError:
            pass
    else:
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


def get_updates(offset, timeout=15):
    """Long-poll pending commands. Returns list of updates."""
    result = tg_call("getUpdates", data={
        "offset": offset,
        "timeout": timeout,
        "allowed_updates": ["message", "callback_query"],
    }, timeout=timeout + 10)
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

    # A video tweet whose URL could not be resolved at fetch time gets one
    # more resolution attempt right before sending.
    if not videos and not photos and tweet.get("_video_tweet"):
        tweet["mediaVideos"] = resolve_video(tweet["_video_tweet"])
        photos, videos = extract_media(tweet)

    # Videos: try the biggest quality first, then smaller ones; if none
    # fits (Telegram caps uploads at 50 MB), send the link instead.
    for v in videos:
        urls = v.get("urls") or []
        sent = False
        for url in urls:
            try:
                send_video(chat_id, caption, url)
                sent = True
                break
            except Exception as e:
                log("video send failed: {}".format(e))
        if sent:
            return
        if urls:
            send_message(chat_id, caption + "\n🎬 ارسال فایل ممکن نشد؛ لینک ویدیو: " + urls[0])
            return

    if photos:
        try:
            if len(photos) == 1:
                send_photo(chat_id, caption, photos[0])
            else:
                send_album(chat_id, caption, photos)
            return
        except Exception as e:
            log("photo send failed: {}".format(e))
            send_message(chat_id, caption)
            return
    if caption:
        send_message(chat_id, caption)


# --------------------------------------------------------------------------
# Twitter data sources (free)
# --------------------------------------------------------------------------

def fetch_tweets(username, rounds=1):
    """Try several free sources; return tweets normalized to one shape:
    {"id", "url", "text", "author":{"name","userName"}, "mediaPhotos", "mediaVideos"}.
    Tweets are newest first. With rounds > 1 the whole chain is retried."""
    attempts = []
    if TWITTER_API_KEY:
        attempts.append(("twitterapi.io", lambda: fetch_twitterapi(username)))
    instances = list(NITTER_INSTANCES)
    if _preferred_nitter[0] in instances:
        instances.remove(_preferred_nitter[0])
        instances.insert(0, _preferred_nitter[0])
    for base in instances:
        attempts.append(("nitter:" + base, lambda b=base: fetch_nitter(b, username)))
    attempts.append(("syndication", lambda: fetch_syndication(username)))

    last_error = "unknown"
    for round_no in range(rounds):
        if round_no:
            time.sleep(10)
        errors = []
        for name, fn in attempts:
            try:
                tweets = fn()
            except Exception as e:
                log("source {} failed: {}".format(name, e))
                errors.append(name)
                time.sleep(2)
                continue
            if tweets:
                if name.startswith("nitter:"):
                    _preferred_nitter[0] = name.split(":", 1)[1]
                log("got {} tweets from {}".format(len(tweets), name))
                return tweets
            errors.append(name)
        last_error = "no source had data: " + ", ".join(errors)
        log(last_error)
    raise RuntimeError(last_error)


# ---- source 1: twitterapi.io (optional, if a key is configured) ----------

def fetch_twitterapi(username):
    headers = {"X-API-Key": TWITTER_API_KEY}
    resp = session.get("https://api.twitterapi.io/twitter/user/last_tweets",
                       params={"userName": username}, headers=headers, timeout=60)
    resp.raise_for_status()
    body = resp.json()
    if body.get("status") != "success":
        raise RuntimeError(body.get("msg") or body)
    tweets = []
    for t in (body.get("data") or {}).get("tweets") or []:
        if t.get("isRetweet"):
            continue
        author = t.get("author") or {}
        photos = [m.get("url") for m in t.get("mediaPhotos") or [] if m.get("url")]
        videos = []
        for v in t.get("mediaVideos") or []:
            mp4s = [(x.get("bitrate") or 0, x.get("url"))
                    for x in (v.get("variants") or [])
                    if str(x.get("contentType") or "").lower() == "video/mp4" and x.get("url")]
            if mp4s:
                urls = [u for _, u in sorted(mp4s, key=lambda p: -p[0])]
                videos.append({"urls": urls})
        ts = 0
        try:
            ts = int(datetime.strptime(t.get("createdAt") or "",
                                       "%a %b %d %H:%M:%S %z %Y").timestamp())
        except Exception:
            ts = 0
        tweets.append({
            "id": t.get("id"),
            "url": t.get("url"),
            "text": t.get("text") or "",
            "ts": ts,
            "author": {"name": author.get("name") or username,
                       "userName": author.get("userName") or username},
            "mediaPhotos": photos,
            "mediaVideos": videos,
        })
    return tweets


# ---- source 2: nitter mirrors (free, no account) --------------------------

def nitter_media_url(u):
    """Turn a nitter-proxied media URL into the real twimg URL."""
    u = (u or "").strip()
    if u.startswith("//"):
        u = "https:" + u
    if re.match(r"^https://(pbs|video)\.twimg\.com/", u):
        return u
    m = re.match(r"^https?://[^/]+/(pic|video)/(.+)$", u)
    if not m:
        return None
    kind, rest = m.group(1), m.group(2)
    if kind == "video":
        first = rest.split("/", 1)[0]
        if first.isdigit() and "/" in rest:
            rest = rest.split("/", 1)[1]
    host = "pbs.twimg.com" if kind == "pic" else "video.twimg.com"
    return "https://{}/{}".format(host, urllib.parse.unquote(rest))


def _mp4_urls_from_variants(variants):
    """Return mp4 variant urls, highest bitrate first."""
    pairs = []
    for x in variants or []:
        url = x.get("url")
        kind = str(x.get("content_type") or x.get("container") or "").lower()
        if url and ("video/mp4" in kind or kind == "mp4"):
            pairs.append((x.get("bitrate") or 0, url))
    return [u for _, u in sorted(pairs, key=lambda p: -p[0])]


def resolve_video(tid):
    """Direct video URLs of one tweet, highest quality first.
    vxTwitter first (free, no key, reliable), then FxTwitter, then the
    syndication API as the last resort."""
    # 1) vxTwitter
    try:
        r = session.get("https://api.vxtwitter.com/status/" + tid,
                        headers={"Accept": "application/json"}, timeout=30)
        r.raise_for_status()
        d = r.json()
        videos = []
        for m in d.get("media_extended") or []:
            url = m.get("url")
            if url and m.get("type") in ("video", "gif"):
                videos.append({"urls": [url]})
        if videos:
            return videos
    except Exception as e:
        log("vxtwitter resolve failed for tweet {}: {}".format(tid, e))

    # 2) FxTwitter
    try:
        r = session.get("https://api.fxtwitter.com/status/" + tid,
                        headers={"Accept": "application/json"}, timeout=30)
        r.raise_for_status()
        d = r.json()
        videos = []
        for v in ((d.get("tweet") or {}).get("media") or {}).get("videos") or []:
            urls = []
            if v.get("url"):  # fxtwitter points this at the best mp4
                urls.append(v["url"])
            for u in _mp4_urls_from_variants(v.get("variants")):
                if u not in urls:
                    urls.append(u)
            if urls:
                videos.append({"urls": urls})
        if videos:
            return videos
    except Exception as e:
        log("fxtwitter resolve failed for tweet {}: {}".format(tid, e))

    # 3) syndication
    try:
        token = re.sub(r"(0+|\.)", "", str(int(tid) / 1e15 * math.pi))
        r = session.get("https://cdn.syndication.twimg.com/tweet-result",
                        params={"id": tid, "lang": "en", "token": token},
                        headers={"Accept": "application/json"}, timeout=30)
        r.raise_for_status()
        d = r.json()
    except Exception as e:
        log("video resolve failed for tweet {}: {}".format(tid, e))
        return []
    videos = []
    media = d.get("mediaDetails")
    if media is None:
        legacy = d.get("legacy") or {}
        media = (legacy.get("extended_entities") or {}).get("media") or []
    for m in media:
        if m.get("type") in ("video", "animated_gif"):
            urls = _mp4_urls_from_variants((m.get("video_info") or {}).get("variants"))
            if urls:
                videos.append({"urls": urls})
    return videos


def fetch_nitter(base, username):
    url = "{}/{}/rss".format(base, username)
    r = session.get(url, timeout=60)
    r.raise_for_status()
    if not r.text.lstrip().startswith(("<?xml", "<rss")):
        raise RuntimeError("not an RSS feed: " + r.text[:100])
    root = ET.fromstring(r.content)
    tweets = []
    for item in root.iter("item"):
        title = html_mod.unescape((item.findtext("title") or "").strip())
        guid = (item.findtext("guid") or item.findtext("link") or "").strip()
        m = re.search(r"(\d{10,})", guid)
        if not m or title.startswith("RT @"):
            continue
        tid = m.group(1)
        desc = item.findtext("description") or ""
        photos = []
        for src in re.findall(r'(?:src|href)="([^"]+)"', desc):
            real = nitter_media_url(src)
            if real and "/media/" in real:
                photos.append(real)
        videos = []
        video_tweet = None
        if re.search(r"\bVideo\b", desc):
            videos = resolve_video(tid)
            if not videos:
                video_tweet = tid  # retry resolution when the tweet is sent
        creator = item.findtext("{http://purl.org/dc/elements/1.1/}creator") or "@" + username
        ts = 0
        try:
            ts = int(email.utils.parsedate_to_datetime(
                item.findtext("pubDate")).timestamp())
        except Exception:
            ts = 0
        entry = {
            "id": tid,
            "url": "https://x.com/{}/status/{}".format(username, tid),
            "text": title,
            "ts": ts,
            "author": {"name": creator.lstrip("@") or username, "userName": username},
            "mediaPhotos": photos[:MAX_MEDIA_PER_TWEET],
            "mediaVideos": videos,
        }
        if video_tweet:
            entry["_video_tweet"] = video_tweet
        tweets.append(entry)
    return tweets


# ---- source 3: twitter's own free syndication endpoint ---------------------

def fetch_syndication(username):
    url = "https://syndication.twitter.com/srv/timeline-profile/screen-name/" + username
    r = session.get(url, headers={"Accept": "application/json"}, timeout=60)
    r.raise_for_status()
    data = r.json()
    entries = (data.get("timeline") or {}).get("entries") or []
    tweets = []
    for e in entries:
        item = ((e.get("content") or {}).get("itemContent")) or {}
        result = (item.get("tweet_results") or {}).get("result") or {}
        legacy = result.get("legacy") or {}
        tid = legacy.get("id_str") or result.get("id_str") or result.get("rest_id")
        full = legacy.get("full_text") or ""
        if not tid or full.startswith("RT @"):
            continue
        author = (((result.get("core") or {}).get("user_results") or {})
                  .get("result") or {}).get("legacy") or {}
        photos, videos = [], []
        media = (legacy.get("extended_entities") or legacy.get("entities") or {}).get("media") or []
        for m in media:
            if m.get("type") in ("video", "animated_gif"):
                variants = (m.get("video_info") or {}).get("variants") or []
                mp4s = [(v.get("bitrate") or 0, v.get("url")) for v in variants
                        if str(v.get("content_type") or "").lower() == "video/mp4" and v.get("url")]
                if mp4s:
                    urls = [u for _, u in sorted(mp4s, key=lambda p: -p[0])]
                    videos.append({"urls": urls})
            elif m.get("media_url_https"):
                photos.append(m["media_url_https"])
        ts = 0
        try:
            ts = int(datetime.strptime(legacy.get("created_at") or "",
                                       "%a %b %d %H:%M:%S %z %Y").timestamp())
        except Exception:
            ts = 0
        tweets.append({
            "id": tid,
            "url": "https://x.com/{}/status/{}".format(username, tid),
            "text": full,
            "ts": ts,
            "author": {"name": author.get("name") or username,
                       "userName": author.get("screen_name") or username},
            "mediaPhotos": photos,
            "mediaVideos": videos,
        })
    return tweets


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

def extract_media(tweet):
    return tweet.get("mediaPhotos") or [], tweet.get("mediaVideos") or []


def build_caption(tweet):
    author = tweet.get("author") or {}
    name = html_escape(author.get("name") or "")
    username = html_escape(author.get("userName") or "")
    text = html_escape((tweet.get("text") or "").strip())
    if len(text) > 900:
        text = text[:900] + "…"
    url = html_escape(tweet.get("url") or "")
    parts = []
    if name or username:
        parts.append("🐦 <b>{} (@{})</b>".format(name, username))
    if text:
        parts.append(text)
    if url:
        parts.append('🔗 <a href="{}">مشاهده در توییتر</a>'.format(url))
    return "\n\n".join(parts)


def html_escape(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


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
    "(متن، عکس و ویدیو) را همین‌جا می‌فرستم. هر پست فقط یک‌بار فرستاده می‌شود.\n\n"
    "دستورها:\n"
    "➕ /add نام_پیج — اضافه‌کردن پیج و فرستادن آخرین پست‌های مدیادارش\n"
    "➖ /remove نام_پیج — حذف یک پیج\n"
    "📤 /send نام_پیج — ارسال مجدد آخرین مدیاهای یک پیج\n"
    "📊 /stats — آمار فعالیت هر پیج (هفته/ماه/از ابتدا) با دکمهٔ حذف\n"
    "📋 /list — نمایش پیج‌های ثبت‌شده\n"
    "❓ /help — همین راهنما"
)

BOT_COMMANDS = [
    {"command": "start", "description": "منو و راهنما"},
    {"command": "add", "description": "افزودن پیج، مثل /add cnn"},
    {"command": "remove", "description": "حذف پیج، مثل /remove cnn"},
    {"command": "send", "description": "ارسال مجدد مدیاها، مثل /send cnn"},
    {"command": "stats", "description": "گزارش کامل فعالیت هر پیج"},
    {"command": "list", "description": "لیست پیج‌های ثبت‌شده"},
    {"command": "help", "description": "راهنما"},
]

# Persistent keyboard shown under the chat input, so the shortcuts are
# always one tap away on every Telegram client.
KEYBOARD = {
    "keyboard": [
        [{"text": "/add"}, {"text": "/remove"}],
        [{"text": "/send"}, {"text": "/stats"}],
        [{"text": "/list"}, {"text": "/help"}],
    ],
    "resize_keyboard": True,
    "is_persistent": True,
}

# Panel menu with quick-action buttons (sent by /start).
MENU_KB = {"inline_keyboard": [
    [{"text": "➕ افزودن پیج", "callback_data": "menu:add"},
     {"text": "📊 گزارش پیج‌ها", "callback_data": "menu:stats"}],
    [{"text": "📤 ارسال مجدد مدیا", "callback_data": "menu:send"},
     {"text": "📋 لیست پیج‌ها", "callback_data": "menu:list"}],
    [{"text": "➖ حذف پیج", "callback_data": "menu:remove"},
     {"text": "❓ راهنما", "callback_data": "menu:help"}],
]}


def cmd_start(state, chat_id):
    state["chat_id"] = chat_id
    tg_call("sendMessage", data={
        "chat_id": chat_id,
        "text": HELP_TEXT,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
        "reply_markup": json.dumps(KEYBOARD),
    })
    send_message(chat_id, "👇 منوی ربات — دکمهٔ کاری‌ات را بزن:",
                 reply_markup=json.dumps(MENU_KB))


def cmd_add(state, chat_id, arg):
    username = extract_username(arg)
    if not username:
        send_message(chat_id, "❌ نام پیج را درست بنویس. مثال:\n/add cnn")
        return
    if find_account(state, username):
        send_message(chat_id, "⚠️ پیج @{} قبلا اضافه شده است.".format(username))
        return
    send_message(chat_id, "⏳ در حال بررسی پیج @{}...".format(username))
    try:
        tweets = fetch_tweets(username, rounds=2)
    except Exception:
        send_message(
            chat_id,
            "⚠️ الان هیچ منبعی برای @{} جواب نداد. سرویس‌های رایگان گاهی شلوغ یا محدود می‌شوند.\n"
            "چند دقیقه دیگر دوباره بفرست: /add {}\n"
            "اگر باز هم نشد، احتمالاً این پیج از دید بازدیدکنندهٔ مهمان مخفی است "
            "(بعضی پیج‌های حساس/سنی را توییتر فقط به کاربر واردشده نشان می‌دهد) "
            "و با روش رایگان قابل دریافت نیست.".format(username, username))
        return
    if not tweets:
        send_message(chat_id, "❌ پیج @{} پیدا نشد یا توییتی ندارد.".format(username))
        return
    newest = tweets[0]
    acc = {
        "username": (newest.get("author") or {}).get("userName") or username,
        "label": (newest.get("author") or {}).get("name") or username,
        "last_id": newest.get("id"),
        "fails": 0,
        "seen": [],
        "events": [],
        "added_at": int(time.time()),
    }
    state["accounts"].append(acc)
    send_message(
        chat_id,
        "✅ پیج <b>@{}</b> اضافه شد. از این به بعد هر ۱۰ دقیقه چک می‌کنم و پست‌های جدیدش را می‌فرستم.\n"
        "حالا آخرین پست‌های مدیادارش را برایت می‌فرستم...".format(acc["username"]))
    # Backfill: send the latest posts that contain media (up to 10, oldest first).
    media_posts = [t for t in tweets if t.get("mediaPhotos") or t.get("mediaVideos")]
    backfill = list(reversed(media_posts))[:MAX_NEW_PER_ACCOUNT]
    for t in backfill:
        try:
            send_tweet(chat_id, t)
        except Exception as e:
            log("backfill send failed: {}".format(e))
    _remember_seen(acc, tweets)
    record_events(acc, tweets)
    if backfill:
        send_message(chat_id, "📤 {} پست اخیر از @{} فرستاده شد. از این به بعد فقط پست‌های تازه می‌آیند.".format(
            len(backfill), acc["username"]))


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


def cmd_send(state, chat_id, arg):
    """Re-send the latest media posts of a page on request."""
    username = extract_username(arg)
    if not username:
        send_message(chat_id, "❌ مثال: /send cnn")
        return
    acc = find_account(state, username)
    if not acc:
        send_message(chat_id, "⚠️ پیج @{} هنوز اضافه نشده. اول: /add {}".format(username, username))
        return
    send_message(chat_id, "⏳ در حال ارسال مجدد آخرین مدیاهای @{}...".format(username))
    tweets = fetch_tweets(username, rounds=2)
    media_posts = [t for t in tweets if t.get("mediaPhotos") or t.get("mediaVideos")]
    send_list = list(reversed(media_posts))[:MAX_NEW_PER_ACCOUNT]  # oldest first
    if not send_list:
        send_message(chat_id, "📭 در ۲۰ پست اخیر @{} مدیایی پیدا نشد.".format(username))
    for t in send_list:
        try:
            send_tweet(chat_id, t)
        except Exception as e:
            log("re-send failed: {}".format(e))
    _remember_seen(acc, tweets)
    record_events(acc, tweets)
    if send_list:
        send_message(chat_id, "✅ {} پست از @{} ارسال شد.".format(len(send_list), username))


def cmd_stats(state, chat_id):
    """Activity report per page: posts/photos/videos in the last week,
    last month and since the page was added; with a delete button each."""
    if not state["accounts"]:
        send_message(chat_id, "هنوز پیجی اضافه نشده.")
        return
    now = int(time.time())
    lines = ["📊 آمار فعالیت پیج‌ها:\n"]
    buttons = []
    for acc in state["accounts"]:
        ev = acc.get("events") or []
        w, phw, vw = _agg_events(ev, now - 7 * 86400)
        mo, phm, vm = _agg_events(ev, now - 30 * 86400)
        a, pha, va = _agg_events(ev, 0)
        added = acc.get("added_at") or 0
        if added:
            days = max(1, round((now - added) / 86400))
            lines.append("🐦 <b>@{}</b> — {} روز پیش اضافه شد".format(
                html_escape(acc["username"]), days))
        else:
            lines.append("🐦 <b>@{}</b>".format(html_escape(acc["username"])))
        lines.append("   هفته اخیر: {} پست ({} عکس، {} ویدیو)".format(w, phw, vw))
        lines.append("   ماه اخیر: {} پست ({} عکس، {} ویدیو)".format(mo, phm, vm))
        lines.append("   از ابتدا: {} پست ({} عکس، {} ویدیو)".format(a, pha, va))
        if w == 0:
            lines.append("   ⚠️ این هفته هیچ پستی نداشته — کاندیدای حذف.")
        lines.append("")
        buttons.append([{"text": "🗑 حذف @{}".format(acc["username"]),
                         "callback_data": "del:" + acc["username"]}])
    lines.append("📌 آمار از لحظهٔ اضافه‌شدن با نسخهٔ جدید ربات شمرده می‌شود؛ "
                 "برای پیج‌های قدیمی، پس از اولین چک، ۲۰ پست اخیرشان هم لحاظ می‌شود.")
    send_message(chat_id, "\n".join(lines),
                 reply_markup=json.dumps({"inline_keyboard": buttons}))


def _handle_callback(state, cq, chat_id):
    try:
        tg_call("answerCallbackQuery", data={"callback_query_id": cq.get("id")})
    except Exception:
        pass
    data = cq.get("data") or ""
    if data.startswith("menu:"):
        what = data[5:]
        if what == "add":
            send_message(chat_id, "نام پیج را بفرست. مثال:\n/add cnn")
        elif what == "send":
            send_message(chat_id, "نام پیج را بفرست. مثال:\n/send cnn")
        elif what == "remove":
            send_message(chat_id, "نام پیج را بفرست. مثال:\n/remove cnn")
        elif what == "stats":
            cmd_stats(state, chat_id)
        elif what == "list":
            cmd_list(state, chat_id)
        elif what == "help":
            send_message(chat_id, HELP_TEXT, reply_markup=json.dumps(KEYBOARD))
        return
    if not data.startswith("del:"):
        return
    from_chat = ((cq.get("message") or {}).get("chat") or {}).get("id") or chat_id
    if chat_id and from_chat != chat_id:
        return  # only the owner's chat
    username = data[4:]
    for i, acc in enumerate(state["accounts"]):
        if acc["username"].lower() == username.lower():
            state["accounts"].pop(i)
            send_message(chat_id, "✅ پیج @{} حذف شد.".format(acc["username"]))
            return
    send_message(chat_id, "⚠️ پیج @{} در لیست نیست.".format(username))


def handle_update(state, upd, chat_id):
    state["update_offset"] = upd["update_id"] + 1
    cq = upd.get("callback_query")
    if cq:
        _handle_callback(state, cq, chat_id)
        return
    msg = upd.get("message") or {}
    text = (msg.get("text") or "").strip()
    from_chat = (msg.get("chat") or {}).get("id")
    if not text.startswith("/"):
        return
    # Only answer the chat that started the bot.
    if chat_id and from_chat != chat_id:
        return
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
        elif command == "/send":
            cmd_send(state, from_chat, arg)
        elif command in ("/stats", "/report"):
            cmd_stats(state, from_chat)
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


def _poll_once(state, timeout=15):
    """One getUpdates round. Returns True if any update was processed."""
    try:
        updates = get_updates(state.get("update_offset") or 0, timeout=timeout)
    except Exception as e:
        if "409" in str(e):  # another poller is active; back off
            log("another poller is active, waiting a bit")
            time.sleep(15)
            return False
        raise
    chat_id = state.get("chat_id")
    for upd in updates:
        handle_update(state, upd, chat_id)
    return bool(updates)


def process_commands(state, rounds=3):
    for _ in range(rounds):
        _poll_once(state, timeout=15)


LISTEN_MINUTES = 28   # listener keeps running this long per job, then the
CHECK_INTERVAL = 600  # job commits state and starts the next listener job


def listen(state):
    """Stay online answering commands instantly and checking pages every
    ~10 minutes, for up to LISTEN_MINUTES. GitHub Actions then commits the
    state and starts the next listener, so the loop never ends."""
    deadline = time.time() + LISTEN_MINUTES * 60
    next_check = time.time()
    while time.time() < deadline:
        try:
            updates = get_updates(state.get("update_offset") or 0, timeout=50)
        except Exception as e:
            if "409" in str(e):
                log("another poller is active, waiting a bit")
                time.sleep(15)
                continue
            raise
        chat_id = state.get("chat_id")
        for upd in updates:
            handle_update(state, upd, chat_id)
        if time.time() >= next_check:
            _check_all(state)
            next_check = time.time() + CHECK_INTERVAL
        if _preferred_nitter[0]:
            state["nitter"] = _preferred_nitter[0]
        save_state(state)
    log("listener cycle finished")


def _check_all(state):
    chat_id = state.get("chat_id")
    if not chat_id:
        return
    for acc in list(state["accounts"]):
        try:
            check_account(state, acc, chat_id)
        except Exception as e:
            acc["fails"] = (acc.get("fails") or 0) + 1
            log("account @{} check failed ({} in a row): {}".format(
                acc["username"], acc["fails"], e))
            traceback.print_exc()
            # Warn only if failures keep happening for a long time
            # (sources are free mirrors, a single miss is normal).
            if acc["fails"] in (12, 72, 144):
                try:
                    send_message(chat_id, "⚠️ پیج @{} مدتی است که در دسترس نیست؛ "
                                          "دوباره تلاش می‌کنم.".format(acc["username"]))
                except Exception:
                    pass
        time.sleep(2)


# --------------------------------------------------------------------------
# Monitoring
# --------------------------------------------------------------------------

def _remember_seen(acc, tweets):
    """Add every id currently in the feed to the account's seen-list."""
    seen = set(acc.get("seen") or [])
    seen.update(t.get("id") for t in tweets if t.get("id"))
    acc["seen"] = list(seen)[-200:]


def record_events(acc, tweets):
    """Remember every post the page published (id, time, media counts)
    so /stats can report activity per period."""
    events = acc.get("events") or []
    have = {e.get("id") for e in events}
    for t in tweets:
        tid = t.get("id")
        if not tid or tid in have:
            continue
        photos, videos = extract_media(t)
        events.append({
            "id": tid,
            "ts": t.get("ts") or int(time.time()),
            "ph": len(photos or []),
            "v": len(videos or []),
        })
    acc["events"] = events[-500:]


def _agg_events(events, since):
    posts = sum(1 for e in events if e.get("ts", 0) >= since)
    ph = sum(e.get("ph", 0) for e in events if e.get("ts", 0) >= since)
    v = sum(e.get("v", 0) for e in events if e.get("ts", 0) >= since)
    return posts, ph, v


def check_account(state, acc, chat_id):
    tweets = fetch_tweets(acc["username"])
    if not tweets:
        log("no tweets for @{}".format(acc["username"]))
        return
    acc["fails"] = 0
    seen = set(acc.get("seen") or [])
    last_id = acc.get("last_id")
    if not seen and last_id:
        # Account existed before the seen-list upgrade: treat everything in
        # the feed up to last_id as already sent, so nothing repeats.
        for t in tweets:
            tid = t.get("id")
            if tid and int(tid) <= int(last_id):
                seen.add(tid)
    # Tweets come newest first; keep the ones we have not sent yet.
    fresh = [t for t in tweets if t.get("id") and t.get("id") not in seen]
    fresh = list(reversed(fresh))[:MAX_NEW_PER_ACCOUNT]  # oldest first
    for t in fresh:
        try:
            send_tweet(chat_id, t)
        except Exception as e:
            log("failed to send tweet {}: {}".format(t.get("id"), e))
    # Whatever is in the feed right now counts as seen, so the next run
    # never repeats it (this is what stops the duplicate videos).
    _remember_seen(acc, tweets)
    record_events(acc, tweets)
    acc["last_id"] = tweets[0].get("id") or acc.get("last_id")
    if fresh:
        log("sent {} new tweets from @{}".format(len(fresh), acc["username"]))


def main():
    if not BOT_TOKEN:
        log("ERROR: TELEGRAM_BOT_TOKEN is not set. Add it in GitHub: "
            "Settings > Secrets and variables > Actions.")
        return  # exit cleanly so Actions does not mark every run as failed

    try:
        me = tg_call("getMe")
        log("Bot connected: @{}".format(me.get("username")))
    except Exception as e:
        log("ERROR: bot token seems invalid: {}".format(e))
        return

    # Keep the Telegram command menu (the ☰ button in the chat) up to date.
    # Delete first, then register again in both scopes, so every client
    # picks up the fresh list.
    try:
        tg_call("deleteMyCommands")
        tg_call("setMyCommands", data={"commands": BOT_COMMANDS})
        tg_call("setMyCommands", data={"commands": BOT_COMMANDS,
                "scope": {"type": "bot_command_scope_all_private_chats"}})
        tg_call("setChatMenuButton",
                data={"menu_button": {"type": "commands"}})
        log("commands registered: {}".format(tg_call("getMyCommands")))
    except Exception as e:
        log("setMyCommands failed: {}".format(e))

    state = load_state()

    # Show the panel menu once automatically, so the shortcuts are visible
    # without the user having to know /start.
    if state.get("chat_id") and not state.get("panel_sent"):
        try:
            send_message(state["chat_id"], "👇 منوی ربات — دکمهٔ کاری‌ات را بزن:",
                         reply_markup=json.dumps(MENU_KB))
            state["panel_sent"] = True
        except Exception as e:
            log("panel send failed: {}".format(e))

    if "--listen" in sys.argv:
        # Stay online: instant command replies + checks every ~10 minutes.
        listen(state)
    else:
        # One-shot mode: answer pending commands, check once, exit.
        process_commands(state)
        _check_all(state)

    save_state(state)


if __name__ == "__main__":
    sys.exit(main())
