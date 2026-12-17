# 【重要】ほかのファイルからは `import config` として `config.RESEND_TIMEOUT` のように読む。
# `from config import RESEND_TIMEOUT` は駄目（読み込んだ瞬間の既定値で固定され、main() が
# comm.conf から書き込んだ値が、エラーも出ずに効かなくなる）。例外は now_iso だけ。
# 理由は 仕組み.md の「1.1 コードを直すときの決まり」を見る。
import socket
from datetime import datetime

# ---- 送り先（comm.conf の host / mqtt_port / http_port / prefix で上書きされる） ----
PC_HOST = "192.168.11.10"
MQTT_PORT = 1883
HTTP_URL = f"http://{PC_HOST}:5000/counts"
PREFIX = "bus/1"      # MQTTトピックの頭。受信側 receiver.conf の prefix と同じにする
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
# 1通（HTTPなら1リクエスト）に入れる最大件数。MQTT と HTTP で同じ値を使う。
# 片方だけまとめると、ヘッダーの大きさを何件かで分担することになり、通信量の比較が
# 「通信方式の差」ではなく「まとめ方の差」になってしまうため。
# 1 なら1件ずつ送る（これまでの MQTT と同じ、かつ電文の形も変わらない）
MSG_MAX = 1
HTTP_TIMEOUT = 5      # HTTPの返事を待つ秒数（comm.conf では変えられない）
# ブローカーに接続したまま、確認応答が1件も来ない状態が何秒続いたら知らせるか（設定ずれの検出）。
# 件数では判断しない：圏外から戻った直後は未送信分を一度に送るので、まだ確認応答が
# 戻る時間がないのに「届いていない」と誤って知らせてしまう。実際には
# max(NO_ACK_WARN_SEC, RESEND_TIMEOUT × 2) 秒を使う（1回は再送して、それも来ないことを確かめる）
NO_ACK_WARN_SEC = 20

# ---- 受信側のパスワードと合言葉（comm.conf で設定する） ----
MQTT_USER = MQTT_PASSWORD = HTTP_TOKEN = ""

# ---- 送信に使う出口（Wi-Fi / LTE） ----
NET_IF = None         # None なら OS の経路のまま（Wi-Fi）。"wwan0" なら LTE だけを通す
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)   # Linux の値（Windows にはない）

# ---- 実験の名前（main で --run から設定する） ----
RUN = "test"


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")
