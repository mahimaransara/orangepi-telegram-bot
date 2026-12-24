#!/usr/bin/env python3
import os, re, json, time, html, signal, threading, subprocess, urllib.request, urllib.parse
import psutil
import opi_shell
import npu_find
try:                                    # optional Claude AI add-on; the bot works without it
    import ai_agent
    import ai_vision
    import ai_security
except ImportError:
    ai_agent = ai_vision = ai_security = None

TOKEN = os.environ["BOT_TOKEN"]
CHAT_ID = int(os.environ["CHAT_ID"])
API = f"https://api.telegram.org/bot{TOKEN}/"
SERVICES = ["jellyfin", "smbd", "tailscaled", "nginx", "ssh", "docker"]
CONFIRM_SECONDS = 60
ACTION_SECONDS = 300
TASK_TIMEOUT = 1800

# ---- what the bot may control (edit these lists to add / remove) ----
UNITS = {"ssh": "SSH", "smbd": "SMB (NAS)", "jellyfin": "Jellyfin",
         "tailscaled": "Tailscale", "oled-dashboard": "OLED", "k3s": "k3s demo"}
CONTAINERS = {"immich_server": "Immich", "adguardhome": "AdGuard",
              "uptime-kuma": "Uptime Kuma",
              "nextcloud": "Nextcloud", "vaultwarden": "Vaultwarden",
              "searxng": "SearXNG", "scrutiny": "Scrutiny",
              "gitea": "Gitea", "grafana": "Grafana", "prometheus": "Prometheus",
              "suricata": "Suricata", "cowrie": "Cowrie",
              "cyberchef": "CyberChef", "netalertx": "NetAlertX", "bentopdf": "BentoPDF",
              "convertx": "ConvertX", "excalidraw": "Excalidraw", "linkding": "linkding"}
WARN = {
    "ssh": "With SSH off you cannot log in from a terminal. You can turn it back on from the bot, and it starts again automatically if the board restarts.",
    "tailscaled": "With Tailscale off, the VPN, remote SSH and the Immich app will not work from outside. The bot keeps working.",
    "vaultwarden": "With Vaultwarden off, password sync and login stop (apps can still read their cache, but cannot save new items).",
    "nextcloud": "With Nextcloud off, files, calendar and the public link (Funnel) stop working.",
    "gitea": "With Gitea off, git push and the automatic test / build / deploy of hello-opi stop.",
    "prometheus": "With Prometheus off, Grafana gets no new data.",
    "netalertx": "With NetAlertX off, new devices on the network are no longer recorded.",
    "suricata": "With Suricata off, network attacks are no longer detected.",
    "k3s": "Keep k3s off when you are not showing the hello-opi demo: it uses about 450 MB of RAM. Turning it on takes 1-2 minutes. While it is off, a Gitea build fails at its deploy step.",
    "adguardhome": "With AdGuard off, websites may not load on devices that use Tailscale DNS.",
}
TASKS = {
    "backup":  ("💾 Backup export now", "/usr/local/bin/opi-export.sh --full"),
    "updates": ("📦 Check updates", "apt-get update -qq && apt list --upgradable 2>/dev/null | tail -n +2"),
    "top":     ("📊 Top processes", "ps -eo pid,comm,%cpu,%mem --sort=-%cpu | head -n 11"),
    "ping":    ("🏓 Ping test", "ping -c 4 1.1.1.1"),
    "errors":  ("📜 Recent errors", "journalctl -p err -n 20 --no-pager -o short"),
    "dclean":  ("🧹 Docker cleanup", "docker image prune -f"),
}
RUNNING = {}


def api(method, **params):
    data = urllib.parse.urlencode(params).encode()
    with urllib.request.urlopen(API + method, data, timeout=70) as r:
        return json.loads(r.read())


def send(text, kb=None):
    p = {"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML"}
    if kb:
        p["reply_markup"] = json.dumps(kb)
    api("sendMessage", **p)


def sh(cmd, timeout=10):
    try:
        return subprocess.run(cmd, shell=True, capture_output=True,
                              text=True, timeout=timeout).stdout.strip()
    except Exception:
        return ""


def run_list(cmd, timeout=90):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout + r.stderr).strip()
    except Exception as e:
        return 1, str(e)


def esc(s):
    return html.escape(s)


def bar(p, n=10):
    f = round(min(p, 100) / 100 * n)
    return "█" * f + "░" * (n - f)


def btn(text, data):
    return {"text": text, "callback_data": data}


def get_temp():
    best = 0.0
    for z in range(10):
        try:
            with open(f"/sys/class/thermal/thermal_zone{z}/temp") as f:
                best = max(best, int(f.read()) / 1000)
        except Exception:
            pass
    return best


def uptime():
    s = int(time.time() - psutil.boot_time())
    return f"{s//86400}d {s%86400//3600}h {s%3600//60}m"


def temp_text():
    t = get_temp()
    icon = "🟢" if t < 60 else "🟡" if t < 75 else "🔴"
    return f"🌡 <b>Temperature:</b> {icon} {t:.1f}°C"


def disk_text():
    lines, seen = ["💾 <b>Storage</b>", "<pre>"], set()
    for p in psutil.disk_partitions():
        if p.device in seen or p.mountpoint.startswith(("/var/lib/docker", "/snap")):
            continue
        seen.add(p.device)
        try:
            u = psutil.disk_usage(p.mountpoint)
        except Exception:
            continue
        name = p.mountpoint if len(p.mountpoint) <= 14 else "…" + p.mountpoint[-13:]
        lines.append(f"{name:<14} {bar(u.percent)} {u.percent:4.0f}%  "
                     f"{u.used/1e9:.0f}/{u.total/1e9:.0f}G")
    lines.append("</pre>")
    return "\n".join(lines)


def services_text():
    lines = ["⚙️ <b>Services</b>"]
    for s in SERVICES:
        ok = sh(f"systemctl is-active {s}") == "active"
        lines.append(f"{'✅' if ok else '❌'} {s}")
    docker = sh("docker ps -a --format '{{.Names}}|{{.Status}}'")
    if docker:
        lines.append("\n🐳 <b>Docker</b>")
        for row in docker.splitlines():
            name, _, st = row.partition("|")
            lines.append(f"{'✅' if st.startswith('Up') else '❌'} {name} — {st}")
    failed = sh("systemctl --failed --no-legend --plain | awk '{print $1}'")
    if failed:
        lines.append("\n⚠️ <b>Failed units:</b> " + ", ".join(failed.split()))
    lines.append("\n👉 To turn a service on/off: /services")
    return "\n".join(lines)


def status_text():
    vm = psutil.virtual_memory()
    cpu = psutil.cpu_percent(interval=1)
    load = os.getloadavg()
    ts = sh("tailscale ip -4") or "—"
    return "\n".join([
        "🍊 <b>Orange Pi 4 Pro — Status</b>",
        f"⏱ Uptime: {uptime()}",
        temp_text(),
        f"<pre>CPU {bar(cpu)} {cpu:4.0f}%\n"
        f"RAM {bar(vm.percent)} {vm.percent:4.0f}%  "
        f"{vm.used/1e9:.1f}/{vm.total/1e9:.1f}G\n"
        f"Swap {bar(psutil.swap_memory().percent)} {psutil.swap_memory().percent:4.0f}%\n"
        f"Load {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}</pre>",
        f"🌐 Tailscale: {ts}",
        net_line(),
        "",
        disk_text(),
        "",
        services_text(),
    ])


def ports_text():
    seen, rows = set(), []
    for l in sh("ss -Htlnup").splitlines():
        p = l.split()
        if len(p) < 5:
            continue
        addr, _, port = p[4].rpartition(":")
        m = re.search(r'"([^"]+)"', l)
        name = m.group(1) if m else "?"
        key = (p[0], port, name)
        if key in seen or not port.isdigit():
            continue
        seen.add(key)
        local = addr.strip("[]") in ("127.0.0.1", "::1") or addr.startswith("127.")
        rows.append((int(port), f"{'🔒' if local else '🌐'} {p[0]:<3} {port:>5}  {name}"))
    rows.sort()
    fw = [l for l in sh("ufw status").splitlines() if l.strip() and not l.startswith(("To", "--"))]
    return ("🔌 <b>Listening ports</b>  (🔒 board only · 🌐 network)\n<pre>"
            + esc("\n".join(r for _, r in rows) or "none") + "</pre>\n"
            + "🛡 <b>Firewall</b>\n<pre>" + esc("\n".join(fw) or "ufw not found") + "</pre>")


def net_text():
    f = sh("vnstat -i wlan0 --oneline").split(";")
    if len(f) < 11:
        return "🌐 vnStat has no data yet (allow about 5 minutes after install)."
    return (f"🌐 <b>Hotspot data (wlan0)</b>\n<pre>"
            f"Today : ⬇ {f[3]}  ⬆ {f[4]}  = {f[5]}\n"
            f"Month : ⬇ {f[8]}  ⬆ {f[9]}  = {f[10]}</pre>")


def label_of(kind, name):
    return (UNITS if kind == "s" else CONTAINERS).get(name)


def state(kind, name):
    if kind == "s":
        return sh(f"systemctl is-active {name}") or "unknown"
    return sh("docker inspect -f '{{.State.Status}}' " + name) or "missing"


def is_up(st):
    return st in ("active", "running")


def svc_list():
    items = []
    for kind, d in (("s", UNITS), ("d", CONTAINERS)):
        for name, label in d.items():
            items.append(btn(f"{'🟢' if is_up(state(kind, name)) else '🔴'} {label}",
                             f"m:{kind}:{name}"))
    rows = [items[i:i + 2] for i in range(0, len(items), 2)]
    rows.append([btn("✖ Close", "cancel")])
    return "⚙️ <b>Services</b> — choose one to manage", {"inline_keyboard": rows}


def unit_menu(kind, name):
    st = state(kind, name)
    up = is_up(st)
    text = (f"<b>{label_of(kind, name)}</b> ({'service' if kind == 's' else 'docker'})\n"
            f"State: {'🟢' if up else '🔴'} {st}")
    if name in WARN:
        text += f"\n\n⚠️ {WARN[name]}"
    acts = ([btn("⏹ Stop", f"a:{kind}:{name}:stop"), btn("🔄 Restart", f"a:{kind}:{name}:restart")]
            if up else [btn("▶ Start", f"a:{kind}:{name}:start")])
    return text, {"inline_keyboard": [acts, [btn("⬅ Back", "svc")]]}


def k3s_menu():
    text, kb = unit_menu("s", "k3s")
    ip = ts_addr()[1]
    return text + (f"\n\nDemo site when on: http://{ip}:30080" if ip else ""), kb


def ssh_menu():
    return unit_menu("s", "ssh")


def run_menu():
    rows = [[btn(label, f"t:{k}")] for k, (label, _) in TASKS.items()]
    rows.append([btn("✖ Close", "cancel")])
    return "▶ <b>Run</b> — choose a command to run", {"inline_keyboard": rows}


def watch_task(key, p):
    label = TASKS[key][0]
    note = ""
    try:
        out, _ = p.communicate(timeout=TASK_TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGTERM)
        out, _ = p.communicate()
        note = " (timeout)"
    RUNNING.pop(key, None)
    rc = p.returncode
    status = "✅ Done" if rc == 0 else "⏹ Stopped" if rc < 0 else f"❌ Error (code {rc})"
    out = (out or "").strip()
    if len(out) > 3500:
        out = "…" + out[-3500:]
    try:
        send(f"{status}{note}: <b>{label}</b>\n<pre>{esc(out or '(no output)')}</pre>")
    except Exception:
        pass


def start_task(key):
    label, cmd = TASKS[key]
    if key in RUNNING:
        return f"⏳ <b>{label}</b> is already running. To stop it: /stop"
    p = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, start_new_session=True)
    RUNNING[key] = p
    threading.Thread(target=watch_task, args=(key, p), daemon=True).start()
    return f"▶ <b>{label}</b> started. The result will be sent when it finishes. To stop it: /stop"


def stop_menu():
    if not RUNNING:
        return "No command is running right now."
    rows = [[btn(f"⏹ {TASKS[k][0]}", f"k:{k}")] for k in RUNNING]
    rows.append([btn("✖ Close", "cancel")])
    return "⏹ Choose the command to stop", {"inline_keyboard": rows}


def stop_task(key):
    p = RUNNING.get(key)
    if not p:
        return "That has already finished."
    try:
        os.killpg(p.pid, signal.SIGTERM)
    except Exception:
        pass
    return f"⏹ <b>{TASKS[key][0]}</b>: stopping..."


ACTIONS = {
    "reboot": ("🔄", "Restart", "reboot",
               "The board is restarting. Send /status again in 1-2 minutes."),
    "shutdown": ("⏻", "Shutdown", "poweroff",
                 "The board is shutting down. To turn it back on, unplug the power cable and plug it in again."),
}


def ask_confirm(action):
    icon, label, _, _ = ACTIONS[action]
    kb = {"inline_keyboard": [[btn(f"✅ Yes, {label}", f"{action}:yes"), btn("❌ Cancel", "cancel")]]}
    return (f"{icon} <b>{label}</b>: are you sure?\n(confirm within {CONFIRM_SECONDS} seconds)", kb)


def help_text():
    return ("🤖 <b>Commands</b>\n"
            "/apps – open any app (links)\n/lab – Gitea, Grafana &amp; security lab\n/tools – CyberChef, PDF, converter, whiteboard, bookmarks\n/status – full report\n/temp – temperature\n/disk – storage\n"
            "/wifi – which network / ISP the board is on\n/mem – RAM &amp; swap\n/notes – Joplin notes sync\n/tailscale – devices online\n/net – hotspot data usage\n/speedtest – internet upload / download speed\n/ports – open ports &amp; firewall\n"
            "/services – services on / off / restart\n/ssh – SSH on / off\n/k3s – hello-opi demo cluster on / off\n"
            "/run – run a saved command\n/stop – stop a running command\n"
            "🧠 <b>AI</b>\n/ai – ask the AI about the server\n/ask – ask about my notes &amp; files\n/ainew – new AI chat\n/aicost – AI cost today\n/watch – AI watchdog status\n/report – AI health report now\n📷 send a photo / receipt / PDF – AI reads it &amp; saves a note\n/expenses – this month's receipts\n/security – AI security report now\n/secbaseline – accept current open ports as normal\n(or just type a question)\n\n/reboot – restart the board\n/shutdown – turn the board off\n/help – this list")


# ---- /speedtest : internet (MiFi) speed, runs in a background thread ----
SPEED_LOCK = threading.Lock()


def speedtest_worker():
    try:
        r = subprocess.run(["speedtest-cli", "--json", "--secure"],
                           capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[-300:] or f"code {r.returncode}")
        d = json.loads(r.stdout)
        srv = d.get("server", {})
        isp = d.get("client", {}).get("isp", "?")
        msg = (f"🚀 <b>Internet speed</b>\n{net_line()}\n<pre>"
               f"Ping     : {d.get('ping', 0):.0f} ms\n"
               f"Download : {d.get('download', 0)/1e6:.2f} Mbps\n"
               f"Upload   : {d.get('upload', 0)/1e6:.2f} Mbps</pre>\n"
               f"🏢 ISP: {esc(isp)}\n"
               f"📍 Server: {esc(srv.get('sponsor', '?'))} ({esc(srv.get('name', '?'))})")
    except subprocess.TimeoutExpired:
        msg = "❌ The speed test did not finish within 3 minutes. Try /speedtest again shortly."
    except Exception as e:
        msg = f"❌ Speed test failed:\n<pre>{esc(str(e))}</pre>"
    finally:
        SPEED_LOCK.release()
    try:
        send(msg)
    except Exception:
        pass


def speedtest_start():
    if not SPEED_LOCK.acquire(blocking=False):
        return "⏳ A speed test is already running. Please wait for the result."
    threading.Thread(target=speedtest_worker, daemon=True).start()
    return ("🚀 Speed test started... (takes 30-60 seconds)\n"
            "⚠️ Each test uses about 20-100 MB of data.")


# ---- /wifi /mem /tailscale : quick info shortcuts ----
def wifi_info():
    ssid, sig = "", ""
    for l in sh("nmcli -t -f ACTIVE,SSID,SIGNAL dev wifi").splitlines():
        if l.startswith("yes:"):
            _, ssid, sig = (l.split(":") + ["", ""])[:3]
            break
    ip = sh("ip -4 -o addr show wlan0 | awk '{print $4}' | cut -d/ -f1")
    gw = sh("ip -4 route show default dev wlan0 | awk '{print $3}' | head -1")
    if ip.startswith("172.20.10."):
        kind = "📱 iPhone hotspot"
    elif ip.startswith("192.168.100."):
        kind = "📶 MiFi"
    elif ip:
        kind = "🌐 Other Wi-Fi"
    else:
        kind = "❌ No Wi-Fi"
    return ssid or "—", sig, ip or "—", gw or "—", kind


def net_line():
    ssid, _, ip, _, kind = wifi_info()
    return f"{kind}: {esc(ssid)} ({ip})"


def wifi_text():
    ssid, sig, ip, gw, kind = wifi_info()
    pub, isp = "—", "—"
    try:
        with urllib.request.urlopen("https://ipinfo.io/json", timeout=6) as r:
            d = json.loads(r.read())
        pub = d.get("ip", "—")
        isp = re.sub(r"^AS\d+\s+", "", d.get("org", "—"))
    except Exception:
        isp = "❌ No internet / could not check"
    return ("📶 <b>Network</b>\n"
            f"{kind}\n<pre>"
            f"Wi-Fi    : {esc(ssid)}" + (f"  ({sig}%)" if sig else "") + "\n"
            f"Board IP : {ip}\n"
            f"Gateway  : {gw}\n"
            f"Public IP: {esc(pub)}</pre>\n"
            f"🏢 ISP: {esc(isp)}")


def mem_text():
    vm, sw = psutil.virtual_memory(), psutil.swap_memory()
    procs = []
    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            procs.append((p.info["memory_info"].rss, p.info["name"]))
        except Exception:
            pass
    procs.sort(reverse=True)
    top = "\n".join(f"{n[:16]:<16} {r/1e6:6.0f} MB" for r, n in procs[:6])
    warn = "\n⚠️ RAM is low; the board may be slow." if vm.available < 500e6 else ""
    return ("🧠 <b>Memory</b>\n<pre>"
            f"RAM  {bar(vm.percent)} {vm.percent:4.0f}%  {vm.used/1e9:.1f}/{vm.total/1e9:.1f}G\n"
            f"Swap {bar(sw.percent)} {sw.percent:4.0f}%  {sw.used/1e9:.1f}/{sw.total/1e9:.1f}G\n"
            f"Free (available): {vm.available/1e9:.1f}G</pre>"
            f"\n<b>Top RAM users</b>\n<pre>{esc(top)}</pre>{warn}")


JOPLIN_DIR = ("/srv/dev-disk-by-uuid-<nvme-uuid>"
              "/nextcloud/html/data/<nextcloud-user>/files/Joplin")


def joplin_text():
    if not os.path.isdir(JOPLIN_DIR):
        return "❌ Could not find the Joplin folder in Nextcloud."
    items = res = 0
    size, last = 0, 0.0
    for root, _, files in os.walk(JOPLIN_DIR):
        for f in files:
            fp = os.path.join(root, f)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            size += st.st_size
            last = max(last, st.st_mtime)
            if "/.resource" in root:
                res += 1
            elif f.endswith(".md"):
                items += 1
    up = sh("curl -s -o /dev/null -w %{http_code} http://127.0.0.1:8085/status.php", timeout=8).strip()
    sync = "✅ on" if up == "200" else f"❌ off ({esc(up) or 'no answer'})"
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else "not synced yet"
    return ("📝 <b>Joplin notes</b>\n<pre>"
            f"Sync server   {sync}\n"
            f"Items         {items} (notes, notebooks, to-dos)\n"
            f"Photos/files  {res}\n"
            f"Size          {size/1e6:.1f} MB\n"
            f"Last sync     {when}</pre>")


def tailscale_text():
    try:
        d = json.loads(sh("tailscale status --json", timeout=10))
    except Exception:
        return "❌ Could not get Tailscale status. Check in /services that Tailscale is on."
    me = d.get("Self", {})
    rows = []
    for p in d.get("Peer", {}).values():
        if p.get("HostName") == "funnel-ingress-node":
            continue
        ip = (p.get("TailscaleIPs") or ["—"])[0]
        rows.append(f"{'🟢' if p.get('Online') else '⚫'} {p.get('HostName', '?')[:14]:<14} "
                    f"{(p.get('OS') or '?'):<8} {ip}")
    return ("🔐 <b>Tailscale</b>\n"
            f"Board: {'🟢' if d.get('BackendState') == 'Running' else '🔴'} "
            f"{(me.get('TailscaleIPs') or ['—'])[0]}\n<pre>"
            + esc("\n".join(sorted(rows)) or "no devices") + "</pre>\n🟢 online · ⚫ offline")


# ---- /apps /lab : links to every app. No passwords are ever shown here. ----
# button label, container (or systemd unit), url
APPS = [("☁️ Nextcloud", "nextcloud", "https://{ts}"), ("🖼 Immich", "immich_server", "http://{ip}:2283"),
        ("🎬 Jellyfin", "jellyfin", "http://{ip}:8096"), ("🔐 Vaultwarden", "vaultwarden", "https://{ts}:8443"),
        ("🍵 Gitea", "gitea", "http://{ip}:3000/user/login"), ("📊 Grafana", "grafana", "http://{ip}:3002/d/opi-soc-ops"),
        ("🔎 Search", "searxng", "https://{ts}:8888"), ("🛡 AdGuard", "adguardhome", "http://{ip}:8080"),
        ("💓 Uptime Kuma", "uptime-kuma", "http://{ip}:3001"), ("🩺 Scrutiny", "scrutiny", "https://{ts}:9443"),
        ("👨‍🍳 CyberChef", "cyberchef", "https://{ts}:7444"),
        ("📡 NetAlertX", "netalertx", "https://{ts}:7449"),
        ("📄 BentoPDF", "bentopdf", "https://{ts}:7445"),
        ("🔄 ConvertX", "convertx", "https://{ts}:7446"),
        ("✏️ Excalidraw", "excalidraw", "https://{ts}:7447"),
        ("🔖 linkding", "linkding", "https://{ts}:7448"),
        ("🗄 OMV (NAS)", "nginx", "http://{ip}"), ("🏠 Dashboard", "opi-dash", "https://{ts}:7443")]
TOOLS = {"cyberchef": "Decode · encrypt · forensics",
         "netalertx": "Who is on my network",
         "bentopdf": "PDF tools",
         "convertx": "File converter",
         "excalidraw": "Whiteboard · diagrams",
         "linkding": "Bookmarks"}
LAB = [("gitea", "🍵 <b>Gitea</b> – my own GitHub"), ("grafana", "📊 <b>Grafana</b> – graphs &amp; alerts"),
       ("prometheus", "🔥 <b>Prometheus</b> – collects the numbers"),
       ("suricata", "🚨 <b>Suricata</b> – watches the network"), ("cowrie", "🍯 <b>Cowrie</b> – trap for hackers")]


def ts_addr():
    me = json.loads(sh("tailscale status --json") or "{}").get("Self") or {}
    ip = next((i for i in me.get("TailscaleIPs") or [] if "." in i), "")
    return (me.get("DNSName") or "").rstrip("."), ip


def app_buttons(only=None):
    ts, ip = ts_addr()
    if not ts or not ip:
        return None
    b = [{"text": n, "url": u.format(ts=ts, ip=ip)} for n, c, u in APPS if only is None or c in only]
    return {"inline_keyboard": [b[i:i + 2] for i in range(0, len(b), 2)]}


def running():
    return set(sh("docker ps --format '{{.Names}}'").split())


def apps_text():
    kb = app_buttons()
    if not kb:
        return "❌ Could not get the Tailscale address. Check in /services that Tailscale is on."
    up = running()
    down = [n for n, c, _ in APPS if c not in up and sh(f"systemctl is-active {c}") != "active"]
    state_line = "🟢 All apps are running." if not down else "🔴 Not running: " + ", ".join(down)
    return (f"🚀 <b>My apps</b>\n{state_line}\n\nTap a button to open an app. "
            "Tailscale must be ON on this phone / laptop.\n\n"
            "👤 Gitea user: <code>mahima</code>\n👤 Grafana user: <code>admin</code>\n"
            "👤 linkding user: <code>mahima</code>\n"
            "🔑 Passwords are in Vaultwarden once you save them there.\n\nSecurity lab details: /lab", kb)


def lab_stats():
    """IDS alerts and honeypot sessions of the last 24 h, from the lab's own Prometheus exporter."""
    ip = sh("docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' seclab-exporter").split()
    if not ip:
        return None
    with urllib.request.urlopen(f"http://{ip[0]}:9101/metrics", timeout=15) as r:
        text = r.read().decode()

    def total(metric):
        return sum(int(float(l.rsplit(" ", 1)[1])) for l in text.splitlines()
                   if l.startswith(metric + "{") and 'window="24h"' in l)
    return {"ids": total("seclab_ids_alerts"), "pot": total("seclab_honeypot_sessions")}


def lab_text():
    up = running()
    lines = ["🧪 <b>DevOps &amp; Security Lab</b>"]
    lines += [f"{'🟢' if c in up else '🔴'} {label}" for c, label in LAB]
    try:
        st = lab_stats()
    except Exception:
        st = None
    if st:
        lines.append(f"\n<b>Last 24 hours</b>\n🚨 Network alerts: {st['ids']}\n🍯 Honeypot connections: {st['pot']}")
    else:
        lines.append("\n⚠️ Could not read the last 24 hours.")
    lines.append("\n<b>Log in</b> (only these two have a login)\n"
                 "👤 Gitea user: <code>mahima</code>\n👤 Grafana user: <code>admin</code>\n"
                 "The other three run by themselves; Grafana shows their results.\n\nStart / stop: /services")
    return "\n".join(lines), app_buttons({"gitea", "grafana"})


def tools_text():
    up = running()
    rows = [(n, c) for n, c, _ in APPS if c in TOOLS]
    return ("🧰 <b>Security, Design &amp; Study Tools</b>\n" + "\n".join(
        f"{'🟢' if c in up else '🔴'} {n} – {TOOLS[c]}" for n, c in rows)
        + "\n\nTailscale must be ON on this device.\nStart / stop: /services", app_buttons(set(TOOLS)))


HANDLERS = {"/apps": apps_text, "/tools": tools_text, "/lab": lab_text, "/status": status_text, "/temp": temp_text, "/disk": disk_text,
            "/net": net_text, "/ports": ports_text, "/services": svc_list, "/ssh": ssh_menu, "/k3s": k3s_menu,
            "/run": run_menu, "/stop": stop_menu, "/speedtest": speedtest_start,
            "/wifi": wifi_text, "/mem": mem_text, "/notes": joplin_text, "/tailscale": tailscale_text,
            "/help": help_text, "/start": help_text,
            "/reboot": lambda: ask_confirm("reboot"),
            "/shutdown": lambda: ask_confirm("shutdown")}


def on_callback(cq, next_offset):
    msg = cq.get("message") or {}
    if msg.get("chat", {}).get("id") != CHAT_ID or cq.get("from", {}).get("id") != CHAT_ID:
        return
    try:
        api("answerCallbackQuery", callback_query_id=cq["id"])
    except Exception:
        pass

    def edit(text, kb=None):
        p = {"chat_id": CHAT_ID, "message_id": msg["message_id"], "text": text,
             "parse_mode": "HTML"}
        if kb:
            p["reply_markup"] = json.dumps(kb)
        api("editMessageText", **p)

    data = cq.get("data", "")
    parts = data.split(":")
    age = time.time() - msg.get("date", 0)

    if data == "cancel":
        edit("✖ Closed.")
    elif data == "svc":
        edit(*svc_list())
    elif parts[0] in ACTIONS and len(parts) == 2:
        if age > CONFIRM_SECONDS:
            edit("⌛ Timed out. Please send the command again.")
            return
        api("getUpdates", offset=next_offset, timeout=0)
        icon, label, cmd, note = ACTIONS[parts[0]]
        edit(f"{icon} <b>{label}</b> in progress...\n{note}")
        time.sleep(1)
        subprocess.run(["systemctl", cmd])
    elif parts[0] in ("m", "a", "d") and len(parts) >= 3:
        kind, name = parts[1], parts[2]
        label = label_of(kind, name)
        if not label:
            return
        if parts[0] == "m":
            edit(*unit_menu(kind, name))
            return
        act = parts[3] if len(parts) > 3 else ""
        if act not in ("start", "stop", "restart"):
            return
        if parts[0] == "a" and act != "start":
            warn = f"\n\n⚠️ {WARN[name]}" if name in WARN else ""
            edit(f"⚠️ <b>{label}</b> {act}: are you sure?{warn}",
                 {"inline_keyboard": [[btn(f"✅ Yes, {act}", f"d:{kind}:{name}:{act}"),
                                       btn("⬅ Back", f"m:{kind}:{name}")]]})
            return
        if parts[0] == "d" and age > ACTION_SECONDS:
            edit("⌛ Timed out. Send /services again.")
            return
        edit(f"⏳ <b>{label}</b> {act}...")
        cmd = ["systemctl", act, name] if kind == "s" else ["docker", act, name]
        if name == "k3s":                       # also ends its containers / waits for the demo site
            cmd = ["/usr/local/bin/k3s-lab", act]
        rc, out = run_list(cmd, 240)
        result = "✅ Done" if rc == 0 else f"❌ Error\n<pre>{esc(out[-300:])}</pre>"
        text, kb = unit_menu(kind, name)
        edit(f"{result}\n\n{text}", kb)
    elif parts[0] == "t" and len(parts) == 2 and parts[1] in TASKS:
        edit(start_task(parts[1]))
    elif parts[0] == "k" and len(parts) == 2 and parts[1] in TASKS:
        edit(stop_task(parts[1]))


def main():
    try:
        api("setMyCommands", commands=json.dumps([
            {"command": c[1:], "description": d} for c, d in [
                ("/apps", "Open my apps (links)"), ("/lab", "Gitea, Grafana & security lab"), ("/tools", "Security, design & study tools"), ("/status", "Full system report"), ("/services", "Services on / off"),
                ("/ports", "Open ports & firewall"), ("/net", "Hotspot data usage"), ("/speedtest", "Internet speed test"), ("/wifi", "Network & ISP now"), ("/mem", "RAM & swap"), ("/notes", "Joplin notes sync"), ("/tailscale", "Tailscale devices"),
                ("/run", "Run a saved command"), ("/stop", "Stop a running command"),
                ("/ssh", "SSH on / off"), ("/k3s", "Demo cluster on / off"), ("/temp", "Temperature"), ("/disk", "Storage usage"),
                ("/reboot", "Restart the board"), ("/shutdown", "Turn the board off"),
                ("/find", "Find photos by object (NPU)"), ("/tags", "NPU photo tags"), ("/login", "Root shell login"), ("/logout", "Close root shell"), ("/ai", "Ask the AI (server)"), ("/ask", "Ask the AI (my notes)"), ("/ainew", "New AI chat"), ("/aicost", "AI cost today"), ("/watch", "AI watchdog status"), ("/report", "AI health report now"), ("/expenses", "Receipts this month"), ("/security", "AI security report"), ("/help", "Command list")]]))
    except Exception:
        pass
    if ai_agent:
        ai_security.start(api)
        ai_agent.start(api)
    offset = None
    while True:
        try:
            params = {"timeout": 50,
                      "allowed_updates": json.dumps(["message", "callback_query"])}
            if offset:
                params["offset"] = offset
            for u in api("getUpdates", **params).get("result", []):
                offset = u["update_id"] + 1
                try:
                    if "callback_query" in u:
                        if ai_agent and ai_agent.on_callback(u["callback_query"], api):
                            continue
                        on_callback(u["callback_query"], offset)
                        continue
                    m = u.get("message") or {}
                    if m.get("chat", {}).get("id") != CHAT_ID:
                        continue
                    if npu_find.handle(m, send, api):
                        continue
                    if opi_shell.handle(m, send, api):
                        continue
                    if ai_security and ai_security.handle(m, api):
                        continue
                    if ai_vision and ai_vision.handle(m, api):
                        continue
                    if ai_agent and ai_agent.handle(m, send, api):
                        continue
                    words = (m.get("text") or "").split()
                    cmd = words[0].split("@")[0].lower() if words else ""
                    reply = HANDLERS.get(cmd, help_text)()
                    if isinstance(reply, tuple):
                        send(*reply)
                    elif reply:
                        send(reply)
                except Exception as e:
                    try:
                        send(f"⚠️ Bot error: {esc(str(e))[:300]}")
                    except Exception:
                        pass
        except Exception:
            time.sleep(5)


if __name__ == "__main__":
    main()
