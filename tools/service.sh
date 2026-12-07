#!/bin/zsh
# Run the room-speaker server as a macOS launchd service: it starts when you log in and is restarted within ~10 s if
# it crashes or is killed. Without it the server runs only while a terminal started it, and a crash or reboot leaves
# the speaker silent until someone notices (2026-12-07 review).
#
#   tools/service.sh install     write ~/Library/LaunchAgents/<label>.plist and start it (stops nothing else: stop a
#                                hand-started server first, or both will fight over the port)
#   tools/service.sh restart     restart it (e.g. after a code change)
#   tools/service.sh stop        stop it until the next install or log-in (unload)
#   tools/service.sh status      is it running, and its process id
#   tools/service.sh uninstall   stop it and remove the plist
#
# Output goes to data/server.log, as before. Note: launchd starts it only after a user logs in (FileVault Macs don't
# log in by themselves after a reboot); the same is true for Ollama.
set -e
LABEL=com.voiceloop.server
DIR=${0:A:h:h}
PLIST=~/Library/LaunchAgents/$LABEL.plist
DOMAIN=gui/$(id -u)

write_plist() {
  mkdir -p ~/Library/LaunchAgents "$DIR/data"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$DIR/.venv/bin/python</string><string>-u</string>
    <string>-m</string><string>voiceloop.frontends.device_ws</string><string>--with-headset</string>
  </array>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$DIR/data/server.log</string>
  <key>StandardErrorPath</key><string>$DIR/data/server.log</string>
</dict>
</plist>
EOF
  plutil -lint "$PLIST" >/dev/null
}

case "$1" in
  install)   write_plist; launchctl bootout $DOMAIN/$LABEL 2>/dev/null || true
             launchctl bootstrap $DOMAIN "$PLIST"; echo "installed and started: $PLIST" ;;
  restart)   launchctl kickstart -k $DOMAIN/$LABEL && echo restarted ;;
  stop)      launchctl bootout $DOMAIN/$LABEL && echo stopped ;;
  status)    launchctl print $DOMAIN/$LABEL 2>/dev/null | grep -E '^\s+(state|pid|last exit code) =' || echo "not loaded" ;;
  uninstall) launchctl bootout $DOMAIN/$LABEL 2>/dev/null || true; rm -f "$PLIST"; echo uninstalled ;;
  *)         sed -n '2,15p' "$0"; exit 1 ;;
esac
