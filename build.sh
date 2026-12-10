#!/usr/bin/env bash
set -e

python3 -m venv .venv

.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt

.venv/bin/python manage.py collectstatic --no-input
.venv/bin/python manage.py migrate
