"""送信待ちの箱（SQLite）：一時保存・重複の排除・再送の決まり。

本研究の通信機構の中心。通信方式（MQTT / HTTP）から切り離してあるので、
MQTTでもHTTPでも同じ仕組みがそのまま使われる（設計方針「通信方式に依存しない」）。
送信そのものは senders.py が行う。
"""
import sqlite3
import threading
import time
from datetime import datetime

import config
from config import now_iso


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
                    q, (now, now, config.RESEND_TIMEOUT, config.RESEND_MAX,
                        config.BATCH)).fetchall()
            q = """SELECT seq, boarding, alighting, counted_at FROM outbox
                   WHERE send_count=0 ORDER BY seq LIMIT ?"""
            return self.db.execute(q, (config.BATCH,)).fetchall()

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
