"""送信の部分だけ：MQTTで送る／HTTPで送る、と、送信に使う出口（Wi-Fi / LTE）。

一時保存・再送・重複の排除は outbox.py に置いてあり、2つの方式で共通。
ここが MQTT と HTTP で違う唯一の部分なので、同じ条件で2方式を比べられる
（設計方針「通信方式に依存しない」）。

どちらの送信クラスも次の2つだけを約束する：
  __init__(outbox, retry)   送り先につなぐ準備をする
  send()                   今送るべきデータを送り、送った件数を返す
"""
import json
import socket
import subprocess
import time

import paho.mqtt.client as mqtt
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection

import config
from config import now_iso


def to_msg(row):
    seq, b, a, t = row
    return {"run": config.RUN, "seq": seq, "boarding": b, "alighting": a, "counted_at": t}


def to_payload(chunk):
    """1通（1リクエスト）に入れる中身。1件なら今までどおり単体、2件以上なら配列にする。
    msg_max = 1 のときは、これまでと1バイトも変わらない形で送る。"""
    return to_msg(chunk[0]) if len(chunk) == 1 else [to_msg(r) for r in chunk]


def chunks(rows, size):
    """rows を size 件ずつに分ける。MQTT と HTTP で同じ分け方を使うための共通処理。

    これを2方式で共通にしないと、片方だけがヘッダーの大きさを何件かで分担することになり、
    通信量の比較が「通信方式の差」ではなく「まとめ方の差」になってしまう。
    """
    size = max(1, size)
    return [rows[i:i + size] for i in range(0, len(rows), size)]


# ---- 送信に使う出口（Wi-Fi / LTE） ----
# network = lte のとき、sender.py のソケットだけを LTE（wwan0）に縛り付ける（SO_BINDTODEVICE）。
# Pi のほかの通信（アップデートなど）は今までどおり Wi-Fi を通るので、LTE の通信量を無駄に使わない。
# 送り先の名前（ドメイン名）を IP アドレスに変える問い合わせ（DNS）は、今は OS の設定（Wi-Fi）を使う。

def bind_to_if(sock):
    if config.NET_IF:
        sock.setsockopt(socket.SOL_SOCKET, config.SO_BINDTODEVICE, config.NET_IF.encode())


def iface_of_ip(ip):
    """自分の IP アドレスから、出口の名前（wlan0 / wwan0 など）を調べる。"""
    try:
        out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True,
                             text=True, timeout=3).stdout
        for line in out.splitlines():   # 例：3: wlan0    inet 192.168.11.11/24 ...
            f = line.split()
            if len(f) >= 4 and f[3].split("/")[0] == ip:
                return f[1]
    except (OSError, subprocess.SubprocessError):
        pass
    return "?"


def route_check(host, port):
    """host へ送るとき、どの出口を通るかを調べる（UDP の connect は何も送らない）。"""
    try:
        ip = socket.getaddrinfo(host, port, socket.AF_INET)[0][4][0]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            bind_to_if(s)
            s.connect((ip, port))
            local = s.getsockname()[0]
        return f"{iface_of_ip(local)}（{local} → {ip}）"
    except OSError as e:
        return f"不明（{e}）"


class BoundMqttClient(mqtt.Client):
    """paho の接続を作る部分だけを差し替えて、ソケットを NET_IF に縛り付ける。"""

    def _create_socket_connection(self):
        if not config.NET_IF:
            return super()._create_socket_connection()
        err = None
        for family, stype, proto, _, addr in socket.getaddrinfo(
                self._host, self._port, socket.AF_INET, socket.SOCK_STREAM):
            sock = socket.socket(family, stype, proto)
            try:
                bind_to_if(sock)
                sock.settimeout(self._connect_timeout)
                sock.connect(addr)
                return sock
            except OSError as e:
                sock.close()
                err = e
        raise err or OSError("送り先の IP アドレスが見つかりません")


class BoundAdapter(HTTPAdapter):
    """requests（HTTP）のソケットを NET_IF に縛り付ける。"""

    def init_poolmanager(self, *args, **kwargs):
        kwargs["socket_options"] = HTTPConnection.default_socket_options + (
            [(socket.SOL_SOCKET, config.SO_BINDTODEVICE, config.NET_IF.encode())]
            if config.NET_IF else [])
        super().init_poolmanager(*args, **kwargs)


# ---- MQTTで送る ----
class MqttSender:
    def __init__(self, outbox, retry):
        self.outbox, self.retry = outbox, retry
        # 「つながっているのに確認応答が来ない」を見つけるための記録（この起動の間だけ）
        self.sent_since_start = 0
        self.first_send_mono = None  # つないでから最初に送った時刻（monotonic）。接続のたびに消す
        self.ack_seen = False        # on_message（paho のスレッド）が立てる
        self.warned_no_ack = False
        self.recovered_logged = False
        self.client = BoundMqttClient(mqtt.CallbackAPIVersion.VERSION2,
                                      client_id=config.CLIENT_ID)
        if config.MQTT_USER:
            self.client.username_pw_set(config.MQTT_USER, config.MQTT_PASSWORD)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.connect_async(config.PC_HOST, config.MQTT_PORT, keepalive=config.KEEPALIVE)
        self.client.loop_start()   # 切れても自動で再接続する

    def on_connect(self, c, u, flags, reason_code, props):
        if reason_code.is_failure:   # パスワードが違うなど。paho が間をあけてつなぎ直す
            print(f"[{now_iso()}] ブローカーに断られた: {reason_code}", flush=True)
            return
        try:   # 実際に使っている出口を表示する（Wi-Fi か LTE か）
            local = c.socket().getsockname()[0]
            via = f"{iface_of_ip(local)}（{local}）"
        except (OSError, AttributeError):
            via = "?"
        print(f"[{now_iso()}] ブローカーに接続: {reason_code} 出口={via}", flush=True)
        # 「確認応答が来ない」を測り直す。圏外の時間は数えない（数えると、戻った直後に誤って知らせる）
        self.first_send_mono = None
        c.subscribe(config.TOPIC_ACK, qos=1)
        if self.retry and self.outbox.probe_now():
            # 再接続したら、まず一番古い1件をすぐ再送する。その確認応答が来たら残りも再送する
            print(f"[{now_iso()}] 再接続したので、確認応答待ちの一番古い1件をすぐ再送する", flush=True)

    def on_disconnect(self, c, u, flags, reason_code, props):
        print(f"[{now_iso()}] ブローカーから切断: {reason_code}")

    def on_message(self, c, u, msg):   # 確認応答
        try:
            d = json.loads(msg.payload)
            # 別の実験の確認応答でも、受信側がこのトピックにいることは分かる（下の警告の判定用）
            self.ack_seen = True
            if d.get("run", "test") == config.RUN:   # 別の実験の確認応答は無視する
                # seqs（まとめて確認）と seq（1件）の両方を受け付ける
                for seq in d.get("seqs") or ([d["seq"]] if "seq" in d else []):
                    self.outbox.mark_acked(seq)
                # 受信側が動いている。RESEND_TIMEOUT 秒より前に送って確認応答が来ていないものは、
                # ACK_GRACE 秒後に再送する（ブローカーが預かっていた分の確認応答が続けて来る
                # ことがあるので、少し待ってから、まだ来ていないものだけ送る）
                n = self.outbox.release(time.time() - config.RESEND_TIMEOUT, config.ACK_GRACE)
                if n:
                    print(f"[{now_iso()}] 確認応答が戻ったので、{n} 件を "
                          f"{config.ACK_GRACE:g} 秒後に再送する", flush=True)
        except Exception as e:
            print("確認応答の形式エラー:", e)

    def send(self):
        if not self.client.is_connected():
            return 0
        rows = self.outbox.due(self.retry)
        qos = 1 if self.retry else 0
        for chunk in chunks(rows, config.MSG_MAX):
            self.client.publish(config.TOPIC_DATA, json.dumps(to_payload(chunk)), qos=qos)
            for row in chunk:
                self.outbox.mark_sent(row[0])
                if not self.retry:   # 再送なし：送ったら終わり（確認応答を待たない）
                    self.outbox.mark_acked(row[0])
        if rows and self.first_send_mono is None:
            self.first_send_mono = time.monotonic()
        self.sent_since_start += len(rows)
        self.warn_if_no_ack()
        return len(rows)

    def warn_if_no_ack(self):
        """ブローカーにつながったまま確認応答が1件も来ない状態が続いたら、一度だけ知らせる。

        圏外ならこの関数までは来ない（send() の先頭で is_connected() が False になり、すぐ戻る）。
        つまりここで確認応答が0件なら、通信ではなく設定の問題である可能性が高い。
        いちばん多いのは、受信側の prefix がずれていて別のトピックを購読していること。
        MQTTのトピックは完全一致で、しかも購読者が1人もいなくてもブローカーは PUBACK を返すので、
        送信側からは「送れている」ように見えてしまい、放っておくと圏外と見分けがつかない。

        件数だけで判断してはいけない。圏外から戻った直後は、たまっていた未送信のデータを
        1回のループでまとめて送るので、何十件も送った直後になる。その時点ではまだ確認応答が
        戻る時間がないので、件数だけを見ると、正しく届いているのに誤って知らせてしまう。
        そこで、つないでから最初に送った時刻を覚えておき、そこから十分な時間
        （再送のタイムアウトの2倍。1回は再送して、その確認応答も来ないと確かめてから）が
        過ぎてもなお1件も来ないときだけ知らせる。
        その時刻は接続のたびに消す（圏外だった時間を数えると、戻った直後に誤って知らせるため）。
        時計は monotonic を使う。起動直後に NTP が時刻を飛ばしても誤らないようにするため。
        """
        if not self.retry or self.first_send_mono is None:
            return
        if self.ack_seen:
            if self.warned_no_ack and not self.recovered_logged:   # さきほどの★を取り消す
                self.recovered_logged = True
                print(f"[{now_iso()}] 確認応答が来ました（さきほどの★は取り消します）"
                      f"（未確認 {self.outbox.pending()} 件）", flush=True)
            return
        if self.warned_no_ack:
            return
        wait = max(config.NO_ACK_WARN_SEC, 2 * config.RESEND_TIMEOUT)
        if time.monotonic() - self.first_send_mono < wait:
            return
        self.warned_no_ack = True
        print(f"[{now_iso()}] ★ ブローカーには接続できているのに、確認応答が "
              f"{wait:g} 秒のあいだ1件も来ていません（{self.sent_since_start} 件送信）。\n"
              f"    送信側：{config.TOPIC_DATA} へ送信、{config.TOPIC_ACK} を購読（prefix = {config.PREFIX}）\n"
              f"    受信側が別のトピックを見ていないか、receiver.conf の prefix を確かめてください。\n"
              f"    受信側が動いていないだけなら、圏外と同じようにこのまま保存して待ちます。", flush=True)


# ---- HTTPで送る ----
class HttpSender:
    def __init__(self, outbox, retry):
        self.outbox, self.retry = outbox, retry
        self.session = requests.Session()
        self.session.mount("http://", BoundAdapter())
        self.session.mount("https://", BoundAdapter())
        if config.HTTP_TOKEN:
            self.session.headers["Authorization"] = f"Bearer {config.HTTP_TOKEN}"

    def send(self):
        rows = self.outbox.due(self.retry)
        if not rows:
            return 0
        done = 0
        # MQTT と同じ分け方で、1リクエストに msg_max 件ずつ入れる
        for chunk in chunks(rows, config.MSG_MAX):
            t0 = time.time()
            for row in chunk:
                self.outbox.mark_sent(row[0])
            if not self.retry:   # 再送なし：送ったら終わり
                for row in chunk:
                    self.outbox.mark_acked(row[0])
            try:
                r = self.session.post(config.HTTP_URL, json=to_payload(chunk),
                                      timeout=config.HTTP_TIMEOUT)
                if r.status_code != 200:   # 401 なら合言葉が違う
                    print(f"[{now_iso()}] HTTP受信側に断られた: {r.status_code}", flush=True)
                if self.retry and r.status_code == 200:
                    for seq in r.json().get("acked", []):
                        self.outbox.mark_acked(seq)
                    # 届くようになったので、前に送って失敗したデータを待ち時間なしで送り直す
                    # （HTTPは返事に確認応答が入っているので、MQTTのように待つ必要はない）
                    n = self.outbox.release(t0)
                    if n:
                        print(f"[{now_iso()}] 通信が戻ったので {n} 件をすぐ再送する", flush=True)
            except requests.RequestException as e:
                # 1つ失敗したら、このループでは残りも送らない（圏外のとき、タイムアウト待ちで
                # 1秒のループが何十秒も止まってしまうため）。次のループでまた送る
                print(f"[{now_iso()}] HTTP送信失敗: {type(e).__name__}"
                      f"（残り {len(rows) - done - len(chunk)} 件は次のループで送ります）")
                break
            done += len(chunk)
        return done
