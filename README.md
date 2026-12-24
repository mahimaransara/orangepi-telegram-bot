# Orange Pi Telegram Control Bot

A single-file Telegram bot that monitors and controls my **Orange Pi 4 Pro** home server from my phone. It started as a plain `/status` bot and grew into a full control panel: service on/off, saved commands, reboot with confirmation, network checks and a password-protected root shell.

Runs as a systemd service on Debian 12 (Orange Pi build), Python 3 + `psutil`, no Telegram library: it talks to the Bot API directly with `urllib` (long polling).

## Features

| Command | What it does |
|---|---|
| `/status` | Full report: CPU, temperature, RAM + swap, disks, uptime, network, Docker containers |
| `/apps` | Link buttons for every app on the server (works over Tailscale) |
| `/lab` | Gitea, Grafana, Suricata and honeypot state, with the last 24 hours of alerts |
| `/tools` | Security, design and study apps: CyberChef, NetAlertX, BentoPDF, ConvertX, Excalidraw, linkding |
| `/services` | Inline buttons to turn systemd units and Docker containers on/off (with a warning for risky ones such as SSH or Tailscale) |
| `/ssh` | Turn SSH on/off |
| `/run`, `/stop` | Run a saved command (backup export, update check, top, ping, error log, Docker cleanup) and stop it |
| `/net`, `/wifi`, `/speedtest` | Data usage, which network/ISP the board is on (MiFi vs phone hotspot), internet speed test |
| `/mem`, `/temp`, `/disk`, `/ports` | RAM & swap, temperature, storage, listening ports + firewall |
| `/tailscale` | Tailscale devices and their state |
| `/reboot`, `/shutdown` | Asks for confirmation first (60 s window) |
| `/notes` | Joplin notes sync state (set the Nextcloud user in `JOPLIN_DIR`) |
| `/k3s` | Turn the hello-opi demo cluster on/off |
| `/ai`, `/ask`, `/security` and other AI commands | Need an optional add-on that is not in this repo; they do nothing without it |
| `/find`, `/tags` | Photo search using NPU object tags (see [orangepi-npu-photo-tagger](https://github.com/mahimaransara/orangepi-npu-photo-tagger)) |
| `/login`, `/logout` | Root shell over Telegram (`opi_shell.py`) |

## Security design

- **Only one chat ID gets answers.** Every message and button press is checked against `CHAT_ID`; everything else is ignored.
- **Secrets are never in the code.** `BOT_TOKEN` and `CHAT_ID` come from `/etc/opi-bot.env` (`chmod 600`).
- **No free-form commands** in the normal bot: only units/containers listed in `UNITS` / `CONTAINERS` and commands in `TASKS`.
- **Root shell (`opi_shell.py`) has its own password**, separate from SSH/root:
  - stored as an **scrypt** hash (`/etc/opi-bot-shell.hash`, 600), compared with `hmac.compare_digest`
  - the password message is deleted from the chat right after it is read
  - 3 wrong passwords → 15 min lock, 10 min idle → auto logout, each command killed after 5 min
  - every command is logged to `/var/log/opi-bot-shell.log`
- Telegram account itself protected with Two-Step Verification + passcode lock.

## Install

```bash
sudo apt install python3-psutil
sudo cp opi_bot.py opi_shell.py /usr/local/bin/
# (optional) npu_find.py from the NPU tagger repo, or remove the import
sudo install -m 600 /dev/null /etc/opi-bot.env
echo -e "BOT_TOKEN=<from BotFather>\nCHAT_ID=<your numeric Telegram id>" | sudo tee /etc/opi-bot.env
sudo python3 /usr/local/bin/opi_shell.py --set-password
sudo cp opi-bot.service /etc/systemd/system/ && sudo systemctl enable --now opi-bot
```

## Problems I hit and how they were fixed

| Problem | Fix |
|---|---|
| Wanted on-demand status from Uptime Kuma's Telegram alerts bot, but Kuma can only push | Wrote this separate bot; Kuma keeps doing Down/Up alerts |
| Root shell over chat is dangerous | Separate scrypt password, auto-delete of the password message, lockout, idle timeout, audit log |
| Board silently fell back from the MiFi to the iPhone hotspot (and "MiFi" speed tests were really the hotspot) | `/wifi` shows the real network by its IP range; a systemd timer was added to switch back to the preferred Wi-Fi |
| Editing a root-owned live script safely | New versions staged as `~/opi_bot_new.py`, backup kept, then `sudo cp` + `systemctl restart opi-bot` |
| Long-running `/run` jobs blocked the bot | Jobs run in threads with a 30 min timeout and can be stopped with `/stop` |

Part of my [Orange Pi 4 Pro homelab](https://github.com/mahimaransara/orangepi-4-pro-homelab).
