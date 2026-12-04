import os, time, sqlite3, threading, subprocess, socket, ssl
from datetime import datetime, timezone
from urllib.parse import urlparse
from contextlib import contextmanager

import requests
from flask import Flask, render_template, request, redirect, url_for, session, flash, abort
from werkzeug.security import generate_password_hash, check_password_hash

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.environ.get("DB_PATH", os.path.join(DATA_DIR, "pymonitor.db"))
CHECK_INTERVAL = max(30, int(os.environ.get("CHECK_INTERVAL", "60")))
REQUEST_TIMEOUT = max(3, int(os.environ.get("REQUEST_TIMEOUT", "12")))
SECRET_KEY = os.environ.get("SECRET_KEY", "change-this-secret-key-before-production")

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

def now_ts():
    return int(time.time())

def fmt_ts(value):
    if not value:
        return "—"
    return datetime.fromtimestamp(int(value), timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")

@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
          id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS monitors(
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, target TEXT NOT NULL,
          kind TEXT NOT NULL DEFAULT 'http', interval INTEGER NOT NULL DEFAULT 60,
          enabled INTEGER NOT NULL DEFAULT 1, status TEXT NOT NULL DEFAULT 'pending',
          response_ms INTEGER, status_code INTEGER, last_check INTEGER, last_online INTEGER,
          last_offline INTEGER, created_at INTEGER NOT NULL, error TEXT
        );
        CREATE TABLE IF NOT EXISTS checks(
          id INTEGER PRIMARY KEY AUTOINCREMENT, monitor_id INTEGER NOT NULL,
          checked_at INTEGER NOT NULL, status TEXT NOT NULL, response_ms INTEGER,
          status_code INTEGER, error TEXT,
          FOREIGN KEY(monitor_id) REFERENCES monitors(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_checks_monitor_time ON checks(monitor_id, checked_at);
        CREATE TABLE IF NOT EXISTS incidents(
          id INTEGER PRIMARY KEY AUTOINCREMENT, monitor_id INTEGER NOT NULL,
          started_at INTEGER NOT NULL, ended_at INTEGER, duration INTEGER,
          reason TEXT, FOREIGN KEY(monitor_id) REFERENCES monitors(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_incidents_monitor_start ON incidents(monitor_id, started_at);
        """)
        if not c.execute("SELECT id FROM users LIMIT 1").fetchone():
            username = os.environ.get("ADMIN_USER", "admin")
            password = os.environ.get("ADMIN_PASSWORD", "ChangeMe123!")
            c.execute("INSERT INTO users(username,password_hash) VALUES(?,?)",
                      (username, generate_password_hash(password)))

init_db()

def send_telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat_id, "text": text}, timeout=8)
    except Exception:
        pass

def perform_check(row):
    started = time.monotonic()
    code, error = None, None
    try:
        kind, target = row["kind"], row["target"].strip()
        if kind in ("http", "https"):
            r = requests.get(target, timeout=REQUEST_TIMEOUT, allow_redirects=True,
                             headers={"User-Agent": "PyMonitor-Tech/2.0"})
            code = r.status_code
            ok = 200 <= code < 400
            if not ok:
                error = f"HTTP {code}"
        elif kind == "tcp":
            parsed = urlparse(target if "://" in target else "//" + target)
            host = parsed.hostname
            port = parsed.port or 80
            if not host:
                raise ValueError("Invalid host")
            with socket.create_connection((host, port), timeout=REQUEST_TIMEOUT):
                pass
            ok = True
        elif kind == "ping":
            host = target.replace("https://", "").replace("http://", "").split("/")[0]
            cmd = ["ping", "-c", "1", "-W", str(REQUEST_TIMEOUT), host]
            result = subprocess.run(cmd, capture_output=True, timeout=REQUEST_TIMEOUT + 2)
            ok = result.returncode == 0
            if not ok:
                error = "Ping failed"
        else:
            raise ValueError("Unsupported monitor type")
    except Exception as e:
        ok = False
        error = str(e)[:250]
    ms = round((time.monotonic() - started) * 1000, 1)
    return ("up" if ok else "down"), ms, code, error

def record_result(monitor_id, status, ms, code, error):
    ts = now_ts()
    notice = None
    with db() as c:
        old = c.execute("SELECT status,name,target FROM monitors WHERE id=?", (monitor_id,)).fetchone()
        if not old:
            return
        previous = old["status"]
        c.execute("""UPDATE monitors SET status=?,response_ms=?,status_code=?,last_check=?,error=? WHERE id=?""",
                  (status, ms, code, ts, error, monitor_id))
        c.execute("""INSERT INTO checks(monitor_id,checked_at,status,response_ms,status_code,error)
                     VALUES(?,?,?,?,?,?)""", (monitor_id, ts, status, ms, code, error))
        if status == "up" and previous != "up":
            c.execute("UPDATE monitors SET last_online=? WHERE id=?", (ts, monitor_id))
            open_incident = c.execute(
                "SELECT id,started_at FROM incidents WHERE monitor_id=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1",
                (monitor_id,)).fetchone()
            if open_incident:
                duration = max(0, ts - open_incident["started_at"])
                c.execute("UPDATE incidents SET ended_at=?,duration=? WHERE id=?",
                          (ts, duration, open_incident["id"]))
            notice = f"🟢 PyMonitor 恢复上线\n{old['name']}\n{old['target']}\n恢复时间：{fmt_ts(ts)}"
        elif status == "down" and previous != "down":
            c.execute("UPDATE monitors SET last_offline=? WHERE id=?", (ts, monitor_id))
            c.execute("INSERT INTO incidents(monitor_id,started_at,reason) VALUES(?,?,?)",
                      (monitor_id, ts, error or "Connection failed"))
            notice = f"🔴 PyMonitor 检测到离线\n{old['name']}\n{old['target']}\n离线时间：{fmt_ts(ts)}\n原因：{error or 'Connection failed'}"
    if notice:
        send_telegram(notice)

def monitor_loop():
    while True:
        try:
            ts = now_ts()
            with db() as c:
                rows = c.execute("""SELECT * FROM monitors WHERE enabled=1
                  AND (last_check IS NULL OR last_check <= ?) ORDER BY id""",
                  (ts - CHECK_INTERVAL,)).fetchall()
            for row in rows:
                try:
                    result = perform_check(row)
                    record_result(row["id"], *result)
                except Exception:
                    pass
        except Exception:
            pass
        time.sleep(5)

threading.Thread(target=monitor_loop, daemon=True, name="pymonitor-checker").start()

def login_required(fn):
    from functools import wraps
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("user_id"):
            return redirect(url_for("login", next=request.path))
        return fn(*args, **kwargs)
    return wrapper

@app.context_processor
def inject_globals():
    return {"check_interval": CHECK_INTERVAL, "current_year": datetime.now().year}

@app.route("/")
@login_required
def dashboard():
    with db() as c:
        monitors = c.execute("SELECT * FROM monitors ORDER BY id DESC").fetchall()
        counts = {
            "total": len(monitors),
            "up": sum(1 for m in monitors if m["status"] == "up" and m["enabled"]),
            "down": sum(1 for m in monitors if m["status"] == "down" and m["enabled"]),
            "paused": sum(1 for m in monitors if not m["enabled"])
        }
        incidents = c.execute("""SELECT i.*,m.name FROM incidents i JOIN monitors m ON m.id=i.monitor_id
                               ORDER BY i.started_at DESC LIMIT 8""").fetchall()
    return render_template("dashboard.html", monitors=monitors, counts=counts, incidents=incidents, fmt_ts=fmt_ts)

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        with db() as c:
            user = c.execute("SELECT * FROM users WHERE username=?", (request.form.get("username",""),)).fetchone()
        if user and check_password_hash(user["password_hash"], request.form.get("password","")):
            session.clear()
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            return redirect(request.args.get("next") or url_for("dashboard"))
        flash("用户名或密码不正确", "error")
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/monitors/add", methods=["POST"])
@login_required
def add_monitor():
    name = request.form.get("name","").strip()
    target = request.form.get("target","").strip()
    kind = request.form.get("kind","http")
    if not name or not target or kind not in ("http","https","tcp","ping"):
        flash("请填写有效的监控名称、地址和类型", "error")
        return redirect(url_for("dashboard"))
    if kind in ("http","https") and not target.startswith(("http://","https://")):
        target = ("https://" if kind == "https" else "http://") + target
    with db() as c:
        c.execute("INSERT INTO monitors(name,target,kind,interval,created_at) VALUES(?,?,?,?,?)",
                  (name, target, kind, CHECK_INTERVAL, now_ts()))
    flash("监控项目已添加，首次检测即将开始", "success")
    return redirect(url_for("dashboard"))

@app.route("/monitors/<int:mid>")
@login_required
def monitor_detail(mid):
    with db() as c:
        m = c.execute("SELECT * FROM monitors WHERE id=?", (mid,)).fetchone()
        if not m: abort(404)
        checks = c.execute("SELECT * FROM checks WHERE monitor_id=? ORDER BY checked_at DESC LIMIT 80", (mid,)).fetchall()
        incidents = c.execute("SELECT * FROM incidents WHERE monitor_id=? ORDER BY started_at DESC LIMIT 100", (mid,)).fetchall()
    return render_template("monitor_detail.html", monitor=m, checks=checks, incidents=incidents, fmt_ts=fmt_ts, now_ts=now_ts)

@app.route("/monitors/<int:mid>/toggle", methods=["POST"])
@login_required
def toggle_monitor(mid):
    with db() as c:
        c.execute("UPDATE monitors SET enabled=CASE enabled WHEN 1 THEN 0 ELSE 1 END WHERE id=?", (mid,))
    return redirect(request.referrer or url_for("dashboard"))

@app.route("/monitors/<int:mid>/delete", methods=["POST"])
@login_required
def delete_monitor(mid):
    with db() as c:
        c.execute("DELETE FROM monitors WHERE id=?", (mid,))
    flash("监控项目及其事件记录已删除", "success")
    return redirect(url_for("dashboard"))

@app.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    if request.method == "POST":
        old = request.form.get("old_password","")
        new = request.form.get("new_password","")
        if len(new) < 10:
            flash("新密码至少需要 10 个字符", "error")
        else:
            with db() as c:
                user = c.execute("SELECT * FROM users WHERE id=?", (session["user_id"],)).fetchone()
                if user and check_password_hash(user["password_hash"], old):
                    c.execute("UPDATE users SET password_hash=? WHERE id=?",
                              (generate_password_hash(new), session["user_id"]))
                    flash("密码修改成功", "success")
                else:
                    flash("当前密码不正确", "error")
    return render_template("settings.html")

@app.route("/status")
def public_status():
    with db() as c:
        monitors = c.execute("SELECT * FROM monitors WHERE enabled=1 ORDER BY id").fetchall()
    return render_template("status.html", monitors=monitors, fmt_ts=fmt_ts)

@app.route("/health")
def health():
    return {"status": "ok", "service": "PyMonitor-Tech", "time": now_ts()}

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "3000"))
    app.run(host="0.0.0.0", port=port, threaded=True)
