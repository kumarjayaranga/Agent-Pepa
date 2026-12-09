#!/usr/bin/env python3
"""Agent Pepa (Missouri Pepa): Kumar's personal assistant.

A small script around the Claude Code CLI.
Two ways in, one Pepa:
  * Telegram  (voice notes -> local Sinhala STT)
  * Web page  http://localhost:8790  (the Control Room, served by this script from ~/pepa/ui)
Both feed the same Claude session running in ~/pepa/workspace, and every message is kept
in ~/pepa/state/chat.jsonl so the web page shows the whole conversation.

* One main session (Opus, full tools) that remembers the chat. /new starts a fresh one.
* The main run streams its events (stream-json), so the page can show live status, every
  helper (subagent) step, usage, cost and the 5-hour / weekly plan limits.
* While Pepa is busy on a job, new messages get a quick side reply (Sonnet, no tools).
  If the message is new work, it is queued for after the current job.
* Fallback brains: if Claude hits its limit or is down, the job goes to GPT (Codex CLI) and then
  Gemini (Gemini CLI). If Claude already ran tools before failing, Pepa asks first (/gpt, /gemini, /local). Local = Qwen4 on this PC (bin/pepa-llm).
* /stop stops the running job. /status shows what she is doing.
* Pepa sends files by writing a line `SEND_FILE: /absolute/path` in her reply.
* The web page also has: Storage (files in ~/pepa/storage, workspace read-only) and a live Linux
  desktop (TigerVNC + noVNC, ~/pepa/bin/pepa-desktop.sh).
Standard library only.

Test instance (doesn't touch the live bot): PEPA_STATE=/tmp/x PEPA_TELEGRAM=0 PEPA_WEB_PORT=8791 python3 pepa.py
"""
import base64, hashlib, json, mimetypes, os, re, secrets, select, shutil, signal, subprocess, sys, threading, time, traceback, uuid
import urllib.request, urllib.error, urllib.parse
from collections import OrderedDict
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # pepa-send loads this file by path
import pepa_schedule
import pepa_system

HOME = Path.home()
ROOT = HOME / "pepa"
WORKSPACE = Path(os.environ.get("PEPA_WORKSPACE", ROOT / "workspace"))  # override only for test instances
UI_DIR = Path(os.environ.get("PEPA_UI", ROOT / "ui"))  # override only for test instances
STATE_DIR = Path(os.environ.get("PEPA_STATE", ROOT / "state"))
STATE_DIR.mkdir(parents=True, exist_ok=True)
SCHED = pepa_schedule.Store(STATE_DIR)  # reminders and timed tasks (bin/pepa-schedule)
STATE_FILE = STATE_DIR / "state.json"
LOG_FILE = STATE_DIR / "pepa.log"
CHAT_LOG = STATE_DIR / "chat.jsonl"
USAGE_LOG = STATE_DIR / "usage.jsonl"
HELPERS_LOG = STATE_DIR / "helpers.jsonl"
LIMITS_FILE = STATE_DIR / "limits.json"
SETTINGS_FILE = STATE_DIR / "settings.json"
STDERR_LOG = STATE_DIR / "claude-stderr.log"
STORAGE = ROOT / "storage"
INBOUND = WORKSPACE / "media" / "inbound"
TOKEN = (ROOT / "secrets" / "telegram-bot-token").read_text().strip()
_allowed_file = ROOT / "secrets" / "telegram-allowed"  # Telegram user id(s) allowed to talk to Pepa, comma-separated
ALLOWED = {int(x) for x in os.environ.get("PEPA_ALLOWED", _allowed_file.read_text().strip() if _allowed_file.exists() else "").split(",") if x.strip()}
KUMAR_CHAT = sorted(ALLOWED)[0] if ALLOWED else 0  # the owner's chat (first allowed id); 0 = nobody
TELEGRAM_ON = os.environ.get("PEPA_TELEGRAM", "1") != "0"
CLAUDE = os.environ.get("PEPA_CLAUDE", str(HOME / ".local/bin/claude"))
CODEX = os.environ.get("PEPA_CODEX", str(HOME / ".npm-global/bin/codex"))
GEMINI = os.environ.get("PEPA_GEMINI", str(HOME / ".npm-global/bin/gemini"))
LLM = os.environ.get("PEPA_LLM", str(HOME / "pepa/bin/pepa-llm"))  # local brain: Qwen4 on llama.cpp, driven through Codex CLI
LLM_URL = f"http://127.0.0.1:{os.environ.get('PEPA_LLM_PORT', '8793')}/v1"
LLM_ALIAS = os.environ.get("PEPA_LLM_ALIAS", "qwen4-35b-a3b")
BACKUPS = ("gpt", "gemini", "local")
TOOL_PATH = f"{HOME}/pepa/bin:{HOME}/.npm-global/bin:{HOME}/.local/node/bin:{HOME}/.local/bin:" + os.environ.get("PATH", "/usr/bin:/bin")


def brain_env():
    """Environment for Pepa's brains: her tools on PATH, and GUI apps go to the live desktop (display :5)."""
    env = {**os.environ, "PATH": TOOL_PATH, "DISPLAY": ":5"}
    env.pop("WAYLAND_DISPLAY", None)
    # Squad helpers that are still working when Pepa's own turn ends: wait for them however long they take. Claude
    # Code's default stops them 10 minutes after the last turn (2026-12-08: it cut off Kumar's 3D character helper
    # with nothing made). /stop still ends the run and everything in it.
    env.setdefault("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "0")
    if job.get("source"):  # pepa-job records which chat a background job was started from (for auto-resume)
        env["PEPA_SOURCE"] = job["source"]
        env["PEPA_TASK"] = (job.get("task") or "")[:300]
    return env
STT = str(HOME / ".local/bin/sinhala-local-stt")
WA_URL = os.environ.get("PEPA_WA_URL", "http://127.0.0.1:8792")   # WhatsApp bridge (~/pepa/whatsapp/bridge.js, pepa-wa.service)
WA_TOKEN_FILE = ROOT / "secrets" / "wa-token"
DESKTOP = Path(os.environ.get("PEPA_DESKTOP_SCRIPT") or ROOT / "bin" / "pepa-desktop.sh")  # override only for test instances
WEB_HOST = os.environ.get("PEPA_WEB_HOST", "127.0.0.1")
WEB_PORT = int(os.environ.get("PEPA_WEB_PORT", "8790"))
API = f"https://api.telegram.org/bot{TOKEN}"

DEFAULTS = {
    "main_model": os.environ.get("PEPA_MODEL", "claude-opus-5-5"),
    "side_model": os.environ.get("PEPA_SIDE_MODEL", "claude-sonnet-5-5"),
    "quick_replies": True,
    "smart_interrupts": True,   # while busy: understand Kumar's messages (change / cancel / chat / new work) and act on them
    "gather_secs": 6,           # wait this long after his last message (while busy) so several short ones count as one
    "parallel_helpers": True,   # small, unrelated new work may run alongside the main job as a helper run
    "max_queue": 5,
    "fallback": True,
    "fallback_order": ["gpt", "gemini"],
    "gpt_model": "",       # empty = the Codex CLI's default model
    "gemini_model": "",    # empty = the Gemini CLI's default model
    "telegram": True,
    "effort": "high",      # low / medium / high / xhigh / max (always passed to Claude Code)
    "fast_mode": False,    # Claude Code fast mode (faster output, uses limits faster)
    "brain": "claude",     # which brain runs jobs: claude / gpt / gemini / local
    "advisor": "fable",    # Claude Code advisor (a stronger model Pepa consults): off / fable / opus / sonnet
    "auto_new_idle_hours": 3,       # start a fresh session automatically after this many hours without chat (0 = off)
    "auto_new_tokens": 250000,      # ...or when the session's context grows past this many tokens (0 = off)
    "auto_compact": 80,    # compact the session after a job when the context window is this % full (0 = only Claude Code's own)
    "zena_off": [],        # ZENA incident kinds switched off on the Sector 5 page
    "zena_energy": 15,     # ZENA: energy (5-hour / weekly limit) low below this % left
    "zena_sound": True,    # ZENA: alarm sound on the page when a tower activates
    "zena_telegram": True, # ZENA: tell Kumar on Telegram when a serious tower activates
    "whatsapp": True,      # answer the owner on WhatsApp (Pepa's own number via WhatsApp Web; owner in secrets/wa-owner)
    "disabled_tools": [],  # Claude Code built-in tools Pepa may not use (--disallowedTools), set on the Skills & Tools page
    "ultracode": False,        # Claude Code ultracode: Pepa writes and runs a workflow (a team of agents) for every real job
    "workflow_size": "small",  # how big those teams may get: small (under 5 agents) / medium (under 10) / large (under 50)
    "voice_replies": True,     # mic: read Pepa's answer aloud on the page when Kumar spoke to her
    "voice_send": True,        # mic: send what he said straight away (False = put it in the message box to check first)
}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
ADVISORS = ("off", "fable", "opus", "sonnet")
WF_SIZES = ("small", "medium", "large")
UC_WORD = re.compile(r"(?i)\bultracode\b")  # the word in one of Kumar's messages = ultracode for that job only
FEATURES = ("voice", "ultracode", "power", "workcard", "look", "queuepush", "desksound", "system", "sysend")  # what this bot can do, so a newer page can hide what an older bot can't
GEMINI_MODELS = ["gemini-2.5-pro", "gemini-2.5-flash", "gemini-3-pro-preview", "gemini-3-flash-preview",
                 "gemini-3.1-pro-preview", "gemini-3.1-flash-lite", "gemini-3.5-flash"]  # names known to Gemini CLI 0.72


def gpt_models():
    """Models the Codex CLI offers this ChatGPT account (from its own cache)."""
    try:
        d = json.loads((HOME / ".codex" / "models_cache.json").read_text())
        return [{"id": m.get("slug"), "name": m.get("display_name") or m.get("slug")}
                for m in d.get("models", []) if m.get("visibility") == "list" and m.get("slug")]
    except Exception:
        return []

lock = threading.Lock()
chat_lock = threading.Lock()
live_lock = threading.Lock()
file_lock = threading.Lock()
state = {"offset": 0, "session_id": None, "context": None}
job = {"proc": None, "task": None, "source": None, "started": None, "queue": [], "stopped": False,
       "provider": None, "last_failed": None,
       "claude_turn": False,   # a main Claude turn is running (the only thing a change can stop and redo)
       "changes": [], "changes_new": [],  # Kumar's changes to this job: applied / waiting to be applied
       "cancel": None, "since": None}     # a cancel in progress; when this job first started (iso)
side = {"busy": 0}
recent = []  # last few chat lines for the side replies and the fallback brains
live = {"phase": "idle", "doing": "", "model": None, "provider": None, "tools": 0, "job_id": None,
        "started_ts": None, "helpers": OrderedDict(), "main_steps": [],
        "resumed": {},  # original Agent call id -> the Squad record of that helper's latest resume
        "advisor": {"calls": 0, "status": "idle", "since": None, "last_secs": None, "total_secs": 0}}


def log(*a):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} " + " ".join(str(x) for x in a)
    print(line, flush=True)
    with open(LOG_FILE, "a") as f:
        f.write(line + "\n")


def load_state():
    if STATE_FILE.exists():
        state.update(json.loads(STATE_FILE.read_text()))


_state_lock = threading.RLock()


def save_state():
    """Several threads save the state (jobs, the message inbox, background-job checks): one at a time."""
    with _state_lock:
        for _ in range(3):
            try:
                data = json.dumps(state)
                break
            except RuntimeError:  # another thread changed the state mid-dump; try again
                time.sleep(0.01)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(data)
        tmp.replace(STATE_FILE)


def settings():
    s = dict(DEFAULTS)
    try:
        s.update(json.loads(SETTINGS_FILE.read_text()))
    except Exception:
        pass
    if s.get("effort") not in EFFORTS:  # older settings had "" for "CLI default"
        s["effort"] = DEFAULTS["effort"]
    return s


def save_settings(new):
    s = settings()
    for k, v in new.items():
        if k in DEFAULTS and type(v) is type(DEFAULTS[k]):
            if k == "effort" and v not in EFFORTS:
                continue
            if k == "brain" and v not in ("claude",) + BACKUPS:
                continue
            if k == "advisor" and v not in ADVISORS:
                continue
            if k == "workflow_size" and v not in WF_SIZES:
                continue
            if k == "fallback_order":
                v = [x for x in dict.fromkeys(v) if x in BACKUPS]
            if k == "disabled_tools":
                v = sorted({x for x in v if isinstance(x, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,60}", x)})
            s[k] = v
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(SETTINGS_FILE)
    return s


def append_jsonl(path, obj):
    with file_lock:
        with open(path, "a") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")


def read_jsonl(path, since=None):
    out = []
    if not path.exists():
        return out
    with open(path) as f:
        for line in f:
            try:
                e = json.loads(line)
            except Exception:
                continue
            if since and e.get("t", "") < since:
                continue
            out.append(e)
    return out


# ---------------- chat history (shared by Telegram, web page and pepa-send) ----------------
_last_id = [0]


def post(role, text="", files=(), source="telegram", provider=None, kind=None, reply=None):
    """Append one message to the shared chat log. role: kumar | pepa | system."""
    with chat_lock:
        mid = max(int(time.time() * 1000), _last_id[0] + 1)
        _last_id[0] = mid
        entry = {"id": mid, "t": datetime.now().isoformat(timespec="seconds"), "role": role,
                 "text": text or "", "files": [str(f) for f in files], "source": source}
        if provider:
            entry["provider"] = provider
        if kind:
            entry["kind"] = kind
        if reply:
            entry["reply"] = reply
        with open(CHAT_LOG, "a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    if text and role in ("kumar", "pepa"):
        recent.append(f"{'Kumar' if role == 'kumar' else 'Pepa'}: {text[:600]}")
        del recent[:-12]
    return entry


def read_chat(after=0, limit=300):
    if not CHAT_LOG.exists():
        return []
    out = []
    with open(CHAT_LOG) as f:
        for line in f:
            try:
                e = json.loads(line)
            except Exception:
                continue
            if e["id"] > after:
                out.append(e)
    return out[-limit:]


# ---------------- Telegram ----------------
def tg(method, timeout=70, **params):
    data = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None}).encode()
    req = urllib.request.Request(f"{API}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())["result"]


def tg_upload(method, field, path, chat_id, caption=None):
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in (("chat_id", str(chat_id)), ("caption", caption)):
        if v:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
    name = os.path.basename(path).replace('"', "")
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
                 f"Content-Type: {ctype}\r\n\r\n".encode() + Path(path).read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"{API}/{method}", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read())


def telegram_enabled():
    return TELEGRAM_ON and settings().get("telegram", True)


def tg_text(chat_id, text):
    if not telegram_enabled():
        return
    text = (text or "").strip()
    while text:
        chunk = text[:4000]
        if len(text) > 4000:
            cut = chunk.rfind("\n")
            chunk = chunk[:cut] if cut > 1000 else chunk
        try:
            tg("sendMessage", chat_id=chat_id, text=chunk, disable_web_page_preview="true")
        except Exception as e:
            log("sendMessage failed:", e)
        text = text[len(chunk):].lstrip()


AUDIO_EXTS = (".mp3", ".m4a", ".wav", ".flac", ".ogg", ".oga", ".opus", ".aac", ".aiff", ".aif", ".wma")
MEDIA_CACHE = STATE_DIR / "media-cache"


def audio_codec(p):
    try:
        return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
                               "-of", "default=nw=1:nk=1", str(p)], capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception:
        return ""


def tg_playable_audio(p):
    """Make a high-quality MP3 copy (cached) that Telegram plays inline. Falls back to the original."""
    st = p.stat()
    key = uuid.uuid5(uuid.NAMESPACE_URL, f"{p}|{st.st_size}|{st.st_mtime_ns}").hex[:16]
    out = MEDIA_CACHE / key / (p.stem + ".mp3")
    if out.is_file() and out.stat().st_size:
        return out
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(p), "-vn", "-c:a", "libmp3lame", "-q:a", "0", str(out)],
                           capture_output=True, text=True, timeout=300)
        if r.returncode == 0 and out.is_file() and out.stat().st_size:
            return out
        log("audio convert failed:", p, r.stderr[-300:])
    except Exception as e:
        log("audio convert failed:", p, e)
    return p


def tg_file(chat_id, path):
    if not telegram_enabled():
        return
    p = Path(path).expanduser()
    if not p.is_file():
        tg_text(chat_id, f"(couldn't find file to send: {path})")
        return
    if p.stat().st_size > 49 * 1024 * 1024:
        tg_text(chat_id, f"File is too big for Telegram (over 50 MB). It's on the web page: {p}")
        return
    ext = p.suffix.lower()
    if ext in AUDIO_EXTS and ext not in (".mp3", ".m4a") and not (ext in (".ogg", ".oga", ".opus") and audio_codec(p) == "opus"):
        p = tg_playable_audio(p)  # Telegram only plays MP3/M4A (music) or Opus (voice) inline
        ext = p.suffix.lower()
    if ext in (".jpg", ".jpeg", ".png", ".webp") and p.stat().st_size < 10 * 1024 * 1024:
        method, field = "sendPhoto", "photo"
    elif ext in (".mp4", ".mov", ".m4v"):
        method, field = "sendVideo", "video"
    elif ext in (".mp3", ".m4a"):
        method, field = "sendAudio", "audio"
    elif ext in (".ogg", ".oga", ".opus"):
        method, field = "sendVoice", "voice"
    else:
        method, field = "sendDocument", "document"
    try:
        tg_upload(method, field, str(p), chat_id)
    except Exception as e:
        log("upload failed, retrying as document:", e)
        try:
            tg_upload("sendDocument", "document", str(p), chat_id)
        except Exception as e2:
            tg_text(chat_id, f"(couldn't send {p.name}: {e2})")


def say(text="", files=(), source="telegram", role="pepa", provider=None, kind=None):
    """Pepa says something: log it for the web page, and send to Telegram if that's where it belongs."""
    text = (text or "").strip()
    if not text and not files:
        return
    post(role, text, files, source, provider, kind)
    if source == "whatsapp":
        out = f"[{provider.upper()} backup] {text}" if provider and provider != "claude" and text else text
        threading.Thread(target=wa_send, args=(out, list(files)), daemon=True).start()
    if source in ("telegram", "notify"):
        tg_out = text
        if provider and provider != "claude" and text:
            tg_out = f"[{provider.upper()} backup] {text}"
        if tg_out:
            tg_text(KUMAR_CHAT, tg_out)
        for f in files:
            tg_file(KUMAR_CHAT, f)


def deliver(reply, source, provider="claude"):
    files = re.findall(r"^\s*SEND_FILE:\s*(.+?)\s*$", reply or "", flags=re.M)
    text = re.sub(r"^\s*SEND_FILE:.*$\n?", "", reply or "", flags=re.M).strip()
    if text == "NO_REPLY":
        text = ""
    say(text, files, source, provider=provider)


def typing_loop(stop_evt):
    while not stop_evt.is_set():
        try:
            tg("sendChatAction", timeout=15, chat_id=KUMAR_CHAT, action="typing")
        except Exception:
            pass
        stop_evt.wait(4.5)


# ---------------- WhatsApp (bridge service pepa-wa) ----------------
def wa_token():
    try:
        return WA_TOKEN_FILE.read_text().strip()
    except Exception:
        return ""


def wa_call(path, payload=None, timeout=120):
    """Talk to the WhatsApp bridge. Returns its JSON (or {"error": ...})."""
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(WA_URL + path, data=data, method="GET" if payload is None else "POST",
                                 headers={"X-Pepa-WA": wa_token(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}") or {"error": f"HTTP {e.code}"}
        except Exception:
            return {"error": f"HTTP {e.code}"}
    except Exception as e:
        return {"error": f"bridge not running ({e.__class__.__name__})"}


def wa_send(text="", files=()):
    if not settings().get("whatsapp", True):
        return
    text = (text or "").strip()
    chunks = []
    while text:  # keep each message readable
        chunk = text[:3500]
        if len(text) > 3500:
            cut = chunk.rfind("\n")
            chunk = chunk[:cut] if cut > 800 else chunk
        chunks.append(chunk)
        text = text[len(chunk):].lstrip()
    chunks = chunks or [""]
    for i, c in enumerate(chunks):
        r = wa_call("/send", {"text": c, "files": [str(f) for f in files] if i == len(chunks) - 1 else []}, timeout=300)
        if r.get("error"):
            log("whatsapp send failed:", r["error"])


def wa_typing_loop(stop_evt):
    while not stop_evt.is_set():
        wa_call("/typing", {"on": True}, timeout=10)
        stop_evt.wait(8)
    wa_call("/typing", {"on": False}, timeout=10)


def handle_whatsapp(data):
    """A message from Kumar's WhatsApp (the bridge only forwards Kumar's own chat)."""
    if is_off():
        post("kumar", (data.get("text") or "").strip() or "[file]", source="whatsapp")
        return off_reply("whatsapp")
    text = (data.get("text") or "").strip()
    files = [f for f in data.get("files", []) if Path(f).is_file()]
    if text and not files and command(text, "whatsapp"):
        return
    notes, shown = [], text
    for f in files:
        if data.get("voice"):
            heard = ""
            try:
                heard = subprocess.run([STT, f], capture_output=True, text=True, timeout=300).stdout.strip()
            except Exception as e:
                log("stt failed:", e)
            notes.append(f"[voice note saved at {f}]")
            notes.append(f"[local Sinhala speech-to-text heard: \"{heard}\" (may contain mistakes; "
                         "if it is English or looks garbled, transcribe the audio file yourself)]"
                         if heard else "[local speech-to-text returned nothing; transcribe the audio file yourself]")
            if heard and not text:
                shown = f"🎤 {heard}"
        else:
            kind = {"image": "photo", "video": "video", "document": "document", "sticker": "sticker"}.get(data.get("type"), "file")
            notes.append(f"[{kind} saved at {f}]")
    if data.get("quoted"):
        notes.append(f"[replying to: \"{data['quoted']}\"]")
    body = " ".join([text] + notes).strip()
    if not body:
        return
    post("kumar", shown, files, "whatsapp")
    if data.get("type") == "call":  # a live call turn: already one full sentence, and the caller is waiting
        submit_now(body, "whatsapp")
    else:
        submit(body, "whatsapp", files)


def download(file_id, dest_dir, fallback_name):
    info = tg("getFile", file_id=file_id)
    rel = info["file_path"]
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = Path(fallback_name).name if fallback_name else Path(rel).name
    dest = dest_dir / f"{datetime.now():%H%M%S}-{name}"
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{TOKEN}/{rel}", timeout=300) as r:
        dest.write_bytes(r.read())
    return dest


# ---------------- live record (what the page shows) ----------------
TARGET_KEYS = ("file_path", "command", "pattern", "url", "path", "query", "description", "prompt", "notebook_path")


def target_of(inp):
    if not isinstance(inp, dict):
        return ""
    for k in TARGET_KEYS:
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            v = v.strip().replace(str(WORKSPACE) + "/", "").replace(str(HOME), "~")
            return v.splitlines()[0][:220]
    return ""


def result_text(content):
    if isinstance(content, list):
        content = " ".join(c.get("text", "") for c in content if isinstance(c, dict))
    s = str(content or "").strip()
    lines = [l for l in s.splitlines() if l.strip()]
    first = lines[0] if lines else ""
    more = f" (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
    return (first[:180] + more) if first else "(empty)"


def now_iso():
    return datetime.now().isoformat(timespec="seconds")


def live_reset(task, source, provider, model):
    with live_lock:
        live.update(phase="thinking", doing="", model=model, provider=provider, tools=0,
                    job_id=uuid.uuid4().hex[:10], started_ts=time.time(), main_steps=[],
                    advisor={"calls": 0, "status": "idle", "since": None, "last_secs": None, "total_secs": 0})
        # keep only today's finished helpers from earlier jobs
        today = datetime.now().strftime("%Y-%m-%d")
        for hid in list(live["helpers"]):
            h = live["helpers"][hid]
            if not h["started"].startswith(today):
                del live["helpers"][hid]


def helper_resumed(e):
    """A task_started for a helper Pepa resumed. It keeps its agent id (task_id) but has no Agent call in this run,
    so it gets a Squad record of its own here, keyed by the SendMessage call. Called with live_lock held."""
    helpers, tid, task_id = live["helpers"], e["tool_use_id"], e["task_id"]
    old = next((h for h in reversed(list(helpers.values())) if h.get("task_id") == task_id), None)
    if not old:  # started before the bot's last restart: look in today's log
        try:
            old = next((r for r in reversed(read_jsonl(HELPERS_LOG)) if r.get("task_id") == task_id), None)
        except Exception:
            old = None
    old = old or {}
    for k in [k for k, v in live["resumed"].items() if v == old.get("id")]:  # resumed before: follow the newest
        live["resumed"][k] = tid
    orig = old.get("resumed_from") or old.get("id")
    if orig:
        live["resumed"][orig] = tid
    name = e.get("description") or old.get("description") or "Helper"
    helpers[tid] = {
        "id": tid, "job_id": live["job_id"], "task_id": task_id, "resumed_from": orig,
        "description": name if name.endswith("(resumed)") else f"{name} (resumed)",
        "prompt": (e.get("prompt") or "")[:6000], "tier": old.get("tier") or "inherit", "model": old.get("model"),
        "type": e.get("subagent_type") or old.get("type") or "general-purpose", "background": True,
        "status": "running", "started": now_iso(), "ended": None, "tokens": 0, "tool_uses": 0,
        "doing": "Picking the work back up…", "summary": None,
        "steps": [{"t": now_iso(), "kind": "start", "name": "Resumed", "target": "by Pepa"}],
    }
    return helpers[tid]


def helper_finish(h, status, summary=None):
    if h["status"] in ("completed", "failed", "killed"):
        if summary and not h.get("summary"):  # the summary can arrive after the status
            h["summary"] = summary[:4000]
            append_jsonl(HELPERS_LOG, {**h, "t": h["started"], "update": True})
        return
    if h.get("stop_asked") and status == "completed":  # Kumar stopped this one helper (stop_helper)
        status = "killed"
    h["status"] = status
    h["ended"] = now_iso()
    if summary:
        h["summary"] = summary[:4000]
    h["doing"] = ""
    rec = dict(h)
    rec["t"] = h["started"]
    append_jsonl(HELPERS_LOG, rec)


WF_STATE = {"done": "completed", "error": "failed", "failed": "failed", "cancelled": "killed"}


def ms_iso(ms):
    try:
        return datetime.fromtimestamp(ms / 1000).isoformat(timespec="seconds")
    except Exception:
        return now_iso()


def workflow_name(inp):
    """What to call a Workflow tool call: the saved workflow's name, or the name in the script's meta block."""
    if not isinstance(inp, dict):
        return ""
    if isinstance(inp.get("name"), str) and inp["name"].strip():
        return inp["name"].strip()[:120]
    m = re.search(r"name:\s*['\"]([^'\"\n]{1,120})['\"]", str(inp.get("script") or ""))
    if m:
        return m.group(1)
    return Path(str(inp.get("scriptPath") or "")).stem[:120]


def workflow_agents(h, prog, final=None):
    """A workflow's progress list -> one Squad helper per agent. Call with live_lock held.
    final: the status for agents still marked running when the workflow itself has ended."""
    helpers = live["helpers"]
    h["phases"] = [str(p.get("title") or "") for p in prog if isinstance(p, dict) and p.get("type") == "workflow_phase"]
    for a in prog:
        if not isinstance(a, dict) or a.get("type") != "workflow_agent":
            continue
        hid = f"{h['id']}:{a.get('index')}"
        c = helpers.get(hid)
        if not c:
            c = helpers[hid] = {
                "id": hid, "job_id": h["job_id"], "task_id": None, "parent": h["id"],
                "description": str(a.get("label") or f"agent {a.get('index')}")[:200],
                "prompt": str(a.get("promptPreview") or "")[:6000],
                "tier": "inherit", "model": a.get("model"), "type": "workflow agent", "phase": a.get("phaseTitle"),
                "background": True, "status": "running", "started": ms_iso(a.get("startedAt") or a.get("queuedAt") or 0),
                "ended": None, "tokens": 0, "tool_uses": 0, "doing": "Waiting for a free slot…", "summary": None,
                "steps": [{"t": now_iso(), "kind": "start", "name": "Started",
                           "target": f"by the workflow \"{h.get('description') or 'workflow'}\""
                                     + (f" · phase {a.get('phaseTitle')}" if a.get("phaseTitle") else "")}],
            }
        if c["status"] != "running":
            continue
        c["model"] = a.get("model") or c["model"]
        c["tokens"] = a.get("tokens") or c["tokens"]
        c["tool_uses"] = max(c["tool_uses"], a.get("toolCalls") or 0)
        if a.get("startedAt"):
            c["doing"] = f"Working ({c['tool_uses']} tool call{'' if c['tool_uses'] == 1 else 's'} so far)"
        st = "killed" if a.get("skipped") else WF_STATE.get(str(a.get("state")))
        if st or final:
            out = a.get("error") if (st or final) == "failed" and a.get("error") else a.get("resultPreview")
            if out:
                c["steps"].append({"t": now_iso(), "kind": "note", "text": str(out)[:600]})
            helper_finish(c, st or final, str(out) if out else None)


def workflow_close(h, status):
    """The workflow ended: nothing of it is still running. Call with live_lock held."""
    for c in live["helpers"].values():
        if c.get("parent") == h["id"] and c["status"] == "running":
            helper_finish(c, "completed" if status == "completed" else status)


def handle_event(e, ctx):
    """One stream-json event from the main Claude run -> live record / usage / limits."""
    t = e.get("type")
    parent = e.get("parent_tool_use_id")
    with live_lock:
        helpers = live["helpers"]
        if t == "system":
            st = e.get("subtype")
            if st == "init" and e.get("model"):
                live["model"] = e["model"]
            if st == "init":
                save_loadout(e)
            if st == "status" and e.get("status") == "compacting":
                live["phase"] = "compacting"
                live["doing"] = "Compacting the context window…"
            if st == "compact_boundary":
                ctx["compact"] = e.get("compact_metadata") or {}
                live["phase"] = "working"
            if st == "background_tasks_changed":  # workflows and background helpers this run is still waiting for
                ctx["bg"] = len(e.get("tasks") or [])
            tid = e.get("tool_use_id")
            h = helpers.get(tid) if tid else None
            if st == "task_updated":
                for hh in helpers.values():
                    if hh.get("task_id") == e.get("task_id"):
                        h = hh
            if (not h and st == "task_started" and tid and e.get("task_id") and e.get("task_type") == "local_agent"
                    and not e.get("owned_by_subagent")):
                h = helper_resumed(e)  # Pepa picked an earlier helper back up (SendMessage to its agent id)
            if not h:
                return
            wf = h.get("type") == "workflow"
            if st == "task_started":
                h["task_id"] = e.get("task_id")
                h["background"] = bool(e.get("is_backgrounded")) or wf  # a workflow always runs in the background
                if wf and e.get("description"):
                    h["description"] = str(e["description"])[:200]
            elif st == "task_progress":
                u = e.get("usage") or {}
                h["tokens"] = u.get("total_tokens", h["tokens"])
                h["tool_uses"] = max(h["tool_uses"], u.get("tool_uses", 0))
                h["doing"] = e.get("description") or h["doing"]
                if wf:
                    if isinstance(e.get("workflow_progress"), list):
                        workflow_agents(h, e["workflow_progress"])
                    kids = [c for c in helpers.values() if c.get("parent") == h["id"]]
                    going = sum(1 for c in kids if c["status"] == "running")
                    live["phase"] = "working"
                    live["doing"] = (f"Workflow \"{h['description']}\": {going} of {len(kids)} agent"
                                     f"{'' if len(kids) == 1 else 's'} working")[:200]
            elif st == "task_notification":
                u = e.get("usage") or {}
                if u.get("total_tokens"):
                    h["tokens"] = u["total_tokens"]
                status_ = e.get("status") or "completed"
                if wf:
                    if isinstance(e.get("workflow_progress"), list):
                        workflow_agents(h, e["workflow_progress"], final=status_)
                    workflow_close(h, status_)
                    live["doing"] = f"Workflow \"{h['description']}\" finished; reading the results"[:200]
                helper_finish(h, status_, e.get("summary"))
            elif st == "task_updated":
                patch = e.get("patch") or {}
                if patch.get("status") in ("failed", "killed"):
                    if wf:
                        workflow_close(h, patch["status"])
                    helper_finish(h, patch["status"])
                # "completed" waits for task_notification / the tool result, which carry the summary
            return
        if t == "rate_limit_event":
            info = e.get("rate_limit_info") or {}
            w = info.get("unifiedWindows") or {}
            lim = {"t": now_iso(), "status": info.get("status"), "type": info.get("rateLimitType"),
                   "overage": info.get("isUsingOverage")}
            for k in ("five_hour", "seven_day"):
                if k in w:
                    lim[k] = {"used": w[k].get("utilization"), "resets": w[k].get("resetsAt"),
                              "status": w[k].get("status")}
            if info.get("status") == "rejected":
                ctx["limited"] = True
            try:
                LIMITS_FILE.write_text(json.dumps(lim))
            except Exception:
                pass
            return
        if t == "result":
            # One run can end more than one turn: with a workflow or a background helper going, Claude Code answers,
            # waits, then answers again when that work reports back. Every answer must reach Kumar, not only the last.
            prev = ctx.get("result")
            if prev and not prev.get("is_error") and str(prev.get("result") or "").strip() and not ctx.get("said_last"):
                ctx.setdefault("interim", []).append(prev["result"])
            ctx["result"] = e
            ctx["said_last"] = False
            if ctx.get("bg") and not e.get("is_error") and str(e.get("result") or "").strip():
                ctx.setdefault("interim", []).append(e["result"])  # more work is still going: say this now, don't hold it
                ctx["said_last"] = True
            return
        msg = e.get("message") if isinstance(e.get("message"), dict) else {}
        content = msg.get("content") or []
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if t == "assistant" and not parent:
            u = msg.get("usage") or {}
            if u:
                ctx["context"] = (u.get("input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                                  + u.get("cache_creation_input_tokens", 0) + u.get("output_tokens", 0))
            for c in content:
                if c.get("type") == "server_tool_use" and c.get("name") == "advisor":
                    adv = live["advisor"]
                    adv.update(calls=adv["calls"] + 1, status="consulting", since=time.time(), call_id=c.get("id"))
                    live["phase"] = "working"
                    live["doing"] = f"Asking {settings().get('advisor', 'the advisor').capitalize()} (advisor)…"
                    live["main_steps"].append({"t": now_iso(), "name": "Advisor", "id": c.get("id"),
                                               "target": f"{settings().get('advisor', '')} · ask #{adv['calls']}"})
                    continue
                if c.get("type") == "advisor_tool_result":  # the advice itself comes back encrypted: only timing is visible
                    adv = live["advisor"]
                    secs = round(time.time() - adv["since"], 1) if adv.get("since") else None
                    err = "error" in str((c.get("content") or {}).get("type", ""))
                    adv.update(status="idle", since=None, last_secs=secs, total_secs=round(adv["total_secs"] + (secs or 0), 1))
                    for st_ in reversed(live["main_steps"]):
                        if st_.get("name") == "Advisor" and st_.get("id") == c.get("tool_use_id"):
                            st_["res"] = ("advisor error" if err else "advice received") + (f" in {secs:.0f} s" if secs else "")
                            st_["error"] = err
                            break
                    live["doing"] = "Got the advisor's answer"
                    continue
                if c.get("type") == "tool_use":
                    ctx["tools"] += 1
                    live["tools"] = ctx["tools"]
                    live["phase"] = "working"
                    inp = c.get("input") or {}
                    wf_name = workflow_name(inp) if c.get("name") == "Workflow" else ""
                    live["doing"] = f"{c.get('name')} {wf_name or target_of(inp)}".strip()[:200]
                    live["main_steps"].append({"t": now_iso(), "name": c.get("name"), "target": wf_name or target_of(inp)})
                    del live["main_steps"][:-60]
                    if c.get("name") == "Workflow":  # a team of agents run by a script; its agents arrive as progress events
                        helpers[c["id"]] = {
                            "id": c["id"], "job_id": live["job_id"], "task_id": None,
                            "description": wf_name or "Workflow",
                            "prompt": str(inp.get("script") or inp.get("scriptPath") or inp.get("name") or "")[:6000],
                            "tier": "inherit", "model": None, "type": "workflow", "background": True,
                            "status": "running", "started": now_iso(), "ended": None,
                            "tokens": 0, "tool_uses": 0, "doing": "Starting the agents…", "summary": None, "phases": [],
                            "steps": [{"t": now_iso(), "kind": "start", "name": "Started", "target": "by Pepa (workflow)"}],
                        }
                    if c.get("name") in ("Agent", "Task") and c["id"] not in helpers:
                        helpers[c["id"]] = {
                            "id": c["id"], "job_id": live["job_id"], "task_id": None,
                            "description": inp.get("description") or "Helper",
                            "prompt": (inp.get("prompt") or "")[:6000],
                            "tier": (inp.get("model") or "inherit"), "model": None,
                            "type": inp.get("subagent_type") or "general-purpose",
                            "background": bool(inp.get("run_in_background")),
                            "status": "running", "started": now_iso(), "ended": None,
                            "tokens": 0, "tool_uses": 0, "doing": "Starting…", "summary": None,
                            "steps": [{"t": now_iso(), "kind": "start", "name": "Started", "target": "by Pepa"}],
                        }
                elif c.get("type") == "text" and c.get("text", "").strip():
                    live["doing"] = "Writing…"
            return
        parent = live["resumed"].get(parent, parent)
        if parent and parent in helpers:
            h = helpers[parent]
            if t == "assistant":
                if msg.get("model"):
                    h["model"] = msg["model"]
                for c in content:
                    if c.get("type") == "tool_use":
                        h["tool_uses"] += 1
                        h["steps"].append({"t": now_iso(), "kind": "tool", "id": c.get("id"),
                                           "name": c.get("name"), "target": target_of(c.get("input"))})
                        h["doing"] = f"{c.get('name')} {target_of(c.get('input'))}"[:160]
                    elif c.get("type") == "text" and c.get("text", "").strip():
                        h["steps"].append({"t": now_iso(), "kind": "note", "text": c["text"].strip()[:600]})
                del h["steps"][:-300]
            elif t == "user":
                for c in content:
                    if c.get("type") == "tool_result":
                        for s in reversed(h["steps"]):
                            if s.get("id") == c.get("tool_use_id"):
                                s["res"] = result_text(c.get("content"))
                                s["error"] = bool(c.get("is_error"))
                                break
            return
        if t == "user" and not parent:
            for c in content:
                if c.get("type") == "tool_result" and c.get("tool_use_id") in helpers:
                    h = helpers[c["tool_use_id"]]
                    if not h["background"]:
                        helper_finish(h, "failed" if c.get("is_error") else "completed",
                                      h.get("summary") or result_text(c.get("content")))


USAGE_KEYS = ("in", "out", "cache_read", "cache_write", "cost")


def usage_delta(sid, cost, models):
    """Claude Code reports cost and per-model usage as running totals for the whole conversation when a session is
    resumed. Turn them into what this one run added (the last totals per session live in state.json)."""
    bases = state.setdefault("usage_base", {})
    base = bases.get(sid)
    bases.clear()  # only the current conversation matters
    bases[sid] = {"cost": cost or 0, "models": models}
    save_state()
    if not base or (cost or 0) < base.get("cost", 0) - 1e-6:  # first run of this conversation (or the CLI reset its totals)
        return cost, models
    out = {}
    for m, u in models.items():
        b = base["models"].get(m) or {}
        du = {k: max(0, (u.get(k) or 0) - (b.get(k) or 0)) for k in USAGE_KEYS}
        if any(du.values()):
            out[m] = du
    return round((cost or 0) - base.get("cost", 0), 6), out


def migrate_usage_to_deltas():
    """One-time fix of usage.jsonl written before 2026-12-03: main/compact runs stored the conversation's running
    totals, so every resumed job re-counted all earlier ones. Keeps the original as usage.jsonl.bak-running-totals."""
    if state.get("usage_delta_migrated") or not USAGE_LOG.exists():
        return
    lines = USAGE_LOG.read_text().splitlines()
    shutil.copy2(USAGE_LOG, USAGE_LOG.with_name("usage.jsonl.bak-running-totals"))
    last, cur_sid, out, fixed = {}, None, [], 0
    for ln in lines:
        try:
            r = json.loads(ln)
        except Exception:
            out.append(ln)
            continue
        if r.get("kind") in ("main", "compact") and r.get("provider", "claude") == "claude" and r.get("models") is not None \
                and not r.get("delta"):
            sid = r.get("session") or cur_sid
            if r.get("kind") == "main" and r.get("session"):
                cur_sid = r["session"]
            cum_cost, cum_models = r.get("cost") or 0, r.get("models") or {}
            b = last.get(sid)
            if sid and b and cum_cost >= b[0] - 1e-6:
                r["cost"] = round(cum_cost - b[0], 6)
                r["models"] = {m: {k: max(0, (u.get(k) or 0) - ((b[1].get(m) or {}).get(k) or 0)) for k in USAGE_KEYS}
                               for m, u in cum_models.items()}
                r["models"] = {m: u for m, u in r["models"].items() if any(u.values())}
                fixed += 1
            r["delta"] = True
            if sid:
                last[sid] = (cum_cost, cum_models)
        out.append(json.dumps(r, ensure_ascii=False))
    tmp = USAGE_LOG.with_suffix(".tmp")
    tmp.write_text("\n".join(out) + "\n")
    tmp.replace(USAGE_LOG)
    if cur_sid and cur_sid in last:
        state["usage_base"] = {cur_sid: {"cost": last[cur_sid][0], "models": last[cur_sid][1]}}
    state["usage_delta_migrated"] = now_iso()
    save_state()
    log(f"usage history fixed: {fixed} runs turned from running totals into per-run values (backup usage.jsonl.bak-running-totals)")


def record_usage(kind, provider, task, res, extra=None):
    """One line per run in usage.jsonl (cost is the API-equivalent value the CLI reports, per run)."""
    rec = {"t": now_iso(), "kind": kind, "provider": provider, "task": (task or "")[:140]}
    if res:
        rec["cost"] = res.get("total_cost_usd")
        rec["duration_ms"] = res.get("duration_ms")
        models = {}
        for m, u in (res.get("modelUsage") or {}).items():
            models[m] = {"in": u.get("inputTokens", 0), "out": u.get("outputTokens", 0),
                         "cache_read": u.get("cacheReadInputTokens", 0),
                         "cache_write": u.get("cacheCreationInputTokens", 0), "cost": u.get("costUSD", 0)}
        rec["models"] = models
        sid = (extra or {}).get("session")
        if provider == "claude" and kind in ("main", "compact") and sid:
            rec["cost"], rec["models"] = usage_delta(sid, rec["cost"], models)
            rec["delta"] = True
    if extra:
        rec.update(extra)
    append_jsonl(USAGE_LOG, rec)


# ---------------- Claude ----------------
LIMIT_RE = re.compile(r"usage limit|rate.?limit(ed)?\b|limit reached|hit your limit|overloaded_error|"
                      r"API Error: (5\d\d|429)|credit balance is too low|ECONNREFUSED|ECONNRESET|ETIMEDOUT|"
                      r"ENOTFOUND|Connection error|service unavailable", re.I)


def stderr_since(offset):
    """Only this run's stderr (the log is shared by all runs)."""
    try:
        with open(STDERR_LOG, "rb") as f:
            f.seek(offset)
            return f.read().decode(errors="replace")
    except Exception:
        return ""


def run_claude(prompt, task):
    """Main session: Opus with full tools, resumes Pepa's ongoing chat session, streams events.
    Returns (reply, err, ctx) where ctx says whether tools ran and whether this looks like a limit/outage."""
    s = settings()
    sid = state.get("session_id")
    new = not sid
    if new:
        sid = str(uuid.uuid4())
    cmd = [CLAUDE, "-p", "--output-format", "stream-json", "--verbose", "--model", s["main_model"],
           "--dangerously-skip-permissions", "--add-dir", str(HOME)]
    cmd += ["--session-id", sid] if new else ["--resume", sid]
    cmd += ["--effort", s["effort"]]
    extra = {"advisorModel": s.get("advisor") if s.get("advisor") in ADVISORS else "off"}  # overrides ~/.claude/settings.json
    if s.get("fast_mode"):
        extra["fastMode"] = True
    # Ultracode (the key on the page, /ultracode, or the word in his message for one job): Claude Code's workflows are
    # switched on for this run and Pepa is told to plan and run a team of agents for every real task. Only here:
    # quick replies, triage, compaction and helper runs never get it.
    uc = bool(s.get("ultracode")) or bool(UC_WORD.search(task or ""))
    if "\n[Kumar cancelled this job at " in prompt:  # the short report after a cancel needs no team
        uc = False
    if uc:
        extra.update(enableWorkflows=True, ultracode=True,
                     workflowSizeGuideline=s.get("workflow_size") if s.get("workflow_size") in WF_SIZES else "small")
    with live_lock:
        live["ultracode"] = uc
    cmd += ["--settings", json.dumps(extra)]
    cmd += toolkit_args(s)
    log(f"claude run: model={s['main_model']} effort={s.get('effort')} advisor={s.get('advisor')} fast={bool(s.get('fast_mode'))} "
        f"{'ultracode (' + extra['workflowSizeGuideline'] + ') ' if uc else ''}{'new' if new else 'resume'} session")
    ctx = {"tools": 0, "result": None, "limited": False, "context": None, "compact": None}
    err_offset = STDERR_LOG.stat().st_size if STDERR_LOG.exists() else 0
    errf = open(STDERR_LOG, "a")
    errf.write(f"\n--- {now_iso()} job\n")
    errf.flush()
    proc = subprocess.Popen(cmd, cwd=WORKSPACE, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errf,
                            text=True, bufsize=1, start_new_session=True, env=brain_env())
    job["proc"] = proc
    if job["stopped"]:  # a change or stop arrived while this run was starting
        kill_proc(proc, wait=False)
    try:
        proc.stdin.write(prompt)
        proc.stdin.close()
    except Exception:
        pass
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        try:
            handle_event(e, ctx)
        except Exception:
            log("event error:", traceback.format_exc()[-400:])
        for early in ctx.pop("interim", None) or []:  # an answer from a turn that isn't the run's last one
            try:
                if early.strip() and early not in ctx.setdefault("said", []) and not job["stopped"]:  # not after /stop
                    ctx["said"].append(early)
                    deliver(early, job.get("source") or "web")
            except Exception:
                log("interim answer failed:", traceback.format_exc()[-400:])
    proc.wait()
    errf.close()
    job["proc"] = None
    res = ctx["result"]
    if res and not res.get("is_error") and res.get("result") in ctx.get("said", []):
        res = ctx["result"] = {**res, "result": ""}  # already delivered while background work was still going
    if ctx["context"]:
        cw = 0
        for u in ((res or {}).get("modelUsage") or {}).values():
            cw = max(cw, u.get("contextWindow") or 0)
        if new:  # first turn of a session ~ fixed instructions + tools: the floor after a compaction
            state["ctx_baseline"] = ctx["context"]
        state["context"] = {"tokens": ctx["context"], "window": cw or (state.get("context") or {}).get("window") or 1000000,
                            "model": (res or {}).get("modelUsage") and list(res["modelUsage"])[0] or None}
        save_state()
    if ctx.get("compact"):
        note_compact(ctx["compact"])
    if res:
        record_usage("main", "claude", task, res, {"session": sid, "tools": ctx["tools"],
                     "advisor": settings().get("advisor"), "advisor_calls": live["advisor"]["calls"],
                     "advisor_secs": live["advisor"]["total_secs"],
                     "ultracode": bool(live.get("ultracode")),
                     "helper_tokens": sum(h["tokens"] for h in live["helpers"].values()
                                          if h["job_id"] == live["job_id"] and not h.get("parent"))})  # a workflow's total already counts its agents
    with live_lock:  # anything still marked running is over now
        for h in live["helpers"].values():
            if h["status"] == "running" and h["job_id"] == live["job_id"]:
                helper_finish(h, "killed" if job["stopped"] else "completed")
    finished = bool(res and not res.get("is_error") and proc.returncode == 0)
    if job["stopped"] and not finished:
        if new and (job["changes_new"] or job["cancel"]) and session_saved(sid):
            state["session_id"] = sid  # the redo or the cancel report goes on in this same session
            save_state()
        return None, "stopped", ctx
    if res and not res.get("is_error"):
        state["last_turn_t"] = datetime.now().isoformat(timespec="seconds")
        save_state()
        if new:
            state["session_id"] = res.get("session_id", sid)
            save_state()
        return res.get("result", ""), None, ctx
    tail = "\n".join(l for l in stderr_since(err_offset).splitlines() if not l.startswith("--- ")).strip()[-800:]
    msg = (res or {}).get("result") or tail or f"exit {proc.returncode}"
    if not new and re.search(r"No conversation found|session.*not found", msg, re.I) and not ctx["tools"]:
        state["session_id"] = None
        save_state()
        return run_claude(prompt, task)
    api_status = (res or {}).get("api_error_status")
    try:
        api_status = int(api_status) if api_status else 0
    except (TypeError, ValueError):
        api_status = 0
    # structured signals first; the text pattern only on this run's own error text
    if ctx["limited"] or api_status in (429, 500, 502, 503, 529) or LIMIT_RE.search(msg or ""):
        ctx["limited"] = True
    return None, msg, ctx


def maybe_rotate_session(meta):
    """Start a fresh session on its own when the old one is stale (long idle) or heavy (big context), so Kumar
    never has to type /new. Carries the recent chat over as plain text (no AI cost). Returns a prompt prefix or ''."""
    s = settings()
    if not state.get("session_id") or meta.get("resumes") or meta.get("no_rotate"):
        return ""
    idle_h, max_tok = float(s.get("auto_new_idle_hours") or 0), int(s.get("auto_new_tokens") or 0)
    reason = None
    last = state.get("last_turn_t")
    if idle_h and last:
        try:
            gap = (datetime.now() - datetime.fromisoformat(last)).total_seconds() / 3600
            if gap >= idle_h:
                reason = f"{gap:.0f} h since the last chat"
        except Exception:
            pass
    tok = int((state.get("context") or {}).get("tokens") or 0)
    if not reason and max_tok and tok >= max_tok:
        reason = f"the chat had grown to {tok // 1000}k tokens"
    if not reason:
        return ""
    lines = []
    try:
        rows = [json.loads(l) for l in CHAT_LOG.read_text().splitlines()[-60:] if l.strip()]
        rows = [r for r in rows if r.get("role") in ("kumar", "pepa") and r.get("text")][-16:]
        for r in rows:
            t = re.sub(r"\s+", " ", r["text"]).strip()
            lines.append(f"- {r.get('t', '')[5:16].replace('T', ' ')} {'Kumar' if r['role'] == 'kumar' else 'Pepa'}: "
                         f"{t[:450] + ('…' if len(t) > 450 else '')}")
    except Exception:
        log("rotate: couldn't read chat log:", traceback.format_exc()[-200:])
    log(f"auto new session: {reason}")
    state["session_id"] = None
    state["context"] = None
    state["last_rotation"] = {"t": now_iso(), "reason": reason}
    save_state()
    return (f"[Fresh session started automatically ({reason}), to save Kumar's usage limits. Kumar didn't do anything; "
            f"carry on naturally and don't mention it unless asked. Your memory files are loaded as usual; for open work "
            f"check memory/{datetime.now():%Y-%m-%d}.md (and yesterday's), `pepa-job list` and `pepa-schedule list`. "
            f"The last messages before the reset:\n" + "\n".join(lines) + "\n]\n")


def fmt_tokens(n):
    n = int(n or 0)
    return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.0f}k" if n >= 1e3 else str(n)


def note_compact(meta, source="web"):
    """Record a compaction (Claude Code's own auto-compact, or ours) and tell the chat."""
    pre, post_t = int(meta.get("pre_tokens") or 0), int(meta.get("post_tokens") or 0)
    c = state.get("context") or {}
    overhead = max(0, int(c.get("tokens") or 0) - pre) if c.get("tokens") else 0  # system prompt + tools stay
    overhead = overhead or int(state.get("ctx_baseline") or 0)  # Claude's pre count usually includes them
    state["context"] = {"tokens": post_t + overhead, "window": c.get("window") or 1000000, "estimated": True}
    state["last_compact"] = {"t": now_iso(), "trigger": meta.get("trigger") or "manual", "pre": pre, "post": post_t}
    save_state()
    say(f"Context compacted ({'automatic' if str(meta.get('trigger', '')).startswith('auto') else 'manual'}): "
        f"{fmt_tokens(pre)} → {fmt_tokens(post_t)} tokens. Files and memory are untouched.", source=source, role="system")


def compact_session(instructions="", source="web", trigger="manual"):
    """Run Claude Code's /compact on Pepa's session. Returns an error string or None."""
    sid = state.get("session_id")
    if not sid:
        return "Nothing to compact: this is a fresh session."
    s = settings()
    cmd = [CLAUDE, "-p", "--output-format", "stream-json", "--verbose", "--model", s["main_model"],
           "--dangerously-skip-permissions", "--resume", sid, "--settings", json.dumps({"advisorModel": "off"})]
    prompt = ("/compact " + instructions).strip()
    with live_lock:
        live.update(phase="compacting", doing="Compacting the context window…", started_ts=time.time())
    log(f"compacting session ({trigger})")
    meta, res = None, None
    proc = subprocess.Popen(cmd, cwd=WORKSPACE, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True, start_new_session=True, env=brain_env())
    job["proc"] = proc
    proc.stdin.write(prompt)
    proc.stdin.close()
    for line in proc.stdout:
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("type") == "system" and e.get("subtype") == "compact_boundary":
            meta = e.get("compact_metadata") or {}
        elif e.get("type") == "result":
            res = e
    proc.wait()
    job["proc"] = None
    if res:
        record_usage("compact", "claude", "Compact context", res, {"session": sid})
    if job["stopped"]:
        return "stopped"
    if not meta:
        return ((res or {}).get("result") or "Claude Code didn't compact (maybe the session is already small).")[:300]
    meta["trigger"] = trigger if trigger == "auto-pepa" else meta.get("trigger") or trigger
    note_compact(meta, source)
    return None


def side_reply(text):
    """Quick answer while the main job is busy. Returns (reply, queue_it)."""
    prompt = (
        "You are Agent Pepa (Missouri Pepa, she/her), Kumar's personal AI sidekick. "
        "You are busy on a job in the background right now, so you're answering quickly: "
        "no tools, just talk. Be warm, sharp, brief (1-3 sentences, same language Kumar used).\n\n"
        f"The job you're working on: {job['task'][:1500] if job['task'] else 'unknown'}\n"
        f"Started: {job['started']}\n\nRecent chat:\n" + "\n".join(recent[-8:]) +
        f"\n\nKumar's new message: {text}\n\n"
        "Decide which kind it is:\n"
        "- feedback=true: a correction, change or comment about THE JOB YOU'RE WORKING ON NOW (wording, a scene, "
        "a fix, 'not like that', 'also add…'). It goes straight to you mid-job: say briefly you're applying it now.\n"
        "- queue=true: new, separate work or an instruction for later. Say you'll do it right after this job.\n"
        "- both false: a question or comment you can answer now.\n"
        "Answer ONLY with JSON: {\"reply\": \"...\", \"feedback\": true|false, \"queue\": true|false}"
    )
    try:
        r = subprocess.run([CLAUDE, "-p", "--output-format", "json", "--model", settings()["side_model"], "--tools", "",
                            "--no-session-persistence"],
                           input=prompt, capture_output=True, text=True, timeout=120, cwd=STATE_DIR)
        res = json.loads(r.stdout)
        record_usage("quick", "claude", text, res)
        result = res.get("result", "")
        m = re.search(r"\{.*\}", result, re.S)
        d = json.loads(m.group(0)) if m else {"reply": result, "queue": False}
        if d.get("feedback"):
            return d.get("reply", "").strip(), "feedback"
        return d.get("reply", "").strip(), bool(d.get("queue"))
    except Exception as e:
        log("side reply failed:", e)
        return "I'm in the middle of something. I'll get to this right after.", True


# ---------------- fallback brains (GPT via Codex CLI, Gemini via Gemini CLI) ----------------
_fb_cache = {"t": 0, "v": None}


def fallback_status(force=False):
    """Which backup brains are installed and logged in (cached for a minute)."""
    if not force and time.time() - _fb_cache["t"] < 60 and _fb_cache["v"]:
        return _fb_cache["v"]
    env = {**os.environ, "PATH": TOOL_PATH}
    gpt = {"installed": Path(CODEX).exists(), "ready": False, "detail": "not installed"}
    if gpt["installed"]:
        try:
            out = subprocess.run([CODEX, "login", "status"], capture_output=True, text=True, timeout=20, env=env)
            txt = (out.stdout + out.stderr).strip()
            gpt["ready"] = out.returncode == 0 and "not logged in" not in txt.lower()
            gpt["detail"] = txt.splitlines()[-1][:120] if txt else "unknown"
        except Exception as e:
            gpt["detail"] = str(e)[:120]
    gem = {"installed": Path(GEMINI).exists(), "ready": False, "detail": "not installed"}
    if gem["installed"]:
        # Google sign-in for personal accounts is no longer accepted by the Gemini CLI (Dec 2026), so: API key only.
        has_key = bool(os.environ.get("GEMINI_API_KEY")) or (ROOT / "secrets" / "gemini-api-key").exists()
        gem["ready"] = has_key
        gem["detail"] = "API key set" if has_key else "needs an API key in ~/pepa/secrets/gemini-api-key"
    loc = {"installed": Path(LLM).exists(), "ready": False, "detail": "not set up"}
    if loc["installed"]:
        try:
            out = subprocess.run([LLM, "check"], capture_output=True, text=True, timeout=10, env=env)
            loc["ready"] = out.returncode == 0
            loc["detail"] = (out.stdout + out.stderr).strip()[:160] or "unknown"
        except Exception as e:
            loc["detail"] = str(e)[:120]
    _fb_cache.update(t=time.time(), v={"gpt": gpt, "gemini": gem, "local": loc})
    return _fb_cache["v"]


def fallback_prompt(header, body, reason):
    """The backup brains don't have Claude's session or CLAUDE.md imports, so give them the essentials."""
    parts = []
    for name in ("IDENTITY.md", "SOUL.md", "USER.md", "MEMORY.md"):
        p = WORKSPACE / name
        if p.exists():
            parts.append(f"## {name}\n" + p.read_text(errors="replace")[:7000])
    rules = ""
    try:
        c = (WORKSPACE / "CLAUDE.md").read_text(errors="replace")
        i = c.find("### Chat rules")
        j = c.find("### Memory")
        rules = c[i:j] if i >= 0 else ""
    except Exception:
        pass
    chat = "\n".join(recent[-12:])
    return (
        "You are Agent Pepa (Missouri Pepa, she/her), Kumar's personal AI sidekick, running on his Linux (WSL) machine "
        f"in ~/pepa/workspace. Right now you're running on a BACKUP brain because Claude is unavailable ({reason}). "
        "You have full tool access in this folder. Work the same way Pepa always does.\n\n"
        + "\n\n".join(parts) + "\n\n" + rules +
        "\n\n## Recent chat\n" + chat +
        "\n\n## New message\n" + header + "\n" + body +
        "\n\nYour final answer is sent straight to Kumar. Keep it short. To send a file, put a line "
        "`SEND_FILE: /absolute/path` in your answer. Reply NO_REPLY if nothing needs saying."
    )


def run_fallback(provider, prompt, task):
    s = settings()
    env = brain_env()
    err_offset = STDERR_LOG.stat().st_size if STDERR_LOG.exists() else 0
    errf = open(STDERR_LOG, "a")
    errf.write(f"\n--- {now_iso()} fallback {provider}\n")
    errf.flush()
    out_file = STATE_DIR / f"fallback-{provider}-last.txt"
    if provider == "gpt":
        cmd = [CODEX, "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
               "-C", str(WORKSPACE), "--add-dir", str(HOME), "-o", str(out_file)]
        if s.get("gpt_model"):
            cmd += ["-m", s["gpt_model"]]
        cmd += ["-"]
    elif provider == "local":
        # Qwen4 on this machine: start llama-server if needed (loading takes a minute or two), then Codex CLI
        # drives it as a custom provider, so it gets the same tools (shell, files) as the GPT backup.
        with live_lock:
            live.update(provider=provider, model=LLM_ALIAS, phase="working", doing="Loading the local brain (Qwen4)…")
        try:
            up = subprocess.run([LLM, "start"], capture_output=True, text=True, timeout=1000, env=env)
        except subprocess.TimeoutExpired:
            up = None
        if job["stopped"]:
            errf.close()
            return None, "stopped"
        if not up or up.returncode != 0:
            errf.close()
            return None, "local brain didn't start: " + ((up.stdout + up.stderr).strip()[-300:] if up else "timed out")
        cmd = [CODEX, "exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
               "-C", str(WORKSPACE), "--add-dir", str(HOME), "-o", str(out_file),
               "-c", 'model_provider="pepa-local"',
               "-c", 'model_providers.pepa-local={name="Pepa local (llama.cpp)", base_url="%s", wire_api="responses"}' % LLM_URL,
               "-c", "model_context_window=%s" % os.environ.get("PEPA_LLM_CTX", "32768"),
               "-m", LLM_ALIAS, "-"]
    else:
        cmd = [GEMINI, "-p", "Follow the instructions in the input above.", "-o", "json",
               "--approval-mode", "yolo", "--skip-trust", "--include-directories", str(HOME)]
        if s.get("gemini_model"):
            cmd += ["-m", s["gemini_model"]]
        keyf = ROOT / "secrets" / "gemini-api-key"
        if keyf.exists():
            env["GEMINI_API_KEY"] = keyf.read_text().strip()
    try:
        out_file.unlink()
    except FileNotFoundError:
        pass
    with live_lock:
        live.update(provider=provider, model=LLM_ALIAS if provider == "local" else s.get(f"{provider}_model") or f"{provider} default", phase="working",
                    doing=f"Working on the {provider.upper()} backup brain…")
    started = time.time()
    proc = subprocess.Popen(cmd, cwd=WORKSPACE, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errf,
                            text=True, start_new_session=True, env=env)
    job["proc"] = proc
    out, _ = proc.communicate(prompt)
    errf.close()
    job["proc"] = None
    if job["stopped"]:
        return None, "stopped"
    reply, stats = "", None
    if provider in ("gpt", "local"):
        reply = out_file.read_text().strip() if out_file.exists() else ""
    else:
        try:
            d = json.loads(out)
            reply = (d.get("response") or "").strip()
            stats = d.get("stats")
        except Exception:
            reply = (out or "").strip()
    record_usage("main", provider, task, None, {"duration_ms": int((time.time() - started) * 1000),
                                                "model": LLM_ALIAS if provider == "local" else s.get(f"{provider}_model") or "default",
                                                "stats": stats if isinstance(stats, dict) else None})
    if proc.returncode != 0 or not reply:
        tail = stderr_since(err_offset).strip()
        return None, f"{provider} failed (exit {proc.returncode}): {tail[-300:]}"
    return reply, None


# ---------------- jobs ----------------
VOICE_HEAD = ("[Kumar is talking to you out loud through the mic in the Control Room on his PC, {t} Asia/Colombo. His words "
              "reached you through speech-to-text, and your answer is shown in the chat and read aloud to him in your voice.] "
              "This is a spoken back-and-forth, so talk like yourself, not like a report: usually one to three short "
              "sentences, everyday words, and no Markdown, lists, tables, links, code or emoji in what you say. If he asks "
              "for real work, do it as usual, then say the gist in a sentence or two; long details, code and file paths "
              "can follow after a blank line (only the start is read aloud, the rest stays on his screen). Speech-to-text "
              "mishears sometimes: if something sounds off, ask the way a friend would instead of guessing. Before you "
              "send, post, delete, pay, buy, book, call or push anything because of something he said here, say plainly "
              "what you're about to do and wait for a clear yes in his next message: a misheard sentence must never do "
              "something that can't be undone. Answer in the language he spoke; for Sinhala use everyday spoken Sinhala "
              "in Sinhala script (this PC has no Sinhala voice yet, so a Sinhala answer is shown, not read aloud).")
HEADERS = {
    "telegram": "[Telegram from Kumar, {t} Asia/Colombo]",
    "web": "[Web chat from Kumar, {t} Asia/Colombo] (the web page renders Markdown)",
    "whatsapp": "[WhatsApp from Kumar, {t} Asia/Colombo] (WhatsApp: plain text; *bold* and _italic_ only, no Markdown headings, tables or links in brackets)",
    "voice": VOICE_HEAD,
}


def try_fallbacks(header, body, source, reason, only=None):
    """Run the job on the backup brains in order. Returns True if one answered."""
    st = fallback_status(force=True)
    order = [only] if only else [p for p in settings().get("fallback_order", ["gpt", "gemini"]) if p in BACKUPS]
    for prov in order:
        if not st.get(prov, {}).get("ready"):
            log(f"fallback {prov} not ready: {st.get(prov, {}).get('detail')}")
            continue
        say(f"Running this on the {prov.upper()} backup brain, as you asked." if only else
            f"Claude is unavailable ({reason[:120]}). Switching to the {prov.upper()} backup brain.",
            source=source, role="system")
        reply, err = run_fallback(prov, fallback_prompt(header, body, reason[:200]), body)
        if err == "stopped":
            say("Stopped.", source=source, role="system")
            return True
        if reply:
            deliver(reply, source, provider=prov)
            return True
        log("fallback failed:", err)
    return False


KEPT_META = ("system", "scheduled", "since")  # what a resumed job still needs to know about itself


def run_job(body, source, force_provider=None, meta=None):
    if is_off():  # shut down between the claim and the start (or a queued item): let go of it, run nothing
        with lock:
            job.update(task=None, source=None, started=None, provider=None, claude_turn=False, cancel=None,
                       changes_new=[], since=None)
            job["queue"].clear()
            save_queue()
        return
    meta = meta or {}
    s = settings()
    if not force_provider and s.get("brain") in BACKUPS:
        if fallback_status().get(s["brain"], {}).get("ready"):
            force_provider = s["brain"]
        else:
            say(f"{s['brain'].upper()} is chosen as the brain but isn't ready, so Claude is doing this job.",
                source=source, role="system")
    meta = {**meta, "since": meta.get("since") or now_iso()}
    job.update(task=body, source=source, started=datetime.now().strftime("%H:%M"), stopped=False,
               provider=force_provider or "claude", changes=[], changes_new=[], cancel=None, since=meta["since"],
               claude_turn=False)
    live_reset(body, source, force_provider or "claude", s["main_model"])
    helper_stops_clear()
    stop_evt = threading.Event()
    if source == "telegram" and telegram_enabled():
        threading.Thread(target=typing_loop, args=(stop_evt,), daemon=True).start()
    elif source == "whatsapp":
        threading.Thread(target=wa_typing_loop, args=(stop_evt,), daemon=True).start()
    header = HEADERS[source].format(t=datetime.now().strftime("%Y-%m-%d %H:%M"))
    if meta.get("scheduled"):
        header = (f"[Scheduled task, set earlier for Kumar. It was due {meta['scheduled'].get('due', '?')[:16].replace('T', ' ')}; "
                  f"it is {datetime.now():%Y-%m-%d %H:%M} Asia/Colombo now. He may not be around. Your reply goes to him on "
                  f"{source}. Running on a schedule doesn't widen your red lines.]")
    elif meta.get("system"):
        header = (f"[Automatic note from your bot (not a message from Kumar), {datetime.now():%Y-%m-%d %H:%M} Asia/Colombo. "
                  f"Your reply goes to Kumar on {source}.]")
    if not body.startswith("/compact"):  # survives a restart, so the job can be picked back up (auto-resume)
        state["running_job"] = {"body": meta.get("orig") or body, "source": source, "t": now_iso(),
                                "resumes": meta.get("resumes", 0), "meta": {k: v for k, v in meta.items() if k in KEPT_META}}
        save_state()
    try:
        if body.startswith("/compact"):
            err = compact_session(body[len("/compact"):].strip(), source)
            if err and err != "stopped":
                say(err, source=source, role="system")
            elif err == "stopped":
                say("Stopped.", source=source, role="system")
        elif force_provider:
            if not try_fallbacks(header, body, source, "Kumar asked for this brain", only=force_provider):
                say(f"The {force_provider.upper()} brain isn't ready" + (" or failed (see Settings > Fallback)." if force_provider == "local" else ". Log in first (see Settings > Fallback)."),
                    source=source, role="system")
        else:
            carry = maybe_rotate_session(meta)  # once per job: a redo or a cancel report stays in this session
            qnote, qnotes = queue_notes()
            bnote, bnotes = bot_notes()
            prompt = carry + side_notes() + bnote + qnote + header + bg_note() + "\n" + body
            cancelled = False
            with lock:
                job["claude_turn"] = True
            while True:
                reply, err, ctx = run_claude(prompt, body)
                if qnotes and err is not None:  # stopped, down or at its limit: tell her (maybe again) next time
                    state["queue_notes"] = qnotes + state.get("queue_notes", [])
                    save_state()
                if bnotes and err is not None:
                    state["bot_notes"] = bnotes + state.get("bot_notes", [])
                    save_state()
                qnotes, bnotes = [], []
                with lock:  # anything Kumar changed or cancelled while that run went on?
                    changes, cancel = list(job["changes_new"]), job["cancel"]
                    job["changes_new"].clear()
                    job["cancel"] = None
                    again = bool(changes or cancel) and err in (None, "stopped")
                    if again:
                        job["stopped"] = False
                    else:
                        job["claude_turn"] = False
                if not again:
                    break
                if err is None and reply:
                    deliver(reply, source)  # that run finished just before his message landed
                if cancel:
                    cancelled = True
                    cancel["done"].wait(150)  # its background jobs are being stopped
                    prompt = cancel_prompt(body, cancel, source, finished=err is None)
                    continue
                job["changes"].extend(changes)
                if state.get("running_job"):  # a restart mid-redo resumes the job with his changes
                    state["running_job"]["body"] = (meta.get("orig") or body) + changes_note(job["changes"])
                    save_state()
                qnote, qnotes = queue_notes()  # what he removed or stopped meanwhile must reach the redo too
                bnote, bnotes = bot_notes()
                prompt = bnote + qnote + redo_prompt(body, meta, source, finished=err is None)
            if cancelled:
                if err and err != "stopped":
                    say(f"Stopped. I couldn't put together what was finished: {err[:300]}", source=source, role="system")
                elif err == "stopped":
                    say("Stopped.", source=source, role="system")
                else:
                    deliver(reply, source)
            elif err == "stopped":
                say("Stopped.", source=source, role="system")
            elif err:
                body = (meta.get("orig") or body) + changes_note(job["changes"]) if job["changes"] else body
                log("claude error:", err[:500])
                if not ctx.get("limited"):
                    zena_job(err)
                eligible = ctx.get("limited") and s.get("fallback")
                if eligible and ctx["tools"] == 0:
                    if not try_fallbacks(header, body, source, err):
                        say(f"My brain (Claude) couldn't answer just now, and no backup brain is ready: {err[:400]}",
                            source=source, role="system")
                        schedule_limit_resume(body, source, meta)
                elif eligible:
                    job["last_failed"] = (body, source)
                    say(f"Claude stopped part-way ({err[:200]}). Some steps already ran, so I didn't hand the job to a "
                        "backup brain on my own. Send /gpt, /gemini or /local to continue it there.", source=source, role="system")
                    schedule_limit_resume(body, source, meta)
                else:
                    say(f"My brain (Claude) couldn't answer just now: {err[:500]}", source=source, role="system")
                    if ctx.get("limited"):
                        schedule_limit_resume(body, source, meta)
            else:
                deliver(reply, source)
                zena_job(None)
    except Exception as e:
        log("job failed:", traceback.format_exc()[-800:])
        say(f"Something broke while working: {e!r}"[:500], source=source, role="system")
    stop_evt.set()
    try:  # Pepa's own auto-compact, between jobs (Claude Code also compacts by itself when nearly full)
        thr = int(settings().get("auto_compact") or 0)
        c = state.get("context") or {}
        if (thr and not job["stopped"] and not body.startswith("/compact") and c.get("tokens") and not c.get("estimated")
                and c["tokens"] / (c.get("window") or 1000000) * 100 >= thr):
            say(f"My context window is {c['tokens'] / (c.get('window') or 1000000) * 100:.0f}% full, so I'm compacting it now.",
                source=source, role="system")
            compact_session("", source, trigger="auto-pepa")
    except Exception:
        log("auto-compact failed:", traceback.format_exc()[-400:])
    state.pop("running_job", None)
    try:
        for r in live_feedback_leftovers():
            if r.get("kind") == "note":  # a bot note she never saw: it goes with her next prompt, not into the queue
                if not r.get("queue"):   # (a queue removal is already kept in queue_notes)
                    state.setdefault("bot_notes", []).append(r.get("text", ""))
                continue
            job["queue"].insert(0, ("[Kumar sent this while you were finishing the last job; it's feedback on that work, "
                                    "apply it]\n" + r.get("text", ""), r.get("source") or source))
    except Exception:
        log("live feedback leftovers failed:", traceback.format_exc()[-300:])
    with lock:
        left = list(job["changes_new"])
        for c in reversed(left):  # a change that came too late for this run: do it right after
            job["queue"].insert(0, (change_followup(c["text"], job["task"]), source, None, {}))
        job.update(task=None, source=None, started=None, provider=None, claude_turn=False, cancel=None,
                   changes_new=[], since=None)
        nxt = job["queue"].pop(0) if job["queue"] else None
        save_queue()
    with live_lock:
        live.update(phase="idle", doing="", tools=0)
    if nxt:
        run_job(*nxt)


def kill_proc(proc, wait=True):
    """SIGTERM a brain's process group, then SIGKILL it if it hasn't gone after 3 seconds."""
    try:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGTERM)
            if not wait:
                return
            for _ in range(30):
                if proc.poll() is not None:
                    return
                time.sleep(0.1)
            os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def stop_job():
    """Hard stop (/stop, /new): the main run, any helper run, and the whole queue."""
    proc = job["proc"]
    with lock:
        job["queue"].clear()
        job["changes_new"].clear()
        job["cancel"] = None
    save_queue()
    stop_side_job()
    stop_pushed()
    if proc and proc.poll() is None:
        job["stopped"] = True
        kill_proc(proc)
        return True
    return False


def session_saved(sid):
    """Did Claude Code write this session to disk (so it can be resumed)?"""
    return any(Path.home().glob(f".claude/projects/*/{sid}.jsonl"))


def one_line(t, n=160):
    t = re.sub(r"\s+", " ", t or "").strip()
    return t[:n] + ("…" if len(t) > n else "")


def bg_line(b):
    return (f"- {b['id']} \"{b['name']}\" (started {str(b.get('started'))[11:16]} for: \"{one_line(b.get('task'), 100) or '?'}\"; "
            f"{one_line(b.get('progress') or b.get('last_line'), 120) or 'no progress note'})")


def job_bg():
    """The current job's background jobs that are still running. pepa-job stamps each one with the task of the run
    that started it (PEPA_TASK = the first 300 characters of the job's text)."""
    task, since = job.get("task") or "", job.get("since")
    if not task:
        return []
    try:
        since_t = datetime.fromisoformat(since) - timedelta(seconds=10) if since else None
    except Exception:
        since_t = None
    out = []
    for b in bg_list(1):
        bt = b.get("task") or ""
        if b.get("status") != "running" or not bt or not task.startswith(bt):
            continue
        try:
            if since_t and datetime.fromisoformat(b["started"]) < since_t:
                continue
        except Exception:
            pass
        out.append(b)
    return out


def stop_bg(b):
    try:
        subprocess.run([str(PEPA_JOB), "stop", b["id"]], capture_output=True, text=True, timeout=90,
                       env={**os.environ, "PEPA_STATE": str(STATE_DIR)})
    except Exception as e:
        log("couldn't stop background job", b["id"], e)
    _bg_cache["t"] = 0
    return b["name"]


def bg_note():
    """Running background jobs, for the start of a job (Kumar's message may be about one of them)."""
    try:
        run = [b for b in bg_list(1) if b.get("status") == "running"]
    except Exception:
        return ""
    if not run:
        return ""
    return ("\n[Background jobs running right now:\n" + "\n".join(bg_line(b) for b in run[:6]) +
            "\nIf Kumar's message changes or cancels one of them, stop it (`pepa-job stop ID`) and, for a change, start it "
            "again with the change, keeping what's already done. Otherwise leave them running.]")


def side_notes():
    """What a helper run did for Kumar while the main job was busy, so the main session knows."""
    notes = state.pop("side_notes", None)
    if not notes:
        return ""
    save_state()
    return ("[While you were busy, a helper run of you handled these for Kumar (already answered; nothing to redo):\n"
            + "\n".join(notes[-6:]) + "]\n")


def changes_note(changes):
    return ("\n\n[Kumar's changes while you worked on this (newest last); they are part of the job:\n"
            + "\n".join(f"- {c['t']}: {c['text']}" for c in changes) + "]")


def change_followup(text, task):
    return (f"[Kumar sent this change to the job you were just doing (\"{one_line(task, 300)}\"). Apply it to that job: "
            "keep what's done that it doesn't affect and redo only what it touches. If it changes a background job, stop "
            f"(`pepa-job stop ID`) and restart that one.]\n{text}")


def redo_prompt(body, meta, source, finished):
    owned = job_bg()
    head = HEADERS[source].format(t=datetime.now().strftime("%Y-%m-%d %H:%M"))
    why = ("[Your run had just finished when Kumar sent a change to this job.]" if finished else
           "[Kumar sent a change to the job you were working on, so I stopped your run to apply it straight away.]")
    bgs = ("Background jobs you started for this job that are still running:\n" + "\n".join(bg_line(b) for b in owned) +
           "\nIf the change affects one of them, stop it first (`pepa-job stop ID`) and start it again with the change; "
           "leave the others running. " if owned else
           "None of this job's background jobs is running now; if one already finished with output the change affects, "
           "redo that part. ")
    return (f"{head}\n{why}\nThe job: {(meta.get('orig') or body)[:4000]}\n"
            "Kumar's changes so far (newest last; the last one is new):\n"
            + "\n".join(f"- {c['t']}: {c['text']}" for c in job["changes"]) +
            "\n[Apply the change to the same job. Keep everything already done that it doesn't affect and redo only the "
            "parts it touches: check your files first, don't start over. " + bgs +
            "Then carry on, finish the job and reply to Kumar as usual.]")


def cancel_prompt(body, cancel, source, finished):
    head = HEADERS[source].format(t=datetime.now().strftime("%Y-%m-%d %H:%M"))
    stopped = cancel.get("bg") or []
    return (f"{head}\n[Kumar cancelled this job at {cancel['t']}: \"{cancel['text']}\". "
            + ("Your run had just finished. " if finished else "I stopped your run. ")
            + (f"I also stopped its background jobs: {', '.join(stopped)}. " if stopped else "")
            + "Don't continue the job and don't start anything new. In two or three short lines, tell Kumar what was "
            "finished (and where the finished files are) and what was not. Use the language he used.]\n"
            f"(The job was: {one_line(body, 600)})")


def command(text, source):
    """Slash commands shared by Telegram and the web page. Returns True if handled."""
    if is_off():  # shut down: nothing is a command, nothing runs; he gets one fixed line
        post("kumar", text.strip(), source=source)
        off_reply(source)
        return True
    t = text.strip()
    cmd = t.split()[0].split("@")[0].lower() if t.startswith("/") else ""
    uc_said = re.fullmatch(r"(?i)(?:turn |switch |set )?ultracode (on|off)[.!]*", t)
    if uc_said:
        cmd, t = "/ultracode", "/ultracode " + uc_said.group(1).lower()
    if cmd == "/stop" or re.fullmatch(r"(?i)(stop|pepa stop|stop it|cancel)[.!]*", t):
        soft = cmd != "/stop" and smart_on()
        if soft and job["task"] is None and not state.get("limit_resume") and bg_running_count():
            return False  # only background jobs are running: Pepa looks at which one he means and stops it herself
        post("kumar", t, source=source)
        drop_inbox()
        if soft and job["task"] is not None:
            if job_helpers():
                # this job has squad helpers (working or finished): he may mean one part, so work out which
                threading.Thread(target=stop_asked, args=(t, source), daemon=True).start()
            else:
                threading.Thread(target=cancel_job, args=(t, source, "Okay, stopping."), daemon=True).start()
            return True
        dropped = cancel_limit_resume()
        lost = queued_scheduled()
        stopped = stop_job()
        say("Stopping." if stopped else ("Okay, I won't pick the blocked job back up when Claude's limit resets."
                                          if dropped else "Nothing running."), source=source, role="system")
        report_dropped(lost, source)
    elif cmd == "/new":
        post("kumar", t, source=source)
        lost = queued_scheduled()
        stop_job()
        report_dropped(lost, source)
        state["session_id"] = None
        state["context"] = None
        save_state()
        recent.clear()
        say("Fresh chat started. My files and memory are still here.", source=source, role="system")
    elif cmd in ("/schedules", "/remind", "/unschedule"):
        post("kumar", t, source=source)
        say(schedule_command(cmd, re.sub(r"^\S+\s*", "", t), source), source=source, role="system")
    elif cmd == "/status":
        post("kumar", t, source=source)
        say(f"Working on (since {job['started']}): {job['task'][:300]}" if job["task"] else "Free. Nothing running.",
            source=source, role="system")
    elif cmd in ("/gpt", "/gemini", "/local"):
        post("kumar", t, source=source)
        prov = cmd[1:]
        rest = t[len(cmd):].strip()
        task = (rest, source) if rest else job.get("last_failed")
        if not task:
            say(f"Nothing to send to {prov.upper()}. Use /{prov} followed by the job.", source=source, role="system")
        elif job["task"]:
            say("I'm busy on a job. Try again when it's done.", source=source, role="system")
        else:
            job["last_failed"] = None
            cancel_limit_resume(task[0])
            with lock:
                job["task"] = task[0]
            threading.Thread(target=run_job, args=(task[0], task[1], prov), daemon=True).start()
    elif cmd == "/compact":
        post("kumar", t, source=source)
        with lock:
            busy = job["task"] is not None
            if busy:
                job["queue"].append(qitem(t, source))
                save_queue()
            else:
                job["task"] = t
        if busy:
            say("I'm on a job. I'll compact right after it.", source=source, role="system")
        else:
            threading.Thread(target=run_job, args=(t, source), daemon=True).start()
    elif cmd == "/advisor":
        post("kumar", t, source=source)
        arg = (t.split()[1].lower() if len(t.split()) > 1 else "")
        if arg in ADVISORS:
            save_settings({"advisor": arg})
            say("Advisor off." if arg == "off" else f"Advisor set to {arg.capitalize()}. I'll consult it on the next job.",
                source=source, role="system")
        else:
            say(f"Advisor: {settings().get('advisor')}. Use /advisor fable, opus, sonnet or off.", source=source, role="system")
    elif cmd == "/ultracode":
        post("kumar", text.strip(), source=source)
        arg = (t.split()[1].lower() if len(t.split()) > 1 else "")
        s = settings()
        if arg in WF_SIZES:
            s = save_settings({"workflow_size": arg})
            say(f"Ultracode team size set to {arg}. Ultracode itself is {'on' if s.get('ultracode') else 'off'}.",
                source=source, role="system")
        elif arg in ("on", "off", ""):
            on = (not s.get("ultracode")) if arg == "" else arg == "on"
            s = save_settings({"ultracode": on})
            if not on:
                say("Ultracode off. I'm back to working the normal way.", source=source, role="system")
            else:
                say(f"Ultracode on (team size: {s.get('workflow_size', 'small')}). From the next job I plan and run a team "
                    "of agents for every real task. It is slower and uses your limits much faster, so switch it off "
                    "with /ultracode off when you don't need it."
                    + ("" if s.get("brain", "claude") == "claude" else " It only works on Claude, and the brain is set to "
                       f"{s['brain'].upper()} right now."), source=source, role="system")
        else:
            say("Use /ultracode on, /ultracode off, or /ultracode small, medium or large (team size). "
                "The word ultracode inside a message switches it on for that one job.", source=source, role="system")
    elif cmd == "/start":
        say("Pepa here 🌶️", source=source)
    else:
        return False
    return True


LIVE_FEEDBACK = STATE_DIR / "live-feedback.jsonl"


def live_feedback_add(text, source):
    """Kumar's comment on the CURRENT job: the PostToolUse hook (~/pepa/bin/pepa-feedback-hook) shows it to Pepa
    after her next tool call, so she can pause, apply it and continue instead of finishing first."""
    import fcntl
    with open(LIVE_FEEDBACK, "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(json.dumps({"t": now_iso(), "source": source, "text": text, "seen": False}, ensure_ascii=False) + "\n")
    log("live feedback for the running job:", text[:120])


def live_feedback_leftovers():
    """Feedback the running job never picked up (it ended first): returns it and clears the file."""
    import fcntl
    if not LIVE_FEEDBACK.exists():
        return []
    with open(LIVE_FEEDBACK, "r+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        rows = [json.loads(l) for l in fh if l.strip()]
        fh.seek(0)
        fh.truncate()
    return [r for r in rows if not r.get("seen")]


def submit_now(body, source):
    """The old way (smart interrupts off): run it, or quick-reply and maybe queue it."""
    if is_off():
        return off_reply(source)
    with lock:
        busy = job["task"] is not None
        if not busy:
            job["task"] = body  # claim now so two quick messages don't start two jobs
    if not busy:
        threading.Thread(target=run_job, args=(body, source), daemon=True).start()
        return
    s = settings()
    if not s.get("quick_replies", True):
        reply, queue_it = "", True
    else:
        side["busy"] += 1
        try:
            reply, queue_it = side_reply(body)
        finally:
            side["busy"] -= 1
    if queue_it == "feedback":
        with lock:
            running = job["task"] is not None
        if running:
            live_feedback_add(body, source)
            queue_it = False
        else:
            queue_it = True
    if queue_it:
        reply = queue_or_start(body, source, reply, via=s.get("quick_replies", True) or None) or reply
    if reply:
        say(reply, source=source, kind="quick")


# ---------------- Kumar's messages while Pepa works: gather, then change / cancel / chat / new work ----------------
inbox = {"items": [], "cv": threading.Condition(), "working": False}
pending_q = {}   # a message Pepa asked about ("change to this job, or new work?"): body, source, question, t
side_job = {"proc": None, "task": None, "source": None, "started": None, "stopped": False}
GATHER_CAP = 25          # never hold his messages longer than this after the first one
UNCLEAR_TTL = 15 * 60    # how long a "change or new work?" question waits for his answer
KINDS = ("change", "cancel", "chat", "new", "unclear")


def smart_on():
    s = settings()
    return bool(s.get("quick_replies", True) and s.get("smart_interrupts", True))


def save_inbox():
    state["inbox"] = [[b, src] for b, src, _ in inbox["items"]]
    save_state()


def submit(body, source, files=()):
    """A new message from Kumar (already logged). He often sends a few short ones in a row, so wait until he
    pauses and act on them together: one job, one change, one answer."""
    if is_off():
        return off_reply(source)
    if not smart_on():
        return submit_now(body, source)
    with inbox["cv"]:
        inbox["items"].append((body, source, time.time()))
        save_inbox()
        inbox["cv"].notify()


def drop_inbox():
    with inbox["cv"]:
        lost = [b for b, _, _ in inbox["items"]]
        inbox["items"].clear()
        save_inbox()
    if lost:
        log(f"dropped {len(lost)} gathered message(s) on stop")
    return lost


def inbox_loop():
    cv = inbox["cv"]
    while True:
        with cv:
            while not inbox["items"]:
                cv.wait()
            while inbox["items"]:  # wait for a pause in his typing (shorter when Pepa is free)
                g = max(0.0, float(settings().get("gather_secs") or 0))
                quiet = g if job["task"] is not None else min(g, 3.0)
                if inbox["items"][-1][1] == "voice":  # spoken: he said it in one go and waits to hear back
                    quiet = 0.3
                first, last = inbox["items"][0][2], inbox["items"][-1][2]
                rem = min(last + quiet, first + GATHER_CAP) - time.time()
                if rem <= 0:
                    break
                cv.wait(rem)
            batch = list(inbox["items"])
            inbox["items"].clear()
            inbox["working"] = bool(batch)
        if not batch:
            continue
        try:
            handle_batch("\n".join(b for b, _, _ in batch), batch[-1][1])
        except Exception:
            log("inbox failed:", traceback.format_exc()[-800:])
        finally:
            with cv:
                inbox["working"] = False
                save_inbox()


def qitem(body, source, meta=None, via=None):
    """A queue entry: (body, source, forced brain, meta). The meta carries when it joined the queue and which model
    put it there (None = the bot itself, or no quick model was involved), for the Queue window."""
    return (body, source, None, {**(meta or {}), "queued": now_iso(), "via": via})


def queue_or_start(body, source, reply, front=False, meta=None, via=True):
    """Queue new work behind the current job (or start it if Pepa just became free). Returns the line to send.
    via: the model that decided to queue it (True = the quick model, as usual; None = no model had a say)."""
    if is_off():
        return OFF_LINE
    with lock:
        if job["task"] is None:
            job["task"] = body
            threading.Thread(target=run_job, args=(body, source, None, meta or {}), daemon=True).start()
            return ""
        if not front and len(job["queue"]) >= int(settings().get("max_queue", 5)):
            return (f"My queue is full ({len(job['queue'])} waiting), so I couldn't add this one. "
                    "Send it again when I've finished, or /stop to clear the queue.")
        item = qitem(body, source, meta, settings()["side_model"] if via is True else via or None)
        job["queue"].insert(0, item) if front else job["queue"].append(item)
        save_queue()
    return reply


def handle_batch(body, source):
    if is_off():
        return off_reply(source)
    pend = dict(pending_q) if pending_q and time.time() - pending_q["t"] < UNCLEAR_TTL else None
    run_body = body + (f"\n\n[Earlier, while you were busy, Kumar sent: \"{pend['body']}\" and you asked him: "
                       f"\"{pend['question']}\". This message may be his answer; if so, act on that earlier message as "
                       "he says.]" if pend else "")
    with lock:
        busy = job["task"] is not None
        if not busy:
            job["task"] = run_body
    if not busy:
        pending_q.clear()
        threading.Thread(target=run_job, args=(run_body, source), daemon=True).start()
        return
    side["busy"] += 1
    try:
        d = triage(body, pend)
    finally:
        side["busy"] -= 1
    if d is None:  # the quick model is down or confused: the old safe way
        say(queue_or_start(body, source, "I'm in the middle of a job, so I added this to the queue for right after it.",
                           via=None), source=source, kind="quick")
        return
    if pend and d.get("uses_pending"):
        body = f"{pend['body']}\n[Kumar, answering \"{pend['question']}\": {body}]"
    if pend and (d.get("uses_pending") or d["kind"] == "unclear"):
        pending_q.clear()
    kind, reply = d["kind"], d["reply"]
    if d.get("clear_queue") is True and kind in ("cancel", "chat"):
        lost = queued_scheduled()
        with lock:
            gone = list(job["queue"])
            job["queue"].clear()
            save_queue()
        log(f"queue cleared by Kumar ({len(gone)} item(s))")
        queue_dropped(gone)  # the main session gets a note with her next prompt
        report_dropped(lost, source)
    log(f"busy message: {kind}{' (other job)' if d.get('target') == 'other' else ''}"
        f"{' parallel' if d.get('parallel') else ''}: {one_line(body, 80)}")
    if kind == "chat" and (d.get("look") is True or d.get("show") is True):
        look_reply(body, source, d, show=d.get("show") is True, pend=pend)
    elif kind == "chat":
        say(reply, source=source, kind="quick")
    elif kind == "unclear":
        pending_q.update(body=body, source=source, question=reply, t=time.time())
        say(reply, source=source, kind="quick")
    elif kind == "cancel" and picked_helper(d):
        stop_helper(picked_helper(d), body, source, reply)
    elif helper_unpicked(d):  # "one part", but not which: ask, never stop the whole job on a guess
        ask_which_part(body, source)
    elif kind == "cancel":
        cancel_job(body, source, reply)
    elif kind == "change" and d.get("target") == "other":  # about earlier work, not the run going on now
        say(queue_or_start(change_followup(body, "your earlier work: check the chat and `pepa-job list`"), source,
                           reply, front=True), source=source, kind="quick")
    elif kind == "change":
        change_job(body, source, reply)
    elif d.get("parallel") and settings().get("parallel_helpers", True) and start_side_job(body, source):
        say(reply, source=source, kind="quick")
    else:
        line = reply if not d.get("parallel") else "Added to the queue, after the current job."
        say(queue_or_start(body, source, line), source=source, kind="quick")


def triage_context(pend, helpers=None):
    with live_lock:
        doing = live["doing"] or live["phase"]
        steps = [one_line(f"{x.get('name')} {x.get('target') or ''}", 90) for x in live["main_steps"][-6:]]
    try:
        owned = job_bg()
        ids = {b["id"] for b in owned}
        others = [b for b in bg_list(1) if b.get("status") == "running" and b["id"] not in ids]
    except Exception:
        owned, others = [], []
    kind = ("a scheduled task" if (state.get("running_job") or {}).get("meta", {}).get("scheduled") else
            "an automatic job from your bot (not something Kumar asked for)" if (state.get("running_job") or {}).get("meta", {}).get("system")
            else "a job for Kumar")
    lines = [f"The job Pepa is doing now ({kind}, started {job['started']}): {(job['task'] or '?')[:1500]}"]
    if job["changes"]:
        lines.append("Changes Kumar already made to it:\n" + "\n".join(f"- {c['t']}: {c['text'][:300]}" for c in job["changes"]))
    if job.get("provider") not in (None, "claude") or (job["task"] or "").startswith("/compact"):
        lines.append("(Right now this is a compaction or a backup-brain run.)")
    lines.append(f"What she is doing this moment: {one_line(doing, 200)}")
    if steps:
        lines.append("Her last steps: " + "; ".join(steps))
    lines.append("Background jobs (renders, narration...) running for this job:\n" +
                 ("\n".join(bg_line(b) for b in owned) if owned else "- none"))
    if others:
        lines.append("Other background jobs still running from earlier work:\n" + "\n".join(bg_line(b) for b in others[:6]))
    hs = job_helpers() if helpers is None else helpers
    lines.append("Squad helpers (subagents) she started for this job. Each does its own part of the work, and one can "
                 "be stopped without touching the others or the job. (H1, H2... are labels for your JSON answer only: Kumar "
                 "never sees them, so in the reply name the part in plain words, e.g. \"the download site\".)\n"
                 + ("\n".join(helper_line(h) for h in hs[-10:]) if hs else "- none"))
    if job["queue"]:
        lines.append("Waiting in her queue: " + " | ".join(one_line(q[0], 100) for q in job["queue"][:5]))
    if pushed:
        lines.append("Tasks Kumar pushed out of the queue, running now in their own helper runs next to the job: "
                     + " | ".join(f"{one_line(r['task'], 100)} (since {r['started'][11:16]})" for r in list(pushed.values())))
    if pend:
        lines.append(f"Pepa asked Kumar earlier: \"{pend['question']}\" about his message: \"{pend['body'][:600]}\". "
                     "He hasn't answered yet.")
    lines.append("Recent chat (oldest first):\n" + "\n".join(recent[-8:]))
    return "\n\n".join(lines)


def triage(text, pend=None, stop=False):
    """Sort a message Kumar sent while Pepa is busy. Returns {kind, target, parallel, uses_pending, reply} or None.
    stop: the message is a bare "stop" / "stop it" (command() sends it here when squad helpers are working)."""
    helpers = job_helpers()
    prompt = (
        "You sort Kumar's messages for Agent Pepa (she/her), his personal AI assistant. Pepa is busy on a job, and Kumar "
        "just sent the message at the end. Decide what kind of message it is and write the one short line Pepa sends "
        "back straight away.\n\n" + triage_context(pend, helpers) +
        f"\n\nKumar's new message (several messages in a row are joined; treat them as one instruction):\n<<<\n{text}\n>>>\n\n"
        "Kinds:\n"
        "- \"change\": a correction or change to the job she is doing now (\"say it like this\", \"use a different word\", "
        "\"make it shorter\", \"no, the other font\"), including a fix to one of that job's background jobs. Pepa will stop "
        "and redo only what it affects. If it is a change to earlier, finished work or to one of the OTHER background "
        "jobs, it is still \"change\" but set \"target\": \"other\".\n"
        "- \"cancel\": he wants work stopped or dropped (\"stop\", \"stop the works\", \"sorry, don't do that\", "
        "\"forget it\"). Work out WHAT he wants stopped. If it is only the part one squad helper is doing (he names it, "
        "or he was just asking or complaining about it in the recent chat, so \"it\" / \"that\" means that part), set "
        "\"target\": \"helper\" and \"helper\": that helper's number (H2 -> 2). Only that helper stops; the job and the "
        "other helpers keep going, and the reply says both: what stops and what keeps going. If that helper has "
        "already finished, still answer this way and say in the reply that it had already finished and won't be "
        "continued. Use \"target\": \"current\" only when he means the whole job. If helpers are working and you can't "
        "tell which he means, it is \"unclear\": ask \"only <that part>, or everything?\".\n"
        "- \"chat\": a quick question or comment that needs no action (\"how long left?\", \"nice\", \"thanks\"). The reply "
        "is the answer itself (1-2 sentences), from what you can see above; don't invent progress you can't see. "
        "Before you say Pepa is NOT doing something, check the squad helpers and background jobs above: work a helper "
        "is doing or has done in this job IS her work. Something missing from the queue can still be running there.\n"
        "- \"new\": new work, not about the current job. \"parallel\": true only if it is small and quick (a short answer "
        "that needs a look-up, a file read or a quick note) AND it can't clash with the current job: it doesn't touch the "
        "current job's files or background jobs, needs no GPU, render, narration, browser or desktop, and doesn't change "
        "Pepa's own setup. Otherwise false, and it waits in the queue.\n"
        "- \"unclear\": you can't tell whether it changes the current job or is new work. The reply is then ONE short "
        "question asking him which. Choose this rather than guess when a wrong guess would stop good work or lose his "
        "change.\n"
        "Separately, \"clear_queue\": true only if he clearly wants the WAITING work dropped (\"remove all in queue\", "
        "\"stop everything\", \"cancel all of it\"). Use it with \"cancel\" when he also wants the current job stopped, "
        "or with \"chat\" when he only wants the queue emptied.\n"
        + ("If his message answers Pepa's earlier question, set \"uses_pending\": true and judge his EARLIER message in "
           "the light of this answer (the kind is what that earlier message turns out to be).\n" if pend else "") +
        ("His message is a plain stop. It is never \"chat\", \"new\" or \"change\": answer \"cancel\" (one helper, or "
           "the whole job) or \"unclear\".\n" if stop else "") +
        "Separately, \"look\": true when answering needs a look at Pepa's live desktop screen (her own Linux desktop, "
        "the DESKTOP page of her Control Room): he asks what is on it, \"what is this?\" / \"can you see this?\" / \"can you "
        "do this?\" with nothing attached and nothing in the recent chat it could mean, what she is doing on her screen, or "
        "how something on it looks. \"show\": true only when he asks to SEE it (\"show me what you're doing\", \"send a "
        "screenshot\", \"let me see\"); never send a picture he didn't ask for. With look or show the kind is \"chat\" "
        "and the reply can be a short placeholder: a second step looks at the screen and writes the answer.\n"
        "\nThe reply: ONE short line in the language Kumar used (Sinhala if he wrote Sinhala), saying what Pepa decided, "
        "e.g. \"Got it, stopping and redoing the voice with your change\", \"Okay, stopping the video\", \"Added to the "
        "queue, after the current video\", \"Doing that alongside the video\". Name the job briefly. No promises about "
        "timing.\n\nAnswer ONLY with JSON: {\"kind\": \"change|cancel|chat|new|unclear\", \"target\": \"current|other\", "
        "\"helper\": number or null, \"parallel\": true|false, \"clear_queue\": true|false, \"uses_pending\": true|false, "
        "\"look\": true|false, \"show\": true|false, \"reply\": \"...\"}\n(\"target\" is \"helper\" only with \"cancel\".)"
    )
    try:
        r = subprocess.run([CLAUDE, "-p", "--output-format", "json", "--model", settings()["side_model"], "--tools", "",
                            "--no-session-persistence"],
                           input=prompt, capture_output=True, text=True, timeout=90, cwd=STATE_DIR)
        res = json.loads(r.stdout)
        record_usage("quick", "claude", text, res)
        if res.get("is_error"):
            raise ValueError(str(res.get("result"))[:200])
        m = re.search(r"\{.*\}", res.get("result", ""), re.S)
        d = json.loads(m.group(0))
        d["kind"] = str(d.get("kind", "")).lower().strip()
        d["reply"] = one_line(str(d.get("reply") or ""), 600)
        if d["kind"] not in KINDS or not d["reply"]:
            raise ValueError(f"bad triage answer: {m.group(0)[:200]}")
        d["_helpers"] = helpers  # the list its "helper" number points into
        return d
    except Exception as e:
        log("triage failed:", repr(e)[:300])
        return None


# ---------------- a look at Pepa's desktop for quick answers (2026-12-09) ----------------
# Kumar: "chat need to be able to see the desktop if i say something like what is this or can you do this ... also if i
# ask can you show me what you doing it should be able to show me only if possible not forcefully". The desktop is her
# own screen :5 (the DESKTOP page); his Windows screen is out of reach from WSL. It is never started for a look.
SCREENS = STATE_DIR / "screens"


def desktop_live():
    """Her desktop (:5) is on right now. Turned off by Kumar = off, even though her browser keeps a bare screen there."""
    if (Path(os.environ.get("PEPA_DESKTOP_STATE") or STATE_DIR) / "desktop-off").exists():
        return False
    if not Path("/tmp/.X11-unix/X5").exists():
        return False
    try:
        return subprocess.run(["xdpyinfo", "-display", ":5"], capture_output=True, timeout=4).returncode == 0
    except Exception:
        return False


def screen_grab(max_side=1600):
    """A JPEG of Pepa's desktop right now (state/screens/), or None if the desktop is off."""
    if not desktop_live():
        return None
    SCREENS.mkdir(parents=True, exist_ok=True)
    out = SCREENS / f"screen-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}.jpg"
    try:
        subprocess.run(["import", "-display", ":5", "-window", "root", "-resize", f"{max_side}x{max_side}>",
                        "-quality", "78", f"jpg:{out}"], capture_output=True, timeout=20)
    except Exception:
        return None
    if not out.is_file() or out.stat().st_size < 1000:
        return None
    for old in sorted(SCREENS.glob("screen-*.jpg"))[:-40]:  # keep the last 40
        try:
            old.unlink()
        except OSError:
            pass
    return out


def look_answer(text, img, pend=None):
    """The quick model answers Kumar's message with a picture of the desktop in front of it."""
    prompt = ("You answer for Agent Pepa (she/her), Kumar's personal AI assistant, while she is busy on a job. The picture "
              "is her live desktop right now: her own Linux desktop inside his PC, the one on the DESKTOP page of her Control "
              "Room (not his Windows screen). Answer his message from what you see, in 1-3 short sentences, in the language "
              "he used. Say what is actually on the screen and don't guess what you can't see. If WhatsApp is open on it, "
              "just say it is open: don't read out its chats unless he asks about them, and don't mention this rule. Only "
              "talk about the screen: don't promise or claim any other action (queueing, starting or stopping work). Plain "
              "text, no JSON.\n\n" + triage_context(pend) +
              f"\n\nKumar's message:\n<<<\n{text}\n>>>")
    msg = {"type": "user", "message": {"role": "user", "content": [
        {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                     "data": base64.b64encode(img.read_bytes()).decode()}},
        {"type": "text", "text": prompt}]}}
    r = subprocess.run([CLAUDE, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
                        "--model", settings()["side_model"], "--tools", "", "--no-session-persistence"],
                       input=json.dumps(msg) + "\n", capture_output=True, text=True, timeout=120, cwd=STATE_DIR)
    res = None
    for line in r.stdout.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("type") == "result":
            res = e
    if not res or res.get("is_error"):
        raise ValueError(str((res or {}).get("result") or r.stderr[-200:])[:200])
    record_usage("quick", "claude", text, res)
    return (res.get("result") or "").strip()


def look_reply(body, source, d, show=False, pend=None):
    img = screen_grab()
    if not img:
        say("My desktop is off right now, so there's nothing on it to " + ("show you." if show else "look at."),
            source=source, kind="quick")
        return
    try:
        ans = look_answer(body, img, pend)
    except Exception as e:
        log("look at the desktop failed:", repr(e)[:300])
        ans = ""
    log(f"quick look at the desktop{' (shown)' if show else ''}: {one_line(body, 80)}")
    if show:
        say(ans or "Here's my desktop right now.", files=[str(img)], source=source, kind="quick")
    else:
        say(ans or "I couldn't look at my screen just now. Ask me again in a moment.", source=source, kind="quick")


def change_job(text, source, reply):
    """Kumar changed the job that is running: stop the run and redo it with the change (run_job's loop does the redo)."""
    entry = {"t": datetime.now().strftime("%H:%M"), "text": text}
    with lock:
        live_turn = job["task"] is not None and job["claude_turn"]
        if live_turn:
            job["changes_new"].append(entry)
            job["stopped"] = True
        proc = job["proc"]
        task = job["task"]
    if live_turn:
        say(reply, source=source, kind="quick")
        if proc:
            kill_proc(proc)
    elif task is None:  # it finished while we were reading his message
        say(queue_or_start(change_followup(text, "the job you just finished"), source,
                           "That job had just finished, so I'll redo it with your change after what's running now.")
            or "That job had just finished, so I'm redoing it with your change now.", source=source, kind="quick")
    else:  # a compaction, a backup brain, or wrapping up: no Claude run to redirect
        queue_job(change_followup(text, task), source, front=True)
        say("Got it. I can't stop this step midway, so I'll apply your change right after it.", source=source, kind="quick")


def cancel_job(text, source, reply):
    """Kumar cancelled the running job: stop it and its background jobs, keep the queue, report what got done."""
    owned = job_bg()
    with lock:
        if job["task"] is None:
            busy = False
        else:
            busy = True
            turn = job["claude_turn"]
            job["changes_new"].clear()
            job["stopped"] = True
            cancel = {"t": datetime.now().strftime("%H:%M"), "text": text, "bg": [], "done": threading.Event()}
            if turn:
                job["cancel"] = cancel
            proc = job["proc"]
    if not busy:
        say("That job had already finished.", source=source, kind="quick")
        return
    say(reply or "Okay, stopping.", source=source, kind="quick")
    state.pop("running_job", None)  # a restart now mustn't pick the cancelled job back up
    save_state()
    if proc:
        kill_proc(proc)
    cancel["bg"] = [stop_bg(b) for b in owned]
    cancel["done"].set()
    if not turn and cancel["bg"]:
        say("Also stopped its background job" + ("s: " if len(cancel["bg"]) > 1 else ": ") + ", ".join(cancel["bg"]),
            source=source, role="system")


# ---------------- stopping ONE squad helper, and notes for a run that is going on ----------------
HELPER_STOPS = STATE_DIR / "helper-stops.json"   # read by bin/pepa-feedback-hook (PreToolUse)


def job_helpers():
    """The squad helpers (subagents) the current job started, oldest first, numbered for the triage."""
    if job["task"] is None:
        return []
    with live_lock:
        cur = live["job_id"]
        hs = [h for h in live["helpers"].values() if h["job_id"] == cur and h.get("type") not in ("workflow", "workflow agent")]
        return [{"n": i, "id": h["id"], "task_id": h.get("task_id"), "description": h["description"],
                 "status": h["status"], "started": h["started"][11:16], "ended": (h.get("ended") or "")[11:16],
                 "doing": h.get("doing") or "", "stop_asked": bool(h.get("stop_asked"))} for i, h in enumerate(hs, 1)]


def helper_line(h):
    st = ("working" + (f", now: {one_line(h['doing'], 80)}" if h["doing"] else "") if h["status"] == "running"
          else {"completed": "finished", "killed": "stopped"}.get(h["status"], h["status"]) + (f" {h['ended']}" if h["ended"] else ""))
    return (f"- H{h['n']} \"{one_line(h['description'], 100)}\" (started {h['started']}; {st}"
            + ("; Kumar already asked to stop it" if h["stop_asked"] else "") + ")")


def picked_helper(d):
    """The helper a triage answer wants stopped ({"kind": "cancel", "target": "helper", "helper": N}), or None."""
    if not d or d.get("kind") != "cancel" or str(d.get("target") or "").lower() != "helper":
        return None
    m = re.search(r"\d+", str(d.get("helper")))
    return next((h for h in d.get("_helpers") or [] if m and h["n"] == int(m.group(0))), None)


def helper_unpicked(d):
    """The triage said he means ONE part (target "helper") but named none we know."""
    return bool(d and d.get("kind") == "cancel" and str(d.get("target") or "").lower() == "helper" and not picked_helper(d))


def ask_which_part(text, source):
    names = [f"\"{one_line(h['description'], 60)}\"" for h in job_helpers() if h["status"] == "running"][:4]
    q = ("Which part should I stop: " + ", ".join(names) + ", or everything?" if names else
         "Do you want me to stop the whole job, or only one part of it? Tell me which.")
    pending_q.update(body=text, source=source, question=q, t=time.time())
    say(q, source=source, kind="quick")


def live_note(text, queue=False):
    """A note from the bot for main Pepa. While a Claude run is going she gets it after her next step (the
    PostToolUse hook); otherwise, or if that run ends first, with her next prompt (bot_notes)."""
    if job["task"] is not None and job["claude_turn"]:
        import fcntl
        with open(LIVE_FEEDBACK, "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(json.dumps({"t": datetime.now().strftime("%H:%M"), "source": "bot", "kind": "note", "queue": queue,
                                 "text": text, "seen": False}, ensure_ascii=False) + "\n")
    elif not queue:  # (a queue removal is kept in queue_notes already)
        state.setdefault("bot_notes", []).append(text)
        del state["bot_notes"][:-12]
        save_state()


def bot_notes():
    """Notes main Pepa hasn't seen yet, for the start of her next prompt. Returns (text, notes), like queue_notes."""
    notes = state.pop("bot_notes", None)
    if not notes:
        return "", []
    save_state()
    return ("[Notes from your bot about things Kumar did while you worked. Nothing to answer here.\n"
            + "\n".join(f"- {n}" for n in notes) + "]\n"), notes


def helper_stop_mark(task_id, description, text):
    """Have the hook refuse this helper's tool calls from now on (entries older than two days are dropped)."""
    with file_lock:
        try:
            stops = json.loads(HELPER_STOPS.read_text())
        except Exception:
            stops = {}
        old = (datetime.now() - timedelta(days=2)).isoformat()
        stops = {k: v for k, v in stops.items() if str(v.get("at", "")) >= old}
        stops[task_id] = {"at": now_iso(), "t": datetime.now().strftime("%H:%M"), "text": text[:300], "description": description}
        tmp = HELPER_STOPS.with_suffix(".tmp")
        tmp.write_text(json.dumps(stops, ensure_ascii=False))
        tmp.replace(HELPER_STOPS)


def helper_stops_clear():
    """A new job starts: earlier stop marks end here (no helper outlives the run it was stopped in, and Pepa has
    the note). Without this a helper Kumar stopped could never be picked up again, even when he asks for it."""
    with file_lock:
        try:
            if HELPER_STOPS.exists():
                HELPER_STOPS.unlink()
        except OSError:
            pass


def stop_helper(h, text, source, reply=None):
    """Kumar stopped ONE squad helper. The job and its other helpers keep going: nothing is killed here. That
    helper's tool calls are refused from now on (the hook), and main Pepa is told so she doesn't start it again."""
    with live_lock:
        lh = live["helpers"].get(h["id"])
        running = bool(lh and lh["status"] == "running")
        tid = (lh or h).get("task_id")
        if running:
            lh["stop_asked"] = now_iso()
            lh["doing"] = "Stopping: Kumar asked"
            lh["steps"].append({"t": now_iso(), "kind": "note", "text": f"Kumar asked to stop this helper: {text[:300]}"})
    name, at = one_line(h["description"], 100), datetime.now().strftime("%H:%M")
    if running:
        if tid:
            helper_stop_mark(tid, h["description"], text)
        live_note(f"Kumar stopped ONE of your squad helpers at {at}: \"{name}\"" + (f" (agent id {tid})" if tid else "") +
                  f". His words: \"{one_line(text, 200)}\". He means only that part, not the job. If it is still running, "
                  "stop it now (TaskStop), don't start it again and don't do its work yourself. Keep everything else "
                  "going: the job and the other helpers. In your final reply, tell him in one line that this part was "
                  "stopped and what it left behind.")
    else:
        live_note(f"At {at} Kumar said \"{one_line(text, 200)}\" about your squad helper \"{name}\", which had already "
                  "finished. He doesn't want that part: leave what it made as it is, don't continue it and don't build "
                  "on it unless he asks again. Keep everything else going.")
    log(f"helper stop ({'running' if running else 'already finished'}): {name}")
    say(reply or (f"Okay, stopping only \"{name}\". The rest keeps going." if running else
                  f"\"{name}\" had already finished, so I'm leaving it as it is. The rest keeps going."),
        source=source, kind="quick")


def stop_asked(text, source):
    """A bare "stop" / "stop it" while squad helpers are working. It may mean one of them (the thing he was just
    asking about) and not the whole job, so the quick model reads the chat first. A stop must always stop: if the
    quick model is down or gives anything but a clear answer, the whole job is cancelled as before."""
    side["busy"] += 1
    try:
        d = triage(text, None, stop=True)
    except Exception:  # whatever goes wrong here, his stop still stops the job
        log("stop triage failed:", traceback.format_exc()[-400:])
        d = None
    finally:
        side["busy"] -= 1
    h = picked_helper(d)
    log(f"stop while helpers work: {d['kind'] if d else 'triage failed'}"
        f"{' (helper: ' + one_line(h['description'], 60) + ')' if h else ''}")
    if h:
        stop_helper(h, text, source, d["reply"])
    elif helper_unpicked(d):
        ask_which_part(text, source)
    elif d and d["kind"] == "unclear":
        pending_q.update(body=text, source=source, question=d["reply"], t=time.time())
        say(d["reply"], source=source, kind="quick")
    else:
        cancel_job(text, source, d["reply"] if d and d["kind"] == "cancel" else "Okay, stopping.")


# ---------------- helper runs: small, unrelated work done alongside the main job ----------------
def start_side_job(body, source):
    if is_off():
        return False
    with lock:
        if side_job["task"] is not None:
            return False
        side_job.update(task=body, source=source, started=now_iso(), stopped=False)
    threading.Thread(target=run_side_job, args=(body, source), daemon=True).start()
    return True


def stop_side_job():
    proc = side_job.get("proc")
    if proc and proc.poll() is None:
        side_job["stopped"] = True
        kill_proc(proc)


def run_side_job(body, source):
    s = settings()
    head = HEADERS[source].format(t=datetime.now().strftime("%Y-%m-%d %H:%M"))
    prompt = (f"{head}\n[Helper run: you are a second run of Pepa, working alongside your main job, which is still going "
              f"(\"{one_line(job['task'] or '', 300)}\"). Do this small task and answer Kumar. Don't touch the main "
              "job's files or its background jobs, don't start renders, narration or other heavy work, don't use the "
              "GPU, the browser or the desktop, and don't edit or restart your own bot. If the task needs any of that, "
              "or will take more than a few minutes, don't start it: answer with exactly NEEDS_QUEUE and one line why.]\n"
              + body)
    cmd = [CLAUDE, "-p", "--output-format", "json", "--model", s["side_model"], "--dangerously-skip-permissions",
           "--add-dir", str(HOME), "--no-session-persistence", "--effort", "medium",
           "--settings", json.dumps({"advisorModel": "off"})] + toolkit_args(s)
    env = {**os.environ, "PATH": TOOL_PATH, "DISPLAY": ":5", "PEPA_SOURCE": source,
           "PEPA_TASK": ("[helper] " + body)[:300]}  # its own stamp, so cancelling the main job leaves its pepa-jobs alone
    env.pop("WAYLAND_DISPLAY", None)
    reply, res = "", None
    log("helper run:", one_line(body, 100))
    try:
        proc = subprocess.Popen(cmd, cwd=WORKSPACE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, start_new_session=True, env=env)
        side_job["proc"] = proc
        try:
            out, _ = proc.communicate(prompt, timeout=20 * 60)
        except subprocess.TimeoutExpired:
            kill_proc(proc)
            out = ""
        try:
            res = json.loads(out)
            record_usage("helper", "claude", body, res)
            reply = (res.get("result") or "").strip() if not res.get("is_error") else ""
        except Exception:
            reply = ""
        if side_job["stopped"]:
            say("Stopped the side task too.", source=source, role="system")
        elif reply.startswith("NEEDS_QUEUE"):
            why = reply[len("NEEDS_QUEUE"):].strip(" :-\n")
            say(queue_or_start(body, source, "That one needs more than a quick side task, so it's in the queue after the "
                               "current job." + (f" ({one_line(why, 160)})" if why else "")), source=source, kind="quick")
        elif reply:
            deliver(reply, source)
            notes = state.setdefault("side_notes", [])
            notes.append(f"- {datetime.now():%H:%M} Kumar: {one_line(body, 300)} -> you answered: {one_line(reply, 400)}")
            del notes[:-10]
            save_state()
        else:
            say(queue_or_start(body, source, "The side task didn't work out, so I queued it for after the current job."),
                source=source, kind="quick")
    except Exception:
        log("helper run failed:", traceback.format_exc()[-600:])
        say(queue_or_start(body, source, "The side task didn't work out, so I queued it for after the current job."),
            source=source, kind="quick")
    finally:
        side_job.update(proc=None, task=None, source=None, started=None)


# ---------------- Telegram input ----------------
def describe(msg):
    """Turn a Telegram message into prompt text (downloading media). Returns (text, files, kumar_text)."""
    text = msg.get("text") or msg.get("caption") or ""
    day = INBOUND / datetime.now().strftime("%Y-%m-%d")
    notes, files = [], []
    voice = msg.get("voice") or msg.get("audio")
    if voice:
        path = download(voice["file_id"], day, voice.get("file_name") or "voice.ogg")
        files.append(path)
        heard = ""
        try:
            heard = subprocess.run([STT, str(path)], capture_output=True, text=True, timeout=300).stdout.strip()
        except Exception as e:
            log("stt failed:", e)
        notes.append(f"[voice note saved at {path}]")
        notes.append(f"[local Sinhala speech-to-text heard: \"{heard}\" (may contain mistakes; "
                     "if it is English or looks garbled, transcribe the audio file yourself)]"
                     if heard else "[local speech-to-text returned nothing; transcribe the audio file yourself]")
        if heard and not text:
            text = f"🎤 {heard}"
    if msg.get("photo"):
        path = download(msg["photo"][-1]["file_id"], day, "photo.jpg")
        files.append(path)
        notes.append(f"[photo saved at {path}]")
    for key in ("document", "video", "video_note", "animation", "sticker"):
        if msg.get(key):
            m = msg[key]
            try:
                path = download(m["file_id"], day, m.get("file_name") or f"{key}{'.webp' if key == 'sticker' else ''}")
                files.append(path)
                notes.append(f"[{key} saved at {path}]")
            except Exception as e:
                notes.append(f"[{key} could not be downloaded: {e}]")
    if msg.get("reply_to_message"):
        rt = msg["reply_to_message"]
        quoted = (rt.get("text") or rt.get("caption") or "")[:800]
        if quoted:
            notes.append(f"[replying to: \"{quoted}\"]")
    body = " ".join([msg.get("text") or msg.get("caption") or ""] + notes).strip()
    return body, files, text


def handle_telegram(msg):
    user_id = (msg.get("from") or {}).get("id")
    if user_id not in ALLOWED or msg["chat"].get("type") != "private":
        log("ignored message from", user_id, msg["chat"].get("type"))
        return
    if is_off():
        post("kumar", (msg.get("text") or "").strip() or "[file]", source="telegram")
        return off_reply("telegram")
    text = (msg.get("text") or "").strip()
    if text and command(text, "telegram"):
        return
    body, files, shown = describe(msg)
    if not body:
        return
    post("kumar", shown, files, "telegram")
    submit(body, "telegram", files)


def telegram_loop():
    while True:
        if not telegram_enabled():
            time.sleep(5)
            continue
        try:
            updates = tg("getUpdates", offset=state["offset"], timeout=50,
                         allowed_updates=json.dumps(["message"]))
        except Exception as e:
            log("getUpdates failed:", e)
            zena_net(False, e)
            time.sleep(5)
            continue
        zena_net(True)
        for u in updates:
            state["offset"] = u["update_id"] + 1
            save_state()
            msg = u.get("message")
            if not msg:
                continue
            try:
                handle_telegram(msg)
            except Exception:
                log("handle failed:", traceback.format_exc())


# ---------------- the power key: shut down / START ----------------
# One key on the page stops everything: the running job, helper runs, the queue, gathered messages, waiting resumes,
# scheduled items and her background jobs. While the file below exists NOTHING starts (jobs, quick replies, schedules,
# resumes), whoever asks, until Kumar presses START on the page. The file survives a restart of the bot.
OFF_FILE = STATE_DIR / "power-off"
OFF_LINE = "I'm shut down. Open the Control Room on the PC and press START."
power = {"off": OFF_FILE.exists(), "said": {}, "busy": False}
MODEL_CLIS = {"claude", "codex", "gemini"} | {os.path.basename(x) for x in (CLAUDE, CODEX, GEMINI)}


def is_off():
    return power["off"]


class _Popen(subprocess.Popen):
    """The last line of defence while she's shut down: no model process can start, whoever asks."""
    def __init__(self, args, *a, **k):
        first = args[0] if isinstance(args, (list, tuple)) and args else args
        if power["off"] and os.path.basename(str(first)) in MODEL_CLIS and "--version" not in list(args)[1:2]:
            raise RuntimeError("Pepa is shut down: no model run")
        super().__init__(args, *a, **k)


subprocess.Popen = _Popen


def off_info():
    try:
        return json.loads(OFF_FILE.read_text())
    except Exception:
        return {}


def off_reply(source):
    """He wrote or spoke to her while she's off: one fixed line, no model. At most once a minute on Telegram/WhatsApp."""
    if source in ("telegram", "whatsapp", "notify"):
        if time.time() - power["said"].get(source, 0) < 60:
            return
        power["said"][source] = time.time()
    say(OFF_LINE, source=source, kind="quick")


def power_off(source="web"):
    """Shut down: mark it first (so nothing new can start), then stop everything that is running or waiting."""
    with lock:
        if power["off"] or power["busy"]:
            return {"ok": True, "off": True}
        power["busy"] = True
        power["off"] = True
    try:
        OFF_FILE.write_text(json.dumps({"t": now_iso()}))
    except Exception:
        log("power: couldn't write", OFF_FILE)
    log("power: shutting down (asked on", source + ")")
    try:
        was, waiting = job["task"], len(job["queue"])
        drop_inbox()
        pending_q.clear()
        resumes = cancel_limit_resume()
        lost = queued_scheduled()
        job["last_failed"] = None
        stop_job()                       # the main run, any helper run, and the whole queue
        for x in lost:
            SCHED.mark(x["id"], "dropped")
        stopped = ([f"the job I was on ({one_line(was, 80)})"] if was else []) + \
                  ([f"{waiting} waiting in my queue"] if waiting else []) + \
                  ([f"{resumes} job(s) waiting for Claude's limit"] if resumes else [])
        post("system", "Pepa is shut down. She does nothing until you press START."
             + (" Stopped: " + "; ".join(stopped) + "." if stopped else ""), source="web")
    except Exception:
        log("power off failed part-way:", traceback.format_exc()[-600:])
    threading.Thread(target=power_off_slow, daemon=True).start()
    return {"ok": True, "off": True}


def power_off_slow():
    """The parts that take seconds: her background jobs and the bot's own speech worker."""
    try:
        names = []
        for b in bg_list(2):
            if b.get("status") == "running" and JOB_ID_RE.match(str(b.get("id") or "")):
                try:
                    subprocess.run([str(PEPA_JOB), "stop", b["id"]], capture_output=True, text=True, timeout=90,
                                   env={**os.environ, "PEPA_STATE": str(STATE_DIR)})
                    names.append(str(b.get("name") or b["id"]))
                except Exception as e:
                    log("power: couldn't stop background job", b.get("id"), e)
        _bg_cache["t"] = 0
        if names:
            post("system", "Also stopped her background job" + ("s: " if len(names) > 1 else ": ") + ", ".join(names) + ".",
                 source="web")
        with sttw["lock"]:
            stt_stop()
    except Exception:
        log("power off (slow part) failed:", traceback.format_exc()[-600:])
    finally:
        try:  # anything a turn that was already ending put back meanwhile
            drop_inbox()
            with lock:
                job["queue"].clear()
                save_queue()
        except Exception:
            pass
        power["busy"] = False


def power_on(source="web"):
    """START: back on. What came due while she was off is reported, not run."""
    with lock:
        if not power["off"] or power["busy"]:
            return {"ok": True, "off": power["off"], "busy": power["busy"]}
        info = off_info()
        power["busy"] = True          # still off while the missed items are swept, so the schedule loop can't run them
    missed = []
    try:
        for item in SCHED.claim():
            if item["kind"] == "remind":
                SCHED.finish(item["id"], "missed")
            else:
                SCHED.mark(item["id"], "missed")
            missed.append(one_line(item.get("name") or item.get("text") or item["id"], 60))
    except Exception:
        log("power on: schedule sweep failed:", traceback.format_exc()[-400:])
    power["off"] = False
    power["busy"] = False
    try:
        OFF_FILE.unlink()
    except OSError:
        pass
    log("power: back on (asked on", source + ")")
    since = str(info.get("t") or "")[11:16]
    post("system", "Pepa is on again" + (f" (she was shut down at {since})" if since else "") + "."
         + (" Not run while she was off: " + ", ".join(f"\"{m}\"" for m in missed) + "." if missed else ""), source="web")
    return {"ok": True, "off": False, "missed": missed}


# ---------------- voice: the mic key on the page ----------------
# Kumar talks into the page's mic -> the clip is saved, turned into text on this PC (the same Whisper + Sinhala models
# the WhatsApp calls use) and handed to Pepa as a "voice" message; her answer is read aloud on the page (Piper).
STT_WORKER = ROOT / "whatsapp" / "stt-worker.py"
PIPER = HOME / ".local/bin/piper"
PIPER_VOICE = HOME / "models/piper/en_US-amy-medium.onnx"
FFMPEG = shutil.which("ffmpeg", path=TOOL_PATH) or "ffmpeg"
STT_IDLE = 300                 # the bot's own speech worker stops after this many quiet seconds (frees ~1.5 GB of GPU memory)
MAX_VOICE = 60 * 1024 ** 2     # bytes per clip
TTS_MAX = 700                  # characters of an answer that are read aloud; the rest stays on the screen
sttw = {"proc": None, "lock": threading.Lock(), "last": 0.0}
SINHALA_RE = re.compile(r"[඀-෿]")


def stt_stop():
    p, sttw["proc"] = sttw["proc"], None
    if p and p.poll() is None:
        try:
            p.terminate()
        except Exception:
            pass


def stt_idle_loop():
    while True:
        time.sleep(30)
        if sttw["proc"] and time.time() - sttw["last"] > STT_IDLE and sttw["lock"].acquire(blocking=False):
            try:
                if sttw["proc"] and time.time() - sttw["last"] > STT_IDLE:
                    log("voice: own speech worker idle, stopped")
                    stt_stop()
            finally:
                sttw["lock"].release()


def _stt_line(p, timeout):
    """One JSON line from the speech worker, or None (it died or took too long)."""
    end = time.time() + timeout
    while time.time() < end:
        if p.poll() is not None:
            return None
        ready, _, _ = select.select([p.stdout], [], [], 1.0)
        if not ready:
            continue
        line = p.stdout.readline()
        if not line:
            return None
        try:
            return json.loads(line)
        except Exception:
            continue
    return None


def stt_own(wav, timeout=150):
    """The bot's own speech worker (started on first use: the two models take a few seconds to load)."""
    with sttw["lock"]:
        p = sttw["proc"]
        if not p or p.poll() is not None:
            nv = HOME / ".local/share/uv/tools/whisper-ctranslate2/lib/python3.14/site-packages/nvidia"
            env = {**os.environ, "HF_HUB_OFFLINE": "1",
                   "LD_LIBRARY_PATH": f"/usr/lib/wsl/lib:{nv}/cublas/lib:{nv}/cudnn/lib:" + os.environ.get("LD_LIBRARY_PATH", "")}
            try:
                p = subprocess.Popen([str(STT_WORKER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env, start_new_session=True)
            except Exception as e:
                return {"error": f"couldn't start the speech worker ({e.__class__.__name__})"}
            sttw["proc"] = p
            first = _stt_line(p, 240)
            if not (first or {}).get("ready"):
                stt_stop()
                return {"error": "the speech-to-text models didn't load"}
            log(f"voice: own speech worker ready (loaded in {first.get('load_seconds')} s)")
        sttw["last"] = time.time()
        if wav is None:  # warm-up only
            return {"ready": True}
        try:
            p.stdin.write(json.dumps({"file": str(wav)}) + "\n")
            p.stdin.flush()
        except Exception as e:
            stt_stop()
            return {"error": f"the speech worker stopped ({e.__class__.__name__})"}
        out = _stt_line(p, timeout)
        sttw["last"] = time.time()
        if out is None:
            stt_stop()
            return {"error": "speech-to-text took too long"}
        return out


def stt_warm():
    """The mic was just opened: have a speech worker loaded by the time he stops talking."""
    if is_off():
        return "off"
    r = wa_call("/stt", {"probe": True}, timeout=4)
    if isinstance(r, dict) and r.get("ready"):
        return "bridge"
    p = sttw["proc"]
    if p and p.poll() is None:
        sttw["last"] = time.time()
        return "own"
    threading.Thread(target=stt_own, args=(None,), daemon=True).start()
    return "loading"


def stt(wav):
    """Speech -> {"en", "si", "lang", "prob"}. The WhatsApp bridge keeps the models loaded for calls, so ask it first
    (no extra GPU memory); if it isn't up, or is an older build without /stt, use the bot's own worker."""
    r = wa_call("/stt", {"file": str(wav)}, timeout=100)
    if isinstance(r, dict) and not r.get("error") and ("en" in r or "si" in r):
        return {**r, "via": "bridge"}
    r = stt_own(wav)
    return {**r, "via": "own"}


def voice_pick(r):
    """(what he most likely said, the other model's version or ""). English model when it heard English, else Sinhala."""
    en, si = str(r.get("en") or "").strip(), str(r.get("si") or "").strip()
    if r.get("lang") == "en" or not si:
        return en, (si if si != en else "")
    return si, (en if en != si else "")


def voice_take(clip, send=True):
    """One clip from the page's mic -> text and, with send, a message to Pepa. Returns the JSON for the page."""
    if is_off():  # shut down: nothing is listened to (the page shows the SHUT DOWN screen anyway)
        clip.unlink(missing_ok=True)
        return {"ok": False, "off": True, "error": "Pepa is shut down. Press START first."}
    wav = clip.with_suffix(".stt.wav")
    try:
        r = subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-i", str(clip), "-ar", "16000", "-ac", "1", str(wav)],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0 or not wav.exists() or wav.stat().st_size < 6400:  # under 0.2 s of sound
            clip.unlink(missing_ok=True)
            return {"ok": False, "error": "That recording was empty or couldn't be read."}
        secs = round((wav.stat().st_size - 44) / 32000, 1)
        t0 = time.time()
        out = stt(wav)
        took = round(time.time() - t0, 1)
    finally:
        wav.unlink(missing_ok=True)
    if out.get("error") and not (out.get("en") or out.get("si")):
        log("voice: speech-to-text failed:", out.get("error"))
        return {"ok": False, "error": "Speech-to-text didn't work: " + str(out["error"])[:160]}
    text, alt = voice_pick(out)
    log(f"voice: {secs} s clip -> {len(text)} characters in {took} s via {out.get('via')} "
        f"(language {out.get('lang')} {out.get('prob')})")
    if not text:
        clip.unlink(missing_ok=True)
        return {"ok": False, "error": "I didn't catch any words. Try again, a bit closer to the mic."}
    res = {"ok": True, "text": text, "lang": out.get("lang"), "seconds": secs, "took": took, "sent": False}
    if not send:
        clip.unlink(missing_ok=True)
        return res
    if is_off():  # shut down while this clip was being turned into text
        return {"ok": False, "off": True, "error": "Pepa is shut down. Press START first."}
    if command(text, "voice"):  # "stop", "cancel", "ultracode on" said out loud
        return {**res, "sent": True, "command": True}
    post("kumar", "🎤 " + text, source="voice")
    note = "[spoken through the Control Room mic; speech-to-text, so words may be misheard"
    if alt:
        note += f"; the other speech model heard: \"{alt[:600]}\""
    submit(f"{text} {note}; recording saved at {clip}]", "voice")
    return {**res, "sent": True}


def tts_clean(text):
    """What to read aloud from one of Pepa's answers: no code, links, Markdown marks or emoji; long answers are cut."""
    t = re.sub(r"^\s*SEND_FILE:.*$", " ", text or "", flags=re.M)
    t = re.sub(r"```.*?(```|\Z)", " (the code is on your screen) ", t, flags=re.S)
    t = re.sub(r"`([^`\n]*)`", r"\1", t)
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", " a link ", t)
    t = re.sub(r"^\s*\|.*\|\s*$", " ", t, flags=re.M)                      # table rows
    t = re.sub(r"^\s{0,3}(#{1,6}|[-*+•]|\d{1,2}[.)])\s+", "", t, flags=re.M)  # headings and list marks
    t = re.sub(r"[*_#>~|\\]", " ", t)
    t = re.sub(r"[\U0001F000-\U0001FAFF☀-➿️‍]", "", t)
    t = re.sub(r"(?<![.!?:;,])[ \t]*\n+\s*", ". ", t.strip())
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > TTS_MAX:
        cut = max(t.rfind(". ", 0, TTS_MAX), t.rfind("? ", 0, TTS_MAX), t.rfind("! ", 0, TTS_MAX))
        t = (t[:cut + 1] if cut > TTS_MAX // 3 else t[:TTS_MAX].rsplit(" ", 1)[0] + ".") + " The rest is on your screen."
    return t


def tts_wav(text):
    """Pepa's voice (Piper, English) for one answer -> (cached WAV path, the words) or (None, why not)."""
    words = tts_clean(text)
    if not re.search(r"\w", words):
        return None, "nothing to say"
    if len(SINHALA_RE.findall(words)) > len(words) * 0.15:
        return None, "sinhala"
    if not PIPER.exists() or not PIPER_VOICE.exists():
        return None, "no voice installed"
    d = MEDIA_CACHE / "tts"
    d.mkdir(parents=True, exist_ok=True)
    out = d / (hashlib.sha1(words.encode()).hexdigest()[:20] + ".wav")
    if not out.exists():
        for old in d.glob("*.wav"):  # clips from before today
            try:
                if time.time() - old.stat().st_mtime > 86400:
                    old.unlink()
            except OSError:
                pass
        tmp = d / (out.stem + f".{os.getpid()}.{threading.get_ident()}.part")
        r = subprocess.run([str(PIPER), "-m", str(PIPER_VOICE), "-f", str(tmp), "--length-scale", "0.95"],
                           input=words, capture_output=True, text=True, timeout=120)
        if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 1000:
            tmp.unlink(missing_ok=True)
            log("voice: piper failed:", (r.stderr or "")[-200:])
            return None, "the voice program failed"
        tmp.replace(out)
    return out, words


# ---------------- web page data ----------------
def status():
    s = settings()
    ctxs = state.get("context") or {}
    return {"busy": job["task"] is not None, "task": (job["task"] or "")[:300], "since": job["started"],
            "source": job["source"], "queued": len(job["queue"]), "queue": [q[0][:200] for q in job["queue"]],
            "queue_items": queue_items(),
            "side": side["busy"] > 0 or side_job["task"] is not None,
            "idle": job["task"] is None and side_job["task"] is None and not inbox["items"] and not inbox["working"] and not pushed,
            "pushed": pushed_view(),
            "session": state.get("session_id"), "model": s["main_model"],
            "side_model": s["side_model"], "provider": job.get("provider") or "claude",
            "context": ctxs, "telegram": telegram_enabled(), "can_resume_fallback": bool(job.get("last_failed")),
            "ui": int((UI_DIR / "index.html").stat().st_mtime),
            "limit_resume": min((x["at"] for x in state.get("limit_resume", [])), default=None),  # the page offers a reload when this changes
            "effort": s.get("effort", ""), "fast_mode": s.get("fast_mode", False), "brain": s.get("brain", "claude"),
            "advisor": s.get("advisor", "off"), "last_compact": state.get("last_compact"),
            "auto_compact": s.get("auto_compact", 80), "compacting": live.get("phase") == "compacting",
            "ultracode": bool(s.get("ultracode")), "workflow_size": s.get("workflow_size", "small"),
            "off": is_off(), "off_since": off_info().get("t") if is_off() else None, "features": list(FEATURES),
            "zena": {"count": len(zena["active"]), "power": min(100, sum(i["weight"] for i in zena["active"]))}}


def helper_view(h, full=False):
    d = {k: v for k, v in h.items() if k not in ("steps", "prompt")}
    d["steps_count"] = len(h["steps"])
    if full:
        d["steps"] = h["steps"]
        d["prompt"] = h["prompt"]
    return d


def live_view():
    with live_lock:
        cur = live["job_id"]
        helpers = [helper_view(h, full=(h["job_id"] == cur)) for h in live["helpers"].values()]
        el = int(time.time() - live["started_ts"]) if live["started_ts"] and job["task"] else 0
        out = {"phase": live["phase"] if job["task"] else "idle", "doing": live["doing"], "model": live["model"],
               "provider": live["provider"], "tools": live["tools"], "job_id": cur, "elapsed": el,
               "ultracode": bool(live.get("ultracode")) and bool(job["task"]),
               "helpers": helpers, "main_steps": live["main_steps"][-40:]}
    out["bg_running"] = bg_running_count()
    with live_lock:
        a = dict(live["advisor"])
    if not job["task"] and a.get("status") == "consulting":  # the job ended mid-consultation
        a["status"] = "idle"
    a["model"] = settings().get("advisor", "off")
    a["secs_now"] = round(time.time() - a["since"], 1) if a.get("since") else None
    a.pop("since", None)
    out["advisor"] = a
    out["status"] = status()
    return out


def helpers_today():
    """Helpers from earlier today (restored from helpers.jsonl after a restart; later lines win)."""
    today = datetime.now().strftime("%Y-%m-%d")
    seen = {h["id"] for h in live["helpers"].values()}
    latest = OrderedDict()
    for h in read_jsonl(HELPERS_LOG, since=today):
        if h["id"] not in seen:
            latest[h["id"]] = h
    return [helper_view(h) for h in latest.values()][-50:]


def find_helper(hid):
    with live_lock:
        if hid in live["helpers"]:
            return helper_view(live["helpers"][hid], full=True)
    for h in reversed(read_jsonl(HELPERS_LOG)):
        if h.get("id") == hid:
            return helper_view(h, full=True)
    return None


def reply_context(reply_to, quote=None):
    """Kumar replied to a chat message on the web page. Returns (record for the chat log, note for Pepa)."""
    try:
        rid = int(reply_to or 0)
    except (TypeError, ValueError):
        rid = 0
    if not rid:
        return None, ""
    m = next((e for e in reversed(read_chat(0, 100000)) if e.get("id") == rid), None)
    if not m:
        return None, ""
    full = (m.get("text") or "").strip()
    quote = (quote or "").strip()
    flat = lambda s: " ".join(re.sub(r"[*_`#>|~\[\]()-]", " ", s).split()).lower()  # ignore markdown marks
    if quote and flat(quote) not in flat(full):
        quote = ""  # only quote text that really is in that message
    text = quote or full
    names = [Path(f).name for f in m.get("files", [])]
    who = {"pepa": "your", "kumar": "my own", "system": "a system"}.get(m.get("role"), "a")
    when = str(m.get("t", ""))[11:16]
    q = text[:1500] + ("…" if len(text) > 1500 else "")
    part = "the part of " if quote and quote != full else ""
    note = f"[replying to {part}{who} message from {when}: \"{q}\""
    if m.get("files"):
        note += " (with files: " + ", ".join(m["files"][:5]) + ")"
    note += "]"
    rec = {"id": rid, "role": m.get("role"), "text": text[:300] + ("…" if len(text) > 300 else ""),
           "files": names[:3], "part": bool(part)}
    return rec, note


def helper_active(hid):
    """A helper is really working only while Pepa's job (the claude process it lives in) is running."""
    proc = job.get("proc")
    with live_lock:
        h = live["helpers"].get(hid)
        return bool(h and h.get("status") == "running" and h.get("job_id") == live["job_id"]
                    and proc and proc.poll() is None)


def helpers_delete(ids):
    """Forget finished helpers: drop them from the live view and from helpers.jsonl. Working ones are skipped."""
    ids = {str(i) for i in ids if i and not helper_active(str(i))}
    if not ids:
        return 0
    with live_lock:
        for hid in ids:
            live["helpers"].pop(hid, None)
    if HELPERS_LOG.exists():
        with file_lock:
            keep = []
            with open(HELPERS_LOG) as f:
                for line in f:
                    try:
                        if json.loads(line).get("id") in ids:
                            continue
                    except Exception:
                        pass
                    keep.append(line)
            tmp = HELPERS_LOG.with_suffix(".jsonl.tmp")
            tmp.write_text("".join(keep))
            tmp.replace(HELPERS_LOG)
    log(f"helpers deleted from the page: {len(ids)}")
    return len(ids)


def finished_helper_ids():
    with live_lock:
        ids = list(live["helpers"])
    ids += [h["id"] for h in helpers_today()]
    return [i for i in dict.fromkeys(ids) if not helper_active(i)]


def jobs_delete(ids):
    """Delete finished background jobs' records (job.json, log, progress). Running ones are skipped."""
    act = bg_active_units(max_age=0)
    n = 0
    for jid in ids:
        jid = str(jid)
        d = JOBS_DIR / jid
        if not JOB_ID_RE.match(jid) or not (d / "job.json").exists() or f"pepa-job-{jid}.scope" in act:
            continue
        shutil.rmtree(d, ignore_errors=True)
        n += 1
    _bg_cache["t"] = 0
    if n:
        log(f"background jobs deleted from the page: {n}")
    return n


def usage_view(days=7):
    since = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    recs = read_jsonl(USAGE_LOG, since=since)
    out = {"days": {}, "today": None, "jobs_today": []}
    today = datetime.now().strftime("%Y-%m-%d")
    for i in range(days):
        d = (datetime.now() - timedelta(days=days - 1 - i)).strftime("%Y-%m-%d")
        out["days"][d] = {"cost": 0.0, "tokens": 0, "by_model": {}, "by_kind": {}, "in": 0, "out": 0, "cache": 0,
                          "helper_tokens": 0, "by_provider": {},
                          "advisor": {"calls": 0, "secs": 0, "cost": 0.0, "tokens": 0, "jobs": 0}}
    for r in recs:
        d = r["t"][:10]
        if d not in out["days"]:
            continue
        day = out["days"][d]
        day["cost"] += r.get("cost") or 0
        day["helper_tokens"] += r.get("helper_tokens") or 0
        day["by_provider"][r.get("provider", "claude")] = day["by_provider"].get(r.get("provider", "claude"), 0) + 1
        toks = 0
        for m, u in (r.get("models") or {}).items():
            tk = u["in"] + u["out"] + u["cache_read"] + u["cache_write"]
            toks += tk
            bm = day["by_model"].setdefault(m, {"tokens": 0, "cost": 0.0})
            bm["tokens"] += tk
            bm["cost"] += u.get("cost") or 0
            day["in"] += u["in"]
            day["out"] += u["out"]
            day["cache"] += u["cache_read"] + u["cache_write"]
        day["tokens"] += toks
        adv = day["advisor"]
        adv["calls"] += r.get("advisor_calls") or 0
        adv["secs"] += r.get("advisor_secs") or 0
        adv["jobs"] += 1 if r.get("advisor_calls") else 0
        for m, u in (r.get("models") or {}).items():  # Fable is only ever the advisor here
            if "fable" in m:
                adv["cost"] += u.get("cost") or 0
                adv["tokens"] += u["in"] + u["out"] + u["cache_read"] + u["cache_write"]
        bk = day["by_kind"].setdefault(r["kind"], {"tokens": 0, "cost": 0.0, "runs": 0})
        bk["tokens"] += toks
        bk["cost"] += r.get("cost") or 0
        bk["runs"] += 1
        if d == today:
            out["jobs_today"].append({"t": r["t"], "task": r.get("task"), "kind": r["kind"],
                                      "provider": r.get("provider"), "cost": r.get("cost"), "tokens": toks})
    out["today"] = out["days"].get(today)
    out["jobs_today"].sort(key=lambda j: -(j["cost"] or 0))
    out["jobs_today"] = out["jobs_today"][:8]
    return out


def limits_view():
    try:
        return json.loads(LIMITS_FILE.read_text())
    except Exception:
        return None


def allowed_file(p):
    """Files the chat may show: anything under ~/pepa except secrets/private refs, or a file named in the chat."""
    try:
        p = Path(p).expanduser().resolve()
    except Exception:
        return None
    if not p.is_file():
        return None
    if str(p).startswith(str((ROOT / "secrets").resolve()) + "/"):
        return None
    if p.parent in ((ROOT / "state").resolve(), STATE_DIR.resolve()) and re.match(r"\.?mcp", p.name):
        return None  # MCP server settings hold API keys
    private = str(p).startswith(str((ROOT / "private-references").resolve()) + "/")
    if str(p).startswith(str(ROOT) + "/") and not private:
        return p
    # a private-references file only when Pepa (or Kumar) attached it to a chat message
    for e in read_chat(0, 100000):
        if str(p) in e.get("files", []):
            return p
    return None


# ---------------- storage (Files page) ----------------
STORAGE.mkdir(parents=True, exist_ok=True)
ROOTS = {"storage": (STORAGE, True), "workspace": (WORKSPACE, False)}


def storage_path(root, rel):
    """Resolve root + relative path, refusing anything outside the root. Returns (path, writable)."""
    if root not in ROOTS:
        raise ValueError("unknown root")
    base, writable = ROOTS[root]
    base = base.resolve()
    p = (base / (rel or "").lstrip("/")).resolve()
    if p != base and not str(p).startswith(str(base) + "/"):
        raise ValueError("outside root")
    return p, writable


def list_dir(root, rel, hidden=False):
    p, writable = storage_path(root, rel)
    if not p.is_dir():
        raise ValueError("not a folder")
    items = []
    for c in p.iterdir():
        if c.name.startswith(".") and not hidden:
            continue
        try:
            st = c.stat()
        except OSError:
            continue
        items.append({"name": c.name, "dir": c.is_dir(), "size": st.st_size if c.is_file() else None,
                      "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="minutes"),
                      "type": (mimetypes.guess_type(c.name)[0] or "") if c.is_file() else "folder"})
    items.sort(key=lambda i: (not i["dir"], i["name"].lower()))
    base = ROOTS[root][0].resolve()
    total = None
    if root == "storage":
        du = shutil.disk_usage(str(base))
        total = {"free": du.free, "total": du.total}
    return {"root": root, "path": str(p.relative_to(base)) if p != base else "", "writable": writable,
            "items": items, "disk": total, "abs": str(p)}


def safe_name(name):
    name = Path(name or "").name.strip()
    if not name or name in (".", ".."):
        raise ValueError("bad name")
    return name


# ---------------- skills & tools (Skills & Tools page) ----------------
SKILLS_DIR = WORKSPACE / ".claude" / "skills"          # Pepa's own skills: Kumar can add, edit, turn off, trash
SKILLS_OFF = WORKSPACE / ".claude" / "skills-off"      # turned-off skills wait here (Claude Code doesn't load them)
SHARED_SKILLS = HOME / ".claude" / "skills"            # Kumar's own Claude Code skills, Pepa uses them too: read-only here
SKILL_HISTORY = STATE_DIR / "skill-history"            # the old text of every edited skill
PROGRAMS_FILE = STATE_DIR / "programs.json"            # programs Pepa should know about -> workspace/TOOLS.md
TOOLS_MD = WORKSPACE / "TOOLS.md"
MCP_FILE = STATE_DIR / "mcp-servers.json"              # Kumar's MCP servers, on and off
MCP_RUN = STATE_DIR / "mcp.json"                       # generated: the servers that are on (--mcp-config)
LOADOUT_FILE = STATE_DIR / "loadout.json"              # what the last job actually loaded (init event)
SECRET = "••••••"
SKILL_RE = r"[a-z0-9][a-z0-9-]{0,63}"
MCP_RE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}"
toolkit_lock = threading.Lock()

DEFAULT_PROGRAMS = [
    ("ffmpeg", "Video and audio editing: cut, join, convert, resize, GPU (NVENC) export"),
    ("ffprobe", "Look inside media files: length, size, codecs, audio tracks"),
    ("whisper-gpu", "Speech to text on the GPU (English and other languages), captions"),
    ("sinhala-transcribe", "Sinhala speech to text for videos and audio"),
    ("sinhala-local-stt", "Quick local Sinhala transcript of voice notes"),
    ("yt-dlp", "Download videos and audio from YouTube and other sites"),
    ("auto-editor", "Cut silences and dead air out of videos and podcasts"),
    ("scenedetect", "Find scene changes in videos"),
    ("raea", "Render video, motion graphics and 3D scenes from code"),
    ("blender", "3D modelling and rendering"),
    ("node", "Run JavaScript tools (Remotion motion graphics in ~/studio/motion)"),
    ("npx", "Run JavaScript packages (npx remotion render ...)"),
    ("uv", "Install and run Python tools"),
    ("convert", "ImageMagick: resize, crop and convert images"),
    ("gog", "Google CLI: Gmail, Calendar, Drive, Sheets, Docs, YouTube and more"),
    ("codex", "GPT backup brain (Codex CLI)"),
    ("gemini", "Gemini backup brain (Gemini CLI)"),
    ("pepa-gui", "Open a GUI app on the live Desktop page"),
    ("~/pepa/bot/pepa-send", "Message Kumar on Telegram: pepa-send \"text\" or --file PATH"),
]

# Timers inside Claude Code live only as long as one `claude -p` run, so they silently never fire. Pepa uses pepa-schedule.
SESSION_TIMERS = ("CronCreate", "CronList", "CronDelete", "ScheduleWakeup")

BUILTIN_TOOLS = OrderedDict([
    ("Bash", ("Run commands and programs: ffmpeg, renders, installs, pepa-send, background jobs. "
              "Turning it off breaks most of her work, Telegram files and background jobs.", True)),
    ("Read", ("Read files, images and PDFs", True)),
    ("Edit", ("Change files", False)),
    ("Write", ("Create files", False)),
    ("WebSearch", ("Search the web", False)),
    ("WebFetch", ("Open web pages", False)),
    ("Task", ("Send helpers (subagents): the Squad page", False)),
    ("Skill", ("Use skills", False)),
    ("ToolSearch", ("Load extra tools when needed (MCP server tools come through it)", False)),
    ("NotebookEdit", ("Edit Jupyter notebooks", False)),
    ("Monitor", ("Watch a background job until it finishes", False)),
    ("TaskStop", ("Stop a helper or background task", False)),
    ("PushNotification", ("Send a push notification", False)),
    ("Artifact", ("Publish pages to claude.ai artifacts", False)),
    ("ArtifactComments", ("Read comments on claude.ai artifacts", False)),
    ("ArtifactData", ("Use data stored in claude.ai artifacts", False)),
    ("DesignSync", ("Sync designs with claude.ai", False)),
    ("SendMessage", ("Message other Claude sessions and helpers", False)),
    ("ListAgents", ("List other Claude sessions", False)),
    ("RemoteTrigger", ("Start cloud routines", False)),
    ("EnterWorktree", ("Work in a separate git worktree", False)),
    ("ExitWorktree", ("Leave a git worktree", False)),
    ("ReportFindings", ("Report code-review findings", False)),
])


def write_private(path, text):
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    tmp.replace(path)


def save_loadout(e):
    try:
        write_private(LOADOUT_FILE, json.dumps({
            "t": now_iso(), "model": e.get("model"), "tools": e.get("tools") or [],
            "mcp_servers": e.get("mcp_servers") or [], "skills": e.get("skills") or []}))
    except Exception as ex:
        log("loadout save failed:", ex)


def loadout():
    try:
        return json.loads(LOADOUT_FILE.read_text())
    except Exception:
        return {}


def which(cmd):
    if "/" in cmd:
        p = Path(cmd).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    return shutil.which(cmd, path=TOOL_PATH)


# ---- skills ----
def skill_meta(text):
    m = re.match(r"﻿?---[ \t]*\n(.*?)\n---[ \t]*(\n|$)", text, re.S)
    fm = m.group(1) if m else ""
    def field(k):
        mm = re.search(rf"^{k}:[ \t]*(.*)$", fm, re.M)
        if not mm:
            return ""
        v = mm.group(1).strip()
        if v in ("", ">", "|", ">-", "|-"):
            rest = fm[mm.end():].split("\n")[1:]
            buf = []
            for line in rest:
                if line.startswith((" ", "\t")) and line.strip():
                    buf.append(line.strip())
                else:
                    break
            v = " ".join(buf)
        return v.strip().strip('"').strip("'")
    em = re.search(r'"?emoji"?\s*:\s*"([^"]+)"', fm)
    bm = re.search(r'"?bins"?\s*:\s*\[([^\]]*)\]', fm)
    bins = re.findall(r"[\"']?([\w.+-]+)[\"']?", bm.group(1)) if bm else []
    return {"frontmatter": bool(m), "name": field("name"), "description": field("description"),
            "emoji": em.group(1) if em else "", "bins": bins}


def skill_dir(name, where):
    if not isinstance(name, str) or not re.fullmatch(SKILL_RE, name):
        raise ValueError("Skill names use small letters, numbers and dashes (like video-toolkit)")
    base = {"own": SKILLS_DIR, "off": SKILLS_OFF, "shared": SHARED_SKILLS}[where]
    d = base / name
    if where != "shared" and d.is_symlink():
        raise ValueError("refusing a linked folder")
    if d.exists() and d.resolve().parent != base.resolve():
        raise ValueError("outside the skills folder")
    return d


def find_own_skill(name):
    for where in ("own", "off"):
        d = skill_dir(name, where)
        if d.is_dir():
            return d, where == "own"
    return None, None


def skill_card(d, enabled, where):
    try:
        text = (d / "SKILL.md").read_text(errors="replace")
    except OSError:
        text = ""
    m = skill_meta(text)
    files = sum(1 for f in d.rglob("*") if f.is_file()) if where != "shared" else None
    return {"name": d.name, "title": m["name"] or d.name, "description": m["description"], "emoji": m["emoji"],
            "bins": [{"name": b, "ok": bool(which(b))} for b in m["bins"]], "enabled": enabled, "where": where,
            "files": files, "mtime": datetime.fromtimestamp((d / "SKILL.md").stat().st_mtime).isoformat(timespec="minutes")
            if (d / "SKILL.md").exists() else None}


def list_skills():
    own = []
    for base, on in ((SKILLS_DIR, True), (SKILLS_OFF, False)):
        if base.is_dir():
            for d in sorted(base.iterdir()):
                if d.is_dir() and not d.is_symlink() and (d / "SKILL.md").is_file() and re.fullmatch(SKILL_RE, d.name):
                    own.append(skill_card(d, on, "own"))
    shared = []
    if SHARED_SKILLS.is_dir():
        for d in sorted(SHARED_SKILLS.iterdir()):
            if d.is_dir() and (d / "SKILL.md").is_file():
                shared.append(skill_card(d, True, "shared"))
    own.sort(key=lambda c: (not c["enabled"], c["name"]))
    return own, shared


def skill_read(name, where):
    if where == "shared":
        d = skill_dir(name, "shared")
        enabled = True
    else:
        d, enabled = find_own_skill(name)
    if not d or not (d / "SKILL.md").is_file():
        raise ValueError("no such skill")
    files = []
    for f in sorted(d.rglob("*")):
        if f.is_file() and len(files) < 300:
            files.append({"path": str(f.relative_to(d)), "size": f.stat().st_size})
    return {"name": name, "where": where, "enabled": enabled, "readonly": where == "shared",
            "text": (d / "SKILL.md").read_text(errors="replace"), "files": files, "dir": str(d)}


def check_skill_text(name, text):
    if not isinstance(text, str) or not text.strip():
        raise ValueError("The skill is empty")
    if len(text.encode()) > 200_000:
        raise ValueError("Too long (200 KB max)")
    m = skill_meta(text)
    if not m["frontmatter"]:
        raise ValueError("SKILL.md must start with a --- header (name and description) and close it with ---")
    if m["name"] != name:
        raise ValueError(f"The header's name: line must be exactly \"{name}\" (the folder name)")
    if not m["description"]:
        raise ValueError("The header needs a description: line. Pepa reads it to decide when to use the skill")


def skill_save(data):
    name, text, new = data.get("name"), data.get("text"), bool(data.get("new"))
    skill_dir(name, "own")
    check_skill_text(name, text)
    with toolkit_lock:
        d, _ = find_own_skill(name)
        if new:
            if d or skill_dir(name, "shared").exists():
                raise ValueError(f"A skill called {name} already exists")
            d = skill_dir(name, "own")
            SKILLS_DIR.mkdir(parents=True, exist_ok=True)
            d.mkdir()
        elif not d:
            raise ValueError("no such skill")
        f = d / "SKILL.md"
        if f.exists():
            old = f.read_text(errors="replace")
            if old == text:
                return {"ok": True, "unchanged": True}
            h = SKILL_HISTORY / name
            h.mkdir(parents=True, exist_ok=True)
            (h / f"{datetime.now():%Y%m%d-%H%M%S}.md").write_text(old)
        tmp = d / ".SKILL.md.tmp"
        tmp.write_text(text)
        tmp.replace(f)
    log(f"skill {'created' if new else 'saved'} from the page: {name}")
    return {"ok": True}


def skill_toggle(data):
    name, on = data.get("name"), bool(data.get("on"))
    with toolkit_lock:
        d, enabled = find_own_skill(name)
        if not d:
            raise ValueError("no such skill")
        if enabled == on:
            return {"ok": True}
        dest = skill_dir(name, "own" if on else "off")
        if dest.exists():
            raise ValueError("a skill with that name is already there")
        dest.parent.mkdir(parents=True, exist_ok=True)
        d.rename(dest)
    log(f"skill turned {'on' if on else 'off'} from the page: {name}")
    return {"ok": True}


def skill_trash(data):
    name = data.get("name")
    with toolkit_lock:
        d, _ = find_own_skill(name)
        if not d:
            raise ValueError("no such skill")
        r = subprocess.run(["gio", "trash", str(d)], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            raise ValueError(r.stderr.strip()[:200] or "trash failed")
    log(f"skill moved to trash from the page: {name}")
    return {"ok": True}


# ---- programs ----
def programs():
    try:
        return json.loads(PROGRAMS_FILE.read_text())["programs"]
    except Exception:
        return [{"cmd": c, "what": w} for c, w in DEFAULT_PROGRAMS]


def write_tools_md(progs):
    lines = ["# Programs on this PC",
             "",
             "<!-- Made by the Control Room's Skills & Tools page from ~/pepa/state/programs.json.",
             "     Kumar keeps this list there; to change it, use that page (or edit programs.json). -->",
             "Kumar's list of programs you can use (run them with Bash). If one isn't installed, say so",
             "and offer to install it.", ""]
    lines += [f"- `{p['cmd']}`: {p['what']}" if p.get("what") else f"- `{p['cmd']}`" for p in progs]
    tmp = TOOLS_MD.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n")
    tmp.replace(TOOLS_MD)


def programs_save(data):
    items = data.get("programs")
    if not isinstance(items, list) or len(items) > 200:
        raise ValueError("bad list")
    out, seen = [], set()
    for it in items:
        cmd = str((it or {}).get("cmd") or "").strip()
        what = re.sub(r"\s+", " ", str((it or {}).get("what") or "")).strip()[:300]
        if not re.fullmatch(r"~?[\w./+-]{1,200}", cmd) or ".." in cmd.split("/"):
            raise ValueError(f"Bad program name: {cmd or '(empty)'}. Use the command you type, like ffmpeg")
        if cmd in seen:
            continue
        seen.add(cmd)
        out.append({"cmd": cmd, "what": what})
    with toolkit_lock:
        write_private(PROGRAMS_FILE, json.dumps({"programs": out}, indent=1, ensure_ascii=False))
        write_tools_md(out)
    log(f"programs list saved from the page ({len(out)} programs)")
    return {"ok": True}


def programs_view(own_skills, shared_skills):
    needs = {}
    for sk in own_skills + shared_skills:
        for b in sk["bins"]:
            needs.setdefault(b["name"], []).append(sk["name"])
    out = []
    listed = set()
    for p in programs():
        path = which(p["cmd"])
        base = p["cmd"].rsplit("/", 1)[-1]
        listed.update({p["cmd"], base})
        out.append({**p, "path": path, "listed": True, "skills": needs.get(base, [])})
    for b, sks in sorted(needs.items()):
        if b not in listed:
            out.append({"cmd": b, "what": "", "path": which(b), "listed": False, "skills": sks})
    return out


# ---- MCP servers ----
def mcp_servers():
    try:
        return json.loads(MCP_FILE.read_text()).get("servers", {})
    except Exception:
        return {}


def mcp_write(servers):
    write_private(MCP_FILE, json.dumps({"servers": servers}, indent=1, ensure_ascii=False))
    on = {k: v["config"] for k, v in servers.items() if v.get("on")}
    if on:
        write_private(MCP_RUN, json.dumps({"mcpServers": on}, indent=1, ensure_ascii=False))
    elif MCP_RUN.exists():
        MCP_RUN.unlink()


def mask(cfg):
    c = json.loads(json.dumps(cfg))
    for k in ("env", "headers"):
        if isinstance(c.get(k), dict):
            c[k] = {kk: SECRET for kk in c[k]}
    return c


def check_mcp_config(cfg, old=None):
    if not isinstance(cfg, dict):
        raise ValueError("bad server settings")
    allowed = {"type", "command", "args", "env", "url", "headers", "cwd", "timeout"}
    cfg = {k: v for k, v in cfg.items() if k in allowed and v not in (None, "", [], {})}
    t = cfg.get("type") or ("stdio" if cfg.get("command") else "http")
    if t not in ("stdio", "http", "sse"):
        raise ValueError("Type must be a program (stdio) or a web address (http / sse)")
    if t == "stdio":
        if not isinstance(cfg.get("command"), str) or not cfg["command"].strip():
            raise ValueError("A program server needs a command (like npx or uvx)")
        if not isinstance(cfg.get("args", []), list) or not all(isinstance(a, str) for a in cfg.get("args", [])):
            raise ValueError("args must be a list of words")
        cfg.pop("url", None); cfg.pop("headers", None)
    else:
        if not isinstance(cfg.get("url"), str) or not re.match(r"https?://", cfg["url"]):
            raise ValueError("A web server needs a URL starting with http:// or https://")
        cfg.pop("command", None); cfg.pop("args", None); cfg.pop("env", None); cfg.pop("cwd", None)
    cfg["type"] = t
    for k in ("env", "headers"):
        if k in cfg:
            if not isinstance(cfg[k], dict) or not all(isinstance(a, str) and isinstance(b, str) for a, b in cfg[k].items()):
                raise ValueError(f"{k} must be NAME=value lines")
            prev = ((old or {}).get(k) or {})
            for kk, vv in list(cfg[k].items()):
                if vv == SECRET:
                    if kk in prev:
                        cfg[k][kk] = prev[kk]
                    else:
                        raise ValueError(f"Type the value for {kk}")
    return cfg


def mcp_save(data):
    name, old_name = data.get("name"), data.get("old_name") or None
    if not isinstance(name, str) or not re.fullmatch(MCP_RE, name):
        raise ValueError("Server names use letters, numbers, - and _ (like github)")
    with toolkit_lock:
        servers = mcp_servers()
        if old_name and old_name not in servers:
            raise ValueError("no such server")
        if name in servers and name != old_name:
            raise ValueError(f"A server called {name} already exists")
        old = servers.get(old_name, {}).get("config") if old_name else None
        cfg = check_mcp_config(data.get("config"), old)
        on = bool(data.get("on", True))
        if old_name and old_name != name:
            servers.pop(old_name)
        servers[name] = {"on": on, "config": cfg, "added": servers.get(name, {}).get("added") or now_iso()}
        mcp_write(servers)
    log(f"MCP server saved from the page: {name} ({'on' if on else 'off'})")
    return {"ok": True}


def mcp_toggle(data):
    with toolkit_lock:
        servers = mcp_servers()
        if data.get("name") not in servers:
            raise ValueError("no such server")
        servers[data["name"]]["on"] = bool(data.get("on"))
        mcp_write(servers)
    return {"ok": True}


def mcp_delete(data):
    with toolkit_lock:
        servers = mcp_servers()
        if servers.pop(data.get("name"), None) is None:
            raise ValueError("no such server")
        mcp_write(servers)
    log(f"MCP server removed from the page: {data.get('name')}")
    return {"ok": True}


def mcp_test(data):
    """Start Claude Code with only this server, read its first (init) event, then stop it. No model reply needed."""
    name = data.get("name")
    srv = mcp_servers().get(name)
    if not srv:
        raise ValueError("no such server")
    tmp = STATE_DIR / f".mcp-test-{secrets.token_hex(4)}.json"
    write_private(tmp, json.dumps({"mcpServers": {name: srv["config"]}}))
    cmd = [CLAUDE, "-p", "--output-format", "stream-json", "--verbose", "--model", settings()["side_model"],
           "--strict-mcp-config", "--mcp-config", str(tmp), "--tools", "", "--settings", json.dumps({"advisorModel": "off"})]
    result = {"status": "no answer", "tools": []}
    proc = None
    try:
        proc = subprocess.Popen(cmd, cwd=STATE_DIR, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, start_new_session=True, env=brain_env())
        proc.stdin.write("Reply with just: ok")
        proc.stdin.close()
        def _kill():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except Exception:
                pass
        timer = threading.Timer(90, _kill)
        timer.start()
        for line in proc.stdout:
            try:
                e = json.loads(line)
            except Exception:
                continue
            if e.get("type") == "system" and e.get("subtype") == "init":
                st = next((m for m in e.get("mcp_servers") or [] if m.get("name") == name), {})
                result = {"status": st.get("status", "missing"),
                          "tools": [t.split("__", 2)[-1] for t in e.get("tools") or [] if t.startswith(f"mcp__{name}__")]}
                break
        timer.cancel()
    finally:
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except Exception:
                pass
        tmp.unlink(missing_ok=True)
    log(f"MCP test {name}: {result['status']} ({len(result['tools'])} tools)")
    return result


# ---- built-in tools ----
def tools_view():
    lo = loadout()
    disabled = settings().get("disabled_tools", [])
    names = list(BUILTIN_TOOLS) + [t for t in lo.get("tools", []) if not t.startswith("mcp__") and t not in BUILTIN_TOOLS and t not in SESSION_TIMERS]
    names += [t for t in disabled if t not in names]
    return [{"name": n, "what": BUILTIN_TOOLS.get(n, ("", False))[0], "key": BUILTIN_TOOLS.get(n, ("", False))[1],
             "on": n not in disabled, "loaded": n in lo.get("tools", [])} for n in names]


def toolkit_args(s):
    """Extra claude -p flags for the main session: blocked tools and Kumar's MCP servers."""
    args = []
    args += ["--disallowedTools", *sorted(set(s.get("disabled_tools") or []) | set(SESSION_TIMERS))]
    if MCP_RUN.exists() and any(v.get("on") for v in mcp_servers().values()):
        args += ["--mcp-config", str(MCP_RUN)]
    return args


def toolkit_view():
    own, shared = list_skills()
    lo = loadout()
    known = {s["name"] for s in own + shared}
    servers = mcp_servers()
    last = {m.get("name"): m.get("status") for m in lo.get("mcp_servers", [])}
    return {
        "skills": own, "shared": shared,
        "other_skills": [s for s in lo.get("skills", []) if s not in known],
        "programs": programs_view(own, shared),
        "mcp": [{"name": k, "on": v.get("on"), "config": mask(v["config"]), "last": last.get(k),
                 "tools": [t.split("__", 2)[-1] for t in lo.get("tools", []) if t.startswith(f"mcp__{k}__")]}
                for k, v in servers.items()],
        "account_mcp": [{"name": m.get("name"), "status": m.get("status"), "source": m.get("source"),
                         "tools": sum(1 for t in lo.get("tools", []) if t.startswith("mcp__" + re.sub(r"[^A-Za-z0-9_-]", "_", m.get("name") or "") + "__"))}
                        for m in lo.get("mcp_servers", []) if m.get("name") not in servers],
        "tools": tools_view(), "loadout_t": lo.get("t"),
        "paths": {"skills": str(SKILLS_DIR), "off": str(SKILLS_OFF), "shared": str(SHARED_SKILLS)},
    }


def toolkit_post(path, data):
    fn = {"/api/skills/save": skill_save, "/api/skills/toggle": skill_toggle, "/api/skills/trash": skill_trash,
          "/api/programs/save": programs_save, "/api/mcp/save": mcp_save, "/api/mcp/toggle": mcp_toggle,
          "/api/mcp/delete": mcp_delete, "/api/mcp/test": mcp_test}.get(path)
    if path == "/api/tools/save":
        return {"settings": save_settings({"disabled_tools": data.get("disabled") or []})}
    if not fn:
        raise ValueError("unknown action")
    return fn(data)


# ---------------- desktop (TigerVNC + noVNC) ----------------
# ---------------- desktop sound on Kumar's PC (2026-12-09) ----------------
# Kumar: "the desktop sound isnt come out for the my windows pc". Desktop apps now play into the sink pepa_desk
# (bin/pepa-desk-audio makes it the default instead of pepa_mic, which is the WhatsApp call microphone). Her Google
# browser stays on pepa_call (calls need that); while someone listens and no call is on, a loopback copies it into
# pepa_desk too. GET /api/desktop/audio streams pepa_desk as raw 48 kHz stereo s16le; the page plays it.
DESK_AUDIO = ROOT / "bin" / "pepa-desk-audio"
_da = {"n": 0, "loop": None, "watch": False, "lock": threading.Lock()}


def _da_loop(on):
    if on and _da["loop"] is None:
        try:  # a loopback left by a bot that died mid-stream
            out = subprocess.run(["pactl", "list", "short", "modules"], capture_output=True, text=True, timeout=5).stdout
            for line in out.splitlines():
                if "module-loopback" in line and "sink=pepa_desk" in line:
                    subprocess.run(["pactl", "unload-module", line.split()[0]], capture_output=True, timeout=5)
            r = subprocess.run(["pactl", "load-module", "module-loopback", "source=pepa_call.monitor", "sink=pepa_desk",
                                "latency_msec=40", "source_dont_move=true", "sink_dont_move=true"],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0 and r.stdout.strip().isdigit():
                _da["loop"] = r.stdout.strip()
        except Exception:
            log("desktop sound loopback failed:", traceback.format_exc()[-300:])
    elif not on and _da["loop"] is not None:
        subprocess.run(["pactl", "unload-module", _da["loop"]], capture_output=True, timeout=10)
        _da["loop"] = None


def _da_watch():
    while True:
        with _da["lock"]:
            if _da["n"] <= 0:
                _da_loop(False)
                _da["watch"] = False
                return
        call = bool((wa_call("/status", timeout=3) or {}).get("call")) if settings().get("whatsapp", True) else False
        with _da["lock"]:
            if _da["n"] > 0:
                _da_loop(not call)  # during a WhatsApp call her browser carries the call: don't play it on the PC
        time.sleep(2)


def desk_audio_open():
    try:
        if subprocess.run([str(DESK_AUDIO), "setup"], capture_output=True, timeout=20).returncode != 0:
            return False
    except Exception:
        return False
    with _da["lock"]:
        _da["n"] += 1
        if not _da["watch"]:
            _da["watch"] = True
            threading.Thread(target=_da_watch, daemon=True).start()
    return True


def desk_audio_close():
    with _da["lock"]:
        _da["n"] = max(0, _da["n"] - 1)


def desktop(action):
    if action in ("stop", "off"):  # Kumar turned the desktop off: an old-style screen takes the browser with it (not an attack)
        zena["desk_off"] = time.time()
    try:
        r = subprocess.run([str(DESKTOP), action], capture_output=True, text=True, timeout=60)
        out = (r.stdout or "").strip().splitlines()
        info = json.loads(out[-1]) if out and out[-1].startswith("{") else {"running": False, "error": r.stderr[-300:]}
    except Exception as e:
        info = {"running": False, "error": str(e)[:300]}
    return info


def system_end(targets, force=False):
    """END TASK on the SYSTEM page (system_end (2026-12-09)). Each [pid, start] is checked again here (same process,
    Kumar's own, not the bot) and stopped the way its part is meant to stop (pepa_system.route)."""
    done, refused, gone, terms, acted = [], [], [], [], set()
    for t in list(targets or [])[:60]:
        try:
            pid, start = int(t[0]), int(t[1])
        except (TypeError, ValueError, IndexError):
            continue
        p = pepa_system.resolve(pid, start)
        if not p:
            gone.append(pid)
            continue
        kind = p["end"]
        if not kind:
            refused.append({"pid": pid, "what": p["what"], "why": p["why"]})
            continue
        key = kind if kind != "term" else f"term:{pid}"
        if key in acted:
            done.append(pid)
            continue
        try:
            if kind.startswith("job:"):
                jid = kind[4:]
                if not JOB_ID_RE.match(jid):
                    raise ValueError("odd job id")
                subprocess.run([str(PEPA_JOB), "stop", jid], capture_output=True, text=True, timeout=90,
                               env={**os.environ, "PEPA_STATE": str(STATE_DIR)})
                _bg_cache["t"] = 0
            elif kind.startswith("unit:"):
                subprocess.run(["systemctl", "--user", "stop", kind[5:]], capture_output=True, text=True, timeout=60)
            elif kind == "desktop":
                desktop("off")
            else:
                os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
                terms.append((pid, start))
        except Exception as e:
            refused.append({"pid": pid, "what": p["what"], "why": f"Couldn't stop it: {e}"[:200]})
            continue
        acted.add(key)
        done.append(pid)
    end = time.time() + 3
    while terms and time.time() < end:
        if not any(pepa_system.alive(*x) for x in terms):
            break
        time.sleep(0.2)
    left = [pid for pid, start in terms if pepa_system.alive(pid, start)]
    log("system page: END", ("(force) " if force else "") + f"done={done} left={left} refused={[r['pid'] for r in refused]}")
    return {"ok": bool(done) and not left, "done": done, "left": left, "refused": refused, "gone": gone}


# ---------------- background jobs (pepa-job) + auto-resume ----------------
JOBS_DIR = STATE_DIR / "jobs"
PEPA_JOB = ROOT / "bin" / "pepa-job"
JOB_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[a-z0-9-]{1,40}$")
MAX_RESUMES = 2          # automatic resumes of the same job before Pepa gives up and just tells Kumar
RESUME_MAX_AGE = 24 * 3600
_bg_cache = {"t": 0, "units": set()}


def bg_active_units(max_age=4):
    if time.time() - _bg_cache["t"] < max_age:
        return _bg_cache["units"]
    try:
        out = subprocess.run(["systemctl", "--user", "list-units", "pepa-job-*", "--plain", "--no-legend", "--all"],
                             capture_output=True, text=True, timeout=10).stdout
        units = {ln.split()[0] for ln in out.splitlines() if ln.strip() and " active " in f" {ln} "}
    except Exception:
        units = _bg_cache["units"]
    _bg_cache.update(t=time.time(), units=units)
    return units


def bg_tail(path, n=40):
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 200_000))
            return f.read().decode("utf-8", "replace").splitlines()[-n:]
    except FileNotFoundError:
        return []


def bg_status(d, act=None):
    meta = json.loads((d / "job.json").read_text())
    ex = d / "exit.json"
    if ex.exists():
        e = json.loads(ex.read_text())
        meta.update(ended=e.get("ended"), code=e.get("code"))
        meta["status"] = "stopped" if e.get("how") == "stopped" else ("done" if e.get("code") == 0 else "failed")
    else:
        meta["status"] = "running" if f"pepa-job-{meta['id']}.scope" in (act if act is not None else bg_active_units()) else "interrupted"
        if meta["status"] == "interrupted":
            # A job that just started may not have its systemd scope registered yet: don't call that "cut off".
            try:
                if (datetime.now() - datetime.fromisoformat(meta["started"])).total_seconds() < 60:
                    meta["status"] = "running"
            except Exception:
                pass
    p = d / "progress"
    meta["progress"] = p.read_text(errors="replace").strip()[:200] if p.exists() else ""
    last = [ln for ln in bg_tail(d / "log", 12) if ln.strip() and not ln.startswith("=== ")]
    meta["last_line"] = last[-1][:200] if last else ""
    end = meta.get("ended") or (now_iso() if meta["status"] == "running" else None)
    try:
        meta["seconds"] = int((datetime.fromisoformat(end) - datetime.fromisoformat(meta["started"])).total_seconds()) if end else None
    except Exception:
        meta["seconds"] = None
    meta.pop("env", None)
    return meta


def bg_dirs(days=2):
    if not JOBS_DIR.is_dir():
        return []
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
    return [d for d in sorted(JOBS_DIR.iterdir(), reverse=True)
            if JOB_ID_RE.match(d.name) and d.name[:8] >= cutoff and (d / "job.json").exists()]


def bg_list(days=2):
    act = bg_active_units()
    out = []
    for d in bg_dirs(days)[:60]:
        try:
            out.append(bg_status(d, act))
        except Exception:
            continue
    return out


def bg_running_count():
    return sum(1 for u in bg_active_units() if u.startswith("pepa-job-"))


def untracked_procs():
    """Processes left in pepa.service that don't belong to a running job of the bot (e.g. old `nohup` jobs).
    They die whenever the bot restarts, which is why long work should go through pepa-job."""
    try:
        cg = Path("/proc/self/cgroup").read_text().strip().split("::", 1)[-1]
        pids = [int(x) for x in Path(f"/sys/fs/cgroup{cg}/cgroup.procs").read_text().split()]
    except Exception:
        return []
    me = os.getpid()
    info = {}
    for pid in pids:
        try:
            st = Path(f"/proc/{pid}/stat").read_text()
            rest = st[st.rindex(")") + 2:].split()
            info[pid] = {"ppid": int(rest[1]), "sid": int(rest[3]), "start": int(rest[19])}
        except Exception:
            continue

    def attached(pid):
        seen = 0
        while pid in info and seen < 64:
            if info[pid]["ppid"] == me:
                return True
            pid, seen = info[pid]["ppid"], seen + 1
        return False
    groups = {}
    for pid, i in info.items():
        if pid == me or attached(pid):
            continue
        groups.setdefault(i["sid"], []).append(pid)
    out = []
    hz, boot = os.sysconf("SC_CLK_TCK"), time.time() - float(Path("/proc/uptime").read_text().split()[0])
    for sid, ps in groups.items():
        lead = min(ps, key=lambda p: info[p]["start"])
        try:
            cmd = Path(f"/proc/{lead}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
            cwd = os.readlink(f"/proc/{lead}/cwd")
        except Exception:
            continue
        if re.search(r"Xtigervnc|vncserver|xfce4|xfwm4|xfdesktop|xfsettingsd|Thunar|dbus-|at-spi|ssh-agent|websockify|panel/wrapper", cmd):
            continue  # Pepa's desktop (older builds started it inside the bot)
        out.append({"pid": lead, "procs": len(ps), "command": cmd[:300], "cwd": cwd,
                    "started": datetime.fromtimestamp(boot + info[lead]["start"] / hz).isoformat(timespec="seconds")})
    return sorted(out, key=lambda x: x["started"])


def queue_job(body, source, meta=None, front=False):
    """Hand work to Pepa from the bot itself (no quick reply, no queue limit)."""
    if is_off():
        return log("shut down: dropped a job the bot wanted to start:", one_line(body, 120))
    item = qitem(body, source, meta)
    with lock:
        if job["task"] is None:
            job["task"] = body
            threading.Thread(target=run_job, args=item, daemon=True).start()
        else:
            job["queue"].insert(0, item) if front else job["queue"].append(item)
            save_queue()


def queue_plan(body="", forced=None):
    """The brain(s) a waiting task will run on as the settings stand now: the main one, its advisor, and the backups
    that take over at a limit. Only what is already known about the backups is used (the page asks every second)."""
    s = settings()
    if _fb_cache["v"] is None and not _fb_cache.get("warming"):
        _fb_cache["warming"] = True  # nobody has checked the backups since the bot started: once, in the background
        threading.Thread(target=fallback_status, daemon=True).start()
    fb = _fb_cache["v"] or {}

    def other(p, role):
        return {"role": role, "brain": p,
                "model": {"gpt": s.get("gpt_model"), "gemini": s.get("gemini_model"), "local": LLM_ALIAS}.get(p) or ""}

    brain = forced or s.get("brain", "claude")
    if brain in BACKUPS and fb.get(brain, {}).get("ready"):
        return [other(brain, "main")]
    plan = [{"role": "main", "brain": "claude", "model": s["main_model"], "effort": s.get("effort")}]
    if body.startswith("/compact"):
        return plan
    if s.get("advisor") in ADVISORS and s["advisor"] != "off":
        plan.append({"role": "advisor", "brain": "claude", "model": s["advisor"]})
    if s.get("fallback"):
        plan += [other(p, "backup") for p in s.get("fallback_order", []) if p in BACKUPS and fb.get(p, {}).get("ready")]
    return plan


def queue_items():
    """The waiting work, with what the Queue window shows for each: when it joined and how long ago (waited, in
    seconds), which model put it there (via) and what will run it (plan)."""
    with lock:
        q = list(job["queue"])
    out = []
    for i, it in enumerate(q, 1):
        meta = it[3] if len(it) > 3 and isinstance(it[3], dict) else {}
        try:
            waited = max(0, int((datetime.now() - datetime.fromisoformat(meta["queued"])).total_seconds()))
        except (KeyError, TypeError, ValueError):
            waited = None  # queued before the time was recorded
        out.append({"n": i, "text": it[0][:500], "source": it[1],
                    "kind": "scheduled" if meta.get("scheduled") else "automatic" if meta.get("system") else "kumar",
                    "queued": meta.get("queued"), "waited": waited, "via": meta.get("via"),
                    "plan": queue_plan(it[0], it[2] if len(it) > 2 else None)})
    return out


def queue_view():
    """The work waiting behind the current job (for `pepa-queue` and the page)."""
    return {"current": (job["task"] or "")[:300] or None, "queue": queue_items()}


def queue_remove(numbers=None, text=None, by=None):
    """Take items out of the queue (1-based numbers; None = all). Returns the items removed.

    text: how the ONE item looked to whoever asked (the start of it). The queue moves up when a job ends, so the
    item is removed only if it still starts that way; if it moved, nothing is removed and None comes back.
    by="kumar": he removed it himself on the page, so the chat and Pepa's main session are told (queue_dropped).
    Without it (bin/pepa-queue), Pepa did it herself and already knows."""
    with lock:
        if text is not None:
            n = next(iter(numbers), 0) if numbers and len(numbers) == 1 else 0
            if not (1 <= n <= len(job["queue"]) and job["queue"][n - 1][0].startswith(text)):
                return None
        keep, gone = [], []
        for i, it in enumerate(job["queue"], 1):
            (gone if numbers is None or i in numbers else keep).append(it)
        job["queue"][:] = keep
        save_queue()
    lost = [it[3]["scheduled"] for it in gone if len(it) > 3 and isinstance(it[3], dict) and it[3].get("scheduled")]
    for x in lost:
        SCHED.mark(x["id"], "dropped")
    if gone:
        log(f"queue: removed {len(gone)} item(s)" + (" (Kumar, on the page)" if by == "kumar" else ""))
        if by == "kumar":
            queue_dropped(gone)
            what = " | ".join(f"\"{one_line(it[0], 140)}\"" for it in gone[:6]) + (" ..." if len(gone) > 6 else "")
            say(f"You took {'this' if len(gone) == 1 else 'these'} out of my queue, so I won't do "
                f"{'it' if len(gone) == 1 else 'them'}: {what}", source="web", role="system")
    return gone


# ---------------- pushed tasks (2026-12-09) ----------------
# Kumar: "in queue it need to be able to force push the queued task to a sub agent". The page's ⇉ key takes a waiting
# task out of the queue and starts it NOW in its own run of Pepa (main model and effort), next to the main job. Unlike
# the quick helper run it may do the whole task (no NEEDS_QUEUE, no 20-minute cap). /stop and SHUT DOWN stop it too;
# a restart puts it back at the front of the queue.
pushed = {}          # id -> {"id", "task", "source", "started", "meta", "proc", "stopped"}
PUSH_MAX = 3
PUSH_TIMEOUT = 4 * 3600


def pushed_view():
    return [{"id": r["id"], "task": r["task"][:500], "source": r["source"], "started": r["started"]} for r in list(pushed.values())]


def save_pushed():
    state["pushed"] = [{"id": r["id"], "task": r["task"], "source": r["source"], "started": r["started"], "meta": r.get("meta") or {}}
                       for r in list(pushed.values())]
    save_state()


def queue_push(n, text):
    """Start waiting task n now in a helper run. Returns (code, message): 200 started, 409 the queue moved, 429 full."""
    if is_off():
        return 409, OFF_LINE
    with lock:
        if len(pushed) >= PUSH_MAX:
            return 429, f"{PUSH_MAX} pushed tasks are already running. Wait for one to finish."
        if not (1 <= n <= len(job["queue"]) and (not text or job["queue"][n - 1][0].startswith(text))):
            return 409, "The queue just moved, so nothing was pushed. Look again and retry."
        it = job["queue"].pop(n - 1)
        save_queue()
        rec = {"id": secrets.token_hex(3), "task": it[0], "source": it[1] if it[1] in HEADERS else "web", "started": now_iso(),
               "meta": it[3] if len(it) > 3 and isinstance(it[3], dict) else {}, "proc": None, "stopped": False}
        pushed[rec["id"]] = rec
        save_pushed()
    threading.Thread(target=run_pushed, args=(rec,), daemon=True).start()
    log("queue: pushed to a helper run:", one_line(rec["task"], 100))
    say(f"Starting this now in a helper run, next to my current job: \"{one_line(rec['task'], 160)}\"", source=rec["source"], role="system")
    return 200, "ok"


def stop_pushed(pid=None):
    n = 0
    for r in list(pushed.values()):
        if pid and r["id"] != pid:
            continue
        r["stopped"] = True
        proc = r.get("proc")
        if proc and proc.poll() is None:
            kill_proc(proc)
        n += 1
    return n


def run_pushed(rec):
    s = settings()
    body, source = rec["task"], rec["source"]
    head = HEADERS[source].format(t=datetime.now().strftime("%Y-%m-%d %H:%M"))
    if (rec.get("meta") or {}).get("scheduled"):
        head = (f"[Scheduled task, set earlier for Kumar. It is {datetime.now():%Y-%m-%d %H:%M} Asia/Colombo now. Your reply "
                f"goes to him on {source}. Running on a schedule doesn't widen your red lines.]")
    prompt = (f"{head}\n[Helper run: Kumar took this task out of your queue and told you to start it NOW, in a second run of "
              f"you that works alongside your main job (still going: \"{one_line(job['task'] or 'nothing right now', 300)}\"). "
              "Do the whole task and answer Kumar. Don't touch the main job's files, windows or background jobs, and don't "
              "edit or restart your own bot. The GPU, the desktop and the browser are shared with the main job: use them if "
              "this task needs them, but never close or stop what the main job has open or running.]\n" + body)
    cmd = [CLAUDE, "-p", "--output-format", "json", "--model", s["main_model"], "--dangerously-skip-permissions",
           "--add-dir", str(HOME), "--no-session-persistence", "--effort", s.get("effort") or "high",
           "--settings", json.dumps({"advisorModel": "off"})] + toolkit_args(s)
    env = {**brain_env(), "PEPA_SOURCE": source, "PEPA_TASK": ("[helper] " + body)[:300]}
    reply, res = "", None
    try:
        proc = subprocess.Popen(cmd, cwd=WORKSPACE, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, start_new_session=True, env=env)
        rec["proc"] = proc
        if rec["stopped"]:
            kill_proc(proc)
        try:
            out, _ = proc.communicate(prompt, timeout=PUSH_TIMEOUT)
        except subprocess.TimeoutExpired:
            kill_proc(proc)
            out = ""
        try:
            res = json.loads(out)
            record_usage("helper", "claude", body, res)
            reply = (res.get("result") or "").strip() if not res.get("is_error") else ""
        except Exception:
            reply = ""
        if rec["stopped"]:
            say(f"Stopped the pushed task: \"{one_line(body, 120)}\"", source=source, role="system")
        elif reply:
            deliver(reply, source)
            notes = state.setdefault("side_notes", [])
            notes.append(f"- {datetime.now():%H:%M} Kumar pushed this out of your queue to a helper run of you: "
                         f"{one_line(body, 300)} -> it answered: {one_line(reply, 400)}")
            del notes[:-10]
            save_state()
        else:
            say(queue_or_start(body, source, "The pushed task didn't work out in its helper run, so it's back in the queue.",
                               front=True, via=None) or "The pushed task didn't work out in its helper run, so I'm doing it now.",
                source=source, kind="quick")
    except Exception:
        log("pushed task failed:", traceback.format_exc()[-600:])
        say(queue_or_start(body, source, "The pushed task didn't start, so it's back in the queue.", front=True, via=None)
            or "The pushed task didn't start, so I'm doing it now.", source=source, kind="quick")
    finally:
        pushed.pop(rec["id"], None)
        save_pushed()


def queue_dropped(items):
    """Kumar took waiting work out of the queue himself. Pepa's main session never saw it (it only meets a queued
    message when its turn comes), so keep a note for her next prompt (queue_notes)."""
    if not items:
        return
    notes = state.setdefault("queue_notes", [])
    notes.extend({"t": datetime.now().strftime("%Y-%m-%d %H:%M"), "text": it[0][:1500]} for it in items)
    del notes[:-12]
    save_state()
    try:  # she is working right now: tell her after her next step, so she doesn't start one of them early or in the squad
        live_note("Kumar just took " + ("this waiting task" if len(items) == 1 else "these waiting tasks") + " out of your queue himself: "
                  + " | ".join(f"\"{one_line(it[0], 300)}\"" for it in items[:6]) + ". Don't do "
                  + ("it" if len(items) == 1 else "them") + ", not later and not in the squad, unless he asks again. If a "
                  "helper of yours is already working on one, stop that helper now (TaskStop) and leave the rest going.", queue=True)
    except Exception:
        log("queue note for the running job failed:", traceback.format_exc()[-300:])


def queue_notes():
    """The waiting work Kumar removed, for the start of the main session's next prompt. Returns (text, notes);
    run_job puts the notes back if that prompt never reached Claude."""
    notes = state.pop("queue_notes", None)
    if not notes:
        return "", []
    save_state()
    return ("[Note from your bot: Kumar took these waiting tasks out of your queue himself, before you started them. "
            "Don't do them unless he asks again. A later message of his may still refer to one of them. Nothing to "
            "answer here.\n" + "\n".join(f"- removed {n['t']}: \"{n['text']}\"" for n in notes) + "]\n"), notes


def save_queue():
    state["queue"] = [[q[0], q[1], q[2] if len(q) > 2 else None, q[3] if len(q) > 3 else {}] for q in job["queue"]]
    save_state()


def bg_check():
    """Tell Pepa about background jobs that failed or were cut off, once each, so she can fix and restart them."""
    handled = state.setdefault("bg_handled", {})
    act = bg_active_units(max_age=0)
    for d in bg_dirs(3):
        if d.name in handled:
            continue
        try:
            s = bg_status(d, act)
        except Exception:
            continue
        if s["status"] not in ("failed", "interrupted"):
            continue
        handled[d.name] = {"status": s["status"], "t": now_iso(), "name": s["name"]}
        save_state()
        when = s.get("ended") or s["started"]
        try:
            age = (datetime.now() - datetime.fromisoformat(when)).total_seconds()
        except Exception:
            age = 0
        source = s.get("source") if s.get("source") in HEADERS else "telegram"
        tries = sum(1 for v in handled.values() if v.get("name") == s["name"]
                    and v.get("t", "") >= (datetime.now() - timedelta(hours=12)).isoformat())
        what = (f"failed (exit code {s.get('code')}) at {str(s.get('ended'))[11:16]}" if s["status"] == "failed"
                else "was cut off (the PC or WSL closed, or it was killed)")
        if age > RESUME_MAX_AGE or tries > MAX_RESUMES:
            say(f"Background job \"{s['name']}\" {what}. "
                + ("It's too old to pick up on my own." if age > RESUME_MAX_AGE else "I already tried to fix it twice, so I stopped.")
                + " Tell me if you want it restarted.", source=source, role="system")
            continue
        log(f"background job {d.name} {s['status']}: handing it to Pepa (try {tries})")
        say(f"Background job \"{s['name']}\" {what}. I'm looking into it.", source=source, role="system")
        lines = "\n".join(bg_tail(d / "log", 30))[-3000:]
        body = (f"Your background job \"{s['name']}\" (pepa-job id {d.name}) {what}.\n"
                f"It was started for: \"{s.get('task') or '?'}\"\nCommand: {' '.join(s.get('command', []))[:600]}\n"
                f"Folder: {s.get('cwd')}\nYour resume note: {s.get('resume') or '(none)'}\n"
                f"Last log lines:\n```\n{lines}\n```\n"
                "Find out what happened. If it's still worth doing, fix the cause and restart it with pepa-job, continuing "
                "from where it stopped (don't redo finished parts). Then tell Kumar in one or two sentences what happened "
                f"and what you did. (Automatic attempt {tries} of {MAX_RESUMES}.)")
        queue_job(body, source, {"system": True})



# ---------------- ZENA: whatever attacks Pepa's work (incident layer) ----------------
# Each incident = an "activated tower" in a Map sector, with what / since / what clears it. It clears itself when its
# cause is gone; an idle, healthy system has none. The page shows a ZENA chip, a monitor drawer and Map towers.
ZENA_KINDS = {  # kind: (Map sector, weight for ZENA power %, serious = Telegram alert)
    "limit": ("SYSTEM", 30, True), "energy": ("SYSTEM", 15, False), "bgjob": ("STUDIO", 15, True),
    "service": ("SYSTEM", 25, True), "network": ("WEB", 30, False), "joberr": ("SYSTEM", 20, True),
    "intrusion": ("WEB", 35, True), "pressure": ("FILES", 20, True),
}
zena = {"active": [], "cleared": [], "net_fail": 0, "net_since": None, "job_err": None, "refused": [],
        "svc_seen": {}, "dismissed": {}, "lock": threading.Lock(), "first": True}
ZENA_SERVICES = {"pepa-wa.service": "WhatsApp bridge", "pepa-browser.service": "Google browser"}


def zena_refused(why, who=""):
    """A request Pepa's page refused (wrong origin / host / token)."""
    zena["refused"].append((time.time(), why, who[:80]))
    del zena["refused"][:-50]


def zena_net(ok, err=None):
    if ok:
        zena["net_fail"], zena["net_since"] = 0, None
    else:
        zena["net_fail"] += 1
        zena["net_since"] = zena["net_since"] or now_iso()
        zena["net_err"] = str(err)[:160]


def zena_job(err=None):
    zena["job_err"] = {"t": now_iso(), "msg": str(err)[:300]} if err else None


def _svc_states():
    try:
        out = subprocess.run(["systemctl", "--user", "show", "-p", "Id,ActiveState", *ZENA_SERVICES],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return {}
    res, cur = {}, None
    for line in out.splitlines():
        if line.startswith("Id="):
            cur = line[3:]
        elif line.startswith("ActiveState=") and cur:
            res[cur] = line[12:]
    return res


def _hhmm(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M")
    except Exception:
        return "?"


def zena_scan():
    """Work out the active incidents right now."""
    s = settings()
    off = set(s.get("zena_off") or [])
    out = []

    def add(kind, iid, title, detail, clears, since=None, action=None):
        if kind in off:
            return
        sec, w, serious = ZENA_KINDS[kind]
        out.append({"id": iid, "kind": kind, "sector": sec, "weight": w, "serious": serious, "title": title,
                    "detail": detail, "clears": clears, "since": since or now_iso(), "action": action})

    for x in state.get("limit_resume", []) or []:
        add("limit", "limit-" + str(x.get("at")), "Claude limit block",
            f"A job is waiting for Claude's limit. It resumes at {_hhmm(x.get('at'))}.",
            "when the limit resets and the job picks back up", x.get("since"), {"label": "OPEN ENERGY", "href": "#energy"})
    lim = limits_view() or {}
    thr = int(s.get("zena_energy") or 15)
    for k, name in (("five_hour", "5-hour"), ("seven_day", "weekly")):
        w = lim.get(k) or {}
        if w.get("used") is not None and (1 - w["used"]) * 100 < thr:
            add("energy", "energy-" + k, f"Energy low: {name} limit {max(0, round((1 - w['used']) * 100))}% left",
                f"Under {thr}% of the {name} limit is left. It resets at {_hhmm(w.get('resets'))}.",
                f"at {thr}% left again or at the reset", lim.get("t"), {"label": "OPEN ENERGY", "href": "#energy"})
    try:
        dirs = bg_dirs(1)
        metas = [bg_status(d) for d in dirs]
        for m in metas:
            if m["status"] not in ("failed", "interrupted"):
                continue
            ended = m.get("ended") or m.get("started")
            try:
                if (datetime.now() - datetime.fromisoformat(ended)).total_seconds() > 12 * 3600:
                    continue
            except Exception:
                pass
            later_ok = any(o.get("name") == m.get("name") and o["status"] in ("done", "running") and o["started"] > m["started"] for o in metas)
            if later_ok:
                continue
            add("bgjob", "bgjob-" + m["id"], f"Background job {m['status']}: {m.get('name') or m['id']}",
                (m.get("last_line") or "")[:160] or f"exit code {m.get('code')}",
                "when it is re-run successfully (or after 12 hours)", ended, {"label": "OPEN SQUAD", "href": "#squad"})
    except Exception:
        log("zena bgjob scan failed:", traceback.format_exc()[-300:])
    for unit, st_ in _svc_states().items():
        name = ZENA_SERVICES.get(unit, unit)
        if st_ == "active":
            zena["svc_seen"][unit] = True
        elif st_ == "failed" or (st_ in ("inactive", "deactivating") and zena["svc_seen"].get(unit)):
            if unit == "pepa-wa.service" and not s.get("whatsapp", True):
                continue
            if unit == "pepa-browser.service" and time.time() - zena.get("desk_off", 0) < 120:
                continue  # closed by Kumar turning the desktop off; pepa-wa brings it back (alarm only if it doesn't)
            add("service", "service-" + unit, f"Service down: {name}", f"{unit} is {st_}.",
                "when the service is running again", None, {"label": "OPEN DESKTOP", "href": "#desktop"})
    if zena["net_fail"] >= 3:
        add("network", "network", "Network down: Telegram unreachable",
            f"{zena['net_fail']} failed checks in a row ({zena.get('net_err', '')[:90]}).",
            "when Telegram answers again", zena["net_since"])
    if zena["job_err"]:
        add("joberr", "joberr-" + zena["job_err"]["t"], "Claude stopped a job with an error", zena["job_err"]["msg"][:200],
            "when the next job finishes normally", zena["job_err"]["t"])
    now = time.time()
    rec = [r for r in zena["refused"] if now - r[0] < 600]
    strangers = 0
    try:
        wl = STATE_DIR / "whatsapp.log"
        if wl.exists():
            cutoff = datetime.utcnow() - timedelta(minutes=10)
            for line in bg_tail(wl, 400):
                if "ignored message from" in line:
                    try:
                        if datetime.strptime(line[:19], "%Y-%m-%d %H:%M:%S") >= cutoff:
                            strangers += 1
                    except ValueError:
                        pass
    except Exception:
        pass
    if rec or strangers:
        parts = []
        if rec:
            parts.append(f"{len(rec)} request(s) refused by Pepa's page (last: {rec[-1][1]}{' from ' + rec[-1][2] if rec[-1][2] else ''})")
        if strangers:
            parts.append(f"{strangers} WhatsApp message(s) from people who aren't Kumar")
        add("intrusion", "intrusion", "Intrusion attempt", "; ".join(parts) + ".", "after 10 quiet minutes",
            datetime.fromtimestamp(rec[0][0]).isoformat(timespec="seconds") if rec else None)
    try:
        du = shutil.disk_usage(str(HOME))
        mem = {l.split(":")[0]: int(l.split()[1]) for l in Path("/proc/meminfo").read_text().splitlines()[:5]}
        free_gb = du.free / 1e9
        mem_used = 100 - mem.get("MemAvailable", 0) * 100 / max(1, mem.get("MemTotal", 1))
        if free_gb < 10 or mem_used > 90:
            bits = ([f"only {free_gb:.1f} GB disk free"] if free_gb < 10 else []) + ([f"memory {mem_used:.0f}% used"] if mem_used > 90 else [])
            add("pressure", "pressure", "Disk or memory pressure", ", ".join(bits).capitalize() + ".",
                "at 10 GB free and under 90% memory", None, {"label": "OPEN FILES", "href": "#files"})
    except Exception:
        pass
    return out


def zena_tick():
    with zena["lock"]:
        prev = {i["id"]: i for i in zena["active"]}
        cur = [i for i in zena_scan() if zena["dismissed"].get(i["id"]) is None]
        for i in cur:  # keep the first-seen time
            if i["id"] in prev:
                i["since"] = prev[i["id"]]["since"] or i["since"]
        ids = {i["id"] for i in cur}
        for iid, old in prev.items():
            if iid not in ids:
                zena["cleared"].insert(0, {**old, "cleared": now_iso()})
        zena["cleared"] = zena["cleared"][:20]
        for iid in list(zena["dismissed"]):  # a dismissed tower can come back once its cause went away and returned
            if iid not in {i["id"] for i in zena_scan()}:
                zena["dismissed"].pop(iid, None)
        new = [i for i in cur if i["id"] not in prev]
        zena["active"] = cur
        first, zena["first"] = zena["first"], False
    for i in new:
        log(f"X.A.N.A. tower activated: {i['title']} ({i['sector']})")
        if not first and i["serious"] and settings().get("zena_telegram", True) and i["kind"] != "network":
            try:
                tg_text(KUMAR_CHAT, f"⚠ X.A.N.A. attack: {i['title']}. {i['detail']} Clears {i['clears']}.")
            except Exception:
                pass
    try:
        (STATE_DIR / 'zena.json').write_text(json.dumps({"active": cur, "cleared": zena["cleared"]}, default=str))
    except Exception:
        pass


def zena_view():
    act = zena["active"]
    return {"active": act, "cleared": zena["cleared"][:10], "power": min(100, sum(i["weight"] for i in act)),
            "kinds": {k: {"sector": v[0], "serious": v[2]} for k, v in ZENA_KINDS.items()}}


def zena_loop():
    time.sleep(8)
    while True:
        try:
            zena_tick()
        except Exception:
            log("X.A.N.A. check failed:", traceback.format_exc()[-400:])
        time.sleep(10)


def bg_watch():
    time.sleep(20)  # let a resumed main job claim first
    while True:
        if is_off():  # shut down: failed background jobs and limit resumes are not handed to her
            time.sleep(15)
            continue
        try:
            bg_check()
        except Exception:
            log("background job check failed:", traceback.format_exc()[-400:])
        try:
            limit_check()
        except Exception:
            log("limit resume check failed:", traceback.format_exc()[-400:])
        time.sleep(15)


def resume_after_restart():
    """The bot stopped mid-job (crash, restart, PC closed): pick the job and the queue back up."""
    rj, q = state.pop("running_job", None), state.pop("queue", None) or []
    cut = state.pop("pushed", None) or []
    save_state()
    items = []
    if rj and rj.get("body"):
        src = rj.get("source") if rj.get("source") in HEADERS else "telegram"
        try:
            age = (datetime.now() - datetime.fromisoformat(rj["t"])).total_seconds()
        except Exception:
            age = 0
        short = rj["body"][:140] + ("…" if len(rj["body"]) > 140 else "")
        hhmm_ = str(rj.get("t", ""))[11:16]
        if rj.get("resumes", 0) >= MAX_RESUMES:
            say(f"My job was cut off again ({short}). I already resumed it {MAX_RESUMES} times, so I stopped. "
                "Send it again if you still want it.", source=src, role="system")
        elif age > RESUME_MAX_AGE:
            say(f"A job was cut off at {hhmm_} when I closed ({short}). It's over a day old, so I didn't restart it. "
                "Send it again if you still want it.", source=src, role="system")
        else:
            say(f"I was restarted in the middle of a job (cut off at {hhmm_}). Picking it back up: {short}", source=src, role="system")
            note = (f"\n\n[Automatic resume: your run of this job was cut off at {hhmm_} because the bot restarted or the PC "
                    "closed. Check what's already done (files, `pepa-job list`, your notes) and continue from where it "
                    "stopped. Don't redo finished work.]")
            items.append((rj["body"] + note, src, None, {**(rj.get("meta") or {}), "resumes": rj.get("resumes", 0) + 1,
                                                       "orig": rj["body"]}))
    for pj in cut:
        if isinstance(pj, dict) and pj.get("task"):
            src = pj.get("source") if pj.get("source") in HEADERS else "web"
            say(f"A task you pushed to a helper run was cut off when I restarted, so it's back in my queue: "
                f"{one_line(pj['task'], 140)}", source=src, role="system")
            items.append((pj["task"], src, None, pj.get("meta") or {}))
    for it in q:
        if isinstance(it, list) and it and it[0]:
            items.append((it[0], it[1] if it[1] in HEADERS else "telegram", it[2] if len(it) > 2 else None,
                          it[3] if len(it) > 3 and isinstance(it[3], dict) else {}))
    if not items:
        return
    log(f"resuming after restart: {len(items)} job(s)")
    with lock:
        job["task"] = items[0][0]
        job["queue"].extend(items[1:])
    save_queue()
    threading.Thread(target=run_job, args=items[0], daemon=True).start()


# ---------------- resume after Claude's usage limit resets (or an outage clears) ----------------
LIMIT_TRIES = 3     # times one job is picked back up after limits before Pepa gives up
OUTAGE_WAIT = 15 * 60


def limit_reset_at():
    """(epoch, window) when the limit that just blocked Claude resets, or (None, None) if it wasn't a plan limit."""
    lim = limits_view() or {}
    try:
        fresh = (datetime.now() - datetime.fromisoformat(lim.get("t", ""))).total_seconds() < 15 * 60
    except Exception:
        fresh = False
    if not fresh:
        return None, None
    blocked = [k for k in ("five_hour", "seven_day") if (lim.get(k) or {}).get("status") == "rejected"]
    if not blocked and lim.get("status") == "rejected" and lim.get("type") in ("five_hour", "seven_day"):
        blocked = [lim["type"]]
    times = [((lim.get(k) or {}).get("resets"), k) for k in blocked if (lim.get(k) or {}).get("resets")]
    return max(times) if times else (None, None)


def schedule_limit_resume(body, source, meta):
    """Claude stopped this job on a limit/outage: pick it up again by itself when Claude is back."""
    orig = meta.get("orig") or body
    tries = int(meta.get("limit_tries", 0)) + 1
    waiting = [w for w in state.get("limit_resume", []) if w.get("body") != orig]
    if tries > LIMIT_TRIES:
        state["limit_resume"] = waiting
        save_state()
        say(f"Claude has blocked this job {LIMIT_TRIES} times now, so I stopped retrying it. Send it again later, "
            "or /gpt, /gemini or /local to run it on a backup brain.", source=source, role="system")
        return
    at, window = limit_reset_at()
    kind = "limit" if at else "outage"
    at = (int(at) + 90) if at else int(time.time()) + OUTAGE_WAIT  # a little after the reset
    waiting.append({"body": orig, "source": source, "at": at, "kind": kind, "window": window, "t": now_iso(),
                    "meta": {k: v for k, v in meta.items() if k in KEPT_META}, "tries": tries})
    state["limit_resume"] = waiting
    save_state()
    when = datetime.fromtimestamp(at)
    day = "" if when.date() == datetime.now().date() else f" on {when:%a %d %b}"
    why = {"five_hour": "the 5-hour limit resets", "seven_day": "the weekly limit resets"}.get(window, "Claude is back")
    log(f"limit resume scheduled for {when:%Y-%m-%d %H:%M} ({kind})")
    say(f"I'll pick this job back up with Claude by myself at {when:%H:%M}{day}, when {why}. "
        "Send /stop to cancel that, or /gpt, /gemini or /local to continue now on a backup brain.", source=source, role="system")


def cancel_limit_resume(body=None):
    """Drop waiting resumes (all, or the one for this job). Returns how many were dropped."""
    w = state.get("limit_resume", [])
    keep = [x for x in w if body is not None and x.get("body") != body and not body.startswith(x.get("body", "\0"))]
    state["limit_resume"] = keep
    save_state()
    return len(w) - len(keep)


def limit_check():
    w = state.get("limit_resume", [])
    due = [x for x in w if x.get("at", 0) <= time.time()]
    if not due:
        return
    state["limit_resume"] = [x for x in w if x not in due]
    save_state()
    for x in due:
        short = x["body"][:140] + ("…" if len(x["body"]) > 140 else "")
        say(f"Claude should be back now. Picking the job back up: {short}", source=x["source"], role="system")
        note = (f"\n\n[Automatic resume: this job stopped at {x['t'][11:16]} because Claude "
                f"{'hit its usage limit' if x.get('kind') == 'limit' else 'was unavailable'}. It should be back now. Check "
                "what's already done (files, `pepa-job list`, your notes) and continue from where it stopped. Don't redo finished work.]")
        queue_job(x["body"] + note, x["source"], {**(x.get("meta") or {}), "orig": x["body"], "limit_tries": x.get("tries", 1)})


# ---------------- reminders and scheduled tasks (bin/pepa-schedule) ----------------
SCHED_LATE = 180                  # later than this and Pepa says when it was meant to happen
SCHED_TASK_MAX_AGE = 12 * 3600    # an overdue task older than this is reported, not run
SCHED_REMIND_GIVE_UP = 24 * 3600  # stop re-sending an undeliverable reminder after this


def due_words(t):
    return f"{t:%H:%M}" if t.date() == datetime.now().date() else f"{t:%a %d %b %H:%M}"


def phone_source(channel):
    """Where a message must go so it reaches Kumar's phone (a web-only message wouldn't)."""
    return "whatsapp" if channel == "whatsapp" else "notify"


def send_reminder(text, channel):
    """True once it has really left. WhatsApp falls back to Telegram."""
    if channel == "whatsapp" and settings().get("whatsapp", True):
        r = wa_call("/send", {"text": text, "files": []}, timeout=60)
        if not r.get("error"):
            return True
        log("reminder: whatsapp failed, trying Telegram:", r["error"])
    if not telegram_enabled():
        return channel != "whatsapp"  # Telegram switched off: the chat log is the delivery
    try:
        tg("sendMessage", timeout=30, chat_id=KUMAR_CHAT, text=text[:4000])
        return True
    except Exception as e:
        log("reminder: Telegram failed, will retry:", e)
        return False


def fire_reminder(item):
    due = datetime.fromisoformat(item["due"])
    age = (datetime.now() - due).total_seconds()
    text = f"⏰ {item['text']}" + (f"\n(This was due {due_words(due)}.)" if age > SCHED_LATE else "")
    if item.get("logged") != item["due"]:  # show it in the chat once, however many times sending is retried
        with SCHED.lock():
            if not SCHED.get(item["id"]):
                return  # cancelled just now
            item["logged"] = item["due"]
            SCHED.save(item)
        post("pepa", text, source=item["channel"])
    if send_reminder(text, item["channel"]):
        SCHED.finish(item["id"])
        log(f"reminder {item['id']} delivered")
    elif age > SCHED_REMIND_GIVE_UP:
        SCHED.finish(item["id"], "missed")
        post("system", f"I couldn't deliver the reminder \"{item['name']}\" for a day, so I stopped trying.", source="web")


def fire_task(item):
    due = datetime.fromisoformat(item["due"])
    if (datetime.now() - due).total_seconds() > SCHED_TASK_MAX_AGE:
        SCHED.mark(item["id"], "missed")
        say(f"I missed the scheduled task \"{item['name']}\" (due {due_words(due)}) because I wasn't running. "
            "It's over 12 hours late, so I didn't run it. Tell me if you still want it.",
            source=phone_source(item["channel"]), role="system")
        return
    source = item["channel"] if item["channel"] in ("telegram", "whatsapp") else "telegram"
    log(f"scheduled task {item['id']} due {item['due']}: queued")
    post("system", f"⏰ Scheduled task: {item['name']}" + (" (runs after the current job)" if job["task"] else ""), source=source)
    queue_job(item["text"], source, {"system": True, "scheduled": {"id": item["id"], "due": item["due"], "name": item["name"]}})


def schedule_check():
    for item in SCHED.claim():
        try:
            fire_reminder(item) if item["kind"] == "remind" else fire_task(item)
        except Exception:
            log("scheduled item failed:", item.get("id"), traceback.format_exc()[-400:])


def schedule_loop():
    time.sleep(20)  # let a resumed job claim first, and the network come up
    while True:
        try:
            if not is_off():  # while she's shut down nothing fires; START reports what came due
                schedule_check()
        except Exception:
            log("schedule check failed:", traceback.format_exc()[-400:])
        time.sleep(10)


def queued_scheduled():
    """Scheduled tasks waiting in the queue (about to be thrown away by /stop or /new)."""
    with lock:
        return [q[3]["scheduled"] for q in job["queue"] if len(q) > 3 and q[3] and q[3].get("scheduled")]


def report_dropped(lost, source):
    for x in lost:
        SCHED.mark(x["id"], "dropped")
    if lost:
        say("That also took these scheduled tasks out of my queue, so they won't run: "
            + ", ".join(f"\"{x['name']}\"" for x in lost) + ".", source=source, role="system")


def schedule_view():
    return [{**i, "repeats": pepa_schedule.describe_repeat(i.get("repeat"))} for i in SCHED.items()]


def schedule_command(cmd, rest, source):
    """/schedules, /remind WHEN TEXT, /unschedule ID. Handled by the bot itself, so they work while Pepa is busy."""
    try:
        if cmd == "/unschedule":
            item = SCHED.remove(rest.strip())
            return f"Cancelled: {item['name']}" if item else "No scheduled item with that id. /schedules lists them."
        if cmd == "/remind":
            m = re.match(r"(\+\S+|tomorrow\s+\d{1,2}:\d{2}|\d{4}-\d\d-\d\d \d{1,2}:\d\d|\d{1,2}:\d\d)\s+(.+)", rest, re.I | re.S)
            if not m:
                return "Use /remind WHEN TEXT. WHEN can be +30m, 17:00, tomorrow 08:00 or 2026-12-05 08:00."
            item = SCHED.add("remind", m[2], pepa_schedule.parse_when(m[1]), channel=source)
            return f"Reminder set for {due_words(datetime.fromisoformat(item['at']))} (id {item['id']})."
        active = [i for i in schedule_view() if i["status"] in ("pending", "sending")]
        if not active:
            return "Nothing scheduled."
        return "Scheduled:\n" + "\n".join(
            f"{i['id']}: {due_words(datetime.fromisoformat(i['at']))} {'reminder' if i['kind'] == 'remind' else 'task'}: "
            f"{i['name']}" + (f" ({i['repeats']})" if i["repeats"] else "") for i in active)
    except ValueError as e:
        return str(e)


# ---------------- web server ----------------
PAGE_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: blob:; media-src 'self' data: blob:; connect-src 'self'; font-src 'self' data:; "
            "frame-src http://localhost:6085 http://127.0.0.1:6085; object-src 'none'; base-uri 'none'; "
            "form-action 'self'; frame-ancestors 'none'")
MAX_UPLOAD = int(os.environ.get("PEPA_MAX_UPLOAD", str(4 * 1024 ** 3)))  # bytes per upload (default 4 GB)


class Web(BaseHTTPRequestHandler):
    server_version = "AgentPepa/2"
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json", extra=None):
        if isinstance(body, (dict, list)) or body is None:
            body = json.dumps(body, ensure_ascii=False).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, p, inline=True, sandbox=True):
        """Stream a file in chunks, with Range support (videos can seek)."""
        size = p.stat().st_size
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        if ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range")
        m = re.match(r"bytes=(\d*)-(\d*)", rng or "")
        if m and size:
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            elif m.group(2):
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1 if size else 0))
        self.send_header("Cache-Control", "no-store")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        disp = "inline" if inline else "attachment"
        self.send_header("Content-Disposition", f"{disp}; filename*=UTF-8''{urllib.parse.quote(p.name)}")
        self.send_header("X-Content-Type-Options", "nosniff")
        if sandbox:
            self.send_header("Content-Security-Policy", "sandbox")
        else:  # Pepa's own page: only her own server; the live desktop (noVNC) may be framed; nobody may frame her
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy", PAGE_CSP)
        self.end_headers()
        if not size:
            return
        with open(p, "rb") as f:
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(262144, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return
                left -= len(chunk)

    def _desk_audio(self):
        """The desktop's sound, live: raw 48 kHz stereo s16le until the page lets go."""
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return self._send(403, {"error": "forbidden"})
        if not desktop_live():
            return self._send(409, {"error": "The desktop is off."})
        if not desk_audio_open():
            return self._send(503, {"error": "The desktop's sound isn't ready."})
        proc = None
        try:
            proc = subprocess.Popen(["parec", "-d", "pepa_desk.monitor", "--raw", "--format=s16le", "--rate=48000",
                                     "--channels=2", "--latency-msec=40"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Audio", "s16le; rate=48000; channels=2")
            self.end_headers()
            self.close_connection = True
            fd = proc.stdout.fileno()
            while True:
                chunk = os.read(fd, 7680)  # 40 ms
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            if proc:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
            desk_audio_close()

    def _local_only(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("localhost", "127.0.0.1"):  # blocks DNS-rebinding tricks
            zena_refused("wrong host", host)
            self._send(403, {"error": "forbidden"})
            return False
        return True

    def _same_origin(self, strict=False):
        """POSTs must come from Pepa's own page. strict: also require the X-Pepa header."""
        origin = self.headers.get("Origin")
        ok_origins = {f"http://localhost:{WEB_PORT}", f"http://127.0.0.1:{WEB_PORT}"}
        if origin and origin not in ok_origins:
            zena_refused("wrong origin", origin or "")
            self._send(403, {"error": "bad origin"})
            return False
        if strict and self.headers.get("X-Pepa") != "1":
            self._send(403, {"error": "missing header"})
            return False
        return True

    def do_GET(self):
        if not self._local_only():
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        g = lambda k, d="": (q.get(k) or [d])[0]
        try:
            if u.path == "/" or u.path.startswith("/ui/"):
                name = "index.html" if u.path == "/" else urllib.parse.unquote(u.path[4:])
                f = (UI_DIR / name).resolve()
                if f.is_file() and str(f).startswith(str(UI_DIR.resolve()) + "/"):
                    return self._send_file(f, sandbox=False)
                return self._send(404, {"error": "not found"})
            if u.path == "/api/messages":
                after = int(g("after", "0") or 0)
                return self._send(200, {"messages": read_chat(after), "status": status()})
            if u.path == "/api/status":
                return self._send(200, status())
            if u.path == "/api/queue":
                return self._send(200, queue_view())
            if u.path == "/api/live":
                return self._send(200, live_view())
            if u.path == "/api/helpers":
                return self._send(200, {"earlier": helpers_today()})
            if u.path == "/api/helper":
                h = find_helper(g("id"))
                return self._send(200 if h else 404, h or {"error": "not found"})
            if u.path == "/api/usage":
                return self._send(200, usage_view(min(31, max(1, int(g("days", "7") or 7)))))
            if u.path == "/api/zena":
                return self._send(200, zena_view())
            if u.path == "/api/limits":
                return self._send(200, {"limits": limits_view()})
            if u.path == "/api/settings":
                return self._send(200, {"settings": settings(), "fallback": fallback_status(),
                                        "gpt_models": gpt_models(), "gemini_models": GEMINI_MODELS,
                                        "version": subprocess.run([CLAUDE, "--version"], capture_output=True,
                                                                  text=True, timeout=10).stdout.strip(),
                                        "started": STARTED, "log": LOG_FILE.read_text()[-2500:] if LOG_FILE.exists() else ""})
            if u.path == "/api/desktop":
                return self._send(200, desktop("status"))
            if u.path == "/api/desktop/audio":
                return self._desk_audio()
            if u.path == "/api/system":
                return self._send(200, pepa_system.report(JOBS_DIR))
            if u.path == "/api/system/folder":
                try:
                    return self._send(200, pepa_system.folder(g("path", "~")))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if u.path == "/api/schedules":
                return self._send(200, {"items": schedule_view()})
            if u.path == "/api/jobs":
                return self._send(200, {"jobs": bg_list(), "untracked": untracked_procs()})
            if u.path == "/api/job":
                jid = g("id")
                if not JOB_ID_RE.match(jid) or not (JOBS_DIR / jid / "job.json").exists():
                    return self._send(404, {"error": "no such job"})
                st_ = bg_status(JOBS_DIR / jid)
                st_["log"] = bg_tail(JOBS_DIR / jid / "log", 300)
                return self._send(200, st_)
            if u.path == "/api/wa/status":
                st = wa_call("/status", timeout=5)
                st["enabled"] = settings().get("whatsapp", True)
                return self._send(200, st)
            if u.path == "/api/toolkit":
                return self._send(200, toolkit_view())
            if u.path == "/api/skill":
                return self._send(200, skill_read(g("name"), g("where", "own")))
            if u.path == "/api/files":
                return self._send(200, list_dir(g("root", "storage"), g("path"), g("hidden") == "1"))
            if u.path == "/api/files/get":
                p, _ = storage_path(g("root", "storage"), g("path"))
                if not p.is_file():
                    return self._send(404, {"error": "not found"})
                return self._send_file(p, inline=g("inline") == "1")
            if u.path == "/api/file":
                p = allowed_file(g("path"))
                if not p:
                    return self._send(404, {"error": "not found"})
                return self._send_file(p, inline=g("inline") == "1")
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            log("GET error:", traceback.format_exc()[-600:])
            return self._send(500, {"error": str(e)[:200]})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._local_only():
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        g = lambda k, d="": (q.get(k) or [d])[0]
        if u.path == "/api/wa/incoming":  # from the WhatsApp bridge, authenticated by its token
            n = int(self.headers.get("Content-Length") or 0)
            if self.headers.get("Origin") or not wa_token() or self.headers.get("X-Pepa-WA") != wa_token():
                return self._send(403, {"error": "forbidden"})
            data = json.loads(self.rfile.read(n) or b"{}")
            if not settings().get("whatsapp", True):
                return self._send(200, {"ok": False, "disabled": True})
            threading.Thread(target=handle_whatsapp, args=(data,), daemon=True).start()
            return self._send(200, {"ok": True})
        strict = u.path.startswith(("/api/files", "/api/settings", "/api/desktop", "/api/skills", "/api/programs", "/api/mcp", "/api/tools", "/api/jobs", "/api/schedules", "/api/queue", "/api/power", "/api/voice", "/api/tts", "/api/system"))
        if not self._same_origin(strict):
            return
        n = int(self.headers.get("Content-Length") or 0)
        try:
            if u.path in ("/api/upload", "/api/files/upload"):
                if n > MAX_UPLOAD:
                    return self._send(413, {"error": f"file too big (limit {MAX_UPLOAD // 1024 ** 2} MB)"})
                if n > shutil.disk_usage(str(ROOT)).free - 2 * 1024 ** 3:
                    return self._send(507, {"error": "not enough disk space"})
                if u.path == "/api/upload":
                    name = Path(g("name", "upload.bin")).name or "upload.bin"
                    day = INBOUND / datetime.now().strftime("%Y-%m-%d")
                    day.mkdir(parents=True, exist_ok=True)
                    dest = day / f"{datetime.now():%H%M%S}-{name}"
                else:
                    folder, writable = storage_path(g("root", "storage"), g("path"))
                    if not writable or not folder.is_dir():
                        return self._send(403, {"error": "read-only"})
                    dest = folder / safe_name(g("name"))
                    if dest.exists():
                        dest = dest.with_name(f"{dest.stem}-{datetime.now():%H%M%S}{dest.suffix}")
                with open(dest, "wb") as f:
                    left = n
                    while left > 0:
                        chunk = self.rfile.read(min(262144, left))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                return self._send(200, {"path": str(dest)})
            if u.path == "/api/voice/warm":  # the mic was opened: get speech-to-text ready while he talks
                if n:
                    self.rfile.read(n)
                return self._send(200, {"ok": True, "via": stt_warm()})
            if u.path == "/api/voice":  # one clip from the page's mic (raw audio): text back and, with send=1, a message to Pepa
                if not n or n > MAX_VOICE:
                    return self._send(413 if n else 400, {"error": "that recording is too long" if n else "empty"})
                ext = g("ext", "webm").lower()
                ext = ext if re.fullmatch(r"[a-z0-9]{2,5}", ext) else "webm"
                day = INBOUND / datetime.now().strftime("%Y-%m-%d")
                day.mkdir(parents=True, exist_ok=True)
                clip = day / f"{datetime.now():%H%M%S}-mic-{secrets.token_hex(2)}.{ext}"
                with open(clip, "wb") as f:
                    left = n
                    while left > 0:
                        chunk = self.rfile.read(min(262144, left))
                        if not chunk:
                            break
                        f.write(chunk)
                        left -= len(chunk)
                return self._send(200, voice_take(clip, send=g("send", "1") != "0"))
            raw = self.rfile.read(n) if n else b""
            data = json.loads(raw or b"{}")
            if u.path == "/api/power":  # the power key: {"on": false} shuts her down, {"on": true} is START
                return self._send(200, power_on("web") if data.get("on") else power_off("web"))
            if u.path == "/api/tts":  # read one of her answers aloud: a WAV back, or why not (the page may have its own voice)
                wav, words = tts_wav(str(data.get("text") or "")[:8000])
                if not wav:
                    return self._send(200, {"ok": False, "reason": words, "text": tts_clean(str(data.get("text") or "")[:8000])})
                return self._send_file(wav)
            if is_off() and u.path in ("/api/desktop/start", "/api/desktop/screen", "/api/mcp/test"):
                return self._send(409, {"error": "Pepa is shut down. Press START first.", "off": True})
            if u.path == "/api/send":
                text = (data.get("text") or "").strip()
                files = [f for f in data.get("files", []) if allowed_file(f)]
                if not text and not files:
                    return self._send(400, {"error": "empty"})
                if is_off():  # typed while she's shut down: logged, one fixed line back, nothing runs
                    post("kumar", text, (), "web")
                    off_reply("web")
                    return self._send(200, {"ok": True, "off": True})
                reply, note = reply_context(data.get("reply_to"), data.get("quote"))
                if text and not files and not reply and command(text, "web"):
                    return self._send(200, {"ok": True})
                post("kumar", text, files, "web", reply=reply)
                body = " ".join([text] + [f"[file saved at {f}]" for f in files] + ([note] if note else [])).strip()
                threading.Thread(target=submit, args=(body, "web", files), daemon=True).start()
                return self._send(200, {"ok": True})
            if u.path == "/api/zena/dismiss":
                iid = str(data.get("id") or "")
                zena["dismissed"][iid] = now_iso()
                zena_tick()
                return self._send(200, zena_view())
            if u.path == "/api/compact":
                command(("/compact " + (data.get("instructions") or "")).strip(), "web")
                return self._send(200, {"ok": True})
            if u.path == "/api/queue/push":  # ⇉ on a waiting task: start it now in a helper run
                n = int(data.get("n") or 0) if str(data.get("n") or "").isdigit() else 0
                code, msg = queue_push(n, data.get("text") if isinstance(data.get("text"), str) else None)
                return self._send(code, {"ok": code == 200, "error": None if code == 200 else msg, **queue_view()})
            if u.path == "/api/queue/push/stop":
                return self._send(200, {"stopped": stop_pushed(str(data.get("id") or "") or "-")})
            if u.path == "/api/system/rescan":
                pepa_system.forget_folders()
                return self._send(200, {"storage": pepa_system.storage(rescan=True)})
            if u.path == "/api/system/end":
                return self._send(200, system_end(data.get("targets"), bool(data.get("force"))))
            if u.path in ("/api/queue/remove", "/api/queue/clear"):
                nums, text = None, None
                by = "kumar" if data.get("by") == "kumar" else None  # the page says so; bin/pepa-queue (Pepa) doesn't
                if u.path.endswith("/remove"):
                    nums = {int(x) for x in data.get("n", []) if str(x).isdigit()}
                    if not nums:
                        return self._send(400, {"error": "give the item numbers to remove"})
                    text = data.get("text") if isinstance(data.get("text"), str) and data.get("text") else None
                gone = queue_remove(nums, text, by)
                if gone is None:
                    return self._send(409, {"error": "The queue just moved, so nothing was removed. Look again and retry.",
                                            **queue_view()})
                return self._send(200, {"removed": len(gone), "told": bool(gone) and by == "kumar", **queue_view()})
            if u.path == "/api/stop":
                command("/stop", "web")
                return self._send(200, {"ok": True})
            if u.path == "/api/new":
                command("/new", "web")
                return self._send(200, {"ok": True})
            if u.path == "/api/settings":
                s = save_settings(data)
                _fb_cache["t"] = 0
                return self._send(200, {"settings": s})
            if u.path == "/api/schedules/delete":
                item = SCHED.remove(str(data.get("id") or ""))
                return self._send(200 if item else 404, {"ok": True} if item else {"error": "no such item"})
            if u.path == "/api/jobs/stop":
                jid = str(data.get("id") or "")
                if not JOB_ID_RE.match(jid) or not (JOBS_DIR / jid).is_dir():
                    return self._send(404, {"error": "no such job"})
                r = subprocess.run([str(PEPA_JOB), "stop", jid], capture_output=True, text=True, timeout=90,
                                   env={**os.environ, "PEPA_STATE": str(STATE_DIR)})
                _bg_cache["t"] = 0
                return self._send(200 if r.returncode == 0 else 500, {"ok": r.returncode == 0, "out": (r.stdout + r.stderr)[-300:]})
            if u.path == "/api/jobs/delete":
                ids = [j["id"] for j in bg_list(days=30) if j["status"] != "running"] if data.get("finished") else data.get("ids") or [data.get("id")]
                n = jobs_delete(ids)
                return self._send(200 if n or data.get("finished") else 409, {"ok": True, "deleted": n} if n or data.get("finished")
                                  else {"error": "That job is still running. Stop it first."})
            if u.path == "/api/helpers/stop":
                hid = str(data.get("id") or "")
                if not helper_active(hid):
                    return self._send(409, {"error": "That helper isn't working any more."})
                h = next((x for x in job_helpers() if x["id"] == hid), None)
                if not h:
                    return self._send(409, {"error": "That helper isn't part of the job running now."})
                stop_helper(h, "stopped on the Squad page", "web")  # only this helper: the job and queue are untouched
                return self._send(200, {"ok": True})
            if u.path == "/api/helpers/delete":
                ids = finished_helper_ids() if data.get("finished") else data.get("ids") or [data.get("id")]
                n = helpers_delete(ids)
                return self._send(200 if n or data.get("finished") else 409, {"ok": True, "deleted": n} if n or data.get("finished")
                                  else {"error": "That helper is still working. Stop it first."})
            if u.path == "/api/jobs/kill":  # an untracked leftover process group
                pid = int(data.get("pid") or 0)
                if not any(p["pid"] == pid for p in untracked_procs()):
                    return self._send(404, {"error": "not an untracked process"})
                try:
                    os.killpg(os.getpgid(pid), signal.SIGTERM)
                except Exception:
                    os.kill(pid, signal.SIGTERM)
                log(f"untracked process {pid} stopped from the page")
                return self._send(200, {"ok": True})
            if u.path.startswith(("/api/skills/", "/api/programs/", "/api/mcp/", "/api/tools/")):
                return self._send(200, toolkit_post(u.path, data))
            if u.path == "/api/desktop/start":
                return self._send(200, desktop("start"))
            if u.path == "/api/desktop/stop":  # the STOP key: off until START (her browser keeps a bare screen)
                return self._send(200, desktop("off"))
            if u.path == "/api/desktop/screen":  # her Google browser starting: the screen, the desktop only if not off
                return self._send(200, desktop("screen"))
            if u.path == "/api/files/mkdir":
                folder, writable = storage_path(data.get("root", "storage"), data.get("path"))
                if not writable:
                    return self._send(403, {"error": "read-only"})
                (folder / safe_name(data.get("name"))).mkdir()
                return self._send(200, {"ok": True})
            if u.path == "/api/files/rename":
                p, writable = storage_path(data.get("root", "storage"), data.get("path"))
                if not writable or p == ROOTS[data.get("root", "storage")][0].resolve():
                    return self._send(403, {"error": "read-only"})
                dest = p.with_name(safe_name(data.get("name")))
                if dest.exists():
                    return self._send(409, {"error": "a file with that name exists"})
                p.rename(dest)
                return self._send(200, {"ok": True})
            if u.path == "/api/files/trash":
                p, writable = storage_path(data.get("root", "storage"), data.get("path"))
                if not writable or p == ROOTS[data.get("root", "storage")][0].resolve():
                    return self._send(403, {"error": "read-only"})
                r = subprocess.run(["gio", "trash", str(p)], capture_output=True, text=True, timeout=30)
                if r.returncode != 0:
                    return self._send(500, {"error": r.stderr.strip()[:200]})
                return self._send(200, {"ok": True})
            if u.path == "/api/files/send":  # ask Pepa to look at a stored file
                p, _ = storage_path(data.get("root", "storage"), data.get("path"))
                return self._send(200, {"path": str(p)})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            log("POST error:", traceback.format_exc()[-600:])
            return self._send(500, {"error": str(e)[:200]})
        return self._send(404, {"error": "not found"})


STARTED = now_iso()


def web_loop():
    srv = ThreadingHTTPServer((WEB_HOST, WEB_PORT), Web)
    srv.daemon_threads = True
    log(f"web page on http://localhost:{WEB_PORT}")
    srv.serve_forever()


def main():
    load_state()
    log(f"Agent Pepa starting (model {settings()['main_model']}, session {state.get('session_id')}, "
        f"telegram {'on' if TELEGRAM_ON else 'off'}, state {STATE_DIR})")
    try:
        migrate_usage_to_deltas()
    except Exception:
        log("usage history fix failed:", traceback.format_exc()[-400:])
    if is_off():  # she was shut down: nothing is picked back up, now or at START
        log("Pepa is shut down (power key): waiting for START")
        state.pop("running_job", None), state.pop("queue", None), state.pop("inbox", None), state.pop("limit_resume", None)
        save_state()
    else:
        resume_after_restart()  # before Telegram's backlog, so the cut-off job goes first
    threading.Thread(target=inbox_loop, daemon=True).start()
    threading.Thread(target=stt_idle_loop, daemon=True).start()
    for it in state.pop("inbox", None) or []:  # messages he sent just before a restart, not yet acted on
        if isinstance(it, list) and len(it) == 2 and it[0]:
            submit(it[0], it[1] if it[1] in HEADERS else "telegram")
    threading.Thread(target=bg_watch, daemon=True).start()
    threading.Thread(target=schedule_loop, daemon=True).start()
    threading.Thread(target=zena_loop, daemon=True).start()
    threading.Thread(target=web_loop, daemon=True).start()
    telegram_loop()


if __name__ == "__main__":
    main()
