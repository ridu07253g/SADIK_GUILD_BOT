#BY RIDUU CODEX═══════════════════════════════════════════════════════════════
import base64
import collections
import json
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
# Render Persistent Disk থাকলে DATA_DIR=/var/data সেট করুন, নইলে BASE ব্যবহার হবে
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE)))
DATA_DIR.mkdir(parents=True, exist_ok=True)

ACC_FILE = DATA_DIR / "accounts.json"
PW_FILE = DATA_DIR / ".panel_password"

PORT = int(os.environ.get("PORT", "8000"))
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "").strip()
PANEL_USER = os.environ.get("PANEL_USER", "admin").strip() or "admin"
REQUIRE_AUTH_ON_RENDER = os.environ.get("REQUIRE_AUTH", "1").strip() not in ("0", "false", "no")

SELF_PING_ENABLED = os.environ.get("SELF_PING", "1").strip() not in ("0", "false", "no")
PING_INTERVAL = max(30, int(os.environ.get("PING_INTERVAL", "300")))  # ডিফল্ট ৫ মিনিট
AUTO_RESTART_ENABLED = os.environ.get("AUTO_RESTART", "1").strip() not in ("0", "false", "no")
AUTO_RESTART_INTERVAL = max(60, int(os.environ.get("AUTO_RESTART_INTERVAL", "600")))  # ডিফল্ট ১০ মিনিট

REGIONS = ["BD", "IND", "PK", "SG", "ID", "TH", "VN", "TW", "ME", "BR", "SAC", "CIS", "EU", "US", "LK"]
DEFAULT_ADMIN = "10914152209"
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07")

lock = threading.Lock()
proc = None
started_at = 0.0
last_auto_restart_at = 0.0
logs = collections.deque(maxlen=3000)
total = 0
PUBLIC_URL = ""


def add_log(line: str):
    global total
    with lock:
        logs.append(line)
        total += 1


def detect_public_url() -> str:
    for k in (
        "PUBLIC_URL",
        "RENDER_EXTERNAL_URL",
        "RAILWAY_STATIC_URL",
        "KOYEB_PUBLIC_DOMAIN",
    ):
        v = os.environ.get(k, "").strip()
        if v:
            return v if v.startswith("http://") or v.startswith("https://") else f"https://{v}"

    # Render অনেক সময় RENDER_SERVICE_NAME দেয়
    svc = os.environ.get("RENDER_SERVICE_NAME", "").strip()
    if svc:
        return f"https://{svc}.onrender.com"

    cs = os.environ.get("CODESPACE_NAME", "").strip()
    if cs:
        domain = os.environ.get("GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", "app.github.dev")
        return f"https://{cs}-{PORT}.{domain}"

    return f"http://localhost:{PORT}"


def is_render() -> bool:
    return bool(
        os.environ.get("RENDER")
        or os.environ.get("RENDER_SERVICE_ID")
        or os.environ.get("RENDER_EXTERNAL_URL")
    )


def load_acc() -> dict:
    # প্রথমে DATA_DIR/accounts.json, না থাকলে পুরনো BASE/accounts.json চেক করবে
    for p in (ACC_FILE, BASE / "accounts.json"):
        try:
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_acc(data: dict):
    ACC_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(ACC_FILE, 0o600)
    except Exception:
        pass


def ensure_password() -> str:
    global PANEL_PASSWORD
    if PANEL_PASSWORD:
        return PANEL_PASSWORD
    try:
        if PW_FILE.exists():
            PANEL_PASSWORD = PW_FILE.read_text(encoding="utf-8").strip()
    except Exception:
        PANEL_PASSWORD = ""
    if not PANEL_PASSWORD:
        PANEL_PASSWORD = secrets.token_urlsafe(10)
        try:
            PW_FILE.write_text(PANEL_PASSWORD, encoding="utf-8")
            os.chmod(PW_FILE, 0o600)
        except Exception:
            pass
    return PANEL_PASSWORD


def reader(p: subprocess.Popen):
    try:
        for raw in iter(p.stdout.readline, b""):
            s = raw.decode("utf-8", "replace").rstrip("\r\n")
            if "\x1b[H\x1b[2J" in s or "\x1b[2J" in s or "\x1b[3J" in s:
                with lock:
                    logs.clear()
            s = ANSI.sub("", s)
            if s.strip():
                add_log(s)
    finally:
        code = p.wait()
        add_log(f"⛔ বট বন্ধ হয়েছে (exit code: {code})")


def is_running() -> bool:
    return proc is not None and proc.poll() is None


def start_bot():
    global proc, started_at, last_auto_restart_at
    if is_running():
        return False, "বট আগে থেকেই চালু আছে"
    acc = load_acc()
    if not acc.get("uid") or not acc.get("password"):
        return False, "আগে Accounts পেজে UID ও Password Save করুন"

    bot_script = BASE / "bot_main.py"
    if not bot_script.exists():
        return False, "bot_main.py পাওয়া যায়নি"

    env = dict(
        os.environ,
        PYTHONUNBUFFERED="1",
        TERM="xterm",
        NAHID_REGION=acc.get("region") or "BD",
        NAHID_ADMIN_UID=acc.get("admin_uid") or DEFAULT_ADMIN,
        NAHID_BOT_UID=str(acc.get("uid")),
        NAHID_BOT_PASSWORD=str(acc.get("password")),
    )
    proc = subprocess.Popen(
        [sys.executable, "-u", str(bot_script)],
        cwd=str(BASE),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )
    now = time.time()
    started_at = now
    last_auto_restart_at = now
    add_log("▶ বট চালু করা হচ্ছে...")
    threading.Thread(target=reader, args=(proc,), daemon=True).start()
    return True, "চালু হচ্ছে"


def stop_bot(force: bool = False):
    global proc
    if not is_running():
        return False, "বট চালু নেই"
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL if force else signal.SIGTERM)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    return True, "বন্ধ করা হয়েছে"


def _resolve_ping_targets() -> list[str]:
    raw = (os.environ.get("PING_URL") or "").strip()
    if raw:
        urls = [u.strip() for u in raw.split(",") if u.strip()]
    elif PUBLIC_URL and not PUBLIC_URL.startswith(("http://localhost", "http://127.0.0.1")):
        urls = [f"{PUBLIC_URL.rstrip('/')}/health"]
    else:
        urls = [f"http://127.0.0.1:{PORT}/health"]
    return urls


def _self_ping_loop():
    if not SELF_PING_ENABLED:
        return
    time.sleep(10)
    while True:
        targets = _resolve_ping_targets()
        for url in targets:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "RIDUU-SelfPing/1.0"})
                with urllib.request.urlopen(req, timeout=15) as resp:
                    add_log(f"🔁 Self-ping {url} -> {resp.status}")
            except Exception as e:
                add_log(f"⚠️ Self-ping failed ({url}): {e}")
        time.sleep(PING_INTERVAL)


def _auto_restart_loop():
    if not AUTO_RESTART_ENABLED:
        return
    while True:
        time.sleep(15)
        if not is_running():
            continue
        elapsed = time.time() - (last_auto_restart_at or started_at)
        if elapsed >= AUTO_RESTART_INTERVAL:
            add_log(f"🔄 Auto-restart: {AUTO_RESTART_INTERVAL}s পূর্ণ হয়েছে, বট রিস্টার্ট হচ্ছে...")
            stop_bot(False)
            time.sleep(1.5)
            start_bot()


def load_html() -> str:
    panel_file = BASE / "panel.html"
    if panel_file.exists():
        return panel_file.read_text(encoding="utf-8")
    return "<h1>RIDUU TCP PANEL</h1><p>panel.html পাওয়া যায়নি।</p>"


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _auth_required(self) -> bool:
        if PANEL_PASSWORD:
            return True
        if is_render() and REQUIRE_AUTH_ON_RENDER:
            ensure_password()
            return True
        return False

    def _auth(self) -> bool:
        if not self._auth_required():
            return True
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Basic "):
            try:
                decoded = base64.b64decode(auth_header.split(" ", 1)[1]).decode("utf-8", "replace")
                user, _, pw = decoded.partition(":")
                if user == PANEL_USER and pw == PANEL_PASSWORD:
                    return True
            except Exception:
                pass
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="Nahid H4cks PANEL"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        return False

    def _json(self, obj, code: int = 200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/health", "/healthz"):
            return self._json({
                "ok": True,
                "running": is_running(),
                "public_url": PUBLIC_URL,
                "self_ping": SELF_PING_ENABLED,
                "ping_interval": PING_INTERVAL,
                "auto_restart": AUTO_RESTART_ENABLED,
                "auto_restart_interval": AUTO_RESTART_INTERVAL,
            })
        if not self._auth():
            return

        if u.path == "/":
            b = load_html().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(b)

        elif u.path == "/api/status":
            a = load_acc()
            self._json({
                "running": is_running(),
                "uptime": int(time.time() - started_at) if is_running() else 0,
                "nickname": a.get("nickname", ""),
                "uid": a.get("uid", ""),
                "region": a.get("region") or "BD",
                "admin_uid": a.get("admin_uid") or DEFAULT_ADMIN,
                "regions": REGIONS,
                "public_url": PUBLIC_URL,
                "api_base": f"{PUBLIC_URL}/api",
                "has_password": bool(a.get("password")),
                "auth_enabled": self._auth_required(),
                "panel_user": PANEL_USER,
                "self_ping": SELF_PING_ENABLED,
                "auto_restart": AUTO_RESTART_ENABLED,
                "auto_restart_interval": AUTO_RESTART_INTERVAL,
            })

        elif u.path == "/api/logs":
            since = int(parse_qs(u.query).get("since", ["0"])[0] or "0")
            with lock:
                first = total - len(logs)
                start = max(since, first)
                out = list(logs)[start - first:]
                self._json({"lines": out, "next": total, "reset": since > total})

        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if not self._auth():
            return
        n = int(self.headers.get("Content-Length", 0) or 0)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            data = {}

        p = urlparse(self.path).path
        if p == "/api/start":
            ok, m = start_bot()
            self._json({"ok": ok, "msg": m, "running": is_running()})
        elif p == "/api/stop":
            ok, m = stop_bot(False)
            self._json({"ok": ok, "msg": m, "running": is_running()})
        elif p == "/api/kill":
            ok, m = stop_bot(True)
            self._json({"ok": ok, "msg": m, "running": is_running()})
        elif p == "/api/restart":
            stop_bot(False)
            time.sleep(1)
            ok, m = start_bot()
            self._json({"ok": ok, "msg": m, "running": is_running()})
        elif p == "/api/clear":
            with lock:
                logs.clear()
            self._json({"ok": True, "msg": "পরিষ্কার"})
        elif p == "/api/account":
            uid = str(data.get("uid", "")).strip()
            pw = str(data.get("password", "")).strip()
            old = load_acc()
            if not pw:
                pw = old.get("password", "")
            if not uid.isdigit() or not pw:
                return self._json({"ok": False, "msg": "সঠিক UID (শুধু সংখ্যা) ও Password দিন"})
            region = str(data.get("region", "BD")).strip().upper()
            if region not in REGIONS:
                return self._json({"ok": False, "msg": "সঠিক Region সিলেক্ট করুন"})
            admin_uid = str(data.get("admin_uid", "")).strip() or DEFAULT_ADMIN
            if not admin_uid.isdigit():
                return self._json({"ok": False, "msg": "Admin UID শুধু সংখ্যা হতে হবে"})

            save_acc({
                "nickname": str(data.get("nickname", "")).strip()[:30],
                "uid": uid,
                "password": pw,
                "region": region,
                "admin_uid": admin_uid,
            })
            self._json({"ok": True, "msg": "✅ সেভ হয়েছে — এখন Control Panel এ গিয়ে Start চাপুন"})
        else:
            self.send_response(404)
            self.end_headers()


if __name__ == "__main__":
    PUBLIC_URL = detect_public_url()
    if is_render() and REQUIRE_AUTH_ON_RENDER:
        ensure_password()

    threading.Thread(target=_self_ping_loop, daemon=True).start()
    threading.Thread(target=_auto_restart_loop, daemon=True).start()

    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    print("=" * 55)
    print("🤖 riduu চালু হয়েছে")
    print("=" * 55)
    print(f"🌐 Render / Panel URL : {PUBLIC_URL}")
    print(f"🩺 Health URL         : {PUBLIC_URL}/health")
    print(f"🔌 API Base URL       : {PUBLIC_URL}/api")
    if PANEL_PASSWORD:
        print(f"🔐 Login              : user={PANEL_USER} | pass={PANEL_PASSWORD}")
    print(f"🔁 Self-Ping          : {'ON' if SELF_PING_ENABLED else 'OFF'} ({PING_INTERVAL}s)")
    print(f"🔄 Auto-Restart       : {'ON' if AUTO_RESTART_ENABLED else 'OFF'} ({AUTO_RESTART_INTERVAL}s)")
    print("📌 Accounts → SAVE → Start")
    print(f"💾 Data Dir           : {DATA_DIR}")
    print("=" * 55)

    def _graceful_exit(signum, frame):
        stop_bot(True)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _graceful_exit)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        stop_bot(True)
        print("\nপ্যানেল বন্ধ।")
