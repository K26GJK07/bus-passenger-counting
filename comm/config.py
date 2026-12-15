"""送信側の設定値と、どのモジュールからも使う小さな共通処理。

ここの値は sender.py の main() が起動時に一度だけ書き込む（comm.conf とコマンドの引数から）。
そのあとは変わらない。

【重要】ほかのモジュールからの読み方
  ○ import config          →  config.RESEND_TIMEOUT  のように「config. を付けて」読む
  × from config import RESEND_TIMEOUT                 ← これは駄目

  from ... import で取り込むと、その値は読み込んだ瞬間の値（下に書いてある既定値）で固定される。
  main() があとから書き換えても反映されないので、comm.conf の設定が黙って効かなくなる。
  config. を付けて読めば、使うたびに今の値を見に行くので、main() が設定した値が効く。

  例外は now_iso だけ。これは書き換えない関数なので from config import now_iso でよい。
"""
import socket
from datetime import datetime

# ---- 送り先（comm.conf の host / mqtt_port / http_port / prefix で上書きされる） ----
PC_HOST = "192.168.11.10"
MQTT_PORT = 1883
HTTP_URL = f"http://{PC_HOST}:5000/counts"
TOPIC_DATA = "bus/1/counts"
TOPIC_ACK = "bus/1/ack"
CLIENT_ID = "bus1-pi"
HTTP_PORT = 5000

# ---- 再送の調整つまみ ----
RESEND_TIMEOUT = 10   # 送ってから何秒確認応答が来なければ送り直すか（1回目の待ち時間）
RESEND_MAX = 300      # 待ち時間の上限（秒）。再送のたびに待ち時間を2倍にし、ここで止める
ACK_GRACE = 3         # MQTTで確認応答が戻ってから、残りを再送するまで待つ秒数
KEEPALIVE = 15        # MQTTのキープアライブ（秒）。切断に気づくまでの時間に効く（標準は60秒）
BATCH = 50            # 1回のループで送る最大件数（comm.conf では変えられない）
HTTP_TIMEOUT = 5      # HTTPの返事を待つ秒数（comm.conf では変えられない）

# ---- 受信側のパスワードと合言葉（comm.conf で設定する） ----
MQTT_USER = MQTT_PASSWORD = HTTP_TOKEN = ""

# ---- 送信に使う出口（Wi-Fi / LTE） ----
NET_IF = None         # None なら OS の経路のまま（Wi-Fi）。"wwan0" なら LTE だけを通す
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)   # Linux の値（Windows にはない）

# ---- 実験の名前（main で --run から設定する） ----
RUN = "test"


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")
