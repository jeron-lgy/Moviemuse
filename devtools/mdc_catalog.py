"""Local, non-public catalog for synthetic MDC-NG tests only."""
import re
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

COVER = subprocess.check_output([
    "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1200x800",
    "-frames:v", "1", "-c:v", "mjpeg", "-threads", "1", "-f", "image2pipe", "-"
])
ADDRESS = ("127.0.0.1", 19172)


class Catalog(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        number = re.fullmatch(r"/(?:[a-z]{2}/)?(MM(?:PLAY|CAL)-\d{3,8})/?", path, re.I)
        if path == "/pics/cover/mm.jpg":
            mime, data = "image/jpeg", COVER
        elif number:
            code = number[1].upper()
            title = code + " MovieMuse Harbor Test"
            mime = "text/html; charset=utf-8"
            data = f"""<!doctype html><html><head><meta charset="utf-8">
<title>{title} - JavBus</title></head><body><div class="container">
<h3>{title}</h3>
<div class="row movie">
<div class="col-md-9 screencap"><a class="bigImage" href="http://127.0.0.1:19172/pics/cover/mm.jpg">
<img src="http://127.0.0.1:19172/pics/cover/mm.jpg" title="{title}"/></a></div>
<div class="col-md-3 info">
<p><span class="header">識別碼:</span> <span style="color:#CC0000;">{code}</span></p>
<p><span class="header">發行日期:</span> 2026-12-24</p>
<p><span class="header">長度:</span> 6分鐘</p>
<p><span class="header">製作商:</span> <a href="/studio/test">MovieMuse Lab</a></p>
<p><span class="header">發行商:</span> <a href="/label/test">MovieMuse Lab</a></p>
<p class="header">類別:</p><p><span class="genre"><a href="/genre/test">Demo</a></span></p>
</div></div></div></body></html>""".encode("utf-8")
        else:
            self.send_error(404)
            print("unknown catalog path", flush=True)
            return
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        print(mime, len(data), flush=True)


if __name__ == "__main__":
    with HTTPServer(ADDRESS, Catalog) as server:
        server.timeout = 1
        print("catalog ready", flush=True)
        until = time.monotonic() + 1800
        while time.monotonic() < until:
            server.handle_request()
