"""Share the bird board with other screens on your home network.

Run this on the PC that runs BirdNET-Go. It serves the board at
    http://<this PC's address>:8099/
so a Mac mini (or any other browser on your Wi-Fi) can show the same
live board. Each visit gets a freshly built page, and the page asks
/api/today every few seconds, so a newly heard bird appears (with an
animation) within moments. It serves only: the board, today's bird list
(/api/today), the bird pictures (/cutouts/<name>.png), the bird calls
(/sounds/<genus-species>.mp3) and the small home-screen icon for iPhones.
No folders, no other files.

It also knows whether BirdNET-Go (the microphone) is running: /api/listen
says so, and a page this server hands out can switch it on or off with a
POST there (the "Listening" button on the board).

Fixing wrong birds, from any screen at home: a bird's card lists today's
recordings of it (/api/heard, with the clips BirdNET-Go saved, /clips/...).
Marking one "Not this bird" (POST /api/review) records it as a false positive
in BirdNET-Go's own database, exactly as BirdNET-Go's review button does, so it
comes off the board and out of BirdNET-Go's counts; Undo puts it back as it
was. "Never show" (POST /api/hide) adds the bird to ignore-species.txt.
If the live part ever fails it falls back to the board-live.html that the
15-minute refresh builds. Standard library only.

The addresses to type on the other screen are saved in board-address.txt.
"""

import http.server
import json
import sqlite3
import urllib.parse
from datetime import datetime, timezone
import os
import re
import socket
import subprocess
import sys
import threading
import time
import importlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import board_settings
PORT = int(os.environ.get("BIRDBOARD_PORT") or board_settings.S["port"])
CUTOUTS = os.path.join(HERE, "cutouts")
BOARD = os.path.join(HERE, "board-live.html")
sys.path.insert(0, HERE)
try:
    import build_live_board as B
    B_ERROR = None
except Exception as exc:          # the saved page still gets served
    B = None
    B_ERROR = str(exc)

_lock = threading.Lock()
_cache = {"api": (0.0, None), "page": (0.0, None)}
_db = {"path": os.environ.get("BIRDBOARD_DB") or None, "tried": 0.0}
CUT_NAME = re.compile(r"^/cutouts/([a-z0-9]+)\.png$")
SND_NAME = re.compile(r"^/sounds/((?:voice/[a-z_-]+)|[a-z-]+)\.mp3$")
SOUNDS = os.path.join(HERE, "sounds")
CLIP_NAME = re.compile(r"^/clips/(\d{4}/\d{2}/[A-Za-z0-9_.-]+\.(wav|mp3|flac|m4a|aac|opus))$")
CLIP_TYPES = {"wav": "audio/wav", "mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4",
              "aac": "audio/aac", "opus": "audio/ogg"}
UNDO_FILE = os.path.join(HERE, "review-undo.json")
IGNORE_FILE = os.path.join(HERE, "ignore-species.txt")


def db_path():
    """birdnet.db, found once and remembered (looked for again every minute)."""
    if _db["path"] and os.path.exists(_db["path"]):
        return _db["path"]
    if B is None or time.time() - _db["tried"] < 60:
        return None
    _db["tried"] = time.time()
    try:
        found = B.find_db(None, deep=False)[0]
    except Exception:
        found = None
    _db["path"] = found
    return found


_src = {"stamp": None}
SRC_FILES = ("build_live_board.py", "plates.json", "facts.json", "settings.ini", "board_settings.py")


def reload_if_changed():
    """Pick up edits to the builder, plates and facts without a server restart.

    When any of those files is saved, the builder module is re-read. If the
    new code fails to load, the old one keeps running and the error is logged.
    """
    global B, B_ERROR
    stamp = 0.0
    for name in SRC_FILES:
        try:
            stamp = max(stamp, os.path.getmtime(os.path.join(HERE, name)))
        except OSError:
            pass
    if stamp == 0.0 or stamp == _src["stamp"]:
        return
    _src["stamp"] = stamp
    try:
        if B is None:
            import build_live_board as B
        else:
            B = importlib.reload(B)
        B_ERROR = None
        _cache["api"] = (0.0, _cache["api"][1])   # rebuild on the next request
        _cache["page"] = (0.0, _cache["page"][1])
        print("builder reloaded", flush=True)
    except Exception as exc:
        B_ERROR = str(exc)
        print("builder reload failed, keeping the old one: %s" % exc, flush=True)


def fresh(kind, max_age, build):
    """build() at most every max_age seconds; on any failure, the last good result."""
    with _lock:
        reload_if_changed()
        stamp, body = _cache[kind]
        if body is not None and time.time() - stamp < max_age:
            return body
        try:
            path = db_path()
            if path is None:
                return body
            body = build(path)
        except (Exception, SystemExit):
            return body
        _cache[kind] = (time.time(), body)
        return body


def api_body():
    data = fresh("api", 3, lambda path: B.live_payload(path, HERE, CUTOUTS))
    if data is None:
        return None
    data = dict(data)
    data["listen"] = listen_status()
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


# ---- Listening: BirdNET-Go on or off ------------------------------------
BIRDNET_PORT = board_settings.S["birdnet_port"]               # "port" under "webserver:" in BirdNET-Go's config.yaml
NO_WINDOW = 0x08000000             # Windows: start without a console window
NEW_GROUP = 0x00000200
LISTEN_FILE = os.path.join(HERE, "listen-state.json")
_listen = {"t": 0.0, "running": False, "up": False, "state": None, "since": None,
           "proc": None, "changed": 0.0}
_listen_lock = threading.Lock()


def _settings():
    try:
        return importlib.reload(board_settings).S
    except Exception:
        return board_settings.S


def birdnet_folder():
    if board_settings.S.get("birdnet_folder"):
        return board_settings.S["birdnet_folder"]
    path = db_path()
    if path:
        return os.path.dirname(path)
    return os.path.normpath(os.path.join(HERE, "..", "Birdnet"))


def port_up(port, timeout=0.3):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def birdnet_running():
    fake = os.environ.get("BIRDBOARD_FAKE_BIRDNET")
    if fake:                       # for testing away from Windows
        p = _listen["proc"]
        return bool(p and p.poll() is None)
    if os.name != "nt":                    # Linux / Pi: on means its web page answers
        return port_up(int(os.environ.get("BIRDBOARD_BIRDNET_PORT", BIRDNET_PORT)))
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq birdnet-go.exe", "/NH", "/FO", "CSV"],
                             capture_output=True, text=True, timeout=8, creationflags=NO_WINDOW).stdout
        return "birdnet-go.exe" in out.lower()
    except Exception:
        return port_up(BIRDNET_PORT)


def _load_since():
    try:
        with open(LISTEN_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        return saved.get("state"), saved.get("since")
    except (OSError, ValueError, AttributeError):
        return None, None


def listen_status(fresh_check=False):
    """{"state": "on" | "starting" | "off", "since": epoch, "control": true}"""
    with _listen_lock:
        now = time.time()
        if fresh_check or now - _listen["t"] > 4:
            running = birdnet_running()
            port = int(os.environ.get("BIRDBOARD_BIRDNET_PORT", BIRDNET_PORT))
            up = running and port_up(port)
            _listen.update(t=now, running=running, up=up)
        state = "off" if not _listen["running"] else ("on" if _listen["up"] else "starting")
        settled = "on" if state == "on" else ("off" if state == "off" else None)
        if settled and settled != _listen["state"]:
            saved_state, saved_since = _load_since()
            if _listen["state"] is None and saved_state == settled and saved_since:
                _listen["since"] = saved_since        # same as before the server restarted
            else:
                _listen["since"] = int(now)
                try:
                    with open(LISTEN_FILE, "w", encoding="utf-8") as f:
                        json.dump({"state": settled, "since": int(now)}, f)
                except OSError:
                    pass
            _listen["state"] = settled
        return {"state": state, "since": _listen["since"], "control": True}


def set_listening(on):
    """Start or stop BirdNET-Go. Returns the new status."""
    with _listen_lock:
        if time.time() - _listen["changed"] < 3:
            pass                                       # a double tap: just report
        elif on and not birdnet_running():
            fake = os.environ.get("BIRDBOARD_FAKE_BIRDNET")
            if fake:
                _listen["proc"] = subprocess.Popen(fake.split(), stdout=subprocess.DEVNULL,
                                                   stderr=subprocess.DEVNULL)
            elif os.name != "nt":
                cmd = _settings().get("start_cmd")
                if not cmd:
                    raise RuntimeError("set start_command in settings.ini to switch BirdNET-Go on from the board")
                subprocess.Popen(cmd, shell=True, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                folder = birdnet_folder()
                exe = os.path.join(folder, "birdnet-go.exe")
                if not os.path.exists(exe):
                    raise RuntimeError("birdnet-go.exe not found in %s" % folder)
                subprocess.Popen([exe, "realtime"], cwd=folder, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 close_fds=True, creationflags=NO_WINDOW | NEW_GROUP)
            _listen["changed"] = time.time()
        elif not on:
            fake = os.environ.get("BIRDBOARD_FAKE_BIRDNET")
            if fake:
                p = _listen["proc"]
                if p and p.poll() is None:
                    p.terminate()
                    p.wait(5)
            elif os.name != "nt":
                cmd = _settings().get("stop_cmd")
                if not cmd:
                    raise RuntimeError("set stop_command in settings.ini to switch BirdNET-Go off from the board")
                subprocess.run(cmd, shell=True, capture_output=True, timeout=30)
            elif os.name == "nt":
                subprocess.run(["taskkill", "/IM", "birdnet-go.exe", "/F"], capture_output=True,
                               timeout=15, creationflags=NO_WINDOW)
            _listen["changed"] = time.time()
        _listen["t"] = 0.0
    time.sleep(0.4)
    return listen_status(fresh_check=True)


# ---- Fixing wrong birds ----------------------------------------------------
def _today_local():
    return B.to_eastern(datetime.now(timezone.utc)).date()


def heard_list(sci):
    """Today's recordings of one species, newest first."""
    path = db_path()
    if path is None or B is None:
        return None
    con = sqlite3.connect(path, timeout=10)
    try:
        cur = con.cursor()
        cur.execute("PRAGMA query_only = ON")
        tables = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        review = "detection_reviews" in tables
        since = int(time.time()) - 36 * 3600
        rows = cur.execute(
            "SELECT d.id, d.detected_at, d.confidence, d.clip_name, %s FROM detections d "
            "JOIN labels l ON l.id = d.label_id WHERE lower(l.scientific_name) = lower(?) "
            "AND d.detected_at >= ? ORDER BY d.detected_at DESC"
            % ("(SELECT verified FROM detection_reviews r WHERE r.detection_id = d.id)" if review else "NULL"),
            (sci.strip(), since)).fetchall()
    finally:
        con.close()
    today, clips, out = _today_local(), os.path.join(birdnet_folder(), "clips"), []
    for did, when, conf, clip, verified in rows:
        local = B.to_eastern(datetime.fromtimestamp(int(when), timezone.utc))
        if local.date() != today:
            continue
        url = None
        if clip and CLIP_NAME.match("/clips/" + clip.replace("\\", "/")):
            if os.path.exists(os.path.join(clips, clip)):
                url = "/clips/" + clip.replace("\\", "/")
        out.append({"id": did, "at": B.fmt_time(local), "conf": round(float(conf or 0) * 100),
                    "clip": url, "wrong": "false" in str(verified or "").lower()})
    return out


def _load_undo():
    try:
        with open(UNDO_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def set_review(ids, wrong):
    """Mark detections as not this bird (or undo that) in BirdNET-Go's database."""
    path = db_path()
    if path is None:
        raise RuntimeError("birdnet.db not found")
    undo = _load_undo()
    stamp = datetime.now().astimezone().isoformat(sep=" ", timespec="microseconds")
    con = sqlite3.connect(path, timeout=15)
    try:
        con.execute("PRAGMA busy_timeout = 15000")
        with con:
            for did in ids:
                row = con.execute("SELECT verified FROM detection_reviews WHERE detection_id = ?",
                                  (did,)).fetchone()
                before = row[0] if row else None
                if wrong:
                    if str(did) not in undo:
                        undo[str(did)] = before          # how it was, for Undo
                    if row:
                        con.execute("UPDATE detection_reviews SET verified = 'false_positive', "
                                    "updated_at = ? WHERE detection_id = ?", (stamp, did))
                    else:
                        con.execute("INSERT INTO detection_reviews (detection_id, verified, created_at, "
                                    "updated_at) VALUES (?, 'false_positive', ?, ?)", (did, stamp, stamp))
                else:
                    if str(did) in undo:
                        prev = undo.pop(str(did))
                        if prev is None:
                            con.execute("DELETE FROM detection_reviews WHERE detection_id = ?", (did,))
                        else:
                            con.execute("UPDATE detection_reviews SET verified = ?, updated_at = ? "
                                        "WHERE detection_id = ?", (prev, stamp, did))
                    elif row:
                        con.execute("UPDATE detection_reviews SET verified = 'correct', updated_at = ? "
                                    "WHERE detection_id = ?", (stamp, did))
    finally:
        con.close()
    try:
        with open(UNDO_FILE, "w", encoding="utf-8") as f:
            json.dump(undo, f)
    except OSError:
        pass
    forget_cache()


def hide_species(name):
    """Add a bird to ignore-species.txt (it stays off the board from now on)."""
    name = " ".join(str(name).split())[:80]
    if not name or not re.match(r"^[A-Za-z][A-Za-z '’.-]*$", name):
        raise ValueError("not a bird name")
    try:
        with open(IGNORE_FILE, encoding="utf-8") as f:
            have = f.read()
    except OSError:
        have = ""
    if not any(line.split("#", 1)[0].strip().lower() == name.lower() for line in have.splitlines()):
        with open(IGNORE_FILE, "a", encoding="utf-8") as f:
            if have and not have.endswith("\n"):
                f.write("\n")
            f.write("%-28s # hidden from the board, %s\n" % (name, datetime.now().strftime("%b %d %Y")))
    forget_cache()


def forget_cache():
    with _lock:
        for k in _cache:
            stamp, body = _cache[k]
            _cache[k] = (0.0, body)


def page_body():
    return fresh("page", 15, lambda path: B.page_now(path, HERE, CUTOUTS).encode("utf-8"))
ICON = os.path.join(HERE, "apple-touch-icon.png")   # the iPhone home-screen icon
ADDRESS_FILE = os.path.join(HERE, "board-address.txt")

WAITING = (b"<!DOCTYPE html><meta charset='utf-8'>"
           b"<meta name='viewport' content='width=device-width,initial-scale=1'>"
           b"<meta http-equiv='refresh' content='20'><title>Birds heard today</title>"
           b"<body style='margin:0;height:100vh;display:grid;place-content:center;"
           b"font:20px system-ui;background:#faf8f2;color:#666c70'>"
           b"<p>The board is being built. This page will refresh by itself.</p>")



def waiting_page():
    """What a screen shows before the board can be built: say why, and how to fix it."""
    import html as _html
    if B is None:
        msg = ("<p><b>The board's code didn't load.</b></p><p>%s</p>"
               "<p>Check that every file from the download is in this folder.</p>" % _html.escape(B_ERROR or ""))
    elif db_path() is None and not _db.get("path"):
        try:
            places = B.find_db(None, deep=False)[1]
        except Exception:
            places = []
        items = "".join("<li>%s</li>" % _html.escape(p) for p in places[:12])
        msg = ("<p><b>Waiting for BirdNET-Go.</b></p>"
               "<p>The board can't find BirdNET-Go's bird list (a file called <code>birdnet.db</code>) yet.</p>"
               "<ul style='text-align:left;line-height:1.5'>"
               "<li>Is BirdNET-Go installed, and has it been running for a minute or two?</li>"
               "<li>If BirdNET-Go keeps its files somewhere else, open <code>settings.ini</code> in this folder "
               "and put that folder after <code>folder =</code> under <code>[birdnet]</code>.</li></ul>"
               "<p>This page checks again every 20 seconds.</p>"
               "<details style='font-size:14px;text-align:left'><summary>Places checked</summary><ul>%s</ul></details>"
               % items)
    else:
        msg = "<p>The board is being built. This page will refresh by itself.</p>"
    return (b"<!DOCTYPE html><meta charset='utf-8'>"
            b"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            b"<meta http-equiv='refresh' content='20'><title>Birds heard today</title>"
            b"<body style='margin:0;min-height:100vh;display:grid;place-content:center;padding:24px 16px;box-sizing:border-box;"
            b"font:18px/1.45 system-ui,sans-serif;background:#faf8f2;color:#4a5054'>"
            b"<div style='max-width:560px'>" + msg.encode("utf-8") + b"</div>")


def lan_addresses():
    """Addresses other devices can use to reach this PC."""
    found = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))     # sends nothing; picks the Wi-Fi/LAN adapter
        found.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith(("127.", "169.254.")) and ip not in found:
                found.append(ip)
    except OSError:
        pass
    return [ip for ip in found if not ip.startswith(("127.", "0."))]


def write_address_file():
    name = socket.gethostname()
    lines = ["Type ONE of these into the browser on the other screen",
             "(the first usually works best):", ""]
    for ip in lan_addresses():
        lines.append("  http://%s:%d/" % (ip, PORT))
    lines.append("  http://%s.local:%d/" % (name, PORT))
    lines.append("  http://%s:%d/" % (name, PORT))
    lines += ["", "Both screens must be on the same home network, and this PC must",
              "be awake. If the address with numbers stops working one day,",
              "your router gave the PC a new number: open this file again."]
    try:
        with open(ADDRESS_FILE, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError:
        pass
    return lines


class Handler(http.server.BaseHTTPRequestHandler):
    def version_string(self):
        return "BirdBoard"

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", head=False,
              cache="no-store", cors=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        if cors:      # lets the board page opened straight from a file ask this server
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except OSError:
                pass

    def _serve(self, head):
        path = self.path.split("?", 1)[0].split("#", 1)[0]
        if path in ("/", "/index.html", "/board-live.html"):
            data = page_body() if B is not None else None
            if data is None:
                try:
                    with open(BOARD, "rb") as f:
                        data = f.read()
                except OSError:
                    data = waiting_page()
            self._send(200, data, head=head)
        elif path == "/api/listen":
            self._send(200, json.dumps(listen_status()).encode("utf-8"), "application/json",
                       head=head, cors=True)
        elif path == "/api/today":
            data = api_body() if B is not None else None
            if data is None:
                self._send(503, b"{}", "application/json", head=head, cors=True)
            else:
                self._send(200, data, "application/json; charset=utf-8", head=head, cors=True)
        elif CUT_NAME.match(path):
            try:
                with open(os.path.join(CUTOUTS, CUT_NAME.match(path).group(1) + ".png"), "rb") as f:
                    self._send(200, f.read(), "image/png", head=head,
                               cache="max-age=300", cors=True)
            except OSError:
                self._send(404, b"Not found", "text/plain; charset=utf-8", head=head)
        elif SND_NAME.match(path):
            self._sound(os.path.join(SOUNDS, SND_NAME.match(path).group(1) + ".mp3"), head)
        elif CLIP_NAME.match(path):
            m = CLIP_NAME.match(path)
            self._sound(os.path.join(birdnet_folder(), "clips", *m.group(1).split("/")), head,
                        CLIP_TYPES.get(m.group(2), "application/octet-stream"))
        elif path == "/api/heard":
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            sci = (q.get("sci") or [""])[0]
            try:
                items = heard_list(sci) if sci else []
            except Exception as exc:
                self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json", head=head)
                return
            if items is None:
                self._send(503, b"{}", "application/json", head=head)
            else:
                self._send(200, json.dumps({"sci": sci, "items": items}).encode("utf-8"),
                           "application/json; charset=utf-8", head=head)
        elif path in ("/apple-touch-icon.png", "/apple-touch-icon-precomposed.png"):
            try:
                with open(ICON, "rb") as f:
                    self._send(200, f.read(), "image/png", head=head)
            except OSError:
                self._send(404, b"Not found", "text/plain; charset=utf-8", head=head)
        elif path == "/favicon.ico":
            self._send(204, head=head)
        else:
            self._send(404, b"Not found", "text/plain; charset=utf-8", head=head)

    def _sound(self, fname, head, ctype="audio/mpeg"):
        """An audio file, with byte ranges: iPhones will not play audio without them."""
        try:
            with open(fname, "rb") as f:
                data = f.read()
        except OSError:
            self._send(404, b"Not found", "text/plain; charset=utf-8", head=head)
            return
        total = len(data)
        m = re.match(r"^bytes=(\d*)-(\d*)$", self.headers.get("Range", "").strip())
        if not m or (not m.group(1) and not m.group(2)):
            self.send_response(200)
            body = data
        else:
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), total - 1) if m.group(2) else total - 1
            else:
                start, end = max(0, total - int(m.group(2))), total - 1
            if start >= total or start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % total)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=3600")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except OSError:
                pass

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path not in ("/api/listen", "/api/review", "/api/hide"):
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        # Only the board's own pages send this header; a page on another site cannot
        # (the browser would have to ask first, and this server never says yes).
        if self.headers.get("X-Bird-Station") != "1":
            self._send(403, b"{}", "application/json")
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            want = json.loads(self.rfile.read(min(n, 20000)).decode("utf-8") or "{}")
            if path == "/api/review":
                ids = [int(i) for i in (want.get("ids") or [])][:1000]
                set_review(ids, bool(want.get("wrong")))
                self._send(200, json.dumps({"ok": True, "ids": ids}).encode("utf-8"), "application/json")
                return
            if path == "/api/hide":
                hide_species(want.get("name") or "")
                self._send(200, b'{"ok": true}', "application/json")
                return
            status = set_listening(bool(want.get("on")))
            self._send(200, json.dumps(status).encode("utf-8"), "application/json")
        except Exception as exc:
            self._send(500, json.dumps({"error": str(exc)}).encode("utf-8"), "application/json")

    def do_GET(self):
        self._serve(False)

    def do_HEAD(self):
        self._serve(True)

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    # Windows: off, so a second copy can't share the port. Linux/Mac: on, so a restart can
    # take the port straight back (there it never lets two copies listen at once).
    allow_reuse_address = os.name != "nt"
    daemon_threads = True


def main():
    try:
        server = Server(("0.0.0.0", PORT), Handler)
    except OSError as err:
        print("Could not start on port %d (%s). It is probably already running." % (PORT, err))
        return 1
    print("\n".join(write_address_file()))
    print("\nLive updates: %s" % ("on" if B is not None else "off (%s)" % B_ERROR))
    sys.stdout.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
