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
from collections import deque
from picamera2 import Picamera2
from flask import Flask, Response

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
BOT_SORT_PATH = "/home/yaslab/bus-passenger-counting/BoT-SORT"
sys.path.insert(0, BOT_SORT_PATH)
sys.path.insert(0, "/home/yaslab/bus-passenger-counting")   # hailo_reid.py の場所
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
# 4. 基本設定
# ============================================================
#YOLO_HEF_PATH     = "/home/yaslab/models/yolov11s.hef"
YOLO_HEF_PATH     = "/home/yaslab/models/yolov11n.hef"
#YOLO_HEF_PATH     = "/home/yaslab/models/yolov11m.hef"
REID_HEF_PATH     = "/home/yaslab/models/repvgg_a0_person_reid_2048.hef"
MODEL_NAME        = os.path.splitext(os.path.basename(YOLO_HEF_PATH))[0]   # 表示・ログ用
CONF_THRESHOLD    = 0.25   # 低スコア検出も BoT-SORT の2段目の照合に使うため 0.5 → 0.25
#TARGET_RESOLUTION = (640, 480)
TARGET_RESOLUTION = (1280, 720)
#TARGET_RESOLUTION = (1920, 1080)

# ゾーン設定（ここだけ変えれば、判定・境界線・ラベル表示がすべて切り替わる）
DOOR_SIDE       = "left"   # door ゾーンの位置："left"（左）または "right"（右）
DOOR_RATIO      = 0.40     # door ゾーンが画面幅に占める割合（inside は残り）
EXIT_AREA_RATIO = 0.08     # 出口判定エリア：door 側の画面端からの幅（画面幅に対する割合）
                           # 実際のドアの位置に合わせる。DOOR_RATIO を変えても動かない

# カメラの向き（取り付け状態に合わせて変更）
FLIP_HORIZONTAL = False
FLIP_VERTICAL   = True

# ============================================================
# 5. Re-ID 設定
# ============================================================
# Re-ID は常時使用（BoT-SORT の照合と、降車後に戻ってきた人の照合に使う）

# ============================================================
# 5.5 追跡・乗降判定の設定（時間はすべて秒）
# ============================================================
TRACKER_FPS           = 20     # BoT-SORT に渡すFPS（実測のFPSに合わせる）
TRACK_BUFFER_SEC      = 1.5    # 見失ったトラックを保持する時間
ENTRY_CONFIRM_SEC     = 0.4    # inside に入ってから乗車確定まで
EXIT_CONFIRM_AREA_SEC = 0.4    # 出口判定エリアで消えてから降車確定まで
EXIT_CONFIRM_MID_SEC  = TRACK_BUFFER_SEC   # それ以外の door ゾーンで消えてから降車確定まで
STABLE_FRAMES         = 3      # 乗車判定の対象にする最小検出フレーム数
MATCH_DELAY_SEC       = 0.3    # 新しく現れた人を照合するまでの待機時間
REID_MATCH_THRESH     = 0.75   # 同一人物とみなす類似度（録画データで要調整）
GALLERY_TTL_SEC       = 30.0   # 降車した人の特徴量を記憶する時間

# ============================================================
# 5.6 イベントログ設定
# ============================================================
LOG_DIR      = "/home/yaslab/bus-passenger-counting/logs/"
SESSION_TAG  = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
EVENT_LOG    = os.path.join(LOG_DIR, f"events_{SESSION_TAG}.csv")
SESSION_LOG  = os.path.join(LOG_DIR, f"session_{SESSION_TAG}.json")

# ============================================================
# 6. 入退室カウンター設定
# ============================================================
ENABLE_PHOTO_CAPTURE = True
PHOTO_SAVE_DIR       = "/home/yaslab/bus-passenger-counting/entry_photos/"
PHOTO_QUALITY        = 95
SHOW_PHOTO_COUNT     = False   # ブラウザに写真枚数を表示するか（True で表示）

# ============================================================
# 7. カウント管理変数
# ============================================================
counter = PassengerCounter(CounterConfig(
    door_side=DOOR_SIDE, door_ratio=DOOR_RATIO, exit_area_ratio=EXIT_AREA_RATIO,
    entry_confirm_sec=ENTRY_CONFIRM_SEC,
    exit_confirm_area_sec=EXIT_CONFIRM_AREA_SEC, exit_confirm_mid_sec=EXIT_CONFIRM_MID_SEC,
    stable_frames=STABLE_FRAMES, match_delay_sec=MATCH_DELAY_SEC,
    reid_match_thresh=REID_MATCH_THRESH, gallery_ttl_sec=GALLERY_TTL_SEC,
))
recent_events            = deque(maxlen=8)    # 画面・ブラウザ表示用
track_history            = {}                 # 軌跡描画用（tracker_id ごと）
photo_count              = 0
fps_counter              = deque(maxlen=30)
last_frame_time          = time.time()
current_fps              = 0.0
frame_count              = 0

# Flask 用
latest_frame = None
frame_lock   = threading.Lock()
flask_ready  = False
server_url   = None

# ============================================================
# 7.5 処理時間計測用変数
# ============================================================
TIMING_LOG_PATH = "timing_log.csv"
timing_det      = deque(maxlen=300)   # 検出 (ms)
timing_trk      = deque(maxlen=300)   # 追跡+Re-ID (ms)
timing_zone     = deque(maxlen=300)   # ゾーン判定+描画 (ms)
timing_total    = deque(maxlen=300)   # フレーム全体 (ms)
timing_file     = None                # CSVファイルハンドル

def init_timing_log():
    """処理時間ログCSVを初期化"""
    global timing_file
    timing_file = open(TIMING_LOG_PATH, "w", encoding="utf-8")
    timing_file.write("frame,det_ms,trk_reid_ms,zone_ms,total_ms,num_det,num_track,fps\n")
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
    return parser.parse_known_args()[0]

bot_args               = get_args()
bot_args.with_reid     = True                              # Hailo Re-ID（常時使用）
bot_args.reid_hef_path = REID_HEF_PATH
bot_args.track_buffer  = int(round(TRACK_BUFFER_SEC * 30))  # BoT-SORT は30fps換算のフレーム数で指定

# ============================================================
# 9. 共有 VDevice 作成（Hailo-8 は1つなので必ず共有する）
# ============================================================
from hailo_platform import HailoSchedulingAlgorithm

print("Initializing Hailo-8 VDevice (with scheduler)...")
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
print(f"Loading {MODEL_NAME} on Hailo-8...")
model = HailoYOLODetector(YOLO_HEF_PATH, vdevice=shared_vdevice, conf_threshold=CONF_THRESHOLD)
print(f"✓ {MODEL_NAME} loaded successfully.")

# ============================================================
# 10. Picamera2 初期化
# ============================================================
def init_camera():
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
    global event_file, event_writer
    os.makedirs(LOG_DIR, exist_ok=True)
    event_file   = open(EVENT_LOG, "w", encoding="utf-8", newline="")
    event_writer = csv.DictWriter(event_file, fieldnames=EVENT_FIELDS)
    event_writer.writeheader()
    event_file.flush()
    session = {
        "session": SESSION_TAG,
        "started_at": fmt_time(time.time()),
        "hostname": socket.gethostname(),
        "model": MODEL_NAME, "conf_threshold": CONF_THRESHOLD,
        "resolution": list(TARGET_RESOLUTION),
        "flip_horizontal": FLIP_HORIZONTAL, "flip_vertical": FLIP_VERTICAL,
        "door_side": DOOR_SIDE, "door_ratio": DOOR_RATIO, "exit_area_ratio": EXIT_AREA_RATIO,
        "tracker_fps": TRACKER_FPS, "track_buffer_sec": TRACK_BUFFER_SEC,
        "entry_confirm_sec": ENTRY_CONFIRM_SEC,
        "exit_confirm_area_sec": EXIT_CONFIRM_AREA_SEC, "exit_confirm_mid_sec": EXIT_CONFIRM_MID_SEC,
        "stable_frames": STABLE_FRAMES, "match_delay_sec": MATCH_DELAY_SEC,
        "reid_match_thresh": REID_MATCH_THRESH, "gallery_ttl_sec": GALLERY_TTL_SEC,
        "event_log": os.path.basename(EVENT_LOG),
    }
    with open(SESSION_LOG, "w", encoding="utf-8") as f:
        json.dump(session, f, ensure_ascii=False, indent=2)
    print(f"✓ イベントログ: {EVENT_LOG}")

def close_event_log():
    global event_file
    if event_file:
        event_file.close()
        event_file = None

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

    # 従来の count.txt（乗車・降車のみ、同じ形式）
    if ev.type in ("entry", "exit"):
        action = "Entry" if ev.type == "entry" else "Exit"
        now_str = datetime.datetime.fromtimestamp(ev.timestamp).strftime("%Y-%m-%d %H:%M:%S")
        try:
            with open("count.txt", "a", encoding="utf-8") as f:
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
    print(f"🌐 ブラウザを自動起動: {server_url}")
    try:
        import webbrowser
        webbrowser.open(server_url)
        print("✓ ブラウザを開きました")
    except Exception as e:
        print(f"⚠ ブラウザ自動起動失敗: {e}")
        print(f"   手動でアクセス: {server_url}")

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
            <div class="subtitle">YOLO11 + BoT-SORT with Re-ID on Raspberry Pi 5 + Hailo-8</div>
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
    return html.replace("__PHOTO_STYLE__", photo_style).replace("__MODEL_NAME__", MODEL_NAME)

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

@app.route('/video_feed')
def video_feed():
    def generate():
        while True:
            with frame_lock:
                if latest_frame is not None:
                    ret, jpeg = cv2.imencode(
                        '.jpg', latest_frame,
                        [int(cv2.IMWRITE_JPEG_QUALITY), 75]
                    )
                    if ret:
                        yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n'
                               + jpeg.tobytes() + b'\r\n')
            time.sleep(0.05)
    return Response(generate(), mimetype='multipart/x-mixed-replace; boundary=frame')

# ============================================================
# 17. メイン処理 (処理時間計測付き)
# ============================================================
def process_frame(frame):
    """frame: BGR フレーム"""
    global latest_frame, frame_count

    frame_count += 1
    h, w = frame.shape[:2]
    current_time = time.time()
    calculate_fps()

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

    # ── 軌跡履歴（描画用） ──────────────────────────────────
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
            f"{ms_total:.2f},{num_det},{num_track},{current_fps:.1f}\n"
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
# 18. メイン実行
# ============================================================
def main():
    global ENABLE_PHOTO_CAPTURE, flask_ready, server_url

    print("=" * 60)
    print("入退室カウンター [計測版]")
    print("(YOLO11 + BoT-SORT on Raspberry Pi 5 + Hailo-8)")
    print("=" * 60)
    print(f"モデル: {MODEL_NAME}  CONF_THRESHOLD: {CONF_THRESHOLD}")
    print("Re-ID機能: ON (常時)")
    print(f"写真撮影機能: {'ON' if ENABLE_PHOTO_CAPTURE else 'OFF'}")
    print(f"解像度: {TARGET_RESOLUTION[0]}x{TARGET_RESOLUTION[1]}")
    print(f"ゾーン: door={DOOR_SIDE} {DOOR_RATIO:.0%} / 出口判定エリア {EXIT_AREA_RATIO:.0%}")
    print(f"追跡保持: {TRACK_BUFFER_SEC}s (TRACKER_FPS={TRACKER_FPS})  "
          f"乗車確定: {ENTRY_CONFIRM_SEC}s  降車確定: エリア {EXIT_CONFIRM_AREA_SEC}s / 途中 {EXIT_CONFIRM_MID_SEC}s")
    print(f"処理時間ログ: {TIMING_LOG_PATH}")
    print("=" * 60)

    if not setup_photo_directory():
        ENABLE_PHOTO_CAPTURE = False
    threading.Thread(target=photo_worker, daemon=True).start()

    # 処理時間ログ・イベントログ初期化
    init_timing_log()
    init_event_log()

    local_ip   = get_local_ip()
    server_url = f"http://{local_ip}:8080/"

    flask_thread = threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=8080, threaded=True, debug=False),
        daemon=True
    )
    flask_thread.start()
    time.sleep(1.0)
    flask_ready = True

    browser_thread = threading.Thread(target=open_browser_when_ready, daemon=True)
    browser_thread.start()

    # カメラ起動
    picam2 = init_camera()

    # Hailo YOLO パイプラインを開く
    model.open()

    print("=" * 60)
    print(f"✓ システム起動完了")
    print(f"✓ アクセスURL: {server_url}")
    print("=" * 60)
    print("操作方法:")
    print("  Ctrl+C : プログラム終了 (サマリー表示)")
    print("  ブラウザ: リアルタイム映像と統計・処理時間表示")
    print("=" * 60)

    try:
        while True:
            # RGB888 で取得 → 反転 → BGR に変換して処理
            frame = picam2.capture_array()
            frame = apply_flip(frame)
            #frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
            process_frame(frame)

    except KeyboardInterrupt:
        print("\n" + "=" * 60)
        print("プログラムを終了します")
        print("=" * 60)
        print("📊 最終統計:")
        print(f"  総乗車数  : {counter.entry_count}人")
        print(f"  総降車数  : {counter.exit_count}人")
        print(f"  現在の在車: {counter.current_count}人")
        print(f"  イベントログ: {EVENT_LOG}")
        print(f"  総フレーム: {frame_count}")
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

        # 処理時間サマリーを出力
        close_timing_log()

    except Exception as e:
        print(f"✖ エラーが発生しました: {e}")
        import traceback
        traceback.print_exc()
        close_timing_log()

    finally:
        close_event_log()
        model.close()
        picam2.stop()
        print("✓ クリーンアップ完了")


if __name__ == "__main__":
    main()
