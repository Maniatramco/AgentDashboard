# Workshop build queue: heavy builds on Mani's PC run one after another, in the order they were requested.
#
# The dashboard installs this file in WSL at /var/tmp/workshop-build-queue/queue.sh and keeps it up to date.
# Use it from a build step (bash):
#
#   Q=/var/tmp/workshop-build-queue/queue.sh
#   if [ -f "$Q" ]; then . "$Q"; bq_enter "Book" "Publish (internal)"; fi
#   ... the heavy build ...
#
# bq_enter takes a ticket and waits until it is first in line. The ticket stays held until the calling shell
# exits (a trap removes it), so the whole rest of the step counts as "building".
# Order: the time the run was requested (GitHub run created_at when GITHUB_TOKEN is set), then the run id.
# Tickets of shells that died are dropped, so a crash can't jam the queue.
# Cancel: the dashboard cancels the GitHub run, and also drops a <ticket>.cancel file; either one ends this step.
#
# Ticket file: <requested_epoch_ms>-<id>.json
#   {"repo","id","run_id","run_url","what","requested_at","pid","state":"waiting"|"building","started_at"}

BQ_DIR=/var/tmp/workshop-build-queue

_bq_json() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr -d '\n\r'; }

_bq_write() { # state started_at
  local tmp="$BQ_DIR/.tmp.$$"
  printf '{"repo":"%s","id":"%s","run_id":%s,"run_url":"%s","what":"%s","requested_at":"%s","pid":%s,"state":"%s","started_at":%s}\n' \
    "$(_bq_json "$BQ_REPO")" "$(_bq_json "$BQ_ID")" "${BQ_RUN_ID:-null}" "$(_bq_json "$BQ_RUN_URL")" "$(_bq_json "$BQ_WHAT")" \
    "$BQ_REQ_ISO" "$BQ_PID" "$1" "$2" > "$tmp" && mv -f "$tmp" "$BQ_TICKET"
}

_bq_alive() { # ticket file -> 0 if its shell still runs
  local pid
  pid=$(sed -n 's/.*"pid":\([0-9]*\).*/\1/p' "$1" 2>/dev/null)
  [ -n "$pid" ] && [ -d "/proc/$pid" ]
}

_bq_live() { # live tickets, oldest request first; drops dead ones
  local f
  for f in "$BQ_DIR"/*.json; do
    [ -f "$f" ] || continue
    if _bq_alive "$f"; then echo "$f"; else rm -f "$f" "${f%.json}.cancel" 2>/dev/null; fi
  done | sort
}

bq_leave() {
  [ -n "${BQ_WATCH:-}" ] && kill "$BQ_WATCH" 2>/dev/null
  [ -n "${BQ_TICKET:-}" ] && rm -f "$BQ_TICKET" "${BQ_TICKET%.json}.cancel" 2>/dev/null || true
  BQ_TICKET=""
}

bq_enter() { # repo what [id] [requested_epoch_ms]
  BQ_REPO="$1"; BQ_WHAT="$2"; BQ_PID=$BASHPID
  BQ_RUN_ID="${GITHUB_RUN_ID:-}"
  BQ_ID="${3:-${GITHUB_RUN_ID:-local-$$}}"
  BQ_RUN_URL=""
  [ -n "$BQ_RUN_ID" ] && BQ_RUN_URL="${GITHUB_SERVER_URL:-https://github.com}/${GITHUB_REPOSITORY:-}/actions/runs/$BQ_RUN_ID"
  local ms="${4:-}"
  if [ -z "$ms" ] && [ -n "$BQ_RUN_ID" ] && [ -n "${GITHUB_TOKEN:-}" ] && [ -n "${GITHUB_REPOSITORY:-}" ]; then
    local created
    created=$(curl -fsS --max-time 10 -H "Authorization: Bearer $GITHUB_TOKEN" \
      "${GITHUB_API_URL:-https://api.github.com}/repos/$GITHUB_REPOSITORY/actions/runs/$BQ_RUN_ID" 2>/dev/null \
      | grep -o '"created_at": *"[^"]*"' | head -1 | sed 's/.*"\([^"]*\)"$/\1/') || created=""
    [ -n "$created" ] && ms=$(( $(date -d "$created" +%s 2>/dev/null || echo 0) * 1000 )) || true
    [ "$ms" = 0 ] && ms="" || true
  fi
  [ -z "$ms" ] && ms=$(date +%s%3N)
  BQ_REQ_ISO=$(date -u -d "@$((ms / 1000))" +%Y-%m-%dT%H:%M:%SZ)
  mkdir -p "$BQ_DIR" 2>/dev/null || true; chmod 1777 "$BQ_DIR" 2>/dev/null || true   # the dashboard made it as root: a runner may not chmod it
  BQ_TICKET="$BQ_DIR/$(printf '%013d' "$ms")-$(printf '%s' "$BQ_ID" | tr -c 'A-Za-z0-9._-' '_').json"
  rm -f "${BQ_TICKET%.json}.cancel" 2>/dev/null || true
  _bq_write waiting null
  trap 'bq_leave' EXIT
  trap 'bq_leave; exit 130' INT
  trap 'bq_leave; exit 143' TERM

  local last="" pos ahead
  while :; do
    if [ -f "${BQ_TICKET%.json}.cancel" ]; then
      echo "Cancelled from the dashboard while waiting in the build queue."; bq_leave; exit 1
    fi
    [ -f "$BQ_TICKET" ] || _bq_write waiting null   # someone tidied it away: take the place back
    mapfile -t _q < <(_bq_live)
    pos=0; ahead=""
    for f in "${_q[@]}"; do
      pos=$((pos + 1))
      [ "$f" = "$BQ_TICKET" ] && break
      ahead=$(sed -n 's/.*"repo":"\([^"]*\)".*"what":"\([^"]*\)".*/\1 (\2)/p' "$f" 2>/dev/null)
    done
    [ "$pos" -le 1 ] && break
    if [ "$pos" != "$last" ]; then
      echo "Waiting for the build queue: position $pos, behind ${ahead:-another build}. Builds run one at a time so the PC doesn't run out of memory."
      last=$pos
    fi
    sleep 5
  done
  _bq_write building "\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\""
  echo "Build queue: your turn ($BQ_REPO, $BQ_WHAT)."
  # backup cancel: a .cancel file from the dashboard stops this step even while it builds
  (
    while [ -d "/proc/$BQ_PID" ]; do
      if [ -f "${BQ_TICKET%.json}.cancel" ]; then
        echo "Cancelled from the dashboard."
        pg=$(ps -o pgid= -p "$BQ_PID" | tr -d ' ')
        kill -TERM "$BQ_PID" 2>/dev/null   # first, so the step stops instead of going on to the next command
        [ -n "$pg" ] && [ "$pg" != "$(ps -o pgid= -p $BASHPID | tr -d ' ')" ] && kill -TERM -- "-$pg" 2>/dev/null
        pkill -TERM -P "$BQ_PID" 2>/dev/null
        break
      fi
      sleep 3
    done
  ) &
  BQ_WATCH=$!
}

bq_list() { # print the queue as a JSON array, oldest request first
  local first=1 f
  printf '['
  while read -r f; do
    [ -n "$f" ] || continue
    [ $first = 1 ] || printf ','
    first=0
    tr -d '\n' < "$f"
  done < <(_bq_live)
  printf ']\n'
}

# run as a command: queue.sh list | queue.sh cancel <ticket-name>
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  case "${1:-}" in
    list) bq_list ;;
    cancel)
      n=$(basename "${2:-}" .json)
      [ -n "$n" ] && [ -f "$BQ_DIR/$n.json" ] && : > "$BQ_DIR/$n.cancel" && chmod 666 "$BQ_DIR/$n.cancel" 2>/dev/null && echo cancelled ;;
    *) echo "usage: . queue.sh; bq_enter <repo> <what>   |   queue.sh list | cancel <ticket>" ;;
  esac
fi
