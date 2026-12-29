#!/bin/sh
# Re-apply the post-reflash WiFi portal conflict fix on the board (run as root).
# The vendor rkipc netlink watcher runs udhcpc on wlan0 after the SoftAP is up
# and removes 192.168.4.1; these shims are visible only to rkipc's process.
set -eu

BACKUP_DIR=/yuandianome/backup
SHIM_DIR=/yuandianome/bin/rkipc-shims
mkdir -p "$BACKUP_DIR" "$SHIM_DIR"

if [ ! -f "$BACKUP_DIR/S99hciinit.before-wifi-provision-fix" ]; then
    cp -a /etc/init.d/S99hciinit "$BACKUP_DIR/S99hciinit.before-wifi-provision-fix"
fi
if [ ! -f "$BACKUP_DIR/RkLunch.before-rkipc-wifi-shim.sh" ]; then
    cp -a /oem/usr/bin/RkLunch.sh "$BACKUP_DIR/RkLunch.before-rkipc-wifi-shim.sh"
fi

cat > "$SHIM_DIR/udhcpc" <<'EOF'
#!/bin/sh
# rkipc's netlink watcher tries DHCP on wlan0 and kills the portal IP. Our
# wifi_provision manager owns wlan0; rkipc must not launch DHCP clients.
exit 0
EOF

cat > "$SHIM_DIR/killall" <<'EOF'
#!/bin/sh
if [ "$1" = "-9" ] && [ "$2" = "udhcpc" ]; then exit 0; fi
exec /bin/busybox killall "$@"
EOF

cat > "$SHIM_DIR/ifconfig" <<'EOF'
#!/bin/sh
for a in "$@"; do if [ "$a" = "wlan0" ]; then exit 0; fi; done
exec /bin/busybox ifconfig "$@"
EOF

cat > "$SHIM_DIR/ip" <<'EOF'
#!/bin/sh
for a in "$@"; do if [ "$a" = "wlan0" ]; then exit 0; fi; done
exec /bin/busybox ip "$@"
EOF

cat > "$SHIM_DIR/route" <<'EOF'
#!/bin/sh
case " $* " in *" 0.0.0.0 "*) exit 0;; esac
exec /bin/busybox route "$@"
EOF
chmod 755 "$SHIM_DIR"/*

python3 - <<'PY'
from pathlib import Path

shim = "/yuandianome/bin/rkipc-shims"

hci = Path("/etc/init.d/S99hciinit")
s = hci.read_text(encoding="utf-8")
old = "ifconfig wlan0 up && udhcpc -i wlan0 > /dev/null 2>&1"
marker = "# disabled for yuandianome portal:"
if old in s and marker not in s:
    s = s.replace(old, marker + " # " + old)
    hci.write_text(s, encoding="utf-8")
    print("patched S99hciinit")

lunch = Path("/oem/usr/bin/RkLunch.sh")
s = lunch.read_text(encoding="utf-8")
if shim not in s:
    old_a = "\t\trkipc -a /oem/usr/share/iqfiles &"
    old_b = "\t\trkipc &"
    if old_a not in s or old_b not in s:
        raise SystemExit("unexpected RkLunch.sh rkipc launch lines")
    s = s.replace(old_a, "\t\tPATH=" + shim + ":$PATH rkipc -a /oem/usr/share/iqfiles &")
    s = s.replace(old_b, "\t\tPATH=" + shim + ":$PATH rkipc &")
    lunch.write_text(s, encoding="utf-8")
    print("patched RkLunch.sh")
PY

sh -n /etc/init.d/S99hciinit
sh -n /oem/usr/bin/RkLunch.sh
echo "WiFi portal shim is installed; reboot the board to restart rkipc with the protected PATH."
