#!/bin/bash
# Before the WhatsApp bridge starts: Pepa's desktop (display :5), the call audio, and her Google browser
# (the Chrome with Kumar's Google profile copy, CDP on 127.0.0.1:9223), which is where WhatsApp Web runs.
# The screen (and the desktop, unless Kumar turned it off) is started through pepa.py so it doesn't belong to (and die with) this service.
for i in $(seq 1 60); do curl -s -o /dev/null http://127.0.0.1:8790/ && break; sleep 1; done
curl -s -X POST http://127.0.0.1:8790/api/desktop/screen -H 'X-Pepa: 1' -H 'Origin: http://127.0.0.1:8790' >/dev/null
for i in $(seq 1 20); do [ -S /tmp/.X11-unix/X5 ] && break; sleep 0.5; done
"$HOME/pepa/whatsapp/wa-audio.sh"
exec "$HOME/pepa/bin/pepa-browser" start
