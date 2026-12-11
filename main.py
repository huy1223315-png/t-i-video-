import json, os, re, shutil, tempfile, time, urllib.request
from collections import defaultdict, deque
from pathlib import Path

import yt_dlp
from flask import Flask, jsonify, request, send_file, send_from_directory

app = Flask(__name__)

URL_RE = re.compile(r"https?://[^\s]+", re.I)
HOST_RE = re.compile(r"^https?://([\w-]+\.)*(tiktok\.com|douyin\.com|iesdouyin\.com)(/|$)", re.I)
MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
             "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1")

hits = defaultdict(deque)
def limited(ip, limit=20, window=60):
    now, q = time.time(), hits[ip]
    while q and now - q[0] > window:
        q.popleft()
    q.append(now)
    return len(q) > limit

def ydl_opts(**extra):
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True,
            "socket_timeout": 20, "retries": 3, "extractor_retries": 3}
    if os.environ.get("COOKIES_FILE"):
        opts["cookiefile"] = os.environ["COOKIES_FILE"]
    opts.update(extra)
    return opts

def get_url():
    raw = (request.values.get("url") or (request.get_json(silent=True) or {}).get("url") or "")
    m = URL_RE.search(raw)
    url = m.group(0).rstrip(".,)，。") if m else ""
    return url if HOST_RE.match(url) else None

def is_douyin(url):
    return "douyin.com" in url.lower()

# ---- Douyin dự phòng: đọc trang chia sẻ dành cho điện thoại ----
def _open(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": MOBILE_UA, **(headers or {})})
    return urllib.request.urlopen(req, timeout=20)

def _find_item(node):
    """Tìm bất kỳ chỗ nào trong dữ liệu có thông tin video (play_addr)."""
    if isinstance(node, dict):
        v = node.get("video")
        if isinstance(v, dict) and isinstance(v.get("play_addr"), dict) and v["play_addr"].get("url_list"):
            return node
        for x in node.values():
            r = _find_item(x)
            if r:
                return r
    elif isinstance(node, list):
        for x in node:
            r = _find_item(x)
            if r:
                return r
    return None

def douyin_item(url):
    final = _open(url).geturl()  # tự theo chuyển hướng của link ngắn v.douyin.com
    m = re.search(r"/(video|note)/(\d+)", final)
    kind, vid = (m.group(1), m.group(2)) if m else ("video", (re.search(r"modal_id=(\d+)", final) or [None, None])[1])
    if not vid:
        raise ValueError("không thấy mã video trong link: " + final[:80])
    page = _open(f"https://www.iesdouyin.com/share/{kind}/{vid}/").read().decode("utf-8", "ignore")
    idx = page.find("_ROUTER_DATA")
    if idx < 0:
        raise ValueError("trang Douyin không có dữ liệu video (có thể bị chặn)")
    data, _ = json.JSONDecoder().raw_decode(page[page.index("{", idx):])
    it = _find_item(data)
    if not it:
        brief = {}
        for k, v in (data.get("loaderData") or {}).items():
            r = (v or {}).get("videoInfoRes") if isinstance(v, dict) else None
            if isinstance(r, dict):
                brief[k[:12]] = {"code": r.get("status_code"), "n": len(r.get("item_list") or []),
                                 "filter": str(r.get("filter_list"))[:80]}
            else:
                brief[k[:12]] = list(v)[:4] if isinstance(v, dict) else str(v)[:20]
        raise ValueError("no item " + json.dumps(brief, ensure_ascii=False)[:220])
    v = it["video"]
    return {
        "id": vid,
        "title": it.get("desc") or "douyin",
        "author": (it.get("author") or {}).get("nickname", ""),
        "thumbnail": ((v.get("cover") or {}).get("url_list") or [None])[0],
        "video_url": v["play_addr"]["url_list"][0].replace("playwm", "play"),
    }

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
    detail = ""
    try:
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            d = ydl.extract_info(url, download=False)
        return jsonify(title=d.get("title") or "video",
                       author=d.get("uploader") or d.get("channel") or "",
                       thumbnail=d.get("thumbnail"), duration=d.get("duration"))
    except Exception:
        if is_douyin(url):
            try:
                it = douyin_item(url)
                return jsonify(title=it["title"], author=it["author"], thumbnail=it["thumbnail"])
            except Exception as e:
                detail = f" [Douyin: {type(e).__name__}: {str(e)[:80]}]"
    return jsonify(error="Không lấy được video. Video có thể ở chế độ riêng tư, đã bị xóa, "
                         "hoặc TikTok/Douyin đang chặn máy chủ. Hãy thử lại sau." + detail), 422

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
    if kind == "audio":  # cần ffmpeg
        extra.update(format="bestaudio/best", postprocessors=[
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}])
    else:
        extra["format"] = "best[ext=mp4]/best"
    try:
        try:
            with yt_dlp.YoutubeDL(ydl_opts(**extra)) as ydl:
                d = ydl.extract_info(url, download=True)
            path, title = next(Path(tmp).iterdir()), d.get("title") or d.get("id")
        except Exception:
            if not (is_douyin(url) and kind == "video"):
                raise
            it = douyin_item(url)
            path, title = Path(tmp) / f"{it['id']}.mp4", it["title"]
            with _open(it["video_url"], {"Referer": "https://www.douyin.com/"}) as r, open(path, "wb") as f:
                shutil.copyfileobj(r, f)
    except Exception:
        shutil.rmtree(tmp, ignore_errors=True)
        return jsonify(error="Tải không thành công. Hãy thử lại sau."), 422
    name = re.sub(r'[\\/:*?"<>|\n\r]+', " ", title or "video").strip()[:80] or "video"
    resp = send_file(path, as_attachment=True, download_name=f"{name}{path.suffix}")
    resp.call_on_close(lambda: shutil.rmtree(tmp, ignore_errors=True))
    return resp

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
