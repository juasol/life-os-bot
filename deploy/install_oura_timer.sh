#!/usr/bin/env bash
# Oura 自動取り込み（1日2回）を Bot のサーバーに設定する。何度実行しても同じ結果になる。
#   使い方（Bot のフォルダで）:  bash deploy/install_oura_timer.sh
# ユーザー名・Bot のフォルダ・Python の場所は自動で調べるので、長い命令を打たなくてよい。
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER="$(id -un)"
PYTHON="$(command -v python3)"

echo "Bot のフォルダ : $REPO_DIR"
echo "実行ユーザー   : $RUN_USER"
echo "Python         : $PYTHON"

if [ "$RUN_USER" = "root" ]; then
  echo "エラー: sudo を付けずに実行してください（bash deploy/install_oura_timer.sh）" >&2
  exit 1
fi
for f in "$REPO_DIR/oura_sync.py" "$REPO_DIR/oura_token.json" "$REPO_DIR/.env"; do
  if [ ! -f "$f" ]; then
    echo "エラー: $f がありません。手順2・3が終わっているか確認してください。" >&2
    exit 1
  fi
done

sed -e "s#__USER__#${RUN_USER}#g" \
    -e "s#__REPO_DIR__#${REPO_DIR}#g" \
    -e "s#__PYTHON__#${PYTHON}#g" \
    "$REPO_DIR/deploy/oura-sync.service" | sudo tee /etc/systemd/system/oura-sync.service >/dev/null
sudo cp "$REPO_DIR/deploy/oura-sync.timer" /etc/systemd/system/oura-sync.timer

sudo systemctl daemon-reload
# 前回の失敗の記録が残っていると起動できないことがあるので消してから有効にする
sudo systemctl reset-failed oura-sync.timer oura-sync.service 2>/dev/null || true
sudo systemctl enable oura-sync.timer >/dev/null 2>&1
sudo systemctl restart oura-sync.timer

echo
echo "設定しました。次に動く予定:"
systemctl list-timers oura-sync.timer --no-pager
