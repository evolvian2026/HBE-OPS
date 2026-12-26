# Shared by the hbe-* commands. Not run by itself.
ENV_FILE=/etc/hbe-ops.env
APP=/opt/hbe-ops
VENV=/opt/hbe-ops-venv
STATE=/var/lib/hbe-ops

die() { echo "ERROR: $*" >&2; exit 1; }

need_root() { [ "$(id -u)" = 0 ] || die "Run this with sudo."; }

# Read the settings line by line, because values may hold characters such as & and $.
load_env() {
  local line
  while IFS= read -r line; do
    case "$line" in ''|\#*) ;; *) export "${line?}" ;; esac
  done < "$ENV_FILE"
}

# Print the PG* settings for a database address, so its password never shows in the process list.
pg_env() {
  DB_ADDRESS="$1" python3 -c '
import os, shlex, sys
from urllib.parse import parse_qsl, unquote, urlsplit
u = urlsplit(os.environ["DB_ADDRESS"].strip())
if u.scheme not in ("postgres", "postgresql") or not (u.hostname and u.username and u.password and u.path.strip("/")):
    sys.exit(1)
values = {"PGHOST": u.hostname, "PGPORT": str(u.port or 5432), "PGUSER": unquote(u.username),
          "PGPASSWORD": unquote(u.password), "PGDATABASE": unquote(u.path.strip("/"))}
names = {"sslmode": "PGSSLMODE", "channel_binding": "PGCHANNELBINDING"}
values |= {names[k]: v for k, v in parse_qsl(u.query) if k in names}
print("\n".join(f"export {k}={shlex.quote(v)}" for k, v in values.items()))'
}

# Check an address typed by a person. Sets DB_CLEAN, or explains what is wrong.
check_database() {
  local settings version ours
  # Migrations and backups need the direct address, and it is fine for the app too.
  DB_CLEAN="${1/-pooler./.}"
  settings="$(pg_env "$DB_CLEAN")" || die "That is not a full address. It starts with postgresql:// and holds a user, password, host and database name."
  if [[ "$DB_CLEAN" != *sslmode=require* && "$DB_CLEAN" != *sslmode=verify-full* ]]; then
    die "The address must end with ?sslmode=require, so that the connection is encrypted."
  fi
  version="$(eval "$settings"; PGCONNECT_TIMEOUT=15 psql -XAtqc 'show server_version_num')" || die "Could not connect to that database."
  ours="$(pg_dump --version | grep -oE '[0-9]+' | head -1)"
  [ $((version / 10000)) -le "$ours" ] || die "The database is PostgreSQL $((version / 10000)), but this server can back up only up to $ours. Create the Neon project with PostgreSQL $ours."
}

# Replace or add one setting, keeping the file private throughout.
set_value() {
  NAME="$1" VALUE="$2" python3 - "$ENV_FILE" <<'PY'
import os, sys
path, name = sys.argv[1], os.environ["NAME"]
with open(path) as file:
    lines = [line for line in file if not line.startswith(name + "=")]
info = os.stat(path)
with open(os.open(path + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as file:
    file.writelines(lines + [f"{name}={os.environ['VALUE']}\n"])
os.chown(path + ".new", info.st_uid, info.st_gid)
os.chmod(path + ".new", 0o640)
os.replace(path + ".new", path)
PY
}

wait_healthy() {
  local host answer=""
  host="$(grep '^ALLOWED_HOSTS=' "$ENV_FILE" | cut -d= -f2)"
  local end=$((SECONDS + 60))
  while [ "$SECONDS" -lt "$end" ]; do
    answer="$(curl -s -m 10 -H "Host: $host" -H 'X-Forwarded-Proto: https' http://127.0.0.1:8000/health/ || true)"
    [ "$answer" = ok ] && return 0
    sleep 2
  done
  echo "Last answer: ${answer:-none}" >&2
  return 1
}
