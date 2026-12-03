#!/usr/bin/env bash
# ============================================================
# bus-passenger-counting セットアップ（Raspberry Pi 5 + Hailo-8）
#
#   前提: Raspberry Pi OS (64bit, bookworm) を入れ、このリポジトリを clone 済み
#   使い方:
#     ./setup.sh          … インストール（初回。終わったら再起動）
#     ./setup.sh --check  … 再起動後の動作確認だけ行う
#     ./setup.sh --models … 比較用の大きいモデル（yolov11m / l）を取得（all で両チップ分）
# ============================================================
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$HOME/flowcount"
HAILO_VERSION="4.20.0"   # models/*.hef はこのバージョン向け。変えるとモデルが読めなくなることがある

ok()   { echo "  ✓ $*"; }
ng()   { echo "  ✗ $*"; FAILED=1; }
step() { echo; echo "=== $* ==="; }

# ------------------------------------------------------------
# 動作確認（--check）
# ------------------------------------------------------------
check() {
    FAILED=0
    step "動作確認"

    if [ -e /dev/hailo0 ]; then ok "Hailo デバイス (/dev/hailo0)"; else ng "Hailo デバイスが見つからない（再起動した？ AI Kit は挿さっている？）"; fi

    if systemctl is-active --quiet hailort.service; then ok "hailort.service 起動中"; else ng "hailort.service が動いていない"; fi

    ident=$(hailortcli fw-control identify 2>/dev/null | tr -d '\0' || true)
    fw=$(echo "$ident" | awk -F': ' '/Firmware Version/{print $2}' | awk '{print $1}')
    if [ "$fw" = "$HAILO_VERSION" ]; then ok "Hailo ファームウェア $fw"; else ng "Hailo ファームウェアが ${fw:-不明}（期待値 $HAILO_VERSION）"; fi

    # チップの種類（HAILO8 = 26 TOPS / HAILO8L = 13 TOPS）
    arch=$(echo "$ident" | awk -F': ' '/Device Architecture/{print $2}' | tr -d ' ')
    if [ -n "$arch" ]; then ok "Hailo チップ $arch"; else ng "Hailo チップの種類が取得できない"; fi

    cams=$(rpicam-hello --list-cameras 2>/dev/null || true)
    cam=$(echo "$cams" | awk '/^[0-9] :/{print $3; exit}')
    if [ -n "$cam" ]; then ok "カメラ検出 ($cam)"; else ng "カメラが見つからない（ケーブルの向き・挿し込みを確認）"; fi

    # models/<チップの種類>/ に、そのチップ向けの YOLO と Re-ID があるか
    if [ -n "$arch" ]; then
        mdir="models/${arch,,}"
        reid=$(ls "$PROJECT_DIR/$mdir" 2>/dev/null | grep -m1 'reid.*\.hef$' || true)
        for f in yolov11n.hef ${reid:-"(Re-ID の .hef)"}; do
            p="$PROJECT_DIR/$mdir/$f"
            hef_arch=$(hailortcli parse-hef "$p" 2>/dev/null | awk -F': ' '/compiled for/{print $2}' | tr -d ' ' || true)
            if [ ! -f "$p" ]; then ng "$mdir/$f が無い"
            elif [ "$hef_arch" != "$arch" ]; then ng "$mdir/$f は ${hef_arch:-不明} 向け（$arch 用が必要）"
            else ok "$mdir/$f"; fi
        done
    fi

    if [ -x "$VENV_DIR/bin/python3" ] && (cd /tmp && "$VENV_DIR/bin/python3" -c "
import numpy, scipy, cv2, flask, lap, cython_bbox, picamera2, hailo_platform
print('    numpy', numpy.__version__, '/ opencv', cv2.__version__, '/ hailort', hailo_platform.__version__)
"); then ok "Python ライブラリの import"; else ng "Python ライブラリの import に失敗"; fi

    echo
    if [ "$FAILED" = 0 ]; then
        echo "すべて OK です。起動: cd $PROJECT_DIR && python3 counter_record.py"
    else
        echo "✗ の項目を確認してください。"
        exit 1
    fi
}

# ------------------------------------------------------------
# 比較用モデルのダウンロード（--models）
#   yolov11m / yolov11l は大きいので git には入れず、必要な Pi でだけ取得する
#   ./setup.sh --models       … 接続中のチップ用だけ
#   ./setup.sh --models all   … hailo8 / hailo8l 両方
# ------------------------------------------------------------
MODEL_ZOO_URL="https://hailo-model-zoo.s3.eu-west-2.amazonaws.com/ModelZoo/Compiled/v2.14.0"   # HailoRT 4.20 向け
EXTRA_MODELS=(yolov11m yolov11l)

download_models() {
    local archs
    if [ "${1:-}" = "all" ]; then
        archs=(hailo8 hailo8l)
    else
        local a
        a=$(hailortcli fw-control identify 2>/dev/null | tr -d '\0' | awk -F': ' '/Device Architecture/{print tolower($2)}' | tr -d ' ' || true)
        [ -n "$a" ] || { echo "Hailo チップを判定できません。'./setup.sh --models all' で両方取得できます"; exit 1; }
        archs=("$a")
    fi

    step "比較用モデルのダウンロード（${archs[*]}）"
    for arch in "${archs[@]}"; do
        mkdir -p "$PROJECT_DIR/models/$arch"
        for m in "${EXTRA_MODELS[@]}"; do
            local dst="$PROJECT_DIR/models/$arch/$m.hef"
            if [ -f "$dst" ]; then ok "models/$arch/$m.hef（取得済み）"; continue; fi
            if curl -fL --progress-bar -o "$dst.part" "$MODEL_ZOO_URL/$arch/$m.hef"; then
                mv "$dst.part" "$dst"
                ok "models/$arch/$m.hef（$(du -h "$dst" | cut -f1)）"
            else
                rm -f "$dst.part"
                echo "  ✗ models/$arch/$m.hef のダウンロードに失敗"; exit 1
            fi
        done
    done
    echo
    echo "使い方: python3 counter_record.py --set YOLO_MODEL=yolov11m"
}

if [ "${1:-}" = "--check" ]; then check; exit 0; fi
if [ "${1:-}" = "--models" ]; then download_models "${2:-}"; exit 0; fi

# ------------------------------------------------------------
# 0. 環境チェック
# ------------------------------------------------------------
step "環境チェック"
. /etc/os-release
[ "$(uname -m)" = "aarch64" ] || { echo "64bit OS (aarch64) が必要です"; exit 1; }
if [ "${VERSION_CODENAME:-}" != "bookworm" ]; then
    echo "⚠ OS が ${VERSION_CODENAME:-不明} です（動作確認は bookworm のみ）。"
    echo "  Hailo $HAILO_VERSION のパッケージが無い可能性があります。"
    read -r -p "  続けますか？ [y/N] " ans; [ "$ans" = "y" ] || exit 1
fi
ok "$PRETTY_NAME / $(uname -m)"

# ------------------------------------------------------------
# 1. apt パッケージ
# ------------------------------------------------------------
step "apt パッケージのインストール（時間がかかります）"
sudo apt-get update
sudo apt-get full-upgrade -y

# Hailo はバージョンを固定し、apt upgrade で勝手に上がらないようにする
HAILO_PKGS=(hailo-all=${HAILO_VERSION}+1 hailort=${HAILO_VERSION}-1 hailofw=${HAILO_VERSION}-1
            hailo-dkms=${HAILO_VERSION}-1 python3-hailort=${HAILO_VERSION}-1)
sudo apt-get install -y --allow-downgrades "${HAILO_PKGS[@]}"
sudo apt-mark hold hailo-all hailort hailofw hailo-dkms python3-hailort hailo-tappas-core
ok "Hailo $HAILO_VERSION（hold 済み）"

sudo apt-get install -y \
    python3-venv python3-dev build-essential git \
    python3-picamera2 rpicam-apps \
    python3-opencv python3-numpy python3-scipy python3-matplotlib python3-flask \
    gstreamer1.0-tools gstreamer1.0-libcamera
ok "カメラ・OpenCV・Python ライブラリ"

# ------------------------------------------------------------
# 2. Python 仮想環境
# ------------------------------------------------------------
step "Python 仮想環境 ($VENV_DIR)"
if [ ! -x "$VENV_DIR/bin/python3" ]; then
    # apt の numpy / opencv / picamera2 / hailo_platform を使うため --system-site-packages
    python3 -m venv --system-site-packages "$VENV_DIR"
    ok "作成しました"
else
    ok "既にあります（そのまま使います）"
fi
"$VENV_DIR/bin/pip" install --upgrade pip
"$VENV_DIR/bin/pip" install Cython
"$VENV_DIR/bin/pip" install --no-build-isolation -r "$PROJECT_DIR/requirements.txt"
ok "pip パッケージ"

# ------------------------------------------------------------
# 3. ログイン時に venv を有効化してプロジェクトへ移動
# ------------------------------------------------------------
step ".bashrc"
MARK="# bus-passenger-counting"
if ! grep -qF "$MARK" "$HOME/.bashrc"; then
    {
        echo
        echo "$MARK"
        echo "source $VENV_DIR/bin/activate"
        echo "cd $PROJECT_DIR"
    } >> "$HOME/.bashrc"
    ok "追記しました"
else
    ok "追記済み"
fi

# ------------------------------------------------------------
# 4. 出力フォルダ
# ------------------------------------------------------------
mkdir -p "$PROJECT_DIR/data/logs" "$PROJECT_DIR/data/recordings" "$PROJECT_DIR/data/entry_photos"

echo
echo "============================================================"
echo " インストール完了。Hailo ドライバを読み込むため再起動してください:"
echo "   sudo reboot"
echo " 再起動後に動作確認:"
echo "   $PROJECT_DIR/setup.sh --check"
echo "============================================================"
