# Agent Pepa — a real-life Code Lyoko–style supercomputer for your AI agent (fan-made)

**Agent Pepa** turns your PC into a *Code Lyoko*-inspired supercomputer control room for a personal AI agent.
She runs **Claude Code** on your own Linux (WSL2) machine, you talk to her from **Telegram**, **WhatsApp** or the
retro **Control Room** in your browser, and you watch her work like an operator at the Factory: helpers moving
across a 2D map, life points for her context window, energy for your plan limits, **Sector 5** settings and a
**X.A.N.A. attack monitor** that lights up red towers when something goes wrong.

> Fan-made, non-commercial personal project inspired by the animated series *Code Lyoko*. Not affiliated with or
> endorsed by the series' owners. No artwork from the show is included (see [Fan project notes](#fan-project-notes)).

![Agent Pepa Control Room — Console](docs/screenshots/02-console.png)

## Screenshots

| | |
|---|---|
| ![Cold start: the supercomputer boots with real system checks](docs/screenshots/01-boot.png) **Cold start** — the supercomputer boots and runs real checks (brain, advisor, life points, energy, channels) | ![Console: chat, ID card with life points, job timer, queue](docs/screenshots/02-console.png) **Console** — shared chat, Pepa's ID card (life points = context left), job timer, queue, squad |
| ![Squad: every helper's steps live](docs/screenshots/03-squad.png) **Squad** — every helper (subagent) and background job, each step live | ![Map: helpers travel to the sector they work in](docs/screenshots/04-map.png) **Map** — a live 2D map: helpers fly to the sector of the workspace they're working in |
| ![Energy: cost, tokens and plan limits](docs/screenshots/05-energy.png) **Energy** — cost, tokens by model and day, 5-hour and weekly limits left | ![Sector 5: the settings page](docs/screenshots/06-sector5.png) **Sector 5** — settings as numbered chambers around a turning tile sphere |
| ![X.A.N.A. attack monitor](docs/screenshots/07-xana.png) **X.A.N.A. attack monitor** — incidents become red towers that clear themselves | ![Standby screen](docs/screenshots/08-standby.png) **Standby** — the screen powers down when nothing happens and wakes on any message |

## What it does

- **One AI agent, three ways in:** Telegram (voice notes with local speech-to-text), WhatsApp (her own number as a
  WhatsApp Web linked device; she answers and calls only you) and the web Control Room — all one shared chat.
- **Voice typing:** the **voice key** next to SEND types what you say into the message box, at the cursor, on your
  own PC (Whisper). Keep typing while it listens; nothing goes until you press SEND. Nothing is sent to a cloud
  speech service. (Her phone calls use local [Piper](https://github.com/rhasspy/piper) for her voice.)
- **Cancel before it goes:** a sent message waits 1.5 s above the box with ✕ CANCEL (or Esc), so a slip never
  reaches her. `/` commands go at once.
- **Watch the work live:** streams `claude -p --output-format stream-json`, shows each helper/subagent step as it
  happens (Squad), a 2D Map of the workspace sectors, a job timer and the queue. Quick replies while she's busy.
- **Talk to her mid-job:** messages sent while she works are gathered for a few seconds and sorted: a correction
  stops the run and redoes only what it changes (background renders included), "stop" cancels with a
  done/not-done report, questions get a quick answer, new work is queued (`pepa-queue` to manage it) or done
  alongside by a helper run. She says in one line what she decided, and asks when she can't tell.
- **Stop one helper, not the job:** "stop it" about a single squad helper stops only that helper; the job and the
  other helpers carry on. Take waiting work out of the queue with its ✕ on the page and she is told, so she
  doesn't start it anyway, or push it with ⇉ to a helper run that starts right away next to the main job.
- **"What is this?":** ask about her screen while she works and the quick helper looks at her live desktop before
  it answers; it sends you the picture only when you ask to see it.
- **Energy and limits:** cost, tokens per model, and how much of your 5-hour and weekly Claude plan is left.
- **Brain picker:** model, effort, advisor model, fast mode; **GPT (Codex CLI) and Gemini backup brains** with
  automatic fallback on a Claude limit or outage, and auto-resume when the limit resets.
- **Local brain (optional):** a Qwen4 model on your own machine through [llama.cpp](https://github.com/ggml-org/llama.cpp)
  (`pepa-llm`): slower, but offline and free. Send `/local <job>`, pick it as the brain, or add it to the fallback
  order. It starts only when a job needs it and unloads after 15 idle minutes.
- **Ultracode:** a key on the page, `/ultracode on`, or the word "ultracode" in one message makes her plan the job
  as a Claude Code workflow and run it with a team of agents (`/ultracode small`, `medium` or `large` sets the team size).
- **Power key:** one key shuts everything down (the job, helpers, queue, schedules, background jobs). Nothing
  starts again, from any channel, until you press START on the page.
- **Context window = life points:** a meter in the chat box, `/compact` and auto-compact.
- **Reminders and scheduled tasks** that survive restarts (`pepa-schedule`, or `/remind 17:00 call mum`), shown on
  the Squad page. They fire only while the agent is running; overdue ones run at the next start.
- **Fresh sessions by itself:** after a few idle hours or a very large chat she starts a new session and carries the
  last messages over, so you don't have to type `/new`.
- **Backups (optional, WSL):** `pepa-backup` keeps dated, restorable copies in a Windows folder with
  [restic](https://restic.net), and local git history for the agent's memory files.
- **Background jobs** that survive restarts (`pepa-job`), a Files page, a **live Linux desktop** in the browser
  (XFCE + noVNC, sized to your window, with its sound) where she opens GUI apps, and a Skills & Tools page (skills,
  programs, MCP servers, tool switches). Turning the desktop off keeps it off; her browser carries on out of sight.
- **System page:** a task manager for her side of the PC: CPU, RAM, GPU, network and storage with live graphs, what
  each program is for her, END keys (her own parts stop the way they should, or are locked), and a folder view of
  what fills the disk with "ask Pepa what's safe to clean up". It reads nothing while the page is closed.
- **Watch visual work being built:** `pepa-blend-live scene.blend` opens a view-only Blender window on that desktop
  that reloads each time the build saves the file; `pepa-web-live DIR` does the same for a web page or three.js
  scene, reloading when a file changes.
- **X.A.N.A. attack monitor:** Claude limit blocks, low energy, failed jobs, services down, network down, job
  errors, intrusion attempts, disk/memory pressure — each a red tower on the Map that clears when its cause is gone.
- **Supercomputer feel:** Factory-teal windows, cold-start and standby animations, synthesized start-up sounds.

## How it works

```
Telegram ─┐
WhatsApp ─┼──► bot/pepa.py (Python, stdlib only) ──► claude -p  (Claude Code, in ~/pepa/workspace)
Browser ──┘        │  web server on 127.0.0.1:8790        └─ helpers / subagents, tools, MCP servers
                   └─ ui/index.html  (the Control Room: one file, no build step)
```

```
bot/pepa.py            the bot + web server            bin/            pepa-up/down, pepa-job, pepa-queue, pepa-schedule, pepa-backup, pepa-llm,
                                                                       pepa-gui, pepa-blend-live, pepa-web-live, desktop, browser, call
ui/index.html          the Control Room                whatsapp/       WhatsApp Web bridge (whatsapp-web.js) + call audio
systemd/               user services                   windows/        optional Windows launcher (app window, stops WSL on close)
workspace-template/    Pepa's operating manual (CLAUDE.md) and empty identity / memory files
```

## Quick start (Windows 11 + WSL2 Ubuntu 24.04)

1. Install Python 3.12, [Claude Code](https://claude.com/claude-code) (log in with `claude`), ffmpeg. Optional:
   Node 24 + Google Chrome (WhatsApp), `tigervnc-standalone-server xfce4 novnc python3-websockify` (live desktop),
   `npm i -g @openai/codex @google/gemini-cli` (backup brains).
2. Clone to `~/pepa`, copy `workspace-template/` to `~/pepa/workspace` and fill it in (replace `OWNER`).
3. Create `~/pepa/secrets/` (`chmod 700`): `telegram-bot-token` (from @BotFather), `telegram-allowed` (your Telegram
   user id), `wa-owner` (your WhatsApp number, digits only), optional `gemini-api-key`.
4. `cp systemd/*.service ~/.config/systemd/user/ && systemctl --user daemon-reload && ~/pepa/bin/pepa-up.sh`,
   then open **http://localhost:8790**. WhatsApp setup: [whatsapp/README.md](whatsapp/README.md).

Optional backups (WSL2): `sudo apt install restic`, put `{"windows_folder": "C:\\Users\\you\\PepaBackups"}` in
`~/pepa/secrets/backup.json`, make `workspace/` a git repo (`git init`), then
`cp systemd/pepa-backup.timer ~/.config/systemd/user/ && systemctl --user enable --now pepa-backup.timer`.
It needs passwordless `sudo` to mount the folder. The backup folder holds its own password, so treat it as secret.

Optional local brain: build [llama.cpp](https://github.com/ggml-org/llama.cpp) in `~/llama.cpp`, download a GGUF
model, install the Codex CLI (it drives the local model), and point `PEPA_LLM_MODEL` at the model file in
`~/pepa/secrets/llm.env` (all settings are listed at the top of `bin/pepa-llm`). `pepa-llm check` tells you if it
can run. Don't enable `pepa-llm.service`: Pepa starts it when a job goes to the local brain.

Optional mic: speech-to-text uses `whatsapp/stt-worker.py` ([faster-whisper](https://github.com/SYSTRAN/faster-whisper)
on a CUDA GPU; edit the model names at its top to suit your languages). Spoken answers need Piper at
`~/.local/bin/piper` and a voice at `~/models/piper/en_US-amy-medium.onnx`; without them the answer stays on the screen.

Try it without Telegram: `PEPA_STATE=/tmp/pepa-test PEPA_TELEGRAM=0 PEPA_WEB_PORT=8791 python3 bot/pepa.py`.

## Security

- Pepa runs Claude Code with `--dangerously-skip-permissions` and access to your home folder: she can do anything
  you can. Only allow-listed Telegram users and the configured WhatsApp owner can talk to her.
- The web server listens on **127.0.0.1 only**, checks the Host header (DNS rebinding), rejects cross-site POSTs
  (Origin check + an `X-Pepa` header on risky endpoints), sends a strict Content-Security-Policy and
  `X-Frame-Options: DENY`, sandboxes files it serves, caps uploads and never serves `secrets/`.
- WhatsApp uses an unofficial client (whatsapp-web.js): the number can be banned. Don't expose ports 8790, 8792 or
  6085 to a network.

## Fan project notes

- Inspired by the look and ideas of the *Code Lyoko* supercomputer screens (Factory interface, Sector 5, X.A.N.A.,
  life points, towers). All visuals here are original: drawn in CSS/canvas or the project's own Agent Pepa logo.
- The X.A.N.A. chip shows a built-in original mark. If you own an image you want there, put it at
  `ui/brand/xana-logo.png` on your machine (it's in `.gitignore`).
- The agent is powered by Anthropic's Claude via the Claude Code CLI; you need your own Claude plan.

## FAQ

**Is this an official Code Lyoko project?** No — a fan-made homage, not affiliated with the series' owners.
**Does it need a GPU?** Not for the agent itself: Claude runs in the cloud. The optional extras do: the mic's
speech-to-text and the local brain run on your own GPU (the local brain's defaults are tuned for 8 GB of video memory).
**Does it run on plain Linux?** Yes; WSL2 is only needed on Windows. The Windows launcher is optional.

---
Made by [kumarjayaranga](https://github.com/kumarjayaranga) with Agent Pepa and Claude Code.
