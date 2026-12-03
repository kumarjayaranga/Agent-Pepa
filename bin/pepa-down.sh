#!/bin/bash
# Called by the Windows "Agent Pepa" shortcut when her window closes.
systemctl --user stop pepa-wa.service
systemctl --user stop pepa-browser.service
"$HOME/pepa/bin/pepa-desktop.sh" stop >/dev/null 2>&1
systemctl --user stop pepa.service
echo stopped
