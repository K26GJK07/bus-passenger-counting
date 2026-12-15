"""乗降客数の入力：ダミーを作る（dummy）／計数システムの出力を読む（events）。

どちらも「outbox に入れる」ところまでを行い、送信には関わらない。
どちらのスレッドも stop（threading.Event）がセットされたら終わる。

--source events のとき（計数システム bus-passenger-counting との接続）：
  計数システムには一切手を加えず、出力する data/logs/events_*.csv を読むだけにする。
  - 1イベント＝1件として送る。entry→乗車1、exit→降車1、exit_cancel（降車の取り消し）→降車-1。
    reappear は人数が変わらないので送らない。
  - 計数時刻（counted_at）には、計数システムが判定を確定した時刻（confirmed_at）を使う。
  - どのファイルのどこまで読んだかを outbox に保存し、イベントの登録と同じトランザクションで
    書き込む。電源断で止まっても、再起動後は続きから読み、同じイベントを二重に登録しない。
  - その実験名で初めて起動したときは、すでにあるCSV（過去のセッション）は送らない。
  - 書きかけの行（改行で終わっていない行）は、書き終わるまで読まない。
"""
import csv
import glob
import io
import os
import random
from datetime import datetime

from config import now_iso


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
