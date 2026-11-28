#!/usr/bin/env bash
#
# Rollt Uploader, Startskript und Touch-Plugin auf eine Fotobox aus (über
# Tailscale-SSH oder das Heimnetz), mit Sicherung des bisherigen Stands.
#
#   ./deploy-box.sh fotobox2              aktueller Stand (HEAD)
#   ./deploy-box.sh fotobox2 <commit>     bestimmter Stand, z. B. zum Zurückstellen
#   ./deploy-box.sh fotobox1 --trotzdem   Fotobox 1 vor dem 08.12.2026 (Event 04.–07.12.)
#
# Auf der Box:
#   ~/photobox-uploader/*.py, templates/   Uploader (config.json, uploads.db und
#                                          active_event.json bleiben unberührt)
#   ~/start_pibooth_reliable.sh            Startskript von pibooth (Autostart)
#   ~/.config/pibooth/touch_buttons_plugin.py
#   ~/photobox-uploader/.deployed          ausgerollter Stand
#   ~/photobox-uploader-sicherung/<zeit>/  Stand vor dem Ausrollen
#
# Danach startet der Uploader neu. pibooth nicht: Startskript, Plugin und eine
# neu gewählte Vorlage gelten ab dem nächsten Start von pibooth (Box neu starten).

set -euo pipefail

BOX="${1:-}"
STAND=HEAD
TROTZDEM=0
for arg in "${@:2}"; do
    case "$arg" in
        --trotzdem) TROTZDEM=1 ;;
        *) STAND="$arg" ;;
    esac
done
case "$BOX" in
    fotobox1|fotobox2) ;;
    *) echo "Verwendung: ./deploy-box.sh fotobox1|fotobox2 [<commit>] [--trotzdem]" >&2; exit 2 ;;
esac

# Fotobox 1 geht am 04.12.2026 ans Event und läuft bis zur Rückgabe mit dem alten Stand
# (PLAN-fotobox-ablauf.md im Homelab-Repo).
if [ "$BOX" = fotobox1 ] && [ "$(date +%Y%m%d)" -lt 20261208 ] && [ $TROTZDEM = 0 ]; then
    echo "Abbruch: Fotobox 1 bleibt bis zum 08.12.2026 auf dem alten Stand (Event 04.–07.12.)." >&2
    echo "         Nur wenn wirklich nötig: --trotzdem" >&2
    exit 1
fi

cd "$(dirname "$0")"
COMMIT=$(git rev-parse --short "$STAND^{commit}")
ZEIT=$(date +%Y%m%d-%H%M%S)
ZIEL="patrick@$BOX"
echo "==> $BOX: Stand $COMMIT $(git log -1 --format=%s "$COMMIT")"

if [ "$STAND" = HEAD ]; then
    echo "==> Tests"
    python3 -m unittest discover -s tests -q
fi

echo "==> Sicherung auf der Box"
ssh -n -o BatchMode=yes -o ConnectTimeout=10 "$ZIEL" "set -e
B=\$HOME/photobox-uploader-sicherung/$ZEIT
mkdir -p \$B
cp -a \$HOME/photobox-uploader/*.py \$HOME/photobox-uploader/templates \$B/
cp -a \$HOME/start_pibooth_reliable.sh \$HOME/.config/pibooth/touch_buttons_plugin.py \$B/ 2>/dev/null || true
cat \$HOME/photobox-uploader/.deployed > \$B/stand-vorher 2>/dev/null || echo unbekannt > \$B/stand-vorher
echo \"    \$B (vorher: \$(cat \$B/stand-vorher))\""

echo "==> Übertragen und einspielen"
git archive "$COMMIT" | ssh -o BatchMode=yes "$ZIEL" "set -e
T=\$(mktemp -d)
tar -x -C \$T
U=\$HOME/photobox-uploader
cp \$T/*.py \$U/
rm -rf \$U/templates.neu && cp -r \$T/templates \$U/templates.neu && rm -rf \$U/templates && mv \$U/templates.neu \$U/templates
cp \$T/photobox-uploader.service \$T/requirements.txt \$U/ 2>/dev/null || true
if [ -d \$T/box ]; then
    install -m 755 \$T/box/start_pibooth_reliable.sh \$HOME/start_pibooth_reliable.sh
    install -m 644 \$T/box/touch_buttons_plugin.py \$HOME/.config/pibooth/touch_buttons_plugin.py
fi
echo $COMMIT > \$U/.deployed
rm -rf \$T
sudo -n systemctl restart photobox-uploader
sleep 4
echo \"    Uploader: \$(systemctl is-active photobox-uploader), Stand \$(cat \$U/.deployed)\"
if pgrep -f 'pibooth_env/bin/[p]ibooth' >/dev/null; then
    echo '    pibooth läuft: Startskript, Plugin und Vorlage gelten ab dem nächsten Start.'
fi"

echo "Fertig: $COMMIT auf $BOX. Zurück: ./deploy-box.sh $BOX <commit>"
