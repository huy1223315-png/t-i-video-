import copy, json, os, re, shutil, subprocess, tempfile, threading, time, webbrowser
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
def client_ip():
    return (request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.remote_addr or "?")

def limited(_ip, limit=20, window=60):
    now, q = time.time(), hits[client_ip()]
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
    if "/photo/" in url:
        return None, "Bài đăng dạng ảnh (slideshow) chưa được hỗ trợ. Hãy dùng liên kết của video."
    return (url, None) if TIKTOK_RE.match(url) else (None, "Liên kết không hợp lệ. Hãy dán liên kết TikTok.")

CACHE = {}  # url -> (thời điểm, thông tin video), giữ 5 phút
def cache_put(url, d):
    now = time.time()
    for k in [k for k, v in CACHE.items() if now - v[0] > 300]:
        CACHE.pop(k, None)
    if len(CACHE) < 50:
        CACHE[url] = (now, d)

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
        cache_put(url, d)
    except Exception as e:
        return err("Không lấy được video. Video có thể ở chế độ riêng tư, đã bị xóa, "
                   "hoặc TikTok đang chặn máy chủ. Hãy thử lại sau." + why(e), 422)
    return jsonify(title=d.get("title") or "video", author=d.get("uploader") or d.get("channel") or "",
                   thumbnail=d.get("thumbnail"), duration=d.get("duration"),
                   short=min(d["width"], d["height"]) if d.get("width") and d.get("height") else None)

@app.get("/api/download")
def download():
    if limited(request.remote_addr, limit=30):
        return err("Bạn thao tác quá nhanh. Hãy thử lại sau một phút.", 429)
    url, msg = get_url()
    if not url:
        return err(msg)
    kind = request.args.get("type", "video")
    fmt = request.args.get("fmt", "mp3")
    fmt = fmt if fmt in ("mp3", "m4a", "aac") else "mp3"
    res = int(num(request.args.get("res"), 0, 1080, 0))  # cạnh ngắn mong muốn, 0 = giữ nguyên
    if not DL_JOBS.acquire(blocking=False):
        return err("Máy chủ đang bận, hãy thử lại sau ít giây.", 503)
    tmp = tempfile.mkdtemp()
    extra = {"outtmpl": f"{tmp}/%(id)s.%(ext)s"}
    if kind == "audio":
        extra.update(format="bestaudio/best", postprocessors=[
            {"key": "FFmpegExtractAudio", "preferredcodec": fmt, "preferredquality": "192"}])
    else:
        extra["format"] = "best[ext=mp4]/best"
    try:
        with yt_dlp.YoutubeDL(ydl_opts(**extra)) as ydl:
            hit = CACHE.get(url)
            try:
                if not (hit and time.time() - hit[0] < 300):
                    raise LookupError
                d = ydl.process_ie_result(copy.deepcopy(hit[1]), download=True)
            except Exception:  # không có sẵn hoặc đã hết hạn: lấy lại từ đầu
                for f in Path(tmp).iterdir(): f.unlink()
                d = ydl.extract_info(url, download=True)
        path = next(Path(tmp).iterdir())
    except Exception as e:
        DL_JOBS.release()
        shutil.rmtree(tmp, ignore_errors=True)
        return err("Tải không thành công. Hãy thử lại sau." + why(e), 422)
    DL_JOBS.release()
    if kind != "audio" and res >= 120:  # hạ độ phân giải nếu video gốc lớn hơn mức đã chọn
        try:
            _, (w, h) = probe(path)
            if w and h and min(w, h) > res:
                small = Path(tmp) / f"r{res}.mp4"
                run_ffmpeg(["-i", str(path), "-vf",
                            f"scale='if(gt(iw,ih),-2,{res})':'if(gt(iw,ih),{res},-2)'",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-c:a", "copy",
                            "-movflags", "+faststart", str(small)])
                path = small
        except ValueError as e:
            shutil.rmtree(tmp, ignore_errors=True)
            return err(str(e))
    if kind == "audio" and fmt == "aac" and path.suffix != ".aac":  # yt-dlp đặt AAC trong .m4a, đóng lại thành .aac thật
        try:
            out = Path(tmp) / "audio.aac"
            run_ffmpeg(["-i", str(path), "-vn", "-c:a", "copy", "-f", "adts", str(out)])
            path = out
        except ValueError:
            pass  # không đóng lại được thì giữ file m4a (cùng codec AAC)
    name = re.sub(r'[\\/:*?"<>|\n\r]+', " ", d.get("title") or "video").strip()[:80] or "video"
    return send_result(path, f"{name}{path.suffix}", tmp)

# ---------------- Chỉnh sửa video & tạo GIF (ffmpeg) ----------------
JOBS = threading.BoundedSemaphore(2)
DL_JOBS = threading.BoundedSemaphore(3)  # số lượt tải TikTok chạy cùng lúc

def run_ffmpeg(args, timeout=280):
    if not JOBS.acquire(blocking=False):
        raise ValueError("Máy chủ đang bận xử lý video của người khác. Hãy thử lại sau ít phút.")
    try:
        p = subprocess.run([FFMPEG, "-y", "-hide_banner", "-loglevel", "error", *args],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError("Xử lý quá lâu. Hãy dùng video ngắn hơn hoặc nhỏ hơn.")
    finally:
        JOBS.release()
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

def probe(path):
    err_ = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path)], capture_output=True, text=True).stderr
    m = re.search(r"Video:.*?(\d{2,5})x(\d{2,5})", err_)
    return ("Audio:" in err_), (int(m.group(1)), int(m.group(2))) if m else (0, 0)

CANVAS = {"9:16": (720, 1280), "16:9": (1280, 720), "1:1": (720, 720), "4:5": (720, 900)}

def num(v, lo, hi, default):
    try:
        return min(hi, max(lo, float(v)))
    except (TypeError, ValueError):
        return default

def parse_clip(c):
    return {"s": max(0.0, float(c["s"])), "e": float(c["e"]), "speed": num(c.get("speed"), 0.5, 2, 1),
            "vol": num(c.get("vol"), 0, 2, 1), "fi": num(c.get("fi"), 0, 30, 0), "fo": num(c.get("fo"), 0, 30, 0),
            "pitch": num(c.get("pitch"), 0.5, 2, 1), "rev": bool(c.get("rev")), "nr": bool(c.get("nr")),
            "vocal": bool(c.get("vocal")), "bass": num(c.get("bass"), -10, 10, 0), "treble": num(c.get("treble"), -10, 10, 0)}

def audio_chain(c, d):
    a = f"[0:a]atrim=start={c['s']:.3f}:end={c['e']:.3f},asetpts=PTS-STARTPTS"
    if c["rev"]: a += ",areverse"
    if c["pitch"] != 1: a += f",aresample=44100,asetrate={44100 * c['pitch']:.0f},aresample=44100,atempo={1 / c['pitch']:.4f}"
    a += f",atempo={c['speed']:g}"
    if c["nr"]: a += ",afftdn"
    if c["vocal"]: a += ",aformat=channel_layouts=stereo,pan=stereo|c0=c0-c1|c1=c1-c0"
    if c["bass"]: a += f",bass=g={c['bass']:g}"
    if c["treble"]: a += f",treble=g={c['treble']:g}"
    a += f",volume={c['vol']:g}"
    if c["fi"]: a += f",afade=t=in:st=0:d={min(c['fi'], d):g}"
    if c["fo"]: a += f",afade=t=out:st={max(0, d - c['fo']):g}:d={min(c['fo'], d):g}"
    return a

@app.post("/api/export")
def export():
    """Xuất video từ dòng thời gian: clip, khung hình, chữ, xóa logo, hiệu ứng âm thanh."""
    if limited(request.remote_addr, limit=6):
        return err("Bạn thao tác quá nhanh. Hãy thử lại sau một phút.", 429)
    tmp = tempfile.mkdtemp()
    try:
        src, stem = save_upload(tmp)
        try:
            clips = [parse_clip(c) for c in json.loads(request.form.get("clips", "[]"))[:40]]
            texts = json.loads(request.form.get("texts", "[]"))[:10]
            logo = json.loads(request.form.get("logo", "null"))
        except (ValueError, KeyError, TypeError):
            raise ValueError("Dữ liệu dòng thời gian không hợp lệ.")
        if not clips or any(c["e"] - c["s"] < 0.05 for c in clips):
            raise ValueError("Dòng thời gian trống hoặc có đoạn quá ngắn.")
        audio, (vw, vh) = probe(src)
        parts, joins = [], ""
        for i, c in enumerate(clips):
            d = (c["e"] - c["s"]) / c["speed"]
            parts.append(f"[0:v]trim=start={c['s']:.3f}:end={c['e']:.3f},setpts=(PTS-STARTPTS)/{c['speed']:g}[v{i}]")
            if audio: parts.append(audio_chain(c, d) + f"[a{i}]")
            joins += f"[v{i}]" + (f"[a{i}]" if audio else "")
        parts.append(f"{joins}concat=n={len(clips)}:v=1:a={1 if audio else 0}[vc]" + ("[a]" if audio else ""))
        vf = []
        if logo and vw and vh:  # xóa logo: làm mờ vùng chữ nhật (tọa độ theo % khung hình)
            x, y = max(1, int(vw * num(logo.get("x"), 0, 99, 0) / 100)), max(1, int(vh * num(logo.get("y"), 0, 99, 0) / 100))
            w, h = int(vw * num(logo.get("w"), 1, 100, 10) / 100), int(vh * num(logo.get("h"), 1, 100, 10) / 100)
            w, h = max(4, min(w, vw - x - 1)), max(4, min(h, vh - y - 1))
            vf.append(f"delogo=x={x}:y={y}:w={w}:h={h}")
        rot = {"90": "transpose=1", "180": "hflip,vflip", "270": "transpose=2"}.get(request.form.get("rotate", "0"))
        if rot: vf.append(rot)
        if request.form.get("flip") == "h": vf.append("hflip")
        if request.form.get("flip") == "v": vf.append("vflip")
        cv = request.form.get("canvas", "orig")
        if cv in CANVAS:
            W, H = CANVAS[cv]
            if request.form.get("fit") == "fill":
                vf.append(f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}")
            else:
                vf.append(f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:black")
            vf.append("setsar=1")
        else:
            n = int(num(request.form.get("res"), 0, 1080, 0))  # cạnh ngắn khi xuất, 0 = giữ nguyên
            if n >= 120:
                vf.append(f"scale='if(gt(iw,ih),-2,min({n},iw))':'if(gt(iw,ih),min({n},ih),-2)'")
            vf.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")
        vf.append("format=yuv420p")
        parts.append("[vc]" + ",".join(vf) + "[vb]")
        inputs, last = ["-i", str(src)], "vb"
        for i, t in enumerate(texts):
            f = request.files.get(f"text{i}")
            if not f:
                continue
            p = Path(tmp) / f"t{i}.png"; f.save(p); inputs += ["-i", str(p)]
            n = len(inputs) // 2 - 1
            ts, te = num(t.get("s"), 0, 86400, 0), num(t.get("e"), 0, 86400, 86400)
            parts.append(f"[{last}][{n}:v]overlay=x=main_w*{num(t.get('x'), 0, 100, 50) / 100:.3f}-overlay_w/2:"
                         f"y=main_h*{num(t.get('y'), 0, 100, 50) / 100:.3f}-overlay_h/2:enable='between(t,{ts:g},{te:g})'[o{i}]")
            last = f"o{i}"
        parts.append(f"[{last}]null[v]")
        out = Path(tmp) / "out.mp4"
        args = inputs + ["-filter_complex", ";".join(parts), "-map", "[v]"] + (["-map", "[a]"] if audio else [])
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26"] + (["-c:a", "aac", "-b:a", "128k"] if audio else [])
        run_ffmpeg(args + ["-movflags", "+faststart", str(out)])
    except ValueError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return err(str(e))
    return send_result(out, f"{stem}-edit.mp4", tmp)

@app.post("/api/mp3")
def mp3():
    if limited(None, limit=8):
        return err("Bạn thao tác quá nhanh. Hãy thử lại sau một phút.", 429)
    tmp = tempfile.mkdtemp()
    try:
        src, stem = save_upload(tmp)
        if not probe(src)[0]:
            raise ValueError("Video này không có âm thanh.")
        out = Path(tmp) / "out.mp3"
        run_ffmpeg(["-i", str(src), "-vn", "-c:a", "libmp3lame", "-q:a", "2", str(out)])
    except ValueError as e:
        shutil.rmtree(tmp, ignore_errors=True)
        return err(str(e))
    return send_result(out, f"{stem}.mp3", tmp)

@app.post("/api/gif")
def gif():
    if limited(request.remote_addr, limit=8):
        return err("Bạn thao tác quá nhanh. Hãy thử lại sau một phút.", 429)
    tmp = tempfile.mkdtemp()
    try:
        src, stem = save_upload(tmp)
        start, dur = fnum("start", 0, 0, 86400), fnum("duration", 5, 0.5, 15)
        fps, res = int(fnum("fps", 12, 5, 30)), request.form.get("res", "480")
        out = Path(tmp) / "out.gif"
        n = int(fnum("res", 480, 120, 1080)) if res.isdigit() else 0  # cạnh ngắn của GIF, 0 = giữ nguyên gốc
        sc = (f"scale='if(gt(iw,ih),-2,min({n},iw))':'if(gt(iw,ih),min({n},ih),-2)':flags=lanczos," if n else "")
        vf = (f"fps={fps},{sc}split[a][b];"
              "[a]palettegen=stats_mode=diff[p];[b][p]paletteuse=dither=bayer:bayer_scale=5")
        run_ffmpeg((["-ss", f"{start:g}"] if start else []) + ["-t", f"{dur:g}", "-i", str(src),
                    "-vf", vf, "-loop", "-1" if request.form.get("loop") == "once" else "0", str(out)])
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
