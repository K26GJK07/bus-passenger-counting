"""
config/schema.py
設定項目の定義（唯一の真実）。テンプレ生成・読み込みの検証・ランチャー画面がすべてここを参照する。

項目を足すときは FIELDS に1行足すだけでよい（docs/config_spec.md §6）。
"""

from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class Field:
    section: str
    key: str
    type: type                     # bool / int / float / str
    default: object
    label: str                     # ランチャーに出す名前
    page: str = "detail"           # "basic" / "detail" / "hidden"
    help: str = ""                 # テンプレのコメント・ランチャー下部の説明
    choices: Optional[tuple] = None   # 固定の選択肢
    dynamic: Optional[str] = None     # 実行時に作る選択肢: "modes" / "yolo_models"
    step: Optional[float] = None      # 数値: ←→ の刻み
    low: Optional[float] = None       # 数値: 下限
    high: Optional[float] = None      # 数値: 上限
    toggle: bool = False              # 運用トグル（モードで上書きできる）
    display: Optional[dict] = None    # 値 → 表示名（例: left → 左）

    @property
    def name(self):
        return f"{self.section}.{self.key}"


def _num(section, key, type_, default, label, step, low, high, page="detail", help="", display=None):
    return Field(section, key, type_, default, label, page=page, help=help,
                 step=step, low=low, high=high, display=display)


def _bool(section, key, default, label, page="detail", help="", toggle=False):
    return Field(section, key, bool, default, label, page=page, help=help,
                 choices=(False, True), toggle=toggle)


FIELDS = [
    # ── [mode] ────────────────────────────────────────────
    Field("mode", "active", str, "normal", "モード", page="basic", dynamic="modes",
          help="起動時のモード（[modes.<名前>] の運用トグルが既定を上書きする）"),

    # ── [model] ───────────────────────────────────────────
    Field("model", "hailo_arch", str, "auto", "Hailo チップ", page="hidden",
          choices=("auto", "hailo8", "hailo8l"),
          help="auto = 起動時に判定。判定に失敗するときだけ hailo8 / hailo8l に固定する"),
    Field("model", "yolo_model", str, "yolov11n", "検出モデル", page="basic", dynamic="yolo_models",
          help="models/<チップ>/ の .hef から選ぶ（n = 軽い / s = 精度寄り）"),
    _num("model", "conf_threshold", float, 0.25, "検出スコアの下限", 0.05, 0.05, 0.95,
         help="低スコアの検出も BoT-SORT の2段目の照合に使うため 0.25"),
    Field("model", "resolution", str, "1280x720", "解像度", page="basic",
          choices=("640x480", "1280x720", "1920x1080")),

    # ── [zone] ────────────────────────────────────────────
    Field("zone", "door_side", str, "left", "ドアの位置", page="basic",
          choices=("left", "right"), display={"left": "左", "right": "右"},
          help="door ゾーンを画面の左右どちらに置くか"),
    _num("zone", "door_ratio", float, 0.40, "ドアゾーンの幅", 0.05, 0.05, 0.95, page="basic",
         help="door ゾーンが画面幅に占める割合（inside は残り）"),
    _num("zone", "exit_area_ratio", float, 0.08, "出口判定エリアの幅", 0.01, 0.01, 0.95,
         help="door 側の画面端からの幅（画面幅に対する割合）。ドアゾーンの幅より小さく"),

    # ── [camera] ──────────────────────────────────────────
    _bool("camera", "flip_horizontal", False, "左右反転", help="カメラの取り付け向きに合わせる"),
    _bool("camera", "flip_vertical", True, "上下反転", help="カメラの取り付け向きに合わせる"),

    # ── [tracking] ────────────────────────────────────────
    _num("tracking", "tracker_fps", int, 20, "追跡のFPS", 1, 1, 60,
         help="BoT-SORT に渡すFPS。実測のFPSに合わせる（Pi ごとに違う）"),
    _num("tracking", "track_buffer_sec", float, 1.5, "見失い保持時間(秒)", 0.5, 0.5, 10,
         help="見失ったトラックを保持する時間"),
    _num("tracking", "entry_confirm_sec", float, 0.4, "乗車確定(秒)", 0.1, 0.1, 3,
         help="inside に入ってから乗車確定まで"),
    _num("tracking", "exit_confirm_area_sec", float, 0.4, "降車確定・エリア内(秒)", 0.1, 0.1, 5,
         help="出口判定エリアで消えてから降車確定まで"),
    _num("tracking", "exit_confirm_mid_sec", float, 0.0, "降車確定・途中(秒)", 0.1, 0.0, 10,
         help="それ以外の door ゾーンで消えてから降車確定まで。0 = 見失い保持時間に合わせる"),
    _num("tracking", "stable_frames", int, 3, "乗車判定の最小フレーム", 1, 1, 10,
         help="乗車判定の対象にする最小検出フレーム数"),
    _num("tracking", "match_delay_sec", float, 0.3, "照合の待ち時間(秒)", 0.1, 0.0, 2,
         help="新しく現れた人を照合するまでの待ち時間。乗車確定以下に"),
    _num("tracking", "reid_match_thresh", float, 0.75, "同一人物の類似度", 0.01, 0.0, 1.0,
         help="降車後に戻った人を同一人物とみなす類似度。Re-ID の次元で適値が違う（Pi ごとに調整）"),
    _num("tracking", "gallery_ttl_sec", float, 30.0, "降車者の記憶時間(秒)", 5, 5, 120,
         help="降車した人の特徴量を記憶する時間"),
    _num("tracking", "person_ttl_sec", float, 60.0, "見失い人物の保持(秒)", 5, 5, 300,
         help="見えなくなった人物の状態を保持する時間"),
    _num("tracking", "visible_margin_px", int, 5, "全身判定の余白(px)", 1, 0, 50,
         help="全身が映っているとみなす画面端からの余白"),

    # ── [botsort] ─────────────────────────────────────────
    _num("botsort", "track_high_thresh", float, 0.5, "BoT-SORT 1段目スコア", 0.05, 0.05, 0.95,
         help="1段目の照合に使う検出スコア。検出スコアの下限より大きく"),
    _num("botsort", "track_low_thresh", float, 0.1, "BoT-SORT 2段目スコア下限", 0.05, 0.0, 0.95,
         help="2段目の照合に使う検出スコアの下限"),
    _num("botsort", "new_track_thresh", float, 0.6, "BoT-SORT 新トラックのスコア", 0.05, 0.05, 0.95,
         help="新しいトラックを作る検出スコア"),
    _num("botsort", "match_thresh", float, 0.8, "BoT-SORT 照合距離の上限", 0.05, 0.05, 1.0,
         help="照合の距離の上限"),
    _num("botsort", "proximity_thresh", float, 0.5, "BoT-SORT 重なりの下限", 0.05, 0.0, 1.0,
         help="枠の重なり（IoU）がこれ未満なら Re-ID で照合しない"),
    _num("botsort", "appearance_thresh", float, 0.25, "BoT-SORT 見た目の距離", 0.01, 0.0, 1.0,
         help="Re-ID の距離（1-類似度）がこれ以下なら同じトラック。Re-ID の次元で適値が違う（Pi ごとに調整）"),

    # ── [live] ────────────────────────────────────────────
    _bool("live", "web_stream", True, "web配信", page="basic", toggle=True,
          help="ブラウザに映像と統計を出す。OFF なら web サーバを起動せず、描画も省く"),

    # ── [logs]（docs/recording_rotation_spec.md） ─────────────
    _bool("logs", "enable", True, "ログ", page="basic",
          help="乗降イベント・設定・処理時間・ヘルスを data/logs/<日付>/<時刻>/ に書く。"
               "OFF にすると通信部分（comm）が乗降客数を送れない"),
    _num("logs", "keep_days", int, 7, "ログの保存期間(日)", 1, 0, 3650, page="basic", display={0: "0（消さない）"},
         help="起動したときに、この日数より前の日付フォルダを消す。0 = 消さない"),

    # ── [recording] ───────────────────────────────────────
    _bool("recording", "enable", False, "録画", page="basic", toggle=True,
          help="描画前の映像とフレームごとの時刻を data/recordings/<日付>/<時刻>/ に保存する"),
    _num("recording", "keep_days", int, 0, "録画の保存期間(日)", 1, 0, 3650, page="basic", display={0: "0（消さない）"},
         help="起動したときに、この日数より前の日付フォルダを消す。0 = 消さない（再生のときは消さない）"),
    _num("recording", "segment_sec", int, 300, "録画1ファイルの長さ(秒)", 60, 60, 1800),
    _num("recording", "min_free_gb", float, 2.0, "録画を止める空き容量(GB)", 0.5, 0.5, 50),
    _num("recording", "queue_size", int, 40, "録画の保存待ち上限(フレーム)", 10, 10, 200),

    # ── [health]（docs/health_monitor_spec.md） ──────────────
    _bool("health", "enable", True, "ヘルス監視", page="basic", toggle=True,
          help="電源・温度・CPU・カメラ・録画を監視して記録する（状態ページ /status に表示）"),
    _num("health", "interval_sec", int, 5, "ヘルスの記録間隔(秒)", 1, 1, 60),
    _bool("health", "log", True, "ヘルスを CSV に記録", help="ログのフォルダの health.csv に記録する（ログ OFF なら記録しない）"),
    _bool("health", "log_pi_power", False, "Pi本体の電力も記録", help="CSV にだけ残す（画面には出さない）"),

    # ── [launch] ──────────────────────────────────────────
    _bool("launch", "open_browser", True, "ブラウザを自動で開く", toggle=True,
          help="起動したら状態ページを開く（VSCode のターミナルなら PC のブラウザで開く）。web配信が OFF のときは開かない"),

    # ── [paths]（手編集。プロジェクトフォルダ基準の相対パス、または絶対パス） ──
    Field("paths", "record_dir", str, "data/recordings", "録画の保存先", page="hidden"),
    Field("paths", "log_dir", str, "data/logs", "ログの保存先", page="hidden"),
]

FIELD_MAP = {(f.section, f.key): f for f in FIELDS}

# 廃止した項目（config.toml に残っていてもエラーにせず、警告して無視する。保存すると消える）
REMOVED_SECTIONS = {"photo": "写真の機能は廃止しました（録画で代わりになるため）"}
REMOVED_KEYS = {("paths", "photo_dir"): "写真の機能は廃止しました"}
SECTIONS = list(dict.fromkeys(f.section for f in FIELDS))   # 出てくる順
TOGGLES = [f for f in FIELDS if f.toggle]

SECTION_TITLES = {
    "mode": "モード", "model": "モデル", "zone": "ゾーン", "camera": "カメラ",
    "tracking": "追跡・乗降判定", "botsort": "BoT-SORT", "live": "表示",
    "logs": "ログ", "recording": "録画", "health": "ヘルス監視", "launch": "起動", "paths": "保存先（手編集）",
}

# 既定のモード（運用トグルだけを上書きする。docs/config_spec.md §4.2）
DEFAULT_MODES = {
    "normal": {},
    "field_trial": {                     # 状態ページ（/status）で常に確認する。描画は映像を見ているときだけ
        "live": {"web_stream": True},
        "recording": {"enable": True},
        "health": {"enable": True},
        "launch": {"open_browser": True},   # 開くのは状態ページ（軽い）
    },
    "production": {
        "live": {"web_stream": False},
        "launch": {"open_browser": False},
    },
}


def defaults():
    """既定値を {section: {key: value}} で返す"""
    out = {}
    for f in FIELDS:
        out.setdefault(f.section, {})[f.key] = f.default
    return out


# ============================================================
# TOML の書き出し（値の文字列化とテンプレ）
# ============================================================
def toml_value(v):
    """Python の値を TOML の値の文字列にする"""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        s = repr(round(v, 6))
        return s if ("." in s or "e" in s or "inf" in s or "nan" in s) else s + ".0"
    s = str(v).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{s}"'


def mode_header(name, section):
    return f"[modes.{name}.{section}]"


def field_comment(f):
    """テンプレで項目の上に書く説明の行"""
    note = f.label + (f"。{f.help}" if f.help else "")
    if f.step is not None:
        note += f"（{f.low}〜{f.high}）"
    elif f.choices and f.type is not bool:
        note += "（" + " / ".join(str(c) for c in f.choices) + "）"
    return f"# {note}"


def section_comment(section):
    """テンプレでセクションの上に書く見出しの行"""
    return f"# ── {SECTION_TITLES.get(section, section)} " + "─" * 30


def template(base=None, modes=None):
    """コメント付きの config.toml を作る（無いときに書き出す）"""
    base = base or defaults()
    modes = DEFAULT_MODES if modes is None else modes
    lines = [
        "# バス乗降カウンター 設定ファイル（この Pi 専用。git 管理外）",
        "# 編集は  python3 counter_record.py --configure  の画面で行うのがおすすめ。",
        "# 手で書き換えてもよい（値の部分だけ書き換えると、コメントは残る）。",
        "# 項目の説明: docs/config_spec.md",
        "",
    ]
    for section in SECTIONS:
        lines.append(section_comment(section))
        lines.append(f"[{section}]")
        for f in FIELDS:
            if f.section != section:
                continue
            lines.append(field_comment(f))
            lines.append(f"{f.key} = {toml_value(base[section][f.key])}")
        lines.append("")

    lines.append("# ── モード一覧 " + "─" * 30)
    lines.append("# [modes.<名前>.<セクション>] に、既定から変える運用トグルだけを書く。")
    lines.append("# 運用トグル: " + " / ".join(f.name for f in TOGGLES))
    lines.append("")
    for name, secs in modes.items():
        lines.append(f"[modes.{name}]")
        for section, kv in secs.items():
            lines.append(mode_header(name, section))
            for k, v in kv.items():
                lines.append(f"{k} = {toml_value(v)}")
        lines.append("")
    return "\n".join(lines)
