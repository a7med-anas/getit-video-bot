#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram video downloader bot.

Flow: link in -> card with title, caption and quality buttons -> he taps one ->
the bot downloads that quality (with live progress) and sends the file.

Engine: yt-dlp + ffmpeg.

Env vars:
  BOT_TOKEN        Telegram bot token (BotFather). Required.
  PORT             HTTP port for the health endpoint (Render sets it).
  WORK_DIR         Scratch dir (default /tmp/vidbot).
  COOKIES_B64      Optional base64 of a cookies.txt (helps YouTube / TikTok / IG).
  DL_TIMEOUT       Max seconds for one download (default 420).
  INFO_TIMEOUT     Max seconds to fetch metadata (default 45).
  MAX_UPLOAD_MB    Upload ceiling in MB (default 49; Telegram bot limit is 50).
  KEEP_ALIVE       "1" to self-ping RENDER_EXTERNAL_URL so Render never sleeps.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vidbot")

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not TOKEN:
    _tf = os.environ.get("BOT_TOKEN_FILE", "")
    if _tf and os.path.exists(_tf):
        with open(_tf) as _fh:
            TOKEN = _fh.read().strip()
API = "https://api.telegram.org/bot%s" % TOKEN

WORK = os.environ.get("WORK_DIR", "/tmp/vidbot")
os.makedirs(WORK, exist_ok=True)
COOKIES = os.path.join(WORK, "cookies.txt")
if os.environ.get("COOKIES_B64") and not os.path.exists(COOKIES):
    try:
        with open(COOKIES, "wb") as f:
            f.write(base64.b64decode(os.environ["COOKIES_B64"]))
        log.info("cookies loaded from COOKIES_B64")
    except Exception:
        log.exception("bad COOKIES_B64")

MAX_UP = int(os.environ.get("MAX_UPLOAD_MB", "49")) * 1024 * 1024
ALLOWED_IDS = {int(x) for x in re.findall(r"\d+", os.environ.get("ALLOWED_IDS", ""))}
DL_TIMEOUT = int(os.environ.get("DL_TIMEOUT", "420"))
INFO_TIMEOUT = int(os.environ.get("INFO_TIMEOUT", "45"))
PORT = int(os.environ.get("PORT", "8080"))
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL", "").strip()
KEEP_ALIVE = os.environ.get("KEEP_ALIVE", "1") == "1"

try:                                   # yt-dlp as a module if installed, else the binary
    import yt_dlp  # noqa: F401
    YT = [sys.executable, "-m", "yt_dlp"]
except Exception:
    YT = [shutil.which("yt-dlp") or "yt-dlp"]

URL_RE = re.compile(r"https?://[^\s<>\"']+")

MSGS = {
    "start": (
        "أهلاً 👋\n"
        "ابعتلي لينك أي فيديو وأنا أوريك اسمه والنص اللي معاه والجودات ومساحة كل واحدة، "
        "تختار الجودة وأنزّلها وأبعتهالك.\n"
        "يوتيوب والشورتس، تيك توك، إنستجرام، فيسبوك، إكس، جوجل درايف، بلوجر، وأي موقع تاني.\n"
        "لينك واحد في كل رسالة."
    ),
    "help": (
        "ابعت اللينك وأنا أتولى الباقي.\n"
        "• هتشوف الاسم والنص والجودات ومساحة كل واحدة، وتختار.\n"
        "• الحد الأقصى لتليجرام 50 ميجا، فبعرض الجودات اللي تدخل في الحد.\n"
        "• لينك مش شغال أو مقفول؟ هقولك السبب بصراحة.\n"
        "/cookies لو يوتيوب أو تيك توك رفضوا الطلب من السيرفر."
    ),
    "denied": "البوت ده خاص ومش متاح للاستخدام العام.",
    "no_link": "مفيش لينك في الرسالة. ابعت اللينك لوحده وأنا أجهّزلك التفاصيل.",
    "many_links": "لينك واحد بس في المرة عشان ألحق أجهّز التفاصيل بسرعة.",
    "fetching": "🔎 بجيب تفاصيل الفيديو...",
    "downloading": "⬇️ بنزّل %s",
    "sending": "📤 بجهّز الإرسال...",
    "too_big": "الفيديو أكبر من حد تليجرام (50 ميجا) حتى بأقل جودة، فمش هينفع أبعته هنا.",
    "no_video": "البوست ده مفيهوش فيديو. ابعت لينك بوست فيه فيديو وأنا أنزّله.",
    "unsupported": "اللينك ده مش مدعوم. جرّب لينك الفيديو نفسه من الموقع (مش الصفحة الرئيسية ولا صفحة الحساب).",
    "private": "الفيديو ده خاص/مقفول، مش متاح للتحميل من غير تسجيل دخول.",
    "login": "الموقع طالب تسجيل دخول عشان ينزّل الفيديو ده. ابعتلي ملف cookies.txt وأنا أستخدمه.",
    "age": "الفيديو عليه قيود سن (age-restricted)، مش هينفع ينزل من غير تسجيل دخول.",
    "geo": "الفيديو محجوب جغرافياً في بلد السيرفر، فمش هينفع أنزّله من هنا.",
    "gone": "الفيديو مش موجود أو اتحذف أو اللينك غلط.",
    "slow": "التحميل واخد وقت طويل فوقفناه. جرّب تاني أو جرّب جودة أقل.",
    "captcha": "تيك توك رفض الطلب من سيرفر الاستضافة وطلب تحقق بشري. محتاج كوكيز من متصفحك عشان يعدّي.",
    "youtube_bot": ("يوتيوب بيرفض السيرفر المجاني (Sign in to confirm you're not a bot).\n"
                    "الحل مرة واحدة بس: ابعتلي ملف cookies.txt هنا كـ document وأنا أشغّله على طول، "
                    "وبعدها كل لينكات يوتيوب هتشتغل."),
    "google_photos": (
        "لينكات جوجل فوتوز المشتركة مش مدعومة: الصفحة بتتبني بجافاسكريبت ومحتاجة تسجيل دخول، "
        "وواجهة جوجل الرسمية بتشتغل على مكتبتك أنت بس مش على لينك مشترك."
    ),
    "failed": "معلش، حصلت مشكلة. جرّب تاني بعد شوية أو جرّب لينك تاني.",
    "expired": "الاختيار ده انتهى وقته، ابعت اللينك تاني وأنا أجهّزلك الجودات من جديد.",
    "cookies_howto": (
        "لو موقع رافض التحميل من السيرفر:\n"
        "١) من متصفح على الكمبيوتر نزّل إضافة Get cookies.txt LOCALLY.\n"
        "٢) افتح الموقع وأنت مسجّل دخول واعمل Export لملف cookies.txt.\n"
        "٣) ابعت الملف هنا كـ document وأنا هستخدمه على طول.\n"
        "الملف بيفضل شغال لحد ما السيرفر يعيد التشغيل."
    ),
    "cookies_saved": "تمام، حفظت الكوكيز ✅ هستخدمها من دلوقتي.",
    "cookies_none": "مفيش كوكيز محفوظة دلوقتي.",
}


# --------------------------------------------------------------------------- #
# Telegram helpers
# --------------------------------------------------------------------------- #
def tg(method: str, timeout: int = 60, **params):
    for attempt in range(3):
        try:
            r = requests.post("%s/%s" % (API, method), data=params, timeout=timeout)
            j = r.json()
            if j.get("ok"):
                return j.get("result")
            log.warning("tg %s -> %s", method, j.get("description"))
            return j
        except Exception as exc:
            log.warning("tg %s error: %s", method, exc)
            time.sleep(1 + attempt)
    return {}


def tg_poll(offset: int):
    try:
        r = requests.post(
            "%s/getUpdates" % API,
            data={"offset": offset, "timeout": 30,
                  "allowed_updates": json.dumps(["message", "edited_message", "callback_query"])},
            timeout=70,
        )
        j = r.json()
        if not j.get("ok"):
            log.warning("poll not ok: %s", j.get("description"))
            return []
        return j.get("result") or []
    except Exception as exc:
        log.warning("poll error: %s", exc)
        return None


def tg_upload(method: str, field: str, path: str, data: dict, timeout: int = 900):
    try:
        with open(path, "rb") as fh:
            r = requests.post(
                "%s/%s" % (API, method),
                data=data,
                files={field: (os.path.basename(path), fh, "application/octet-stream")},
                timeout=timeout,
            )
        return r.json()
    except Exception as exc:
        log.warning("upload %s failed: %s", method, exc)
        return {"ok": False, "description": str(exc)}


def say(chat_id, text, markup=None):
    params = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": "true"}
    if markup:
        params["reply_markup"] = json.dumps(markup)
    return tg("sendMessage", **params)


def edit(chat_id, message_id, text, markup=None):
    params = {"chat_id": chat_id, "message_id": message_id, "text": text[:4000],
              "disable_web_page_preview": "true"}
    if markup is not None:
        params["reply_markup"] = json.dumps(markup)
    return tg("editMessageText", **params)


# --------------------------------------------------------------------------- #
# yt-dlp
# --------------------------------------------------------------------------- #
class DlError(Exception):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(detail or kind)
        self.kind = kind
        self.detail = detail


def classify(err: str) -> str:
    e = (err or "").lower()
    if "sign in to confirm" in e:
        return "youtube_bot"
    if "captcha" in e or "unexpected response from webpage" in e:
        return "captcha"
    if "private" in e:
        return "private"
    if "age" in e and ("restrict" in e or "confirm your age" in e or "inappropriate" in e):
        return "age"
    if "not available in your country" in e or "blocked it in your country" in e:
        return "geo"
    if ("no video could be found" in e or "no video formats found" in e
            or "there is no video" in e or "no media found" in e
            or "this post has no video" in e):
        return "no_video"
    if "unsupported url" in e or "no suitable extractor" in e:
        return "unsupported"
    if ("404" in e or "not found" in e or "unavailable" in e or "has been removed" in e
            or "does not exist" in e):
        return "gone"
    if "timed out" in e or "timeout" in e or "connection reset" in e:
        return "slow"
    if "login" in e or "log in" in e or "cookies" in e or "authentication" in e:
        return "login"
    return "failed"


def _base_cmd() -> list:
    cmd = YT + ["--no-playlist", "--no-warnings", "--no-part", "--newline",
                "--socket-timeout", "20", "--retries", "3", "--fragment-retries", "3"]
    if os.path.exists(COOKIES):
        cmd[3:3] = ["--cookies", COOKIES]
    return cmd


def fetch_info(url: str) -> dict:
    if is_google_photos(url):
        raise DlError("google_photos")
    cmd = _base_cmd() + ["-J", "--playlist-items", "1", url]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=INFO_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise DlError("slow")
    if p.returncode != 0 or not p.stdout.strip():
        raise DlError(classify(p.stderr), p.stderr[-1200:])
    try:
        info = json.loads(p.stdout)
    except Exception:
        raise DlError("failed", p.stdout[:400])
    if info.get("_type") == "playlist" and info.get("entries"):
        info = info["entries"][0] or {}
    if not info.get("formats") and not info.get("url"):
        raise DlError(classify(str(info)) if not info.get("title") else "failed", str(info)[:400])
    return info


def _size(f: dict, duration: float = 0) -> int:
    """Bytes: real size if yt-dlp knows it, else estimated from bitrate."""
    for key in ("filesize", "filesize_approx"):
        v = f.get(key)
        if v:
            return int(v)
    tbr = f.get("tbr") or f.get("vbr") or f.get("abr") or 0
    dur = duration or f.get("duration") or 0
    if tbr and dur:
        return int(tbr * 1000 / 8 * dur)
    return 0


UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"}


def head_size(url: str) -> int:
    """Real Content-Length for a direct media URL (Instagram/Facebook give none)."""
    if not url:
        return 0
    try:
        r = requests.head(url, timeout=6, allow_redirects=True, headers=UA)
        cl = r.headers.get("Content-Length")
        if cl and cl.isdigit():
            return int(cl)
        r = requests.get(url, timeout=6, headers=dict(UA, Range="bytes=0-0"), stream=True)
        cr = r.headers.get("Content-Range") or ""
        cl = r.headers.get("Content-Length") or ""
        r.close()
        m = re.search(r"/(\d+)$", cr)
        if m:
            return int(m.group(1))
        if cl.isdigit():
            return int(cl)
    except Exception:
        pass
    return 0


def fill_sizes(fmts, duration: float = 0):
    todo = [f for f in fmts if _size(f, duration) == 0 and f.get("url")]
    if not todo:
        return
    with ThreadPoolExecutor(max_workers=6) as ex:
        for f, n in zip(todo, ex.map(lambda f: head_size(f["url"]), todo)):
            if n:
                f["filesize_approx"] = n


def build_options(info: dict):
    """Return (options, meta): a few qualities, each with a size and a selector."""
    formats = info.get("formats") or []
    duration = float(info.get("duration") or 0)
    videos = [f for f in formats if (f.get("vcodec") or "none") != "none"]
    audios = [f for f in formats if (f.get("acodec") or "none") != "none"
              and (f.get("vcodec") or "none") == "none"]
    best_audio = max(audios, key=lambda a: _size(a, duration)) if audios else None
    best_audio_size = _size(best_audio, duration) if best_audio else 0

    groups = {}
    for v in videos:
        groups.setdefault(int(v.get("height") or 0), []).append(v)
    heights = [h for h in sorted(groups.keys(), reverse=True) if h > 0]

    # measure only what we might show
    probe = []
    for h in heights[:4]:
        probe.extend(groups[h][:4])
    if best_audio is not None:
        probe.append(best_audio)
    fill_sizes(probe, duration)
    if best_audio is not None:
        best_audio_size = _size(best_audio, duration) or best_audio_size

    def est_of(v):
        own = _size(v, duration)
        if (v.get("acodec") or "none") != "none":
            return own
        if not own:
            return 0
        return own + best_audio_size

    # which heights to offer: best, then the usual steps, then whatever else exists
    wanted = []
    if heights:
        wanted.append(heights[0])
    for h in (1080, 720, 480, 360):
        if h in heights and h not in wanted:
            wanted.append(h)
    for h in heights:
        if len(wanted) >= 4:
            break
        if h not in wanted:
            wanted.append(h)
    wanted = wanted[:4]

    options = []
    for h in wanted:
        cands = [(est_of(v), v) for v in groups[h]]
        known_fit = [(e, v) for e, v in cands if e and e <= MAX_UP]
        pool = known_fit or [(e, v) for e, v in cands if not e]     # unknown size = last resort
        if not pool:
            continue
        pool.sort(key=lambda ev: ((ev[1].get("vcodec") or "").startswith("avc1"),
                                  (ev[1].get("ext") == "mp4"), ev[0]), reverse=True)
        est, fmt = pool[0]
        fid = fmt.get("format_id")
        selector = fid if (fmt.get("acodec") or "none") != "none" else "%s+ba[ext=m4a]/%s+ba/%s" % (fid, fid, fid)
        label = "%dp" % h
        if not options:
            label = "أفضل جودة · %dp" % h
        options.append({"kind": "video", "height": h, "selector": selector,
                        "est": est, "label": label})
        if len(options) >= 4:
            break

    if not options:
        est = max([est_of(v) for v in videos] or [0])
        options.append({"kind": "video", "height": 0, "selector": "bv*+ba/b",
                        "est": est, "label": "أفضل جودة"})

    if audios or duration:
        options.append({"kind": "audio", "height": 0, "selector": "ba/b",
                        "est": int(128000 / 8 * duration) if duration else 0,
                        "label": "صوت فقط · mp3"})
    meta = {"duration": duration, "best_height": heights[0] if heights else 0}
    return options, meta


def fmt_size(n: int) -> str:
    if not n:
        return ""
    if n >= 1024 * 1024:
        return "%.0f ميجا" % (n / 1048576)
    return "%.0f كيلو" % (n / 1024)


def fmt_time(sec: float) -> str:
    sec = int(sec or 0)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


def is_google_photos(url: str) -> bool:
    host = (re.sub(r"^https?://", "", url).split("/")[0] or "").lower()
    return host in ("photos.app.goo.gl", "photos.google.com") or host.endswith(".photos.google.com")


def pick_file(outdir: str):
    files = [os.path.join(outdir, f) for f in os.listdir(outdir)]
    files = [f for f in files if not f.endswith((".part", ".ytdl", ".temp"))]
    if not files:
        return None
    files.sort(key=lambda f: os.path.getsize(f), reverse=True)
    return files[0]


def probe(path: str) -> dict:
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", path],
            capture_output=True, text=True, timeout=60,
        )
        info = json.loads(p.stdout or "{}")
    except Exception:
        return {}
    out = {"duration": 0.0, "width": 0, "height": 0, "vcodec": "", "acodec": "", "size": 0}
    fmt = info.get("format") or {}
    try:
        out["duration"] = float(fmt.get("duration") or 0)
    except Exception:
        pass
    for st in info.get("streams") or []:
        if st.get("codec_type") == "video" and not out["vcodec"]:
            out["vcodec"] = st.get("codec_name") or ""
            out["width"] = int(st.get("width") or 0)
            out["height"] = int(st.get("height") or 0)
        elif st.get("codec_type") == "audio" and not out["acodec"]:
            out["acodec"] = st.get("codec_name") or ""
    try:
        out["size"] = os.path.getsize(path)
    except OSError:
        pass
    return out


PROGRESS_RE = re.compile(r"\[download\]\s+([\d.]+)%")


def run_download(url: str, option: dict, outdir: str, on_progress=None) -> str:
    cmd = _base_cmd() + ["-o", os.path.join(outdir, "media.%(ext)s")]
    if option["kind"] == "audio":
        cmd += ["-f", "ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "128K"]
    else:
        cmd += ["-f", option["selector"], "--merge-output-format", "mp4"]
    cmd.append(url)

    started = time.time()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    tail = []
    try:
        for line in proc.stdout:                      # type: ignore[union-attr]
            tail.append(line)
            if len(tail) > 40:
                tail.pop(0)
            m = PROGRESS_RE.search(line)
            if m and on_progress:
                on_progress(float(m.group(1)))
            if time.time() - started > DL_TIMEOUT:
                proc.kill()
                raise DlError("slow")
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    out = "".join(tail)
    if proc.returncode != 0:
        raise DlError(classify(out), out[-1200:])
    path = pick_file(outdir)
    if not path:
        raise DlError("failed", out[-800:])
    return path


def download_direct(url: str, outdir: str, ext: str = ".mp4", on_progress=None) -> str:
    """Fetch a direct media URL (used by the TikTok fallback API)."""
    dst = os.path.join(outdir, "media" + ext)
    started = time.time()
    with requests.get(url, stream=True, timeout=60, headers=UA) as r:
        r.raise_for_status()
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        with open(dst, "wb") as fh:
            for chunk in r.iter_content(chunk_size=262144):
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                if total and on_progress:
                    on_progress(100.0 * done / total)
                if time.time() - started > DL_TIMEOUT:
                    raise DlError("slow")
    if not os.path.exists(dst) or os.path.getsize(dst) == 0:
        raise DlError("failed")
    return dst


def tiktok_fallback(url: str):
    """TikTok blocks datacenter IPs with a captcha; tikwm resolves the same link."""
    try:
        r = requests.get("https://www.tikwm.com/api/", params={"url": url}, timeout=25, headers=UA)
        j = r.json()
    except Exception:
        raise DlError("captcha")
    if j.get("code") != 0 or not j.get("data"):
        raise DlError("captcha")
    d = j["data"]
    author = (d.get("author") or {})
    info = {
        "title": (d.get("title") or "فيديو تيك توك").strip(),
        "description": (d.get("title") or "").strip(),
        "uploader": author.get("unique_id") or author.get("nickname") or "TikTok",
        "duration": float(d.get("duration") or 0),
    }
    options = []
    hd = d.get("hdplay") or ""
    sd = d.get("play") or ""
    if hd:
        options.append({"kind": "video", "height": 0, "label": "HD · من غير علامة",
                        "direct_url": hd, "est": head_size(hd) or int(d.get("hd_size") or 0)})
    if sd:
        options.append({"kind": "video", "height": 0, "label": "عادي · من غير علامة",
                        "direct_url": sd, "est": int(d.get("size") or 0) or head_size(sd)})
    music = d.get("music") or ""
    if music:
        options.append({"kind": "audio", "height": 0, "label": "الصوت mp3",
                        "direct_url": music, "est": head_size(music)})
    if not options:
        raise DlError("captcha")
    return info, options, {"duration": info["duration"], "best_height": 0}


def details(url: str):
    """Metadata + options, with a TikTok fallback when yt-dlp gets captcha'd."""
    try:
        info = fetch_info(url)
        options, meta = build_options(info)
        return info, options, meta
    except DlError as exc:
        if exc.kind == "captcha" and "tiktok" in url:
            log.info("tiktok fallback for %s", url)
            return tiktok_fallback(url)
        raise


def compress(src: str, dst: str, height: int, crf: int) -> bool:
    cmd = ["ffmpeg", "-y", "-i", src, "-vf", "scale=-2:%d" % height,
           "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
           "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", dst]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        return p.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0
    except Exception:
        return False


def fit_limit(path: str, outdir: str) -> str:
    for height, crf in ((720, 28), (480, 30), (360, 32)):
        if os.path.getsize(path) <= MAX_UP:
            return path
        dst = os.path.join(outdir, "small_%d.mp4" % height)
        log.info("compressing to %dp crf %s", height, crf)
        if compress(path, dst, height, crf):
            try:
                os.remove(path)
            except OSError:
                pass
            path = dst
    if os.path.getsize(path) > MAX_UP:
        raise DlError("too_big")
    return path


def cleanup(outdir: str):
    shutil.rmtree(outdir, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Info cache: one probe per link, reused when he taps a quality
# --------------------------------------------------------------------------- #
CACHE = {}
CACHE_TTL = 45 * 60
CACHE_LOCK = threading.Lock()


def cache_put(url: str, info: dict, options: list, meta: dict) -> str:
    token = hashlib.sha1(("%s|%f" % (url, time.time())).encode()).hexdigest()[:10]
    with CACHE_LOCK:
        if len(CACHE) > 300:
            CACHE.clear()
        CACHE[token] = {"url": url, "info": info, "options": options,
                        "meta": meta, "ts": time.time()}
    return token


def cache_get(token: str):
    with CACHE_LOCK:
        entry = CACHE.get(token)
    if not entry or time.time() - entry["ts"] > CACHE_TTL:
        return None
    return entry


# --------------------------------------------------------------------------- #
# Caption + keyboards
# --------------------------------------------------------------------------- #
CAPTION_LIMIT = 950


def clean_text(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s


def published_text(info: dict) -> str:
    title = clean_text(info.get("title"))
    desc = clean_text(info.get("description"))
    if not desc:
        return title
    if title and not desc.startswith(title):
        return (title + "\n\n" + desc).strip()
    return desc


def make_caption(info: dict, extra: str = ""):
    text = published_text(info)
    if extra:
        text = (extra + "\n\n" + text).strip()
    if len(text) <= CAPTION_LIMIT:
        return text, False
    return text[:CAPTION_LIMIT - 1].rstrip() + "…", True


def settings_markup(token: str, truncated: bool):
    rows = [[{"text": "⚙️ الجودة", "callback_data": "q|%s" % token}]]
    if truncated:
        rows.append([{"text": "📄 النص كامل", "callback_data": "tx|%s" % token}])
    return {"inline_keyboard": rows}


def quality_markup(token: str, options: list, current: int):
    rows = []
    for i, o in enumerate(options):
        size = fmt_size(o["est"])
        label = ("✅ " if i == current else "") + o["label"]
        if size:
            label += " · " + size
        rows.append([{"text": label, "callback_data": "dl|%s|%d" % (token, i)}])
    rows.append([{"text": "↩️ رجوع", "callback_data": "b|%s|%d" % (token, current)}])
    return {"inline_keyboard": rows}


# --------------------------------------------------------------------------- #
# Jobs
# --------------------------------------------------------------------------- #
def send_media(chat_id, path: str, caption: str, markup=None, reply_to=None, audio_only=False):
    info = probe(path)
    size = os.path.getsize(path)
    ext = os.path.splitext(path)[1].lower()
    data = {"chat_id": chat_id, "caption": (caption or "")[:1024]}
    if markup:
        data["reply_markup"] = json.dumps(markup)
    if reply_to:
        data["reply_to_message_id"] = reply_to
        data["allow_sending_without_reply"] = "true"

    if audio_only or ext in (".mp3", ".m4a", ".ogg", ".opus"):
        res = tg_upload("sendAudio", "audio", path, data)
        if res.get("ok"):
            return True
        res = tg_upload("sendDocument", "document", path, data)
        return bool(res.get("ok"))

    if ext in (".mp4", ".m4v", ".mov") and size <= MAX_UP:
        vdata = dict(data, supports_streaming="true")
        if info.get("duration"):
            vdata["duration"] = int(info["duration"])
        if info.get("width"):
            vdata["width"] = int(info["width"])
        if info.get("height"):
            vdata["height"] = int(info["height"])
        res = tg_upload("sendVideo", "video", path, vdata)
        if res.get("ok"):
            return True
        log.warning("sendVideo failed (%s), falling back to document", res.get("description"))
    res = tg_upload("sendDocument", "document", path, data)
    return bool(res.get("ok"))


def quality_note(option: dict, info: dict) -> str:
    bits = []
    if option["kind"] == "audio":
        bits.append("🎵 صوت فقط")
    elif info.get("height"):
        bits.append("%dp" % info["height"])
    elif option.get("height"):
        bits.append("%dp" % option["height"])
    if info.get("duration"):
        bits.append(fmt_time(info["duration"]))
    size = info.get("size") or 0
    if size:
        bits.append("%.1f ميجا" % (size / 1048576))
    return " · ".join(bits)


def fetch_and_send(chat_id, url: str, status_id=None, reply_to=None):
    """One link in: fetch details, download the best quality, send it with its caption."""
    try:
        info, options, meta = details(url)
    except DlError as exc:
        log.info("info error %s for %s | %s", exc.kind, url,
                 (exc.detail or "").strip().splitlines()[-1][:300] if exc.detail else "")
        msg = MSGS.get(exc.kind, MSGS["failed"])
        if status_id:
            edit(chat_id, status_id, msg)
        else:
            say(chat_id, msg)
        return
    except Exception:
        log.error("details crashed:\n%s", traceback.format_exc())
        (edit(chat_id, status_id, MSGS["failed"]) if status_id else say(chat_id, MSGS["failed"]))
        return

    token = cache_put(url, info, options, meta)
    best = 0 if options and options[0]["kind"] == "video" else 0
    deliver(chat_id, token, best, status_id, reply_to=reply_to)


def deliver(chat_id, token: str, idx: int, status_id=None, reply_to=None):
    entry = cache_get(token)
    if not entry:
        (edit(chat_id, status_id, MSGS["expired"]) if status_id else say(chat_id, MSGS["expired"]))
        return
    options = entry["options"]
    info = entry["info"]
    if idx >= len(options):
        return
    option = options[idx]
    entry["current"] = idx
    outdir = os.path.join(WORK, "job_%s_%d_%d" % (token, chat_id, int(time.time() * 1000)))
    os.makedirs(outdir, exist_ok=True)

    if not status_id:
        res = tg("sendMessage", chat_id=chat_id, text=MSGS["downloading"] % "0%",
                 disable_web_page_preview="true")
        status_id = (res or {}).get("message_id") if isinstance(res, dict) else None

    last = [0.0]

    def on_progress(pct):
        now = time.time()
        if status_id and now - last[0] > 3:
            last[0] = now
            edit(chat_id, status_id, MSGS["downloading"] % ("%d%%" % int(pct)))

    try:
        if option.get("direct_url"):
            ext = ".mp3" if option.get("kind") == "audio" else ".mp4"
            path = download_direct(option["direct_url"], outdir, ext, on_progress)
        else:
            path = run_download(entry["url"], option, outdir, on_progress)
        if option["kind"] == "video":
            path = fit_limit(path, outdir)
        p = probe(path)
        note = quality_note(option, p)
        caption, truncated = make_caption(info, note)
        markup = settings_markup(token, truncated)
        if status_id:
            edit(chat_id, status_id, MSGS["sending"])
        if not send_media(chat_id, path, caption, markup, reply_to,
                          audio_only=(option["kind"] == "audio")):
            say(chat_id, MSGS["failed"])
        if status_id:
            tg("deleteMessage", chat_id=chat_id, message_id=status_id)
    except DlError as exc:
        log.info("download error %s for %s | %s", exc.kind, entry["url"],
                 (exc.detail or "").strip().splitlines()[-1][:300] if exc.detail else "")
        msg = MSGS.get(exc.kind, MSGS["failed"])
        (edit(chat_id, status_id, msg) if status_id else say(chat_id, msg))
    except Exception:
        log.error("deliver crashed:\n%s", traceback.format_exc())
        (edit(chat_id, status_id, MSGS["failed"]) if status_id else say(chat_id, MSGS["failed"]))
    finally:
        cleanup(outdir)


def allowed(user_id, chat_id=None) -> bool:
    """Only the owner may use the bot. Fails closed if ALLOWED_IDS is unset."""
    if user_id is not None and int(user_id) in ALLOWED_IDS:
        return True
    log.warning("denied user_id=%s chat=%s", user_id, chat_id)
    if chat_id is not None:
        try:
            say(chat_id, MSGS["denied"])
        except Exception:
            pass
    return False


def handle_callback(cb: dict):
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not allowed((cb.get("from") or {}).get("id"), chat_id):
        return
    message_id = msg.get("message_id")
    tg("answerCallbackQuery", callback_query_id=cb.get("id"))
    parts = data.split("|")
    if chat_id is None or not parts:
        return
    kind = parts[0]
    try:
        if kind == "q" and len(parts) == 2:
            entry = cache_get(parts[1])
            if not entry:
                say(chat_id, MSGS["expired"])
                return
            tg("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
               reply_markup=json.dumps(quality_markup(parts[1], entry["options"],
                                                     entry.get("current", -1))))
        elif kind == "b" and len(parts) == 3:
            entry = cache_get(parts[1])
            if not entry:
                say(chat_id, MSGS["expired"])
                return
            caption, truncated = make_caption(entry["info"], "")
            tg("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
               reply_markup=json.dumps(settings_markup(parts[1], truncated)))
        elif kind == "dl" and len(parts) == 3:
            deliver(chat_id, parts[1], int(parts[2]), None, reply_to=message_id)
        elif kind == "tx" and len(parts) == 2:
            entry = cache_get(parts[1])
            if not entry:
                say(chat_id, MSGS["expired"])
                return
            text = published_text(entry["info"]) or "—"
            for i in range(0, len(text), 3500):
                say(chat_id, text[i:i + 3500])
    except Exception:
        log.error("callback crashed:\n%s", traceback.format_exc())
        say(chat_id, MSGS["failed"])


def handle_update(update: dict):
    if update.get("callback_query"):
        handle_callback(update["callback_query"])
        return
    msg = update.get("message") or update.get("edited_message") or {}
    if not msg:
        return
    chat_id = (msg.get("chat") or {}).get("id")
    if chat_id is None:
        return
    sender = msg.get("from") or {}
    if sender.get("is_bot"):
        return
    if not allowed(sender.get("id"), chat_id):
        return

    doc = msg.get("document")
    if doc and (doc.get("file_name") or "").lower().endswith(".txt"):
        try:
            fid = doc["file_id"]
            path = tg("getFile", file_id=fid)["file_path"]
            blob = requests.get("https://api.telegram.org/file/bot%s/%s" % (TOKEN, path), timeout=120)
            with open(COOKIES, "wb") as f:
                f.write(blob.content)
            say(chat_id, MSGS["cookies_saved"])
        except Exception:
            log.exception("cookie upload failed")
            say(chat_id, MSGS["failed"])
        return

    text = (msg.get("text") or msg.get("caption") or "").strip()
    if not text:
        say(chat_id, MSGS["no_link"])
        return

    low = text.lower()
    if low.startswith("/start"):
        say(chat_id, MSGS["start"])
        return
    if low.startswith("/help"):
        say(chat_id, MSGS["help"])
        return
    if low.startswith("/cookies") or low.startswith("/status"):
        say(chat_id, MSGS["cookies_saved"] if os.path.exists(COOKIES) else MSGS["cookies_howto"]
            if low.startswith("/cookies") else MSGS["cookies_none"])
        return

    urls = URL_RE.findall(text)
    if not urls:
        say(chat_id, MSGS["no_link"])
        return
    if len(urls) > 1:
        say(chat_id, MSGS["many_links"])
        return
    url = urls[0].rstrip(").,،")
    status = tg("sendMessage", chat_id=chat_id, text=MSGS["fetching"],
                disable_web_page_preview="true")
    status_id = (status or {}).get("message_id") if isinstance(status, dict) else None
    fetch_and_send(chat_id, url, status_id)


# --------------------------------------------------------------------------- #
# Health endpoint + keep-alive + janitor
# --------------------------------------------------------------------------- #
INGEST_TOKEN = os.environ.get("INGEST_TOKEN", "").strip()
INGEST_PATH = ("/ingest/" + INGEST_TOKEN) if INGEST_TOKEN else None


def cookie_status():
    if not os.path.exists(COOKIES):
        return {"present": False}
    latest = 0
    lines = 0
    domains = set()
    try:
        with open(COOKIES, "r", errors="replace") as fh:
            for line in fh:
                if line.startswith("#") or not line.strip():
                    continue
                parts = line.rstrip("\n").split("\t")
                lines += 1
                if len(parts) >= 7:
                    domains.add(parts[0])
                    try:
                        latest = max(latest, int(float(parts[4])))
                    except ValueError:
                        pass
    except Exception:
        return {"present": True, "error": "unreadable"}
    return {"present": True, "bytes": os.path.getsize(COOKIES), "cookies": lines,
            "domains": len(domains), "latest_expiry": time.strftime("%Y-%m-%d", time.gmtime(latest)) if latest else None}


class Health(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain"):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
        self.end_headers()

    def _path(self):
        return urllib.parse.urlparse(self.path).path.rstrip("/")

    def do_GET(self):
        if INGEST_PATH and self._path() == INGEST_PATH:
            self._send(200, json.dumps(cookie_status()), "application/json")
            return
        self._send(200, "ok")

    def do_POST(self):
        if not INGEST_PATH or self._path() != INGEST_PATH:
            self._send(404, "no")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(min(length, 4 * 1024 * 1024)).decode("utf-8", "replace")
        except Exception:
            self._send(400, "bad")
            return
        if "youtube.com" not in body and "google.com" not in body:
            self._send(400, "not cookies")
            return
        try:
            with open(COOKIES, "w") as fh:
                fh.write(body if body.endswith("\n") else body + "\n")
            log.info("cookies written: %s", json.dumps(cookie_status()))
            result = {"ok": True, **cookie_status()}
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            test_url = (qs.get("test") or [""])[0]
            if test_url:
                try:
                    tinfo = fetch_info(test_url)
                    result["test"] = {"ok": True, "title": (tinfo.get("title") or "")[:80],
                                      "formats": len(tinfo.get("formats") or [])}
                except DlError as exc:
                    result["test"] = {"ok": False, "kind": exc.kind}
                except Exception as exc:
                    result["test"] = {"ok": False, "kind": "error", "detail": str(exc)[:120]}
            self._send(200, json.dumps(result), "application/json")
        except Exception:
            self._send(500, "write failed")

    def log_message(self, *args):
        pass


def keep_alive_loop():
    if not (KEEP_ALIVE and SELF_URL):
        return
    while True:
        time.sleep(5 * 60)
        try:
            requests.get(SELF_URL.rstrip("/") + "/healthz", timeout=30)
        except Exception:
            pass


def janitor_loop():
    while True:
        time.sleep(15 * 60)
        now = time.time()
        for name in os.listdir(WORK):
            p = os.path.join(WORK, name)
            if name == "cookies.txt":
                continue
            try:
                if os.path.isdir(p) and now - os.path.getmtime(p) > 3600:
                    shutil.rmtree(p, ignore_errors=True)
                elif os.path.isfile(p) and now - os.path.getmtime(p) > 3600:
                    os.remove(p)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def run_bot():
    if not TOKEN:
        log.error("BOT_TOKEN is not set")
        sys.exit(1)

    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=keep_alive_loop, daemon=True).start()
    threading.Thread(target=janitor_loop, daemon=True).start()
    log.info("health endpoint on :%d | allowed ids: %s | ingest: %s",
             PORT, sorted(ALLOWED_IDS) or "NONE (bot closed)", "on" if INGEST_PATH else "off")

    tg("deleteWebhook", drop_pending_updates="false")
    me = tg("getMe")
    log.info("bot: %s", (me or {}).get("username") if isinstance(me, dict) else me)

    pool = ThreadPoolExecutor(max_workers=3)
    offset = 0
    while True:
        updates = tg_poll(offset)
        if isinstance(updates, list):
            for u in updates:
                offset = max(offset, int(u.get("update_id", 0)) + 1)
                pool.submit(handle_update, u)
        else:
            time.sleep(2)


def selftest(urls):
    for url in urls:
        t0 = time.time()
        try:
            info = fetch_info(url)
            options, meta = build_options(info)
            token = cache_put(url, info, options, meta)
            text, markup = build_card(info, options, meta, token)
            print("=" * 70)
            print("URL  :", url)
            print("INFO : %.1fs | %s" % (time.time() - t0, (info.get("title") or "")[:70]))
            print(text)
            for i, o in enumerate(options):
                print("   [%d] %-24s %-10s %s" % (i, o["label"], fmt_size(o["est"]), o["selector"][:60]))
            # download the first video option to prove the pipeline
            if options:
                outdir = os.path.join(WORK, "selftest_%d" % int(time.time() * 1000))
                os.makedirs(outdir, exist_ok=True)
                t1 = time.time()
                try:
                    path = run_download(url, options[0], outdir)
                    pi = probe(path)
                    print("DL   : %s | %.2f MB | %sx%s | %ss | %.1fs" % (
                        os.path.basename(path), os.path.getsize(path) / 1048576,
                        pi.get("width"), pi.get("height"), int(pi.get("duration") or 0),
                        time.time() - t1))
                except DlError as exc:
                    print("DL   : FAIL %s %s" % (exc.kind, (exc.detail or "").strip().splitlines()[-1][:140] if exc.detail else ""))
                finally:
                    cleanup(outdir)
        except DlError as exc:
            print("=" * 70)
            print("URL  :", url)
            print("FAIL : %s %s" % (exc.kind, (exc.detail or "").strip().splitlines()[-1][:160] if exc.detail else ""))
        except Exception:
            print("CRASH:", traceback.format_exc()[-600:])


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest(sys.argv[2:])
    else:
        run_bot()
