#!/bin/bash
# Agent Pepa live Linux desktop: XFCE in TigerVNC (display :5) + noVNC in the browser.
# Both listen on 127.0.0.1 only. A random VNC password lives in ~/pepa/secrets and is handed only to
# Pepa's own page (other web pages can open a WebSocket to localhost, but don't know the password).
# Usage: pepa-desktop.sh start|off|screen|stop|status   (last line of output is JSON for pepa.py)
#   start   desktop on: the screen, XFCE and the viewer (the START key, pepa-gui)
#   off     Kumar's STOP key (2026-12-09): XFCE, the viewer and apps opened on it close, and it STAYS off until START.
#           Her Google browser (which is her WhatsApp) keeps running on the bare screen, so nothing brings the
#           desktop back by itself any more (before, the browser died with the screen, systemd restarted it, and
#           its start script turned the whole desktop on again 15 s later).
#   screen  what her Google browser needs before it starts: the bare screen always, XFCE + viewer only when not off
#   stop    everything down (her window closing, pepa-down.sh); the next start is a fresh desktop again
# The screen (Xvnc) runs in its own scope with a placeholder session that never ends; XFCE runs in a scope of its
# own, so it can come and go while the screen (and the browser on it) stays.
DISPLAY_NUM="${PEPA_DESKTOP_DISPLAY:-5}"     # tests use another display, never :5
VNC_PORT=$((5900 + DISPLAY_NUM))
WEB_PORT="${PEPA_DESKTOP_WEB_PORT:-6085}"
GEOMETRY="${PEPA_DESKTOP_GEOMETRY:-1600x900}"
SECRETS="$HOME/pepa/secrets"
PWFILE="$SECRETS/vnc-password"
AUTHFILE="$SECRETS/vncpasswd"
STATE="${PEPA_DESKTOP_STATE:-$HOME/pepa/state}"
WSPID="$STATE/websockify.pid"
XSTARTUP="${PEPA_DESKTOP_XSTARTUP:-$HOME/pepa/bin/pepa-xstartup}"
HOLD="${PEPA_DESKTOP_HOLD:-$HOME/pepa/bin/pepa-xstartup-hold}"
OFF="$STATE/desktop-off"                     # Kumar turned it off: only START (or pepa-gui) turns it on again
LIVE=$([ "$DISPLAY_NUM" = 5 ] && echo 1 || echo 0)
SFX=$([ "$LIVE" = 1 ] && echo "" || echo "-$DISPLAY_NUM")
NOVNC_UNIT="pepa-novnc$SFX"
XFCE_GLOB="pepa-desktop-xfce-$DISPLAY_NUM-*"
SCREEN_GLOB="pepa-desktop-screen-$DISPLAY_NUM-*"

ensure_password() {
  if [ ! -s "$PWFILE" ] || [ ! -s "$AUTHFILE" ]; then
    umask 077
    tr -dc 'A-Za-z0-9' </dev/urandom | head -c 8 >"$PWFILE"
    vncpasswd -f <"$PWFILE" >"$AUTHFILE"
  fi
}

vnc_running() { ss -ltn 2>/dev/null | grep -q "127.0.0.1:$VNC_PORT "; }
ws_running() { ss -ltn 2>/dev/null | grep -q "127.0.0.1:$WEB_PORT "; }
units_up() { systemctl --user list-units "$1" --state=active --no-legend --plain 2>/dev/null | grep -q .; }
# XFCE in its own scope, or (a screen started before 2026-12-09) XFCE as the screen's own session
xfce_running() { units_up "$XFCE_GLOB.scope" || { [ "$LIVE" = 1 ] && ! units_up "$SCREEN_GLOB.scope" && pgrep -u "$USER" -x xfce4-session >/dev/null; }; }
is_off() { [ -e "$OFF" ]; }

# the screen now follows the size of the frame on Pepa's page, so report what it is right now
live_geometry() {
  local g=""
  vnc_running && g=$(timeout 2 xdpyinfo -display ":$DISPLAY_NUM" 2>/dev/null | awk '/dimensions:/ {print $2; exit}')
  case "$g" in [0-9]*x[0-9]*) echo "$g" ;; *) echo "$GEOMETRY" ;; esac
}

json_status() {
  local running=false url="" off=false
  is_off && off=true
  if vnc_running && ws_running && ! is_off; then
    running=true
    url="http://localhost:$WEB_PORT/vnc.html?autoconnect=1&resize=scale&reconnect=1&show_dot=1&password=$(cat "$PWFILE")"
  fi
  printf '{"running": %s, "vnc": %s, "web": %s, "off": %s, "url": "%s", "display": ":%s", "geometry": "%s"}\n' \
    "$running" "$(vnc_running && echo true || echo false)" "$(ws_running && echo true || echo false)" "$off" "$url" "$DISPLAY_NUM" "$(live_geometry)"
}

start_screen() {
  vnc_running && return
  # its own systemd scope, so restarting Pepa's bot (pepa.service) doesn't take the desktop down with it.
  # The session is a placeholder that never ends (vncserver stops the screen when its session ends).
  systemd-run --user --scope --collect --quiet --unit="pepa-desktop-screen-$DISPLAY_NUM-$(date +%s)" \
    vncserver ":$DISPLAY_NUM" -localhost yes -geometry "$GEOMETRY" -depth 24 \
    -SecurityTypes VncAuth -rfbauth "$AUTHFILE" -xstartup "$HOLD" >"$STATE/desktop$SFX.log" 2>&1
  for i in $(seq 1 20); do vnc_running && break; sleep 0.5; done
}

start_xfce() {
  xfce_running && return
  # setsid + nohup: the scope keeps running after this script (and the bot request that ran it) ends
  DISPLAY=":$DISPLAY_NUM" XAUTHORITY="$HOME/.Xauthority" setsid nohup systemd-run --user --scope --collect --quiet \
    --unit="pepa-desktop-xfce-$DISPLAY_NUM-$(date +%s)" -- "$XSTARTUP" >>"$STATE/desktop$SFX.log" 2>&1 </dev/null &
  for i in $(seq 1 20); do units_up "$XFCE_GLOB.scope" && break; sleep 0.25; done
}

start_viewer() {
  ws_running && return
  systemctl --user reset-failed "$NOVNC_UNIT.service" >/dev/null 2>&1
  systemd-run --user --collect --quiet --unit="$NOVNC_UNIT" \
    -p StandardOutput=append:"$STATE/desktop$SFX.log" -p StandardError=append:"$STATE/desktop$SFX.log" \
    /usr/bin/websockify --web /usr/share/novnc "127.0.0.1:$WEB_PORT" "127.0.0.1:$VNC_PORT"
  for i in $(seq 1 20); do ws_running && break; sleep 0.5; done
}

stop_viewer() {
  systemctl --user stop "$NOVNC_UNIT.service" >/dev/null 2>&1
  if [ "$LIVE" = 1 ]; then
    [ -f "$WSPID" ] && kill "$(cat "$WSPID")" 2>/dev/null; rm -f "$WSPID"
  fi
  pkill -u "$USER" -f "websockify --web /usr/share/novnc 127.0.0.1:$WEB_PORT " 2>/dev/null
}

stop_apps() {   # XFCE and the apps Pepa opened on the desktop (pepa-gui), not her Google browser
  systemctl --user stop "$XFCE_GLOB.scope" >/dev/null 2>&1
  # (and what older desktops left behind: each XFCE start before 2026-12-09 left an ssh-agent in its own scope)
  [ "$LIVE" = 1 ] && systemctl --user stop 'pepa-gui-*.scope' 'pepa-desktop-1*.scope' >/dev/null 2>&1
}

stop_screen() {
  vncserver -kill ":$DISPLAY_NUM" >/dev/null 2>&1
  systemctl --user stop "$SCREEN_GLOB.scope" >/dev/null 2>&1
}

case "$1" in
  start)
    ensure_password
    rm -f "$OFF"
    # desktop apps play into pepa_desk, which the Control Room streams to Kumar's PC (not into the WhatsApp call mic)
    [ "$LIVE" = 1 ] && { "$HOME/pepa/bin/pepa-desk-audio" setup >/dev/null 2>&1 || true; }
    start_screen; start_xfce; start_viewer
    json_status
    ;;
  screen)
    ensure_password
    [ "$LIVE" = 1 ] && { "$HOME/pepa/bin/pepa-desk-audio" setup >/dev/null 2>&1 || true; }
    start_screen
    is_off || { start_xfce; start_viewer; }
    json_status
    ;;
  off)
    touch "$OFF"
    stop_viewer
    stop_apps
    if ! units_up "$SCREEN_GLOB.scope"; then
      # a screen from before 2026-12-09: XFCE is its session, so it can't stay up without it. Close it all; her
      # browser comes back on a bare screen by itself (pepa-browser-run.sh asks for "screen", which respects off).
      vncserver -kill ":$DISPLAY_NUM" >/dev/null 2>&1
      [ "$LIVE" = 1 ] && pkill -u "$USER" -x xfce4-session 2>/dev/null
    elif [ "$LIVE" = 1 ] && ! systemctl --user is-active --quiet pepa-browser.service; then
      stop_screen             # nothing needs the bare screen
    elif [ "$LIVE" = 0 ] && [ -z "${PEPA_DESKTOP_KEEP_SCREEN:-}" ]; then
      stop_screen
    fi
    sleep 1
    json_status
    ;;
  stop)
    rm -f "$OFF"
    stop_viewer
    stop_apps
    stop_screen
    [ "$LIVE" = 1 ] && pkill -u "$USER" -x xfce4-session 2>/dev/null
    sleep 1
    json_status
    ;;
  status|*)
    json_status
    ;;
esac
