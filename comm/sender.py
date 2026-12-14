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

設定ファイル（comm.conf、INI形式の [sender] セクション。例は comm.conf.example）：
  - 探す順番：--config で指定したもの → 環境変数 BUS_COMM_CONFIG → sender.py と同じフォルダの comm.conf
  - 優先順位：コマンドの引数 > 設定ファイル > 既定値
  - 送り先は IP アドレスではなく名前（例：test.mosquitto.org、将来はサーバーのドメイン名）で書く。
  - systemd で自動起動するときは install_service.sh を使う。

実験の名前（--run）ごとに番号は1から始まり、受信側も名前ごとに重複を判定する。
同じ名前で起動し直すと、前回の続き（未確認のデータの再送）から始まる。

--source events のとき（カウントシステム bus-passenger-counting との接続）：
  カウントシステムには一切手を加えず、出力する data/logs/events_*.csv を読むだけにする。
  - 1イベント＝1件として送る。entry→乗車1、exit→降車1、exit_cancel（降車の取り消し）→降車-1。
    reappear は人数が変わらないので送らない。
  - 計数時刻（counted_at）には、カウントシステムが判定を確定した時刻（confirmed_at）を使う。
  - どのファイルのどこまで読んだかを outbox に保存し、イベントの登録と同じトランザクションで
    書き込む。電源断で止まっても、再起動後は続きから読み、同じイベントを二重に登録しない。
  - その実験名で初めて起動したときは、すでにあるCSV（過去のセッション）は送らない。
  - 書きかけの行（改行で終わっていない行）は、書き終わるまで読まない。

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
import csv
import glob
import io
import json
import os
import random
import signal
import socket
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from urllib.parse import urlparse

import paho.mqtt.client as mqtt
import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection

# ---- 設定（PCのIPが変わったらここを直す） ----
PC_HOST = "192.168.11.10"
MQTT_PORT = 1883
HTTP_URL = f"http://{PC_HOST}:5000/counts"
TOPIC_DATA = "bus/1/counts"
TOPIC_ACK = "bus/1/ack"
CLIENT_ID = "bus1-pi"
# ↑ PC_HOST・MQTT_PORT・トピック・CLIENT_ID は --host / --port / --prefix で上書きできる
HTTP_PORT = 5000
RESEND_TIMEOUT = 10   # 送ってから何秒確認応答が来なければ送り直すか（1回目の待ち時間）
RESEND_MAX = 300      # 待ち時間の上限（秒）。再送のたびに待ち時間を2倍にし、ここで止める
BATCH = 50            # 1回のループで送る最大件数
HTTP_TIMEOUT = 5      # HTTPの返事を待つ秒数
MQTT_USER = MQTT_PASSWORD = HTTP_TOKEN = ""   # 受信側のパスワードと合言葉（comm.conf で設定する）
NET_IF = None         # 送信に使う出口。None なら OS の経路のまま（Wi-Fi）。"wwan0" なら LTE だけを通す
SO_BINDTODEVICE = getattr(socket, "SO_BINDTODEVICE", 25)   # Linux の値（Windows にはない）
KEEPALIVE = 15        # MQTTのキープアライブ（秒）。切断に気づくまでの時間に効く（標準は60秒）
ACK_GRACE = 3         # MQTTで確認応答が戻ってから、残りを再送するまで待つ秒数


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


class Outbox:
    """送信待ちの箱（SQLite）。複数のスレッドから使うのでロックで守る。"""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")   # 書き込みを確実にディスクへ（電源断対策）
        self.db.execute("""CREATE TABLE IF NOT EXISTS outbox (
            seq          INTEGER PRIMARY KEY AUTOINCREMENT,  -- 番号（再起動しても続きから）
            boarding     INTEGER,
            alighting    INTEGER,
            counted_at   TEXT,     -- 計数した時刻
            first_sent_at TEXT,    -- 最初に送った時刻
            last_sent_at REAL,     -- 最後に送った時刻（再送の判断用）
            send_count   INTEGER DEFAULT 0,  -- 何回送ったか（評価用）
            acked        INTEGER DEFAULT 0,  -- 確認応答が来たら1
            acked_at     TEXT,
            src_file     TEXT,     -- 以下は --source events のときだけ（どのイベントから作ったか）
            event_id     INTEGER,
            event_type   TEXT,
            ingested_at  TEXT,     -- CSVから読み取った時刻
            retry_at     REAL,     -- この時刻になったら再送する（受信側が動いていると分かったとき）
            UNIQUE (src_file, event_id))""")
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(outbox)")]
        for col, typ in (("retry_at", "REAL"),      # 前の版で作った outbox にも列を足す
                         ("group_start", "TEXT"),   # 停留所ごとにまとめたとき：最初の人の時刻
                         ("n_events", "INTEGER")):  # 停留所ごとにまとめたとき：まとめたイベントの数
            if col not in cols:
                self.db.execute(f"ALTER TABLE outbox ADD COLUMN {col} {typ}")
        # 停留所ごとにまとめる（group = gap）とき、まとめる前のイベントをここに保存する
        self.db.execute("""CREATE TABLE IF NOT EXISTS events_in (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            src_file    TEXT,
            event_id    INTEGER,
            event_type  TEXT,
            boarding    INTEGER,
            alighting   INTEGER,
            counted_at  TEXT,      -- 計数システムが確定した時刻
            counted_ts  REAL,      -- 同じ時刻（秒）。間があいたかの判断に使う
            ingested_at TEXT,
            seq         INTEGER,   -- まとめて outbox に入れたら、その番号（まだなら NULL）
            UNIQUE (src_file, event_id))""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS sources (
            file   TEXT PRIMARY KEY,   -- カウントシステムのCSV（ファイル名）
            offset INTEGER)            -- どこまで読んだか（バイト）""")
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        self.db.commit()

    def add(self, boarding, alighting):
        with self.lock:
            cur = self.db.execute(
                "INSERT INTO outbox(boarding, alighting, counted_at) VALUES (?,?,?)",
                (boarding, alighting, now_iso()))
            self.db.commit()
            return cur.lastrowid

    def check_meta(self, key, value):
        """1つの実験名の中で、入力（source）やまとめ方（group）が混ざらないようにする。"""
        with self.lock:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            if row is None:
                self.db.execute("INSERT INTO meta VALUES (?, ?)", (key, value))
                self.db.commit()
            elif row[0] != value:
                raise SystemExit(f"この実験名はすでに {key} = {row[0]} で使っています。"
                                 f"{key} = {value} にするなら、別の実験名（run）にしてください。")

    def check_source(self, source):
        self.check_meta("source", source)

    # ---- --source events 用 ----
    def first_start(self):
        """この実験名で初めての起動なら True を返し、印を付ける。"""
        with self.lock:
            if self.db.execute("SELECT 1 FROM meta WHERE key='started'").fetchone():
                return False
            self.db.execute("INSERT INTO meta VALUES ('started', ?)", (now_iso(),))
            self.db.commit()
            return True

    def offsets(self):
        with self.lock:
            return dict(self.db.execute("SELECT file, offset FROM sources").fetchall())

    def ingest(self, file, offset, records, group=False):
        """イベントの登録と「どこまで読んだか」を1つのトランザクションで保存する。
        records: (boarding, alighting, counted_at, event_id, event_type) のリスト。
        group=False：1イベント＝1件として outbox に入れ、追加した seq のリストを返す。
        group=True ：まとめ待ち（events_in）に入れ、追加したイベントの数を返す。"""
        with self.lock:
            seqs = []
            t = now_iso()
            for b, a, counted_at, eid, etype in records:
                if group:
                    cur = self.db.execute(
                        """INSERT OR IGNORE INTO events_in(src_file, event_id, event_type, boarding,
                           alighting, counted_at, counted_ts, ingested_at) VALUES (?,?,?,?,?,?,?,?)""",
                        (file, eid, etype, b, a, counted_at,
                         datetime.fromisoformat(counted_at).timestamp(), t))
                else:
                    cur = self.db.execute(
                        """INSERT OR IGNORE INTO outbox(boarding, alighting, counted_at,
                           src_file, event_id, event_type, ingested_at) VALUES (?,?,?,?,?,?,?)""",
                        (b, a, counted_at, file, eid, etype, t))
                if cur.rowcount == 1:
                    seqs.append(cur.lastrowid)
            self.db.execute("INSERT OR REPLACE INTO sources VALUES (?,?)", (file, offset))
            self.db.commit()
            return len(seqs) if group else seqs

    def close_groups(self, gap, max_len):
        """まとめ待ちのイベントを、停留所ごとのまとまりに分け、終わったまとまりを outbox に1件で入れる。
        - 前の人から gap 秒より長くあいたら、別の停留所とみなす
        - 1つのまとまりが max_len 秒を超えたら、そこで区切る（人が途切れないときのため）
        - 最後の人から gap 秒たったら、そのまとまりは終わり（バスが走り出した）とみなす
        時刻は計数システムが確定した時刻を使うので、電源断のあとにまとめて読んでも、停留所が混ざらない。
        まとまりの登録と、イベントへの番号付けは1つのトランザクションで行う（途中で電源が切れても二重にならない）。
        作った (seq, 乗車, 降車, 人数) のリストを返す。"""
        now = time.time()
        with self.lock:
            rows = self.db.execute(
                """SELECT id, boarding, alighting, counted_at, counted_ts FROM events_in
                   WHERE seq IS NULL ORDER BY counted_ts, id""").fetchall()
            groups, cur = [], []
            for r in rows:
                if cur and (r[4] - cur[-1][4] > gap or r[4] - cur[0][4] > max_len):
                    groups.append(cur)
                    cur = []
                cur.append(r)
            if cur and (now - cur[-1][4] > gap or now - cur[0][4] > max_len):
                groups.append(cur)   # 最後のまとまりも終わっている
            made = []
            for g in groups:
                b, a = sum(r[1] for r in g), sum(r[2] for r in g)
                c = self.db.execute(
                    """INSERT INTO outbox(boarding, alighting, counted_at, group_start, n_events,
                       ingested_at) VALUES (?,?,?,?,?,?)""",
                    (b, a, g[-1][3], g[0][3], len(g), now_iso()))
                seq = c.lastrowid
                self.db.executemany("UPDATE events_in SET seq=? WHERE id=?",
                                    [(seq, r[0]) for r in g])
                made.append((seq, b, a, len(g)))
            if made:
                self.db.commit()
            return made

    def waiting_events(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM events_in WHERE seq IS NULL").fetchone()[0]

    def due(self, retry):
        """今送るべきデータ。retry=False なら、まだ一度も送っていないものだけ。

        retry=True のとき（プローブ方式）：
          - まだ一度も送っていないもの
          - 受信側が動いていると分かって、再送の予定（retry_at）が来たもの
          - 確認応答待ちのうち一番古い1件だけ（待ち時間がたったら）。これを「プローブ」と呼ぶ。
        受信側が止まっている間に、待っている全件を何度も再送すると、MQTTではブローカーが
        全部の写しを預かってしまい、受信側が戻ったときに大量の重複が届く（LTEの通信量も使う）。
        そこで、確認応答が来ない間は1件だけで様子を見て、確認応答が戻ってから残りを再送する。"""
        with self.lock:
            if retry:
                # 待ち時間 = RESEND_TIMEOUT × 2^(送った回数−1)。ただし RESEND_MAX まで
                now = time.time()
                q = """SELECT seq, boarding, alighting, counted_at FROM outbox
                       WHERE acked=0 AND (
                         send_count=0
                         OR retry_at <= ?
                         OR (seq = (SELECT MIN(seq) FROM outbox WHERE acked=0 AND send_count>0)
                             AND ? - last_sent_at > MIN(? * (1 << MAX(send_count - 1, 0)), ?)))
                       ORDER BY seq LIMIT ?"""
                return self.db.execute(
                    q, (now, now, RESEND_TIMEOUT, RESEND_MAX, BATCH)).fetchall()
            q = """SELECT seq, boarding, alighting, counted_at FROM outbox
                   WHERE send_count=0 ORDER BY seq LIMIT ?"""
            return self.db.execute(q, (BATCH,)).fetchall()

    def mark_sent(self, seq):
        with self.lock:
            self.db.execute("""UPDATE outbox SET last_sent_at=?, send_count=send_count+1,
                               retry_at=NULL, first_sent_at=COALESCE(first_sent_at, ?) WHERE seq=?""",
                            (time.time(), now_iso(), seq))
            self.db.commit()

    def mark_acked(self, seq):
        with self.lock:
            self.db.execute("UPDATE outbox SET acked=1, acked_at=? WHERE seq=? AND acked=0",
                            (now_iso(), seq))
            self.db.commit()

    def release(self, sent_before, delay=0.0):
        """受信側が動いていると分かったとき（確認応答が来たとき）に、sent_before より前に送って
        確認応答が来ていないデータを、delay 秒後に再送する予定にする。
        すでに予定が入っているものは動かさない（確認応答が続けて来ても、再送が先延ばしにならない）。
        予定に入れた件数を返す。"""
        with self.lock:
            cur = self.db.execute(
                """UPDATE outbox SET retry_at=? WHERE acked=0 AND send_count>0
                   AND retry_at IS NULL AND last_sent_at < ?""",
                (time.time() + delay, sent_before))
            self.db.commit()
            return cur.rowcount

    def probe_now(self):
        """確認応答待ちのうち一番古い1件を、待ち時間なしで次のループで送る（再接続したとき）。"""
        with self.lock:
            cur = self.db.execute(
                """UPDATE outbox SET retry_at=? WHERE seq =
                   (SELECT MIN(seq) FROM outbox WHERE acked=0 AND send_count>0)""",
                (time.time(),))
            self.db.commit()
            return cur.rowcount

    def pending(self):
        with self.lock:
            return self.db.execute("SELECT COUNT(*) FROM outbox WHERE acked=0").fetchone()[0]


RUN = "test"   # 実験の名前（main で --run から設定する）


def to_msg(row):
    seq, b, a, t = row
    return {"run": RUN, "seq": seq, "boarding": b, "alighting": a, "counted_at": t}


# ---- 送信に使う出口（Wi-Fi / LTE） ----
# network = lte のとき、sender.py のソケットだけを LTE（wwan0）に縛り付ける（SO_BINDTODEVICE）。
# Pi のほかの通信（アップデートなど）は今までどおり Wi-Fi を通るので、LTE の通信量を無駄に使わない。
# 送り先の名前（ドメイン名）を IP アドレスに変える問い合わせ（DNS）は、今は OS の設定（Wi-Fi）を使う。

def bind_to_if(sock):
    if NET_IF:
        sock.setsockopt(socket.SOL_SOCKET, SO_BINDTODEVICE, NET_IF.encode())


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
        if not NET_IF:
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
            [(socket.SOL_SOCKET, SO_BINDTODEVICE, NET_IF.encode())] if NET_IF else [])
        super().init_poolmanager(*args, **kwargs)


# ---- MQTTで送る ----
class MqttSender:
    def __init__(self, outbox, retry):
        self.outbox, self.retry = outbox, retry
        self.client = BoundMqttClient(mqtt.CallbackAPIVersion.VERSION2, client_id=CLIENT_ID)
        if MQTT_USER:
            self.client.username_pw_set(MQTT_USER, MQTT_PASSWORD)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message
        self.client.reconnect_delay_set(min_delay=1, max_delay=30)
        self.client.connect_async(PC_HOST, MQTT_PORT, keepalive=KEEPALIVE)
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
        c.subscribe(TOPIC_ACK, qos=1)
        if self.retry and self.outbox.probe_now():
            # 再接続したら、まず一番古い1件をすぐ再送する。その確認応答が来たら残りも再送する
            print(f"[{now_iso()}] 再接続したので、確認応答待ちの一番古い1件をすぐ再送する", flush=True)

    def on_disconnect(self, c, u, flags, reason_code, props):
        print(f"[{now_iso()}] ブローカーから切断: {reason_code}")

    def on_message(self, c, u, msg):   # 確認応答
        try:
            d = json.loads(msg.payload)
            if d.get("run", "test") == RUN:   # 別の実験の確認応答は無視する
                self.outbox.mark_acked(d["seq"])
                # 受信側が動いている。RESEND_TIMEOUT 秒より前に送って確認応答が来ていないものは、
                # ACK_GRACE 秒後に再送する（ブローカーが預かっていた分の確認応答が続けて来る
                # ことがあるので、少し待ってから、まだ来ていないものだけ送る）
                n = self.outbox.release(time.time() - RESEND_TIMEOUT, ACK_GRACE)
                if n:
                    print(f"[{now_iso()}] 確認応答が戻ったので、{n} 件を {ACK_GRACE:g} 秒後に再送する",
                          flush=True)
        except Exception as e:
            print("確認応答の形式エラー:", e)

    def send(self):
        if not self.client.is_connected():
            return 0
        rows = self.outbox.due(self.retry)
        qos = 1 if self.retry else 0
        for row in rows:
            self.client.publish(TOPIC_DATA, json.dumps(to_msg(row)), qos=qos)
            self.outbox.mark_sent(row[0])
            if not self.retry:   # 再送なし：送ったら終わり（確認応答を待たない）
                self.outbox.mark_acked(row[0])
        return len(rows)


# ---- HTTPで送る ----
class HttpSender:
    def __init__(self, outbox, retry):
        self.outbox, self.retry = outbox, retry
        self.session = requests.Session()
        self.session.mount("http://", BoundAdapter())
        self.session.mount("https://", BoundAdapter())
        if HTTP_TOKEN:
            self.session.headers["Authorization"] = f"Bearer {HTTP_TOKEN}"

    def send(self):
        rows = self.outbox.due(self.retry)
        if not rows:
            return 0
        t0 = time.time()
        for row in rows:
            self.outbox.mark_sent(row[0])
        if not self.retry:   # 再送なし：送ったら終わり
            for row in rows:
                self.outbox.mark_acked(row[0])
        try:
            r = self.session.post(HTTP_URL, json=[to_msg(x) for x in rows], timeout=HTTP_TIMEOUT)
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
            print(f"[{now_iso()}] HTTP送信失敗: {type(e).__name__}")
        return len(rows)


def dummy_counter(outbox, interval, total, stop):
    """ダミーの乗降客数を作る（本番では小野のカウントシステムから受け取る部分）"""
    n = 0
    while not stop.is_set() and (total is None or n < total):
        seq = outbox.add(random.randint(0, 3), random.randint(0, 3))
        n += 1
        print(f"[{now_iso()}] 計数 seq={seq}（未確認 {outbox.pending()} 件）")
        stop.wait(interval)
    print(f"[{now_iso()}] ダミーの生成を終了（{n} 件）")


# カウントシステムのイベント → (乗車, 降車) の増減。ここに無い種類（reappear）は送らない
EVENT_DELTA = {"entry": (1, 0), "exit": (0, 1), "exit_cancel": (0, -1)}


def to_iso(text):
    """カウントシステムの時刻 '2026-12-04 15:30:12.345'（Piの現地時刻）を ISO 形式にする。"""
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S.%f").astimezone().isoformat(
        timespec="milliseconds")


def read_new_events(path, offset):
    """path の offset バイト目以降で、改行まで書き終わった行を読む。
    (新しい offset, [(乗車, 降車, 計数時刻, event_id, 種類), ...]) を返す。"""
    with open(path, "rb") as f:   # 読むだけ（カウントシステムのファイルは変更しない）
        header = f.readline()
        if not header.endswith(b"\n"):
            return offset, []          # ヘッダもまだ書き終わっていない
        start = max(offset, len(header))
        f.seek(start)
        data = f.read()
    end = data.rfind(b"\n") + 1        # 最後の改行まで（書きかけの行は次回）
    if end == 0:
        return start, []
    fields = next(csv.reader([header.decode("utf-8").strip()]))
    records = []
    for row in csv.DictReader(io.StringIO(data[:end].decode("utf-8")), fieldnames=fields):
        delta = EVENT_DELTA.get(row.get("type"))
        if delta is None:
            continue
        try:
            records.append((delta[0], delta[1], to_iso(row["confirmed_at"]),
                            int(row["event_id"]), row["type"]))
        except (ValueError, KeyError, TypeError) as e:   # 電源断で壊れた行など
            print(f"[{now_iso()}] 読めない行を飛ばす（{os.path.basename(path)}）: {e}")
    return start + end, records


def event_source(outbox, log_dir, stop, group=False, gap=30.0, max_len=300.0):
    """カウントシステムの data/logs/events_*.csv を1秒ごとに見て、新しいイベントを outbox に入れる。
    group=True のときは、停留所ごとにまとめてから入れる（Outbox.close_groups）。"""
    def live_files():   # 再生モード（events_replay_*.csv）は実際の乗降ではないので除く
        return sorted(p for p in glob.glob(os.path.join(log_dir, "events_*.csv"))
                      if not os.path.basename(p).startswith("events_replay_"))

    if outbox.first_start():
        # 初めての起動：今あるCSV（過去のセッション）は送らず、今の末尾から読み始める
        for p in live_files():
            outbox.ingest(os.path.basename(p), os.path.getsize(p), [])
        print(f"[{now_iso()}] 初回起動：既存のCSV {len(live_files())} 個は送らない")
    print(f"[{now_iso()}] カウントシステムの出力を監視: {log_dir}"
          + (f"（停留所ごとにまとめる：{gap:g}秒あいたら区切る、最長{max_len:g}秒）" if group
             else "（1人ずつ送る）"))

    while not stop.is_set():
        known = outbox.offsets()
        for p in live_files():
            name = os.path.basename(p)
            try:
                new_offset, records = read_new_events(p, known.get(name, 0))
            except OSError as e:
                print(f"[{now_iso()}] 読み取りエラー {name}: {e}")
                continue
            if new_offset != known.get(name) or records:
                if group:
                    n = outbox.ingest(name, new_offset, records, group=True)
                    if n:
                        print(f"[{now_iso()}] 乗降 {n} 件（{name}）（まとめ待ち {outbox.waiting_events()} 件）")
                else:
                    for seq in outbox.ingest(name, new_offset, records):
                        print(f"[{now_iso()}] 計数 seq={seq}（{name}）（未確認 {outbox.pending()} 件）")
        if group:
            for seq, b, a, n in outbox.close_groups(gap, max_len):
                print(f"[{now_iso()}] 停留所 seq={seq} 乗車={b} 降車={a}（{n} 件をまとめた）"
                      f"（未確認 {outbox.pending()} 件）", flush=True)
        stop.wait(1)


HERE = os.path.dirname(os.path.abspath(__file__))

# 設定の既定値（設定ファイルの [sender] セクションで上書きでき、さらにコマンドの引数で上書きできる）
DEFAULTS = {
    "method": "",            # mqtt / http（必須）
    "host": PC_HOST,         # 送り先の名前（IPでもよいが、製品では名前で書く）
    "mqtt_port": str(MQTT_PORT),
    "http_port": str(HTTP_PORT),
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
    "resend_timeout": str(RESEND_TIMEOUT),
    "resend_max": str(RESEND_MAX),
    "keepalive": str(KEEPALIVE),
    "network": "wifi",       # wifi（OS の経路のまま）／ lte（LTE だけを通す）
    "lte_if": "wwan0",       # LTE の出口の名前
    "ack_grace": str(ACK_GRACE),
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
    return s, conf


def main():
    global RUN, PC_HOST, MQTT_PORT, HTTP_URL, TOPIC_DATA, TOPIC_ACK, CLIENT_ID
    global MQTT_USER, MQTT_PASSWORD, HTTP_TOKEN
    global RESEND_TIMEOUT, RESEND_MAX, KEEPALIVE, ACK_GRACE, NET_IF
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
    RUN = s["run"]
    PC_HOST, MQTT_PORT = s["host"], int(s["mqtt_port"])
    HTTP_URL = s["http_url"] or f"http://{PC_HOST}:{int(s['http_port'])}/counts"
    TOPIC_DATA, TOPIC_ACK = f"{s['prefix']}/counts", f"{s['prefix']}/ack"
    if s["prefix"] != "bus/1":   # 公開ブローカーでは client_id も他人と重ならないようにする
        CLIENT_ID = s["prefix"].replace("/", "-") + "-bus"
    RESEND_TIMEOUT, RESEND_MAX = float(s["resend_timeout"]), float(s["resend_max"])
    KEEPALIVE = int(s["keepalive"])
    MQTT_USER, MQTT_PASSWORD, HTTP_TOKEN = s["mqtt_user"], s["mqtt_password"], s["http_token"]
    NET_IF = s["lte_if"] if s["network"] == "lte" else None
    ACK_GRACE = float(s["ack_grace"])
    interval = float(s["interval"])
    total = int(s["total"]) if s["total"] else None
    data_dir = os.path.expanduser(s["data_dir"] or HERE)
    os.makedirs(data_dir, exist_ok=True)

    outbox = Outbox(os.path.join(data_dir, f"outbox_{method}_{RUN}.db"))
    if not args.no_dummy or s["source"] == "events":   # --no-dummy（残りを送るだけ）は対象外
        outbox.check_source(s["source"])
        if s["source"] == "events":
            outbox.check_meta("group", s["group"])
    sender = MqttSender(outbox, retry) if method == "mqtt" else HttpSender(outbox, retry)
    dest = f"{PC_HOST}:{MQTT_PORT}（{TOPIC_DATA}）" if method == "mqtt" else HTTP_URL
    print(f"設定ファイル={conf or 'なし'} 方式={method} 送り先={dest} 実験={RUN} "
          f"入力={s['source']} 再送={'あり' if retry else 'なし'} 未確認={outbox.pending()} 件から開始",
          flush=True)
    rhost = PC_HOST if method == "mqtt" else (urlparse(HTTP_URL).hostname or PC_HOST)
    rport = MQTT_PORT if method == "mqtt" else (urlparse(HTTP_URL).port or 80)
    print(f"通信={s['network']}{'（' + NET_IF + ' だけを通す）' if NET_IF else '（OS の経路のまま）'} "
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
