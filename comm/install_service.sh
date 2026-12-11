#!/bin/bash
# 通信機構（sender.py）を systemd に登録し、電源を入れたら自動で起動するようにする。
# 異常で止まったとき（kill -9 など）は5秒後に自動で起動し直す。
# 電源オンで実際に動くかどうかは comm.conf の autostart（yes / no）で決める（setup.py で変えられる）。
#
# 使い方（sender.py と comm.conf があるフォルダで）：
#   ./install_service.sh               # このフォルダの .venv を使う（ふつうはこれ）
#   ./install_service.sh <venvのフォルダ>
#   例（WSL）： ./install_service.sh ~/venv
# 消すとき：
#   sudo systemctl disable --now bus-comm-sender && sudo rm /etc/systemd/system/bus-comm-sender.service
set -e
DIR=$(cd "$(dirname "$0")" && pwd)
VENV=$(realpath "${1:-$DIR/.venv}")
[ -x "$VENV/bin/python" ] || { echo "$VENV/bin/python がありません"; exit 1; }
[ -f "$DIR/sender.py" ]   || { echo "$DIR/sender.py がありません"; exit 1; }
[ -f "$DIR/comm.conf" ]   || { echo "$DIR/comm.conf がありません（comm.conf.example をコピーして作る）"; exit 1; }

sudo tee /etc/systemd/system/bus-comm-sender.service > /dev/null <<EOF
[Unit]
Description=Bus passenger count sender (通信機構)
# ネットワーク（LTEなど）の準備を待ってから起動する。つながらなくても起動し、つながるまで保存して待つ
Wants=network-online.target
After=network-online.target ModemManager.service NetworkManager.service

[Service]
User=$USER
WorkingDirectory=$DIR
# --service：自動起動で動いている印。comm.conf が autostart = no なら、何もせずに終わる
ExecStart=$VENV/bin/python -u $DIR/sender.py --config $DIR/comm.conf --service
# 異常で止まったときだけ起動し直す（autostart = no で正常に終わったときは起動し直さない）
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now bus-comm-sender
echo "登録しました。状態： systemctl status bus-comm-sender"
echo "ログ：               journalctl -u bus-comm-sender -f"
