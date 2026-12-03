# Agent Pepa on WhatsApp

Pepa's number **PEPA_NUMBER** runs as a *linked device* (WhatsApp Web) in its own window of **Pepa's Google
browser**: the Chrome with the copy of Kumar's Google profile (`~/pepa/secrets/google-chrome`, `pepa-browser.service`,
DevTools on 127.0.0.1:9223) on her live desktop (display :5, the Control Room's Desktop page). One Chrome for both
(since 2026-12-03). The old separate WhatsApp Chrome (no Google profile, `secrets/wa-session`, device 3) was logged out and deleted. She answers **only Kumar (OWNER_NUMBER)**
and can **call only Kumar**.

| Piece | Where |
|---|---|
| Bridge (whatsapp-web.js) | `bridge.js`, user service `pepa-wa.service` (started by `bin/pepa-up.sh`, stopped by `bin/pepa-down.sh`) |
| Log | `~/pepa/state/whatsapp.log` |
| Login (the linked device) | inside the Google profile copy `~/pepa/secrets/google-chrome/` (don't share) |
| Browser | `pepa-browser.service` (`bin/pepa-browser-run.sh`): sound to `pepa_call`, mic from `pepa_src`, autoplay on; the bridge grants the mic to web.whatsapp.com only |
| Bridge API token | `~/pepa/secrets/wa-token` (pepa.py and pepa-call read it) |
| Call audio | `wa-audio.sh`: PulseAudio `pepa_mic` (Pepa's voice goes in) → `pepa_src` (Chrome's microphone), `pepa_call` (call audio out) |
| Calls | `~/pepa/bin/pepa-call "text"` → `~/pepa/state/calls/<time>/` (pepa-says.wav, kumar-said.wav, trace.txt) |
| Voice | Piper `~/models/piper/en_US-amy-medium.onnx` (English only) |

- Kumar's messages → `POST /api/wa/incoming` on pepa.py (token checked) → same queue as Telegram. Replies go back the same way.
- Everyone else is ignored (logged as "ignored message from …").
- **Kumar calls Pepa**: whatsapp-web.js's `call` event doesn't fire with current WhatsApp Web, so `watchCalls()` checks the
  page every second for the ringing popup (Decline/Accept) + `WAWebCallCollection.activeCall` (caller id). Kumar's voice
  call → brings the WhatsApp tab to the front, clicks Accept, says hello, then turns: beep → record until he stops →
  speech-to-text → `/api/wa/incoming` as `📞 [Live WhatsApp voice call…] Kumar said: "…"` → Pepa's reply arrives via
  `/send` and is spoken (Piper) into the call (and sent as text). Ends when he hangs up, or after two silent turns.
  Others / video calls: Decline. Recordings + trace in `~/pepa/state/calls/in-<time>/`.
- Speech-to-text for calls: `stt-worker.py`, started by the bridge and kept loaded on the GPU (large-v3-turbo + the
  Sinhala model, 8-bit, ~1.5 GB) so a turn takes 1-2 s; Sinhala only runs when the speech isn't clearly English.
  Falls back to the one-shot programs (about a minute) if the worker is down.
- Pepa's mic in calls has WebRTC noise suppression / echo cancelling / auto gain switched off (`evalOnNewDoc`), so the
  beep (`beep.wav`, two notes) and her voice come through clean.
- Re-link (if WhatsApp logs her out): open the WhatsApp window on Pepa's desktop and link it again (QR or
  "Link with phone number instead" on Pepa's phone: Linked devices → Link a device).
- Re-copying Kumar's Google profile into `secrets/google-chrome` (e.g. Google signed out) also replaces the WhatsApp
  login with whatever his own Chrome has: stop `pepa-wa` and `pepa-browser` first, and re-link if needed.
- Don't open WhatsApp Web for Pepa's number in another browser at the same time: it kicks this one off.
- WhatsApp doesn't allow automated personal accounts: PEPA_NUMBER could be banned.
