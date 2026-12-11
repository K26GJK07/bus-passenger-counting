import sys
import collections
import os
import cv2
import threading
import time
import numpy as np
import argparse
import datetime
import socket
import statistics
import queue
import csv
import json
import shutil
from collections import deque
from flask import Flask, Response

# ============================================================
# 0. 起動オプションと設定の読み込み（config.toml。docs/config_spec.md）
# ============================================================
#   ライブ（config.toml の設定ですぐ起動） : python3 counter_record.py
#   設定画面（保存・今回だけ変えて起動・再生）: python3 counter_record.py --configure
#   スクリプト用（普段は画面で十分）
#     再生          : python3 counter_record.py --replay data/recordings/rec_20261031_120000_*.mp4
#     今回だけ変える: python3 counter_record.py --replay ... --set tracking.reid_match_thresh=0.8
def get_run_args():
    p = argparse.ArgumentParser(add_help=False)
    p.add_argument("--configure", action="store_true")
    p.add_argument("--replay", nargs="+", metavar="MP4", default=None)
    p.add_argument("--set", action="append", default=[], metavar="SECTION.KEY=VALUE")
    return p.parse_known_args()[0]

def detect_hailo_arch(fatal=True):
    """接続されている Hailo チップの種類を "hailo8" / "hailo8l" で返す（fatal=False なら失敗時 None）"""
    try:
        from hailo_platform import Device
        dev = Device()
        try:
            arch = str(dev.control.identify().device_architecture)
        finally:
            dev.release()
        arch = arch.split(".")[-1].lower()      # "DeviceArchitectureTypes.HAILO8L" → "hailo8l"
        if arch not in ("hailo8", "hailo8l"):
            raise RuntimeError(f"未対応の Hailo チップです: {arch}")
        return arch
    except Exception as e:
        if not fatal:
            return None
        raise SystemExit(f"Hailo チップの種類を判定できませんでした: {e}\n"
                         "  config.toml の [model] hailo_arch を \"hailo8\" か \"hailo8l\" にして固定してください")

RUN_ARGS = get_run_args()
from config import loader as config_loader
from config.loader import ConfigError

try:
    if RUN_ARGS.configure:
        if RUN_ARGS.set or RUN_ARGS.replay:
            print("⚠ --configure のときは --set / --replay を使いません（画面で選んでください）")
        from config import launcher
        _result = launcher.run(allow_run=True, arch=detect_hailo_arch(fatal=False))
        if _result is None:            # 保存して終了 / 保存せずに終了（起動しない）
            sys.exit(10)               # 10 = 設定画面で終わった（start.sh はこのとき tmux をすぐ閉じる）
        CFG, _replay = _result.cfg, _result.replay_files
    else:
        CFG, _replay = config_loader.load(set_items=RUN_ARGS.set), RUN_ARGS.replay
except ConfigError as e:
    raise SystemExit(f"✗ 設定エラー:\n{e}")

# 下で作業フォルダを BoT-SORT に移すので、その前に絶対パスにしておく
REPLAY_FILES = sorted(os.path.abspath(f) for f in _replay) if _replay else None

# ============================================================
# 1. Python 3.10+ & NumPy 互換性対策
# ============================================================
if not hasattr(np, 'float'): np.float = float
if not hasattr(np, 'int'): np.int = int

if not hasattr(collections, 'Mapping'):
    import collections.abc
    collections.Mapping        = collections.abc.Mapping
    collections.MutableMapping = collections.abc.MutableMapping
    collections.Sequence       = collections.abc.Sequence

# ============================================================
# 2. BoT-SORT パス設定とインポート
# ============================================================
# パスはすべてこのファイルの場所（プロジェクトフォルダ）を基準にする
PROJECT_DIR   = os.path.dirname(os.path.abspath(__file__))
BOT_SORT_PATH = os.path.join(PROJECT_DIR, "BoT-SORT")
sys.path.insert(0, BOT_SORT_PATH)
sys.path.insert(0, PROJECT_DIR)   # hailo_reid.py の場所
os.chdir(BOT_SORT_PATH)

from tracker.bot_sort import BoTSORT
from counting import PassengerCounter, CounterConfig, TrackObs

# ============================================================
# 3. Hailo YOLO 推論ラッパー
# ============================================================
from hailo_platform import (
    HEF, VDevice, HailoStreamInterface,
    InferVStreams, ConfigureParams,
    InputVStreamParams, OutputVStreamParams, FormatType,
)

class HailoYOLODetector:
    """YOLO11 (.hef) を使った人物検出クラス"""

    def __init__(self, hef_path: str, vdevice: VDevice, conf_threshold: float = 0.5):
        self.conf_threshold = conf_threshold
        self.hef    = HEF(hef_path)
        self.target = vdevice   # 共有VDeviceを使用
        configure_params = ConfigureParams.create_from_hef(
            hef=self.hef, interface=HailoStreamInterface.PCIe
        )
        self.network_group        = self.target.configure(self.hef, configure_params)[0]
        self.network_group_params = self.network_group.create_params()
        self.input_params  = InputVStreamParams.make(
            self.network_group, quantized=False, format_type=FormatType.UINT8)
        self.output_params = OutputVStreamParams.make(
            self.network_group, quantized=False, format_type=FormatType.FLOAT32)
        self.input_key = list(self.input_params.keys())[0]
        self._pipeline = None
        self._ctx      = None
        print(f"✓ HailoYOLO ロード完了: {hef_path}")

    def open(self):
        """推論パイプラインを開く（スケジューラ使用時はactivate不要）"""
        self._pipeline = InferVStreams(
            self.network_group, self.input_params, self.output_params)
        self._pipeline.__enter__()

    def close(self):
        if self._pipeline: self._pipeline.__exit__(None, None, None)

    def predict(self, frame: np.ndarray):
        """
        BGR フレームを受け取り (boxes, scores) を返す
        boxes : ndarray (N, 4) xyxy
        scores: ndarray (N,)
        """
        orig_h, orig_w = frame.shape[:2]
        # BGR → RGB に変換してリサイズ
        rgb     = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        resized = cv2.resize(rgb, (640, 640)).astype(np.uint8)
        raw = self._pipeline.infer(
            {self.input_key: np.expand_dims(resized, axis=0)}
        )
        return self._postprocess(raw, orig_w, orig_h)

    def _postprocess(self, raw_output: dict, orig_w: int, orig_h: int):
        boxes_list, scores_list = [], []
        for _, output_data in raw_output.items():
            # Hailo NMS 出力: list[batch] → list[80クラス] → ndarray(N,5)
            batch = output_data[0] if isinstance(output_data, list) else output_data
            for class_id, class_dets in enumerate(batch):
                if class_id != 0:          # person クラスのみ
                    continue
                if class_dets is None or len(class_dets) == 0:
                    continue
                for det in class_dets:
                    score = float(det[4])
                    if score < self.conf_threshold:
                        continue
                    y_min, x_min, y_max, x_max = det[0], det[1], det[2], det[3]
                    boxes_list.append([
                        float(x_min) * orig_w, float(y_min) * orig_h,
                        float(x_max) * orig_w, float(y_max) * orig_h,
                    ])
                    scores_list.append(score)
        if boxes_list:
            return np.array(boxes_list, dtype=np.float32), np.array(scores_list, dtype=np.float32)
        return np.empty((0, 4), dtype=np.float32), np.empty(0, dtype=np.float32)


# ============================================================
# 4. 設定値（config.toml → CFG。ここでは名前を付け直すだけ。値は --configure の画面で変える）
# ============================================================
# モデルは models/<チップの種類>/ から選ぶ
#   models/hailo8/  … AI HAT+ 26 TOPS（Hailo-8）  : Re-ID は 2048 次元
#   models/hailo8l/ … AI HAT+ 13 TOPS（Hailo-8L） : Re-ID は 512 次元
HAILO_ARCH        = CFG.model.hailo_arch if CFG.model.hailo_arch != "auto" else detect_hailo_arch()
YOLO_MODEL        = CFG.model.yolo_model
CONF_THRESHOLD    = CFG.model.conf_threshold
TARGET_RESOLUTION = CFG.model.size

# ゾーン設定（判定・境界線・ラベル表示がすべてこれで切り替わる）
DOOR_SIDE       = CFG.zone.door_side
DOOR_RATIO      = CFG.zone.door_ratio
EXIT_AREA_RATIO = CFG.zone.exit_area_ratio

# カメラの向き
FLIP_HORIZONTAL = CFG.camera.flip_horizontal
FLIP_VERTICAL   = CFG.camera.flip_vertical

# 追跡・乗降判定（時間はすべて秒）。Re-ID は常時使用
TRACKER_FPS           = CFG.tracking.tracker_fps
TRACK_BUFFER_SEC      = CFG.tracking.track_buffer_sec
ENTRY_CONFIRM_SEC     = CFG.tracking.entry_confirm_sec
EXIT_CONFIRM_AREA_SEC = CFG.tracking.exit_confirm_area_sec
EXIT_CONFIRM_MID_SEC  = CFG.tracking.exit_confirm_mid_eff   # 0 なら TRACK_BUFFER_SEC
STABLE_FRAMES         = CFG.tracking.stable_frames
MATCH_DELAY_SEC       = CFG.tracking.match_delay_sec
REID_MATCH_THRESH     = CFG.tracking.reid_match_thresh
GALLERY_TTL_SEC       = CFG.tracking.gallery_ttl_sec

# 表示（web配信が OFF なら Flask を起動せず、描画も省く）
WEB_STREAM   = CFG.live.web_stream
OPEN_BROWSER = CFG.launch.open_browser and WEB_STREAM

# イベントログ
LOG_DIR      = CFG.paths.log_dir
SESSION_TAG  = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")

# 乗降写真
ENABLE_PHOTO_CAPTURE = CFG.photo.enable
PHOTO_SAVE_DIR       = CFG.paths.photo_dir
PHOTO_QUALITY        = CFG.photo.quality
SHOW_PHOTO_COUNT     = CFG.photo.show_count

# 録画（描画前の映像（反転済み）を保存し、フレームごとの時刻を CSV に残す）
# 動画の FPS は TRACKER_FPS を書き込むが、正確な時刻は CSV の timestamp を使うこと。
ENABLE_RECORDING   = CFG.recording.enable
RECORD_DIR         = CFG.paths.record_dir
RECORD_SEGMENT_SEC = CFG.recording.segment_sec   # 電源が落ちたとき失うのは書き込み中の1ファイルだけ
RECORD_MIN_FREE_GB = CFG.recording.min_free_gb   # これを下回ったら録画を止める（ログの保存先を守るため）
RECORD_QUEUE_SIZE  = CFG.recording.queue_size    # 保存待ちフレームの上限。超えた分は保存しない

# 再生モードでは録画・写真を作らない
if REPLAY_FILES:
    ENABLE_RECORDING     = False
    ENABLE_PHOTO_CAPTURE = False

OVERRIDES = CFG.overrides      # 今回だけ変えた設定（画面の「今回だけ変えて起動」または --set）

try:
    YOLO_HEF_PATH, REID_HEF_PATH = config_loader.model_paths(HAILO_ARCH, YOLO_MODEL)
except ConfigError as e:
    raise SystemExit(f"✗ 設定エラー:\n{e}")
MODEL_NAME     = YOLO_MODEL                                   # 表示・ログ用
REID_MODEL     = os.path.splitext(os.path.basename(REID_HEF_PATH))[0]
print(f"Hailo チップ: {HAILO_ARCH} / 検出: {YOLO_MODEL} / Re-ID: {REID_MODEL}")

_mode_tag   = "replay_" if REPLAY_FILES else ""
EVENT_LOG   = os.path.join(LOG_DIR, f"events_{_mode_tag}{SESSION_TAG}.csv")
SESSION_LOG = os.path.join(LOG_DIR, f"session_{_mode_tag}{SESSION_TAG}.json")

# ============================================================
# 7. カウント管理変数
# ============================================================
counter = PassengerCounter(CounterConfig(
    door_side=DOOR_SIDE, door_ratio=DOOR_RATIO, exit_area_ratio=EXIT_AREA_RATIO,
    entry_confirm_sec=ENTRY_CONFIRM_SEC,
    exit_confirm_area_sec=EXIT_CONFIRM_AREA_SEC, exit_confirm_mid_sec=EXIT_CONFIRM_MID_SEC,
    stable_frames=STABLE_FRAMES, match_delay_sec=MATCH_DELAY_SEC,
    reid_match_thresh=REID_MATCH_THRESH, gallery_ttl_sec=GALLERY_TTL_SEC,
    person_ttl_sec=CFG.tracking.person_ttl_sec, visible_margin_px=CFG.tracking.visible_margin_px,
))
recent_events            = deque(maxlen=8)    # 画面・ブラウザ表示用
track_history            = {}                 # 軌跡描画用（tracker_id ごと）
photo_count              = 0
recorder                 = None               # 録画（main() で開始）
fps_counter              = deque(maxlen=30)
last_frame_time          = time.time()
current_fps              = 0.0
frame_count              = 0

# Flask 用
latest_frame = None
frame_lock   = threading.Lock()
flask_ready  = False
server_url   = None
video_viewers = 0                     # 映像ページ（/video_feed）を見ている数。0 なら描画しない
viewers_lock  = threading.Lock()
started_at    = time.time()

# ヘルス監視用（docs/health_monitor_spec.md §3）。メインの処理は時刻と5秒ごとの縮小画像を置くだけ
THUMB_SIZE        = (320, 180)
THUMB_INTERVAL    = 5.0
last_capture_time = None              # 最後にフレームを処理した時刻（実時間）
thumb, thumb_time = None, 0.0
health_monitor    = None
session_info      = None              # セッションJSON の中身（終了時にヘルスの要約を足して書き直す）

# ============================================================
# 7.5 処理時間計測用変数
# ============================================================
TIMING_LOG_PATH = os.path.join(LOG_DIR, f"timing_{_mode_tag}{SESSION_TAG}.csv")   # セッションごと（比べるため）
timing_det      = deque(maxlen=300)   # 検出 (ms)
timing_trk      = deque(maxlen=300)   # 追跡+Re-ID (ms)
timing_zone     = deque(maxlen=300)   # ゾーン判定+描画 (ms)
timing_total    = deque(maxlen=300)   # フレーム全体 (ms)
timing_file     = None                # CSVファイルハンドル

def init_timing_log():
    """処理時間ログCSVを初期化"""
    global timing_file
    if os.path.dirname(TIMING_LOG_PATH):
        os.makedirs(os.path.dirname(TIMING_LOG_PATH), exist_ok=True)
    timing_file = open(TIMING_LOG_PATH, "w", encoding="utf-8")
    timing_file.write("frame,det_ms,trk_reid_ms,zone_ms,total_ms,num_det,num_track,fps,rec\n")
    timing_file.flush()
    print(f"✓ 処理時間ログ: {TIMING_LOG_PATH}")

def close_timing_log():
    """処理時間ログを閉じてサマリーを出力"""
    global timing_file
    if timing_file:
        timing_file.close()
        timing_file = None
    print_timing_summary()

def print_timing_summary():
    """処理時間の統計サマリーを出力"""
    print("\n" + "=" * 60)
    print("処理時間サマリー")
    print("=" * 60)
    for name, buf in [(f"検出 ({MODEL_NAME})", timing_det),
                      ("追跡+Re-ID (BoT-SORT)", timing_trk),
                      ("ゾーン判定+描画", timing_zone),
                      ("フレーム全体", timing_total)]:
        if len(buf) < 2:
            print(f"  {name}: データ不足")
            continue
        vals = list(buf)
        avg  = statistics.mean(vals)
        sd   = statistics.stdev(vals)
        mn   = min(vals)
        mx   = max(vals)
        med  = statistics.median(vals)
        p95  = sorted(vals)[int(len(vals) * 0.95)]
        print(f"  {name}:")
        print(f"    平均: {avg:.2f} ms  標準偏差: {sd:.2f} ms")
        print(f"    中央値: {med:.2f} ms  95%ile: {p95:.2f} ms")
        print(f"    最小: {mn:.2f} ms  最大: {mx:.2f} ms")
        print(f"    サンプル数: {len(vals)}")
    print("=" * 60)

# ============================================================
# 8. BoT-SORT 初期化
# ============================================================
def get_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--track_high_thresh",  type=float, default=0.5)
    parser.add_argument("--track_low_thresh",   type=float, default=0.1)
    parser.add_argument("--new_track_thresh",   type=float, default=0.6)
    parser.add_argument("--track_buffer",       type=int,   default=20)
    parser.add_argument("--match_thresh",       type=float, default=0.8)
    parser.add_argument("--device",             type=str,   default="cpu")
    parser.add_argument("--cmc_method",         type=str,   default="None")
    parser.add_argument("--name",               type=str,   default="BoTSORT")
    parser.add_argument("--ablation",           action="store_true", default=False)
    parser.add_argument("--with_reid",          action="store_true", default=False)
    parser.add_argument("--fast_reid_config",   type=str,   default="")
    parser.add_argument("--fast_reid_weights",  type=str,   default="")
    parser.add_argument("--proximity_thresh",   type=float, default=0.5)
    parser.add_argument("--appearance_thresh",  type=float, default=0.25)
    parser.add_argument("--mot20",              action="store_true", default=False)
    # コマンドラインは読まない（しきい値は config.toml の [botsort] で設定する）
    return parser.parse_args([])

bot_args               = get_args()
for _k, _v in vars(CFG.botsort).items():                   # [botsort] のしきい値6つ
    setattr(bot_args, _k, _v)
bot_args.with_reid     = True                              # Hailo Re-ID（常時使用）
bot_args.reid_hef_path = REID_HEF_PATH
bot_args.track_buffer  = int(round(TRACK_BUFFER_SEC * 30))  # BoT-SORT は30fps換算のフレーム数で指定

# ============================================================
# 9. 共有 VDevice 作成（Hailo は1つなので必ず共有する）
# ============================================================
from hailo_platform import HailoSchedulingAlgorithm

print(f"Initializing {HAILO_ARCH} VDevice (with scheduler)...")
params = VDevice.create_params()
params.scheduling_algorithm = HailoSchedulingAlgorithm.ROUND_ROBIN
params.multi_process_service = True   # ← hailort_service経由で接続
shared_vdevice = VDevice(params)
print("✓ Shared VDevice created (scheduler: ROUND_ROBIN).")

# Re-IDモデルにも shared_vdevice を渡すためカスタム引数として設定
bot_args.hailo_vdevice = shared_vdevice
tracker = BoTSORT(bot_args, frame_rate=TRACKER_FPS)   # 保持: TRACK_BUFFER_SEC 秒（TRACKER_FPS で動作時）
print("✓ BoT-SORT initialized (Hailo Re-ID enabled)")

# ============================================================
# 10. YOLO モデル初期化
# ============================================================
print(f"Loading {MODEL_NAME} on {HAILO_ARCH}...")
model = HailoYOLODetector(YOLO_HEF_PATH, vdevice=shared_vdevice, conf_threshold=CONF_THRESHOLD)
print(f"✓ {MODEL_NAME} loaded successfully.")

# ============================================================
# 10. Picamera2 初期化
# ============================================================
def init_camera():
    from picamera2 import Picamera2   # 再生モードでは使わないので、ここで読み込む
    print("Initializing Picamera2...")
    picam2 = Picamera2()
    config = picam2.create_preview_configuration(
        main={"size": TARGET_RESOLUTION, "format": "RGB888"}
    )
    picam2.configure(config)
    picam2.start()
    time.sleep(1)
    print("✓ Picamera2 initialized.")
    return picam2

# ============================================================
# 11. 反転処理
# ============================================================
def apply_flip(frame: np.ndarray) -> np.ndarray:
    if FLIP_HORIZONTAL and FLIP_VERTICAL:
        return cv2.flip(frame, -1)
    elif FLIP_HORIZONTAL:
        return cv2.flip(frame, 1)
    elif FLIP_VERTICAL:
        return cv2.flip(frame, 0)
    return frame

# ============================================================
# 12. 写真保存機能
# ============================================================
def setup_photo_directory():
    if ENABLE_PHOTO_CAPTURE:
        try:
            os.makedirs(PHOTO_SAVE_DIR, exist_ok=True)
            print(f"写真保存先: {PHOTO_SAVE_DIR}")
            return True
        except Exception as e:
            print(f"写真ディレクトリ作成エラー: {e}")
            return False
    return True

# 写真は乗降が確定したときに、境界を越えた瞬間・消えた瞬間のフレームを保存する。
# 保存は別スレッドで行い、メインループを止めない。
photo_queue = queue.Queue(maxsize=50)

def photo_worker():
    global photo_count
    while True:
        frame, filepath = photo_queue.get()
        try:
            ok = cv2.imwrite(filepath, frame, [
                cv2.IMWRITE_JPEG_QUALITY,     PHOTO_QUALITY,
                cv2.IMWRITE_JPEG_OPTIMIZE,    1,
                cv2.IMWRITE_JPEG_PROGRESSIVE, 1
            ])
            if ok:
                photo_count += 1
                print(f"✓ 写真保存: {os.path.basename(filepath)}")
            else:
                print(f"✗ 写真保存失敗: {filepath}")
        except Exception as e:
            print(f"写真保存エラー: {e}")
        finally:
            photo_queue.task_done()

def save_event_photo(ev):
    if not ENABLE_PHOTO_CAPTURE or ev.frame is None:
        return
    prefix = "entry" if ev.type == "entry" else "exit"
    ts     = datetime.datetime.fromtimestamp(ev.timestamp)
    name   = (f"{prefix}_{ts.strftime('%Y%m%d_%H%M%S')}_{ts.microsecond // 1000:03d}"
              f"_P{ev.person_id:03d}_E{ev.event_id:05d}.jpg")
    try:
        photo_queue.put_nowait((ev.frame, os.path.join(PHOTO_SAVE_DIR, name)))
    except queue.Full:
        print("⚠ 写真保存キューが満杯のためスキップ")

# ============================================================
# 12.5 録画機能
# ============================================================
class Recorder:
    """描画前のフレームと、その時刻を別スレッドで保存する"""

    def __init__(self, out_dir, tag, fps, segment_sec, min_free_gb, queue_size):
        self.out_dir        = out_dir
        self.tag            = tag
        self.fps            = fps
        self.segment_sec    = segment_sec
        self.min_free_bytes = int(min_free_gb * 1024 ** 3)
        self.q              = queue.Queue(maxsize=queue_size)
        self.active         = True
        self.recorded       = 0     # 保存したフレーム数
        self.dropped        = 0     # 保存が追いつかず捨てたフレーム数
        self.segments       = []    # 作成したファイル名
        self._writer        = None
        self._csv_file      = None
        self._csv           = None
        self._seg_index     = 0
        self._seg_start     = None
        self._seg_frame     = 0
        self._thread        = threading.Thread(target=self._run, daemon=True)

    def start(self):
        os.makedirs(self.out_dir, exist_ok=True)
        if not self._enough_space():
            print(f"⚠ 空き容量が {RECORD_MIN_FREE_GB}GB 未満のため録画しません")
            self.active = False
            return
        self._thread.start()
        print(f"✓ 録画: ON（保存先 {self.out_dir}、{self.segment_sec}秒ごとにファイルを分割）")

    def push(self, frame, timestamp, frame_no):
        """メインループから呼ぶ。描画する前に呼ぶこと（ここでコピーを取る）"""
        if not self.active:
            return
        if self.q.full():
            self.dropped += 1
            return
        self.q.put_nowait((frame.copy(), timestamp, frame_no))

    def stop(self):
        if self._thread.is_alive():
            self.q.put(None)              # 保存待ちのフレームを書き終えてから止まる
            self._thread.join(timeout=60)

    # ── 以下は保存スレッド側 ───────────────────────────────
    def _enough_space(self):
        try:
            return shutil.disk_usage(self.out_dir).free >= self.min_free_bytes
        except Exception:
            return True

    def _open_segment(self, frame, ts):
        self._close_segment()
        if not self._enough_space():
            print(f"⚠ 空き容量が {RECORD_MIN_FREE_GB}GB 未満になったため録画を停止しました")
            self.active = False
            return False
        self._seg_index += 1
        base = os.path.join(self.out_dir, f"rec_{self.tag}_{self._seg_index:03d}")
        h, w = frame.shape[:2]
        writer = cv2.VideoWriter(base + ".mp4", cv2.VideoWriter_fourcc(*"mp4v"), self.fps, (w, h))
        if not writer.isOpened():
            print(f"✗ 録画ファイルを開けません: {base}.mp4（録画を停止します）")
            self.active = False
            return False
        self._writer   = writer
        self._csv_file = open(base + "_frames.csv", "w", encoding="utf-8", newline="")
        self._csv      = csv.writer(self._csv_file)
        self._csv.writerow(["frame_in_file", "frame_no", "timestamp"])
        self._seg_start = ts
        self._seg_frame = 0
        self.segments.append(os.path.basename(base + ".mp4"))
        print(f"● 録画ファイル: {os.path.basename(base)}.mp4")
        return True

    def _close_segment(self):
        if self._writer is not None:
            self._writer.release()
            self._writer = None
        if self._csv_file is not None:
            self._csv_file.close()
            self._csv_file = None
            self._csv = None

    def _run(self):
        while True:
            item = self.q.get()
            try:
                if item is None:
                    break
                if not self.active:
                    continue
                frame, ts, frame_no = item
                if self._writer is None or ts - self._seg_start >= self.segment_sec:
                    if not self._open_segment(frame, ts):
                        continue
                self._writer.write(frame)
                # frame_no はカウンターの通し番号。飛んでいれば、その間のフレームは保存されていない
                self._csv.writerow([self._seg_frame, frame_no, f"{ts:.6f}"])
                self._seg_frame += 1
                self.recorded   += 1
            except Exception as e:
                print(f"✗ 録画エラー: {e}（録画を停止します）")
                self.active = False
                self._close_segment()
            finally:
                self.q.task_done()
        self._close_segment()

# ============================================================
# 13. FPS 計測
# ============================================================
def calculate_fps():
    global fps_counter, last_frame_time, current_fps
    current_time    = time.time()
    frame_time      = current_time - last_frame_time
    last_frame_time = current_time
    if 0.01 < frame_time < 1.0:
        fps_counter.append(frame_time)
    if fps_counter:
        avg         = sum(fps_counter) / len(fps_counter)
        current_fps = 1.0 / avg if avg > 0 else 0.0
    return current_fps

# ============================================================
# 14. ログ記録
# ============================================================
EVENT_FIELDS = ["event_id", "type", "timestamp", "confirmed_at", "person_id", "tracker_id",
                "related_event_id", "time_gap", "similarity", "detail"]
event_file   = None
event_writer = None

def fmt_time(t):
    if t is None:
        return ""
    d = datetime.datetime.fromtimestamp(t)
    return d.strftime("%Y-%m-%d %H:%M:%S.") + f"{d.microsecond // 1000:03d}"

def init_event_log():
    """イベントログ（CSV）とセッション情報（JSON）を作成"""
    global event_file, event_writer, session_info
    os.makedirs(LOG_DIR, exist_ok=True)
    event_file   = open(EVENT_LOG, "w", encoding="utf-8", newline="")
    event_writer = csv.DictWriter(event_file, fieldnames=EVENT_FIELDS)
    event_writer.writeheader()
    event_file.flush()
    session = {
        "session": SESSION_TAG,
        "mode": "replay" if REPLAY_FILES else "live",
        "replay_files": [os.path.basename(f) for f in REPLAY_FILES] if REPLAY_FILES else [],
        "overrides": OVERRIDES,
        "started_at": fmt_time(time.time()),
        "hostname": socket.gethostname(),
        "model": MODEL_NAME, "conf_threshold": CONF_THRESHOLD,
        "hailo_arch": HAILO_ARCH, "reid_model": REID_MODEL,
        "resolution": list(TARGET_RESOLUTION),
        "flip_horizontal": FLIP_HORIZONTAL, "flip_vertical": FLIP_VERTICAL,
        "door_side": DOOR_SIDE, "door_ratio": DOOR_RATIO, "exit_area_ratio": EXIT_AREA_RATIO,
        "tracker_fps": TRACKER_FPS, "track_buffer_sec": TRACK_BUFFER_SEC,
        "entry_confirm_sec": ENTRY_CONFIRM_SEC,
        "exit_confirm_area_sec": EXIT_CONFIRM_AREA_SEC, "exit_confirm_mid_sec": EXIT_CONFIRM_MID_SEC,
        "stable_frames": STABLE_FRAMES, "match_delay_sec": MATCH_DELAY_SEC,
        "reid_match_thresh": REID_MATCH_THRESH, "gallery_ttl_sec": GALLERY_TTL_SEC,
        "event_log": os.path.basename(EVENT_LOG),
        "recording": ENABLE_RECORDING, "record_dir": RECORD_DIR,
        "record_segment_sec": RECORD_SEGMENT_SEC,
        "config_mode": CFG.mode,
        "config": CFG.values,          # 実際に使った最終値（モード・今回だけの変更を適用した後）
    }
    session_info = session
    write_session_log()
    print(f"✓ イベントログ: {EVENT_LOG}")

def write_session_log():
    with open(SESSION_LOG, "w", encoding="utf-8") as f:
        json.dump(session_info, f, ensure_ascii=False, indent=2)

def close_event_log():
    global event_file
    if event_file:
        event_file.close()
        event_file = None
    if session_info is not None:
        session_info["ended_at"] = fmt_time(time.time())
        session_info["frames"] = frame_count
        session_info["counts"] = {"entry": counter.entry_count, "exit": counter.exit_count,
                                  "current": counter.current_count}
        if health_monitor is not None:
            session_info["health"] = health_monitor.summary()   # 異常の始まり・終わり（後から確認用）
        write_session_log()

EVENT_ICON = {"entry": "🚪", "exit": "👋", "exit_cancel": "↩", "reappear": "🔁"}

def handle_event(ev):
    """イベントをログ・コンソール・画面表示・写真に反映"""
    if event_writer:
        event_writer.writerow({
            "event_id": ev.event_id, "type": ev.type,
            "timestamp": fmt_time(ev.timestamp), "confirmed_at": fmt_time(ev.confirmed_at),
            "person_id": ev.person_id, "tracker_id": ev.tracker_id,
            "related_event_id": "" if ev.related_event_id is None else ev.related_event_id,
            "time_gap": "" if ev.time_gap is None else ev.time_gap,
            "similarity": "" if ev.similarity is None else ev.similarity,
            "detail": ev.detail,
        })
        event_file.flush()

    extra = ""
    if ev.related_event_id is not None:
        extra += f" ←E{ev.related_event_id}"
    if ev.time_gap is not None:
        extra += f" gap={ev.time_gap:.1f}s"
    if ev.similarity is not None:
        extra += f" sim={ev.similarity:.2f}"
    if ev.detail:
        extra += f" [{ev.detail}]"
    msg = f"{ev.type.upper()} P{ev.person_id:03d}{extra}"
    print(f"{EVENT_ICON.get(ev.type, '•')} {fmt_time(ev.timestamp)} E{ev.event_id} {msg} "
          f"(乗車 {counter.entry_count} / 降車 {counter.exit_count} / 在車 {counter.current_count})")
    recent_events.appendleft(
        f"{datetime.datetime.fromtimestamp(ev.timestamp).strftime('%H:%M:%S')} {msg}")

    # 従来の count.txt（乗車・降車のみ、同じ形式）。再生モードでは書かない
    if ev.type in ("entry", "exit") and not REPLAY_FILES:
        action = "Entry" if ev.type == "entry" else "Exit"
        now_str = datetime.datetime.fromtimestamp(ev.timestamp).strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open(os.path.join(LOG_DIR, "count.txt"), "a", encoding="utf-8") as f:
                f.write(f"{now_str} - {action} ID:{ev.person_id:03d} "
                        f"(Current: {counter.current_count}人)\n")
        except Exception as e:
            print(f"ログ保存エラー: {e}")
        save_event_photo(ev)

# ============================================================
# 15. ネットワーク
# ============================================================
def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except:
        return "127.0.0.1"

def open_browser_when_ready():
    global flask_ready, server_url
    print("🌐 Flaskサーバーの起動を待機中...")
    while not flask_ready:
        time.sleep(0.5)
    time.sleep(1.5)
    url = f"{server_url}status"          # 開くのは状態ページ（軽い）。映像はそこのリンクから
    opened = False
    try:
        import webbrowser
        opened = webbrowser.open(url)    # VSCode のターミナルなら手元の PC のブラウザで開く
    except Exception:
        pass
    if opened:
        print(f"🌐 状態ページを開きました: {url}")
    else:                                # 普通の ssh では Pi から PC のブラウザは開けない
        print("=" * 60)
        print("🌐 ブラウザを自動で開けませんでした。PC のブラウザで次を開いてください:")
        print(f"     {url}")
        print("=" * 60)

# ============================================================
# 16. Flask 設定
# ============================================================
app = Flask(__name__)

@app.route('/')
def index():
    html = '''
    <!doctype html>
    <html>
    <head>
        <title>入退室カウンター - BoT-SORT (Raspberry Pi) [計測版]</title>
        <meta charset="UTF-8">
        <style>
            body {
                margin: 0; padding: 20px;
                background: linear-gradient(135deg, #1e3c72 0%, #2a5298 100%);
                color: white;
                font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
            }
            .container { max-width: 1200px; margin: 0 auto; text-align: center; }
            h1 { font-size: 2.5em; margin-bottom: 10px; text-shadow: 2px 2px 4px rgba(0,0,0,0.3); }
            .subtitle { font-size: 1.2em; color: #a8d8ff; margin-bottom: 30px; }
            .video {
                max-width: 100%; height: auto;
                border: 3px solid #4a90e2; border-radius: 12px;
                box-shadow: 0 8px 16px rgba(0,0,0,0.3);
            }
            .stats {
                margin-top: 30px; font-size: 24px;
                background: rgba(255,255,255,0.1); padding: 20px;
                border-radius: 12px; backdrop-filter: blur(10px);
            }
            .stats-grid {
                display: grid;
                grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
                gap: 15px; margin-top: 15px;
            }
            .stat-item {
                background: rgba(255,255,255,0.15); padding: 15px;
                border-radius: 8px; transition: transform 0.2s;
            }
            .stat-item:hover { transform: translateY(-3px); background: rgba(255,255,255,0.25); }
            .stat-value { font-size: 2em; font-weight: bold; color: #4affff; }
            .stat-label { font-size: 0.9em; color: #c0e0ff; margin-top: 5px; }
            .timing {
                margin-top: 20px;
                background: rgba(255,255,255,0.08); padding: 15px;
                border-radius: 12px; text-align: left; font-size: 14px;
                font-family: monospace;
            }
            .timing h3 { margin: 0 0 10px 0; text-align: center; color: #ffd700; }
            .timing-row { display: flex; justify-content: space-between; padding: 3px 0; }
            .timing-label { color: #c0e0ff; }
            .timing-value { color: #4affff; font-weight: bold; }
            .panel {
                margin-top: 20px; background: rgba(255,255,255,0.08); padding: 15px;
                border-radius: 12px; text-align: left; font-size: 14px;
            }
            .panel h3 { margin: 0 0 10px 0; text-align: center; color: #ffd700; }
            .legend-row { display: flex; align-items: center; gap: 10px; padding: 3px 0; }
            .swatch { width: 28px; height: 6px; border-radius: 3px; flex-shrink: 0; }
            .events { font-family: monospace; list-style: none; padding: 0; margin: 0; }
            .events li { padding: 2px 0; border-bottom: 1px solid rgba(255,255,255,0.1); }
        </style>
        <script>
            function updateStats() {
                fetch('/stats').then(r => r.json()).then(data => {
                    document.getElementById('entry-value').textContent   = data.entry;
                    document.getElementById('exit-value').textContent    = data.exit;
                    document.getElementById('current-value').textContent = data.current;
                    document.getElementById('photos-value').textContent  = data.photos;
                    document.getElementById('fps-value').textContent     = data.fps;
                });
                fetch('/timing').then(r => r.json()).then(data => {
                    document.getElementById('timing-det').textContent   = data.det;
                    document.getElementById('timing-trk').textContent   = data.trk;
                    document.getElementById('timing-zone').textContent  = data.zone;
                    document.getElementById('timing-total').textContent = data.total;
                    document.getElementById('timing-count').textContent = data.samples;
                });
                fetch('/events').then(r => r.json()).then(data => {
                    const ul = document.getElementById('events');
                    ul.innerHTML = '';
                    if (data.length === 0) { ul.innerHTML = '<li>（まだイベントはありません）</li>'; }
                    data.forEach(t => { const li = document.createElement('li'); li.textContent = t; ul.appendChild(li); });
                });
            }
            setInterval(updateStats, 1000);
            window.onload = updateStats;
        </script>
    </head>
    <body>
        <div class="container">
            <h1>🚌 乗降客計数システム [計測版]</h1>
            <div style="text-align:right"><a href="/status" style="color:#8cf">▶ 状態ページ（映像なし・軽い）</a></div>
            <div class="subtitle">YOLO11 + BoT-SORT with Re-ID on Raspberry Pi 5 + __HAILO_ARCH__</div>
            <img src="/video_feed" class="video" alt="リアルタイム映像">
            <div class="stats">
                <div style="font-size: 1.5em; margin-bottom: 15px;">📊 統計情報</div>
                <div class="stats-grid">
                    <div class="stat-item">
                        <div class="stat-value" id="entry-value">-</div>
                        <div class="stat-label">乗車</div>
                    </div>
                    <div class="stat-item">
                        <div class="stat-value" id="exit-value">-</div>
                        <div class="stat-label">降車</div>
                    </div>
                    <div class="stat-item">
                        <div class="stat-value" id="current-value">-</div>
                        <div class="stat-label">現在</div>
                    </div>
                    <div class="stat-item" style="__PHOTO_STYLE__">
                        <div class="stat-value" id="photos-value">-</div>
                        <div class="stat-label">写真</div>
                    </div>
                    <div class="stat-item">
                        <div class="stat-value" id="fps-value">-</div>
                        <div class="stat-label">FPS</div>
                    </div>
                </div>
            </div>
            <div class="panel">
                <h3>🧭 判定表示の見方</h3>
                <div class="legend-row"><span class="swatch" style="background:#ffff00"></span>黄線：door / inside の境界（bbox の中心で判定）</div>
                <div class="legend-row"><span class="swatch" style="background:#ff00ff"></span>マゼンタ線：出口判定エリアの境界（bbox のドア側の端で判定）</div>
                <div class="legend-row"><span class="swatch" style="background:#00ff00"></span>緑枠：追跡中（P番号＝人物ID）</div>
                <div class="legend-row"><span class="swatch" style="background:#ffa500"></span>オレンジ枠「T番号 ?」：降車した人との照合待ち</div>
                <div class="legend-row"><span class="swatch" style="background:#00ffff"></span>水色枠「in 0.2s」：乗車確定までの残り時間</div>
                <div class="legend-row"><span class="swatch" style="background:#0080ff"></span>青枠「IN」：乗車確定済み</div>
                <div class="legend-row"><span class="swatch" style="background:#ff00ff"></span>マゼンタ枠「out? [area]」：出口判定エリアで消えた（短い時間で降車確定）</div>
                <div class="legend-row"><span class="swatch" style="background:#b4b4b4"></span>灰色枠「out? [mid]」：door の途中で消えた（長めに待ってから降車確定）</div>
                <div class="legend-row">● 枠の横の点：出口判定に使うドア側の端（マゼンタ＝エリア内、白＝エリア外）</div>
            </div>
            <div class="panel">
                <h3>📝 最近のイベント</h3>
                <ul class="events" id="events"></ul>
            </div>
            <div class="timing">
                <h3>⏱ 処理時間 (直近平均)</h3>
                <div class="timing-row">
                    <span class="timing-label">検出 (__MODEL_NAME__):</span>
                    <span class="timing-value" id="timing-det">-</span>
                </div>
                <div class="timing-row">
                    <span class="timing-label">追跡+Re-ID (BoT-SORT):</span>
                    <span class="timing-value" id="timing-trk">-</span>
                </div>
                <div class="timing-row">
                    <span class="timing-label">ゾーン判定+描画:</span>
                    <span class="timing-value" id="timing-zone">-</span>
                </div>
                <div class="timing-row">
                    <span class="timing-label">フレーム全体:</span>
                    <span class="timing-value" id="timing-total">-</span>
                </div>
                <div class="timing-row">
                    <span class="timing-label">サンプル数:</span>
                    <span class="timing-value" id="timing-count">-</span>
                </div>
            </div>
        </div>
    </body>
    </html>
    '''
    # 写真枚数の表示切り替え（SHOW_PHOTO_COUNT）
    photo_style = "" if SHOW_PHOTO_COUNT else "display:none"
    return html.replace("__PHOTO_STYLE__", photo_style).replace("__MODEL_NAME__", MODEL_NAME).replace("__HAILO_ARCH__", HAILO_ARCH)

@app.route('/stats')
def stats():
    from flask import jsonify
    return jsonify({
        'entry':   counter.entry_count,
        'exit':    counter.exit_count,
        'current': counter.current_count,
        'photos':  photo_count,
        'fps':     f"{current_fps:.1f}"
    })

@app.route('/events')
def events_list():
    from flask import jsonify
    return jsonify(list(recent_events))

@app.route('/timing')
def timing_stats():
    from flask import jsonify
    def fmt(buf):
        if not buf:
            return "-"
        avg = sum(buf) / len(buf)
        return f"{avg:.1f} ms"
    return jsonify({
        'det':     fmt(timing_det),
        'trk':     fmt(timing_trk),
        'zone':    fmt(timing_zone),
        'total':   fmt(timing_total),
        'samples': str(len(timing_total)),
    })

# ============================================================
# 16.5 状態ページ（映像なし・軽い。docs/health_monitor_spec.md §6）
# ============================================================
def app_state():
    """ヘルス監視に渡すメインの処理の状態"""
    rec = recorder
    return {
        "last_frame_time": last_capture_time, "frames": frame_count, "fps": current_fps,
        "thumb": thumb, "thumb_time": thumb_time,
        "rec_enabled": ENABLE_RECORDING, "rec_active": bool(rec and rec.active),
        "rec_saved": rec.recorded if rec else 0, "rec_dropped": rec.dropped if rec else 0,
        "rec_file": rec.segments[-1] if rec and rec.segments else None, "record_dir": RECORD_DIR,
    }

@app.route('/status.json')
def status_json():
    from flask import jsonify
    now = time.time()
    if health_monitor is not None:
        h = dict(health_monitor.snapshot)
    else:                                   # ヘルス監視 OFF でも、カメラとカウントは出す
        st = app_state()
        h = {"frame_age_s": now - st["last_frame_time"] if st["last_frame_time"] else None,
             "frames": st["frames"], "fps": st["fps"], "rec_enabled": st["rec_enabled"],
             "rec_active": st["rec_active"], "rec_file": st["rec_file"],
             "rec_saved": st["rec_saved"], "rec_dropped": st["rec_dropped"], "alerts": [], "history": []}
    h.update({
        "health_enabled": health_monitor is not None,
        "mode": CFG.mode, "arch": HAILO_ARCH, "hostname": socket.gethostname(),
        "uptime_s": now - started_at, "replay": bool(REPLAY_FILES),
        "counts": {"entry": counter.entry_count, "exit": counter.exit_count, "current": counter.current_count},
        "events": list(recent_events)[:5], "viewers": video_viewers,
    })
    return jsonify(h)

@app.route('/status/thumb.jpg')
def status_thumb():
    img = thumb
    if img is None:
        return Response(status=204)
    ok, jpeg = cv2.imencode('.jpg', img, [int(cv2.IMWRITE_JPEG_QUALITY), 70])
    return Response(jpeg.tobytes(), mimetype='image/jpeg', headers={"Cache-Control": "no-store"})

@app.route('/status')
def status_page():
    return STATUS_HTML

STATUS_HTML = """<!doctype html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>状態 - 乗降カウンター</title>
<style>
 body{font-family:sans-serif;background:#111;color:#eee;margin:0;padding:12px}
 .wrap{max-width:760px;margin:0 auto}
 .top{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
 .badge{display:inline-block;padding:6px 14px;border-radius:16px;font-weight:bold;font-size:1.2em}
 .ok{background:#1b5e20}.warn{background:#8d6e00}.error{background:#b71c1c}
 .meta{color:#aaa;margin:6px 0 12px}
 table{border-collapse:collapse;width:100%}
 td{padding:6px 8px;border-bottom:1px solid #333;vertical-align:top}
 td:first-child{color:#aaa;white-space:nowrap;width:5em}
 .alerts div{margin:4px 0;padding:6px 8px;border-radius:6px}
 img{max-width:320px;width:100%;border:1px solid #444;display:block;margin-bottom:4px}
 .big{font-size:1.6em;font-weight:bold}
 .dim{color:#888}.red{color:#ff6b6b}.yellow{color:#ffd54f}
 a{color:#8cf}
</style></head><body><div class="wrap">
<div class="top"><span id="badge" class="badge ok">● 読み込み中</span>
 <a href="/">映像ページ（見ている間は少し重くなる）</a></div>
<div class="meta" id="meta"></div>
<div class="alerts" id="alerts"></div>
<table>
 <tr><td>カメラ</td><td><img id="thumb" alt="縮小画像（5秒ごと）"><span id="cam"></span></td></tr>
 <tr><td>録画</td><td id="rec"></td></tr>
 <tr><td>カウント</td><td><span class="big" id="counts"></span><div id="events" class="dim"></div></td></tr>
 <tr><td>本体</td><td id="sys"></td></tr>
 <tr><td>履歴</td><td id="hist" class="dim"></td></tr>
</table>
</div>
<script>
function f(v,n,u){return (v===null||v===undefined)?'-':(n===undefined?v:Number(v).toFixed(n))+(u||'')}
function hms(s){s=Math.floor(s);return Math.floor(s/3600)+':'+String(Math.floor(s/60)%60).padStart(2,'0')+':'+String(s%60).padStart(2,'0')}
let lastThumb=0;
function update(){
 fetch('/status.json').then(r=>r.json()).then(d=>{
  const lv=d.alerts.some(a=>a.level==='error')?'error':(d.alerts.length?'warn':'ok');
  const b=document.getElementById('badge');
  b.className='badge '+lv; b.textContent={ok:'● 正常',warn:'▲ 注意',error:'✖ 異常'}[lv];
  document.getElementById('meta').textContent=`${d.hostname} / モード: ${d.mode} / ${d.arch} / 起動から ${hms(d.uptime_s)}`+(d.replay?' / 再生中':'')+(d.health_enabled?'':' / ヘルス監視: OFF');
  document.getElementById('alerts').innerHTML=d.alerts.map(a=>`<div class="${a.level}">${a.level==='error'?'✖':'▲'} ${a.label}（${a.since} から）</div>`).join('');
  const age=d.frame_age_s, ageCls=(age===null||age>=3)?'red':'';
  document.getElementById('cam').innerHTML=`最後のフレーム: <span class="${ageCls}">${f(age,1,'秒前')}</span> ／ FPS: ${f(d.fps,1)} ／ 総フレーム: ${d.frames}`
   +(d.brightness!==undefined?`<br>明るさ: ${f(d.brightness,0)} ／ 固まり: ${d.frozen_s>0?f(d.frozen_s,0,'秒'):'なし'}`:'');
  const tot=(d.rec_saved||0)+(d.rec_dropped||0);
  document.getElementById('rec').innerHTML=!d.rec_enabled?'<span class="dim">OFF</span>':
   `${d.rec_active?'<b>● 録画中</b>':'<span class="red">✖ 停止</span>'} ${d.rec_file||''}<br>保存 ${d.rec_saved} / 保存できず ${d.rec_dropped}`+(tot?` (${(100*d.rec_dropped/tot).toFixed(1)}%)`:'')
   +(d.disk_free_gb!==undefined?` ／ 空き ${f(d.disk_free_gb,1,'GB')}`:'');
  document.getElementById('counts').textContent=`乗車 ${d.counts.entry} / 降車 ${d.counts.exit} / 在車 ${d.counts.current}`;
  document.getElementById('events').innerHTML=d.events.join('<br>');
  document.getElementById('sys').innerHTML=!d.health_enabled?'<span class="dim">ヘルス監視 OFF</span>':
   `温度 ${f(d.temp_c,1,'℃')} ／ CPU ${f(d.cpu_pct,0,'%')}（最大コア ${f(d.cpu_max_core_pct,0,'%')}） ／ 電源 ${f(d.ext5v_v,2,'V')} ／ throttled ${d.throttled_hex||'-'}`
   +(d.viewers?`<br><span class="yellow">映像ページを ${d.viewers} 人が見ています（その間は少し重くなります）</span>`:'');
  document.getElementById('hist').innerHTML=(d.history||[]).slice().reverse().map(a=>`${a.start} ${a.code}（${a.seconds}秒）`).join('<br>')||'なし';
  if(Date.now()-lastThumb>5000){document.getElementById('thumb').src='/status/thumb.jpg?'+Date.now();lastThumb=Date.now();}
 }).catch(e=>{const b=document.getElementById('badge');b.className='badge error';b.textContent='✖ Pi に接続できません';});
}
update(); setInterval(update,2000);
</script></body></html>"""

@app.route('/video_feed')
def video_feed():
    def generate():
        global video_viewers
        with viewers_lock:
            video_viewers += 1            # 見ている人がいる間だけ描画する
        try:
            sent = None
            while True:
                with frame_lock:
                    frame = latest_frame  # 毎回新しいコピーなので、参照だけ取ればよい
                if frame is not None and frame is not sent:
                    # JPEG 圧縮はロックの外で（メインの処理を待たせない）
                    ret, jpeg = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 75])
                    if ret:
                        yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n'
                               + jpeg.tobytes() + b'\r\n')
                    sent = frame
                time.sleep(0.05)
        finally:
            with viewers_lock:
                video_viewers -= 1
            if video_viewers == 0:
                with frame_lock:
                    globals()["latest_frame"] = None   # 次に開いたとき古い画面を出さない
    return Response(generate(), mimetype='multipart/x-mixed-replace; boundary=frame')

# ============================================================
# 17. メイン処理 (処理時間計測付き)
# ============================================================
def update_track_history(observations):
    """軌跡の記録（描画しないときも続ける。映像を開いた直後から軌跡が出るように）"""
    current_tids = set()
    for ob in observations:
        current_tids.add(ob.tracker_id)
        x1, y1, x2, y2 = ob.box
        track_history.setdefault(ob.tracker_id, []).append(
            {"frame": frame_count, "pt": ((x1 + x2) // 2, (y1 + y2) // 2)})
        track_history[ob.tracker_id] = track_history[ob.tracker_id][-30:]
    for tid in list(track_history.keys()):
        if tid not in current_tids and frame_count - track_history[tid][-1]["frame"] > 60:
            del track_history[tid]


def draw_frame(frame, g, observations, current_time, h):
    """軌跡・ゾーン・人物・FPS をフレームに描く（映像を見ている人がいるときだけ呼ぶ）"""
    current_tids = {ob.tracker_id for ob in observations}
    for tid in current_tids:
        trail = track_history[tid]
        for i in range(1, len(trail)):
            intensity = int(255 * (i / len(trail)))
            cv2.line(frame, trail[i - 1]["pt"], trail[i]["pt"], (0, intensity, intensity), 2)

    # ── ゾーン描画 ──────────────────────────────────────────
    # 色は BGR 指定：Door＝赤 (0, 0, 255)、Inside＝青 (255, 0, 0)
    DOOR_LABEL   = ("Door",   (0, 0, 255))
    INSIDE_LABEL = ("Inside", (255, 0, 0))
    if DOOR_SIDE == "left":
        left_label, right_label = DOOR_LABEL, INSIDE_LABEL
    else:
        left_label, right_label = INSIDE_LABEL, DOOR_LABEL

    cv2.line(frame, (g.boundary_x, 0), (g.boundary_x, h), (0, 255, 255), 2)   # 境界線（黄）
    cv2.line(frame, (g.exit_x, 0), (g.exit_x, h), (255, 0, 255), 2)           # 出口判定エリア（マゼンタ）
    exit_label_x = g.exit_x + 8 if DOOR_SIDE == "left" else g.exit_x - 70
    cv2.putText(frame, "Exit", (exit_label_x, h - 110),
                cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 0, 255), 2)
    cv2.putText(frame, left_label[0], (30, 70),
                cv2.FONT_HERSHEY_SIMPLEX, 1.5, left_label[1], 5)
    cv2.putText(frame, right_label[0], (g.boundary_x + 30, 70),
                cv2.FONT_HERSHEY_SIMPLEX, 1.5, right_label[1], 5)

    # ── 人物の描画（判定状態ごとに色分け） ──────────────────
    COLORS = {
        "tracking": (0, 255, 0),       # 緑：追跡中
        "matching": (0, 165, 255),     # オレンジ：照合待ち
        "entering": (255, 255, 0),     # 水色：乗車確定待ち
        "entered":  (255, 128, 0),     # 青：乗車確定済み
    }
    for it in counter.draw_items(current_time):
        x1, y1, x2, y2 = map(int, it["box"])
        cy = (y1 + y2) // 2
        if it["kind"] == "exiting":
            color = (255, 0, 255) if it["in_area"] else (180, 180, 180)
            thick = 1
        else:
            color = COLORS[it["kind"]]
            thick = 2
        cv2.rectangle(frame, (x1, y1), (x2, y2), color, thick)
        cv2.putText(frame, it["label"], (x1, max(20, y1 - 10)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2)
        # 出口判定に使うドア側の端
        edge_color = (255, 0, 255) if it["in_area"] else (255, 255, 255)
        cv2.circle(frame, (int(it["edge"]), cy), 6, edge_color, -1)

    # Re-ID 状態・FPS 表示
    cv2.putText(frame, "ReID: ON", (30, 120),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)
    cv2.putText(frame, f"FPS: {current_fps:.1f}", (30, 150),
                cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 200, 255), 2)
    # if recorder is not None and recorder.active:
    #     cv2.circle(frame, (38, 174), 7, (0, 0, 255), -1)
    #     cv2.putText(frame, "REC", (52, 180),
    #                 cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 0, 255), 2)


def process_frame(frame, timestamp=None):
    """frame: BGR フレーム / timestamp: 再生モードでは録画した時刻（ライブでは None）"""
    global latest_frame, frame_count, last_capture_time, thumb, thumb_time

    frame_count += 1
    last_capture_time = time.time()
    h, w = frame.shape[:2]
    current_time = time.time() if timestamp is None else timestamp
    calculate_fps()

    # ── 録画（描画する前の映像を保存。時刻は判定と同じ current_time） ──
    if recorder is not None:
        recorder.push(frame, current_time, frame_count)

    # ── ヘルス監視用の縮小画像（描画する前の映像。5秒に1回だけ） ──
    if last_capture_time - thumb_time >= THUMB_INTERVAL:
        thumb, thumb_time = cv2.resize(frame, THUMB_SIZE, interpolation=cv2.INTER_AREA), last_capture_time

    # ── [計測] フレーム全体の開始 ───────────────────────────
    t_frame_start = time.perf_counter()

    # ── [計測] YOLO 推論（Hailo） ──────────────────────────────
    t0 = time.perf_counter()
    boxes, scores = model.predict(frame)
    t1 = time.perf_counter()

    if len(boxes) > 0:
        detections = np.column_stack((boxes, scores))
    else:
        detections = np.empty((0, 5), dtype=np.float32)
    num_det = len(detections)

    # ── [計測] トラッキング実行 (Re-ID含む) ─────────────────
    t2 = time.perf_counter()
    try:
        online_targets = tracker.update(detections, frame)
    except Exception as e:
        print(f"Tracker error: {e}")
        online_targets = []
    t3 = time.perf_counter()
    num_track = len(online_targets)

    # ── [計測] ゾーン判定+描画 開始 ─────────────────────────
    t4 = time.perf_counter()

    # ── 乗降判定（counting.py） ─────────────────────────────
    observations = []
    for t in online_targets:
        x1, y1, w_box, h_box = map(int, t.tlwh)
        observations.append(TrackObs(
            tracker_id=t.track_id, box=(x1, y1, x1 + w_box, y1 + h_box),
            smooth_feat=getattr(t, "smooth_feat", None),
            curr_feat=getattr(t, "curr_feat", None)))
    for ev in counter.update(current_time, w, h, observations, frame=frame):
        handle_event(ev)
    g = counter.last_geometry

    # ── 描画（映像を見ている人がいるときだけ。見ていなければ web配信 OFF と同じ重さ） ──
    update_track_history(observations)
    drawing = video_viewers > 0
    if drawing:
        draw_frame(frame, g, observations, current_time, h)

    # ── [計測] ゾーン判定+描画 終了 ─────────────────────────
    t5 = time.perf_counter()

    # ── [計測] 処理時間を記録 ───────────────────────────────
    ms_det   = (t1 - t0) * 1000
    ms_trk   = (t3 - t2) * 1000
    ms_zone  = (t5 - t4) * 1000
    ms_total = (t5 - t_frame_start) * 1000

    timing_det.append(ms_det)
    timing_trk.append(ms_trk)
    timing_zone.append(ms_zone)
    timing_total.append(ms_total)

    # CSVに書き込み
    if timing_file:
        timing_file.write(
            f"{frame_count},{ms_det:.2f},{ms_trk:.2f},{ms_zone:.2f},"
            f"{ms_total:.2f},{num_det},{num_track},{current_fps:.1f},"
            f"{int(recorder is not None and recorder.active)}\n"
        )
        if frame_count % 30 == 0:
            timing_file.flush()

    # コンソールに定期出力（30フレームごと）
    if frame_count % 30 == 0:
        avg_det   = sum(timing_det) / len(timing_det)
        avg_trk   = sum(timing_trk) / len(timing_trk)
        avg_zone  = sum(timing_zone) / len(timing_zone)
        avg_total = sum(timing_total) / len(timing_total)
        print(f"[Frame {frame_count}] "
              f"検出: {avg_det:.1f}ms | "
              f"追跡+ReID: {avg_trk:.1f}ms | "
              f"判定: {avg_zone:.1f}ms | "
              f"合計: {avg_total:.1f}ms | "
              f"FPS: {current_fps:.1f}")

    if not drawing:
        return

    # ── 処理時間をフレームにオーバーレイ表示 ─────────────────
    y_timing = h - 80
    cv2.putText(frame, f"Det: {ms_det:.1f}ms", (10, y_timing),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (200, 200, 0), 1)
    cv2.putText(frame, f"Trk+ReID: {ms_trk:.1f}ms", (10, y_timing + 20),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (200, 200, 0), 1)
    cv2.putText(frame, f"Zone: {ms_zone:.1f}ms", (10, y_timing + 40),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (200, 200, 0), 1)
    cv2.putText(frame, f"Total: {ms_total:.1f}ms", (10, y_timing + 60),
                cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 255), 1)

    with frame_lock:
        latest_frame = frame.copy()


# ============================================================
# 17.5 再生モード
# ============================================================
def load_frame_times(mp4_path):
    """録画と一緒に保存した CSV から、フレームごとの時刻を読む"""
    csv_path = os.path.splitext(mp4_path)[0] + "_frames.csv"
    if not os.path.exists(csv_path):
        raise FileNotFoundError(f"時刻のCSVが見つかりません: {csv_path}")
    with open(csv_path, encoding="utf-8", newline="") as f:
        return [float(r["timestamp"]) for r in csv.DictReader(f)]

def run_replay(files):
    plan  = [(path, load_frame_times(path)) for path in files]
    total = sum(len(t) for _, t in plan)
    print(f"▶ 再生: {len(files)}ファイル / {total}フレーム")
    done, last_ts = 0, None
    for path, times in plan:
        name = os.path.basename(path)
        if last_ts is not None and times and times[0] < last_ts:
            print(f"⚠ {name} は前のファイルより時刻が古いです（別のセッションが混ざっていませんか）")
        cap = cv2.VideoCapture(path)
        if not cap.isOpened():
            raise RuntimeError(f"動画を開けません: {path}")
        n = 0
        for ts in times:
            ok, frame = cap.read()
            if not ok:
                break
            process_frame(frame, timestamp=ts)   # 判定には録画した時刻を使う
            n += 1
            done += 1
            last_ts = ts
            if done % 300 == 0:
                print(f"  再生中 {done}/{total} ({done / total:.0%})")
        extra, _ = cap.read()
        cap.release()
        if n != len(times) or extra:
            print(f"⚠ {name}: 動画とCSVのフレーム数が一致しません"
                  f"（処理 {n} / CSV {len(times)}）。一致した分だけ処理しました")
    print(f"■ 再生終了: {done}フレーム処理")
    return done

def print_summary():
    print("\n" + "=" * 60)
    print("📊 最終統計" + ("（再生）" if REPLAY_FILES else ""))
    print(f"  総乗車数  : {counter.entry_count}人")
    print(f"  総降車数  : {counter.exit_count}人")
    print(f"  現在の在車: {counter.current_count}人")
    print(f"  イベントログ: {EVENT_LOG}")
    print(f"  総フレーム: {frame_count}")
    if OVERRIDES:
        print(f"  今回だけ変えた設定: {OVERRIDES}")
    if ENABLE_PHOTO_CAPTURE:
        photo_queue.join()   # 保存待ちの写真を書き終えてから集計
        print(f"  撮影枚数  : {photo_count}枚")
        if photo_count > 0:
            print(f"  保存場所  : {PHOTO_SAVE_DIR}")
            try:
                total_size = sum(
                    os.path.getsize(os.path.join(PHOTO_SAVE_DIR, f))
                    for f in os.listdir(PHOTO_SAVE_DIR) if f.endswith('.jpg')
                )
                print(f"  総サイズ  : {total_size/1024/1024:.2f} MB")
            except:
                pass

# ============================================================
# 18. メイン実行
# ============================================================
def main():
    global ENABLE_PHOTO_CAPTURE, flask_ready, server_url, recorder, health_monitor

    print("=" * 60)
    print("入退室カウンター [計測版]" + ("  ▶ 再生モード" if REPLAY_FILES else ""))
    print(f"(YOLO11 + BoT-SORT on Raspberry Pi 5 + {HAILO_ARCH})")
    print("=" * 60)
    print(f"モデル: {MODEL_NAME}  Re-ID: {REID_MODEL}（常時）")
    print(f"写真撮影: {'ON' if ENABLE_PHOTO_CAPTURE else 'OFF'}  録画: {'ON' if ENABLE_RECORDING else 'OFF'}"
          f"  web配信: {'ON' if WEB_STREAM else 'OFF'}")
    print(f"処理時間ログ: {TIMING_LOG_PATH}")
    config_loader.print_loaded(CFG, HAILO_ARCH)
    if REPLAY_FILES:
        print("再生するファイル:")
        for f in REPLAY_FILES:
            print(f"  {f}")
    print("=" * 60)

    if not setup_photo_directory():
        ENABLE_PHOTO_CAPTURE = False
    threading.Thread(target=photo_worker, daemon=True).start()

    # 処理時間ログ・イベントログ初期化
    init_timing_log()
    init_event_log()

    # 録画開始（起動している間ずっと録画）
    if ENABLE_RECORDING:
        recorder = Recorder(RECORD_DIR, SESSION_TAG, TRACKER_FPS,
                            RECORD_SEGMENT_SEC, RECORD_MIN_FREE_GB, RECORD_QUEUE_SIZE)
        recorder.start()

    # ヘルス監視（電源・温度・CPU・カメラ・録画。再生モードではしない）
    if CFG.health.enable and not REPLAY_FILES:
        from health import HealthMonitor
        health_monitor = HealthMonitor(
            app_state, interval_sec=CFG.health.interval_sec,
            log_path=os.path.join(LOG_DIR, f"health_{SESSION_TAG}.csv") if CFG.health.log else None,
            log_pi_power=CFG.health.log_pi_power, min_free_gb=RECORD_MIN_FREE_GB)
        health_monitor.start()

    if WEB_STREAM:
        local_ip   = get_local_ip()
        server_url = f"http://{local_ip}:8080/"

        flask_thread = threading.Thread(
            target=lambda: app.run(host="0.0.0.0", port=8080, threaded=True, debug=False),
            daemon=True
        )
        flask_thread.start()
        time.sleep(1.0)
        flask_ready = True

    if OPEN_BROWSER:
        browser_thread = threading.Thread(target=open_browser_when_ready, daemon=True)
        browser_thread.start()

    # カメラ起動（再生モードでは使わない）
    picam2 = None if REPLAY_FILES else init_camera()

    # Hailo YOLO パイプラインを開く
    model.open()

    print("=" * 60)
    print(f"✓ システム起動完了")
    if WEB_STREAM:
        print(f"✓ アクセスURL: {server_url}")
        print(f"✓ 状態ページ: {server_url}status（映像なし・軽い。普段の確認はこちら）")
    else:
        print("✓ web配信: OFF（映像は出しません。結果は events.csv に記録）")
    print("=" * 60)
    print("操作方法:")
    print("  Ctrl+C : プログラム終了 (サマリー表示)")
    if WEB_STREAM:
        print("  ブラウザ: リアルタイム映像と統計・処理時間表示")
    print("=" * 60)

    try:
        if REPLAY_FILES:
            # 録画した映像を入力（反転は録画前に済んでいるので、ここではしない）
            run_replay(REPLAY_FILES)
        else:
            while True:
                # RGB888 で取得 → 反転 → BGR に変換して処理
                frame = picam2.capture_array()
                frame = apply_flip(frame)
                #frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
                process_frame(frame)
        print_summary()
        close_timing_log()

    except KeyboardInterrupt:
        print("\n" + "=" * 60)
        print("プログラムを終了します" + ("（再生を途中で止めました）" if REPLAY_FILES else ""))
        print_summary()

        # 処理時間サマリーを出力
        close_timing_log()

    except Exception as e:
        print(f"✖ エラーが発生しました: {e}")
        import traceback
        traceback.print_exc()
        close_timing_log()

    finally:
        if health_monitor is not None:      # 録画を止める前に止める（録画停止を異常と数えない）
            health_monitor.stop()
            hist = health_monitor.history
            print(f"  ヘルス: 異常 {len(hist)}件 / 最高温度 {health_monitor.max_temp}℃")
            for a in hist:
                print(f"    {a['start']} {a['code']}（{a['seconds']}秒）")
        if recorder is not None:
            print("録画を終了しています（保存待ちのフレームを書き込み中）...")
            recorder.stop()
            total = recorder.recorded + recorder.dropped
            print(f"  録画: {recorder.recorded}フレーム保存 / {recorder.dropped}フレーム保存できず"
                  + (f"（{recorder.dropped / total:.1%}）" if total else ""))
            for name in recorder.segments:
                print(f"    {os.path.join(RECORD_DIR, name)}")
        close_event_log()
        model.close()
        # Hailo の使用権を返す（返さないと hailort.service に残り、次回起動時に
        # HAILO_OUT_OF_PHYSICAL_DEVICES(74) になる）
        try:
            shared_vdevice.release()
            print("✓ Hailo VDevice released")
        except Exception as e:
            print(f"⚠ VDevice の解放に失敗: {e}")
        if picam2 is not None:
            picam2.stop()
        print("✓ クリーンアップ完了")


if __name__ == "__main__":
    main()
