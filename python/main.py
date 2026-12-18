"""Bus passenger counter for the Arduino UNO Q.

YOLOX-nano person detection (arduino:video_object_detection Brick, CPU)
-> ByteTrack (python/bytetrack.py, pure Python)
-> line crossing with hysteresis -> boarded / alighted counts
-> Web UI on port 7000 (video with boxes is embedded from the Brick, port 4912).
"""

import csv
import json
import os
import threading
import time
from datetime import datetime

from arduino.app_bricks.video_objectdetection import VideoObjectDetection
from arduino.app_bricks.web_ui import WebUI
from arduino.app_peripherals.camera import Camera
from arduino.app_utils import App, Logger

from bytetrack import ByteTracker, LineCounter

logger = Logger("bus-counter")

# ----------------------------------------------------------------- settings --
FRAME_W, FRAME_H = 640, 480  # camera resolution = coordinate space of the boxes
CAMERA_FPS = 15
# "csi:0" = first CSI camera (IMX219 on CSI0), "csi:CAMERA1" = label on the Media
# Carrier, None = first camera found (USB before CSI)
CAMERA_SOURCE = "csi:0"
LABEL = "person"

# ByteTrack thresholds. The Brick is asked for everything >= LOW_THRESH so the
# second (low-score) association stage of ByteTrack has detections to work with.
LOW_THRESH = 0.2
HIGH_THRESH = 0.5
NEW_TRACK_THRESH = 0.55
MATCH_IOU = 0.2  # lower to 0.1 if the measured FPS stays under ~5
MIN_HITS = 2
TRACK_BUFFER_SEC = 1.5
LINE_MARGIN = 0.04  # hysteresis band around the line, fraction of the frame

UI_PUSH_INTERVAL = 0.2  # s, max rate of state updates to the browser
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "..", "data")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
EVENTS_FILE = os.path.join(DATA_DIR, "events.csv")

DEFAULT_SETTINGS = {
    "orientation": "horizontal",  # "horizontal" | "vertical"
    "position": 0.5,  # 0..1 across the frame
    "invert": False,  # False: boarding = moving down (horizontal) / right (vertical)
}

# -------------------------------------------------------------------- state --
lock = threading.Lock()
tracker = ByteTracker(
    high_thresh=HIGH_THRESH,
    low_thresh=LOW_THRESH,
    new_track_thresh=NEW_TRACK_THRESH,
    match_iou=MATCH_IOU,
    min_hits=MIN_HITS,
    track_buffer_sec=TRACK_BUFFER_SEC,
)
counter = LineCounter(margin=LINE_MARGIN)
settings = dict(DEFAULT_SETTINGS)
stats = {"frames": 0, "fps": 0.0, "last_frame": 0.0, "fps_t0": time.monotonic(), "fps_n": 0}
last_push = 0.0
bbox_warned = False
threshold_overridden = False


def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            settings.update({k: v for k, v in json.load(f).items() if k in DEFAULT_SETTINGS})
    except FileNotFoundError:
        pass
    except Exception as e:
        logger.warning(f"Could not read settings: {e}")


def save_settings():
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(SETTINGS_FILE, "w") as f:
            json.dump(settings, f)
    except Exception as e:
        logger.warning(f"Could not save settings: {e}")


def apply_settings():
    pos = min(max(float(settings["position"]), 0.05), 0.95)
    if settings["orientation"] == "vertical":
        # top -> bottom: d > 0 on the LEFT side of the line
        counter.set_line((pos, 0.0), (pos, 1.0))
        counter.in_side = 1 if settings["invert"] else -1  # default: boarding = to the right
    else:
        # left -> right: d > 0 BELOW the line (image y grows downward)
        counter.set_line((0.0, pos), (1.0, pos))
        counter.in_side = -1 if settings["invert"] else 1  # default: boarding = downward


def log_event(kind: str, track_id: int):
    onboard = counter.boarded - counter.alighted
    label = "boarded" if kind == "in" else "alighted"
    logger.info(f"#{track_id} {label}  (in={counter.boarded} out={counter.alighted} onboard={onboard})")
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        new = not os.path.exists(EVENTS_FILE)
        with open(EVENTS_FILE, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["timestamp", "event", "track_id", "boarded", "alighted", "onboard"])
            w.writerow([datetime.now().isoformat(timespec="seconds"), label, track_id,
                        counter.boarded, counter.alighted, onboard])
    except Exception as e:
        logger.warning(f"Could not write event log: {e}")


def snapshot() -> dict:
    return {
        "boarded": counter.boarded,
        "alighted": counter.alighted,
        "onboard": counter.boarded - counter.alighted,
        "fps": round(stats["fps"], 1),
        "frame": [FRAME_W, FRAME_H],
        "line": [list(counter.p1), list(counter.p2)],
        "in_side": counter.in_side,
        "margin": counter.margin,
        "settings": settings,
        "tracks": [
            {
                "id": t.id,
                "box": [round(v / (FRAME_W if i % 2 == 0 else FRAME_H), 4) for i, v in enumerate(t.box)],
                "confirmed": t.confirmed,
                "score": round(t.score, 2),
            }
            for t in tracker.visible()
        ],
    }


def push_state(force: bool = False):
    global last_push
    now = time.monotonic()
    if not force and now - last_push < UI_PUSH_INTERVAL:
        return
    last_push = now
    ui.send_message("state", snapshot())


# --------------------------------------------------------------- detection --
def on_detections(detections: dict):
    global bbox_warned
    now = time.monotonic()
    dets = []
    for d in detections.get(LABEL, []):
        x1, y1, x2, y2 = (float(v) for v in d["bounding_box_xyxy"])
        dets.append(((x1, y1, x2, y2), float(d["confidence"])))
        if not bbox_warned and (x2 > FRAME_W * 1.05 or y2 > FRAME_H * 1.05):
            bbox_warned = True
            logger.warning(f"Box {d['bounding_box_xyxy']} is outside {FRAME_W}x{FRAME_H}: "
                           "fix FRAME_W/FRAME_H to the coordinate space of the model output")
    with lock:
        stats["frames"] += 1
        stats["fps_n"] += 1
        stats["last_frame"] = now
        tracker.update(dets, now)
        for tid, kind in counter.update(tracker.visible(), FRAME_W, FRAME_H, now):
            log_event(kind, tid)
        push_state()


def loop():
    global threshold_overridden
    time.sleep(0.5)
    now = time.monotonic()
    with lock:
        # Without callbacks (e.g. nobody in view) tracks still have to expire
        tracker.purge(now)
        dt = now - stats["fps_t0"]
        if dt >= 5.0:
            stats["fps"] = stats["fps_n"] / dt
            if stats["fps_n"]:
                logger.info(f"detector callbacks: {stats['fps']:.1f}/s, tracks: {len(tracker.visible())}")
            stats["fps_n"], stats["fps_t0"] = 0, now
        push_state()
    if not threshold_overridden:
        # Let the model itself report low-score boxes too (ByteTrack's 2nd stage)
        try:
            detection.override_threshold(LOW_THRESH)
            threshold_overridden = True
            logger.info(f"Model threshold set to {LOW_THRESH}")
        except Exception as e:
            logger.debug(f"override_threshold not ready yet: {e}")


# ---------------------------------------------------------------------- UI --
def on_set_line(_sid, data):
    with lock:
        if data.get("orientation") in ("horizontal", "vertical"):
            settings["orientation"] = data["orientation"]
        if "position" in data:
            settings["position"] = min(max(float(data["position"]), 0.05), 0.95)
        if "invert" in data:
            settings["invert"] = bool(data["invert"])
        apply_settings()
        for t in tracker.tracks:  # sides refer to the old line
            t.side, t.pending = 0, None
        save_settings()
        push_state(force=True)


def on_reset(_sid, _data):
    with lock:
        counter.reset()
        logger.info("Counters reset")
        push_state(force=True)


def on_connect(sid):
    with lock:
        ui.send_message("state", snapshot(), room=sid)


load_settings()
apply_settings()

ui = WebUI()
if CAMERA_SOURCE:
    camera = Camera(CAMERA_SOURCE, resolution=(FRAME_W, FRAME_H), fps=CAMERA_FPS)
else:
    camera = Camera(resolution=(FRAME_W, FRAME_H), fps=CAMERA_FPS)
detection = VideoObjectDetection(camera=camera, confidence=LOW_THRESH, debounce_sec=0.0)
detection.on_detect_all(on_detections)

ui.on_message("set_line", on_set_line)
ui.on_message("reset", on_reset)
ui.on_connect(on_connect)

logger.info(f"Bus passenger counter started, line settings: {settings}")
App.run(user_loop=loop)
