#!/bin/sh
# Crypto Quick v2 (paper). Results go to the data folder; stop with Ctrl+C or: touch data/STOP
cd "$(dirname "$0")" && mkdir -p data && rm -f data/STOP && set -a && . ./settings.env && set +a && PYTHONPATH="$PWD/src" && export PYTHONPATH && cd data && exec "${PYTHON:-../.venv/bin/python}" -m kbot.v2bal
