#!/usr/bin/env bash
# Install the R720 fan controller on the server itself (in-band IPMI).
#
#   sudo ./deploy/install.sh            # from the repository root
#   sudo ./deploy/install.sh --keep-config | --replace-config   # no config prompt
#
# Layout:
#   /opt/fancontrol/src        copy of this repository (backend + docs)
#   /opt/fancontrol/venv       Python virtualenv with the backend installed
#   /opt/fancontrol/web        built dashboard (frontend/dist)
#   /opt/fancontrol/fan-control.sh   original bash controller (fallback service)
#   /etc/fancontrol/config.toml      config (kept if it already exists)
#   /var/lib/fancontrol        SQLite database
#
# Re-running the script upgrades code and keeps config + database.
set -euo pipefail

# Existing config on re-run: ask (default), or decide up front for scripted runs.
CONFIG_CHOICE=""
for arg in "$@"; do
  case "$arg" in
    --keep-config)    CONFIG_CHOICE=keep ;;
    --replace-config) CONFIG_CHOICE=replace ;;
    -h|--help) echo "usage: sudo $0 [--keep-config | --replace-config]"; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX=/opt/fancontrol
ETC=/etc/fancontrol
STATE=/var/lib/fancontrol

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mxx\033[0m %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -f "$REPO/backend/pyproject.toml" ] || die "run from the repository (backend/ not found)"

# ---------------------------------------------------------------- packages
say "Installing system packages (ipmitool, python3-venv)"
if command -v apt-get >/dev/null; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ipmitool python3 python3-venv python3-pip
elif command -v dnf >/dev/null; then
  dnf install -y -q ipmitool python3 python3-pip
else
  warn "unknown package manager: install ipmitool and python3 (>=3.11) yourself"
fi

PY=python3
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' \
  || die "python3 >= 3.11 required (found $("$PY" --version 2>&1))"

# ------------------------------------------------------------ kernel modules
say "Loading IPMI and coretemp kernel modules"
for m in ipmi_si ipmi_devintf coretemp; do modprobe "$m" 2>/dev/null || warn "modprobe $m failed"; done
printf 'ipmi_si\nipmi_devintf\ncoretemp\n' > /etc/modules-load.d/fancontrol.conf
[ -e /dev/ipmi0 ] || warn "/dev/ipmi0 missing: in-band IPMI will not work until it exists"

# --------------------------------------------------------------- IPMI probe
# Dell iDRAC7 firmware >= 3.30.30.30 rejects raw fan commands. Check before installing
# a service that depends on them (the controller would only monitor).
say "Probing raw fan control (then returning to iDRAC auto)"
if ipmitool raw 0x30 0x30 0x01 0x00 >/dev/null 2>&1; then
  ipmitool raw 0x30 0x30 0x01 0x01 >/dev/null 2>&1 || true
  say "Raw fan control supported"
else
  ipmitool raw 0x30 0x30 0x01 0x01 >/dev/null 2>&1 || true
  warn "raw fan command rejected: dashboard will run in monitor-only mode"
fi

# ------------------------------------------------------------------- code
say "Copying code to $PREFIX"
install -d "$PREFIX" "$ETC" "$STATE"
rm -rf "$PREFIX/src.new"
mkdir -p "$PREFIX/src.new"
cp -a "$REPO/backend" "$REPO/docs" "$PREFIX/src.new/" 2>/dev/null || cp -a "$REPO/backend" "$PREFIX/src.new/"
[ -f "$REPO/README.md" ] && cp "$REPO/README.md" "$PREFIX/src.new/"
rm -rf "$PREFIX/src.new/backend/.venv" "$PREFIX/src.new/backend/"*.db*
rm -rf "$PREFIX/src" && mv "$PREFIX/src.new" "$PREFIX/src"

install -m 0755 "$REPO/fan-control.sh" "$PREFIX/fan-control.sh"

say "Creating virtualenv"
[ -x "$PREFIX/venv/bin/python" ] || "$PY" -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install -q --upgrade pip
"$PREFIX/venv/bin/pip" install -q "$PREFIX/src/backend"

# --------------------------------------------------------------- frontend
# The prebuilt dashboard is committed in frontend/dist. The server never runs
# npm or Node.js; the Python service hosts these static files on port 8080.
say "Installing prebuilt dashboard"
[ -f "$REPO/frontend/dist/index.html" ] \
  || die "frontend/dist/index.html missing: use a full clone of the repository (the build is committed)"
rm -rf "$PREFIX/web" && cp -a "$REPO/frontend/dist" "$PREFIX/web"

# ----------------------------------------------------------------- config
# New default config for this server: example config with the real IPMI backend
# and the production database path.
NEW_CFG="$(mktemp)"
trap 'rm -f "$NEW_CFG"' EXIT
sed -e 's/^backend = "mock".*/backend = "ipmi"/' \
    -e "s#^path = \".*\"#path = \"$STATE/fancontrol.db\"#" \
    "$REPO/backend/config.example.toml" > "$NEW_CFG"

install_new_cfg() {
  install -m 0640 "$NEW_CFG" "$ETC/config.toml"
}

if [ ! -f "$ETC/config.toml" ]; then
  say "Writing $ETC/config.toml (backend = ipmi)"
  install_new_cfg
elif cmp -s "$NEW_CFG" "$ETC/config.toml"; then
  say "$ETC/config.toml is already up to date"
else
  choice="$CONFIG_CHOICE"
  if [ -z "$choice" ]; then
    say "Your $ETC/config.toml differs from the new default:"
    echo "    (- your config   + new default)"
    diff -u "$ETC/config.toml" "$NEW_CFG" | tail -n +3 | sed 's/^/    /' || true
    echo
    echo "  [K] Keep your config (recommended if you tuned temperatures/curve)"
    echo "  [R] Replace with the new default (your file is backed up first)"
    # Read from the terminal even if stdin is piped; with no terminal (scripted run)
    # or no answer in 120 s the read fails and the config is kept, never replaced.
    ans=""
    if (: </dev/tty) 2>/dev/null; then
      read -r -t 120 -p "  Keep or Replace? [K/r] (default K in 120 s): " ans </dev/tty || ans=""
      echo
    fi
    case "$ans" in [Rr]*) choice=replace ;; *) choice=keep ;; esac
  fi
  if [ "$choice" = replace ]; then
    BAK="$ETC/config.toml.bak-$(date +%Y%m%d-%H%M%S)"
    cp -a "$ETC/config.toml" "$BAK"
    install_new_cfg
    say "Replaced config; old one saved as $BAK"
  else
    say "Keeping existing $ETC/config.toml"
  fi
fi

# ---------------------------------------------------------------- systemd
say "Installing systemd units"
install -m 0644 "$REPO/deploy/fancontrol.service" /etc/systemd/system/fancontrol.service
install -m 0644 "$REPO/deploy/fancontrol-fallback.service" /etc/systemd/system/fancontrol-fallback.service
systemctl daemon-reload

# An older hand-made unit running fan-control.sh would fight over the fans.
for u in fan-control.service fancontrol-bash.service; do
  if systemctl list-unit-files "$u" >/dev/null 2>&1 && systemctl is-enabled "$u" >/dev/null 2>&1; then
    warn "$u is enabled; disabling it (fancontrol-fallback.service replaces it)"
    systemctl disable --now "$u" || true
  fi
done

systemctl enable fancontrol.service
# Clear the start-limit state left by an earlier failed version; otherwise systemd
# refuses the start ("Start request repeated too quickly"). Starting fancontrol stops
# the bash fallback via Conflicts=.
systemctl reset-failed fancontrol.service 2>/dev/null || true
systemctl restart fancontrol.service
sleep 3
if systemctl is-active --quiet fancontrol.service; then
  IP=$(hostname -I 2>/dev/null | awk '{print $1}')
  say "Running. Dashboard: http://${IP:-<server-ip>}:8080/"
else
  warn "service not active; see: journalctl -u fancontrol -n 50"
fi

cat <<EOF

Useful commands:
  journalctl -u fancontrol -f                 live log
  systemctl stop fancontrol                   stop (fans return to iDRAC auto)
  systemctl start fancontrol-fallback         run the original bash curve instead
  ipmitool raw 0x30 0x30 0x01 0x01            manual: give fans back to iDRAC
EOF
