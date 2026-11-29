#!/usr/bin/env bash
# Run inside the owned database container.
set -euo pipefail
umask 077
home_dir=/data/opentenbase
prefix=$home_dir/install/opentenbase/5.21.8
auth=/root/otb-lab-auth
mkdir -p "$auth"
new_secret() { od -An -N24 -tx1 /dev/urandom | tr -d ' \n'; }
as_owner() { runuser -u opentenbase -- env LD_LIBRARY_PATH="$prefix/lib" PATH="$prefix/bin:$PATH" "$@"; }
sql() { as_owner "$prefix/bin/psql" -X -w -v ON_ERROR_STOP=1 -qAt -p 11000 -U opentenbase "$@"; }

data=$home_dir/handover-data
export PGHOST=$home_dir/handover-socket
install -d -m 700 -o opentenbase -g opentenbase "$PGHOST"

if [[ ! -x "$prefix/bin/initdb" ]]; then
  install -d -o opentenbase -g opentenbase "$prefix"
  as_owner tar -xzf "$home_dir/opentenbase-5.21.8-i.x86_64.tar.gz" -C "$prefix"
fi
if [[ ! -f "$data/.course-configured" ]]; then
  [[ ! -e "$data" ]] || { echo "Unmarked data directory; inspect it before retrying." >&2; exit 1; }
  locale -a | grep -i 'zh_CN\.utf' >/dev/null || localedef -c -f UTF-8 -i zh_CN zh_CN.UTF-8
  stage=$(as_owner mktemp -d "$home_dir/handover-init.XXXXXXXX")
  log=$(mktemp "$auth/initdb.XXXXXXXX")
  # Centralized initdb requires GTM bootstrap metadata, but no running GTM.
  if ! as_owner "$prefix/bin/initdb" -D "$stage" -U opentenbase -E UTF8 --locale=zh_CN.utf8 \
      --nodename dn0001 --nodetype datanode --master_gtm_nodename local_gtm \
      --master_gtm_ip 127.0.0.1 --master_gtm_port 6666 >"$log" 2>&1 ||
      grep -Eq 'FATAL|ERROR|Broken pipe|child process exited' "$log"; then
    echo "Catalog initialization failed; retained $log" >&2
    exit 1
  fi
  cat >> "$stage/postgresql.conf" <<CFG
listen_addresses = '127.0.0.1'
port = 11000
pooler_port = 11001
forward_port = 11002
unix_socket_directories = '$PGHOST'
allow_dml_on_datanode = on
is_centralized_mode = on
CFG
  cat > "$stage/pg_hba.conf" <<'HBA'
local all opentenbase peer
host otb_handover_lab otb_ho_operator,otb_ho_observer 127.0.0.1/32 md5
HBA
  touch "$stage/.course-configured"
  mv "$stage" "$data"
fi
if ! as_owner "$prefix/bin/pg_ctl" status -D "$data" >/dev/null; then
  as_owner "$prefix/bin/pg_ctl" start -w -Z datanode -D "$data" -l "$data/server.log"
fi
[[ $(sql -d postgres -c 'SHOW data_directory') == "$data" ]]
sql -d postgres -c "SELECT 'pg_catalog.pg_roles'::regclass, 'pg_catalog.pg_locks'::regclass, 'pg_catalog.pg_stat_activity'::regclass" >/dev/null
if [[ $(sql -d postgres -c "SELECT count(*) FROM pgxc_group WHERE group_name='default_group'") == 0 ]]; then
  sql -d postgres -c 'CREATE DEFAULT NODE GROUP default_group WITH (dn0001); CREATE SHARDING GROUP TO GROUP default_group; CLEAN SHARDING;'
fi
engine=$(sql -d postgres -c 'SELECT version()')
[[ "$engine" == *OpenTenBase* || "$engine" == *opentenbase* ]] || { echo "Wrong database engine" >&2; exit 1; }
for identity in otb_ho_observer otb_ho_operator; do
  passfile="$auth/$identity"
  [[ -s "$passfile" ]] || new_secret > "$passfile"
  if [[ $(sql -d postgres -c "SELECT count(*) FROM pg_roles WHERE rolname='$identity'") == 0 ]]; then
    printf 'CREATE ROLE %s LOGIN;\n' "$identity" | sql -d postgres
  fi
  # Hex passwords stay in the container and reach psql via stdin.
  printf "SET password_encryption='md5'; ALTER ROLE %s PASSWORD '%s';\n" \
    "$identity" "$(cat "$passfile")" | sql -d postgres
done
if [[ $(sql -d postgres -c "SELECT count(*) FROM pg_database WHERE datname='otb_handover_lab'") == 0 ]]; then
  sql -d postgres -c 'CREATE DATABASE otb_handover_lab'
fi
sql -d postgres -c 'GRANT pg_read_all_stats TO otb_ho_observer'
sql -d otb_handover_lab < /tmp/otb-handover-lab.sql
for identity in otb_ho_observer otb_ho_operator; do
  printf '127.0.0.1:11000:otb_handover_lab:%s:%s\n' "$identity" "$(cat "$auth/$identity")"
done > "$auth/pgpass"
echo "Live engine: $engine"
