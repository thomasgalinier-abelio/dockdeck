# Dockdeck

Gestionnaire Docker natif GNOME (GTK4 + libadwaita). Il parle directement au socket Docker, sans aucune dépendance Python externe, et se rafraîchit en temps réel grâce au flux d'événements Docker (pas de polling).

- **Conteneurs** regroupés par projet compose : démarrer / arrêter / redémarrer / recréer / mettre à jour (pull), ports cliquables, logs en direct, shell dans le conteneur, détails (montages, réseaux, variables)
- **Ressources** : CPU, mémoire et réseau par conteneur, avec mini-graphes
- **Images, volumes, réseaux** : liste, tailles, nettoyage des éléments orphelins ou inutilisés
- **Système** : espace disque occupé par Docker et espace récupérable, infos sur le moteur
- Notifications quand un conteneur plante ou manque de mémoire (OOM)

## Prérequis

- Linux avec **GTK ≥ 4.12** et **libadwaita ≥ 1.5** : Ubuntu 24.04+, Debian 13+, Fedora 40+, Arch…
- Python ≥ 3.9 avec PyGObject et ses liaisons cairo
- Docker, avec ton utilisateur dans le groupe `docker` (`sudo usermod -aG docker $USER`, puis te reconnecter)
- Optionnel : le plugin `docker compose` pour les actions sur les projets

## Installation

Télécharge la dernière version depuis la page [Releases](https://github.com/thomasgalinier-abelio/dockdeck/releases).

### Ubuntu / Debian (.deb)

```sh
sudo apt install ./dockdeck_1.0.1_all.deb
```

apt installe aussi les dépendances (`python3-gi`, `python3-gi-cairo`, `gir1.2-gtk-4.0`, `gir1.2-adw-1`).

### Autres distributions (archive)

Installe d'abord les dépendances :

```sh
# Fedora
sudo dnf install python3-gobject gtk4 libadwaita
# Arch
sudo pacman -S python-gobject python-cairo gtk4 libadwaita
```

Puis :

```sh
tar xzf dockdeck-1.0.1.tar.gz && cd dockdeck-1.0.1
./install.sh                     # pour ton utilisateur, dans ~/.local (sans sudo)
sudo PREFIX=/usr ./install.sh    # ou pour tout le système
```

Lance ensuite **Dockdeck** depuis tes applications, ou tape `dockdeck` dans un terminal.

Désinstallation : `./install.sh --uninstall` (ou `sudo apt remove dockdeck`).

### Sans installation

```sh
./dockdeck.py
```

## Configuration

- Socket Docker : `/var/run/docker.sock` par défaut. Pour en utiliser un autre, définis `DOCKER_HOST=unix:///chemin/vers/docker.sock` (Docker rootless par exemple). Les connexions `tcp://` ne sont pas prises en charge.
- Les préférences sont enregistrées dans `~/.config/dockdeck.ini`.

## Développement

```sh
python3 test_dockdeck.py   # tests
./build.sh                 # construit dist/dockdeck-<version>.tar.gz et dist/dockdeck_<version>_all.deb
```

La version se définit avec `__version__` dans `dockdeck.py`.
