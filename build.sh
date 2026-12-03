#!/bin/sh
# Construit dist/dockdeck-VERSION.tar.gz et dist/dockdeck_VERSION_all.deb
set -e
cd "$(dirname "$0")"
V=$(sed -n "s/^__version__ = '\(.*\)'/\1/p" dockdeck.py)
rm -rf dist && mkdir -p dist
python3 test_dockdeck.py

# Archive : à extraire puis ./install.sh
T=dist/dockdeck-$V
mkdir "$T" && cp dockdeck.py org.dockdeck.Dockdeck.desktop org.dockdeck.Dockdeck.svg install.sh README.md "$T"
tar -C dist -czf "$T.tar.gz" "dockdeck-$V" && rm -r "$T"

# Paquet Debian/Ubuntu
R=dist/deb
DESTDIR=$R PREFIX=/usr ./install.sh >/dev/null
mkdir -p "$R/DEBIAN"
cat > "$R/DEBIAN/control" <<CTL
Package: dockdeck
Version: $V
Architecture: all
Maintainer: Thomas Galinier
Depends: python3 (>= 3.9), python3-gi, python3-gi-cairo, gir1.2-gtk-4.0, gir1.2-adw-1 (>= 1.5)
Recommends: docker.io | docker-ce, docker-compose-v2 | docker-compose-plugin
Section: admin
Priority: optional
Homepage: https://github.com/thomasgalinier-abelio/dockdeck
Description: Gestionnaire Docker natif GNOME (GTK4 + libadwaita)
 Conteneurs, projets compose, ressources, images, volumes et réseaux,
 rafraîchis en temps réel via le socket Docker.
CTL
dpkg-deb --root-owner-group --build "$R" "dist/dockdeck_${V}_all.deb" >/dev/null && rm -r "$R"
ls -lh dist
