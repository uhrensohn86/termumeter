#!/data/data/com.termux/files/usr/bin/bash
set -Eeuo pipefail

umask 077
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
DATA="$ROOT/data"
PIDFILE="$DATA/web.pid"
LOGFILE="$DATA/web.log"
PYTHON="$(command -v python || true)"

mkdir -p "$DATA"

is_running() {
  [[ -f "$PIDFILE" ]] || return 1
  local pid
  pid="$(cat "$PIDFILE" 2>/dev/null || true)"
  [[ "$pid" =~ ^[0-9]+$ ]] || return 1
  kill -0 "$pid" 2>/dev/null || return 1
  if [[ -r "/proc/$pid/cmdline" ]]; then
    tr '\0' ' ' < "/proc/$pid/cmdline" | grep -Fq "$ROOT/web.py" || return 1
  fi
  return 0
}

cleanup_stale() {
  if [[ -f "$PIDFILE" ]] && ! is_running; then
    rm -f "$PIDFILE"
  fi
}

start_bg() {
  cleanup_stale
  if is_running; then
    echo "TermuMeter Web läuft bereits (PID $(cat "$PIDFILE"))."
    return 0
  fi
  [[ -n "$PYTHON" ]] || { echo "Python wurde nicht gefunden." >&2; return 1; }
  [[ -f "$ROOT/web.py" ]] || { echo "Fehlt: $ROOT/web.py" >&2; return 1; }
  cd "$ROOT"
  nohup "$PYTHON" -u "$ROOT/web.py" >>"$LOGFILE" 2>&1 </dev/null &
  local pid=$!
  echo "$pid" > "$PIDFILE"
  sleep 0.4
  if ! kill -0 "$pid" 2>/dev/null; then
    rm -f "$PIDFILE"
    echo "TermuMeter Web konnte nicht gestartet werden. Log: $LOGFILE" >&2
    return 1
  fi
  echo "TermuMeter Web gestartet (PID $pid)."
  echo "http://localhost:8080"
}

stop_bg() {
  cleanup_stale
  if ! is_running; then
    echo "TermuMeter Web läuft nicht."
    return 0
  fi
  local pid
  pid="$(cat "$PIDFILE")"
  kill "$pid"
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.2
  done
  if kill -0 "$pid" 2>/dev/null; then
    kill -9 "$pid" 2>/dev/null || true
  fi
  rm -f "$PIDFILE"
  echo "TermuMeter Web beendet."
}

case "${1:-foreground}" in
  start) start_bg ;;
  stop) stop_bg ;;
  restart) stop_bg; start_bg ;;
  status)
    cleanup_stale
    if is_running; then
      echo "läuft (PID $(cat "$PIDFILE")) · http://localhost:8080"
    else
      echo "gestoppt"
      exit 1
    fi
    ;;
  foreground)
    [[ -n "$PYTHON" ]] || { echo "Python wurde nicht gefunden." >&2; exit 1; }
    cd "$ROOT"
    exec "$PYTHON" -u "$ROOT/web.py"
    ;;
  *)
    echo "Nutzung: $0 {start|stop|restart|status|foreground}" >&2
    exit 2
    ;;
esac
