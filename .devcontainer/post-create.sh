#!/usr/bin/env bash
# Runs once when the codespace (or local dev container) is created.
set -euo pipefail

python -m pip install --upgrade pip

# The pinned set CI tests against.
pip install -r requirements.lock

# Dev tools CI installs next to the lock (not project dependencies).
pip install flake8 bandit coverage tblib

# Research extras for experiments (e.g. detector baselines). Kept out of
# requirements.txt so the runtime lock stays unchanged.
pip install scikit-learn

python Backend/manage.py check
