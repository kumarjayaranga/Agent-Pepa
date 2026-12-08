#!/bin/bash
# Agent Pepa live Linux desktop: XFCE in TigerVNC (display :5) + noVNC in the browser.
# Both listen on 127.0.0.1 only. A random VNC password lives in ~/pepa/secrets and is handed only to
# Pepa's own page (other web pages can open a WebSocket to localhost, but don't know the password).
# Usage: pepa-desktop.sh start|stop|status   (last line of output is JSON for pepa.py)
DISPLAY_NUM=5
VNC_PORT=$((5900 + DISPLAY_NUM))
WEB_PORT=6085
GEOMETRY="${PEPA_DESKTOP_GEOMETRY:-1600x900}"
SECRETS="$HOME/pepa/secrets"
PWFILE="$SECRETS/vnc-password"
AUTHFILE="$SECRETS/vncpasswd"
STATE="$HOME/pepa/state"
WSPID="$STATE/websockify.pid"
XSTARTUP="$HOME/pepa/bin/pepa-xstartup"

ensure_password() {
  if [ ! -s "$PWFILE" ] || [ ! -s "$AUTHFILE" ]; then
    umask 077
    tr -dc 'A-Za-z0-9' </dev/urandom | head -c 8 >"$PWFILE"
    vncpasswd -f <"$PWFILE" >"$AUTHFILE"
  fi
}

vnc_running() { ss -ltn 2>/dev/null | grep -q "127.0.0.1:$VNC_PORT "; }
ws_running() { ss -ltn 2>/dev/null | grep -q "127.0.0.1:$WEB_PORT "; }

# the screen now follows the size of the frame on Pepa's page, so report what it is right now
live_geometry() {
  local g=""
  vnc_running && g=$(timeout 2 xdpyinfo -display ":$DISPLAY_NUM" 2>/dev/null | awk '/dimensions:/ {print $2; exit}')
  case "$g" in [0-9]*x[0-9]*) echo "$g" ;; *) echo "$GEOMETRY" ;; esac
}

json_status() {
  local running=false url=""
  if vnc_running && ws_running; then
    running=true
    url="http://localhost:$WEB_PORT/vnc.html?autoconnect=1&resize=scale&reconnect=1&show_dot=1&password=$(cat "$PWFILE")"
  fi
  printf '{"running": %s, "vnc": %s, "web": %s, "url": "%s", "display": ":%s", "geometry": "%s"}\n' \
    "$running" "$(vnc_running && echo true || echo false)" "$(ws_running && echo true || echo false)" "$url" "$DISPLAY_NUM" "$(live_geometry)"
}

case "$1" in
  start)
    ensure_password
    if ! vnc_running; then
      # its own systemd scope, so restarting Pepa's bot (pepa.service) doesn't take the desktop down with it
      systemd-run --user --scope --collect --quiet --unit="pepa-desktop-$(date +%s)" \
        vncserver ":$DISPLAY_NUM" -localhost yes -geometry "$GEOMETRY" -depth 24 \
        -SecurityTypes VncAuth -rfbauth "$AUTHFILE" -xstartup "$XSTARTUP" >"$STATE/desktop.log" 2>&1
    fi
    if ! ws_running; then
      systemctl --user reset-failed pepa-novnc.service >/dev/null 2>&1
      systemd-run --user --collect --quiet --unit=pepa-novnc \
        -p StandardOutput=append:"$STATE/desktop.log" -p StandardError=append:"$STATE/desktop.log" \
        /usr/bin/websockify --web /usr/share/novnc "127.0.0.1:$WEB_PORT" "127.0.0.1:$VNC_PORT"
    fi
    for i in $(seq 1 20); do vnc_running && ws_running && break; sleep 0.5; done
    json_status
    ;;
  stop)
    systemctl --user stop pepa-novnc.service >/dev/null 2>&1
    [ -f "$WSPID" ] && kill "$(cat "$WSPID")" 2>/dev/null; rm -f "$WSPID"
    pkill -u "$USER" -f "websockify --web /usr/share/novnc 127.0.0.1:$WEB_PORT" 2>/dev/null
    vncserver -kill ":$DISPLAY_NUM" >/dev/null 2>&1
    sleep 1
    json_status
    ;;
  status|*)
    json_status
    ;;
esac
