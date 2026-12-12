import json, os, re, shutil, subprocess, tempfile, threading, time, webbrowser
from collections import defaultdict, deque
from pathlib import Path

import imageio_ffmpeg
import yt_dlp
from flask import Flask, jsonify, request, send_file, send_from_directory

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()  # ffmpeg có sẵn trong gói cài đặt, không cần cài thêm

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024  # video tải lên tối đa 100 MB

URL_RE = re.compile(r"https?://[^\s]+", re.I)
TIKTOK_RE = re.compile(r"^https?://([\w-]+\.)*tiktok\.com(/|$)", re.I)

hits = defaultdict(deque)
def limited(ip, limit=20, window=60):
    now, q = time.time(), hits[ip]
    while q and now - q[0] > window:
        q.popleft()
    q.append(now)
    return len(q) > limit

def why(e):
    """Rút gọn lý do lỗi của yt-dlp để dễ chẩn đoán."""
    return " [" + re.sub(r"\x1b\[[0-9;]*m", "", str(e)).replace("\n", " ")[:170] + "]"

def err(msg, code=400):
    return jsonify(error=msg), code

def send_result(path, name, tmp):
    resp = send_file(path, as_attachment=True, download_name=name)
    resp.call_on_close(lambda: shutil.rmtree(tmp, ignore_errors=True))
    return resp

# ---------------- Tải video TikTok ----------------
def ydl_opts(**extra):
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20,
            "retries": 3, "extractor_retries": 3, "ffmpeg_location": FFMPEG}
    opts.update(extra)
    return opts

def get_url():
    raw = request.values.get("url") or (request.get_json(silent=True) or {}).get("url") or ""
    m = URL_RE.search(raw)
    url = m.group(0).rstrip(".,)") if m else ""
    if "douyin.com" in url.lower():
        return None, "Douyin tạm thời chưa được hỗ trợ. Hiện chỉ tải được video TikTok."
    return (url, None) if TIKTOK_RE.match(url) else (None, "Liên kết không hợp lệ. Hãy dán liên kết TikTok.")

@app.post("/api/info")
def info():
    if limited(request.remote_addr):
        return err("Bạn thao tác quá nhanh. Hãy thử lại sau một phút.", 429)
    url, msg = get_url()
    if not url:
        return err(msg)
    try:
        with yt_dlp.YoutubeDL(ydl_opts()) as ydl:
            d = ydl.extract_info(url, download=False)
    except Exception as e:
        return err("Không lấy được video. Video có thể ở chế độ riêng tư, đã bị xóa, "
                   "hoặc TikTok đang chặn máy chủ. Hãy thử lại sau." + why(e), 422)
    return jsonify(title=d.get("title") or "video", author=d.get("uploader") or d.get("channel") or "",
                   thumbnail=d.get("thumbnail"), duration=d.get("duration"))

@app.get("/api/download")
def download():
    if limited(request.remote_addr, limit=10):
        return err("Bạn thao tác quá nhanh. Hãy thử lại sau một phút.", 429)
    url, msg = get_url()
    if not url:
        return err(msg)
    kind = request.args.get("type", "video")
    tmp = tempfile.mkdtemp()
    extra = {"outtmpl": f"{tmp}/%(id)s.%(ext)s"}
    if kind == "audio":
        extra.update(format="bestaudio/best", postprocessors=[
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}])
    else:
        extra["format"] = "best[ext=mp4]/best"
    try:
        with yt_dlp.YoutubeDL(ydl_opts(**extra)) as ydl:
            d = ydl.extract_info(url, download=True)
        path = next(Path(tmp).iterdir())
    except Exception as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return err("Tải không thành công. Hãy thử lại sau." + why(e), 422)
    name = re.sub(r'[\\/:*?"<>|\n\r]+', " ", d.get("title") or "video").strip()[:80] or "video"
    return send_result(path, f"{name}{path.suffix}", tmp)

# ---------------- Chỉnh sửa video & tạo GIF (ffmpeg) ----------------
def run_ffmpeg(args, timeout=280):
    try:
        p = subprocess.run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error", *args],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError("Xử lý quá lâu. Hãy dùng video ngắn hơn hoặc nhỏ hơn.")
    if p.returncode:
        raise ValueError("Không xử lý được video này. Hãy thử file khác (MP4 là tốt nhất).")

def save_upload(tmp):
    f = request.files.get("file")
    if not f or not f.filename:
        raise ValueError("Bạn chưa chọn video.")
    path = Path(tmp) / ("in" + (Path(f.filename).suffix[:8] or ".mp4"))
    f.save(path)
    return path, Path(f.filename).stem[:60] or "video"

def fnum(key, default, lo, hi):
    try:
        v = float(request.form.get(key, default))
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))

def opt_num(key):
    raw = (request.form.get(key) or "").strip()
    try:
        return float(raw) if raw else None
    except ValueError:
        return None

@app.post("/api/edit")
def edit():
    if limited(request.remote_addr, limit=8):
        return err("Bạn thao tác quá nhanh. Hãy thử lại sau một phút.", 429)
    tmp = tempfile.mkdtemp()
    try:
        src, stem = save_upload(tmp)
        start, end = fnum("start", 0, 0, 86400), opt_num("end")
        if end is not None and end <= start:
            raise ValueError("Thời điểm kết thúc phải lớn hơn thời điểm bắt đầu.")
        rotate = int(fnum("rotate", 0, 0, 270))
        rotate = rotate if rotate in (90, 180, 270) else 0
        height, speed = int(fnum("height", 0, 0, 1080)), fnum("speed", 1, 0.5, 2)
        mute, precise = request.form.get("mute") == "1", request.form.get("precise") == "1"

        vf, af = [], []
        if rotate == 90: vf.append("transpose=1")
        if rotate == 180: vf.append("hflip,vflip")
        if rotate == 270: vf.append("transpose=2")
        if height: vf.append(f"scale=-2:{height}")
        if speed != 1:
            vf.append(f"setpts=PTS/{speed:g}")
            af.append(f"atempo={speed:g}")

        out = Path(tmp) / "out.mp4"
        args = (["-ss", f"{start:g}"] if start else []) + (["-t", f"{end - start:g}"] if end else []) + ["-i", str(src)]
        if vf or precise:  # cần mã hóa lại
            if vf: args += ["-vf", ",".join(vf)]
            args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p"]
            args += ["-an"] if mute else (["-af", ",".join(af)] if af else []) + ["-c:a", "aac", "-b:a", "128k"]
            args += ["-movflags", "+faststart"]
        else:  # chỉ cắt/tắt tiếng: sao chép luồng, rất nhanh
            args += ["-c", "copy", "-avoid_negative_ts", "make_zero"] + (["-an"] if mute else [])
        run_ffmpeg(args + [str(out)])
    except ValueError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return err(str(e))
    return send_result(out, f"{stem}-edit.mp4", tmp)

def has_audio(path):
    p = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, text=True)
    return "Audio:" in p.stderr

@app.post("/api/export")
def export():
    """Xuất video từ dòng thời gian: danh sách clip {s,e,speed,vol,fi,fo} cắt từ một video gốc."""
    if limited(request.remote_addr, limit=6):
        return err("Bạn thao tác quá nhanh. Hãy thử lại sau một phút.", 429)
    tmp = tempfile.mkdtemp()
    try:
        src, stem = save_upload(tmp)
        try:
            raw = json.loads(request.form.get("clips", "[]"))[:40]
            clips = [{"s": max(0.0, float(c["s"])), "e": float(c["e"]),
                      "speed": min(2.0, max(0.5, float(c.get("speed", 1)))),
                      "vol": min(2.0, max(0.0, float(c.get("vol", 1)))),
                      "fi": max(0.0, float(c.get("fi", 0))), "fo": max(0.0, float(c.get("fo", 0)))} for c in raw]
        except (ValueError, KeyError, TypeError):
            raise ValueError("Dữ liệu dòng thời gian không hợp lệ.")
        if not clips or any(c["e"] - c["s"] < 0.05 for c in clips):
            raise ValueError("Dòng thời gian trống hoặc có đoạn quá ngắn.")
        audio = has_audio(src)
        parts, joins = [], ""
        for i, c in enumerate(clips):
            d = (c["e"] - c["s"]) / c["speed"]
            parts.append(f"[0:v]trim=start={c['s']:.3f}:end={c['e']:.3f},setpts=(PTS-STARTPTS)/{c['speed']:g}[v{i}]")
            if audio:
                a = f"[0:a]atrim=start={c['s']:.3f}:end={c['e']:.3f},asetpts=PTS-STARTPTS,atempo={c['speed']:g},volume={c['vol']:g}"
                if c["fi"]: a += f",afade=t=in:st=0:d={min(c['fi'], d):g}"
                if c["fo"]: a += f",afade=t=out:st={max(0, d - c['fo']):g}:d={min(c['fo'], d):g}"
                parts.append(a + f"[a{i}]")
            joins += f"[v{i}]" + (f"[a{i}]" if audio else "")
        parts.append(f"{joins}concat=n={len(clips)}:v=1:a={1 if audio else 0}[vc]" + ("[a]" if audio else ""))
        parts.append("[vc]scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p[v]")
        out = Path(tmp) / "out.mp4"
        args = ["-i", str(src), "-filter_complex", ";".join(parts), "-map", "[v]"] + (["-map", "[a]"] if audio else [])
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26"] + (["-c:a", "aac", "-b:a", "128k"] if audio else [])
        run_ffmpeg(args + ["-movflags", "+faststart", str(out)])
    except ValueError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return err(str(e))
    return send_result(out, f"{stem}-edit.mp4", tmp)

@app.post("/api/gif")
def gif():
    if limited(request.remote_addr, limit=8):
        return err("Bạn thao tác quá nhanh. Hãy thử lại sau một phút.", 429)
    tmp = tempfile.mkdtemp()
    try:
        src, stem = save_upload(tmp)
        start, dur = fnum("start", 0, 0, 86400), fnum("duration", 5, 0.5, 15)
        fps, width = int(fnum("fps", 12, 5, 20)), int(fnum("width", 480, 160, 720))
        out = Path(tmp) / "out.gif"
        vf = (f"fps={fps},scale={width}:-2:flags=lanczos,split[a][b];"
              "[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5")
        run_ffmpeg((["-ss", f"{start:g}"] if start else []) + ["-t", f"{dur:g}", "-i", str(src),
                    "-vf", vf, "-loop", "0", str(out)])
    except ValueError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return err(str(e))
    return send_result(out, f"{stem}.gif", tmp)

@app.errorhandler(413)
def too_big(_):
    return err("Video quá lớn. Giới hạn là 100 MB.", 413)

@app.get("/")
def index():
    base = Path(__file__).resolve().parent
    folder = base / "static" if (base / "static" / "index.html").exists() else base
    return send_from_directory(folder, "index.html")

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    if "PORT" not in os.environ:  # chạy trên máy: tự mở trình duyệt
        threading.Timer(1.5, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    app.run(host="0.0.0.0", port=port)
