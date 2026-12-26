#!/bin/bash
# Set up HBE Ops on a new Ubuntu 24.04 server. Safe to run again if it stops halfway.
# Follow deploy/README.md, which explains every answer it asks for.
set -euo pipefail
. /opt/hbe-ops/deploy/bin/common.sh
. /opt/hbe-ops/deploy/bin/install-files.sh

need_root
grep -q '^VERSION_ID="24.04"' /etc/os-release || die "This needs Ubuntu 24.04."

echo "1/6 Installing programs..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -q >/dev/null
apt-get install -yq python3-venv postgresql-client-16 caddy curl git unattended-upgrades >/dev/null
id hbe >/dev/null 2>&1 || useradd --system --home-dir "$STATE" --shell /usr/sbin/nologin hbe
install -d -o hbe -g hbe -m 750 "$STATE"
install -d -o hbe -g hbe -m 755 "$APP/staticfiles"
if [ ! -f /swapfile ] && [ "$(awk '/MemTotal/ {print $2}' /proc/meminfo)" -lt 2500000 ]; then
  if fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile >/dev/null && swapon /swapfile; then
    echo '/swapfile none swap sw 0 0' >> /etc/fstab
  else
    echo "   No swap file could be made. Continuing without it."
  fi
fi

echo "2/6 Installing the app..."
[ -x "$VENV/bin/pip" ] || python3 -m venv "$VENV"
"$VENV/bin/pip" install -q --disable-pip-version-check -r "$APP/deploy/requirements.lock"
[ -x /opt/hbe-ops-aws/bin/pip ] || python3 -m venv /opt/hbe-ops-aws
/opt/hbe-ops-aws/bin/pip install -q --disable-pip-version-check 'awscli>=1.40,<2'
install_files

echo "3/6 Settings"
if [ ! -f "$ENV_FILE" ]; then
  read -rp "   Web address, such as ops.yourcompany.com: " domain
  domain="${domain,,}"
  [[ "$domain" =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$ ]] || die "Give only the name, without https:// or a slash."
  read -rsp "   Neon address, starting with postgresql:// (hidden): " address; echo
  check_database "$address"
  read -rp "   Phone number trainers can call for help (may be empty): " support
  read -rp "   Backup bucket name (may be empty for now): " bucket
  install -o root -g hbe -m 640 /dev/null "$ENV_FILE.setup"
  {
    echo "SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_urlsafe(60))')"
    echo "DATABASE_URL=$DB_CLEAN"
    echo "ALLOWED_HOSTS=$domain"
    echo "CSRF_TRUSTED_ORIGINS=https://$domain"
    echo "SUPPORT_PHONE=$support"
    echo "BACKUP_BUCKET=$bucket"
    echo "STATE_DIR=$STATE"
  } > "$ENV_FILE.setup"
  mv "$ENV_FILE.setup" "$ENV_FILE"
else
  echo "   Keeping the settings already in $ENV_FILE"
fi
domain="$(grep '^ALLOWED_HOSTS=' "$ENV_FILE" | cut -d= -f2)"

echo "4/6 Preparing the database..."
hbe-manage migrate --noinput -v0
hbe-manage collectstatic --noinput -v0
hbe-manage check --deploy --fail-level ERROR >/dev/null 2>&1 || die "The settings are not safe. See: sudo hbe-manage check --deploy"

echo "5/6 Starting..."
cat > /etc/caddy/Caddyfile <<CADDY
$domain {
	encode gzip
	request_body {
		max_size 10MB
	}
	reverse_proxy 127.0.0.1:8000
}
CADDY
systemctl enable -q hbe-ops hbe-check.timer hbe-backup.timer caddy
systemctl restart hbe-ops caddy
systemctl start hbe-check hbe-check.timer hbe-backup.timer
wait_healthy || die "The app did not start. See: sudo journalctl -u hbe-ops -n 50"

echo "6/6 First backup..."
hbe-backup || echo "   The backup is not complete yet. Fix it before using real data."

echo
echo "The app is running at https://$domain"
echo "Create the first admin with: sudo hbe-manage create_admin"
