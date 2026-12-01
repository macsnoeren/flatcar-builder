#!/usr/bin/env bash
# Put Flatcar's own update machinery in the state node.yml asks for, and report
# what is left.
#
# Two states, chosen per node with flatcar_updates.automatic in node.yml:
#
#   off (the default)  the node never updates itself: the OS changes only when a
#                      bundle says so (install.sh -> lib/update-os.sh). Every
#                      automatic update and update-triggered reboot is masked.
#   on                 Flatcar's update-engine and locksmithd are left to do what
#                      they do out of the box: follow the channel, and reboot as
#                      soon as an update is staged (or inside the reboot window,
#                      if node.yml sets one). systemd-sysupdate stays masked.
#
# Ignition applies the same state at first boot; install.sh runs this in every
# bundle, a bundle of selected apps too, so a running node converges on its
# setting and is switched between the two by any bundle. It is idempotent and
# touches nothing outside the update machinery.
#
# The setting comes from FLATCAR_AUTO_UPDATES (1 = on, anything else or unset =
# off) and FLATCAR_REBOOT_WINDOW_START / _LENGTH. install.sh exports them from
# bundle.env; run by hand from an extracted bundle, this reads ../bundle.env
# itself, so the answer is the one that bundle was built with.
#
# FLATCAR_HOLD_REBOOTS=1 (set by install.sh while a bundle installs) leaves
# locksmithd stopped in the "on" state; install.sh starts it when it is done.
#
# ROOT (default empty) prefixes the configuration path, for tests.
#
#   sudo bash disable-auto-updates.sh              apply, then verify
#   sudo bash disable-auto-updates.sh --verify-only  report only, change nothing
#
# Exit code 0 means the update units are in the configured state: in "off",
# no automatic update or update-triggered reboot mechanism is active.
set -euo pipefail

VERIFY_ONLY=0
if [[ "${1:-}" == "--verify-only" ]]; then VERIFY_ONLY=1; fi

BUNDLE_DIR="$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )/.." &> /dev/null && pwd )"
if [[ -z "${FLATCAR_AUTO_UPDATES+x}" && -f "${BUNDLE_DIR}/bundle.env" ]]; then
  # shellcheck source=/dev/null
  . "${BUNDLE_DIR}/bundle.env"
fi
AUTO=0
if [[ "${FLATCAR_AUTO_UPDATES:-0}" == 1 ]]; then AUTO=1; fi
WINDOW_START="${FLATCAR_REBOOT_WINDOW_START:-}"
WINDOW_LENGTH="${FLATCAR_REBOOT_WINDOW_LENGTH:-}"

# Flatcar carries two independent update paths:
#   update-engine        downloads a payload onto the inactive partition
#   locksmithd           reboots the node into it
#   systemd-sysupdate    the same for the newer sysext-based path; its timer is
#   systemd-sysupdate-reboot   enabled by default from Flatcar 4515 onwards
# Nothing else is in these lists, and nothing else is modified. The same split
# is builder/butane.py: MASKED_UNITS / AUTO_UPDATE_UNITS; keep them alike.
AUTO_UNITS=(
  update-engine.service
  locksmithd.service
)
SYSUPDATE_UNITS=(
  systemd-sysupdate.service
  systemd-sysupdate.timer
  systemd-sysupdate-reboot.service
  systemd-sysupdate-reboot.timer
)
UNITS=("${AUTO_UNITS[@]}" "${SYSUPDATE_UNITS[@]}")
if [[ "${AUTO}" -eq 1 ]]; then
  MASK=("${SYSUPDATE_UNITS[@]}")
else
  MASK=("${UNITS[@]}")
fi

CONF="${ROOT:-}/etc/flatcar/update.conf"

if [[ "${VERIFY_ONLY}" -eq 0 ]]; then
  [[ "${EUID}" -eq 0 || -n "${ROOT:-}" ]] || { echo "Run as root: sudo bash $0" >&2; exit 2; }

  mkdir -p "$(dirname "${CONF}")"
  touch "${CONF}"
  before="$(cat "${CONF}")"
  # Every line this script owns goes first, whichever state it came from, so
  # switching between the two ends in the same file as a fresh node. GROUP=
  # stays: it is the channel from deployment.yml, which the full bundle and
  # the ignition write.
  sed -i '/^SERVER=/d; /^REBOOT_STRATEGY=/d; /^LOCKSMITHD_REBOOT_WINDOW_START=/d; /^LOCKSMITHD_REBOOT_WINDOW_LENGTH=/d' "${CONF}"
  if [[ "${AUTO}" -eq 0 ]]; then
    # SERVER=disabled is the value update-engine reads as "no update server".
    # flatcar-update strips the line while it applies an approved payload and
    # restores it afterwards, so the deliberate update path keeps working.
    printf 'SERVER=disabled\nREBOOT_STRATEGY=off\n' >> "${CONF}"
    echo "[+] ${CONF}: SERVER=disabled, REBOOT_STRATEGY=off"
  else
    # No SERVER= and no REBOOT_STRATEGY=: Flatcar's defaults from
    # /usr/share/flatcar/update.conf apply. The same lines as
    # builder/rootfs.py: update_conf writes for a full bundle.
    if [[ -n "${WINDOW_START}" && -n "${WINDOW_LENGTH}" ]]; then
      printf 'LOCKSMITHD_REBOOT_WINDOW_START=%s\nLOCKSMITHD_REBOOT_WINDOW_LENGTH=%s\n' \
        "${WINDOW_START}" "${WINDOW_LENGTH}" >> "${CONF}"
      echo "[+] ${CONF}: Flatcar's update server and reboot strategy, reboot window ${WINDOW_START} for ${WINDOW_LENGTH}"
    else
      echo "[+] ${CONF}: Flatcar's update server and reboot strategy, no reboot window"
    fi
  fi
  changed=0
  [[ "$(cat "${CONF}")" == "${before}" ]] || changed=1

  # Masking is the only reliable switch here: these units are enabled from
  # /usr, where systemctl disable cannot remove the enablement symlink. A mask
  # is a symlink to /dev/null under /etc/systemd/system and survives a reboot.
  # Masking a unit the image does not carry is harmless.
  for unit in "${MASK[@]}"; do
    systemctl stop "${unit}" >/dev/null 2>&1 || true
    systemctl disable "${unit}" >/dev/null 2>&1 || true
    systemctl mask "${unit}" >/dev/null 2>&1 || true
    systemctl reset-failed "${unit}" >/dev/null 2>&1 || true
    echo "[+] masked ${unit}"
  done

  if [[ "${AUTO}" -eq 1 ]]; then
    # Unmask is what switches a node that was installed with the option off;
    # enable is a no-op where /usr already enables the unit, and harmless where
    # it cannot (no [Install] section). Then they run now, not only after the
    # next reboot: an app bundle never reboots, and "on" should mean on.
    for unit in "${AUTO_UNITS[@]}"; do
      systemctl unmask "${unit}" >/dev/null 2>&1 || true
    done
    systemctl daemon-reload
    for unit in "${AUTO_UNITS[@]}"; do
      systemctl enable "${unit}" >/dev/null 2>&1 || true
      if [[ "${unit}" == locksmithd.service && "${FLATCAR_HOLD_REBOOTS:-0}" == 1 ]]; then
        # install.sh holds reboots until the bundle is in; it starts locksmithd
        # (with the new update.conf) when it is done.
        systemctl stop "${unit}" >/dev/null 2>&1 || true
        echo "[+] unmasked ${unit} (held until the install is done)"
        continue
      fi
      # Both read update.conf when they start: a changed file needs a restart.
      if [[ "${changed}" -eq 1 ]]; then
        systemctl restart "${unit}" >/dev/null 2>&1 || true
      else
        systemctl start "${unit}" >/dev/null 2>&1 || true
      fi
      echo "[+] unmasked ${unit}"
    done
  else
    systemctl daemon-reload
  fi
fi

echo
if [[ "${AUTO}" -eq 1 ]]; then
  echo "[=] State of the update units (automatic Flatcar updates: on)"
else
  echo "[=] State of the update units (automatic Flatcar updates: off)"
fi
FAIL=0
for unit in "${UNITS[@]}"; do
  enabled="$(systemctl is-enabled "${unit}" 2>/dev/null || true)"
  active="$(systemctl is-active "${unit}" 2>/dev/null || true)"
  printf '    %-32s enabled=%-9s active=%s\n' \
    "${unit}" "${enabled:-absent}" "${active:-absent}"
  if [[ "${AUTO}" -eq 1 && " ${AUTO_UNITS[*]} " == *" ${unit} "* ]]; then
    # On: these two have to be there and not masked. Whether they run right
    # now is not judged — locksmithd is held while a bundle installs.
    if [[ -z "${enabled}" || "${enabled}" == masked* ]]; then FAIL=1; fi
    continue
  fi
  # An empty state means the image does not carry the unit at all, which is
  # as good as masked: nothing can start it.
  if [[ -n "${enabled}" && "${enabled}" != "masked" ]]; then FAIL=1; fi
  if [[ "${active}" == "active" || "${active}" == "activating" ]]; then FAIL=1; fi
done

# Anything else in the image that could fetch an OS update or reboot into one.
echo
echo "[=] Other update units on this node"
SCAN="$(systemctl list-unit-files --no-legend --no-pager \
          'systemd-sysupdate*' 'update-engine*' 'locksmith*' 'flatcar-update*' \
          2>/dev/null || true)"
if [[ -n "${SCAN}" ]]; then
  printf '%s\n' "${SCAN}" | awk '{ printf "    %-32s %s\n", $1, $2 }'
  # A static unit cannot start on its own; an enabled one can. With the option
  # on, update-engine and locksmithd are meant to be enabled.
  allowed=""
  [[ "${AUTO}" -eq 1 ]] && allowed="${AUTO_UNITS[*]}"
  STILL="$(printf '%s\n' "${SCAN}" | awk -v allowed=" ${allowed} " \
             '$2 ~ /^enabled/ && index(allowed, " " $1 " ") == 0 { print $1 }')"
  if [[ -n "${STILL}" ]]; then
    printf '%s\n' "${STILL}" | sed 's/^/    STILL ENABLED /'
    FAIL=1
  fi
else
  echo "    none"
fi

# Timers are the only thing that can start an update without an operator.
echo
echo "[=] Active timers"
systemctl list-timers --no-legend --no-pager 2>/dev/null | sed 's/^/    /' || true

echo
if [[ "${FAIL}" -ne 0 && "${AUTO}" -eq 1 ]]; then
  echo "[!] Automatic Flatcar updates are configured on, but the update units are not in that state — see the lines above." >&2
elif [[ "${FAIL}" -ne 0 ]]; then
  echo "[!] An automatic update mechanism is still reachable — see the lines above." >&2
elif [[ "${AUTO}" -eq 1 ]]; then
  echo "[+] Automatic Flatcar updates are on, as configured; systemd-sysupdate stays masked."
else
  echo "[+] No automatic OS update or update-triggered reboot is active."
fi
exit "${FAIL}"
