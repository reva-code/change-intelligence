#!/usr/bin/env bash
# Start Grafana + Prometheus for Change Intelligence.
#  1. Creates ~/.ax-demo-secrets/grafana.env (0600) on first run: Grafana admin password and the password of
#     the read-only LiteLLM database login. Nothing secret is printed.
#  2. Creates/updates that login (grafana_ro) in LiteLLM's Postgres. It can read cost/timing columns only:
#     never prompts, responses or key secrets.
#  3. docker compose up (Grafana, Prometheus, blackbox exporter, Loki, Alloy), recreating the containers so the
#     Mac's folders are mounted (after a Colima restart they can come back empty).
set -euo pipefail
cd "$(dirname "$0")"

SECRETS="$HOME/.ax-demo-secrets/grafana.env"
DB_CONTAINER="${LITELLM_DB_CONTAINER:-litellm-proxy-db-1}"

if [[ ! -f "$SECRETS" ]]; then
  mkdir -p "$(dirname "$SECRETS")"
  umask 077
  {
    echo "GF_SECURITY_ADMIN_USER=admin"
    echo "GF_SECURITY_ADMIN_PASSWORD=$(openssl rand -hex 16)"
    echo "GRAFANA_LITELLM_DB_PASSWORD=$(openssl rand -hex 24)"
    echo "CI_SERVICE_TOKEN=${CI_SERVICE_TOKEN:-}"
  } > "$SECRETS"
  chmod 600 "$SECRETS"
  echo "Created $SECRETS"
fi
DB_PW=$(grep '^GRAFANA_LITELLM_DB_PASSWORD=' "$SECRETS" | cut -d= -f2-)

if ! docker ps --format '{{.Names}}' | grep -qx "$DB_CONTAINER"; then
  echo "LiteLLM's database ($DB_CONTAINER) is not running. Start it with agent-factory/litellm-proxy/start.sh" >&2
  exit 1
fi

# Read-only login, column by column (psql reads the password from stdin, so it never appears in ps)
docker exec -i "$DB_CONTAINER" sh -c 'psql -q -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<SQL
\set pw '$DB_PW'
DO \$\$ BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'grafana_ro') THEN CREATE ROLE grafana_ro LOGIN; END IF;
END \$\$;
ALTER ROLE grafana_ro WITH LOGIN PASSWORD :'pw' NOSUPERUSER NOCREATEDB NOCREATEROLE;
ALTER ROLE grafana_ro SET default_transaction_read_only = on;
ALTER ROLE grafana_ro SET statement_timeout = '30s';
GRANT CONNECT ON DATABASE litellm TO grafana_ro;
GRANT USAGE ON SCHEMA public TO grafana_ro;
GRANT SELECT (request_id, call_type, api_key, spend, total_tokens, prompt_tokens, completion_tokens,
              "startTime", "endTime", model, model_group, team_id, session_id, status, request_duration_ms)
  ON "LiteLLM_SpendLogs" TO grafana_ro;
GRANT SELECT (token, key_alias, spend, max_budget, budget_id, blocked, team_id, created_at)
  ON "LiteLLM_VerificationToken" TO grafana_ro;
GRANT SELECT (budget_id, max_budget) ON "LiteLLM_BudgetTable" TO grafana_ro;
GRANT SELECT (team_id, team_alias) ON "LiteLLM_TeamTable" TO grafana_ro;
SQL
echo "Read-only LiteLLM login grafana_ro is ready"

# Log files Alloy sends to Loki: start services with output going to $LOGS/<service>.log
LOGS="$HOME/Library/Logs/change-intelligence"
mkdir -p "$LOGS"
touch "$HOME/Library/Logs/change-intel-localhost-relay.log"   # bind-mounted as a file: must exist

docker compose --env-file "$SECRETS" up -d --force-recreate

for _ in $(seq 1 60); do
  curl -fs http://127.0.0.1:3001/api/health >/dev/null 2>&1 && break
  sleep 2
done
curl -fs http://127.0.0.1:3001/api/health >/dev/null && echo "Grafana: http://127.0.0.1:3001 (folder: Change Intelligence; admin password in $SECRETS)"
echo "Prometheus: http://127.0.0.1:9090"
echo "Logs: Grafana dashboard \"Logs\" (Loki); log files in $LOGS"
