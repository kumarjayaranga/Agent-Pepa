# Agent Pepa — Control Room

A personal AI agent that lives on your own Linux (WSL2) machine. Agent Pepa is a small Python bot around the
**Claude Code CLI** (`claude -p`): you talk to her from **Telegram**, **WhatsApp** or her local web **Control Room**,
and she works in her own workspace with full tool access (files, shell, GUI apps on a live desktop, helpers/subagents).

The Control Room UI is a fan-made homage to the supercomputer screens of the animated series *Code Lyoko*
("Factory" teal windows, Sector 5 settings, X.A.N.A. attack monitor). It is an independent personal project and is
not affiliated with or endorsed by the series' owners. No artwork from the series is included; the X.A.N.A. chip uses
a built-in mark unless you put your own `ui/brand/xana-logo.png` next to the page (kept out of git).

## Features
- **One brain, three ways in:** Telegram (voice notes with local speech-to-text), WhatsApp (her own number as a
  WhatsApp Web linked device; answers and calls only the owner) and the web Control Room — all one shared chat.
- **Live view of the work:** streaming `claude -p --output-format stream-json`; every helper's steps live (Squad),
  a 2D Map of where helpers work, job timer, queue, quick replies while she's busy.
- **Energy:** cost, tokens by model/day, 5-hour and weekly plan limits left (from Claude Code's rate-limit events).
- **Brain picker:** model, effort, advisor model, fast mode, GPT (Codex CLI) / Gemini backup brains with automatic
  fallback on a Claude limit or outage; auto-resume when the limit resets; context-window meter + `/compact`.
- **Background jobs** (`pepa-job`) that survive restarts and auto-resume; Files page (`~/pepa/storage`);
  live Linux desktop (XFCE in TigerVNC + noVNC); Skills & Tools page (skills, programs, MCP servers, tool switches).
- **X.A.N.A. attack monitor:** incidents (limit block, low energy, failed jobs, services down, network down,
  job errors, intrusion attempts, disk/memory pressure) as red towers that clear themselves.
- Start-up/standby animations and synthesized sounds (Web Audio).

## Layout
```
bot/pepa.py            the bot + web server (Python stdlib only)
bot/pepa-send          message the owner from scripts ("text" or --file PATH)
bin/                   pepa-up/down, pepa-job, pepa-gui, pepa-desktop.sh, pepa-browser, pepa-call, pepa-restart, pepa-export
ui/index.html          the Control Room (single file, no build step), ui/brand + ui/icons
whatsapp/              WhatsApp Web bridge (whatsapp-web.js) + call audio/STT helpers — see whatsapp/README.md
systemd/               user services (pepa, pepa-wa, pepa-browser)
windows/AgentPepa.ps1  optional Windows launcher (opens the Control Room window, stops WSL on close)
workspace-template/    Pepa's operating manual (CLAUDE.md) and empty identity/memory files
```

## Setup (WSL2 Ubuntu 24.04)
1. Install: Python 3.12, [Claude Code](https://claude.com/claude-code) logged in (`claude`), ffmpeg, Node 24 (for
   WhatsApp), `tigervnc-standalone-server xfce4 novnc python3-websockify` (live desktop), Google Chrome (WhatsApp/browser).
   Optional backup brains: `npm i -g @openai/codex @google/gemini-cli`.
2. Put this repo at `~/pepa`, copy `workspace-template/` to `~/pepa/workspace` and fill it in (replace `OWNER`).
3. Secrets (never committed), `chmod 700 ~/pepa/secrets`:
   - `secrets/telegram-bot-token` — from @BotFather
   - `secrets/telegram-allowed` — your Telegram user id(s), comma-separated (or env `PEPA_ALLOWED`)
   - `secrets/wa-owner` — your WhatsApp number, country code, digits only (or env `PEPA_WA_OWNER`)
   - optional `secrets/gemini-api-key`
4. `cp systemd/*.service ~/.config/systemd/user/ && systemctl --user daemon-reload`, then `~/pepa/bin/pepa-up.sh`
   and open http://localhost:8790. WhatsApp: see `whatsapp/README.md` (link Pepa's number as a linked device).

## Security model — read this
- Pepa runs Claude Code with `--dangerously-skip-permissions` and access to your home folder. She can do anything
  you can. Only allow-listed Telegram users and the configured WhatsApp owner can talk to her.
- The web server listens on **127.0.0.1 only**, checks the Host header (DNS rebinding), rejects cross-site POSTs
  (Origin check + an `X-Pepa` header on risky endpoints), sends a strict Content-Security-Policy and
  `X-Frame-Options: DENY`, sandboxes files it serves, caps uploads and keeps `secrets/` unreadable from the page.
- The WhatsApp link uses an unofficial client (whatsapp-web.js): WhatsApp may ban the number.
- Don't expose port 8790, 8792 or the noVNC port (6085) to a network.

## Test instance
`PEPA_STATE=/tmp/x PEPA_TELEGRAM=0 PEPA_WEB_PORT=8791 python3 bot/pepa.py` — separate state, no Telegram.

## Export
`bin/pepa-export [DEST]` rebuilds this clean copy from a live install and refuses to finish if it finds secrets
or personal data.
