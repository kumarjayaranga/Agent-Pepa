#!/bin/bash
# Called by the Windows "Agent Pepa" desktop shortcut: start Pepa, wait until her page answers,
# then print ONLY the page address on the last line.
systemctl --user start pepa.service
for i in $(seq 1 60); do
  curl -s -o /dev/null http://127.0.0.1:8790/ && break
  sleep 1
done
curl -s -o /dev/null http://127.0.0.1:8790/ || { echo "ERROR: Agent Pepa did not start"; exit 1; }
systemctl --user start --no-block pepa-wa.service   # WhatsApp (needs her desktop; starts it)
echo "http://localhost:8790/"
