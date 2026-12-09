#!/bin/bash
# Run by pepa-browser.service: Pepa's own Chrome (a copy of Kumar's signed-in Google profile) on her desktop,
# controllable on 127.0.0.1:9223 (Chrome DevTools Protocol, this machine only).
# It also runs Pepa's WhatsApp (web.whatsapp.com in its own window, driven by ~/pepa/whatsapp/bridge.js),
# so its sound goes to the call sinks (PULSE_* in pepa-browser.service) and autoplay is allowed for call audio.
for i in $(seq 1 60); do curl -s -o /dev/null http://127.0.0.1:8790/ && break; sleep 1; done
curl -s -X POST http://127.0.0.1:8790/api/desktop/screen -H 'X-Pepa: 1' -H 'Origin: http://127.0.0.1:8790' >/dev/null
for i in $(seq 1 20); do [ -S /tmp/.X11-unix/X5 ] && break; sleep 0.5; done
"$HOME/pepa/whatsapp/wa-audio.sh" >/dev/null 2>&1   # call audio devices (pepa_src = mic, pepa_call = speaker)
rm -f "$HOME/pepa/secrets/google-chrome/Singleton"*   # stale locks after a crash
exec /usr/bin/google-chrome --user-data-dir="$HOME/pepa/secrets/google-chrome" --profile-directory=Default \
  --remote-debugging-port=9223 --remote-debugging-address=127.0.0.1 --password-store=basic \
  --no-first-run --no-default-browser-check --disable-gpu --window-size=1500,860 --window-position=60,30 \
  --autoplay-policy=no-user-gesture-required --restore-last-session
