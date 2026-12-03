#!/usr/bin/env bash
# ============================================================
# bus-passenger-counting セットアップ（Raspberry Pi 5 + Hailo-8）
#
#   前提: Raspberry Pi OS (64bit, bookworm) を入れ、このリポジトリを clone 済み
#   使い方:
#     ./setup.sh          … インストール（初回。終わったら再起動）
#     ./setup.sh --check  … 再起動後の動作確認だけ行う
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

    # チップの種類（HAILO8 = 26 TOPS / HAILO8L = 13 TOPS）と、モデルのコンパイル先が合っているか
    arch=$(echo "$ident" | awk -F': ' '/Device Architecture/{print $2}' | tr -d ' ')
    hef_arch=$(hailortcli parse-hef "$PROJECT_DIR/models/yolov11n.hef" 2>/dev/null | awk -F': ' '/compiled for/{print $2}' | tr -d ' ')
    if [ -z "$arch" ]; then
        ng "Hailo チップの種類が取得できない"
    elif [ "$arch" = "$hef_arch" ] || [ "$hef_arch" = "HAILO8L" ]; then
        ok "Hailo チップ $arch（モデルは $hef_arch 向け）"
    else
        ng "Hailo チップは $arch ですが、models/ のモデルは $hef_arch 向けです（$arch 用のモデルが必要）"
    fi

    cams=$(rpicam-hello --list-cameras 2>/dev/null || true)
    cam=$(echo "$cams" | awk '/^[0-9] :/{print $3; exit}')
    if [ -n "$cam" ]; then ok "カメラ検出 ($cam)"; else ng "カメラが見つからない（ケーブルの向き・挿し込みを確認）"; fi

    for f in yolov11n.hef repvgg_a0_person_reid_2048.hef; do
        if [ -f "$PROJECT_DIR/models/$f" ]; then ok "models/$f"; else ng "models/$f が無い"; fi
    done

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

if [ "${1:-}" = "--check" ]; then check; exit 0; fi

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
