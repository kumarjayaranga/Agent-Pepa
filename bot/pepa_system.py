"""System report for the Control Room's SYSTEM page (2026-12-09).

Kumar: "we also need to add system report like task manager but also need to show the storage ... RAM, GPU, CPU, NPU,
Network Storage and more". Everything here is read inside WSL, where Pepa runs (no psutil): the RAM and disk are what
WSL is given, not the whole Windows PC. Sampling happens only while someone asks (the page polls while it is open);
the folder sizes come from a background `du` that runs at most every 15 minutes unless RESCAN is pressed.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

HOME = Path.home()
CLK = os.sysconf("SC_CLK_TCK")
PAGE = os.sysconf("SC_PAGE_SIZE")
NCPU = os.cpu_count() or 1
SMI = shutil.which("nvidia-smi") or "/usr/lib/wsl/lib/nvidia-smi"

_lock = threading.Lock()
_prev = {"t": 0.0, "cpu": None, "procs": {}, "net": None, "dio": None, "out": None}
_gpu = {"t": 0.0, "d": None}
_net = {"t": 0.0, "addrs": {}, "inet": None, "inet_t": 0.0, "inet_busy": False}
_disk = {"t": 0.0, "running": False, "items": [], "took": None, "home": None}
_static = {}
_jobnames = {}

# Pepa's own ports (name, port): shown as up/down on the page
SERVICES = [("Control Room page", 8790), ("WhatsApp bridge", 8792), ("Local brain (Qwen)", 8793),
            ("Desktop viewer (noVNC)", 6085), ("Desktop screen (VNC)", 5905), ("Google browser (CDP)", 9223)]

# what a process is, in Kumar's words (first match wins; the cgroup unit is checked first)
LABELS = [
    (r"bot/pepa\.py", "Pepa's bot"),
    (r"(^|/)claude(\s|$)|/\.local/bin/claude|@anthropic-ai/claude-code", "Pepa's brain (Claude)"),
    (r"llama-server", "Local brain (Qwen)"),
    (r"secrets/google-chrome", "Google browser + WhatsApp"),
    (r"whatsapp/bridge\.js|(^|[\s/])bridge\.js", "WhatsApp bridge"),
    (r"Xvnc|Xtigervnc|vncserver", "Live desktop (screen)"),
    (r"websockify", "Desktop viewer"),
    (r"stt-worker|whisper|sinhala-local-stt|faster_whisper", "Speech to text"),
    (r"piper", "Pepa's voice (Piper)"),
    (r"(^|/)codex(\s|$)|@openai/codex", "Backup brain (GPT)"),
    (r"(^|/)gemini(\s|$)|gemini-cli", "Backup brain (Gemini)"),
    (r"xfce|xfwm|xfdesktop|xfsettingsd|Thunar", "Desktop (XFCE)"),
    (r"pulseaudio|parec|pacat|paplay", "Sound"),
    (r"ffmpeg", "ffmpeg (video / audio)"),
    (r"blender", "Blender"),
    (r"restic|pepa-backup", "Backup"),
    (r"chrome|chromium", "Chrome"),
    (r"(^|/)node(\s|$)|npm|npx", "Node.js"),
    (r"python", "Python"),
    (r"systemd|dbus|init|agetty|cron|rsyslog", "System"),
]


def _read(p, default=""):
    try:
        return Path(p).read_text()
    except (OSError, UnicodeDecodeError):
        return default


def static():
    if not _static:
        cpuinfo = _read("/proc/cpuinfo")
        m = re.search(r"model name\s*:\s*(.+)", cpuinfo)
        osr = dict(re.findall(r'^(\w+)="?([^"\n]*)"?', _read("/etc/os-release"), re.M))
        _static.update(cpu_model=m.group(1).strip() if m else "?", cores=NCPU, kernel=os.uname().release,
                       wsl="microsoft" in os.uname().release.lower(), os=osr.get("PRETTY_NAME", "Linux"),
                       host=socket.gethostname())
    return _static


def _cpu_times():
    out = []
    for line in _read("/proc/stat").splitlines():
        if line.startswith("cpu"):
            f = line.split()
            v = [int(x) for x in f[1:9]]
            out.append((sum(v), v[3] + v[4]))
    return out


def _mhz():
    v = [float(x) for x in re.findall(r"cpu MHz\s*:\s*([\d.]+)", _read("/proc/cpuinfo"))]
    return round(sum(v) / len(v)) if v else None


def mem():
    m = {}
    for line in _read("/proc/meminfo").splitlines():
        k, _, v = line.partition(":")
        if v.strip():
            m[k] = int(v.split()[0]) * 1024
    total, avail = m.get("MemTotal", 0), m.get("MemAvailable", 0)
    return {"total": total, "available": avail, "used": total - avail,
            "cached": m.get("Cached", 0) + m.get("SReclaimable", 0), "buffers": m.get("Buffers", 0),
            "shared": m.get("Shmem", 0), "swap_total": m.get("SwapTotal", 0),
            "swap_used": m.get("SwapTotal", 0) - m.get("SwapFree", 0)}


def _num(s):
    s = (s or "").strip()
    try:
        return float(s)
    except ValueError:
        return None  # "[N/A]", "N/A", "[Not Supported]"


def gpu():
    if time.time() - _gpu["t"] < 1.5 and _gpu["d"] is not None:
        return _gpu["d"]
    d = {"gpus": [], "procs": []}
    try:
        q = ("name,driver_version,utilization.gpu,utilization.memory,memory.used,memory.total,temperature.gpu,"
             "power.draw,power.limit,clocks.gr,clocks.max.gr,clocks.mem,pstate,encoder.stats.sessionCount,pcie.link.gen.current")
        r = subprocess.run([SMI, f"--query-gpu={q}", "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=6)
        for row in r.stdout.strip().splitlines():
            f = [x.strip() for x in row.split(",")]
            if len(f) < 15:
                continue
            mu, mt = _num(f[4]), _num(f[5])
            d["gpus"].append({"name": f[0], "driver": f[1], "util": _num(f[2]), "mem_util": _num(f[3]),
                              "mem_used": mu * 2 ** 20 if mu is not None else None,
                              "mem_total": mt * 2 ** 20 if mt is not None else None,
                              "temp": _num(f[6]), "power": _num(f[7]), "power_limit": _num(f[8]),
                              "clock": _num(f[9]), "clock_max": _num(f[10]), "mem_clock": _num(f[11]),
                              "pstate": f[12], "encoders": _num(f[13]), "pcie_gen": _num(f[14])})
        r = subprocess.run([SMI, "--query-compute-apps=pid,process_name,used_memory", "--format=csv,noheader,nounits"],
                           capture_output=True, text=True, timeout=6)
        for row in r.stdout.strip().splitlines():
            f = [x.strip() for x in row.split(",")]
            if len(f) >= 3 and f[0].isdigit():
                m = _num(f[2])
                d["procs"].append({"pid": int(f[0]), "name": os.path.basename(f[1].rstrip("/")) or f[1],
                                   "mem": m * 2 ** 20 if m is not None else None})
        if not d["gpus"]:
            d["error"] = (r.stderr or "nvidia-smi gave nothing").strip()[:200]
    except Exception as e:
        d["error"] = str(e)[:200]
    _gpu.update(t=time.time(), d=d)
    return d


def npu():
    devs = sorted(str(p) for p in Path("/dev").glob("accel*")) if Path("/dev").exists() else []
    cpu = static()["cpu_model"]
    if devs:
        note = "An NPU device is visible inside WSL."
    elif re.search(r"Ryzen AI", cpu, re.I):
        note = ("Your AMD Ryzen AI processor has a built-in NPU (AMD XDNA). Windows keeps it to itself: WSL, where Pepa "
                "runs, can't see or use it, so there are no live numbers for it here. Windows Task Manager shows it.")
    elif re.search(r"Core Ultra", cpu, re.I):
        note = ("Your Intel Core Ultra processor has a built-in NPU (Intel AI Boost). WSL, where Pepa runs, can't see "
                "or use it, so there are no live numbers for it here. Windows Task Manager shows it.")
    else:
        note = "No NPU is visible inside WSL."
    return {"found": bool(devs), "devices": devs, "chip": cpu, "note": note}


def _net_counters():
    out = {}
    for line in _read("/proc/net/dev").splitlines()[2:]:
        name, _, rest = line.partition(":")
        f = rest.split()
        if len(f) >= 9:
            out[name.strip()] = (int(f[0]), int(f[8]), int(f[1]), int(f[9]))
    return out


def _listening():
    ports, est = set(), 0
    for fn in ("/proc/net/tcp", "/proc/net/tcp6"):
        for line in _read(fn).splitlines()[1:]:
            f = line.split()
            if len(f) < 4:
                continue
            if f[3] == "0A":
                ports.add(int(f[1].rsplit(":", 1)[1], 16))
            elif f[3] == "01":
                est += 1
    return ports, est


def _addrs():
    if time.time() - _net["t"] < 15:
        return _net["addrs"]
    a = {}
    try:
        r = subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=3)
        for it in json.loads(r.stdout or "[]"):
            a[it.get("ifname")] = [f"{x.get('local')}/{x.get('prefixlen')}" for x in it.get("addr_info", [])
                                   if x.get("family") == "inet"]
    except Exception:
        pass
    _net.update(t=time.time(), addrs=a)
    return a


def _inet_check():
    """How fast the Claude API answers a TCP connect (no data is sent). Runs at most every 30 s, in the background."""
    if _net["inet_busy"] or time.time() - _net["inet_t"] < 30:
        return
    _net["inet_busy"] = True

    def go():
        res = {"host": "api.anthropic.com", "ok": False, "ms": None, "t": time.time()}
        try:
            ip = socket.getaddrinfo("api.anthropic.com", 443, type=socket.SOCK_STREAM)[0][4]  # the name lookup is not timed
            t0 = time.time()
            with socket.create_connection(ip[:2], timeout=5):
                res.update(ok=True, ms=round((time.time() - t0) * 1000))
        except Exception as e:
            res["error"] = str(e)[:120]
        _net.update(inet=res, inet_t=time.time(), inet_busy=False)
    threading.Thread(target=go, daemon=True).start()


def _diskstats():
    tot_r = tot_w = 0
    for line in _read("/proc/diskstats").splitlines():
        f = line.split()
        if len(f) > 9 and re.fullmatch(r"sd[a-z]+|nvme\d+n\d+|vd[a-z]+", f[2]):
            tot_r += int(f[5]) * 512
            tot_w += int(f[9]) * 512
    return tot_r, tot_w


def disks():
    out, seen = [], set()
    for line in _read("/proc/mounts").splitlines():
        f = line.split()
        if len(f) < 3:
            continue
        dev, mnt, fs = f[0], f[1].replace("\\040", " "), f[2]
        if fs not in ("ext4", "xfs", "btrfs", "9p", "drvfs", "vfat", "ntfs", "ntfs3", "fuseblk"):
            continue
        if mnt.startswith(("/usr/lib/wsl", "/usr/src", "/run", "/proc", "/sys", "/dev", "/snap", "/mnt/wslg")):
            continue
        try:
            st = os.statvfs(mnt)
        except OSError:
            continue
        key = (dev, st.f_blocks)
        if key in seen or not st.f_blocks:
            continue
        seen.add(key)
        out.append({"mount": mnt, "dev": dev, "fs": fs, "total": st.f_blocks * st.f_frsize,
                    "used": (st.f_blocks - st.f_bfree) * st.f_frsize, "free": st.f_bavail * st.f_frsize,
                    "inodes_used": (st.f_files - st.f_ffree), "inodes": st.f_files,
                    "what": "virtual disk on Windows C:" if mnt == "/" and static()["wsl"] else ""})
    return out


# ---- folder sizes (background du) ----
PEPA_PARTS = [("pepa/storage", "Shared drive (Files page)"), ("pepa/workspace", "Pepa's workspace (projects, media)"),
              ("pepa/state", "Pepa's state (logs, chat, background jobs)"), ("pepa/secrets", "Pepa's logins (browser profile)")]
NAMES = {"models": "AI models", "llama.cpp": "llama.cpp (local brain engine)", ".cache": "Caches", ".npm": "npm cache",
         ".npm-global": "Node programs", ".local": "Programs + Python", ".claude": "Claude Code data", ".codex": "Codex (GPT) data",
         ".ollama": "Ollama models", "Downloads": "Downloads", "installers": "Installers", "studio": "Pepa Studio",
         "Agent-Pepa": "GitHub copy of Pepa", "agent-pepa-site": "Pepa website", ".config": "Settings", ".triton": "Triton cache",
         ".nv": "NVIDIA cache", ".raea": "raea", ".rea-video": "rea video", ".hyperframes": "hyperframes"}


def _du(paths, timeout):
    """{path: bytes} for each path (disk use, one file system)."""
    if not paths:
        return {}
    cmd = ["nice", "-n", "19"] + (["ionice", "-c3"] if shutil.which("ionice") else []) + ["du", "-sx", "-B1", "--"] + paths
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {}
    out = {}
    for line in r.stdout.splitlines():
        n, _, p = line.partition("\t")
        if n.isdigit():
            out[p] = int(n)
    return out


def _scan():
    """One `du` for every folder: separate runs would count hard-linked files (uv / model caches) more than once."""
    t0 = time.time()
    try:
        kids = sorted(str(p) for p in HOME.iterdir() if not p.is_symlink() and p.name != "pepa")
        parts = [str(HOME / p) for p, _ in PEPA_PARTS if (HOME / p).is_dir()]
        pepa_rest = sorted(str(p) for p in (HOME / "pepa").iterdir() if p.is_dir() and not p.is_symlink() and str(p) not in parts)
        pepa_files = sum(p.stat().st_size for p in (HOME / "pepa").iterdir() if p.is_file() and not p.is_symlink())
        sizes = _du(parts + pepa_rest + kids + ["/tmp"], 900)
        label = dict((str(HOME / p), n) for p, n in PEPA_PARTS)
        items = []
        for p, n in sizes.items():
            name = os.path.basename(p)
            if p == "/tmp":
                items.append({"path": "/tmp", "name": "Temporary files", "size": n, "group": "system"})
            elif p in label:
                items.append({"path": p.replace(str(HOME), "~", 1), "name": label[p], "size": n, "group": "pepa"})
            elif p in pepa_rest:
                items.append({"path": p.replace(str(HOME), "~", 1), "name": "Pepa: " + name, "size": n, "group": "pepa"})
            else:
                items.append({"path": p.replace(str(HOME), "~", 1), "name": NAMES.get(name, name), "size": n, "group": "home"})
        items.sort(key=lambda x: -x["size"])
        _disk.update(items=items, home=sum(n for p, n in sizes.items() if p != "/tmp") + pepa_files,
                     took=round(time.time() - t0, 1), t=time.time())
    finally:
        _disk["running"] = False


def storage(rescan=False):
    if (rescan or time.time() - _disk["t"] > 900) and not _disk["running"]:
        _disk["running"] = True
        threading.Thread(target=_scan, daemon=True).start()
    return {"items": _disk["items"], "scanned": _disk["t"] or None, "running": _disk["running"], "took": _disk["took"],
            "home": _disk["home"]}


# ---- processes ----
def _unit(pid):
    cg = _read(f"/proc/{pid}/cgroup").strip().splitlines()
    path = cg[-1].split("::", 1)[-1] if cg else ""
    parts = [x for x in path.split("/") if x]
    for x in reversed(parts):
        if x.endswith((".service", ".scope")):
            return x
    return parts[-1] if parts else ""


def _jobname(unit, jobs_dir):
    m = re.match(r"pepa-job-(.+)\.scope$", unit)
    if not m:
        return None
    jid = m.group(1)
    if jid not in _jobnames:
        try:
            j = json.loads((jobs_dir / jid / "job.json").read_text())
            _jobnames[jid] = j.get("name") or jid
        except Exception:
            _jobnames[jid] = jid
    return _jobnames[jid]


# the systemd unit says it best for Pepa's own services
UNITS = [(r"^pepa-browser\.service$", "Google browser + WhatsApp"), (r"^pepa-wa\.service$", "WhatsApp bridge"),
         (r"^pepa-llm\.service$", "Local brain (Qwen)"), (r"^pepa-novnc\.service$", "Desktop viewer"),
         (r"^pepa-desktop-.*\.scope$", "Live desktop (XFCE)"), (r"^pepa-backup", "Backup"), (r"^pepa-gui", "Pepa's desktop app")]
CLAUDE_RX = r"(^|/)claude(\s|$)|/\.local/bin/claude|@anthropic-ai/claude-code|\.claude/remote/|claude/versions/|\.claude/shell-snapshots"


def _label(cmd, comm, unit, jobs_dir):
    jn = _jobname(unit, jobs_dir)
    if jn:
        return "Background job: " + jn
    for rx, name in UNITS:
        if re.search(rx, unit):
            return name
    s = f"{comm} {cmd}"
    if re.search(CLAUDE_RX, s):  # Pepa's own runs live in pepa.service; the rest are Kumar's Claude Code sessions
        return "Pepa's brain (Claude)" if unit == "pepa.service" else "Claude Code (your sessions)"
    for rx, name in LABELS:
        if re.search(rx, s):
            return name
    if comm == "MainThread" and cmd:
        return os.path.basename(cmd.split()[0])
    return comm


def _procs(jobs_dir):
    out = {}
    me = os.getuid()
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            st = _read(f"/proc/{pid}/stat")
            if not st:
                continue
            r = st.rindex(")")
            comm = st[st.index("(") + 1:r]
            f = st[r + 2:].split()
            ticks = int(f[11]) + int(f[12])
            rss = int(f[21]) * PAGE
            io_r = io_w = None
            try:
                if os.stat(f"/proc/{pid}").st_uid == me:
                    io = dict(re.findall(r"(\w+): (\d+)", _read(f"/proc/{pid}/io")))
                    io_r, io_w = int(io.get("read_bytes", 0)), int(io.get("write_bytes", 0))
            except OSError:
                pass
            try:
                uid = os.stat(f"/proc/{pid}").st_uid
            except OSError:
                uid = -1
            out[int(pid)] = {"pid": int(pid), "ppid": int(f[1]), "comm": comm, "state": f[0], "threads": int(f[17]),
                             "start": int(f[19]), "ticks": ticks, "rss": rss, "io_r": io_r, "io_w": io_w, "uid": uid}
        except (ValueError, IndexError, OSError):
            continue
    return out


def report(jobs_dir=None, rescan=False):
    jobs_dir = Path(jobs_dir) if jobs_dir else HOME / "pepa" / "state" / "jobs"
    with _lock:
        now = time.time()
        if _prev["out"] is not None and now - _prev["t"] < 0.8:  # two pages asking at once: same answer
            out = dict(_prev["out"])
            out["storage"] = storage(rescan)
            return out
        if _prev["cpu"] is None:  # first look: take a short baseline so the numbers mean something
            _prev.update(t=time.time(), cpu=_cpu_times(), procs=_procs(jobs_dir), net=_net_counters(), dio=_diskstats())
            time.sleep(0.4)
        cpu, procs, net, dio, t = _cpu_times(), _procs(jobs_dir), _net_counters(), _diskstats(), time.time()
        dt = max(0.05, t - _prev["t"])
        pc, pp, pn, pd = _prev["cpu"], _prev["procs"], _prev["net"], _prev["dio"]

        def pct(a, b):
            dtot, didle = a[0] - b[0], a[1] - b[1]
            return round(max(0.0, min(100.0, 100.0 * (dtot - didle) / dtot)), 1) if dtot > 0 else 0.0
        cores = [pct(cpu[i], pc[i]) for i in range(1, min(len(cpu), len(pc)))]
        total_cpu = pct(cpu[0], pc[0]) if cpu and pc else 0.0

        uptime = float(_read("/proc/uptime", "0").split()[0] or 0)
        boot = t - uptime
        rows = []
        for pid, p in procs.items():
            q = pp.get(pid)
            if q and q["start"] == p["start"]:
                c = (p["ticks"] - q["ticks"]) / CLK / dt * 100 / NCPU
                ior = (p["io_r"] - q["io_r"]) / dt if p["io_r"] is not None and q["io_r"] is not None else None
                iow = (p["io_w"] - q["io_w"]) / dt if p["io_w"] is not None and q["io_w"] is not None else None
            else:
                c, ior, iow = 0.0, None, None
            p2 = {**p, "cpu": round(max(0.0, c), 1), "io_rs": ior, "io_ws": iow,
                  "age": round(uptime - p["start"] / CLK)}
            rows.append(p2)
        # the names and commands only for the processes that will be shown or grouped
        gpu_d = gpu()
        gpu_mem = {g["pid"]: g["mem"] for g in gpu_d.get("procs", [])}
        groups = {}
        for p in rows:
            p["unit"] = _unit(p["pid"])
            cmd = _read(f"/proc/{p['pid']}/cmdline").replace("\0", " ").strip()
            p["cmd"] = cmd[:400]
            p["what"] = _label(cmd, p["comm"], p["unit"], jobs_dir)
            p["gpu_mem"] = gpu_mem.get(p["pid"])
            p["end"], p["why"] = route(p)
            g = groups.setdefault(p["what"], {"what": p["what"], "cpu": 0.0, "rss": 0, "n": 0, "io": 0.0, "gpu_mem": 0, "pids": [],
                                              "ends": set(), "whys": set(), "targets": []})
            g["cpu"] += p["cpu"]
            g["rss"] += p["rss"]
            g["n"] += 1
            g["io"] += (p["io_rs"] or 0) + (p["io_ws"] or 0)
            g["gpu_mem"] += p["gpu_mem"] or 0
            if len(g["pids"]) < 30:
                g["pids"].append(p["pid"])
            g["ends"].add(p["end"].split(":")[0] if p["end"] else "")
            g["whys"].add(p["why"])
            g["targets"].append([p["pid"], p["start"]])
        for g in groups.values():
            g["cpu"] = round(g["cpu"], 1)
            g["end"], g["why"] = group_route(g)
            g["targets"] = g["targets"][:60] if g["end"] else []
            del g["ends"], g["whys"]
        rows.sort(key=lambda x: (-x["cpu"], -x["rss"]))
        for p in rows:
            for k in ("ticks", "io_r", "io_w", "uid"):
                p.pop(k, None)

        ifaces = []
        addrs = _addrs()
        for name, v in net.items():
            if name == "lo":
                continue
            o = pn.get(name) if pn else None
            ifaces.append({"name": name, "addr": addrs.get(name, []), "rx": v[0], "tx": v[1],
                           "rx_rate": (v[0] - o[0]) / dt if o else 0, "tx_rate": (v[1] - o[1]) / dt if o else 0,
                           "rx_pk": v[2], "tx_pk": v[3]})
        lo = net.get("lo")
        ports, est = _listening()
        _inet_check()
        load = _read("/proc/loadavg").split()[:3]
        m = mem()
        out = {
            "t": t, "host": {**static(), "uptime": round(uptime), "boot": boot, "procs": len(rows),
                             "threads": sum(p["threads"] for p in rows)},
            "cpu": {"total": total_cpu, "cores": cores, "load": [float(x) for x in load] if load else [], "mhz": _mhz()},
            "mem": m, "gpu": gpu_d, "npu": npu(),
            "net": {"ifaces": ifaces, "tcp_established": est, "inet": _net["inet"],
                    "local_rate": ((lo[0] - pn["lo"][0]) / dt) if lo and pn and "lo" in pn else 0,
                    "services": [{"name": n, "port": port, "up": port in ports} for n, port in SERVICES]},
            "disks": disks(),
            "disk_io": {"read_rate": (dio[0] - pd[0]) / dt if pd else 0, "write_rate": (dio[1] - pd[1]) / dt if pd else 0},
            "procs": rows[:80],
            "groups": sorted(groups.values(), key=lambda g: (-g["cpu"], -g["rss"]))[:40],
        }
        _prev.update(t=t, cpu=cpu, procs=procs, net=net, dio=dio, out=out)
        out = dict(out)
        out["storage"] = storage(rescan)
        return out


# ---- END TASK (2026-12-09): Kumar "in system i should be able to take actions like end tasks and go in to that folder" ----
# Each process gets a route. Pepa's own parts stop the way they are meant to stop, or they would come straight back
# (systemd restarts them, or the bot re-runs a cut-off job):
#   job:ID      a background job          -> pepa-job stop ID (the bot does it)
#   unit:NAME   the local brain, an app Pepa opened on the desktop -> systemctl --user stop NAME
#   desktop     the live desktop          -> the desktop's own off (XFCE + viewer; her browser stays)
#   term        anything else of Kumar's  -> SIGTERM (then SIGKILL if he asks again)
#   ""          not from here, "why" says what to use instead
BOT_PID = os.getpid()
_SELF = set()


def _ancestors():
    if not _SELF:
        pid = BOT_PID
        while pid > 1 and pid not in _SELF:
            _SELF.add(pid)
            try:
                st = _read(f"/proc/{pid}/stat")
                pid = int(st[st.rindex(")") + 2:].split()[1])
            except (ValueError, IndexError):
                break
    return _SELF


def route(p):
    pid, unit, what = p["pid"], p.get("unit") or "", p.get("what") or ""
    if p.get("uid") != os.getuid() or pid <= 1:
        return "", "Belongs to the system (Linux itself), not to you"
    if pid in _ancestors():
        return "", "This is Pepa's bot itself. Use the power key (top right) to shut her down"
    m = re.match(r"pepa-job-(.+)\.scope$", unit)
    if m:
        return "job:" + m.group(1), ""
    if unit == "pepa.service":
        return "", "Part of Pepa's current work: use the ■ STOP key in the console (or ■ on a helper run)"
    # (Chrome moves its main process into a scope of its own, so the name counts too)
    if unit in ("pepa-browser.service", "pepa-wa.service") or what in ("Google browser + WhatsApp", "WhatsApp bridge"):
        return "", "Her Google browser and WhatsApp: switch WhatsApp off in Settings instead"
    if unit == "pepa-novnc.service" or re.match(r"pepa-desktop-", unit):
        return "desktop", ""
    if what == "System" or p["comm"] in ("systemd", "(sd-pam)", "dbus-daemon", "dbus-broker"):
        return "", "Part of Linux itself: ending it breaks the rest"
    if unit == "pepa-llm.service":
        return "unit:pepa-llm.service", ""
    if re.match(r"pepa-gui-[0-9]+\.scope$", unit):
        return "unit:" + unit, ""
    if re.search(r"pulseaudio|pipewire", p["comm"]):
        return "", "Sound for calls and the desktop"
    return "term", ""


def group_route(g):
    ends = g["ends"]
    if "" in ends:
        why = sorted(x for x in g["whys"] if x)
        return "", why[0] if len(why) == 1 else "Some of these can't be ended from here: end them one by one in ALL PROCESSES"
    if g["what"] == "Claude Code (your sessions)":
        return "", "Several Claude Code sessions (maybe this one too): end them one by one in ALL PROCESSES"
    if len(ends) == 1:
        return next(iter(ends)), ""
    return "", "Mixed parts: end them one by one in ALL PROCESSES"


def resolve(pid, start):
    """The route for one pid, checked again right now (and that it is still the same process)."""
    try:
        pid, start = int(pid), int(start)
        st = _read(f"/proc/{pid}/stat")
        f = st[st.rindex(")") + 2:].split()
        if int(f[19]) != start:
            return None
        comm = st[st.index("(") + 1:st.rindex(")")]
        p = {"pid": pid, "comm": comm, "uid": os.stat(f"/proc/{pid}").st_uid, "unit": _unit(pid), "start": start}
    except (ValueError, IndexError, OSError):
        return None
    cmd = _read(f"/proc/{pid}/cmdline").replace("\0", " ").strip()
    p["what"] = _label(cmd, comm, p["unit"], HOME / "pepa" / "state" / "jobs")
    p["end"], p["why"] = route(p)
    return p


def alive(pid, start):
    try:
        st = _read(f"/proc/{int(pid)}/stat")
        f = st[st.rindex(")") + 2:].split()
        return int(f[19]) == int(start) and f[0] != "Z"
    except (ValueError, IndexError, OSError):
        return False


# ---- folder drill-down for the storage window (read only) ----
NO_DRILL = ("/proc", "/sys", "/dev", "/run", "/mnt", "/snap", "/usr/lib/wsl")
_dirs = {}


def folder(path):
    """What is inside one folder, biggest first: {path, size, items: [{name, path, size}], files, took}."""
    raw = str(path or "").strip() or "~"
    p = Path(os.path.expanduser(raw.replace("~", str(HOME), 1) if raw.startswith("~") else raw))
    if not p.is_absolute():
        raise ValueError("not a full path")
    p = p.resolve()
    s = str(p)
    if any(s == x or s.startswith(x + "/") for x in NO_DRILL):
        raise ValueError("That folder is outside Linux's own disk (Windows drives and system folders aren't measured)")
    if not p.is_dir():
        raise ValueError("no such folder")
    hit = _dirs.get(s)
    if hit and time.time() - hit["t"] < 600:
        return hit["d"]
    t0 = time.time()
    cmd = ["nice", "-n", "19"] + (["ionice", "-c3"] if shutil.which("ionice") else []) + ["du", "-x", "-B1", "-d1", "--", s]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise ValueError("That folder took too long to measure")
    sizes = {}
    for line in r.stdout.splitlines():
        n, _, q = line.partition("\t")
        if n.isdigit():
            sizes[q] = int(n)
    total = sizes.pop(s, None)
    if total is None:
        raise ValueError("Couldn't measure that folder")
    home = str(HOME)
    tilde = (lambda x: "~" + x[len(home):] if x == home or x.startswith(home + "/") else x)
    items = sorted(({"name": os.path.basename(q), "path": tilde(q), "size": n} for q, n in sizes.items()), key=lambda x: -x["size"])
    d = {"path": tilde(s), "abs": s, "size": total, "items": items[:200], "more": max(0, len(items) - 200),
         "files": max(0, total - sum(n for n in sizes.values())), "took": round(time.time() - t0, 1),
         "parent": tilde(str(p.parent)) if s != "/" else None}
    _dirs[s] = {"t": time.time(), "d": d}
    if len(_dirs) > 60:
        for k in sorted(_dirs, key=lambda k: _dirs[k]["t"])[:20]:
            _dirs.pop(k, None)
    return d


def forget_folders():
    _dirs.clear()


if __name__ == "__main__":
    import sys
    r = report()
    r["procs"] = r["procs"][:5]
    r["groups"] = r["groups"][:8]
    json.dump(r, sys.stdout, indent=1, default=str)
