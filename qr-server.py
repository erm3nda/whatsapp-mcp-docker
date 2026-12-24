"""
Serves the WhatsApp bridge's pairing QR code as a localhost web page.

WhatsApp rotates the pairing code every ~20s, so this tails the container's
logs for the latest `QR_CODE_RAW:` line, renders it to a PNG server-side
(no third-party services involved), and the page refreshes the image.

Usage:  python qr-server.py   ->  open http://localhost:8765
"""
import http.server
import os
import time
from pathlib import Path
import socketserver
import subprocess
import threading
import io
import json
import urllib.request
import qrcode

PORT = int(os.environ.get("WHATSAPP_QR_PORT", "8765"))
CONTAINER = "whatsapp-mcp"
CONTROL_URL = os.environ.get("WHATSAPP_CONTROL_URL", "http://localhost:8080/api")   # bridge login control API
_latest = {"code": ""}


def _bridge_post(path):
    try:
        req = urllib.request.Request(CONTROL_URL + path, data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except Exception as e:
        return 502, json.dumps({"success": False, "message": str(e)}).encode()

def tail_logs():
    # In native mode, follow the private local process log instead of Docker.
    log_path = os.environ.get("WHATSAPP_LOCAL_LOG")
    if log_path:
        path = Path(log_path)
        while not path.exists():
            time.sleep(0.2)
        with path.open(encoding="utf-8", errors="replace") as log:
            log.seek(0, 2)  # discard old/expired pairing codes
            while True:
                line = log.readline()
                if not line:
                    time.sleep(0.15)
                    continue
                if "QR_CODE_RAW:" in line:
                    _latest["code"] = line.split("QR_CODE_RAW:", 1)[1].strip()
        return
    # Follow the container's stdout and keep the most recent QR code.
    proc = subprocess.Popen(
        ["docker", "logs", "-f", "--tail", "50", CONTAINER],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1,
    )
    for line in proc.stdout:
        marker = "QR_CODE_RAW:"
        if marker in line:
            _latest["code"] = line.split(marker, 1)[1].strip()

def render_png(code):
    qr = qrcode.QRCode(box_size=8, border=2)
    qr.add_data(code)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()

PAGE = """<!doctype html>
<html><head><meta charset="utf-8"><title>WhatsApp QR</title>
<style>
  body{font-family:system-ui,sans-serif;text-align:center;background:#111;color:#eee;padding:24px}
  img{background:#fff;padding:16px;border-radius:12px}
  .muted{color:#888;font-size:14px;max-width:520px;margin:12px auto}
  button{font-size:16px;padding:10px 20px;margin:6px;border:0;border-radius:8px;cursor:pointer}
  #gen{background:#25d366;color:#053} #stop{background:#444;color:#eee}
  #wrap{display:none}
</style></head><body>
<h2>Scan with WhatsApp &rarr; Linked Devices &rarr; Link a Device</h2>
<p class="muted">For your safety the QR is <b>not</b> shown until you ask for it —
each scan is a linking attempt, and too many in a row makes WhatsApp say
"couldn't link device, try again later". Click Generate only when you're
ready to scan, and stop as soon as you're paired.</p>
<button id="gen" onclick="start()">Generate QR code</button>
<div id="wrap">
  <div><img id="qr" alt="QR" width="320" height="320"></div>
  <p class="muted" id="status"></p>
  <button id="stop" onclick="stop()">Stop</button>
</div>
<script>
let active = false, generation = 0, lastCode = "", imageURL = null;
const statusEl = () => document.getElementById('status');
async function tick(id){
  if(!active || id !== generation) return;
  try {
    const code = (await (await fetch('/code', {cache:'no-store'})).text()).trim();
    if(!active || id !== generation) return;
    if(code === 'PAIRED') {
      active = false; statusEl().textContent = 'Already paired.';
      document.getElementById('qr').style.display = 'none'; return;
    }
    if(!code) statusEl().textContent = 'Waiting for the QR code...';
    else if(code !== lastCode) {
      const response = await fetch('/qr.png?t=' + Date.now(), {cache:'no-store'});
      if(!response.ok) throw new Error('QR image unavailable');
      const blob = await response.blob();
      if(!active || id !== generation) return;
      const url = URL.createObjectURL(blob);
      const img = document.getElementById('qr');
      if(imageURL) URL.revokeObjectURL(imageURL);
      imageURL = url; img.src = url; img.style.display = ''; lastCode = code;
      statusEl().textContent = 'Scan with WhatsApp; the image updates only when the code changes.';
    }
  } catch(e) { if(active && id === generation) statusEl().textContent = 'Waiting for QR image: ' + e.message; }
  if(active && id === generation) setTimeout(()=>tick(id), 1000);
}
async function start(){
  if(active) return;
  active = true; const id = ++generation; lastCode = '';
  document.getElementById('gen').disabled = true;
  document.getElementById('wrap').style.display = 'block';
  document.getElementById('qr').style.display = 'none';
  statusEl().textContent = 'Starting pairing...';
  try {
    const r = await fetch('/start', {method:'POST'}), result = await r.json();
    if(!result.success) throw new Error(result.message || 'Pairing could not start');
    tick(id);
  } catch(e) { active=false; document.getElementById('gen').disabled=false; statusEl().textContent=e.message; }
}
async function stop(){
  active = false; ++generation; lastCode='';
  document.getElementById('gen').disabled = true;
  try { const r = await fetch('/stop', {method:'POST'}); await r.json(); } catch(e) {}
  if(imageURL) URL.revokeObjectURL(imageURL); imageURL = null;
  document.getElementById('qr').removeAttribute('src');
  document.getElementById('wrap').style.display = 'none';
  document.getElementById('gen').disabled = false;
}
</script>
</body></html>"""

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, body, ctype):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
    def do_GET(self):
        if self.path == "/code":
            self._send(_latest["code"].encode(), "text/plain")
        elif self.path.startswith("/qr.png"):
            code = _latest["code"]
            if not code:
                self.send_response(404); self.end_headers(); return
            self._send(render_png(code), "image/png")
        else:
            self._send(PAGE.encode(), "text/html; charset=utf-8")

    def do_POST(self):
        if self.path == "/start":
            _latest["code"] = ""          # drop any stale code before pairing
            status, body = _bridge_post("/login")
            self._send(body, "application/json")
        elif self.path == "/stop":
            status, body = _bridge_post("/logout")
            _latest["code"] = ""
            self._send(body, "application/json")
        else:
            self._send(b'{"error":"not found"}', "application/json")

if __name__ == "__main__":
    threading.Thread(target=tail_logs, daemon=True).start()
    print(f"Open http://localhost:{PORT} in your browser")
    with socketserver.ThreadingTCPServer(("127.0.0.1", PORT), Handler) as httpd:
        httpd.serve_forever()
