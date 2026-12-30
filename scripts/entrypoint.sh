#!/bin/bash
# Entrypoint для контейнера API - создаёт только демо-смены

set -e

SCRIPTS_DIR=$PWD

python "${SCRIPTS_DIR}/create_tables.py"
python "${SCRIPTS_DIR}/seed_data.py"

exec uvicorn app.main:app --host 0.0.0.0 --port 8000