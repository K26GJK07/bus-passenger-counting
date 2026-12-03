# bus-passenger-counting

Raspberry Pi 5 + Hailo-8 + カメラで、バスの乗降人数をカウントする。
YOLO11（人物検出）+ BoT-SORT（追跡）+ Re-ID（同一人物の照合）を Hailo-8 上で動かす。

## 必要なもの

| 項目 | 内容 |
|---|---|
| 本体 | Raspberry Pi 5 |
| AI アクセラレータ | Hailo-8（AI Kit / AI HAT+） |
| カメラ | Raspberry Pi Camera Module 3 Wide（imx708_wide）で動作確認 |
| OS | **Raspberry Pi OS (64-bit) bookworm** |

> ⚠ OS は必ず **bookworm** を選ぶこと。`models/*.hef` は HailoRT **4.20.0** 向けにコンパイルされており、
> 新しい OS（trixie など）では 4.20.0 が入らない可能性がある。

## 新しい Pi でのセットアップ

### 1. OS を書き込む

Raspberry Pi Imager で **Raspberry Pi OS (64-bit) bookworm** を SD カードに書き込む。
Imager の設定で以下を入れておくと楽：

- ユーザー名・パスワード
- Wi-Fi
- SSH を有効化

Hailo とカメラを取り付けてから起動する。

### 2. GitHub に SSH 鍵を登録して clone

```bash
sudo apt update && sudo apt install -y git   # OS によっては git が入っていない
ssh-keygen -t ed25519
cat ~/.ssh/id_ed25519.pub   # これを GitHub の Settings → SSH and GPG keys に登録
git clone git@github.com:K26GJK07/bus-passenger-counting.git ~/bus-passenger-counting
```

### 3. セットアップを実行して再起動

```bash
cd ~/bus-passenger-counting
./setup.sh      # apt / pip のインストール（時間がかかる）
sudo reboot
```

`setup.sh` がやること：

- apt で Hailo（4.20.0 に固定・hold）、カメラ、OpenCV などをインストール
- Python 仮想環境 `~/flowcount` を作成し、`requirements.txt` をインストール
- `.bashrc` に venv の有効化とプロジェクトへの移動を追記
- 出力フォルダ `data/` を作成

### 4. 動作確認

```bash
~/bus-passenger-counting/setup.sh --check
```

すべて ✓ になれば OK。

## 実行

```bash
python3 counter_record.py                                  # ライブ（カメラ）
python3 counter_record.py --replay data/recordings/rec_*.mp4  # 録画を再生して判定
python3 counter_record.py --replay ... --set REID_MATCH_THRESH=0.8  # 設定を変えて再生
```

ブラウザで表示される URL を開くと映像とカウントが見られる。終了は Ctrl+C。

## フォルダ構成

```
bus-passenger-counting/
├── counter_record.py   メイン
├── counting.py         乗降判定ロジック
├── hailo_reid.py       Hailo 上の Re-ID
├── BoT-SORT/           追跡（改造版）
├── models/             Hailo 用モデル（.hef）
├── data/               実行時の出力（git 管理外）
│   ├── logs/           イベント・セッション・処理時間のログ
│   ├── recordings/     録画（mp4 + フレーム時刻 csv）
│   └── entry_photos/   乗車時の写真
├── docs/               仕様メモ
├── old/                旧スクリプト
├── setup.sh            セットアップ
└── requirements.txt    pip パッケージ
```

## トラブルシューティング

### `HAILO_OUT_OF_PHYSICAL_DEVICES(74)` で起動できない

前回の実行が Hailo を使ったまま終わっている（Ctrl+Z で止めた、強制終了した等）。

```bash
sudo systemctl restart hailort.service
```

### カメラが見つからない

```bash
rpicam-hello --list-cameras
```

で何も出なければ、ケーブルの向き・挿し込みを確認する。
