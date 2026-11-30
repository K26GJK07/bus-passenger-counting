"""
counting.py
乗降判定ロジック（カメラ・Hailo・BoT-SORT に依存しない）

counter.py から毎フレーム呼び出され、
  入力: 時刻・画面サイズ・トラック一覧（トラッカーID、bbox、Re-ID特徴量）
  出力: 乗降イベント（entry / exit / exit_cancel / reappear）
を返す。PC 上でも合成データでテストできる。

用語
  tracker_id : BoT-SORT が付ける ID（隠れると変わることがある）
  person_id  : このモジュールが付ける人物 ID（ログ・画面に使う）
               降車後に戻ってきた人は、特徴量の照合で同じ person_id に戻す
"""

from dataclasses import dataclass
from typing import Optional
import numpy as np


# ============================================================
# 設定
# ============================================================
@dataclass
class CounterConfig:
    door_side: str = "left"            # door ゾーンの位置 "left" / "right"
    door_ratio: float = 0.40           # door ゾーンの幅（画面幅に対する割合）
    exit_area_ratio: float = 0.08      # 出口判定エリアの幅（画面幅に対する割合、door 側の端から）
    entry_confirm_sec: float = 0.4     # inside に入ってから乗車確定までの時間
    exit_confirm_area_sec: float = 0.4 # 出口判定エリアで消えたときの降車確定時間
    exit_confirm_mid_sec: float = 1.5  # それ以外の door ゾーンで消えたときの降車確定時間
    stable_frames: int = 3             # 乗車判定の対象にする最小検出フレーム数
    match_delay_sec: float = 0.3       # 新しいトラックを照合するまでの待機時間
    reid_match_thresh: float = 0.75    # 同一人物とみなすコサイン類似度
    gallery_ttl_sec: float = 30.0      # 降車した人の特徴量を記憶する時間
    person_ttl_sec: float = 60.0       # 見えなくなった人物の状態を保持する時間
    visible_margin_px: int = 5         # 全身が映っているとみなす画面端からの余白

    def validate(self):
        if self.door_side not in ("left", "right"):
            raise ValueError(f"door_side は 'left' か 'right': {self.door_side!r}")
        if not 0.0 < self.door_ratio < 1.0:
            raise ValueError(f"door_ratio は 0〜1 の範囲: {self.door_ratio}")
        if not 0.0 < self.exit_area_ratio < self.door_ratio:
            raise ValueError("exit_area_ratio は 0 より大きく door_ratio より小さくしてください")
        if self.match_delay_sec > self.entry_confirm_sec:
            raise ValueError("match_delay_sec は entry_confirm_sec 以下にしてください"
                             "（照合が終わる前に乗車が確定してしまうため）")


# ============================================================
# 入出力データ
# ============================================================
@dataclass
class TrackObs:
    """1フレーム分のトラック観測"""
    tracker_id: int
    box: tuple                              # (x1, y1, x2, y2)
    smooth_feat: Optional[np.ndarray] = None  # BoT-SORT の平滑化特徴量
    curr_feat: Optional[np.ndarray] = None    # そのフレームの特徴量


@dataclass
class Event:
    event_id: int
    type: str                # entry / exit / exit_cancel / reappear
    timestamp: float         # 発生時刻（境界を越えた・消えた時刻）
    confirmed_at: float      # 確定した時刻
    person_id: int
    tracker_id: int
    related_event_id: Optional[int] = None
    time_gap: Optional[float] = None
    similarity: Optional[float] = None
    detail: str = ""         # exit: "area" / "mid"
    frame: object = None     # 写真用フレーム（ログには書かない）


@dataclass
class Geometry:
    boundary_x: int
    exit_x: int
    door_zone: tuple
    inside_zone: tuple


# ============================================================
# 人物の状態
# ============================================================
@dataclass
class Person:
    person_id: Optional[int]     # 照合待ちの間は None
    tracker_id: int
    first_seen: float
    first_zone: str
    zone: str
    zone_since: float
    last_seen: float
    last_box: tuple
    seen_frames: int = 0
    was_inside: bool = False
    entered: bool = False
    exited: bool = False
    exit_event_id: Optional[int] = None
    exit_ts: Optional[float] = None       # 降車イベントの発生時刻
    exit_confirmed_at: Optional[float] = None
    exit_decremented: bool = False        # 降車時に在車人数を減らしたか
    feat: Optional[np.ndarray] = None     # 全身が映っていたときの特徴量
    last_feat_any: Optional[np.ndarray] = None
    cross_frame: object = None            # inside に入った瞬間のフレーム
    last_frame: object = None             # 最後に見えたフレーム
    in_exit_area: bool = False            # 最後の位置が出口判定エリアにかかっていたか
    seen_now: bool = False


def _cos(a, b):
    if a is None or b is None:
        return None
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    if na == 0 or nb == 0:
        return None
    return float(np.dot(a, b) / (na * nb))


# ============================================================
# 本体
# ============================================================
class PassengerCounter:
    def __init__(self, cfg: CounterConfig):
        cfg.validate()
        self.cfg = cfg
        self.persons = {}        # person_id -> Person（確定済み）
        self.provisional = {}    # tracker_id -> Person（照合待ち）
        self.tid_map = {}        # tracker_id -> person_id
        self.gallery = {}        # person_id -> Person（降車済みで照合対象）
        self._next_pid = 1
        self._next_eid = 1
        self.entry_count = 0
        self.exit_count = 0
        self.current_count = 0
        self.last_geometry = None

    # ── ジオメトリ ──────────────────────────────────────────
    def geometry(self, w: int) -> Geometry:
        door_w = int(w * self.cfg.door_ratio)
        exit_w = int(w * self.cfg.exit_area_ratio)
        if self.cfg.door_side == "left":
            bx, ex = door_w, exit_w
            return Geometry(bx, ex, (0, bx), (bx, w))
        bx, ex = w - door_w, w - exit_w
        return Geometry(bx, ex, (bx, w), (0, bx))

    def zone_of(self, box, g: Geometry) -> str:
        cx = (box[0] + box[2]) / 2
        is_left = cx < g.boundary_x
        if self.cfg.door_side == "left":
            return "door" if is_left else "inside"
        return "inside" if is_left else "door"

    def door_edge_x(self, box) -> float:
        """bbox のドア側の辺の x 座標"""
        return box[0] if self.cfg.door_side == "left" else box[2]

    def in_exit_area(self, box, g: Geometry) -> bool:
        x = self.door_edge_x(box)
        return x <= g.exit_x if self.cfg.door_side == "left" else x >= g.exit_x

    # ── 内部ヘルパ ─────────────────────────────────────────
    def _new_event(self, **kw) -> Event:
        ev = Event(event_id=self._next_eid, **kw)
        self._next_eid += 1
        return ev

    def _assign_pid(self, p: Person):
        p.person_id = self._next_pid
        self._next_pid += 1
        self.persons[p.person_id] = p
        self.tid_map[p.tracker_id] = p.person_id

    def _fully_visible(self, box, w, h) -> bool:
        m = self.cfg.visible_margin_px
        return box[0] > m and box[1] > m and box[2] < w - m and box[3] < h - m

    def _observe(self, p: Person, ob: TrackObs, zone: str, now, w, h, g, frame):
        if zone != p.zone:
            p.zone = zone
            p.zone_since = now
            p.cross_frame = frame if zone == "inside" else None
        if zone == "inside":
            p.was_inside = True
        p.last_seen = now
        p.last_box = ob.box
        p.seen_frames += 1
        p.last_frame = frame
        p.in_exit_area = self.in_exit_area(ob.box, g)
        p.seen_now = True
        if ob.smooth_feat is not None:
            p.last_feat_any = ob.smooth_feat.copy()
            if self._fully_visible(ob.box, w, h):
                p.feat = ob.smooth_feat.copy()

    # ── メイン ─────────────────────────────────────────────
    def update(self, now: float, w: int, h: int, observations, frame=None):
        cfg = self.cfg
        g = self.geometry(w)
        self.last_geometry = g
        events = []

        for p in self.persons.values():
            p.seen_now = False
        for p in self.provisional.values():
            p.seen_now = False

        # ── 1. 観測を人物に割り当てる ───────────────────────
        for ob in observations:
            zone = self.zone_of(ob.box, g)
            tid = ob.tracker_id

            if tid in self.provisional:
                self._observe(self.provisional[tid], ob, zone, now, w, h, g, frame)
                continue

            pid = self.tid_map.get(tid)
            p = self.persons.get(pid) if pid is not None else None

            if p is not None and p.exited:
                # 降車確定後に同じトラッカーIDが復活した
                sim = _cos(ob.curr_feat, p.feat)
                if sim is not None and sim < cfg.reid_match_thresh:
                    # 見た目が違う → 別人が ID を引き継いだとみなし、切り離す
                    del self.tid_map[tid]
                    p = None
                else:
                    p.exited = False
                    self.exit_count -= 1
                    if p.exit_decremented:
                        self.current_count += 1
                    self.gallery.pop(p.person_id, None)
                    events.append(self._new_event(
                        type="exit_cancel", timestamp=now, confirmed_at=now,
                        person_id=p.person_id, tracker_id=tid,
                        related_event_id=p.exit_event_id,
                        time_gap=round(now - p.exit_ts, 3),
                        similarity=None if sim is None else round(sim, 4)))

            if p is None:
                p = Person(person_id=None, tracker_id=tid, first_seen=now,
                           first_zone=zone, zone=zone, zone_since=now,
                           last_seen=now, last_box=ob.box)
                self._observe(p, ob, zone, now, w, h, g, frame)
                # door で現れ、照合対象がいるときだけ照合待ちにする
                if zone == "door" and self.gallery:
                    self.provisional[tid] = p
                else:
                    self._assign_pid(p)
                continue

            self._observe(p, ob, zone, now, w, h, g, frame)

        # ── 2. 照合待ちの解決 ────────────────────────────────
        claimed = set()
        for tid, p in list(self.provisional.items()):
            if not p.seen_now:
                continue
            if now - p.first_seen < cfg.match_delay_sec:
                continue
            best_pid, best_sim = None, -1.0
            for gpid, gp in self.gallery.items():
                if gpid in claimed:
                    continue
                sim = _cos(p.last_feat_any, gp.feat)
                if sim is not None and sim > best_sim:
                    best_pid, best_sim = gpid, sim
            del self.provisional[tid]
            if best_pid is not None and best_sim >= cfg.reid_match_thresh:
                old = self.gallery.pop(best_pid)
                claimed.add(best_pid)
                # 古いトラッカーIDの対応を外し、新しいIDを付け替える
                for t, pp in list(self.tid_map.items()):
                    if pp == best_pid:
                        del self.tid_map[t]
                self.tid_map[tid] = best_pid
                gap = round(now - old.exit_ts, 3)
                old.tracker_id = tid
                old.first_seen, old.first_zone = p.first_seen, p.first_zone
                old.zone, old.zone_since = p.zone, p.zone_since
                old.last_seen, old.last_box = p.last_seen, p.last_box
                old.seen_frames = p.seen_frames
                old.was_inside = p.was_inside
                old.entered = False      # 戻ってきた後の乗車を再度記録する
                old.exited = False
                old.cross_frame, old.last_frame = p.cross_frame, p.last_frame
                old.in_exit_area, old.seen_now = p.in_exit_area, True
                old.last_feat_any = p.last_feat_any
                if p.feat is not None:
                    old.feat = p.feat
                events.append(self._new_event(
                    type="reappear", timestamp=p.first_seen, confirmed_at=now,
                    person_id=best_pid, tracker_id=tid,
                    related_event_id=old.exit_event_id,
                    time_gap=gap, similarity=round(best_sim, 4)))
            else:
                self._assign_pid(p)

        # ── 3. 乗車判定 ─────────────────────────────────────
        for p in self.persons.values():
            if not p.seen_now or p.entered:
                continue
            if (p.first_zone == "door" and p.zone == "inside"
                    and p.seen_frames >= cfg.stable_frames
                    and now - p.zone_since >= cfg.entry_confirm_sec):
                p.entered = True
                self.entry_count += 1
                self.current_count += 1
                events.append(self._new_event(
                    type="entry", timestamp=p.zone_since, confirmed_at=now,
                    person_id=p.person_id, tracker_id=p.tracker_id,
                    frame=p.cross_frame))
                p.cross_frame = None

        # ── 4. 降車判定 ─────────────────────────────────────
        for p in self.persons.values():
            if p.seen_now or p.exited or not p.was_inside or p.zone != "door":
                continue
            wait = cfg.exit_confirm_area_sec if p.in_exit_area else cfg.exit_confirm_mid_sec
            if now - p.last_seen >= wait:
                p.exited = True
                p.exit_ts = p.last_seen
                p.exit_confirmed_at = now
                self.exit_count += 1
                p.exit_decremented = self.current_count > 0
                self.current_count = max(0, self.current_count - 1)
                ev = self._new_event(
                    type="exit", timestamp=p.last_seen, confirmed_at=now,
                    person_id=p.person_id, tracker_id=p.tracker_id,
                    detail="area" if p.in_exit_area else "mid",
                    frame=p.last_frame)
                p.exit_event_id = ev.event_id
                p.last_frame = None
                events.append(ev)
                if p.feat is not None or p.last_feat_any is not None:
                    if p.feat is None:
                        p.feat = p.last_feat_any
                    self.gallery[p.person_id] = p

        # ── 5. 後片付け ─────────────────────────────────────
        for gpid in [k for k, gp in self.gallery.items()
                     if now - gp.exit_confirmed_at > cfg.gallery_ttl_sec]:
            del self.gallery[gpid]
        for pid in [k for k, p in self.persons.items()
                    if not p.seen_now and k not in self.gallery
                    and now - p.last_seen > cfg.person_ttl_sec]:
            del self.persons[pid]
        live = set(self.persons)
        for t in [t for t, pid in self.tid_map.items() if pid not in live]:
            del self.tid_map[t]
        for t in [t for t, p in self.provisional.items()
                  if now - p.last_seen > cfg.person_ttl_sec]:
            del self.provisional[t]
        # 降車判定の待ち時間を過ぎた人のフレーム参照は解放する
        for p in self.persons.values():
            if not p.seen_now and now - p.last_seen > cfg.exit_confirm_mid_sec:
                p.last_frame = None
                p.cross_frame = None

        return events

    # ── 描画用の情報 ───────────────────────────────────────
    def draw_items(self, now: float):
        """現在映っている人と、降車判定待ちの人の表示情報を返す"""
        cfg = self.cfg
        items = []
        for tid, p in self.provisional.items():
            if p.seen_now:
                items.append(dict(kind="matching", box=p.last_box, label=f"T{tid:03d} ?",
                                  edge=self.door_edge_x(p.last_box), in_area=p.in_exit_area))
        for p in self.persons.values():
            if p.seen_now:
                if p.entered:
                    kind, tag = "entered", " IN"
                elif p.first_zone == "door" and p.zone == "inside":
                    remain = max(0.0, cfg.entry_confirm_sec - (now - p.zone_since))
                    kind, tag = "entering", f" in {remain:.1f}s"
                else:
                    kind, tag = "tracking", ""
                items.append(dict(kind=kind, box=p.last_box,
                                  label=f"P{p.person_id:03d}{tag}",
                                  edge=self.door_edge_x(p.last_box), in_area=p.in_exit_area))
            elif not p.exited and p.was_inside and p.zone == "door":
                wait = cfg.exit_confirm_area_sec if p.in_exit_area else cfg.exit_confirm_mid_sec
                remain = wait - (now - p.last_seen)
                if remain > 0:
                    where = "area" if p.in_exit_area else "mid"
                    items.append(dict(kind="exiting", box=p.last_box,
                                      label=f"P{p.person_id:03d} out? {remain:.1f}s [{where}]",
                                      edge=self.door_edge_x(p.last_box), in_area=p.in_exit_area))
        return items
