#!/usr/bin/env bash
# Run on the Pi from inside the cloned 4runner-dashboard/pi folder.
set -e
HERE="$(cd "$(dirname "$0")" && pwd)"
sudo apt-get update
sudo apt-get install -y python3-tk alsa-utils fonts-dejavu-core
pip3 install --break-system-packages obd
mkdir -p ~/.config/4runner-maint ~/.config/autostart
[ -f ~/.config/4runner-maint/config.json ] || cp "$HERE/config.example.json" ~/.config/4runner-maint/config.json
sed "s#/home/pi/4runner-dashboard/pi#$HERE#" "$HERE/4runner-maint.desktop" > ~/.config/autostart/4runner-maint.desktop
chmod 600 ~/.config/4runner-maint/config.json
echo "Now edit ~/.config/4runner-maint/config.json (token + state_dir), then test with:"
echo "  python3 $HERE/maintenance_notifier.py --status"
echo "  python3 $HERE/maintenance_notifier.py --simulate 40"
