# comm：乗降客数の通信機構（送信側）

計数システムが数えた乗降客数を、データを失わずに受信側へ送る。
数えたらすぐ Pi に保存し、受信側の確認応答が来るまで残して、自動で再送する（MQTT / HTTP）。
圏外や電源断のあとも、届いていないデータから続きを送る。

- **計数システムには手を加えない。** 計数システムが書く `data/logs/events_*.csv` を読むだけ。
- 開発は別のリポジトリで行い、動作を確かめた版だけをこのフォルダに入れている。
  このフォルダのファイルを直接直さないこと（次の更新で上書きされる）。

## ファイル

| ファイル | 役割 |
|---|---|
| `sender.py` | 送信側の入口。設定を読み、送信のループを回す（動かすのはこれだけ） |
| `config.py` | 設定値の置き場所。sender.py が起動時に書き込み、ほかはここから読む |
| `outbox.py` | 一時保存・再送の決まり・確認応答の記録（MQTT と HTTP で共通） |
| `senders.py` | 送信の部分だけ（MQTT / HTTP）と、出口（Wi-Fi / LTE）の切り替え |
| `sources.py` | 乗降客数の入力：ダミー（バス停1つ分ずつ作る）／計数システムの出力（events_*.csv） |
| `setup.py` | 設定（人が動かす）。質問に答えると `comm.conf` を保存する |
| `comm.conf.example` | 設定ファイルの見本 |
| `install_service.sh` | 電源を入れたら自動で起動するように登録する |

`comm.conf`、`.venv/`、`outbox_*.db`（送信待ちの箱）は端末ごとのものなので git に入れない。

## はじめて使うとき（Pi で）

```bash
cd ~/bus-passenger-counting/comm

# 1. 通信機構専用の venv を作り、paho-mqtt だけを入れる
#    （requests は OS にあるものを使う。計数システムの venv ~/flowcount は使わない）
/usr/bin/python3 -m venv --system-site-packages .venv
.venv/bin/pip install "paho-mqtt>=2"

# 2. 設定する（質問に答えると comm.conf ができる）
python3 setup.py

# 3. 試しに動かす（Ctrl+C で止める）
.venv/bin/python sender.py --config comm.conf
```

自動起動にするとき（**電源を入れるたびに送り始めるので、Pi の持ち主に確認してから**）：

```bash
bash install_service.sh
```

登録は1回だけ。そのあと電源オンで動かすかどうかは、setup.py の「電源を入れたとき、自動で動かしますか？」
（comm.conf の `autostart = yes / no`）で決める。`no` のときは、電源オンで「autostart = no なので起動しない」と出して終わる
（`systemctl status` では inactive (dead)。これは正常）。

**注意：** ログインすると計数システムの venv（flowcount）が自動で有効になる。
そのまま `pip install` すると flowcount に入ってしまうので、通信機構では必ず `.venv/bin/pip`、`.venv/bin/python` のようにパスを付けて使う。

## 設定（setup.py で聞く項目）

| 項目 | 例 | 意味 |
|---|---|---|
| method | mqtt | 通信方式（mqtt / http） |
| source | dummy | dummy（ダミーを作る）／ events（計数システムの出力を読む） |
| group | gap | events のとき：gap（停留所ごとにまとめる。設計どおり）／ event（1人ずつ送る。試験用） |
| group_gap | 30 | gap のとき：人の乗り降りが何秒とぎれたら別の停留所とみなすか |
| retry | yes | yes（再送あり）／ no（比較用：再送なし） |
| network | wifi | wifi（Pi の普段の経路）／ lte（送信だけ LTE を通す） |
| autostart | yes | 電源を入れたとき自動で動くか（yes / no）。手で動かすときは関係ない |
| run | bus1 | 名前。通し番号はこの名前ごとに1から始まる |
| host | （EC2 の IP） | 送り先。空のままでは動かない。EC2 を「停止 → 開始」すると IP が変わるので書き直す |

`prefix`（MQTT トピックの頭）は受信側と**1文字も違わず**同じにする（EC2 なら `bus/1`）。MQTT のときは setup.py でも聞かれる。
違うとエラーは出ず、ただ1件も届かない。sender.py は、つながっているのに確認応答が来ないまま約20秒たつと ★ で知らせる。
受信側がパスワードを求めるときは、`mqtt_user`、`mqtt_password`、`http_token` も `comm.conf` に書く（**git には入れない**）。

## ふだん使う命令

| したいこと | 命令 |
|---|---|
| 動いているか見る | `systemctl status bus-comm-sender --no-pager` |
| ログを見る | `journalctl -u bus-comm-sender -f` |
| 設定を変える | `python3 setup.py`（最後に起動し直すかを聞く） |
| 止める（今だけ。次の電源オンでは起動する） | `sudo systemctl stop bus-comm-sender` |
| 自動起動をやめる（今も止める） | `sudo systemctl disable --now bus-comm-sender` |
| 自動起動に戻す | `sudo systemctl enable --now bus-comm-sender` |
| 登録を消す | `sudo systemctl disable --now bus-comm-sender && sudo rm /etc/systemd/system/bus-comm-sender.service` |

- `kill -9` などで異常に止まっても、5秒後に自動で起動し直す（急に止まっても起き上がるための設定）。止めるときは `systemctl stop`。
- 起動ログの `出口=wlan0` / `出口=wwan0` で、Wi-Fi と LTE のどちらで送っているかが分かる。

## 停留所ごとにまとめる（group = gap）

**設計では、バス停ごとに1件を送る（2026-12-18 に決定）。そのため既定は group = gap。**
計数システムは1人ごとに1行を書く。group = gap にすると、人の乗り降りが group_gap 秒とぎれたところで
停留所が終わったとみなし、その分を「乗車3・降車2」のように1件にまとめて送る。
まとめる前の分もすぐ保存するので、電源断のあとも続きからまとめる。停留所の名前や場所はまだ分からない。

## 更新したとき

`git pull` のあと、送信側を起動し直すと新しい版になる：

```bash
sudo systemctl restart bus-comm-sender
```
