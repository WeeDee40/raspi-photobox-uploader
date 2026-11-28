#!/bin/bash

LOGFILE="/home/patrick/pibooth_autostart.log"
PIBOOTH_CFG="/home/patrick/.config/pibooth/pibooth.cfg"

# Protokoll begrenzen: über 5 MB nur die letzten 5000 Zeilen behalten
if [ -f "$LOGFILE" ] && [ "$(stat -c %s "$LOGFILE")" -gt 5000000 ]; then
    tail -n 5000 "$LOGFILE" > "$LOGFILE.neu" && mv "$LOGFILE.neu" "$LOGFILE"
fi

echo "$(date): Pibooth autostart initiated" >> "$LOGFILE"

# Anzeige vorab setzen: Beim Autostart ist sie gesetzt, beim Neustart von Hand (SSH) nicht,
# dann scheiterte die Prüfung unten nach 30 Sekunden.
export DISPLAY="${DISPLAY:-:0}"
export XAUTHORITY="${XAUTHORITY:-/home/patrick/.Xauthority}"

# Warte auf X-Server
X_READY=false
for i in $(seq 1 30); do
    if xset q &>/dev/null; then
        echo "$(date): X-Server ready after $i seconds" >> "$LOGFILE"
        X_READY=true
        break
    fi
    sleep 1
done

if [ "$X_READY" = false ]; then
    echo "$(date): X-Server timeout after 30 seconds" >> "$LOGFILE"
    exit 1
fi

# Setze Display-Umgebung
export DISPLAY=:0
export XAUTHORITY=/home/patrick/.Xauthority

# Warte kurz für andere Dienste
sleep 5

# Warte auf CUPS
for i in $(seq 1 15); do
    if lpstat -r &>/dev/null; then
        echo "$(date): CUPS ready after $i seconds" >> "$LOGFILE"
        break
    fi
    sleep 1
done

# CUPS-Queue leeren – keine alten Jobs vom letzten Event
cancel -a 2>/dev/null || true
echo "$(date): CUPS-Queue geleert" >> "$LOGFILE"

# Drucker erkennen und pibooth.cfg aktualisieren
if lsusb | grep -q "1452:9201"; then
    PRINTER_NAME="DNP-QW410"
    echo "$(date): QW410 erkannt" >> "$LOGFILE"
elif lsusb | grep -q "1343:0005"; then
    PRINTER_NAME="DNP-DSRX1"
    echo "$(date): RX1 erkannt" >> "$LOGFILE"
else
    PRINTER_NAME=""
    echo "$(date): Kein bekannter Drucker gefunden" >> "$LOGFILE"
fi

if [ -n "$PRINTER_NAME" ]; then
    sed -i "s/^printer_name = .*/printer_name = $PRINTER_NAME/" "$PIBOOTH_CFG"
    sed -i "s/^printer_options = .*/printer_options = {'PageSize': 'w288h432'}/" "$PIBOOTH_CFG"
    echo "$(date): Drucker gesetzt: $PRINTER_NAME" >> "$LOGFILE"
fi

# Aktiviere virtuelle Umgebung und starte Pibooth
echo "$(date): Activating virtual environment" >> "$LOGFILE"
cd /home/patrick
source /home/patrick/pibooth_env/bin/activate

if ! command -v pibooth &> /dev/null; then
    echo "$(date): ERROR - pibooth command not found after activation" >> "$LOGFILE"
    exit 1
fi

# Auf die Eventwahl des Uploaders warten (bis 40 s): Er aktiviert beim Start das
# Event der Box und schreibt Vorlage und Fotoanzahl, die pibooth nur beim Start
# liest. Antwortet er nicht, startet pibooth trotzdem mit dem bisherigen Stand.
for i in $(seq 1 40); do
    BEREIT=$(curl -s -m 2 http://127.0.0.1:5000/api/bereit 2>/dev/null)
    case "$BEREIT" in
        *'"bereit":true'*|*'"bereit": true'*)
            echo "$(date): Uploader bereit nach $i s: $BEREIT" >> "$LOGFILE"
            break ;;
    esac
    [ "$i" = 40 ] && echo "$(date): Uploader nach 40 s nicht bereit, pibooth startet trotzdem" >> "$LOGFILE"
    sleep 1
done

echo "$(date): Starting Pibooth" >> "$LOGFILE"
pibooth >> "$LOGFILE" 2>&1
echo "$(date): Pibooth exited with code $?" >> "$LOGFILE"
