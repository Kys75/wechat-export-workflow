"""FFmpeg adapter for ChatVault's single-frame WXGF input. No global PATH changes."""
import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def is_white(raw):
    from PIL import Image
    with Image.open(io.BytesIO(raw)) as image:
        return image.convert("L").getextrema() == (255, 255)


def convert(ffmpeg, args, stream):
    first = subprocess.run([ffmpeg, *args], input=stream, capture_output=True, timeout=12)
    if first.returncode or not first.stdout or not is_white(first.stdout):
        return first.stdout, first.returncode
    # Some encoders put a white grayscale plane before the colour image.
    # Decode both in order, including streams that change pixel format.
    with tempfile.TemporaryDirectory() as tmp:
        result = subprocess.run([ffmpeg, "-v", "error", "-f", "hevc", "-i", "pipe:0",
                                 "-fps_mode", "passthrough", "-frames:v", "2", "-pix_fmt",
                                 "rgb24", str(Path(tmp) / "%d.png")],
                                input=stream, capture_output=True, timeout=12)
        second = Path(tmp) / "2.png"
        if result.returncode or not second.is_file():
            return first.stdout, 0
        data = second.read_bytes()
        if is_white(data):
            return first.stdout, 0
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image, Image.open(io.BytesIO(first.stdout)) as old:
            if image.size != old.size:
                return first.stdout, 0
            out = io.BytesIO()
            image.convert("RGB").save(out, "JPEG", quality=96, subsampling=0)
            return out.getvalue(), 0


if __name__ == "__main__":
    ffmpeg = os.environ["WECHAT_REAL_FFMPEG"]
    args = sys.argv[1:]
    if not all(a in args for a in ("pipe:0", "hevc", "mjpeg", "pipe:1", "-frames:v")):
        os.execv(ffmpeg, [ffmpeg, *args])
    data, code = convert(ffmpeg, args, sys.stdin.buffer.read())
    sys.stdout.buffer.write(data)
    sys.exit(code)
