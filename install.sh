#!/bin/sh
# Installe Dockdeck. Par défaut dans ~/.local (sans sudo) ; `sudo PREFIX=/usr ./install.sh` pour tout le système.
# `./install.sh --uninstall` désinstalle. DESTDIR sert au packaging.
set -e
cd "$(dirname "$0")"
PREFIX=${PREFIX:-$HOME/.local}
D="$DESTDIR$PREFIX"
ID=org.dockdeck.Dockdeck
if [ "$1" = "--uninstall" ]; then
  rm -f "$D/bin/dockdeck" "$D/share/applications/$ID.desktop" "$D/share/icons/hicolor/scalable/apps/$ID.svg"
  echo "Dockdeck désinstallé de $D"; exit 0
fi
install -Dm755 dockdeck.py "$D/bin/dockdeck"
install -Dm644 $ID.desktop "$D/share/applications/$ID.desktop"
install -Dm644 $ID.svg "$D/share/icons/hicolor/scalable/apps/$ID.svg"
[ -n "$DESTDIR" ] || { update-desktop-database "$D/share/applications" 2>/dev/null || true
                       gtk-update-icon-cache -q "$D/share/icons/hicolor" 2>/dev/null || true; }
echo "Dockdeck installé dans $D — lance « dockdeck » ou cherche-le dans tes applications."
