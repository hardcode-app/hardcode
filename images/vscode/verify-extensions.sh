#!/usr/bin/env bash
# Checks that VS Code extensions come from publishers whose domain the
# Marketplace has verified; hardcode-sync-extensions runs it on every
# extension before installing it, with everything it pulls in, and again on
# whatever arrived with it:
#
#   hardcode-verify-extensions id...                       those extensions
#   hardcode-verify-extensions --with-dependencies id...   and what they pull in
#
# With --with-dependencies, the extensions' dependencies and pack members, as
# the Marketplace lists them for their latest release, are checked too, and
# theirs in turn, until nothing new comes up; a chain deeper than 16 levels
# is refused, not checked part of the way. What they pull in that ships
# inside the image's VS Code itself (vscode.git, vscode.yaml: never on the
# Marketplace) is left out: only the exact ids in VS Code's own folder of
# built-in extensions ($HARDCODE_VSCODE_BUILTIN_EXTENSIONS), not any
# vscode.* name.
#
# Exits 0 when every one is verified, or is a reviewed exception: a line of
# the profile's extension list ($HARDCODE_EXTENSIONS_WANTED) marked
# "unverified-ok", which comes from the catalogue's APPROVED_UNVERIFIED.
# Exits 1, naming them, when any isn't ("without a verified domain") or
# isn't on the Marketplace at all ("not found on the Marketplace"), and
# with curl's or jq's code when the Marketplace couldn't be asked.
set -euo pipefail

wanted_file="${HARDCODE_EXTENSIONS_WANTED:-/etc/hardcode/extensions/wanted}"
builtin_dir="${HARDCODE_VSCODE_BUILTIN_EXTENSIONS:-/usr/share/code/resources/app/extensions}"
gallery=https://marketplace.visualstudio.com/_apis/public/gallery/extensionquery

with_dependencies=false
if [ "${1:-}" = "--with-dependencies" ]; then
  with_dependencies=true
  shift
fi

if [ "$#" -eq 0 ]; then
  echo "nothing to verify"
  exit 0
fi
checked=("${@,,}")

# The reviewed exceptions, from the profile's list.
approved=()
if [ -f "$wanted_file" ]; then
  while read -r id approval _; do
    case "${id:-}" in '' | '#'*) continue ;; esac
    if [ "${approval:-}" = "unverified-ok" ]; then
      approved+=("${id,,}")
    fi
  done < "$wanted_file"
fi

# The extensions built into the image's VS Code, by id, one per line: each
# folder's manifest whose publisher is "vscode", the name VS Code keeps for
# its own. The others there (ms-vscode.js-debug) are on the Marketplace,
# and are checked like any other. Should a manifest not parse, jq stops
# there, and the built-ins it hasn't read yet count as missing: the safe
# way to be wrong.
builtin=""
shopt -s nullglob
builtin_manifests=("$builtin_dir"/*/package.json)
shopt -u nullglob
if [ "${#builtin_manifests[@]}" -gt 0 ]; then
  builtin="$(jq -r 'objects
    | select(.publisher == "vscode" and (.name | type) == "string")
    | "vscode.\(.name)" | ascii_downcase' "${builtin_manifests[@]}" 2>/dev/null || true)"
fi

# Ask the Marketplace about every extension at once: one criterion per id.
# Flags 529 are the versions (1) with their properties (16), the latest
# release only (512): where it lists what each one pulls in. Within time
# limits: a stalled answer is a failure, tried again later.
query='{filters: [{criteria: [$ARGS.positional[] | {filterType: 7, value: .}], pageSize: 1000}], flags: 529}'

# ask id...: the Marketplace's answer about those extensions.
ask() {
  jq -n "$query" --args "$@" \
    | curl -fsSL -X POST "$gallery" \
        --connect-timeout 10 \
        --max-time 30 \
        -H 'Content-Type: application/json' \
        -H 'Accept: application/json;api-version=3.0-preview.1' \
        --data-binary @-
}

# What the extensions in an answer pull in: every id their releases (one
# per platform) list as a dependency or a pack member, comma-separated,
# each without the spaces around it and lowercased.
pulled_in='[.results[0].extensions[].versions[]?.properties[]?
  | select(.key == "Microsoft.VisualStudio.Code.ExtensionDependencies"
      or .key == "Microsoft.VisualStudio.Code.ExtensionPack")
  | .value | split(",")[] | gsub("^\\s+|\\s+$"; "") | ascii_downcase | select(length > 0)]
  | unique | .[]'

result="$(ask "${checked[@]}")"

# Until nothing new comes up, asked again with what the answer pulls in, at
# most max_depth times. Extensions that pull in more, more levels deep than
# that, are refused rather than checked part of the way: whatever the
# checks didn't reach would be installed unchecked, and VS Code, which is
# running, would load it. What is built into VS Code is neither asked about
# nor followed: it isn't on the Marketplace, and pulls nothing in from it.
max_depth=16
if [ "$with_dependencies" = true ]; then
  depth=0
  while true; do
    mapfile -t new < <(
      comm -23 \
        <(jq -r "$pulled_in" <<<"$result" | sort -u) \
        <(printf '%s\n' "${checked[@]}" "$builtin" | sort -u)
    )
    if [ "${#new[@]}" -eq 0 ]; then
      break
    fi

    depth=$((depth + 1))
    if [ "$depth" -gt "$max_depth" ]; then
      echo "These extensions pull in others more than $max_depth levels deep, which weren't all checked: none are installed" >&2
      exit 1
    fi

    checked+=("${new[@]}")
    result="$(ask "${checked[@]}")"
  done
fi

# Every one asked about must be in the answer: one that isn't can't be
# checked, whether it was never published, was taken down or is built into
# some other VS Code than this one.
found="$(jq -r '(.results[0].extensions // [])[] | "\(.publisher.publisherName).\(.extensionName)" | ascii_downcase' <<<"$result")"
missing="$(comm -23 <(printf '%s\n' "${checked[@]}" | sort -u) <(printf '%s\n' "$found" | sort -u))"
if [ -n "$missing" ]; then
  echo "not found on the Marketplace: $(paste -sd ',' <<<"$missing" | sed 's/,/, /g')" >&2
  exit 1
fi

# The extensions whose publisher isn't domain-verified, less the approved exceptions.
unverified="$(jq -r '.results[0].extensions[]
  | select(.publisher.isDomainVerified | not)
  | ("\(.publisher.publisherName).\(.extensionName)" | ascii_downcase) as $id
  | select($id | IN($ARGS.positional[]) | not)
  | "\($id) (\(.publisher.displayName))"' --args "${approved[@]}" <<<"$result")"

if [ -n "$unverified" ]; then
  printf 'Extensions from publishers without a verified domain:\n%s\n' "$unverified" >&2
  exit 1
fi

count="$(printf '%s\n' "${checked[@]}" | sort -u | grep -c .)"
echo "Verified $count extensions; unverified publishers only where approved: ${approved[*]:-none}"
