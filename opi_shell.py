#!/usr/bin/env python3
"""Password-protected root shell over Telegram, used by opi_bot.py (/usr/local/bin/opi_shell.py).

Setup:  sudo python3 /usr/local/bin/opi_shell.py --set-password   (separate from SSH/root password)
Hooked into opi_bot.py with:  `import opi_shell`  and, in the message loop before the command
handlers,  `if opi_shell.handle(m, send, api): continue`.

Telegram:  /login -> asks password (message auto-deleted) -> any normal message runs as root
           /kill stops the running command, /logout closes. 10 min idle -> auto logout.
           3 wrong passwords -> locked 15 min. Commands logged to /var/log/opi-bot-shell.log.
"""
import os, sys, time, hmac, html, shlex, getpass, hashlib, secrets, signal, threading, subprocess

HASH_FILE = "/etc/opi-bot-shell.hash"
LOG_FILE = "/var/log/opi-bot-shell.log"
IDLE_TIMEOUT = 600        # auto logout after 10 min idle
PW_WINDOW = 120           # seconds to type the password after /login
MAX_TRIES = 3
LOCK_SECONDS = 900        # 15 min lock after 3 wrong passwords
CMD_TIMEOUT = 300         # a command is killed after 5 min
MARK = "__OPI_PWD__"

S = {"state": "out", "last": 0.0, "cwd": "/root", "fails": 0, "locked_until": 0.0, "proc": None}


def _hash(pw, salt):
    return hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


def set_password():
    if os.geteuid() != 0:
        sys.exit("Run this with sudo.")
    a = getpass.getpass("New bot shell password: ")
    b = getpass.getpass("Again: ")
    if a != b:
        sys.exit("The two passwords do not match.")
    if len(a) < 10 or a.startswith("/"):
        sys.exit("Use at least 10 characters, and do not start with '/'.")
    salt = secrets.token_bytes(16)
    old = os.umask(0o077)
    with open(HASH_FILE, "w") as f:
        f.write(f"scrypt${salt.hex()}${_hash(a, salt).hex()}\n")
    os.umask(old)
    os.chmod(HASH_FILE, 0o600)
    print("Saved:", HASH_FILE)


def _check(pw):
    try:
        _, salt, h = open(HASH_FILE).read().strip().split("$")
        return hmac.compare_digest(_hash(pw, bytes.fromhex(salt)).hex(), h)
    except Exception:
        return False


def _log(line):
    try:
        with open(LOG_FILE, "a") as f:
            f.write(f"{time.strftime('%F %T')} {line}\n")
    except Exception:
        pass


def _run(cmdline, send):
    _log(f"CMD [{S['cwd']}] {cmdline}")
    script = (f"cd {shlex.quote(S['cwd'])} 2>/dev/null || cd /root\n{cmdline}\n"
              f"rc=$?\necho\necho {MARK}$(pwd)\nexit $rc")
    env = {k: v for k, v in os.environ.items() if k not in ("BOT_TOKEN", "CHAT_ID")}
    env.update(HOME="/root", TERM="dumb", PAGER="cat", SYSTEMD_PAGER="",
               DEBIAN_FRONTEND="noninteractive")
    p = subprocess.Popen(["bash", "-c", script], stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True,
                         start_new_session=True, env=env)
    S["proc"] = p

    def wait():
        note = ""
        try:
            out, _ = p.communicate(timeout=CMD_TIMEOUT)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            out, _ = p.communicate()
            note = " (5 min timeout)"
        out = out or ""
        if MARK in out:
            out, _, pwd = out.rpartition(MARK)
            S["cwd"] = pwd.strip() or S["cwd"]
        out = out.rstrip()
        if len(out) > 3500:
            out = "…" + out[-3500:]
        rc = p.returncode
        head = f"<code>{html.escape(S['cwd'])}#</code> <code>{html.escape(cmdline[:200])}</code>"
        tail = "" if rc == 0 else f"\n⚠️ exit {rc}{note}"
        try:
            send(f"{head}\n<pre>{html.escape(out) or '(no output)'}</pre>{tail}")
        except Exception:
            pass

    threading.Thread(target=wait, daemon=True).start()


def handle(m, send, api):
    """Return True if the message was handled by the shell, False to let the bot handle it."""
    text = (m.get("text") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text else ""
    now = time.time()

    if S["state"] == "in" and now - S["last"] > IDLE_TIMEOUT:
        S["state"] = "out"
        _log("LOGOUT idle")
        send("🔒 Root shell logged out after 10 minutes of inactivity.")

    if cmd == "/login":
        if now < S["locked_until"]:
            send(f"⛔ Locked. Try again in {int((S['locked_until'] - now) / 60) + 1} minute(s).")
        elif not os.path.exists(HASH_FILE):
            send("No password set yet. On the board run:\n"
                 "<code>sudo python3 /usr/local/bin/opi_shell.py --set-password</code>")
        else:
            S.update(state="pw", last=now)
            send("🔑 Send the bot shell password.\n(Your message is deleted automatically · Cancel: /logout)")
        return True

    if cmd == "/logout":
        was = S["state"]
        S["state"] = "out"
        if was == "in":
            _log("LOGOUT")
        send("🔒 Logged out." if was != "out" else "Not logged in.")
        return True

    if S["state"] == "pw":
        if cmd.startswith("/"):
            S["state"] = "out"
            return False
        try:
            api("deleteMessage", chat_id=m["chat"]["id"], message_id=m["message_id"])
        except Exception:
            pass
        if now - S["last"] > PW_WINDOW:
            S["state"] = "out"
            send("⌛ Timed out. Send /login again.")
        elif _check(text):
            S.update(state="in", last=now, fails=0, cwd="/root")
            _log("LOGIN ok")
            send("✅ <b>Root shell open</b>\nSend a command as a normal message.\n"
                 "/kill – stop the running command · /logout – end the session\n"
                 "⏱ Logs out automatically after 10 minutes idle.")
        else:
            S["fails"] += 1
            _log("LOGIN failed")
            if S["fails"] >= MAX_TRIES:
                S.update(locked_until=now + LOCK_SECONDS, fails=0, state="out")
                send("⛔ 3 wrong passwords. Locked for 15 minutes.")
            else:
                send(f"❌ Wrong password. {MAX_TRIES - S['fails']} attempt(s) left.")
        return True

    if S["state"] == "in":
        if cmd == "/kill":
            p = S["proc"]
            if p and p.poll() is None:
                os.killpg(p.pid, signal.SIGTERM)
                send("⏹ Stopping...")
            else:
                send("No command is running.")
            return True
        if cmd.startswith("/"):
            return False                      # normal bot commands keep working
        S["last"] = now
        if S["proc"] and S["proc"].poll() is None:
            send("⏳ The previous command is still running. To stop it: /kill")
            return True
        _run(text, send)
        return True

    return False


if __name__ == "__main__":
    if "--set-password" in sys.argv:
        set_password()
    else:
        print("Usage: sudo python3 opi_shell.py --set-password")
