#!/bin/bash
# BareosManager installer for RHEL / Rocky / Alma (also works on Debian/Ubuntu). Run as root from the folder with the files.
# Safe to run again: existing tokens and settings in /etc/bareosmanager.env are kept.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root"; exit 1; }
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="${SRC:-$HERE}"; [ -f "$SRC/server.py" ] || SRC="$HERE/.."
[ -f "$SRC/server.py" ] && [ -f "$SRC/static/index.html" -o -f "$SRC/index.html" ] || { echo "server.py / index.html not found next to install.sh"; exit 1; }
CONF=/etc/bareos/bareos-dir.d
APP=/opt/bareosmanager
USER_=bareosgui

echo "== user and folders"
id "$USER_" >/dev/null 2>&1 || useradd --system --no-create-home --shell /sbin/nologin -G bareos "$USER_"
id -nG "$USER_" | grep -qw bareos || usermod -aG bareos "$USER_"
install -d -m 0755 "$APP" "$APP/static"

echo "== files"
install -m 0644 "$SRC/server.py" "$APP/server.py"
if [ -f "$SRC/static/index.html" ]; then install -m 0644 "$SRC/static/index.html" "$APP/static/index.html"; else install -m 0644 "$SRC/index.html" "$APP/static/index.html"; fi
chown -R root:root "$APP"

echo "== settings"
if [ ! -f /etc/bareosmanager.env ]; then
  tok() { head -c 24 /dev/urandom | base64 | tr -d '/+=' | cut -c1-24; }
  sed -e "s/change-me-admin/$(tok)/" -e "s/change-me-operator/$(tok)/" -e "s/change-me-viewer/$(tok)/" "$HERE/bareosmanager.env.example" > /etc/bareosmanager.env
  chmod 600 /etc/bareosmanager.env
  echo "   created /etc/bareosmanager.env with random tokens (read them there)"
else echo "   /etc/bareosmanager.env exists, kept"; fi
install -m 0644 "$HERE/bareosmanager.service" /etc/systemd/system/bareosmanager.service

echo "== write access to $CONF for group bareos only (needed for the editor)"
if [ -d "$CONF" ]; then
  chgrp -R bareos "$CONF"; chmod -R g+rwX "$CONF"; find "$CONF" -type d -exec chmod g+s {} +
  command -v setfacl >/dev/null && setfacl -R -m g:bareos:rwX -d -m g:bareos:rwX "$CONF" || true
else echo "   $CONF not found - editing will not work until you pass the right --config-dir in EXTRA_ARGS"; fi
# optional: let the tape library wizard write SD config files (SD_EDIT=1 sudo ./install.sh)
SDC=/etc/bareos/bareos-sd.d
if [ "${SD_EDIT:-0}" = "1" ] && [ -d "$SDC" ]; then
  echo "== write access to $SDC for group bareos (tape library wizard)"
  chgrp -R bareos "$SDC"; chmod -R g+rwX "$SDC"; find "$SDC" -type d -exec chmod g+s {} +
  command -v setfacl >/dev/null && setfacl -R -m g:bareos:rwX -d -m g:bareos:rwX "$SDC" || true
fi
# bconsole must be readable for the service user
[ -f /etc/bareos/bconsole.conf ] && { chgrp bareos /etc/bareos/bconsole.conf; chmod 640 /etc/bareos/bconsole.conf; } || true

echo "== SELinux / firewall hints"
command -v getenforce >/dev/null && echo "   SELinux: $(getenforce)  (if the service cannot start: ausearch -m avc -ts recent)"
command -v firewall-cmd >/dev/null && echo "   to open the port: firewall-cmd --permanent --add-port=8080/tcp && firewall-cmd --reload (better: put HTTPS in front, see README)"

systemctl daemon-reload
systemctl enable --now bareosmanager
sleep 2
systemctl --no-pager --lines=5 status bareosmanager || true
echo; echo "Done. Open http://$(hostname -f 2>/dev/null || hostname):$(grep -E '^LISTEN_PORT=' /etc/bareosmanager.env | cut -d= -f2)/  (tokens: /etc/bareosmanager.env)"
