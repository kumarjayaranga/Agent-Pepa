#!/usr/bin/env python3
"""Speech-to-text for Pepa's live WhatsApp calls. Started by bridge.js when WhatsApp is ready (restarted if it dies)
and keeps both models loaded (8-bit, about 1.5 GB of GPU memory) so each sentence takes a second or two.

Protocol: one JSON object per line on stdin {"file": "/abs/path.wav"} -> one JSON line on stdout
{"en": "...", "lang": "en", "prob": 0.98, "si": "..."}. "si" (the local Sinhala model) is only filled when the
speech isn't clearly English: on English speech that model just makes up Sinhala-looking words.
"""
import json
import os
import sys
import time

from faster_whisper import WhisperModel

HOME = os.path.expanduser("~")
t0 = time.time()
turbo = WhisperModel("large-v3-turbo", device="cuda", compute_type="int8_float16")
sinhala = WhisperModel(os.path.join(HOME, "models/janidu-small185k-ct2"), device="cuda", compute_type="int8_float16")
print(json.dumps({"ready": True, "load_seconds": round(time.time() - t0, 1)}), flush=True)


def text(segments):
    return " ".join(s.text.strip() for s in segments).strip()


for line in sys.stdin:
    try:
        f = json.loads(line)["file"]
        t = time.time()
        segs, info = turbo.transcribe(f, vad_filter=True, beam_size=5)
        en = text(segs)
        out = {"en": en, "lang": info.language, "prob": round(info.language_probability, 2), "si": ""}
        if not (info.language == "en" and info.language_probability >= 0.6):
            segs, _ = sinhala.transcribe(f, language="si", vad_filter=True, condition_on_previous_text=False)
            out["si"] = text(segs)
        out["seconds"] = round(time.time() - t, 1)
    except Exception as e:  # keep serving the call
        out = {"en": "", "si": "", "error": str(e)[:300]}
    print(json.dumps(out, ensure_ascii=False), flush=True)
