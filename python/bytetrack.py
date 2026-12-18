"""Lightweight ByteTrack + line-crossing counter (pure Python, no numpy).

ByteTrack (Zhang et al., 2022) in short:
  1. Predict every track with a constant-velocity Kalman filter.
  2. Match HIGH-score detections to tracks by IoU.
  3. Match the remaining LOW-score detections to the still-unmatched tracks
     (this recovers people that are partly hidden, the key idea of ByteTrack).
  4. Unmatched high-score detections start new tracks; tracks unseen for
     `track_buffer_sec` seconds are dropped.

Lost tracks are aged by wall-clock time instead of frame count, because the
frame rate of the detector on the UNO Q CPU is low and not constant.
"""

from __future__ import annotations

import math
import time

TRACKED, LOST = "tracked", "lost"


# --------------------------------------------------------------------------- #
# Kalman filter: 4 independent [position, velocity] filters for cx, cy, a, h  #
# (same model and noise weights as ByteTrack's xyah filter, block-diagonal)   #
# --------------------------------------------------------------------------- #
_STD_POS = 1.0 / 20
_STD_VEL = 1.0 / 160


class _KF1D:
    __slots__ = ("x", "v", "p00", "p01", "p11")

    def __init__(self, x: float, std_pos: float, std_vel: float):
        self.x, self.v = x, 0.0
        self.p00, self.p01, self.p11 = std_pos**2, 0.0, std_vel**2

    def predict(self, q_pos: float, q_vel: float):
        self.x += self.v
        p00 = self.p00 + 2 * self.p01 + self.p11 + q_pos
        p01 = self.p01 + self.p11
        p11 = self.p11 + q_vel
        self.p00, self.p01, self.p11 = p00, p01, p11

    def update(self, z: float, r: float):
        s = self.p00 + r
        k0, k1 = self.p00 / s, self.p01 / s
        y = z - self.x
        self.x += k0 * y
        self.v += k1 * y
        p00 = (1 - k0) * self.p00
        p01 = (1 - k0) * self.p01
        p11 = self.p11 - k1 * self.p01
        self.p00, self.p01, self.p11 = p00, p01, p11


class _BoxKF:
    """Box state in (cx, cy, aspect = w/h, h)."""

    def __init__(self, box):
        cx, cy, a, h = _xyxy_to_xyah(box)
        self.f = [
            _KF1D(cx, 2 * _STD_POS * h, 10 * _STD_VEL * h),
            _KF1D(cy, 2 * _STD_POS * h, 10 * _STD_VEL * h),
            _KF1D(a, 1e-2, 1e-5),
            _KF1D(h, 2 * _STD_POS * h, 10 * _STD_VEL * h),
        ]

    def predict(self):
        h = max(self.f[3].x, 1.0)
        qp, qv = (_STD_POS * h) ** 2, (_STD_VEL * h) ** 2
        self.f[0].predict(qp, qv)
        self.f[1].predict(qp, qv)
        self.f[2].predict(1e-4, 1e-10)
        self.f[3].predict(qp, qv)

    def update(self, box):
        z = _xyxy_to_xyah(box)
        h = max(self.f[3].x, 1.0)
        r = (_STD_POS * h) ** 2
        self.f[0].update(z[0], r)
        self.f[1].update(z[1], r)
        self.f[2].update(z[2], 1e-2)
        self.f[3].update(z[3], r)

    @property
    def box(self):
        cx, cy, a, h = (f.x for f in self.f)
        h = max(h, 1.0)
        w = max(a, 1e-3) * h
        return (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)


def _xyxy_to_xyah(b):
    x1, y1, x2, y2 = b
    w, h = max(x2 - x1, 1e-3), max(y2 - y1, 1e-3)
    return (x1 + w / 2, y1 + h / 2, w / h, h)


def iou(a, b) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    ua = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / ua if ua > 0 else 0.0


def _greedy_match(tracks, dets, min_iou):
    """IoU matching. Greedy by highest IoU, which equals the optimal
    (Hungarian) assignment in practically every bus-door scene (few people)."""
    pairs = []
    for ti, t in enumerate(tracks):
        tb = t.kf.box
        for di, d in enumerate(dets):
            v = iou(tb, d[0])
            if v >= min_iou:
                pairs.append((v, ti, di))
    pairs.sort(reverse=True)
    used_t, used_d, matches = set(), set(), []
    for _, ti, di in pairs:
        if ti in used_t or di in used_d:
            continue
        used_t.add(ti)
        used_d.add(di)
        matches.append((ti, di))
    un_t = [i for i in range(len(tracks)) if i not in used_t]
    un_d = [i for i in range(len(dets)) if i not in used_d]
    return matches, un_t, un_d


class Track:
    def __init__(self, tid: int, box, score: float, now: float):
        self.id = tid
        self.kf = _BoxKF(box)
        self.score = score
        self.state = TRACKED
        self.hits = 1
        self.confirmed = False
        self.last_seen = now
        self.first_seen = now
        # line-crossing state
        self.side = 0  # -1 / +1 once the track is clearly on one side
        self.pending = None  # crossing seen before the track was confirmed
        self.counted = []  # list of (time, "in"/"out")

    def update(self, box, score, now):
        self.kf.update(box)
        self.score = score
        self.state = TRACKED
        self.hits += 1
        self.last_seen = now

    @property
    def box(self):
        return self.kf.box

    @property
    def center(self):
        x1, y1, x2, y2 = self.kf.box
        return ((x1 + x2) / 2, (y1 + y2) / 2)


class ByteTracker:
    def __init__(
        self,
        high_thresh: float = 0.5,
        low_thresh: float = 0.2,
        new_track_thresh: float = 0.55,
        match_iou: float = 0.2,
        low_match_iou: float = 0.4,
        min_hits: int = 2,
        track_buffer_sec: float = 1.5,
        unconfirmed_buffer_sec: float = 0.5,
    ):
        self.high_thresh = high_thresh
        self.low_thresh = low_thresh
        self.new_track_thresh = new_track_thresh
        self.match_iou = match_iou
        self.low_match_iou = low_match_iou
        self.min_hits = min_hits
        self.track_buffer_sec = track_buffer_sec
        # Original ByteTrack drops an unconfirmed track at its first miss. At
        # the low frame rates of a CPU-only board that splits one person into
        # several short tracks, so unconfirmed tracks get a short grace time.
        self.unconfirmed_buffer_sec = unconfirmed_buffer_sec
        self.tracks: list[Track] = []
        self._next_id = 1

    def update(self, detections, now: float | None = None) -> list[Track]:
        """detections: list of ((x1, y1, x2, y2), score). Returns active tracks."""
        now = time.monotonic() if now is None else now
        high = [d for d in detections if d[1] >= self.high_thresh]
        low = [d for d in detections if self.low_thresh <= d[1] < self.high_thresh]

        for t in self.tracks:
            t.kf.predict()

        confirmed = [t for t in self.tracks if t.confirmed]
        unconfirmed = [t for t in self.tracks if not t.confirmed]

        # 1) high-score detections <-> confirmed tracks (tracked + lost)
        m, un_t, un_d = _greedy_match(confirmed, high, self.match_iou)
        for ti, di in m:
            confirmed[ti].update(*high[di], now)
        remain_tracks = [confirmed[i] for i in un_t]
        remain_high = [high[i] for i in un_d]

        # 2) low-score detections <-> remaining tracks that were tracked last frame
        r_tracked = [t for t in remain_tracks if t.state == TRACKED]
        m, un_t2, _ = _greedy_match(r_tracked, low, self.low_match_iou)
        for ti, di in m:
            r_tracked[ti].update(*low[di], now)
        for i in un_t2:
            r_tracked[i].state = LOST  # kept until track_buffer_sec expires

        # 3) remaining high detections <-> unconfirmed tracks
        m, un_u, un_d = _greedy_match(unconfirmed, remain_high, self.match_iou)
        for ti, di in m:
            t = unconfirmed[ti]
            t.update(*remain_high[di], now)
            if t.hits >= self.min_hits:
                t.confirmed = True
        for i in un_u:
            unconfirmed[i].state = LOST

        # 4) new tracks
        for i in un_d:
            box, score = remain_high[i]
            if score >= self.new_track_thresh:
                self.tracks.append(Track(self._next_id, box, score, now))
                self._next_id += 1

        self.purge(now)
        return self.active()

    def purge(self, now: float | None = None):
        now = time.monotonic() if now is None else now
        self.tracks = [
            t
            for t in self.tracks
            if now - t.last_seen
            <= (self.track_buffer_sec if t.confirmed else self.unconfirmed_buffer_sec)
        ]

    def active(self) -> list[Track]:
        return [t for t in self.tracks if t.confirmed and t.state == TRACKED]

    def visible(self) -> list[Track]:
        """Tracked this frame, confirmed or not (used by the line counter so a
        person who crosses before being confirmed is still counted)."""
        return [t for t in self.tracks if t.state == TRACKED]

    def reset(self):
        self.tracks.clear()
        self._next_id = 1


class LineCounter:
    """Counts confirmed tracks whose centre crosses a line, with hysteresis.

    The line is given in relative coords (0..1) by two points. A track must be
    more than `margin` (relative to frame height) away from the line on one
    side, then on the other side, to be counted, so a box wobbling on the
    line is never double counted.
    `in_side` is the side (+1 / -1) a person ends on when they BOARD.
    """

    def __init__(self, p1=(0.0, 0.5), p2=(1.0, 0.5), margin: float = 0.04, in_side: int = 1):
        self.set_line(p1, p2)
        self.margin = margin
        self.in_side = in_side
        self.boarded = 0
        self.alighted = 0

    def set_line(self, p1, p2):
        self.p1, self.p2 = tuple(p1), tuple(p2)

    def signed_distance(self, x: float, y: float) -> float:
        (x1, y1), (x2, y2) = self.p1, self.p2
        dx, dy = x2 - x1, y2 - y1
        n = math.hypot(dx, dy) or 1.0
        return (dx * (y - y1) - dy * (x - x1)) / n

    def update(self, tracks, frame_w: float, frame_h: float, now: float | None = None):
        """tracks: ByteTracker.visible(). Only confirmed tracks are counted;
        a crossing made while unconfirmed is held and counted on confirmation.
        Returns the list of events: (track_id, "in" | "out")."""
        events = []
        for t in tracks:
            cx, cy = t.center
            d = self.signed_distance(cx / frame_w, cy / frame_h)
            if abs(d) >= self.margin:
                side = 1 if d > 0 else -1
                if t.side == 0:
                    t.side = side
                elif side != t.side:
                    t.side = side
                    kind = "in" if side == self.in_side else "out"
                    # a back-and-forth before confirmation cancels out
                    t.pending = None if (t.pending and t.pending != kind) else kind
            if t.pending and t.confirmed:
                kind, t.pending = t.pending, None
                if kind == "in":
                    self.boarded += 1
                else:
                    self.alighted += 1
                t.counted.append((now, kind))
                events.append((t.id, kind))
        return events

    def reset(self):
        self.boarded = 0
        self.alighted = 0
