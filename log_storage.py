"""
log_storage.py
録画・ログの保存先（日付フォルダ＋セッション時刻フォルダ）と、古い日付フォルダの削除。
仕様: docs/recording_rotation_spec.md

  data/logs/2026-12-18/143220/events.csv, session.json, timing.csv, health.csv, count.txt
  data/logs/2026-12-18/150102_replay/...        ← 再生のログ
  data/recordings/2026-12-18/143220/rec_001.mp4, rec_001_frames.csv, ...

Hailo・カメラには依存しない（PC でも動く）。
"""

import datetime
import os
import re
import shutil

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")      # 日付フォルダ（これに一致するものだけ消す対象にする）
TIME_RE = re.compile(r"^(\d{6})(_replay)?$")       # セッションフォルダ


def session_dir(root, start, replay=False):
    """root/<YYYY-MM-DD>/<HHMMSS>[_replay] のパスを返す（作らない）"""
    name = start.strftime("%H%M%S") + ("_replay" if replay else "")
    return os.path.join(root, start.strftime("%Y-%m-%d"), name)


def cleanup_old_date_dirs(root, keep_days, today=None):
    """root 直下の日付フォルダのうち、今日から keep_days 日前より古いものを消す。
    keep_days <= 0 なら何もしない（消さない）。
    消すのは YYYY-MM-DD の名前のフォルダだけ（平置きの古いファイルなどには触らない）。
    消したフォルダの名前のリストを返す。失敗しても例外は出さない（起動を止めない）。"""
    if keep_days <= 0 or not os.path.isdir(root):
        return []
    today = today or datetime.date.today()
    limit = today - datetime.timedelta(days=keep_days)
    removed = []
    for name in sorted(os.listdir(root)):
        path = os.path.join(root, name)
        if not DATE_RE.match(name) or not os.path.isdir(path) or os.path.islink(path):
            continue
        try:
            day = datetime.date.fromisoformat(name)
        except ValueError:
            continue
        if day >= limit:
            continue
        try:
            shutil.rmtree(path)
            removed.append(name)
        except OSError as e:
            print(f"⚠ 古いフォルダを消せませんでした: {path}（{e}）")
    return removed
