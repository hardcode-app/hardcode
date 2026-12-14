"""
Cleaning up the Docker daemon's unused images and build cache.

Nothing else removes them, so the daemon's volume fills up over time.
Every hour, the Docker daemon beside the VS Code container removes the
images no container uses (running or stopped) and the build cache, each
unused for longer than a number of hours: 24 unless the profile says
otherwise, 0 for never. Never containers, volumes or networks. The one
surprise: an image built (or pulled) more than that long ago that no
container uses goes, and a later ``docker run`` pulls it, or it is built,
again.

On Compose it is ``DOCKER_PRUNE_HOURS`` in the profile's ``.env``, which
compose.yaml hands the Docker daemon's wrapper (``SCRIPT``); on
Kubernetes, the chart's ``profileDefaults.docker.pruneHours`` and a
Profile's own ``spec.docker.pruneHours``, with which the operator runs the
same script. The hours are read here for both: the command's, the admin's
and the operator's.
"""

from __future__ import annotations

from typing import Any, Optional

# The .env key compose.yaml hands the Docker daemon's wrapper.
ENV_KEY = "DOCKER_PRUNE_HOURS"

# No cleaning up, and the word that asks for it.
OFF = 0
OFF_WORD = "off"

# The most hours: a year. Docker reads the filter's hours as a duration,
# which has a ceiling of its own, and a longer wait is as good as never.
MAX_HOURS = 8760

RULE = f"a whole number of hours from 1 to {MAX_HOURS}, or {OFF_WORD} (0)"

# The Docker daemon's entrypoint, on Compose and on Kubernetes alike: $1 is
# the hours, 0 for none. A loop starts in the background, and the image's
# own entrypoint then takes this shell's place, so the daemon runs and is
# watched exactly as without it. Every hour, docker image prune --all
# removes the images no container uses, running or stopped, and docker
# builder prune --all the build cache, each older than that many hours
# (an image's age is from when it was pulled or built, the cache's from
# when it was last used). The CLI is given the daemon's socket: the
# container's DOCKER_HOST is unset, and the CLI's default isn't the
# rootless daemon's. Each run is logged with what docker said, a failure
# too, on stderr.
#
# compose.yaml carries the same text, each $ written $$ as Compose wants
# it (cli/tests check that the two agree).
SCRIPT = r"""hours="$1"
case "$hours" in
  ''|*[!0-9]*)
    echo "[prune] off: '$hours' isn't a whole number of hours" >&2
    hours=0
    ;;
esac
prune() {
  if output="$(DOCKER_HOST=unix:///run/user/1000/docker.sock docker "$1" prune --all --force --filter "until=${hours}h" 2>&1)"; then
    echo "[prune] $2 unused for $hours hours removed: $(printf '%s\n' "$output" | tail -n 1 | tr -s '\t ' ' ')"
  else
    echo "[prune] $2: failed: $output" >&2
  fi
}
if [ "$hours" -gt 0 ]; then
  (
    while sleep 3600; do
      prune image images
      prune builder "build cache"
    done
  ) &
fi
exec dockerd-entrypoint.sh
"""


class PruneError(ValueError):
    """
    Not a number of hours to clean up after.
    """


def hours_value(value: Any) -> Optional[int]:
    """
    *value* as a number of hours to clean up after, from a ``.env``'s text
    or a JSON number: 0 (off) to ``MAX_HOURS``. ``None`` for anything else,
    an empty value and ``None`` included. JSON has one kind of number, so
    24.0 is 24; a bool is no number of hours.
    """
    if isinstance(value, bool):
        return None

    if isinstance(value, str):
        text = value.strip()
        value = int(text) if text.isdigit() else None

    if not isinstance(value, (int, float)) or not float(value).is_integer():
        return None

    hours = int(value)
    if not OFF <= hours <= MAX_HOURS:
        return None

    return hours


def check_hours(text: str) -> int:
    """
    The hours asked for as *text*: ``off`` (or 0) is ``OFF``, else a whole
    number from 1 to ``MAX_HOURS``. An error for anything else.
    """
    asked = text.strip()
    if asked.lower() == OFF_WORD:
        return OFF

    hours = hours_value(asked)
    if hours is None:
        raise PruneError(f"'{text}' isn't {RULE}")

    return hours


def words(hours: int) -> str:
    """
    The setting as people read it, the same words in the command, the app
    and the admin.
    """
    if hours == OFF:
        return "Unused Docker images and build cache are kept"

    unit = "hour" if hours == 1 else "hours"
    return f"Clean up unused Docker images and build cache after {hours} {unit}"


def state(env: dict[str, str], defaults: dict[str, str]) -> dict:
    """
    The profile's setting, for ``hardcode docker prune`` and the app:
    ``hours`` (0 for off) as the Docker daemon takes it, the ``default``,
    the most hours the command takes (``max``), and it in ``words``.

    As the daemon takes it: unset or empty is compose.yaml's default (its
    ``${NAME:-default}``), a number is that many hours, and anything else,
    written by hand, is off, as the daemon's wrapper says in its log.
    """
    default = hours_value(defaults.get(ENV_KEY, "")) or OFF
    text = env.get(ENV_KEY, "").strip()

    if not text:
        hours = default
    elif text.isdigit():
        hours = int(text)
    else:
        hours = OFF

    return {"hours": hours, "default": default, "max": MAX_HOURS, "words": words(hours)}
