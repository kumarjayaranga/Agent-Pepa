"""Pepa's schedule: reminders and timed tasks that survive restarts.

Shared by the bot (pepa.py, which fires them) and the CLI (bin/pepa-schedule, which creates them).
One JSON file per item in <state>/schedules/. Times are local (Asia/Colombo), no time zone suffix.

  kind    remind = send the text as it is (no brain)   task = run the text as a job
  status  pending -> sending -> done          (remind)
          pending -> done                     (task)
          missed (too old to run) / dropped (/stop took it out of the queue)
A repeating item goes back to pending with its next time; one waiting to be re-sent stays "sending".
"""
import fcntl, json, os, re, secrets
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

ID_RE = re.compile(r"^s[0-9a-f]{6}$")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CHANNELS = ("telegram", "web", "whatsapp")
STATUSES = ("pending", "sending", "done", "missed", "dropped")
MIN_EVERY = 15 * 60          # a repeat closer than this would burn the plan limits
KEEP_FINISHED = 2 * 86400    # finished items stay listed this long
MAX_ACTIVE = 100


def iso(t):
    return t.isoformat(timespec="seconds")


def parse_span(s):
    """'90m', '2h', '1d', '1h30m' -> seconds."""
    s = s.strip().lower().lstrip("+")
    parts = re.findall(r"(\d+)\s*([dhm])", s)
    if not parts or re.sub(r"(\d+)\s*([dhm])|\s", "", s):
        raise ValueError(f"can't read the length of time '{s}' (use e.g. 90m, 2h, 1d, 1h30m)")
    return sum(int(n) * {"d": 86400, "h": 3600, "m": 60}[u] for n, u in parts)


def parse_clock(s):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", s.strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ValueError(f"can't read the time '{s}' (use 24-hour HH:MM)")
    return int(m[1]), int(m[2])


def parse_days(s):
    out = []
    for d in re.split(r"[,\s]+", s.strip().lower()):
        if d[:3] not in DAYS:
            raise ValueError(f"unknown day '{d}' (use mon,tue,wed,thu,fri,sat,sun)")
        out.append(DAYS.index(d[:3]))
    return sorted(set(out))


def parse_when(s, now=None):
    """'+90m' | 'HH:MM' (next one) | 'tomorrow HH:MM' | 'YYYY-MM-DD HH:MM' -> datetime in the future."""
    now = now or datetime.now()
    s = s.strip()
    if s.startswith("+"):
        t = now + timedelta(seconds=parse_span(s))
    elif re.fullmatch(r"\d{1,2}:\d{2}", s):
        h, m = parse_clock(s)
        t = now.replace(hour=h, minute=m, second=0, microsecond=0)
        if t <= now:
            t += timedelta(days=1)
    elif s.lower().startswith("tomorrow"):
        h, m = parse_clock(s[8:])
        t = (now + timedelta(days=1)).replace(hour=h, minute=m, second=0, microsecond=0)
    else:
        try:
            t = datetime.strptime(s.replace("T", " "), "%Y-%m-%d %H:%M")
        except ValueError:
            raise ValueError(f"can't read '{s}' (use +90m, HH:MM, 'tomorrow HH:MM' or 'YYYY-MM-DD HH:MM')") from None
        if t <= now:
            raise ValueError(f"{s} is already in the past (it is {now:%Y-%m-%d %H:%M} now)")
    return t.replace(microsecond=0)


def step(t, repeat):
    """The occurrence after t."""
    if "every" in repeat:
        return t + timedelta(seconds=repeat["every"])
    t += timedelta(days=1)
    while t.weekday() not in repeat["days"]:
        t += timedelta(days=1)
    return t


def due_and_next(item, now):
    """For an overdue item: (the latest occurrence that is due, the next future one or None).
    Several missed repeats count as one."""
    due = datetime.fromisoformat(item["at"])
    rep = item.get("repeat")
    if not rep:
        return due, None
    if "every" in rep:  # jump straight there, however long we were away
        skipped = int((now - due).total_seconds() // rep["every"])
        due += timedelta(seconds=skipped * rep["every"])
    nxt = step(due, rep)
    while nxt <= now:
        due, nxt = nxt, step(nxt, rep)
    return due, nxt


def describe_repeat(rep):
    if not rep:
        return ""
    if "every" in rep:
        s = rep["every"]
        return "every " + (f"{s // 86400}d" if s % 86400 == 0 else f"{s // 3600}h" if s % 3600 == 0 else f"{s // 60}m")
    if len(rep["days"]) == 7:
        return "daily"
    return "every " + ", ".join(DAYS[d].title() for d in rep["days"])


class Store:
    def __init__(self, state_dir):
        self.dir = Path(state_dir) / "schedules"

    @contextmanager
    def lock(self):
        """One writer at a time, across the bot and the CLI."""
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / ".lock", "w") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield

    def get(self, sid):
        """One item, or None if it doesn't exist or its file is damaged (a bad file must never stop the others)."""
        if not isinstance(sid, str) or not ID_RE.match(sid):
            return None
        try:
            item = json.loads((self.dir / f"{sid}.json").read_text())
            datetime.fromisoformat(item["at"])
            ok = (item["id"] == sid and item["kind"] in ("remind", "task") and isinstance(item["text"], str)
                  and item["status"] in STATUSES and isinstance(item.get("repeat"), (dict, type(None))))
            item.setdefault("repeat", None)
            if ok and item["repeat"]:
                r = item["repeat"]
                ok = (isinstance(r.get("every"), int) and r["every"] > 0) or \
                     (isinstance(r.get("days"), list) and bool(r["days"]) and all(d in range(7) for d in r["days"]))
            if not ok:
                return None
            item.setdefault("name", item["text"][:80])
            item.setdefault("channel", "telegram")
            return item
        except Exception:
            return None

    def damaged(self):
        """Names of files in the folder that can't be used (hand-edited or half-written)."""
        if not self.dir.is_dir():
            return []
        return sorted(p.name for p in self.dir.glob("*.json") if self.get(p.stem) is None)

    def save(self, item):
        self.dir.mkdir(parents=True, exist_ok=True)
        p = self.dir / f"{item['id']}.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(item, ensure_ascii=False, indent=1))
        tmp.replace(p)

    def remove(self, sid):
        with self.lock():
            item = self.get(sid)
            if item:
                (self.dir / f"{sid}.json").unlink(missing_ok=True)
            return item

    def items(self):
        if not self.dir.is_dir():
            return []
        out = []
        for p in self.dir.glob("s*.json"):
            item = self.get(p.stem)
            if item:
                out.append(item)
        active = ("pending", "sending")
        return sorted(out, key=lambda i: (i["status"] not in active, i.get("at") or ""))

    def add(self, kind, text, at, repeat=None, channel="telegram", name=""):
        text = (text or "").strip()
        if kind not in ("remind", "task"):
            raise ValueError("kind must be remind or task")
        if not text:
            raise ValueError("the text is empty")
        if len(text) > 4000:
            raise ValueError("the text is too long (4000 characters at most)")
        if repeat and "every" in repeat and repeat["every"] < MIN_EVERY:
            raise ValueError(f"the shortest repeat is {MIN_EVERY // 60} minutes")
        with self.lock():
            if sum(i["status"] in ("pending", "sending") for i in self.items()) >= MAX_ACTIVE:
                raise ValueError(f"there are already {MAX_ACTIVE} scheduled items")
            item = {"id": "s" + secrets.token_hex(3), "kind": kind, "text": text,
                    "name": (name or text.splitlines()[0])[:80], "at": iso(at), "repeat": repeat,
                    "channel": channel if channel in CHANNELS else "telegram", "status": "pending",
                    "created": iso(datetime.now()), "last": None, "due": None}
            self.save(item)
            return item

    def claim(self, now=None):
        """Take everything that is due, marking it on disk BEFORE it is acted on, so a restart can't fire it twice.
        Returns the claimed items, each with 'due' = the time it was meant for."""
        now = now or datetime.now()
        out = []
        with self.lock():
            for item in self.items():
                if item["status"] == "sending":
                    out.append(item)
                    continue
                if item["status"] == "done" or item["status"] in ("missed", "dropped"):
                    ref = item.get("last") or item.get("at")
                    if ref and (now - datetime.fromisoformat(ref)).total_seconds() > KEEP_FINISHED:
                        (self.dir / f"{item['id']}.json").unlink(missing_ok=True)
                    continue
                if datetime.fromisoformat(item["at"]) > now:
                    continue
                due, nxt = due_and_next(item, now)
                item.update(due=iso(due), last=iso(now))
                if nxt:
                    item["next"] = iso(nxt)
                if item["kind"] == "remind":
                    item["status"] = "sending"
                else:
                    self._advance(item)
                self.save(item)
                out.append(item)
        return out

    @staticmethod
    def _advance(item, status="done"):
        nxt = item.pop("next", None)
        if item.get("repeat") and nxt:
            item.update(at=nxt, status="pending")
        else:
            item["status"] = status

    def finish(self, sid, status="done"):
        """A claimed reminder was delivered (or given up on). Does nothing if it was cancelled meanwhile."""
        with self.lock():
            item = self.get(sid)
            if item and item["status"] == "sending":
                self._advance(item, status)
                self.save(item)

    def mark(self, sid, status):
        with self.lock():
            item = self.get(sid)
            if item and not item.get("repeat"):
                item["status"] = status
                self.save(item)
