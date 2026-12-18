"""
config/launcher.py
ランチャー画面（curses）。設定の確認・変更・保存、今回だけ変えて起動、録画の再生まで画面で行う。
仕様: docs/config_spec.md §7

  python3 counter_record.py --configure   … 起動・再生までできる
  python3 config/launcher.py [config.toml] … 設定の編集と保存だけ（Hailo・カメラが無い PC でも動く）

操作: ↑↓ 項目 / ←→ 値 / Tab・Shift+Tab ページ / Space 録画の選択 / Enter 決定 / q・Esc 終了
"""

import copy
import csv
import curses
import locale
import os
import re
import socket
import sys
import unicodedata
from types import SimpleNamespace

if __name__ == "__main__":     # 単体起動のときはプロジェクトフォルダを import できるようにする
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import loader
import storage
from config.schema import FIELDS, SECTION_TITLES, TOGGLES, DEFAULT_MODES

PAGE_TITLES = {"basic": "基本", "detail": "詳細", "replay": "再生"}
REC_RE = re.compile(r"^rec_(\d{8}_\d{6})_(\d{3})\.mp4$")    # 平置き（2026-12-18 より前）
SEG_RE = re.compile(r"^rec_\d{3}\.mp4$")                        # recordings/<日付>/<時刻>/rec_001.mp4


# ============================================================
# 表示幅（日本語は2マス）
# ============================================================
def text_width(s):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def fit(s, width):
    """表示幅 width に収まるよう切り詰める"""
    out, w = "", 0
    for c in s:
        cw = 2 if unicodedata.east_asian_width(c) in "WF" else 1
        if w + cw > width:
            break
        out, w = out + c, w + cw
    return out


def pad(s, width):
    return s + " " * max(0, width - text_width(s))


# ============================================================
# 録画の一覧（再生ページ）
# ============================================================
def _has_times(path):
    return os.path.exists(os.path.splitext(path)[0] + "_frames.csv")


def list_sessions(record_dir):
    """record_dir の録画をセッションごとにまとめる。新しい順。
    新しい形（<日付>/<時刻>/rec_001.mp4）と、古い平置き（rec_<日時>_001.mp4）の両方を読む"""
    if not os.path.isdir(record_dir):
        return []
    groups = {}
    for name in sorted(os.listdir(record_dir)):
        path = os.path.join(record_dir, name)
        m = REC_RE.match(name)
        if m and _has_times(path):
            groups.setdefault(m.group(1), []).append(path)
        elif storage.DATE_RE.match(name) and os.path.isdir(path):
            for tname in sorted(os.listdir(path)):
                tdir = os.path.join(path, tname)
                if not (re.fullmatch(r"\d{6}", tname) and os.path.isdir(tdir)):
                    continue
                files = [os.path.join(tdir, f) for f in sorted(os.listdir(tdir))
                         if SEG_RE.match(f) and _has_times(os.path.join(tdir, f))]
                if files:
                    groups[name.replace("-", "") + "_" + tname] = files
    sessions = []
    for tag, files in groups.items():
        sessions.append(SimpleNamespace(tag=tag, files=files, seconds=_duration(files)))
    return sorted(sessions, key=lambda s: s.tag, reverse=True)


def _duration(files):
    """最初のファイルの最初の時刻から、最後のファイルの最後の時刻まで（秒）"""
    try:
        def times(path):
            with open(os.path.splitext(path)[0] + "_frames.csv", encoding="utf-8", newline="") as fh:
                return [float(r["timestamp"]) for r in csv.DictReader(fh)]
        first, last = times(files[0]), times(files[-1])
        return last[-1] - first[0] if first and last else None
    except (OSError, ValueError, KeyError):
        return None


def fmt_tag(tag):
    d, t = tag.split("_")
    return f"{d[:4]}-{d[4:6]}-{d[6:]} {t[:2]}:{t[2:4]}:{t[4:]}"


def fmt_duration(sec):
    if sec is None:
        return "  長さ不明"
    m, s = divmod(int(round(sec)), 60)
    return f"{m:3d}分{s:02d}秒"


# ============================================================
# キー入力（矢印キーは端末によって ESC [ A / ESC O A のどちらでも来るので両方読む）
# ============================================================
_SPECIAL = {curses.KEY_UP: "UP", curses.KEY_DOWN: "DOWN", curses.KEY_LEFT: "LEFT",
            curses.KEY_RIGHT: "RIGHT", curses.KEY_BTAB: "BTAB", curses.KEY_ENTER: "ENTER",
            curses.KEY_BACKSPACE: "BACKSPACE", curses.KEY_RESIZE: "RESIZE"}
_ESC_SEQ = {"[A": "UP", "[B": "DOWN", "[C": "RIGHT", "[D": "LEFT", "[Z": "BTAB",
            "OA": "UP", "OB": "DOWN", "OC": "RIGHT", "OD": "LEFT", "OM": "ENTER"}


def read_key(win):
    """押されたキーを "UP" / "ENTER" / "ESC" / 文字 などの文字列で返す"""
    k = win.get_wch()
    if isinstance(k, int):
        return _SPECIAL.get(k, "")
    if k in ("\n", "\r"):
        return "ENTER"
    if k in ("\x7f", "\b"):
        return "BACKSPACE"
    if k != "\x1b":
        return k
    win.timeout(60)                      # ESC の後ろに続く文字があればエスケープシーケンス（SSH の遅れも待つ）
    seq = ""
    try:
        while len(seq) < 2:
            try:
                c = win.get_wch()
            except curses.error:
                break
            seq += c if isinstance(c, str) else ""
    finally:
        win.timeout(-1)
    return _ESC_SEQ.get(seq, "ESC" if not seq else "")


# ============================================================
# 画面
# ============================================================
class Launcher:
    def __init__(self, path, allow_run, arch):
        self.path, self.allow_run, self.arch = path, allow_run, arch
        raw, created = loader.read_file(path)
        self.base, self.modes, file_errors, _ = loader.normalize(raw)
        self.saved_base, self.saved_modes = copy.deepcopy(self.base), copy.deepcopy(self.modes)
        self.file_errors = [msg for _, msg in file_errors]   # 未知キー等。保存すると直る
        self.message = f"config.toml を作りました: {path}" if created else ""
        self.pages = ["basic", "detail"] + (["replay"] if allow_run else [])
        self.page = 0
        self.sel = {p: 0 for p in self.pages}
        self.top = {p: 0 for p in self.pages}
        self.sessions = None            # 再生ページを開いたときに読む
        self.chosen = set()             # 選んだ録画のタグ
        self.result = None

    # ── 値の読み書き ─────────────────────────────────────
    def get(self, f, base=None, modes=None):
        base, modes = base or self.base, modes or self.modes
        if f.toggle:
            ov = modes.get(base["mode"]["active"], {}).get(f.section, {})
            if f.key in ov:
                return ov[f.key]
        return base[f.section][f.key]

    def set(self, f, v):
        if f.toggle:
            active = self.base["mode"]["active"]
            self.modes.setdefault(active, {}).setdefault(f.section, {})[f.key] = v
        else:
            self.base[f.section][f.key] = v

    def changed(self, f):
        """保存してある値と違うか（モードの切替で変わって見える運用トグルは、そのモードの保存値と比べる）"""
        saved = copy.deepcopy(self.saved_base)
        saved["mode"]["active"] = self.base["mode"]["active"]
        if f.name == "mode.active":
            return self.base["mode"]["active"] != self.saved_base["mode"]["active"]
        return self.get(f) != self.get(f, saved, self.saved_modes)

    def dirty(self):
        return self.base != self.saved_base or self.modes != self.saved_modes

    def choices(self, f):
        if f.dynamic == "modes":
            opts = list(self.modes)
        elif f.dynamic == "yolo_models":
            opts = loader.list_yolo_models(self.arch)
        else:
            opts = list(f.choices)
        cur = self.get(f)
        return opts if cur in opts else [cur] + opts

    def step(self, f, direction):
        if f.step is None:
            opts = self.choices(f)
            self.set(f, opts[(opts.index(self.get(f)) + direction) % len(opts)])
            return
        decimals = max(0, -int(f"{f.step:e}".split("e")[1]))
        v = round(round((self.get(f) + direction * f.step) / f.step) * f.step, decimals + 1)
        v = min(max(v, f.low), f.high)
        self.set(f, int(round(v)) if f.type is int else float(v))

    def show(self, f):
        v = self.get(f)
        if f.type is bool:
            return "ON" if v else "OFF"
        if f.display:
            return f.display.get(v, str(v))
        if f.name == "tracking.exit_confirm_mid_sec" and v == 0:
            return f"自動（={self.get_name('tracking.track_buffer_sec')}）"
        if f.type is float and f.step is not None:
            decimals = max(1, -int(f"{f.step:e}".split("e")[1]))
            return f"{v:.{decimals}f}"
        return str(v)

    def get_name(self, name):
        return self.get(next(f for f in FIELDS if f.name == name))

    # ── 検証 ────────────────────────────────────────────
    def problems(self):
        """{項目名: メッセージ}。画面で赤くする"""
        out = {}
        for f in FIELDS:
            msg = loader.check_value(f, self.get(f))
            if msg:
                out[f.name] = msg
        values = loader.compose(self.base, self.modes)
        for name, msg in loader.cross_check(values):
            out.setdefault(name, msg)
        model = self.base["model"]["yolo_model"]
        if model not in loader.list_yolo_models(self.arch):
            where = f"models/{self.arch}/" if self.arch else "models/"
            out["model.yolo_model"] = f"{model}.hef が {where} にありません"
        return out

    # ── 行 ──────────────────────────────────────────────
    def rows(self, page):
        if page == "replay":
            return self.sessions or []
        rows, last = [], None
        for f in FIELDS:
            if f.page != page:
                continue
            if page == "detail" and f.section != last:
                rows.append(("header", SECTION_TITLES.get(f.section, f.section)))
                last = f.section
            rows.append(("field", f))
        return rows

    def selectable(self, page):
        rows = self.rows(page)
        return [i for i, r in enumerate(rows) if page == "replay" or r[0] == "field"]

    # ── 描画 ────────────────────────────────────────────
    def put(self, y, x, text, attr=0):
        h, w = self.scr.getmaxyx()
        if 0 <= y < h and x < w - 1:
            try:
                self.scr.addstr(y, x, fit(text, w - 1 - x), attr)
            except curses.error:
                pass

    def draw(self):
        scr = self.scr
        scr.erase()
        h, w = scr.getmaxyx()
        if h < 14 or w < 50:
            self.put(0, 0, "端末が小さすぎます（50x14 以上にしてください）")
            scr.refresh()
            return
        page = self.pages[self.page]
        red, cyan, dim = curses.color_pair(1), curses.color_pair(2), curses.A_DIM

        # 見出し
        self.put(0, 1, "バス乗降カウンター 設定", curses.A_BOLD)
        x = 28
        for i, p in enumerate(self.pages):
            label = f"[{PAGE_TITLES[p]}]" if i == self.page else f" {PAGE_TITLES[p]} "
            self.put(0, x, label, curses.A_REVERSE if i == self.page else 0)
            x += text_width(label) + 1
        arch = self.arch or "判定できません（Hailo なし）"
        fixed = self.base["model"]["hailo_arch"]
        arch_note = f"（固定: {fixed}）" if fixed != "auto" else ("（自動判定）" if self.arch else "")
        self.put(1, 1, f"Pi: {socket.gethostname()} / チップ: {arch}{arch_note} / "
                       f"{os.path.relpath(self.path, loader.PROJECT_DIR)}", dim)
        self.put(2, 0, "─" * (w - 1), dim)

        body_top, body_h = 3, h - 8
        probs = self.problems()
        rows = self.rows(page)
        sel = self.sel[page]
        # スクロール（選択行を画面内に）
        if sel < self.top[page]:
            self.top[page] = sel
        if sel >= self.top[page] + body_h:
            self.top[page] = sel - body_h + 1
        top = self.top[page]

        if page == "replay":
            self.draw_replay(rows, sel, top, body_top, body_h)
            help_text = "Space: 選ぶ / 外す（複数可。古い順に続けて再生）  Enter: 決定"
            help_attr = 0
        else:
            label_w = max(text_width(r[1].label) for r in rows if r[0] == "field") + 2
            active = self.base["mode"]["active"]
            for i in range(top, min(len(rows), top + body_h)):
                kind, item = rows[i]
                y = body_top + i - top
                if kind == "header":
                    self.put(y, 1, f"── {item}", cyan)
                    continue
                f = item
                mark = "*" if self.changed(f) else " "
                line = f"{mark}{pad(f.label, label_w)}: ◀ {self.show(f)} ▶"
                attr = red if f.name in probs else 0
                if i == sel:
                    attr |= curses.A_REVERSE
                self.put(y, 1, line, attr)
                if f.toggle:
                    self.put(y, 1 + text_width(line) + 2, f"(モード {active})", dim)
            f = rows[sel][1]
            if f.name in probs:
                help_text, help_attr = probs[f.name], red
            else:
                help_text, help_attr = f.help or f.name, 0

        self.put(h - 5, 0, "─" * (w - 1), dim)
        self.put(h - 4, 1, help_text, help_attr)
        other = [m for n, m in probs.items() if page == "replay" or n != rows[sel][1].name]
        if other:
            self.put(h - 3, 1, f"✗ ほかに {len(other)} 件の問題: {other[0]}", red)
        elif self.file_errors:
            self.put(h - 3, 1, f"config.toml の問題（保存すると直ります）: {self.file_errors[0]}", red)
        if self.message:
            self.put(h - 2, 1, self.message, cyan)
        hints = "↑↓:項目  ←→:値  Tab:ページ  Enter:決定  q:終了"
        if self.dirty():
            hints += "   * = 未保存の変更"
        self.put(h - 1, 1, hints, dim)
        scr.refresh()

    def draw_replay(self, rows, sel, top, body_top, body_h):
        if not rows:
            rd = loader.resolve_path(self.base["paths"]["record_dir"])
            self.put(body_top, 2, f"録画がありません（{rd}）")
            return
        for i in range(top, min(len(rows), top + body_h)):
            s = rows[i]
            box = "[x]" if s.tag in self.chosen else "[ ]"
            line = f"{box} {fmt_tag(s.tag)}  {len(s.files):3d}ファイル  {fmt_duration(s.seconds)}"
            self.put(body_top + i - top, 2, line, curses.A_REVERSE if i == sel else 0)

    # ── 小さなダイアログ ───────────────────────────────────
    def menu(self, title, options):
        """選択肢を出して index を返す（Esc / q で None）"""
        idx = 0
        while True:
            h, w = self.scr.getmaxyx()
            width = min(w - 4, max(text_width(title), *(text_width(o) for o in options)) + 6)
            y0, x0 = max(0, (h - len(options) - 4) // 2), max(0, (w - width) // 2)
            win = curses.newwin(len(options) + 4, width, y0, x0)
            win.keypad(True)
            win.erase()
            win.box()
            try:
                win.addstr(1, 2, fit(title, width - 4), curses.A_BOLD)
                for i, o in enumerate(options):
                    win.addstr(2 + i, 2, fit(("▶ " if i == idx else "  ") + o, width - 4),
                               curses.A_REVERSE if i == idx else 0)
            except curses.error:
                pass
            win.refresh()
            k = read_key(win)
            if k == "UP":
                idx = (idx - 1) % len(options)
            elif k == "DOWN":
                idx = (idx + 1) % len(options)
            elif k == "ENTER":
                return idx
            elif k in ("ESC", "q"):
                return None

    def ask(self, prompt):
        """1行の文字入力（英数字と _）。Esc で None"""
        h, w = self.scr.getmaxyx()
        text = ""
        while True:
            self.put(h - 2, 0, " " * (w - 1))
            self.put(h - 2, 1, f"{prompt}{text}_", curses.A_BOLD)
            self.scr.refresh()
            k = read_key(self.scr)
            if k == "ENTER":
                return text
            if k == "ESC":
                return None
            if k == "BACKSPACE":
                text = text[:-1]
            elif len(k) == 1 and re.match(r"[A-Za-z0-9_]", k) and len(text) < 30:
                text += k

    def confirm(self, question):
        return self.menu(question, ["いいえ", "はい"]) == 1

    # ── 決定 ────────────────────────────────────────────
    def replay_files(self):
        files = []
        for s in sorted(self.sessions or [], key=lambda s: s.tag):
            if s.tag in self.chosen:
                files += s.files
        return files

    def save(self):
        loader.save(self.path, self.base, self.modes)
        self.saved_base, self.saved_modes = copy.deepcopy(self.base), copy.deepcopy(self.modes)
        self.file_errors = []
        self.message = f"保存しました: {os.path.relpath(self.path, loader.PROJECT_DIR)}"

    def overrides(self):
        """保存してある設定との違い（今回だけ変えた項目）"""
        saved = loader.compose(self.saved_base, self.saved_modes)
        now = loader.compose(self.base, self.modes)
        out = {}
        for f in FIELDS:
            if now[f.section][f.key] != saved[f.section][f.key]:
                out[f.name] = now[f.section][f.key]
        return out

    def delete_mode(self):
        """自分で作ったモードを消して保存する（既定の normal / field_trial / production は消せない）"""
        mine = [m for m in self.modes if m not in DEFAULT_MODES]
        if not mine:
            self.message = "消せるモードがありません（normal / field_trial / production は消せません）"
            return False
        i = self.menu("削除するモード（既定の3つは出ません）", mine)
        if i is None:
            return False
        name = mine[i]
        note = "（ほかの未保存の変更も一緒に保存されます）" if self.dirty() else ""
        if not self.confirm(f"モード {name} を削除しますか？{note}"):
            return False
        del self.modes[name]
        if self.base["mode"]["active"] == name:
            self.base["mode"]["active"] = "normal" if "normal" in self.modes else next(iter(self.modes))
        self.save()
        self.message = (f"モード {name} を削除して保存しました"
                        f"（今のモード: {self.base['mode']['active']}）")
        return False

    def enter(self):
        replay = self.replay_files() if self.allow_run else []
        what = "再生" if replay else "起動"
        options, actions = [], []
        if self.allow_run:
            options += [f"保存して{what}", f"今回だけ変えて{what}（config.toml には書かない）"]
            actions += ["save_run", "temp_run"]
        options += ["新しいモードとして保存…", "モードを削除…", "保存して終了", "保存せずに終了"]
        actions += ["new_mode", "del_mode", "save_exit", "exit"]
        title = "決定"
        if replay:
            title += f"  ― 再生: {len(self.chosen)}セッション / {len(replay)}ファイル"
        i = self.menu(title, options)
        if i is None:
            return False
        act = actions[i]
        if act == "exit":
            return True
        probs = self.problems()
        if probs:
            self.message = f"問題があるので保存・起動できません: {next(iter(probs.values()))}"
            return False
        if act == "new_mode":
            name = self.ask("新しいモードの名前（英数字と _ ）: ")
            if not name:
                self.message = "モードの追加をやめました"
                return False
            if name in self.modes and not self.confirm(f"モード {name} は既にあります。上書きしますか？"):
                return False
            new = {}
            for f in TOGGLES:
                new.setdefault(f.section, {})[f.key] = self.get(f)
            # 元のモードは保存してある状態に戻す（変えたトグルは新しいモードにだけ入れる）
            old = self.base["mode"]["active"]
            if old in self.saved_modes:
                self.modes[old] = copy.deepcopy(self.saved_modes[old])
            self.modes[name] = new
            self.base["mode"]["active"] = name
            self.save()
            self.message = f"モード {name} を作って保存しました（今のモードを {name} にしました）"
            return False
        if act == "del_mode":
            return self.delete_mode()
        if act in ("save_run", "save_exit"):
            self.save()
        if act == "save_exit":
            return True
        try:
            cfg = loader.build(self.base, self.modes)
        except loader.ConfigError as e:
            self.message = str(e.problems[0])
            return False
        cfg.overrides = self.overrides() if act == "temp_run" else {}
        self.result = SimpleNamespace(cfg=cfg, replay_files=replay or None)
        return True

    # ── キー入力 ─────────────────────────────────────────
    def loop(self, scr):
        self.scr = scr
        curses.curs_set(0)
        scr.keypad(True)
        curses.start_color()
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_RED, -1)
        curses.init_pair(2, curses.COLOR_CYAN, -1)
        while True:
            page = self.pages[self.page]
            if page == "replay" and self.sessions is None:
                self.sessions = list_sessions(loader.resolve_path(self.base["paths"]["record_dir"]))
            self.draw()
            k = read_key(scr)
            sel_rows = self.selectable(page)
            if k == "RESIZE":
                continue
            if k in ("UP", "DOWN") and sel_rows:
                pos = sel_rows.index(self.sel[page]) if self.sel[page] in sel_rows else 0
                pos = max(0, min(len(sel_rows) - 1, pos + (1 if k == "DOWN" else -1)))
                self.sel[page] = sel_rows[pos]
                if pos == 0:
                    self.top[page] = 0            # 先頭に戻ったら見出しも見せる
            elif k in ("LEFT", "RIGHT") and page != "replay":
                f = self.rows(page)[self.sel[page]][1]
                self.step(f, 1 if k == "RIGHT" else -1)
                self.message = ""
            elif k == " " and page == "replay" and self.sessions:
                tag = self.sessions[self.sel[page]].tag
                self.chosen ^= {tag}
            elif k == "\t":
                self.page = (self.page + 1) % len(self.pages)
            elif k == "BTAB":
                self.page = (self.page - 1) % len(self.pages)
            elif k == "ENTER":
                if self.enter():
                    return
            elif k in ("q", "ESC"):
                if not self.dirty() or self.confirm("保存していない変更があります。保存せずに終了しますか？"):
                    return
            # 最初の行が見出しなら、選択を最初の項目に合わせる
            sel_rows = self.selectable(self.pages[self.page])
            p = self.pages[self.page]
            if sel_rows and self.sel[p] not in sel_rows:
                self.sel[p] = sel_rows[0]


def run(path=loader.CONFIG_PATH, allow_run=False, arch=None):
    """ランチャーを開く。起動するなら SimpleNamespace(cfg, replay_files)、終了なら None を返す"""
    locale.setlocale(locale.LC_ALL, "")
    os.environ.setdefault("ESCDELAY", "25")     # Esc キーをすぐ効かせる
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit("ランチャー画面は端末（ターミナル・SSH）から起動してください")
    app = Launcher(path, allow_run, arch)
    curses.wrapper(app.loop)
    if app.result is None and app.message.startswith("保存しました"):
        print(f"✓ {app.message}")
    return app.result


if __name__ == "__main__":
    run(path=os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else loader.CONFIG_PATH)
