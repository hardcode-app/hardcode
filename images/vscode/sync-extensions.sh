#!/usr/bin/env bash
# Keeps the VS Code extensions in the home volume in step with the profile's
# list: the extensions every VS Code container has, those of the profile's
# languages and tools, and its own. The list is mounted read-only at
# $HARDCODE_EXTENSIONS_WANTED (on Compose, profiles/<name>/vscode-extensions.txt;
# on Kubernetes, a ConfigMap) and rewritten whenever the profile changes.
#
#   hardcode-sync-extensions           bring the extensions in step once
#   hardcode-sync-extensions --watch   and again whenever the list changes (the
#                                      entrypoint runs this in the background,
#                                      while VS Code is already up)
#
# What is wanted and missing is installed, one extension at a time, each
# held with what it pulls in to the rule that publishers must have a domain
# the Marketplace has verified (hardcode-verify-extensions). One that fails
# the rule is removed again and remembered as refused, so it isn't fetched
# again. One that couldn't be installed or checked is logged with why, once
# for each reason it fails with, and, watching, tried again a minute later,
# then after 2, 4, 8 minutes and so on, never more than an hour apart; a
# change of the list tries it again at once, and starts the waits over.
# What this script installed before (its record, with dependencies and pack
# members) and nobody wants now is removed. Extensions installed by hand in
# VS Code are never touched.
#
# How far it has got is written to ~/.vscode-server/.hardcode-extensions-status.json,
# which `hardcode extensions` and the app read, and logged as one line per
# step, which the Kubernetes admin reads.
set -uo pipefail

wanted_file="${HARDCODE_EXTENSIONS_WANTED:-/etc/hardcode/extensions/wanted}"
poll_seconds="${HARDCODE_EXTENSIONS_POLL:-3}"
retry_seconds="${HARDCODE_EXTENSIONS_RETRY:-60}"
retry_max_seconds="${HARDCODE_EXTENSIONS_RETRY_MAX:-3600}"

state_dir="$HOME/.vscode-server"
extensions_dir="$state_dir/extensions"
record="$state_dir/.hardcode-extensions"
refused_file="$state_dir/.hardcode-extensions-refused"
status_file="$state_dir/.hardcode-extensions-status.json"
code_cli=(code --user-data-dir /tmp/vscode-cli --extensions-dir "$extensions_dir")

# A Marketplace extension id, lower case: publisher.name.
id_pattern='^[a-z0-9][a-z0-9-]*\.[a-z0-9][a-z0-9-]*$'

# The extensions that couldn't be installed or checked, kept from one pass
# to the next while watching: why each one failed last (what was logged),
# when it is tried again (seconds since the epoch), and how long it waits
# after its next failure.
declare -A failed_reason=()
declare -A retry_at=()
declare -A retry_wait=()

# What install_one says of the extension it was given: "ok", "refused"
# (the publisher rule turned it away) or "failed", and, when it failed,
# why, on one line.
outcome=""
reason=""

# log <message>: on stderr, which the container's log shows.
log() {
  printf '[vscode] %s\n' "$*" >&2
}

# lines <text>: the non-empty lines of a newline-separated set, sorted.
lines() {
  printf '%s\n' "$1" | grep . | sort -u || true
}

# count <text>: how many non-empty lines.
count() {
  lines "$1" | grep -c . || true
}

# read_wanted: the ids on the list, one per line, sorted. Fails while the list
# is missing, or caught half-written (it ends with "# end" once complete).
read_wanted() {
  local text

  [ -f "$wanted_file" ] || return 1
  text="$(cat "$wanted_file")" || return 1
  [ "$(printf '%s\n' "$text" | tail -n 1)" = "# end" ] || return 1

  printf '%s\n' "$text" | grep -v '^#' | awk '{ print tolower($1) }' | grep -E "$id_pattern" | sort -u || true
}

# list_installed: the installed extensions, one id per line, sorted.
list_installed() {
  "${code_cli[@]}" --list-extensions 2>/dev/null | tr '[:upper:]' '[:lower:]' | sort -u
}

# closure <id>...: the ids and everything they need (dependencies, the
# members of a pack), from the installed extensions' manifests, sorted.
closure() {
  local known

  [ "$#" -gt 0 ] || return 0

  known="$(
    for manifest in "$extensions_dir"/*/package.json; do
      [ -f "$manifest" ] || continue
      jq -c '{
        id: ("\(.publisher).\(.name)" | ascii_downcase),
        needs: (((.extensionDependencies // []) + (.extensionPack // [])) | map(ascii_downcase))
      }' "$manifest" 2>/dev/null
    done | jq -s '.'
  )"

  # Grow the set by what its members need until it stops growing.
  jq -rn --argjson known "$known" '
    ($known | map({(.id): .needs}) | add // {}) as $needs
    | def grow: . as $ids
        | ($ids + [$ids[] | ($needs[.] // [])[]] | unique) as $more
        | if $more == $ids then $ids else ($more | grow) end;
    [$ARGS.positional[] | ascii_downcase] | unique | grow | .[]
  ' --args "$@"
}

# write_status <state> <total> <installed> <pending> <refused> <failed>: the
# status file, the last four as newline-separated sets, with why each failed
# one failed (failed_reason) by its id.
write_status() {
  local temporary="$status_file.tmp"
  local reasons="" id

  # One "id<tab>reason" line each: a reason has no tabs or line breaks.
  while read -r id; do
    [ -n "$id" ] || continue
    reasons+="$id"$'\t'"${failed_reason[$id]:-}"$'\n'
  done <<<"$6"

  mkdir -p "$state_dir"
  jq -n \
    --arg state "$1" \
    --argjson total "$2" \
    --argjson installed "$3" \
    --arg pending "$4" \
    --arg refused "$5" \
    --arg failed "$6" \
    --arg reasons "$reasons" \
    --arg updated "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '{
      state: $state,
      total: $total,
      installed: $installed,
      pending: ($pending | split("\n") | map(select(. != ""))),
      refused: ($refused | split("\n") | map(select(. != ""))),
      failed: ($failed | split("\n") | map(select(. != ""))),
      reasons: ($reasons | split("\n") | map(select(. != "") | split("\t") | {(.[0]): .[1]}) | add // {}),
      updated: $updated
    }' > "$temporary" && mv "$temporary" "$status_file"
}

# reason_from <output> <who>: why something failed, on one line, from what
# it printed: its last meaningful line, or two when the last doesn't merely
# repeat the one before ("Error while installing extensions: connect
# ECONNREFUSED", then "connect ECONNREFUSED"). Left out: blank lines, VS
# Code's own framing ("Installing extensions...", "Failed Installing
# Extensions: x"), Node's warnings ("(node:12) [DEP0169] ...", "(Use `code
# --trace-deprecation ...`") and stack frames ("at f (file.js:1:2)"),
# colours, and every other control character, which would reach the
# terminals and pages that show it. At most 300 characters. When nothing
# is left, that <who> failed without saying why.
reason_from() {
  local text

  text="$(printf '%s' "$1" | jq -Rrs '
    split("\n")
    | map(gsub("\u001b\\[[0-9;?]*[A-Za-z]"; "") | gsub("\\p{Cc}"; " ") | gsub("^\\s+|\\s+$"; ""))
    | map(select(length > 0))
    | map(select(test("^(Installing extension|Failed Installing Extensions:|\\(node:[0-9]+\\) |\\(Use `|at )") | not))
    | .[-2:]
    | . as $tail
    | if length == 2 and ($tail[0] | contains($tail[1])) then $tail[:1] else $tail end
    | join(" ")
    | .[0:300]
  ' 2>/dev/null)"

  if [ -z "$text" ]; then
    text="$2 failed without saying why"
  fi
  printf '%s\n' "$text"
}

# install_one <id>: check its publisher, install it, then check what
# arrived with it. Sets outcome to "ok", "refused" (the publisher rule
# turned it away) or "failed", and reason to why it failed: what the check
# said, or VS Code's installer.
#
# VS Code is running and picks up what lands in its extensions folder, so
# the extension is checked before it is installed, with everything the
# Marketplace says it pulls in (dependencies, a pack's members): one from a
# publisher without a verified domain never gets there. What arrives is
# checked again, the extension included, in case the package pulls in more
# than the Marketplace listed; then the whole set goes if any of it fails,
# and so does whatever an install that failed part of the way left behind.
install_one() {
  local id="$1" before report extension installed output checked
  local -a arrived

  outcome=failed
  reason=""

  if ! report="$(hardcode-verify-extensions --with-dependencies "$id" 2>&1)"; then
    if grep -q "without a verified domain" <<<"$report"; then
      outcome=refused
    else
      reason="$(reason_from "$report" "the publisher check")"
    fi
    return 0
  fi

  before="$(list_installed)"
  installed=true
  output="$("${code_cli[@]}" --install-extension "$id" 2>&1)" || installed=false

  # What arrived, whether the install finished or not: VS Code puts an
  # extension's dependencies in place first, and can fail after some of
  # them. What was there before isn't counted, so it is never removed.
  mapfile -t arrived < <(comm -13 <(printf '%s\n' "$before") <(list_installed))

  report=""
  checked=true
  if [ "${#arrived[@]}" -gt 0 ]; then
    report="$(hardcode-verify-extensions "${arrived[@]}" 2>&1)" || checked=false
  fi

  if [ "$checked" = true ] && [ "$installed" = true ]; then
    outcome=ok
    return 0
  fi

  # Not verified, not checkable now, or left behind by an install that
  # failed (and is tried again whole): either way none of it stays.
  for extension in "${arrived[@]}"; do
    "${code_cli[@]}" --uninstall-extension "$extension" >/dev/null 2>&1 || true
  done

  # Why: the publisher rule first, as that is never tried again; then the
  # install, when it failed; else what the check of what arrived said.
  if [ "$checked" = false ] && grep -q "without a verified domain" <<<"$report"; then
    outcome=refused
  elif [ "$installed" = false ]; then
    reason="$(reason_from "$output" "VS Code's installer")"
  else
    reason="$(reason_from "$report" "the publisher check")"
  fi
}

# note_failure <id> <reason>: remember that <id> couldn't be installed or
# checked, and why. The reason is logged the first time, and again only
# when it changes. It is tried again after retry_seconds, then after twice
# as long each time it fails again, up to retry_max_seconds.
note_failure() {
  local id="$1" why="$2" wait

  if [ "${failed_reason[$id]:-}" != "$why" ]; then
    log "WARNING: VS Code extension $id couldn't be installed or checked: $why"
    failed_reason[$id]="$why"
  fi

  wait="${retry_wait[$id]:-$retry_seconds}"
  retry_at[$id]=$(($(date +%s) + wait))

  wait=$((wait * 2))
  if [ "$wait" -gt "$retry_max_seconds" ]; then
    wait="$retry_max_seconds"
  fi
  retry_wait[$id]="$wait"
}

# retry_due: whether an extension that failed is due to be tried again.
retry_due() {
  local now id

  if [ "${#retry_at[@]}" -eq 0 ]; then
    return 1
  fi

  now="$(date +%s)"
  for id in "${!retry_at[@]}"; do
    if [ "${retry_at[$id]}" -le "$now" ]; then
      return 0
    fi
  done

  return 1
}

# sync_once: one pass. Returns 2 when something failed and should be tried
# again, 1 when there is no complete list to go by, 0 otherwise.
#
# What failed before and still waits for its next try (retry_at) isn't
# tried this pass: it stays failed, with the reason it failed with.
sync_once() {
  local want refused failed waiting installed missing due total in_place pending keep id now summary
  local -a keep_ids

  want="$(read_wanted)" || return 1

  # Refusals are kept only for what is still wanted, and not tried again.
  refused=""
  if [ -s "$refused_file" ]; then
    refused="$(comm -12 <(sort -u "$refused_file") <(lines "$want"))"
  fi
  want="$(comm -23 <(lines "$want") <(lines "$refused"))"

  installed="$(list_installed)"
  missing="$(comm -23 <(lines "$want") <(lines "$installed"))"
  total="$(count "$want")"

  now="$(date +%s)"
  waiting=""
  while read -r id; do
    [ -n "$id" ] || continue
    if [ "${retry_at[$id]:-0}" -gt "$now" ]; then
      waiting+="$id"$'\n'
    fi
  done <<<"$missing"
  waiting="$(lines "$waiting")"
  due="$(comm -23 <(lines "$missing") <(lines "$waiting"))"
  failed="$waiting"

  if [ -n "$due" ]; then
    pending="$due"
    in_place=$((total - $(count "$missing")))
    log "extensions: $in_place of $total installed, installing $(count "$due")"
    write_status installing "$total" "$in_place" "$pending" "$refused" "$failed"

    while read -r id; do
      [ -n "$id" ] || continue

      install_one "$id"
      case "$outcome" in
        ok)
          log "installed VS Code extension $id"
          in_place=$((in_place + 1))
          ;;
        refused)
          log "WARNING: VS Code extension $id refused: its publisher, or one it pulls in, has no verified domain"
          refused="$(lines "$refused"$'\n'"$id")"
          ;;
        *)
          note_failure "$id" "$reason"
          failed="$(lines "$failed"$'\n'"$id")"
          ;;
      esac

      pending="$(comm -23 <(lines "$pending") <(printf '%s\n' "$id"))"
      write_status installing "$total" "$in_place" "$pending" "$refused" "$failed"
    done <<<"$due"
  fi

  printf '%s\n' "$refused" | grep . > "$refused_file" || : > "$refused_file"

  # What doesn't fail any more (installed, refused, or not wanted now) is
  # forgotten: should it fail again, that is logged again, and it waits
  # from the start.
  for id in "${!failed_reason[@]}"; do
    if ! grep -qxF "$id" <<<"$failed"; then
      unset "failed_reason[$id]" "retry_at[$id]" "retry_wait[$id]"
    fi
  done

  # The installing is over: say so now, not after the tidying up below.
  installed="$(list_installed)"
  in_place="$(comm -12 <(lines "$want") <(lines "$installed") | grep -c . || true)"
  write_status done "$total" "$in_place" "" "$refused" "$failed"

  # What the wanted extensions are, with everything they need: what this
  # script answers for. Whatever it answered for before and nobody wants now
  # goes.
  mapfile -t keep_ids < <(comm -12 <(lines "$want") <(lines "$installed"))
  keep="$(closure "${keep_ids[@]}")"

  if [ -s "$record" ]; then
    while read -r id; do
      [ -n "$id" ] || continue
      grep -qxF "$id" <<<"$installed" || continue

      log "removing VS Code extension $id (not wanted by the profile any more)"
      "${code_cli[@]}" --uninstall-extension "$id" >/dev/null 2>&1 || log "WARNING: could not remove $id"
    done < <(comm -23 <(sort -u "$record") <(lines "$keep"))
  fi
  lines "$keep" > "$record"

  # "extensions: 10 of 12 installed", then ", 1 refused" and ", 2 to try
  # again (a.b, c.d)" when there are any: the admin reads this line.
  summary="extensions: $in_place of $total installed"
  if [ -n "$refused" ]; then
    summary+=", $(count "$refused") refused"
  fi
  if [ -n "$failed" ]; then
    summary+=", $(count "$failed") to try again ($(lines "$failed" | paste -sd ',' | sed 's/,/, /g'))"
  fi
  log "$summary"

  rm -rf /tmp/vscode-cli
  [ -z "$failed" ] || return 2
}

# fingerprint: what the list says now, to notice when it changes.
fingerprint() {
  cksum < "$wanted_file" 2>/dev/null || echo missing
}

if [ "${1:-}" != "--watch" ]; then
  sync_once
  result=$?
  [ "$result" -ne 1 ] || log "WARNING: no complete extension list at $wanted_file"
  exit 0
fi

# Watch: a pass now, then one whenever the list changes, and one whenever
# an extension that failed is due to be tried again. A failed pass never
# stops the watching.
seen=""
while true; do
  current="$(fingerprint)"

  if [ "$current" != "$seen" ]; then
    # A changed list: what failed is tried again now, and should it fail
    # again, waits from the start.
    retry_at=()
    retry_wait=()

    sync_once
    if [ "$?" -ne 1 ]; then
      seen="$current"
    fi
  elif retry_due; then
    sync_once
  fi

  sleep "$poll_seconds"
done
