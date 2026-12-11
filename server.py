import os, re, shutil, tempfile, time
from collections import defaultdict, deque
from pathlib import Path

import yt_dlp
from flask import Flask, jsonify, request, send_file, send_from_directory

app = Flask(__name__, static_folder="static")

URL_RE = re.compile(r"https?://[^\s]+", re.I)
HOST_RE = re.compile(r"^https?://([\w-]+\.)*(tiktok\.com|douyin\.com|iesdouyin\.com)(/|$)", re.I)

# Giới hạn 20 yêu cầu / phút / IP
hits = defaultdict(deque)
def limited(ip, limit=20, window=60):
    now, q = time.time(), hits[ip]
    while q and now - q[0] > window:
        q.popleft()
    q.append(now)
    return len(q) > limit

def ydl_opts(**extra):
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20}
    # Douyin thường cần cookie trình duyệt: export file cookies.txt rồi đặt COOKIES_FILE=cookies.txt
    if os.environ.get("COOKIES_FILE"):
        opts["cookiefile"] = os.environ["COOKIES_FILE"]
    opts.update(extra)
    return opts

def get_url():
    raw = (request.values.get("url") or (request.get_json(silent=True) or {}).get("url") or "")
    m = URL_RE.search(raw)
    url = m.group(0).rstrip(".,)") if m else ""
    return url if HOST_RE.match(url) else None

@app.get("/")
def index():
    base = Path(__file__).resolve().parent
    folder = base / "static" if (base / "static" / "index.html").exists() else base
    return send_from_directory(folder, "index.html")

@app.post("/api/info")
def info():
    if limited(request.remote_addr):
        return jsonify(error="Bạn thao tác quá nhanh. Hãy thử lại sau một phút."), 429
    url = get_url()
    if not url:
        return jsonify(error="Liên kết không hợp lệ. Hãy dán liên kết TikTok hoặc Douyin."), 400
    try:
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            d = ydl.extract_info(url, download=False)
    except Exception:
        return jsonify(error="Không lấy được video. Video có thể ở chế độ riêng tư hoặc đã bị xóa."), 422
    return jsonify(
        title=d.get("title") or "video",
        author=d.get("uploader") or d.get("channel") or "",
        thumbnail=d.get("thumbnail"),
        duration=d.get("duration"),
    )

@app.get("/api/download")
def download():
    if limited(request.remote_addr, limit=10):
        return jsonify(error="Bạn thao tác quá nhanh. Hãy thử lại sau một phút."), 429
    url = get_url()
    if not url:
        return jsonify(error="Liên kết không hợp lệ."), 400
    kind = request.args.get("type", "video")
    tmp = tempfile.mkdtemp()
    extra = {"outtmpl": f"{tmp}/%(id)s.%(ext)s"}
    if kind == "audio":  # cần cài ffmpeg
        extra.update(format="bestaudio/best", postprocessors=[
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}])
    else:
        extra["format"] = "best[ext=mp4]/best"
    try:
        with yt_dlp.YoutubeDL(ydl_opts(**extra)) as ydl:
            d = ydl.extract_info(url, download=True)
        path = next(Path(tmp).iterdir())
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        return jsonify(error="Tải không thành công. Hãy thử lại sau."), 422
    name = re.sub(r'[\\/:*?"<>|\n\r]+', " ", d.get("title") or d.get("id") or "video").strip()[:80]
    resp = send_file(path, as_attachment=True, download_name=f"{name}{path.suffix}")
    resp.call_on_close(lambda: shutil.rmtree(tmp, ignore_errors=True))
    return resp

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
