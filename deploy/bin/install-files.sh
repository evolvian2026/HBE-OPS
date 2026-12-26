# Puts the commands and services in place. Used by setup.sh and hbe-update.
install_files() {
  local command
  for command in hbe-manage hbe-set hbe-backup hbe-restore hbe-update; do
    ln -sfn "/opt/hbe-ops/deploy/bin/$command" "/usr/local/bin/$command"
  done
  cp /opt/hbe-ops/deploy/systemd/hbe-* /etc/systemd/system/
  systemctl daemon-reload
}
