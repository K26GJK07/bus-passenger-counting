"""通信機構の設定（人が動かす）。質問に答えると comm.conf を保存する。

使い方（sender.py と同じフォルダで）：
  python3 setup.py

- 質問ごとに今の値を [ ] で表示する。Enter だけ押すと今の値のまま。
- 保存した comm.conf は、Pi が起動するとき sender.py（自動起動）がそのまま使う。
- 最後に、送信側（bus-comm-sender）を起動し直して新しい設定を使うかを聞く。
- comm.conf がまだなければ comm.conf.example から作る。コメントは消さず、値だけを書き換える。
- 標準のモジュールだけを使うので、venv に入らなくても動く。
"""
import os
import re
import sqlite3
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = os.path.join(HERE, "comm.conf")
EXAMPLE = os.path.join(HERE, "comm.conf.example")
SERVICE = "bus-comm-sender"

# comm.conf に値がないときに使う値（sender.py の既定値と同じにする）
DEFAULTS = {"method": "mqtt", "host": "broker.emqx.io", "run": "test",
            "source": "dummy", "retry": "yes", "data_dir": "",
            "network": "wifi", "interval": "5", "group": "event", "group_gap": "30",
            "autostart": "yes", "prefix": "bus/1"}


# ---- comm.conf を読む・書く（コメントを残すため、行ごとに扱う） ----
def read_lines():
    path = CONF if os.path.exists(CONF) else EXAMPLE
    if not os.path.exists(path):
        return ["[sender]\n"]
    with open(path, encoding="utf-8") as f:
        return f.readlines()


KEY_LINE = re.compile(r"^\s*([A-Za-z_]+)\s*=\s*(.*?)\s*$")


def get_values(lines):
    """[sender] セクションの 項目=値 を読む。"""
    values, in_sender = {}, False
    for line in lines:
        s = line.strip()
        if s.startswith("["):
            in_sender = (s == "[sender]")
        elif in_sender and not s.startswith(("#", ";")):
            m = KEY_LINE.match(line)
            if m:
                values[m.group(1)] = m.group(2)
    return values


def set_values(lines, new):
    """[sender] セクションの値だけを書き換える。ない項目はセクションの最後に足す。"""
    out, in_sender, done = [], False, set()
    for line in lines:
        s = line.strip()
        if s.startswith("["):
            if in_sender:   # [sender] が終わる前に、なかった項目を足す
                out += [f"{k} = {v}\n" for k, v in new.items() if k not in done]
                done.update(new)
            in_sender = (s == "[sender]")
        elif in_sender and not s.startswith(("#", ";")):
            m = KEY_LINE.match(line)
            if m and m.group(1) in new:
                out.append(f"{m.group(1)} = {new[m.group(1)]}\n")
                done.add(m.group(1))
                continue
        out.append(line)
    if not any(l.strip() == "[sender]" for l in lines):
        out.append("\n[sender]\n")
        in_sender = True
    if in_sender:
        if out and not out[-1].endswith("\n"):
            out[-1] += "\n"
        out += [f"{k} = {v}\n" for k, v in new.items() if k not in done]
    return out


def save(lines):
    """途中で電源が切れても comm.conf が壊れないように、別名で書いてから置き換える。"""
    tmp = CONF + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.writelines(lines)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CONF)


# ---- 質問 ----
def choose(question, options, current):
    """番号で選ぶ。options: [(値, 表示), ...]。Enter だけなら current のまま。"""
    labels = {v: label for v, label in options}
    print(f"\n{question}")
    for i, (v, label) in enumerate(options, 1):
        print(f"  {i}) {label}")
    while True:
        ans = input(f"番号を入力 [今：{labels.get(current, current)}] > ").strip()
        if ans == "":
            return current
        if ans.isdigit() and 1 <= int(ans) <= len(options):
            return options[int(ans) - 1][0]
        print("  番号で選んでください")


def ask_text(question, current, check=None, hint=""):
    """文字で答える。Enter だけなら current のまま。"""
    print(f"\n{question}" + (f"（{hint}）" if hint else ""))
    while True:
        ans = input(f"入力 [今：{current}] > ").strip()
        if ans == "":
            return current
        if check is None or check(ans):
            return ans
        print("  使えない文字があります")


def run_name_ok(s):
    # 実験の名前はファイル名（outbox_<方式>_<名前>.db）にも使うので、英数字と _ - だけにする
    return re.fullmatch(r"[A-Za-z0-9_-]+", s) is not None


def host_ok(s):
    return re.fullmatch(r"[A-Za-z0-9.-]+", s) is not None


def prefix_ok(s):
    """MQTTトピックの頭。ワイルドカード（+ #）と $ は使えない。
    前後に / を付けると空のレベルができてしまうので、それも禁止する。"""
    if s.startswith("/") or s.endswith("/"):
        return False
    return re.fullmatch(r"[A-Za-z0-9_./-]+", s) is not None


def used_meta(v):
    """この方式・実験名の outbox がすでにあれば、そこで使った設定（source・group）を返す。"""
    data_dir = os.path.expanduser(v.get("data_dir") or HERE)
    path = os.path.join(data_dir, f"outbox_{v['method']}_{v['run']}.db")
    if not os.path.exists(path):
        return {}
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        rows = dict(db.execute("SELECT key, value FROM meta").fetchall())
        db.close()
        return rows
    except sqlite3.Error:
        return {}


def service_installed():
    try:
        r = subprocess.run(["systemctl", "cat", SERVICE], capture_output=True)
        return r.returncode == 0
    except FileNotFoundError:   # systemd のない環境
        return False


def yes(question):
    return input(f"\n{question} (y/n) > ").strip().lower() in ("y", "yes")


def main():
    lines = read_lines()
    cur = dict(DEFAULTS)
    cur.update({k: v for k, v in get_values(lines).items() if v != ""})
    print("通信機構の設定" + ("（comm.conf を読みました）" if os.path.exists(CONF)
                              else "（comm.conf がないので comm.conf.example から作ります）"))
    print("Enter だけ押すと、今の値のままにします。")

    new = {}
    new["method"] = choose("通信方式は？", [("mqtt", "MQTT"), ("http", "HTTP")], cur["method"])
    new["source"] = choose("入力は？", [("dummy", "ダミー（決まった間隔で作る）"),
                                       ("events", "計数システムの出力")], cur["source"])
    if new["source"] == "events":
        new["group"] = choose("まとめ方は？", [("event", "1人ずつ送る"),
                                            ("gap", "停留所ごとにまとめて送る（人の間があいたら区切る）")],
                              cur["group"])
        if new["group"] == "gap":
            new["group_gap"] = ask_text("何秒あいたら、別の停留所とみなしますか？", cur["group_gap"],
                                        lambda x: x.isdigit() and int(x) > 0, "秒。目安は 30")
    new["retry"] = choose("再送は？", [("yes", "あり（本研究の通信機構）"),
                                      ("no", "なし（比較用）")],
                          "no" if cur["retry"].lower() in ("no", "false", "0", "off") else "yes")
    new["autostart"] = choose("電源を入れたとき、自動で動かしますか？",
                              [("yes", "自動で動かす"), ("no", "動かさない（手で動かすときだけ）")],
                              "no" if cur["autostart"].lower() in ("no", "false", "0", "off") else "yes")
    new["network"] = choose("通信は？", [("wifi", "Wi-Fi（Pi の普段の経路）"),
                                        ("lte", "LTE（モバイルデータ。送信だけ LTE を通す）")],
                            cur["network"])
    if new["network"] == "lte" and new["source"] == "dummy":
        # 1件 約0.64KB（12/9 の測定）＋ つないだままの通信 約0.9MB/日
        try:
            per_day = 86400 / float(cur["interval"]) * 0.64 / 1024 + 0.9
            print(f"  ※ ダミーを {cur['interval']} 秒ごとに送ると、LTE を 1日 約{per_day:.0f}MB 使う"
                  f"（目安は 1日 約16MB）")
        except (ValueError, ZeroDivisionError):
            pass
    new["run"] = ask_text("実験の名前は？", cur["run"], run_name_ok,
                          "英数字と _ - だけ。通し番号はこの名前ごとに1から始まる")
    new["host"] = ask_text("送り先は？", cur["host"], host_ok,
                           "MQTT はブローカー、HTTP は受信側のサーバー。IP ではなく名前で書く")
    if new["method"] == "mqtt":
        # prefix がずれると、MQTTはエラーを出さずに1件も届かなくなる。必ず聞く
        new["prefix"] = ask_text(
            "MQTTトピックの頭（prefix）は？", cur["prefix"], prefix_ok,
            "受信側 receiver.conf の prefix と同じにする。1文字でも違うと1件も届かない")

    # 同じ実験名で入力を変えると、sender.py が起動を止める（データが混ざらないように）ので、先に知らせる
    used = used_meta({**cur, **new})
    for key in ("source", "group"):
        if key in used and key in new and used[key] != new[key]:
            print(f"\n実験名 {new['run']} は、すでに {key} = {used[key]} で使っています。")
            print(f"{key} を変えるときは、実験の名前も変えてください。保存せずに終わります。")
            return 1

    print("\n---- この設定で保存します ----")
    for k in ("method", "source", "group", "group_gap", "retry", "autostart", "network",
              "run", "host", "prefix"):
        if k not in new:
            continue
        mark = "" if new[k] == cur.get(k) else "  ← 変更"
        print(f"  {k:7s} = {new[k]}{mark}")
    if not yes("保存しますか？"):
        print("保存せずに終わりました。")
        return 0
    save(set_values(lines, new))
    print(f"保存しました：{CONF}")
    if new["method"] == "mqtt":
        print(f"\n※ 受信側の receiver.conf も prefix = {new['prefix']} にすること。"
              "違うとエラーは出ず、ただ1件も届かなくなります。")
    auto = new["autostart"] == "yes"

    if not service_installed():
        if auto:
            print("\n自動起動（bus-comm-sender）はまだ登録されていません。登録するには（1回だけ）：")
            print(f"  cd {HERE} && bash install_service.sh")
        else:
            print("電源を入れても動きません。手で動かす： .venv/bin/python sender.py --config comm.conf")
        return 0
    if auto:
        print("次に電源を入れたとき、この設定で自動で動きます。")
        if yes("今すぐ新しい設定で動かし直しますか？"):
            r = subprocess.run(["sudo", "systemctl", "restart", SERVICE])
            print("動かし直しました。様子を見る： journalctl -u bus-comm-sender -f" if r.returncode == 0
                  else "動かし直せませんでした。手で： sudo systemctl restart bus-comm-sender")
        else:
            print("今動いている送信側は、前の設定のままです。次の起動から新しい設定になります。")
    else:
        print("次に電源を入れても、自動では動きません。")
        if yes("今動いている送信側も止めますか？"):
            r = subprocess.run(["sudo", "systemctl", "stop", SERVICE])
            print("止めました。" if r.returncode == 0
                  else "止められませんでした。手で： sudo systemctl stop bus-comm-sender")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        print("\n保存せずに終わりました。")
        sys.exit(1)
