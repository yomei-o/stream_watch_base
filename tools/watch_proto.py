"""試作: YouTube ライブをつなぎっぱなしにして、N 秒おきに静止画を取り出す（ローカルの実験用）。
    python tools/watch_proto.py <動画 ID> <出力フォルダ> [間隔 秒] [枚数]
yt-dlp で HLS の URL を引き、OpenCV（FFmpeg）で読み続ける。取り出すとき以外のコマは読み捨てる。"""
import os, subprocess, sys, time
import cv2

vid, out = sys.argv[1], sys.argv[2]
every = float(sys.argv[3]) if len(sys.argv) > 3 else 60
count = int(sys.argv[4]) if len(sys.argv) > 4 else 3
os.makedirs(out, exist_ok=True)
url = subprocess.check_output([sys.executable, "-m", "yt_dlp", "--no-warnings", "-g", "-f", "best[height<=720]",
                               "https://www.youtube.com/watch?v=" + vid], text=True).strip().splitlines()[0]
cap = cv2.VideoCapture(url)
print("opened:", cap.isOpened(), cap.get(3), cap.get(4), cap.get(5), flush=True)
t0, n, nxt, frames = time.time(), 0, 0.0, 0
while n < count:
    ok = cap.grab()           # デコードせずに進める
    if not ok:
        print("read failed; reconnect", flush=True); time.sleep(2); cap = cv2.VideoCapture(url); continue
    frames += 1
    if time.time() - t0 >= nxt:
        ok, img = cap.retrieve()  # このコマだけデコード
        p = os.path.join(out, "%s_%02d.png" % (vid, n))
        cv2.imwrite(p, img)
        print("%6.1f s  %s %dx%d  (%d frames read)" % (time.time() - t0, p, img.shape[1], img.shape[0], frames), flush=True)
        n += 1; nxt += every
