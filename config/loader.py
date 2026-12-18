"""
config/loader.py
config.toml の読み込み・検証・モード合成・今回だけの変更（--set / ランチャー）・保存・print_loaded。
Hailo・カメラには依存しない（PC でも動く）。仕様: docs/config_spec.md §5
"""

import os
import re
import tomllib
from types import SimpleNamespace

from config.schema import (FIELDS, FIELD_MAP, SECTIONS, TOGGLES, DEFAULT_MODES,
                           REMOVED_SECTIONS, REMOVED_KEYS,
                           field_comment as schema_field_comment,
                           section_comment as schema_section_comment,
                           defaults, toml_value, template, mode_header)

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(PROJECT_DIR, "config.toml")
MODEL_DIR   = os.path.join(PROJECT_DIR, "models")
TOGGLE_KEYS = {(f.section, f.key) for f in TOGGLES}
MODE_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")

FIX_HINT = "直し方: python3 counter_record.py --configure で開いて直す（または config.toml を手で直す）"


class ConfigError(Exception):
    def __init__(self, problems):
        self.problems = problems
        super().__init__("\n".join(f"  → {p}" if p == FIX_HINT else f"  ✗ {p}" for p in problems))


# ============================================================
# 値の変換・チェック
# ============================================================
def coerce(f, v):
    """TOML から読んだ値を項目の型に合わせる。合わなければ ValueError"""
    if f.type is bool:
        if isinstance(v, bool):
            return v
    elif f.type is int:
        if isinstance(v, int) and not isinstance(v, bool):
            return v
    elif f.type is float:
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    elif f.type is str:
        if isinstance(v, str):
            return v
    raise ValueError(f"{f.name} の型が違います（{f.type.__name__} のはず）: {v!r}")


def parse_text(f, text):
    """--set の文字列を項目の型に変換する"""
    t = text.strip()
    try:
        if f.type is bool:
            if t.lower() in ("true", "1", "on", "yes"):
                return True
            if t.lower() in ("false", "0", "off", "no"):
                return False
            raise ValueError
        if f.type is int:
            return int(t)
        if f.type is float:
            return float(t)
        return t.strip('"')
    except ValueError:
        raise ValueError(f"{f.name} に {f.type.__name__} として読めない値: {text!r}") from None


def check_value(f, v):
    """範囲・選択肢のチェック。問題があればメッセージ、無ければ None"""
    if f.low is not None and not (f.low <= v <= f.high):
        return f"{f.name} = {v} は範囲外です（{f.low}〜{f.high}）"
    if f.choices is not None and f.type is not bool and v not in f.choices:
        return f"{f.name} = {v!r} は選べません（{' / '.join(map(str, f.choices))}）"
    return None


def cross_check(values):
    """複数の項目にまたがるチェック。[(項目名, メッセージ)] を返す
    （counting.py の CounterConfig.validate() と同じ内容。PassengerCounter でも再チェックされる）"""
    z, t, m, b = values["zone"], values["tracking"], values["model"], values["botsort"]
    out = []
    if not 0.0 < z["exit_area_ratio"] < z["door_ratio"]:
        out.append(("zone.exit_area_ratio", "出口判定エリアの幅は 0 より大きく、ドアゾーンの幅より小さくしてください"))
    if t["match_delay_sec"] > t["entry_confirm_sec"]:
        out.append(("tracking.match_delay_sec", "照合の待ち時間は乗車確定以下にしてください（照合前に乗車が確定するため）"))
    if not m["conf_threshold"] < b["track_high_thresh"]:
        out.append(("model.conf_threshold", "検出スコアの下限は BoT-SORT 1段目スコアより小さくしてください"
                                            "（2段目の照合に渡す検出が無くなるため）"))
    return out


# ============================================================
# 読み込み → 正規化（既定 + モード）
# ============================================================
def read_file(path=CONFIG_PATH, create=True):
    """config.toml を dict で返す。無ければテンプレを書き出す。(raw, created)"""
    created = False
    if not os.path.exists(path):
        if not create:
            return {}, False
        _atomic_write(path, template())
        created = True
    with open(path, "rb") as fh:
        try:
            return tomllib.load(fh), created
        except tomllib.TOMLDecodeError as e:
            raise ConfigError([f"{path} を TOML として読めません: {e}"]) from None


def normalize(raw):
    """raw dict を (base, modes, errors, warnings) にする。
    base = {section: {key: value}}（不足は既定で補う）、modes = {name: {section: {key: value}}}。
    errors / warnings は [(項目名 or None, メッセージ)]。不正な値は既定値に置き換えて errors に入れる。"""
    base, errors, warnings = defaults(), [], []
    for section, table in raw.items():
        if section == "modes":
            continue
        if section in REMOVED_SECTIONS:
            warnings.append((None, f"[{section}] は無視します: {REMOVED_SECTIONS[section]}"
                                   "（設定画面で保存すると config.toml から消えます）"))
            continue
        if section not in SECTIONS or not isinstance(table, dict):
            errors.append((None, f"未知のセクション [{section}]"))
            continue
        for key, v in table.items():
            f = FIELD_MAP.get((section, key))
            if (section, key) in REMOVED_KEYS:
                warnings.append((None, f"{section}.{key} は無視します: {REMOVED_KEYS[(section, key)]}"
                                       "（設定画面で保存すると config.toml から消えます）"))
                continue
            if f is None:
                errors.append((None, f"未知のキー {section}.{key}"))
                continue
            try:
                v = coerce(f, v)
            except ValueError as e:
                errors.append((f.name, str(e)))
                continue
            msg = check_value(f, v)
            if msg:
                errors.append((f.name, msg))
                continue
            base[section][key] = v
    for f in FIELDS:
        table = raw.get(f.section)
        if not isinstance(table, dict) or f.key not in table:
            warnings.append((f.name, f"{f.name} が config.toml に無いので既定値 {toml_value(f.default)} を使います"))

    modes = {}
    raw_modes = raw.get("modes")
    if raw_modes is None:
        warnings.append((None, "[modes] が無いので既定のモード（normal / field_trial / production）を使います"))
        raw_modes = DEFAULT_MODES
    for name, table in raw_modes.items():
        if not MODE_NAME_RE.match(name) or not isinstance(table, dict):
            errors.append((None, f"モード名 {name!r} は英数字と _ だけにしてください"))
            continue
        modes[name] = {}
        for section, kv in table.items():
            if not isinstance(kv, dict):
                errors.append((None, f"[modes.{name}] に直接キーは書けません（{section}）。"
                                     f"[modes.{name}.<セクション>] に書いてください"))
                continue
            for key, v in kv.items():
                f = FIELD_MAP.get((section, key))
                if f is None or not f.toggle:
                    errors.append((None, f"[modes.{name}] には運用トグルだけ書けます: {section}.{key}"
                                         f"（運用トグル: {', '.join(t.name for t in TOGGLES)}）"))
                    continue
                try:
                    modes[name].setdefault(section, {})[key] = coerce(f, v)
                except ValueError as e:
                    errors.append((f.name, f"[modes.{name}] {e}"))

    if not modes:
        modes = {k: {s: dict(kv) for s, kv in v.items()} for k, v in DEFAULT_MODES.items()}
    if base["mode"]["active"] not in modes:
        errors.append(("mode.active", f"モード {base['mode']['active']!r} がありません"
                                      f"（{' / '.join(modes)}）"))
        base["mode"]["active"] = next(iter(modes))
    return base, modes, errors, warnings


def compose(base, modes, overrides=None):
    """既定 → modes[active] → 今回だけの変更 を合成した値 {section: {key: value}} を返す"""
    values = {s: dict(kv) for s, kv in base.items()}
    for section, kv in modes.get(base["mode"]["active"], {}).items():
        values[section].update(kv)
    for (section, key), v in (overrides or {}).items():
        values[section][key] = v
    return values


def parse_set(items):
    """--set SECTION.KEY=VALUE のリストを {(section, key): value} にする"""
    out = {}
    for item in items:
        name, sep, text = item.partition("=")
        section, _, key = name.strip().partition(".")
        f = FIELD_MAP.get((section, key))
        if not sep or f is None:
            raise ConfigError([f"--set の指定が正しくありません: {item!r}"
                               "（例: --set tracking.reid_match_thresh=0.8）"])
        try:
            v = parse_text(f, text)
        except ValueError as e:
            raise ConfigError([str(e)]) from None
        msg = check_value(f, v)
        if msg:
            raise ConfigError([f"--set {msg}"])
        out[(section, key)] = v
    return out


def resolve_path(p):
    return p if os.path.isabs(p) else os.path.join(PROJECT_DIR, p)


# ============================================================
# 設定オブジェクト
# ============================================================
def build(base, modes, overrides=None, warnings=()):
    """合成して検証し、cfg（cfg.zone.door_side のように読める）を返す。不正なら ConfigError"""
    values = compose(base, modes, overrides)
    problems = [msg for _, msg in cross_check(values)]
    for (section, key), v in (overrides or {}).items():
        msg = check_value(FIELD_MAP[(section, key)], v)
        if msg:
            problems.append(msg)
    if problems:
        raise ConfigError(problems)

    cfg = SimpleNamespace(**{s: SimpleNamespace(**kv) for s, kv in values.items()})
    cfg.values    = values
    cfg.base      = base
    cfg.modes     = modes
    cfg.mode      = base["mode"]["active"]
    cfg.overrides = {f"{s}.{k}": v for (s, k), v in (overrides or {}).items()}
    cfg.warnings  = list(warnings)
    # 派生値
    w, h = values["model"]["resolution"].split("x")
    cfg.model.size = (int(w), int(h))
    t = cfg.tracking
    t.exit_confirm_mid_eff = t.exit_confirm_mid_sec or t.track_buffer_sec   # 0 = 保持時間に合わせる
    for k in ("record_dir", "log_dir"):
        setattr(cfg.paths, k, resolve_path(getattr(cfg.paths, k)))
    return cfg


def load(path=CONFIG_PATH, set_items=()):
    """起動時の読み込み（strict）。未知キー・型・範囲の間違いは ConfigError、不足キーは警告だけ"""
    raw, created = read_file(path)
    if created:
        print(f"✓ config.toml が無かったので既定値で作りました: {path}")
    base, modes, errors, warnings = normalize(raw)
    if errors:
        raise ConfigError([msg for _, msg in errors] + [FIX_HINT])
    for _, msg in warnings:
        print(f"⚠ {msg}")
    return build(base, modes, parse_set(set_items), warnings)


def print_loaded(cfg, arch=None):
    """起動時に全設定を表示する（取り違え防止）"""
    over = {k for k in cfg.overrides}
    active = cfg.modes.get(cfg.mode, {})
    print("=" * 60)
    print(f"設定: config.toml / モード: {cfg.mode}" + (f" / チップ: {arch}" if arch else ""))
    for section in SECTIONS:
        if section == "mode":
            continue
        parts = []
        for f in FIELDS:
            if f.section != section:
                continue
            mark = ""
            if f.name in over:
                mark = "*"                         # 今回だけ変えた
            elif f.key in active.get(section, {}):
                mark = "(m)"                       # モードで上書き
            parts.append(f"{f.key}={cfg.values[section][f.key]}{mark}")
        print(f"  [{section}] " + "  ".join(parts))
    if cfg.overrides:
        print(f"  * 今回だけ変えた設定: {cfg.overrides}")
    print("=" * 60)


# ============================================================
# 保存（値だけ書き換え、コメント・並びは残す。docs/config_spec.md §7.4）
# ============================================================
_HEADER_RE = re.compile(r"^\s*\[([^\[\]]+)\]\s*(#.*)?$")
_KEY_RE    = re.compile(r"^(\s*)([A-Za-z0-9_\-]+)(\s*=\s*)(.*)$")


def _split_comment(rest):
    """'値  # コメント' を (値, '  # コメント') に分ける（"..." の中の # は無視）"""
    in_str, esc = False, False
    for i, ch in enumerate(rest):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "#":
            j = i
            while j > 0 and rest[j - 1] in " \t":
                j -= 1
            return rest[:j], rest[j:]
    return rest.rstrip(), ""


def _atomic_write(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")
    os.replace(tmp, path)


def _is_heading(line):
    """テンプレのセクション見出しのコメント（# ── 録画 ───）"""
    return line.startswith("# ──")


def _pop_tail(lines, pred):
    """lines の末尾から pred に合う行を取り除いて返す（順番はそのまま）"""
    tail = []
    while lines and pred(lines[-1]):
        tail.insert(0, lines.pop())
    return tail


def _key_index(body, key):
    for i, line in enumerate(body):
        m = _KEY_RE.match(line)
        if m and not line.lstrip().startswith("#") and m.group(2) == key:
            return i
    return None


def render(text, base, modes):
    """既存の config.toml の文字列 text を、base / modes の値に書き換えた文字列を返す。
    コメント・並びは残す。消えた項目はその説明のコメントごと消し、
    足りない項目は説明のコメント付きでテンプレと同じ位置に足す。"""
    desired = {}                                   # テーブル名 → {key: value}
    for section in SECTIONS:
        desired[section] = base[section]
    for name, secs in modes.items():
        desired[f"modes.{name}"] = {}
        for section, kv in secs.items():
            desired[f"modes.{name}.{section}"] = kv

    # ブロックに分ける: [(テーブル名 or None, [行])]
    blocks, cur = [], (None, [])
    for line in text.splitlines():
        m = _HEADER_RE.match(line)
        if m:
            blocks.append(cur)
            cur = (m.group(1).strip(), [line])
        else:
            cur[1].append(line)
    blocks.append(cur)

    chunks, seen = [], set()                       # [(テーブル名 or None, [行])]
    for table, lines in blocks:
        if table is None:                          # 先頭のコメント
            chunks.append((None, list(lines)))
            continue
        if table not in desired:                   # 未知のテーブル・消したモードは消す
            if not table.startswith("modes.") and chunks:
                prev = chunks[-1][1]               # その見出しのコメントも消す
                kept = _pop_tail(prev, lambda l: _is_heading(l) or not l.strip())
                prev += [l for l in kept if not _is_heading(l)]
                # 消すブロックの末尾にある次のセクションの見出しは残す
                prev += _pop_tail(list(lines), lambda l: _is_heading(l) or not l.strip())
            continue
        seen.add(table)
        want, done, body = desired[table], set(), []
        for line in lines:
            m = _KEY_RE.match(line)
            if m and not line.lstrip().startswith("#"):
                key = m.group(2)
                if key not in want or key in done:
                    _pop_tail(body, lambda l: l.lstrip().startswith("#") and not _is_heading(l))
                    continue                       # 未知キー・重複は、すぐ上の説明ごと消す
                _, comment = _split_comment(m.group(4))
                body.append(f"{m.group(1)}{key}{m.group(3)}{toml_value(want[key])}{comment}")
                done.add(key)
            else:
                body.append(line)
        # 不足キー: セクションの項目なら、テンプレの順で1つ前の項目の後ろに説明付きで足す
        tail = _pop_tail(body, lambda l: _is_heading(l) or not l.strip())
        prev_key = None
        for k, v in want.items():
            if k not in done:
                f = FIELD_MAP.get((table, k))
                add = ([schema_field_comment(f)] if f else []) + [f"{k} = {toml_value(v)}"]
                i = _key_index(body, prev_key) if prev_key else None
                pos = i + 1 if i is not None else len(body)
                if i is None and f and prev_key is None:
                    pos = 1                        # 先頭の項目ならヘッダの直後
                body[pos:pos] = add
            prev_key = k
        chunks.append((table, body + tail))

    # 無いセクションはテンプレの順の位置に、無いモードは末尾に足す
    for section in SECTIONS:
        if section in seen:
            continue
        kv = desired[section]
        new = [schema_section_comment(section), f"[{section}]"]
        for f in FIELDS:
            if f.section == section:
                new += [schema_field_comment(f), f"{f.key} = {toml_value(kv[f.key])}"]
        later = set(SECTIONS[SECTIONS.index(section) + 1:])
        at = next((i for i, (t, _) in enumerate(chunks)
                   if t is not None and (t in later or t.startswith("modes."))), len(chunks))
        if at > 0:
            prev = chunks[at - 1][1]
            moved = _pop_tail(prev, lambda l: _is_heading(l) or not l.strip())
            if not moved or moved[0].strip():
                moved.insert(0, "")
            chunks.insert(at, (section, [""] + new + moved))
        else:
            chunks.insert(0, (section, new + [""]))
        seen.add(section)

    out = [l for _, lines in chunks for l in lines]
    prev = None
    for table, kv in desired.items():
        if table in seen:
            continue
        sub = prev is not None and table.startswith(prev + ".")   # [modes.x] の直後の [modes.x.live] は詰める
        if out and out[-1].strip() and not sub:
            out.append("")
        prev = table if not sub else prev
        out.append(f"[{table}]")
        out += [f"{k} = {toml_value(v)}" for k, v in kv.items()]
    return "\n".join(out)


def save(path, base, modes):
    """base / modes を config.toml に保存する（コメント・並びは残す）"""
    text = open(path, encoding="utf-8").read() if os.path.exists(path) else template(base, modes)
    _atomic_write(path, render(text, base, modes))


# ============================================================
# モデルの列挙（ランチャーと起動時のチェックで使う）
# ============================================================
def list_yolo_models(arch):
    """models/<arch>/ の検出モデル名（拡張子なし）。arch=None なら全チップの和集合"""
    archs = [arch] if arch else ["hailo8", "hailo8l"]
    names = set()
    for a in archs:
        d = os.path.join(MODEL_DIR, a)
        if os.path.isdir(d):
            names |= {os.path.splitext(f)[0] for f in os.listdir(d)
                      if f.endswith(".hef") and "reid" not in f}
    return sorted(names)


def model_paths(arch, yolo_model):
    """(YOLO の .hef, Re-ID の .hef) を返す。無ければ ConfigError（起動を止める）"""
    d = os.path.join(MODEL_DIR, arch)
    yolo = os.path.join(d, f"{yolo_model}.hef")
    reids = sorted(f for f in os.listdir(d) if "reid" in f and f.endswith(".hef")) if os.path.isdir(d) else []
    problems = []
    if not os.path.isfile(yolo):
        have = list_yolo_models(arch)
        problems.append(f"検出モデル {yolo_model}.hef が {d} にありません"
                        f"（あるもの: {', '.join(have) or 'なし'}。m / l は ./setup.sh --models で取得）")
    if not reids:
        problems.append(f"Re-ID モデル（*reid*.hef）が {d} にありません")
    if problems:
        raise ConfigError(problems + [FIX_HINT])
    return yolo, os.path.join(d, reids[0])
