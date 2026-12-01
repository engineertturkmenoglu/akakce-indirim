# -*- coding: utf-8 -*-
"""
Sayfadaki "Hızlı güncelle" / "Tam güncelleme" butonlari icin kucuk API (sadece Python standart kutuphanesi).
nginx /api/ yolunu buraya (127.0.0.1:8310) yonlendirir.

POST /api/guncelle?mod=hizli|tam  -> guncellemeyi arka planda baslatir
Sayfa sifresiz oldugu icin kotuye kullanima karsi bekleme sureleri var:
hizli en fazla 10 dakikada bir, tam en fazla 3 saatte bir baslatilabilir.
"""
import json
import os
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "akakce_indirim.py")
DATA = os.environ.get("AKAKCE_DATA", "/var/lib/akakce-indirim")
LOCK = os.path.join(DATA, "calisiyor.lock")
COOLDOWN = {"hizli": 10 * 60, "tam": 3 * 3600}
last_start = {"hizli": 0.0, "tam": 0.0}


def running():
    return os.path.exists(LOCK) and time.time() - os.path.getmtime(LOCK) < 45 * 60


class Handler(BaseHTTPRequestHandler):
    def reply(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path != "/api/guncelle":
            return self.reply(404, {"ok": False, "mesaj": "Bulunamadı"})
        mode = (parse_qs(u.query).get("mod") or ["hizli"])[0]
        if mode not in COOLDOWN:
            return self.reply(400, {"ok": False, "mesaj": "Geçersiz mod"})
        if running():
            return self.reply(200, {"ok": True, "mesaj": "Zaten güncelleniyor"})
        wait = COOLDOWN[mode] - (time.time() - last_start[mode])
        if wait > 0:
            dk = int(wait // 60) + 1
            return self.reply(429, {"ok": False, "mesaj": f"Az önce güncellendi, {dk} dk sonra tekrar deneyin"})
        last_start[mode] = time.time()
        subprocess.Popen([sys.executable, SCRIPT, "--" + mode], cwd=DATA, env=os.environ.copy(),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return self.reply(200, {"ok": True, "mesaj": "Başlatıldı"})

    def do_GET(self):
        self.reply(405, {"ok": False, "mesaj": "POST kullanın"})

    def log_message(self, fmt, *args):
        sys.stderr.write("api: " + (fmt % args) + "\n")


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("AKAKCE_API_PORT", "8310"))), Handler).serve_forever()
