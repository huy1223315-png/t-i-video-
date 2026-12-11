# Web tải video TikTok / Douyin

## Chạy thử trên máy
    pip install -r requirements.txt
    # cài thêm ffmpeg nếu muốn tải MP3 (Ubuntu: sudo apt install ffmpeg)
    python app.py        # mở http://localhost:5000

## Đưa lên mạng
    gunicorn -w 2 -b 0.0.0.0:8000 --timeout 120 app:app
Đặt sau Nginx/Caddy và bật HTTPS. Có thể chạy trên VPS, Render, Railway, Fly.io.

## Lưu ý
- TikTok thay đổi thường xuyên: chạy `pip install -U yt-dlp` định kỳ.
- Douyin thường cần cookie: xuất cookie trình duyệt ra `cookies.txt`, rồi chạy với `COOKIES_FILE=cookies.txt`.
- Nên đặt IP sạch/proxy nếu lưu lượng lớn, vì TikTok chặn IP máy chủ khá nhanh.
