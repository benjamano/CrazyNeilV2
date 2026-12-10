#!/usr/bin/env python3
"""Tiny LAN-only HTTP endpoint exposing the Minecraft overworld weather.

Reads world/data/minecraft/weather.dat (gzipped NBT, 26.x layout) on each
request. The file is rewritten on every autosave (every 5 min), so values
can lag by up to that long.

GET /weather -> {"weather": "clear|rain|thunder", "raining": bool,
                 "thundering": bool, "changes_in_s": int|null, "saved_at": unix}
"""
import gzip, io, json, os, struct
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WEATHER_FILE = os.environ.get("MC_WEATHER_FILE", "/opt/minecraft/server/world/data/minecraft/weather.dat")
PORT = int(os.environ.get("MC_WEATHER_PORT", "8101"))


def _read_tag(f, t):
    def u(fmt):
        return struct.unpack(">" + fmt, f.read(struct.calcsize(">" + fmt)))[0]
    if t == 1: return u("b")
    if t == 2: return u("h")
    if t == 3: return u("i")
    if t == 4: return u("q")
    if t == 5: return u("f")
    if t == 6: return u("d")
    if t == 7: f.read(u("i")); return None
    if t == 8: return f.read(u("H")).decode()
    if t == 9:
        et = u("b"); n = u("i")
        return [_read_tag(f, et) for _ in range(n)]
    if t == 10:
        d = {}
        while True:
            tt = u("b")
            if tt == 0: return d
            k = f.read(u("H")).decode()
            d[k] = _read_tag(f, tt)
    if t == 11: f.read(4 * u("i")); return None
    if t == 12: f.read(8 * u("i")); return None
    raise ValueError(f"unknown NBT tag {t}")


def read_weather() -> dict:
    with open(WEATHER_FILE, "rb") as fh:
        raw = gzip.decompress(fh.read())
        saved_at = int(os.fstat(fh.fileno()).st_mtime)
    f = io.BytesIO(raw)
    root_type = f.read(1)[0]
    f.read(struct.unpack(">H", f.read(2))[0])  # root name
    data = _read_tag(f, root_type).get("data", {})

    raining = bool(data.get("raining", 0))
    thundering = bool(data.get("thundering", 0)) and raining
    clear_time = data.get("clear_weather_time", 0)
    rain_time = data.get("rain_time", 0)
    if clear_time > 0 and not raining:
        ticks = clear_time  # /weather clear <duration> was used
    else:
        ticks = rain_time  # ticks until rain starts (clear) or stops (raining)

    return {
        "weather": "thunder" if thundering else "rain" if raining else "clear",
        "raining": raining,
        "thundering": thundering,
        "changes_in_s": ticks // 20 if ticks > 0 else None,
        "saved_at": saved_at,
    }


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.rstrip("/") != "/weather":
            self.send_error(404)
            return
        try:
            body, code = json.dumps(read_weather()).encode(), 200
        except Exception as e:
            body, code = json.dumps({"error": str(e)}).encode(), 500
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # keep the journal quiet


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
