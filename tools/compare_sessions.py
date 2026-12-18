"""
tools/compare_sessions.py
複数のセッションの処理の重さ（FPS・処理時間・CPU・温度）と異常を並べて比べる。
例: 録画 ON（field_trial）と録画 OFF のモードを同じ場面で数分ずつ動かして、録画の負荷を測る。
仕様: docs/health_monitor_spec.md §7

使い方（プロジェクトフォルダで）:
  python3 tools/compare_sessions.py 20261211_161056 20261211_163012
  python3 tools/compare_sessions.py --last 2              # 新しい順に2つ
  python3 tools/compare_sessions.py --skip 120 ...        # 最初の120フレーム（起動直後）を除く（既定 60）

人が映っているフレーム（トラック数 > 0）と映っていないフレームは重さが違うので、分けて出す。
タグは起動した日時（YYYYMMDD_HHMMSS）。ログの新しい形（data/logs/<日付>/<時刻>/）と
古い平置き（timing_<タグ>.csv など）の両方を読む。
"""

import argparse
import csv
import glob
import json
import os
import statistics

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(PROJECT_DIR, "data", "logs")


NEW_NAMES = {"session": "session.json", "timing": "timing.csv", "health": "health.csv"}


def find_files(tag, log_dir):
    """タグ（例 20261211_161056）から session / timing / health のファイルを探す"""
    d, t = tag.split("_")
    for name in (t, t + "_replay"):                       # 新しい形: <日付>/<時刻>[_replay]/
        sdir = os.path.join(log_dir, f"{d[:4]}-{d[4:6]}-{d[6:]}", name)
        if os.path.isdir(sdir):
            return {k: (os.path.join(sdir, f) if os.path.exists(os.path.join(sdir, f)) else None)
                    for k, f in NEW_NAMES.items()}
    out = {}
    for kind in ("session", "timing", "health"):            # 古い平置き
        hits = sorted(glob.glob(os.path.join(log_dir, f"{kind}_{tag}.*"))
                      + glob.glob(os.path.join(log_dir, f"{kind}_replay_{tag}.*")))
        out[kind] = hits[0] if hits else None
    return out


def read_csv(path):
    if not path or not os.path.exists(path):
        return []
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def num(rows, key):
    vals = []
    for r in rows:
        try:
            vals.append(float(r[key]))
        except (KeyError, TypeError, ValueError):
            pass
    return vals


def mean(v):
    return statistics.mean(v) if v else None


def pct(v, p):
    if not v:
        return None
    v = sorted(v)
    return v[min(len(v) - 1, int(len(v) * p))]


def summarize(tag, log_dir, skip):
    files = find_files(tag, log_dir)
    if not files["timing"]:
        raise SystemExit(f"処理時間ログが見つかりません: {tag}（{log_dir} の <日付>/<時刻>/timing.csv か timing_{tag}.csv）"
                         "\n  ※ 2026-12-11 より前のライブは timing_log.csv に上書きされていたので比べられません")
    sess = json.load(open(files["session"], encoding="utf-8")) if files["session"] else {}
    cfg = sess.get("config", {})
    timing = read_csv(files["timing"])[skip:]
    people = [r for r in timing if r.get("num_track", "0") not in ("0", "")]
    empty = [r for r in timing if r.get("num_track", "0") in ("0", "")]
    health = read_csv(files["health"])
    h = sess.get("health", {})
    rec_frames = [r for r in timing if r.get("rec") == "1"]
    return {
        "セッション": tag,
        "モード": sess.get("config_mode", "-"),
        "録画": ("ON" if rec_frames else "OFF") if timing and "rec" in timing[0] else
                ("ON" if cfg.get("recording", {}).get("enable") else "OFF?"),
        "モデル / 解像度": f"{sess.get('model', '-')} / {cfg.get('model', {}).get('resolution', '-')}",
        "チップ": sess.get("hailo_arch", "-"),
        "フレーム数（人あり/なし）": f"{len(timing)}（{len(people)}/{len(empty)}）",
        "FPS 平均（全体）": mean(num(timing, "fps")),
        "FPS 平均（人あり）": mean(num(people, "fps")),
        "FPS 平均（人なし）": mean(num(empty, "fps")),
        "処理時間 平均 ms（人あり）": mean(num(people, "total_ms")),
        "処理時間 95% ms（人あり）": pct(num(people, "total_ms"), 0.95),
        "処理時間 平均 ms（人なし）": mean(num(empty, "total_ms")),
        "検出 平均 ms": mean(num(timing, "det_ms")),
        "追跡+ReID 平均 ms（人あり）": mean(num(people, "trk_reid_ms")),
        "CPU 平均 %": mean(num(health, "cpu_pct")),
        "CPU 最大コア 平均 %": mean(num(health, "cpu_max_core_pct")),
        "温度 最高 ℃": max(num(health, "temp_c"), default=None),
        "電源 最低 V": min(num(health, "ext5v_v"), default=None),
        "録画 保存できず": (num(health, "rec_dropped") or [None])[-1],
        "異常": ", ".join(f"{a['code']}({a['seconds']}s)" for a in h.get("alerts", [])) or
                ("なし" if h else "（ヘルス記録なし）"),
    }


def fmt(v):
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.1f}"
    return str(v)


def width(s):
    import unicodedata
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def main():
    ap = argparse.ArgumentParser(description="セッションの処理の重さを比べる")
    ap.add_argument("tags", nargs="*", help="セッションのタグ（例 20261211_161056）")
    ap.add_argument("--last", type=int, default=0, help="新しい順に N 個のセッションを比べる")
    ap.add_argument("--skip", type=int, default=60, help="先頭から除くフレーム数（起動直後。既定 60）")
    ap.add_argument("--log-dir", default=LOG_DIR)
    args = ap.parse_args()

    tags = list(args.tags)
    if args.last:
        paths = sorted(glob.glob(os.path.join(args.log_dir, "timing_*.csv"))
                       + glob.glob(os.path.join(args.log_dir, "*-*-*", "*", "timing.csv")),
                       key=os.path.getmtime)
        for p in paths[-args.last:]:
            if os.path.basename(p) == "timing.csv":       # <日付>/<時刻>[_replay]/timing.csv
                sdir = os.path.dirname(p)
                date = os.path.basename(os.path.dirname(sdir)).replace("-", "")
                tags.append(date + "_" + os.path.basename(sdir).replace("_replay", ""))
            else:
                tags.append(os.path.basename(p)[len("timing_"):-len(".csv")].replace("replay_", ""))
    if not tags:
        ap.error("セッションのタグか --last N を指定してください")

    rows = [summarize(t, args.log_dir, args.skip) for t in tags]
    keys = list(rows[0])
    kw = max(width(k) for k in keys) + 2
    cols = [[fmt(r[k]) for k in keys] for r in rows]
    cw = [max(width(c) for c in col) + 2 for col in cols]
    for i, k in enumerate(keys):
        line = k + " " * (kw - width(k))
        for col, w in zip(cols, cw):
            line += col[i] + " " * (w - width(col[i]))
        print(line.rstrip())
    if len(rows) >= 2:
        print()
        a, b = rows[0], rows[1]
        for k in ("FPS 平均（人あり）", "処理時間 平均 ms（人あり）", "CPU 平均 %"):
            if a[k] is not None and b[k] is not None and a[k]:
                print(f"{k}: {fmt(a[k])} → {fmt(b[k])}（{(b[k] - a[k]) / a[k]:+.1%}）")
        print("※ 同じ場面・同じ人数で比べること。人あり/なしの割合が大きく違うと比べにくい")


if __name__ == "__main__":
    main()
