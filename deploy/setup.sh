#!/usr/bin/env bash
# サーバー（Ubuntu）で1回だけ実行する：  bash deploy/setup.sh
set -euo pipefail
cd "$(dirname "$0")/.."
sudo apt-get update -y && sudo apt-get install -y python3-venv
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt pytest
.venv/bin/python -m pytest -q tests
if [ ! -f .env ]; then
  cp deploy/env.example .env
  chmod 600 .env
  echo ".env を作りました。nano .env で秘密鍵とアドレスを入れてください。"
fi
echo "準備完了。まずテストネット： .venv/bin/python live.py --live --testnet （.env を読み込んでから）"
