#!/usr/bin/env bash
# Install or update: sudo bash install.sh DESTINATION [OWNER]
#   DESTINATION  folder on the drive for the footage, e.g. /mnt/media/insta360
#   OWNER        user who should own the copies (default: the user running sudo)
set -euo pipefail
cd "$(dirname "$0")"
[ $# -ge 1 ] || { sed -n '2,4p' "$0" | cut -c3-; exit 2; }
[ "$(id -u)" = 0 ] || { echo "run with sudo" >&2; exit 1; }
dest="${1%/}"
owner="${2:-${SUDO_USER:-root}}"
[[ "$dest" =~ ^/[A-Za-z0-9._/-]+$ ]] || { echo "use an absolute path without spaces: $dest" >&2; exit 1; }
case "$dest/" in /home/*|/root/*|/run/user/*) echo "the service cannot write to $dest: use a folder outside /home" >&2; exit 1 ;; esac
uid="$(id -u "$owner")"
gid="$(id -g "$owner")"

# Creating the folder while the drive is unplugged would fill the system disk instead.
parent="$(dirname "$dest")"
[ -d "$parent" ] || { echo "$parent does not exist: is the drive mounted?" >&2; exit 1; }
if [ "$(stat -c %d "$parent")" = "$(stat -c %d /)" ]; then
  echo "note: $dest is on the system disk, not on a separate drive"
fi

install -d -o "$uid" -g "$gid" -m 775 "$dest" "$dest/.card-import"
install -D -m 644 card_import.py /usr/local/lib/card-import/card_import.py
sed -e "s|@DEST@|$dest|g" -e "s|@UID@|$uid|g" -e "s|@GID@|$gid|g" card-import.service.in \
  > /etc/systemd/system/card-import.service
chmod 644 /etc/systemd/system/card-import.service
systemctl daemon-reload
systemctl enable card-import.service
systemctl restart card-import.service
systemctl --no-pager --lines=5 status card-import.service
