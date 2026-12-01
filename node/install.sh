#!/usr/bin/env bash
# install.sh — entrypoint of a bundle; watch-install.sh runs it from the root of
# the extracted archive.
#
#   bash install.sh [--dry-run]
#
#   1. checks: checksums, the bundle is for THIS node, and a bundle of selected
#      apps only updates apps that are already here;
#   2. puts Flatcar's own updates in the state node.yml asks for: off (the
#      default), or on with flatcar_updates.automatic;
#   3. lib/update-app.sh — the apps, without a reboot;
#   4. mode os: lib/update-os.sh to the inactive partition, then reboot.
#
# An app bundle never reboots the node. With automatic updates on, locksmithd
# is stopped for the length of the install, so a staged Flatcar update cannot
# reboot the node halfway through it. Everything is logged to
# /var/log/install.log as well as to stdout.
#
# ROOT (default empty) prefixes every path on the node, for tests.
set -euo pipefail

BUNDLE_DIR="$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" &> /dev/null && pwd )"
ROOT="${ROOT:-}"
LOG="${ROOT}/var/log/install.log"
STATE="${ROOT}/var/lib/flatcar-builder"

DRY_RUN=0
for arg in "$@"; do
  case "${arg}" in
    --dry-run) DRY_RUN=1 ;;
    *) echo "usage: install.sh [--dry-run]" >&2; exit 2 ;;
  esac
done

mkdir -p "$(dirname "${LOG}")"
exec > >(tee -a "${LOG}") 2>&1

log()  { printf '%s [install] %s\n' "$(date -u +'%Y-%m-%dT%H:%M:%SZ')" "$*"; }
fail() { log "ERROR: $*"; exit 1; }

# shellcheck source=/dev/null
. "${BUNDLE_DIR}/bundle.env"
log "bundle ${BUNDLE}: node ${NODE}, mode ${MODE}$( [[ "${PARTIAL}" == 1 ]] && echo ", apps ${APPS}" )"

# flatcar_updates.automatic of this node. bundle.env carries it only when it is
# on, so a missing variable is off. Exported for lib/disable-auto-updates.sh
# and lib/update-os.sh.
AUTO_UPDATES=0
[[ "${FLATCAR_AUTO_UPDATES:-0}" == 1 ]] && AUTO_UPDATES=1
export FLATCAR_AUTO_UPDATES="${AUTO_UPDATES}"
export FLATCAR_REBOOT_WINDOW_START="${FLATCAR_REBOOT_WINDOW_START:-}"
export FLATCAR_REBOOT_WINDOW_LENGTH="${FLATCAR_REBOOT_WINDOW_LENGTH:-}"

# 1. Checks, before anything changes.
( cd "${BUNDLE_DIR}" && sha256sum --quiet -c checksums.sha256 ) \
  || fail "the bundle does not match its checksums; nothing was changed"

if [[ -f "${ROOT}/etc/flatcar-builder/node.env" ]]; then
  # shellcheck source=/dev/null
  here="$(set -a; . "${ROOT}/etc/flatcar-builder/node.env"; printf '%s' "${NODE_NAME:-}")"
  [[ "${here}" == "${NODE}" ]] || fail "this bundle is for node ${NODE}, this is ${here:-an unnamed node}; nothing was changed"
else
  log "WARNING: ${ROOT}/etc/flatcar-builder/node.env is missing; cannot confirm this is node ${NODE}"
fi

if [[ "${PARTIAL}" == 1 ]]; then
  for app in ${APPS}; do
    [[ -f "${STATE}/apps/${app}.json" ]] \
      || fail "app ${app} is not installed on this node — a new app comes with a full app bundle; nothing was changed"
  done
fi

# newer A B: version A is higher than version B.
newer() { [[ "$1" != "$2" && "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -n 1)" == "$1" ]]; }

need_os=0
if [[ "${MODE}" == "os" ]]; then
  current="$(sed -n 's/^VERSION_ID=//p' "${ROOT}/etc/os-release" 2>/dev/null | tr -d '"' || true)"
  if [[ -n "${current}" && "${current}" == "${TARGET_FLATCAR_VERSION}" ]]; then
    log "Flatcar is already at ${current}; no OS update"
  elif [[ "${AUTO_UPDATES}" -eq 1 && -n "${current}" ]] && ! newer "${TARGET_FLATCAR_VERSION}" "${current}"; then
    # A node that follows its channel is usually AHEAD of flatcar.version in
    # deployment.yml, which is then only the version it was installed with.
    # Writing the older one would be a downgrade nobody asked for.
    log "Flatcar ${current} is newer than ${TARGET_FLATCAR_VERSION}; no OS update (automatic updates are on)"
  else
    log "Flatcar ${current:-(unknown)} -> ${TARGET_FLATCAR_VERSION}"
    need_os=1
  fi
fi

if [[ "${DRY_RUN}" -eq 1 ]]; then
  if [[ "${AUTO_UPDATES}" -eq 1 ]]; then
    policy="hold locksmithd, leave automatic Flatcar updates on"
  else
    policy="disable automatic updates"
  fi
  log "DRY RUN: would ${policy}, run lib/update-app.sh$( [[ ${need_os} -eq 1 ]] && echo ' --no-up, lib/update-os.sh and reboot' )"
  exit 0
fi

# With automatic updates on, no reboot by locksmithd until this install is
# done: a staged update would otherwise reboot the node halfway through it. The
# trap starts it again however this script ends, a failed install included; the
# update stays staged and is applied right after. An OS update below clears the
# trap, because it reboots by itself.
if [[ "${AUTO_UPDATES}" -eq 1 ]]; then
  systemctl stop locksmithd.service >/dev/null 2>&1 || true
  export FLATCAR_HOLD_REBOOTS=1
  release_reboots() {
    systemctl start locksmithd.service >/dev/null 2>&1 || true
    log "locksmithd started again"
  }
  trap release_reboots EXIT
  log "locksmithd stopped until this install is done"
fi

# 2. The update policy. Advisory: its exit code says whether the update units
# are as configured, which is worth a line but not worth stopping the update for.
if bash "${BUNDLE_DIR}/lib/disable-auto-updates.sh" >/dev/null 2>&1; then
  if [[ "${AUTO_UPDATES}" -eq 1 ]]; then
    log "automatic Flatcar updates are on, as configured"
  else
    log "no automatic OS update or update-triggered reboot is active"
  fi
elif [[ "${AUTO_UPDATES}" -eq 1 ]]; then
  log "WARNING: automatic Flatcar updates are configured on, but the update units are not in that state; run lib/disable-auto-updates.sh --verify-only"
else
  log "WARNING: an automatic update mechanism is still reachable; run lib/disable-auto-updates.sh --verify-only"
fi

# 3. Apps. With an OS update to follow, nothing is brought up: the reboot does
# that from the new files, and starting containers first is work undone seconds
# later.
up_args=()
[[ "${need_os}" -eq 1 ]] && up_args=(--no-up)
bash "${BUNDLE_DIR}/lib/update-app.sh" "${up_args[@]}" || fail "the app update failed (see above)"
mkdir -p "${STATE}"
cp "${BUNDLE_DIR}/MANIFEST.json" "${STATE}/last-bundle.json"

# 4. OS, then reboot into it.
if [[ "${need_os}" -eq 1 ]]; then
  bash "${BUNDLE_DIR}/lib/update-os.sh" || fail "the OS update failed; the node keeps running ${current:-its current version}"
  log "rebooting into ${TARGET_FLATCAR_VERSION}"
  trap - EXIT
  sync
  systemctl reboot
fi

log "done"
