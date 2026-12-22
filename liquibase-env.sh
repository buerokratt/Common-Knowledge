# Sourced by migrate.sh and load-test-data.sh, from the repo root.

# Pinned: 5.x (`latest`) ships without the PostgreSQL driver.
LIQUIBASE_IMAGE=liquibase/liquibase:4.33

# CKB_DB_PASSWORD from the environment or, as docker compose does, the root .env.
if [ -z "$CKB_DB_PASSWORD" ] && [ -f .env ]; then
  CKB_DB_PASSWORD=$(sed -n 's/^CKB_DB_PASSWORD=//p' .env | tail -n 1 | tr -d '\r' \
    | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'$/\1/")
fi
if [ -z "$CKB_DB_PASSWORD" ]; then
  echo "CKB_DB_PASSWORD is not set: add it to .env (see .env.example)" >&2
  exit 1
fi
export LIQUIBASE_COMMAND_PASSWORD="$CKB_DB_PASSWORD"
