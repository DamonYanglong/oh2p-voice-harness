#!/bin/sh
# OH2P runtime takeover. Original firmware files are overlaid, never rewritten.
set -u
R=/tmp/speech-bridge-v2
BIN=/data/speech-bridge
SELF=/data/bridge-service.sh
PNS=/etc/init.d/pns
MICO=/etc/init.d/mico_aivs_lab
SOCKET=/tmp/mico_aivs_lab/usock/speech.usock
COMMON=/tmp/mico_aivs_lab/usock/common.usock
CONT=/data/mipns/dialog_continuous
SAVED=/data/mipns/dialog_continuous.bridge-v2-disabled
mkdir -p "$R"
log() { printf '%s bridge-service: %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*"; }
mounted() { awk -v p="$1" '$2==p{found=1} END{exit !found}' /proc/mounts; }
inode() { ls -id "$1" 2>/dev/null | awk '{print $1}'; }
stop_watch() {
 if [ -f "$R/watch.pid" ]; then
  p=$(cat "$R/watch.pid")
  if [ "$p" != "$$" ] && [ -r "/proc/$p/cmdline" ] && tr '\000' ' ' <"/proc/$p/cmdline" | grep -q 'bridge-service.sh watch'; then kill "$p" 2>/dev/null || true; fi
  rm -f "$R/watch.pid"
 fi
}
stop_services() {
 "$PNS" stop >/dev/null 2>&1 || true
 "$MICO" stop >/dev/null 2>&1 || true
 for p in $(pidof speech-bridge 2>/dev/null); do kill "$p" 2>/dev/null || true; done
 i=0
 while [ "$i" -lt 5 ]; do
  [ -z "$(pidof speech-bridge mipns-xiaomi mico_aivs_lab 2>/dev/null)" ] && return 0
  sleep 1; i=$((i+1))
 done
 for name in speech-bridge mipns-xiaomi mico_aivs_lab; do
  for p in $(pidof "$name" 2>/dev/null); do kill -9 "$p" 2>/dev/null || true; done
 done
 sleep 1
 [ -z "$(pidof speech-bridge mipns-xiaomi mico_aivs_lab 2>/dev/null)" ]
}
unprotect() {
 i=0
 while mounted "$SOCKET"; do
  umount "$SOCKET" || return 1
  i=$((i+1)); [ "$i" -lt 8 ] || return 1
 done
}
restore_files() {
 unprotect || return 1
 if mounted "$PNS"; then umount "$PNS" || return 1; fi
 if [ -e "$SAVED" ]; then
  [ ! -e "$CONT" ] || { log 'continuous flag conflict; retained both files'; return 1; }
  mv "$SAVED" "$CONT" || return 1
 fi
}
restore_native() {
 stop_services || return 1
 restore_files || return 1
 rm -f "$SOCKET"
 "$MICO" start >/dev/null 2>&1 || return 1
 "$PNS" start >/dev/null 2>&1 || return 1
 log 'native voice services restored'
}
healthy() {
 [ -n "$(pidof speech-bridge 2>/dev/null)" ] || return 1
 [ -n "$(pidof mico_aivs_lab 2>/dev/null)" ] || return 1
 [ -S "$SOCKET" ] && [ -S "$COMMON" ] || return 1
 mounted "$SOCKET" && mounted "$PNS" || return 1
 [ ! -e "$CONT" ] || return 1
 [ "$(inode "$SOCKET")" = "$(cat "$R/socket.inode" 2>/dev/null)" ] || return 1
 pids=$(pidof mipns-xiaomi 2>/dev/null); [ -n "$pids" ] || return 1
 for p in $pids; do
  if tr '\000' ' ' <"/proc/$p/cmdline" | grep -q opus32; then return 1; fi
 done
}
start_takeover() {
 stop_services || return 1
 unprotect || return 1
 if mounted "$PNS"; then umount "$PNS" || return 1; fi
 if [ -e "$CONT" ]; then
  [ ! -e "$SAVED" ] || { log 'continuous flag backup already exists'; return 1; }
  mv "$CONT" "$SAVED" || return 1
 fi
 sed 's/[[:space:]]-r[[:space:]]opus32//g' "$PNS" >"$R/pns" || return 1
 if grep -q -e '-r[[:space:]]*opus32' "$R/pns"; then return 1; fi
 chmod 755 "$R/pns"
 mount -o bind "$R/pns" "$PNS" || return 1
 mkdir -p /tmp/mico_aivs_lab/usock
 rm -f "$SOCKET"
 (trap '' HUP; exec "$BIN") </dev/null >>/tmp/bridge.log 2>&1 &
 echo "$!" >"$R/bridge.pid"
 i=0
 while [ ! -S "$SOCKET" ] && [ "$i" -lt 15 ]; do sleep 1; i=$((i+1)); done
 [ -S "$SOCKET" ] || return 1
 mount -o bind "$SOCKET" "$SOCKET" || return 1
 inode "$SOCKET" >"$R/socket.inode"
 "$MICO" start >/dev/null 2>&1 || return 1
 i=0
 while [ ! -S "$COMMON" ] && [ "$i" -lt 15 ]; do sleep 1; i=$((i+1)); done
 [ -S "$COMMON" ] || return 1
 "$PNS" start >/dev/null 2>&1 || return 1
 i=0
 while [ "$i" -lt 15 ]; do
  if healthy; then log 'PCM frontend and protected mico coexistence ready'; return 0; fi
  sleep 1; i=$((i+1))
 done
 return 1
}
watch() {
 echo "$$" >"$R/watch.pid"
 failures=0
 while sleep 5; do
  if healthy; then failures=0; continue; fi
  failures=$((failures+1)); [ "$failures" -ge 2 ] || continue
  log 'health check failed; restarting takeover'
  rm -f "$R/watch.pid"
  sh "$SELF" restart
  exit $?
 done
}
case "${1:-status}" in
 watch) watch; exit $? ;;
 status) if healthy; then log 'healthy'; exit 0; else log 'not healthy'; exit 1; fi ;;
 start|restart|stop) ;;
 *) echo 'usage: bridge-service.sh start|restart|stop|status'; exit 2 ;;
esac
mkdir "$R/lock" 2>/dev/null || { log 'another lifecycle operation is running'; exit 1; }
trap 'rmdir "$R/lock" 2>/dev/null || true' EXIT
stop_watch
if [ "$1" = stop ]; then restore_native; exit $?; fi
if start_takeover; then
 (trap '' HUP; exec sh "$SELF" watch) </dev/null >>/tmp/bridge-service.log 2>&1 &
 echo "$!" >"$R/watch.pid"
 exit 0
fi
log 'startup failed; restoring native voice'
restore_native || log 'native restoration needs inspection'
exit 1
