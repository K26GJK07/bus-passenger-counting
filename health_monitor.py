"""
health_monitor.py
ヘルス監視（電源・温度・CPU・カメラ・録画）。仕様: docs/health_monitor_spec.md

別スレッドで動き、メインの処理（process_frame）からは「最後のフレームの時刻」と
「5秒に1回の縮小画像」を受け取るだけ。Hailo・カメラには依存しない（PC でも import できる）。
"""

import csv
import os
import re
import shutil
import subprocess
import threading
import time
import datetime

import numpy as np

# 判定の目安（まずこの値で作り、使ってみて調整する。docs/health_monitor_spec.md §4）
STALL_SEC        = 3.0     # 最後のフレームからこの秒数 → camera_stall
FROZEN_SEC       = 10.0    # 同じ縮小画像がこの秒数続く → camera_frozen
DARK, BRIGHT     = 10, 245 # 縮小画像の明るさの平均
REC_DROP_RATIO   = 0.05    # 直近の間隔で保存できなかった割合
DISK_MARGIN_GB   = 2.0     # 録画停止の値 + これ未満 → disk_low
HOT_C            = 80.0
TICK_SEC         = 1.0     # カメラ・録画の判定の間隔（電源・温度・CPU は interval_sec ごと）

# 異常のコード → (重さ, 表示名)。重さ: "error"（赤） / "warn"（黄）
ALERTS = {
    "camera_stall":  ("error", "カメラから映像が来ていません"),
    "camera_frozen": ("error", "映像が固まっています（同じ画像が続いています）"),
    "camera_dark":   ("warn",  "映像が真っ黒です"),
    "camera_bright": ("warn",  "映像が真っ白です"),
    "rec_stopped":   ("error", "録画が止まりました"),
    "rec_drop":      ("warn",  "録画で保存できないフレームが多いです"),
    "disk_low":      ("warn",  "空き容量が少なくなっています"),
    "undervoltage":  ("error", "低電圧が起きました（電源不足）"),
    "throttled":     ("warn",  "速度制限（スロットル）が起きました"),
    "hot":           ("warn",  "温度が高いです"),
}
LATCHED = {"undervoltage", "throttled"}   # 一度起きたら終了まで「起きた」と表示する

CSV_FIELDS = ["timestamp", "temp_c", "throttled_hex", "ext5v_v", "cpu_pct", "cpu_max_core_pct",
              "frame_age_s", "frames", "fps", "brightness", "frozen_s",
              "rec_active", "rec_saved", "rec_dropped", "disk_free_gb", "alerts"]


# ============================================================
# 信号の読み取り（Pi 以外では None を返す）
# ============================================================
def read_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as fh:
            return int(fh.read().strip()) / 1000.0
    except (OSError, ValueError):
        return None


def _vcgencmd(*args):
    try:
        return subprocess.run(["vcgencmd", *args], capture_output=True, text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def read_throttled():
    out = _vcgencmd("get_throttled")
    m = re.search(r"throttled=(0x[0-9a-fA-F]+)", out or "")
    return int(m.group(1), 16) if m else None


_ADC_RE = re.compile(r"^\s*(\S+)_([AV])\s+\w+\(\d+\)=([\d.]+)[AV]", re.M)


def read_pmic():
    """(EXT5V の電圧, Pi本体の電力 W) を返す"""
    out = _vcgencmd("pmic_read_adc")
    if not out:
        return None, None
    amps, volts = {}, {}
    for name, kind, val in _ADC_RE.findall(out):
        (amps if kind == "A" else volts)[name] = float(val)
    power = sum(a * volts[n] for n, a in amps.items() if n in volts) if amps else None
    return volts.get("EXT5V"), power


def read_cpu_times():
    """[(busy, total), ...]（先頭が全体、続いて各コア）"""
    try:
        out = []
        with open("/proc/stat") as fh:
            for line in fh:
                if not line.startswith("cpu"):
                    break
                v = [int(x) for x in line.split()[1:]]
                idle = v[3] + (v[4] if len(v) > 4 else 0)
                out.append((sum(v) - idle, sum(v)))
        return out
    except (OSError, ValueError):
        return None


def cpu_percent(prev, cur):
    """(全体 %, いちばん忙しいコア %)"""
    if not prev or not cur or len(prev) != len(cur):
        return None, None
    pcts = []
    for (b0, t0), (b1, t1) in zip(prev, cur):
        pcts.append(100.0 * (b1 - b0) / (t1 - t0) if t1 > t0 else 0.0)
    return pcts[0], (max(pcts[1:]) if len(pcts) > 1 else pcts[0])


def fmt_time(t):
    return datetime.datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M:%S")


# ============================================================
# 監視スレッド
# ============================================================
class HealthMonitor:
    """
    state_fn() はメインの処理の状態を dict で返す関数:
      last_frame_time, frames, fps, thumb（縮小画像 or None）, thumb_time,
      rec_enabled, rec_active, rec_saved, rec_dropped, rec_file, record_dir
    """

    def __init__(self, state_fn, interval_sec=5, log_path=None, log_pi_power=False, min_free_gb=2.0):
        self.state_fn       = state_fn
        self.interval_sec   = interval_sec
        self.log_path       = log_path
        self.log_pi_power   = log_pi_power
        self.min_free_gb    = min_free_gb
        self.started_at     = time.time()
        self.snapshot       = {}          # /status.json 用（丸ごと差し替えるのでロック不要）
        self.active         = {}          # code → 始まった時刻
        self.history        = []          # [{code, start, end, seconds}]
        self._stop          = threading.Event()
        self._thread        = None
        self._csv_file      = None
        self._csv           = None
        # 起動前から立っているラッチは除く（docs/health_monitor_spec.md §2）
        t = read_throttled()
        self._latch_base    = (t or 0) & 0xF0000
        self._cpu_prev      = read_cpu_times()
        self._prev_thumb    = None
        self._prev_thumb_t  = None
        self._frozen_since  = None
        self._rec_prev      = None
        self._sys           = {}          # 電源・温度・CPU の最新値
        self._sys_t         = 0.0
        # 集計
        self.max_temp, self.min_ext5v = None, None
        self._cpu_sum, self._cpu_n   = 0.0, 0

    # ── 開始・終了 ─────────────────────────────────────
    def start(self):
        if self.log_path:
            os.makedirs(os.path.dirname(self.log_path), exist_ok=True)
            self._csv_file = open(self.log_path, "w", encoding="utf-8", newline="")
            fields = CSV_FIELDS + (["pi_power_w"] if self.log_pi_power else [])
            self._csv = csv.DictWriter(self._csv_file, fieldnames=fields)
            self._csv.writeheader()
            self._csv_file.flush()
            print(f"✓ ヘルスログ: {self.log_path}")
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        now = time.time()
        for code in list(self.active):
            self._end(code, now, quiet=True)
        if self._csv_file:
            self._csv_file.close()
            self._csv_file = None

    def summary(self):
        """セッションJSON に残す要約"""
        return {
            "max_temp_c": self.max_temp,
            "min_ext5v_v": self.min_ext5v,
            "cpu_pct_mean": round(self._cpu_sum / self._cpu_n, 1) if self._cpu_n else None,
            "undervoltage_occurred": any(a["code"] == "undervoltage" for a in self.history),
            "throttled_occurred": any(a["code"] == "throttled" for a in self.history),
            "alerts": self.history,
        }

    # ── 異常の始まり・終わり ─────────────────────────────
    def _begin(self, code, now, detail=""):
        if code in self.active:
            return
        self.active[code] = now
        level, label = ALERTS[code]
        mark = "✖" if level == "error" else "⚠"
        print(f"{mark} [{datetime.datetime.fromtimestamp(now):%H:%M:%S}] {code} 開始: {label}"
              + (f"（{detail}）" if detail else ""))

    def _end(self, code, now, quiet=False):
        start = self.active.pop(code, None)
        if start is None:
            return
        sec = round(now - start, 1)
        self.history.append({"code": code, "start": fmt_time(start), "end": fmt_time(now), "seconds": sec})
        if not quiet:
            print(f"✓ [{datetime.datetime.fromtimestamp(now):%H:%M:%S}] {code} 終了（{sec}秒間）")

    def _set(self, code, on, now, detail=""):
        if on:
            self._begin(code, now, detail)
        elif code not in LATCHED:
            self._end(code, now)

    # ── 本体 ────────────────────────────────────────────
    def _run(self):
        next_row = time.time()
        while not self._stop.wait(TICK_SEC):
            now = time.time()
            try:
                if now - self._sys_t >= self.interval_sec or not self._sys:
                    self._sample_system(now)
                cam = self._check(now)
                if now >= next_row:
                    self._write_row(now, cam)
                    next_row = now + self.interval_sec
            except Exception as e:       # 監視が落ちても計測は止めない
                print(f"⚠ ヘルス監視でエラー: {e}")

    def _sample_system(self, now):
        temp = read_temp()
        thr = read_throttled()
        ext5v, power = read_pmic()
        cur = read_cpu_times()
        cpu, cpu_max = cpu_percent(self._cpu_prev, cur)
        self._cpu_prev, self._sys_t = cur, now
        self._sys = {"temp_c": temp, "throttled": thr, "ext5v_v": ext5v, "pi_power_w": power,
                     "cpu_pct": cpu, "cpu_max_core_pct": cpu_max}
        if temp is not None:
            self.max_temp = temp if self.max_temp is None else max(self.max_temp, temp)
        if ext5v is not None:
            self.min_ext5v = ext5v if self.min_ext5v is None else min(self.min_ext5v, ext5v)
        if cpu is not None:
            self._cpu_sum, self._cpu_n = self._cpu_sum + cpu, self._cpu_n + 1
        if thr is not None:
            new = (thr & 0xF0000) & ~self._latch_base
            self._set("undervoltage", bool(new & 0x10000) or bool(thr & 0x1), now, f"throttled=0x{thr:x}")
            self._set("throttled", bool(new & 0xE0000) or bool(thr & 0xE), now, f"throttled=0x{thr:x}")
        self._set("hot", temp is not None and temp >= HOT_C, now, f"{temp}℃")

    def _check(self, now):
        """カメラ・録画の判定。状態ページ用の値を返す"""
        st = self.state_fn()
        last = st.get("last_frame_time")
        age = max(0.0, now - last) if last else None
        self._set("camera_stall", age is not None and age >= STALL_SEC or last is None and
                  now - self.started_at > 30, now,
                  f"最後のフレームから {age:.1f}秒" if age is not None else "フレームが1枚も来ていません")

        # 縮小画像: 固まり・明るさ
        thumb, tt = st.get("thumb"), st.get("thumb_time")
        brightness = None
        if thumb is not None:
            brightness = float(np.mean(thumb))
            if tt != self._prev_thumb_t:
                same = self._prev_thumb is not None and np.array_equal(thumb, self._prev_thumb)
                if same and self._frozen_since is None:
                    self._frozen_since = self._prev_thumb_t
                elif not same:
                    self._frozen_since = None
                self._prev_thumb, self._prev_thumb_t = thumb, tt
        frozen_s = now - self._frozen_since if self._frozen_since else 0.0
        self._set("camera_frozen", frozen_s >= FROZEN_SEC, now, f"{frozen_s:.0f}秒")
        self._set("camera_dark", brightness is not None and brightness < DARK, now, f"明るさ {brightness}")
        self._set("camera_bright", brightness is not None and brightness > BRIGHT, now, f"明るさ {brightness}")

        # 録画
        rec_on = st.get("rec_enabled")
        self._set("rec_stopped", bool(rec_on) and not st.get("rec_active"), now)
        saved, dropped = st.get("rec_saved") or 0, st.get("rec_dropped") or 0
        drop_ratio = None
        if rec_on and self._rec_prev is not None:
            ds, dd = saved - self._rec_prev[0], dropped - self._rec_prev[1]
            drop_ratio = dd / (ds + dd) if ds + dd > 0 else 0.0
        if rec_on and (self._rec_prev is None or now - self._rec_prev[2] >= self.interval_sec):
            self._rec_prev = (saved, dropped, now)
            if drop_ratio is not None:
                self._set("rec_drop", drop_ratio >= REC_DROP_RATIO, now, f"{drop_ratio:.0%}")
        free_gb = None
        try:
            free_gb = shutil.disk_usage(st.get("record_dir") or "/").free / 1024 ** 3
        except OSError:
            pass
        self._set("disk_low", free_gb is not None and free_gb < self.min_free_gb + DISK_MARGIN_GB,
                  now, f"空き {free_gb:.1f}GB" if free_gb is not None else "")

        cam = {"frame_age_s": age, "frames": st.get("frames"), "fps": st.get("fps"),
               "brightness": brightness, "frozen_s": frozen_s,
               "rec_enabled": rec_on, "rec_active": st.get("rec_active"), "rec_file": st.get("rec_file"),
               "rec_saved": saved, "rec_dropped": dropped, "disk_free_gb": free_gb}
        self.snapshot = {
            "time": now, "uptime_s": now - self.started_at, **cam,
            **{k: v for k, v in self._sys.items() if k != "pi_power_w"},
            "throttled_hex": f"0x{self._sys['throttled']:x}" if self._sys.get("throttled") is not None else None,
            "alerts": [{"code": c, "level": ALERTS[c][0], "label": ALERTS[c][1],
                        "since": fmt_time(t)} for c, t in self.active.items()],
            "history": self.history[-10:],
        }
        return cam

    def _write_row(self, now, cam):
        if not self._csv:
            return
        def r(v, n=2):
            return "" if v is None else (round(v, n) if isinstance(v, float) else v)
        row = {"timestamp": fmt_time(now), "temp_c": r(self._sys.get("temp_c"), 1),
               "throttled_hex": self.snapshot.get("throttled_hex") or "",
               "ext5v_v": r(self._sys.get("ext5v_v"), 3), "cpu_pct": r(self._sys.get("cpu_pct"), 1),
               "cpu_max_core_pct": r(self._sys.get("cpu_max_core_pct"), 1),
               "frame_age_s": r(cam["frame_age_s"]), "frames": r(cam["frames"]), "fps": r(cam["fps"], 1),
               "brightness": r(cam["brightness"], 1), "frozen_s": r(cam["frozen_s"], 1),
               "rec_active": "" if not cam["rec_enabled"] else int(bool(cam["rec_active"])),
               "rec_saved": cam["rec_saved"], "rec_dropped": cam["rec_dropped"],
               "disk_free_gb": r(cam["disk_free_gb"], 2), "alerts": ";".join(self.active)}
        if self.log_pi_power:
            row["pi_power_w"] = r(self._sys.get("pi_power_w"), 3)
        self._csv.writerow(row)
        self._csv_file.flush()
