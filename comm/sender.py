"""送信側（Raspberry Pi）：乗降客数に番号と時刻を付けて保存し、自動で送信・再送する。

使い方（venvに入ってから）：
  python sender.py mqtt                  # MQTTで送る（再送あり）
  python sender.py http                  # HTTPで送る（再送あり）
  python sender.py mqtt --no-retry       # 比較用：1回だけ送り、確認応答を待たない（再送なし）
  python sender.py http --interval 2 --total 100   # 2秒ごとにダミーを作り、100件で生成をやめる
  python sender.py mqtt --run kengai30s_1          # 実験の名前を付ける（実験ごとに変える）
  python sender.py mqtt --source events --run bus_1   # ダミーではなく、カウントシステムの出力を送る
  python sender.py mqtt --host test.mosquitto.org --prefix <受信側と同じ名前>   # 公開ブローカー経由
  python sender.py --config comm.conf    # 設定ファイルだけで動かす（製品・自動起動用）

ファイル構成（どれも同じフォルダに置く。sender.py だけを動かせばよい）：
  sender.py   このファイル。設定の読み取り（comm.conf・コマンドの引数）と、送信のループ
  config.py   設定値と共通処理。main() が起動時に一度だけ書き込む
  outbox.py   送信待ちの箱：一時保存・重複の排除・再送の決まり（2方式で共通）
  senders.py  送信の部分だけ：MqttSender / HttpSender と、出口（Wi-Fi / LTE）の切り替え
  sources.py  乗降客数の入力：ダミー（dummy）／計数システムの出力（events）
  一時保存・再送・重複の排除を送信から切り離してあるので、MQTTとHTTPを同じ条件で比べられる。

設定ファイル（comm.conf、INI形式の [sender] セクション。例は comm.conf.example）：
  - 探す順番：--config で指定したもの → 環境変数 BUS_COMM_CONFIG → sender.py と同じフォルダの comm.conf
  - 優先順位：コマンドの引数 > 設定ファイル > 既定値
  - 送り先は IP アドレスではなく名前（例：test.mosquitto.org、将来はサーバーのドメイン名）で書く。
  - systemd で自動起動するときは install_service.sh を使う。

実験の名前（--run）ごとに番号は1から始まり、受信側も名前ごとに重複を判定する。
同じ名前で起動し直すと、前回の続き（未確認のデータの再送）から始まる。

--source events（カウントシステム bus-passenger-counting との接続）の詳しい決まりは sources.py を見る。

仕組み：
  1. 乗降客数（ダミーまたはカウントシステムの出力）を、送る前に SQLite（outbox_<方式>_<実験名>.db）に保存する（電源断対策）
  2. 1秒ごとに、未送信のデータを番号順に送る
  3. 確認応答が来ないときは、待っているうち一番古い1件だけを再送して様子を見る（プローブ）。
     待ち時間は RESEND_TIMEOUT 秒から始め、再送するたびに2倍にし、RESEND_MAX 秒で止める
     （受信側が長く止まっていても、重複の山を作らず、LTEの通信量を使いすぎないため）
  4. 確認応答が来たら acked=1 にする。受信側が動いていると分かったので、
     確認応答が来ていない残りも再送する（MQTTは ACK_GRACE 秒待ってから、HTTPはすぐ）
  5. MQTTで再接続したときは、一番古い1件をすぐ再送する（その確認応答で4に進む）
  6. 再起動したら、acked=0 のデータから自動で送り直す（2〜5のループがそのまま処理する）
"""
import argparse
import configparser
import os
import signal
import threading
import time
from urllib.parse import urlparse

import config
from outbox import Outbox
from senders import HttpSender, MqttSender, route_check
from sources import dummy_counter, event_source

HERE = os.path.dirname(os.path.abspath(__file__))

# 設定の既定値（設定ファイルの [sender] セクションで上書きでき、さらにコマンドの引数で上書きできる）
DEFAULTS = {
    "method": "",            # mqtt / http（必須）
    "host": config.PC_HOST,  # 送り先の名前（IPでもよいが、製品では名前で書く）
    "mqtt_port": str(config.MQTT_PORT),
    "http_port": str(config.HTTP_PORT),
    "http_url": "",          # 空なら http://<host>:<http_port>/counts
    "prefix": "bus/1",       # MQTTトピックの頭（受信側と同じにする）
    "mqtt_user": "",         # ブローカーの名前とパスワード（空なら付けない）
    "mqtt_password": "",
    "http_token": "",        # HTTP受信側の合言葉（空なら付けない）
    "run": "test",           # 実験の名前。製品ではバスの名前（例：bus1）にして固定する
    "source": "dummy",       # dummy / events
    "group": "event",        # events のとき：event（1人ずつ）／ gap（停留所ごとにまとめる）
    "group_gap": "30",       # gap のとき：前の人から何秒あいたら別の停留所とみなすか
    "group_max": "300",      # gap のとき：1つのまとまりの最長（秒）
    "autostart": "yes",      # 電源を入れたとき（systemd から）自動で動くか。手で動かすときは関係ない
    "log_dir": "~/bus-passenger-counting/data/logs",
    "data_dir": HERE,        # outbox（送信待ちの箱）を置くフォルダ
    "retry": "yes",          # no にすると比較用の「再送なし」
    "interval": "5",         # ダミーを作る間隔（秒）
    "total": "",             # ダミーを作る件数（空なら無制限）
    "msg_max": str(config.MSG_MAX),   # 1通（1リクエスト）に入れる件数。MQTT と HTTP で共通
    "resend_timeout": str(config.RESEND_TIMEOUT),
    "resend_max": str(config.RESEND_MAX),
    "keepalive": str(config.KEEPALIVE),
    "network": "wifi",       # wifi（OS の経路のまま）／ lte（LTE だけを通す）
    "lte_if": "wwan0",       # LTE の出口の名前
    "ack_grace": str(config.ACK_GRACE),
}


def find_config(path):
    for p in (path, os.environ.get("BUS_COMM_CONFIG"), os.path.join(HERE, "comm.conf")):
        if p and os.path.exists(os.path.expanduser(p)):
            return os.path.expanduser(p)
    if path:
        raise SystemExit(f"設定ファイルが見つかりません: {path}")
    return None


def load_settings(args):
    """既定値 → 設定ファイル → コマンドの引数 の順に重ねる。"""
    s = dict(DEFAULTS)
    conf = find_config(args.config)
    if conf:
        cp = configparser.ConfigParser(interpolation=None)   # パスワードに % があってもそのまま読む
        cp.read(conf, encoding="utf-8")
        if cp.has_section("sender"):
            for k, v in cp.items("sender"):
                if k not in DEFAULTS:
                    raise SystemExit(f"設定ファイルの項目名が違います: {k}（{conf}）")
                s[k] = v.strip()
    cli = {"method": args.method, "host": args.host, "mqtt_port": args.port,
           "prefix": args.prefix, "run": args.run, "source": args.source,
           "log_dir": args.log_dir, "interval": args.interval, "total": args.total}
    for k, v in cli.items():
        if v is not None:
            s[k] = str(v)
    if args.no_retry:
        s["retry"] = "no"
    if s["method"] not in ("mqtt", "http"):
        raise SystemExit("通信方式（mqtt か http）を、引数か設定ファイルの method で指定してください")
    if s["network"] not in ("wifi", "lte"):
        raise SystemExit("network は wifi か lte にしてください")
    if s["group"] not in ("event", "gap"):
        raise SystemExit("group は event か gap にしてください")
    if s["source"] not in ("dummy", "events"):
        raise SystemExit("source は dummy か events にしてください")
    if not s["msg_max"].isdigit() or int(s["msg_max"]) < 1:
        raise SystemExit("msg_max は1以上の整数にしてください（1なら1件ずつ送る）")
    return s, conf


def apply_settings(s):
    """読み取った設定を config に書き込む。ほかのモジュールはここから読む。

    Outbox や senders を作る前に呼ぶこと（作ったあとに書き換えても、
    すでに接続を始めたあとなので効かない項目がある）。"""
    config.RUN = s["run"]
    config.PC_HOST, config.MQTT_PORT = s["host"], int(s["mqtt_port"])
    config.HTTP_URL = s["http_url"] or f"http://{config.PC_HOST}:{int(s['http_port'])}/counts"
    config.PREFIX = s["prefix"]
    config.TOPIC_DATA, config.TOPIC_ACK = f"{s['prefix']}/counts", f"{s['prefix']}/ack"
    if s["prefix"] != "bus/1":   # 公開ブローカーでは client_id も他人と重ならないようにする
        config.CLIENT_ID = s["prefix"].replace("/", "-") + "-bus"
    config.MSG_MAX = int(s["msg_max"])
    config.RESEND_TIMEOUT, config.RESEND_MAX = float(s["resend_timeout"]), float(s["resend_max"])
    config.KEEPALIVE = int(s["keepalive"])
    config.MQTT_USER, config.MQTT_PASSWORD = s["mqtt_user"], s["mqtt_password"]
    config.HTTP_TOKEN = s["http_token"]
    config.NET_IF = s["lte_if"] if s["network"] == "lte" else None
    config.ACK_GRACE = float(s["ack_grace"])


def main():
    p = argparse.ArgumentParser()
    p.add_argument("method", nargs="?", choices=["mqtt", "http"],
                   help="通信方式（省略すると設定ファイルの method を使う）")
    p.add_argument("--config", help="設定ファイル（省略時は BUS_COMM_CONFIG → sender.py と同じフォルダの comm.conf）")
    p.add_argument("--no-retry", action="store_true", help="比較用：再送なし")
    p.add_argument("--interval", type=float, help="ダミーを作る間隔（秒）")
    p.add_argument("--total", type=int, help="ダミーを作る件数（省略で無制限）")
    p.add_argument("--no-dummy", action="store_true", help="ダミーを作らず、残っている分の送信だけ行う")
    p.add_argument("--run", help="実験の名前（実験ごとに変える。例：kengai30s_1）")
    p.add_argument("--source", choices=["dummy", "events"],
                   help="dummy: ダミーを作る / events: カウントシステムの出力を送る")
    p.add_argument("--log-dir", help="カウントシステムのログフォルダ（--source events のとき）")
    p.add_argument("--host", help="送り先（MQTTブローカー／HTTP受信側）。例：test.mosquitto.org")
    p.add_argument("--port", type=int, help="MQTTブローカーのポート")
    p.add_argument("--prefix", help="MQTTトピックの頭（受信側と同じにする）")
    p.add_argument("--service", action="store_true",
                   help="自動起動（systemd）から動かすときの印。autostart = no なら何もせずに終わる")
    args = p.parse_args()
    s, conf = load_settings(args)
    if args.service and s["autostart"].lower() in ("no", "false", "0", "off"):
        print(f"設定ファイル={conf}：autostart = no なので起動しない"
              "（動かすときは setup.py で「自動で動かす」にするか、手で sender.py を動かす）", flush=True)
        return

    method = s["method"]
    retry = s["retry"].lower() not in ("no", "false", "0", "off")
    apply_settings(s)
    interval = float(s["interval"])
    total = int(s["total"]) if s["total"] else None
    data_dir = os.path.expanduser(s["data_dir"] or HERE)
    os.makedirs(data_dir, exist_ok=True)

    outbox = Outbox(os.path.join(data_dir, f"outbox_{method}_{config.RUN}.db"))
    if not args.no_dummy or s["source"] == "events":   # --no-dummy（残りを送るだけ）は対象外
        outbox.check_source(s["source"])
        if s["source"] == "events":
            outbox.check_meta("group", s["group"])
    sender = MqttSender(outbox, retry) if method == "mqtt" else HttpSender(outbox, retry)
    dest = (f"{config.PC_HOST}:{config.MQTT_PORT}（{config.TOPIC_DATA}）" if method == "mqtt"
            else config.HTTP_URL)
    print(f"設定ファイル={conf or 'なし'} 方式={method} 送り先={dest} 実験={config.RUN} "
          f"入力={s['source']} 再送={'あり' if retry else 'なし'} 未確認={outbox.pending()} 件から開始",
          flush=True)
    rhost = config.PC_HOST if method == "mqtt" else (urlparse(config.HTTP_URL).hostname
                                                     or config.PC_HOST)
    rport = config.MQTT_PORT if method == "mqtt" else (urlparse(config.HTTP_URL).port or 80)
    print(f"通信={s['network']}"
          f"{'（' + config.NET_IF + ' だけを通す）' if config.NET_IF else '（OS の経路のまま）'} "
          f"出口={route_check(rhost, rport)}", flush=True)

    # systemd の停止（SIGTERM）も Ctrl+C と同じように扱う
    def on_term(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)

    stop = threading.Event()
    if s["source"] == "events":
        threading.Thread(target=event_source,
                         args=(outbox, os.path.expanduser(s["log_dir"]), stop,
                               s["group"] == "gap", float(s["group_gap"]), float(s["group_max"])),
                         daemon=True).start()
    elif not args.no_dummy:
        threading.Thread(target=dummy_counter, args=(outbox, interval, total, stop),
                         daemon=True).start()
    try:
        while True:
            sender.send()
            time.sleep(1)
    except KeyboardInterrupt:
        stop.set()
        print(f"終了しました（未確認 {outbox.pending()} 件は次回の起動で送ります）", flush=True)


if __name__ == "__main__":
    main()
