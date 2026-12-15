#!/usr/bin/env bash
# hardcode-run-setup SCRIPT SECONDS: run a profile's setup script, as the
# VS Code container's entrypoint does at every start on Kubernetes, after
# the profile's Ubuntu packages and before VS Code. The operator mounts the
# profile's spec.setup as a file and names it in HARDCODE_SETUP, with the
# chart's timeout in HARDCODE_SETUP_TIMEOUT; on Compose neither is set, and
# a profile's own Dockerfile steps (image/Dockerfile) do this job instead.
#
# The script runs as the container's user (dev, who has sudo), in the home,
# with the container's environment (the proxy, the profile's env and
# envFrom), under bash -euo pipefail, with nothing on its standard input.
# Each line it writes goes to the container's log after "[setup] " (blank
# lines are left out). After SECONDS it is stopped: TERM to it and to what
# it started, then KILL to whatever of that is left ten seconds later. A
# process it moves out of its process group (setsid) is its own.
#
# One line says how it went, and the operator reads it into the profile's
# status (hardcode_admin.manifests.setup_result):
#
#   [vscode] setup script: done in 12s
#   [vscode] WARNING: setup script: failed with exit status 3 after 4s; VS Code starts anyway
#   [vscode] WARNING: setup script: timed out after 600s and was stopped; VS Code starts anyway
#
# It exits 0 when the script succeeded and 1 when it didn't; the entrypoint
# starts VS Code either way.
set -euo pipefail

# How long a process the script left behind may keep the log's prefixer
# busy before the result is said anyway, in tenths of a second.
PRINTER_WAIT_TENTHS=20

# How long the script, and what it started, have after TERM before KILL.
KILL_AFTER_SECONDS=10

# A line of the VS Code container's log, as the entrypoint writes them.
log() {
  printf '[vscode] %s\n' "$*"
}

# The result line for a script that didn't succeed (the words after
# "failed" or "timed out"), and the exit status that goes with it.
did_not_succeed() {
  log "WARNING: setup script: $*; VS Code starts anyway"
  exit 1
}

# kill_group_later <group> <tenths>: KILL what is left of a process group
# once it has had <tenths> of a second since TERM, sooner when it is gone.
kill_group_later() {
  local group="$1" tenths="$2"

  for _ in $(seq "$tenths"); do
    if ! kill -0 -- "-$group" 2>/dev/null; then
      return 0
    fi
    sleep 0.1
  done

  kill -KILL -- "-$group" 2>/dev/null || true
}

if [ "$#" -ne 2 ]; then
  echo "usage: hardcode-run-setup SCRIPT SECONDS" >&2
  exit 2
fi

script="$1"
seconds="$2"

if [ ! -f "$script" ] || [ ! -r "$script" ]; then
  did_not_succeed "failed: there is no script to run at $script"
fi

# A whole number of seconds, at least one: timeout reads anything else
# its own way (0 is no timeout at all).
if ! [[ "$seconds" =~ ^[1-9][0-9]*$ ]]; then
  did_not_succeed "failed: its timeout isn't a whole number of seconds: '$seconds'"
fi

log "setup script: running it in $HOME (stopped after ${seconds}s); its lines start [setup]"

# Every line the script writes, after "[setup] ", as soon as it is
# written: sed -u reads no further than the line it has, and nothing here
# asks it to look ahead (its '$' would). The prefixer is a process
# substitution, which this script never has to wait for: a process the
# script started and left running keeps the pipe open, and the start must
# go on regardless.
exec {printer}> >(sed -u -e '/^$/d' -e 's/^/[setup] /')
printer_pid=$!

# timeout's process id, written by the shell that becomes timeout (exec
# keeps it): timeout makes a process group of itself and the script, whose
# id that is, and signals the group when the time is up.
group_file="$(mktemp)"
trap 'rm -f "$group_file"' EXIT

# The script's stdout and stderr are the prefixer's pipe; the descriptor
# itself is closed for it, so that only what holds its stdout or stderr
# keeps the pipe open. The braces' stderr is nowhere: bash's own word for
# a command killed by a signal ("Killed"), which the result line says.
started="$SECONDS"
status=0
cd "$HOME"
{
  sh -c 'echo "$$" > "$0"; exec "$@"' "$group_file" \
    timeout --kill-after="$KILL_AFTER_SECONDS" "$seconds" bash -euo pipefail "$script" \
    </dev/null >&"$printer" 2>&1 {printer}>&-
} 2>/dev/null || status=$?
elapsed=$((SECONDS - started))

# timeout exits 124 when it stopped the script with TERM, and 137 (128 +
# KILL) when it had to kill it. A script that exits with either itself
# before its time is up failed, as with any other status.
timed_out=false
if { [ "$status" -eq 124 ] || [ "$status" -eq 137 ]; } && [ "$elapsed" -ge "$seconds" ]; then
  timed_out=true
fi

# timeout's KILL reaches the script alone (Ubuntu's timeout, uutils', kills
# no more), so what the script started and that outlived TERM is killed
# here: at once after a KILL, which came ten seconds after TERM, or when
# those ten seconds are up.
if [ "$timed_out" = true ]; then
  group="$(cat "$group_file")"
  if [ "$status" -eq 137 ]; then
    kill -KILL -- "-$group" 2>/dev/null || true
  else
    kill_group_later "$group" $((KILL_AFTER_SECONDS * 10))
  fi
fi

# A newline ends a last line the script left without one, so that the
# result below starts a line of its own (sed leaves out the blank line it
# makes otherwise). Then the prefixer ends once nothing holds the pipe:
# a moment for it to write the script's last lines, so that the result
# comes after them.
printf '\n' >&"$printer"
exec {printer}>&-
for _ in $(seq "$PRINTER_WAIT_TENTHS"); do
  if ! kill -0 "$printer_pid" 2>/dev/null; then
    break
  fi
  sleep 0.1
done

if [ "$status" -eq 0 ]; then
  log "setup script: done in ${elapsed}s"
  exit 0
fi

if [ "$timed_out" = true ]; then
  did_not_succeed "timed out after ${seconds}s and was stopped"
fi

did_not_succeed "failed with exit status $status after ${elapsed}s"
