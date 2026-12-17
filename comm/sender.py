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
    "group": "gap",          # events のとき：gap（停留所ごとにまとめる。設計どおり）／ event（1人ずつ。試験用）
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
    if not s["host"]:
        # 見本は空にしてある（EC2 の IP は変わるので書けない）。空のまま動かすと、送り先が
        # ない状態でつなぎに行って分かりにくい失敗になるので、ここで止める
        raise SystemExit("送り先（host）を comm.conf に書いてください（EC2 の IP など）")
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
                   help="dummy: ダミーを作る / events: 計数システムの出力を送る")
    p.add_argument("--log-dir", help="計数システムのログフォルダ（--source events のとき）")
    p.add_argument("--host", help="送り先（MQTTブローカー／HTTP受信側）。IP ではなく名前で書く")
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
