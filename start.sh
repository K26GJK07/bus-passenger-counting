#!/bin/bash
# ============================================================
# start.sh … カウンターを tmux の中で起動する（動いていれば、その画面に戻る）
#
#   ./start.sh        設定画面を開いてから起動（モードを選んで「保存して起動」）
#   ./start.sh --now  設定画面を飛ばして、保存してある設定ですぐ起動
#
# tmux の中で動くので、ケーブルを抜いても・PC を閉じても計測は続く（Pi の電源がある限り）。
# つなぎ直して ./start.sh を打てば、動いている画面に戻る。止めるときは画面に戻って Ctrl+C。
# 上に流れた表示を見る: マウスホイール（または Ctrl+b → [ のあと ↑↓ / PageUp）、q で戻る
# ============================================================
SESSION="count"
cd "$(dirname "$(readlink -f "$0")")" || exit 1

if ! command -v tmux >/dev/null 2>&1; then
    echo "✗ tmux が入っていません。インターネットにつながっている所で入れてください:"
    echo "    sudo apt install tmux"
    exit 1
fi

# ── すでに動いていれば、その画面に戻る ────────────────────
if tmux has-session -t "$SESSION" 2>/dev/null; then
    echo "▶ 動いているカウンターの画面に戻ります（止めるときは Ctrl+C）"
    sleep 1
    if [ -n "$TMUX" ]; then
        exec tmux switch-client -t "$SESSION"
    fi
    exec tmux attach -t "$SESSION"
fi

# ── tmux の外で動いているカウンターがあれば止める（2つ動くと Hailo を取り合う） ──
# main.py はよくある名前なので、このフォルダで動いているものだけを数える
# （カウンターは起動後に作業フォルダを BoT-SORT/ に移すので、その下も含める）
counter_pids() {
    local pid cwd
    for pid in $(pgrep -f "python3?[^ ]* [^ ]*main\.py"); do
        case "$(readlink "/proc/$pid/exe" 2>/dev/null)" in
            *python*) ;;
            *) continue ;;            # python 本体以外（それを起動したシェルなど）は数えない
        esac
        cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null)"
        case "$cwd" in
            "$PWD"|"$PWD"/*) echo "$pid" ;;
        esac
    done
}
PIDS="$(counter_pids)"
if [ -n "$PIDS" ]; then
    echo "✗ tmux の外でカウンターが動いています。2つ同時には動かせません。"
    echo "  動かしているターミナルで Ctrl+C で止めてから、もう一度 ./start.sh を打ってください。"
    ps -o pid,args -p $PIDS
    exit 1
fi

# ── 新しく起動する ───────────────────────────────────────
# setup.sh が作る仮想環境（~/flowcount）の python3 を使う。無ければ今のシェルの python3
VENV_DIR="$HOME/flowcount"
if [ -x "$VENV_DIR/bin/python3" ]; then
    PY="$VENV_DIR/bin/python3"
else
    PY="$(command -v python3)"
fi
if [ "$1" = "--now" ]; then
    ARGS=""
    echo "▶ 保存してある設定ですぐ起動します"
else
    ARGS="--configure"
fi

# プログラムが終わったら、最終統計を読めるように Enter まで画面を残す。
# 設定画面で終わった（起動しなかった）ときは、終了コード 10 → すぐ閉じる。
RUN="'$PY' main.py $ARGS; code=\$?;
if [ \$code -ne 10 ]; then
  echo; echo '============================================================';
  if [ \$code -eq 0 ]; then echo '■ カウンターは終了しました。';
  else echo \"✖ エラーで終了しました（終了コード \$code）。上のメッセージを確認してください。\"; fi;
  read -r -p 'Enter で閉じます（tmux も閉じます）' _;
fi"

# 流れた表示をさかのぼれるように、履歴を多めにとる（tmux の既定は 2000 行）。
# マウスモード ON: ホイールでさかのぼれる（下まで戻すか q で元の画面）。この画面だけの設定。
#   ※ 文字をドラッグしてコピーするときは Shift（VSCode では Alt の場合も）を押しながら
tmux start-server \; set-option -g history-limit 50000 \; new-session -d -s "$SESSION" -c "$PWD" "$RUN"
tmux set-option -t "$SESSION" mouse on
if [ -n "$TMUX" ]; then
    exec tmux switch-client -t "$SESSION"
fi
exec tmux attach -t "$SESSION"
