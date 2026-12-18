# bus-passenger-counting

Raspberry Pi 5 + Hailo（AI HAT+）+ カメラで、バスの乗降人数をカウントする。
YOLO11（人物検出）+ BoT-SORT（追跡）+ Re-ID（同一人物の照合）を Hailo 上で動かす。

リポジトリ: `yasutake-lab/bus-passenger-counting`（研究室・非公開）

## 必要なもの

| 項目 | 内容 |
|---|---|
| 本体 | Raspberry Pi 5 |
| AI アクセラレータ | AI HAT+ 26 TOPS（Hailo-8）または AI HAT+ 13 TOPS（Hailo-8L）。どちらでも動く |
| カメラ | Raspberry Pi Camera Module 3 Wide（imx708_wide）で動作確認 |
| カメラケーブル | **Pi 5 用（22 ピン ⇔ 15 ピン）**。カメラ付属の 15 ピン同士のケーブルは Pi 5 に挿さらない |
| OS | **Raspberry Pi OS (64-bit) bookworm** |

> ⚠ OS は必ず **bookworm** を選ぶこと。`models/` の .hef は HailoRT **4.20.0** 向けで、
> trixie の apt には 4.20.0 が無い（4.23 のみ）。Imager では「Raspberry Pi OS (Legacy, 64-bit)」の名前で出ている。

## 新しい Pi でのセットアップ

初めてこのシステムを扱う人向けの手順。**上から順番に**進めれば、研究で使っている Pi と同じ環境ができる。
<!-- 復活用（トラブルシューティングを戻したらこちらに戻す）:
各ステップの「✅ 確認」に書いてある表示が出たら次へ進む。出なかったら、その場で止めて
[トラブルシューティング](#トラブルシューティング) を見るか、先輩・先生に相談する。
-->
各ステップの「✅ 確認」に書いてある表示が出たら次へ進む。出なかったら、その場で止めて先輩・先生に相談する。

### 全体の流れ

| # | やること | 目安 |
|---|---|---|
| 1 | OS を書き込み、AI HAT+ とカメラを取り付ける | 15 分 |
| 2 | 起動して OS とネットワークを確認 | 5 分 |
| 3 | git を入れる | 2 分 |
| 4 | SSH 鍵を作る | 2 分 |
| 5 | 鍵を自分の GitHub アカウントに登録 | 5 分 |
| 6 | リポジトリを clone | 2 分 |
| 7 | `setup.sh` を実行 | 数十分（ネット回線しだい） |
| 8 | 再起動 | 2 分 |
| 9 | 動作確認（`setup.sh --check`） | 1 分 |
| 10 | 起動してみる | 5 分 |

---

### ステップ 1. OS を書き込み、部品を取り付ける

1. PC で **Raspberry Pi Imager** を開き、以下を選んで microSD カードに書き込む
   - デバイス: Raspberry Pi 5
   - OS: **Raspberry Pi OS (Legacy, 64-bit)** ← 中身が bookworm。新しい方（trixie）は選ばない
2. 書き込み前の「設定を編集する」で以下を入れる
   - ホスト名: **他の Pi と重ならない名前**（例: `buscount2`。研究室の Pi は `buscount` と `master` を使用中）
   - ユーザー名・パスワード（ユーザー名は `yaslab` にそろえておくと楽）
   - Wi-Fi
   - SSH を有効にする
3. **Pi の電源を抜いた状態で** AI HAT+ とカメラを取り付ける
   - カメラケーブルは **Pi 5 用（22 ピン ⇔ 15 ピン）** を使う
   - Pi 5 側は、ケーブルの金属端子が基板の内側（HDMI 端子と反対側）を向くように挿す
4. microSD を挿して電源を入れる

### ステップ 2. OS とネットワークを確認する

Pi のターミナル（または SSH）で実行する。

```bash
cat /etc/os-release | grep VERSION_CODENAME
uname -m
ping -c 3 google.com
```

✅ 確認

```
VERSION_CODENAME=bookworm
aarch64
3 packets transmitted, 3 received ...
```

- `trixie` と出たら OS を間違えている → ステップ 1 からやり直す
<!-- 復活用（トラブルシューティングを戻したらこちらに戻す）:
- `ping` が `Temporary failure in name resolution` になる → [トラブルシューティング](#temporary-failure-in-name-resolutionインターネットにつながらない) を見る
-->
- `ping` が `Temporary failure in name resolution` になる → ネットワーク（DNS・ゲートウェイ）の設定を先輩・先生に確認してもらう

### ステップ 3. git を入れる

```bash
sudo apt update
sudo apt install -y git
git --version
```

✅ 確認: `git version 2.xx.x` と表示される

### ステップ 4. SSH 鍵を作る

GitHub からリポジトリを取ってくるための「鍵」を作る。

```bash
ssh-keygen -t ed25519
```

質問はすべて **何も入力せず Enter**（保存場所はそのまま、パスフレーズは空でよい）。
`Overwrite (y/n)?` と聞かれたら、その Pi で鍵をまだ使っていなければ `y`。

```bash
cat ~/.ssh/id_ed25519.pub
```

✅ 確認: `ssh-ed25519 AAAA...（長い文字列）... yaslab@master2` のような **1 行** が表示される。これを丸ごとコピーする。

> ⚠ コピーするのは `.pub` の付いた方（公開鍵）だけ。`.pub` の無い `id_ed25519` は秘密鍵なので、絶対に人に渡したり貼り付けたりしない。

### ステップ 5. 鍵を自分の GitHub アカウントに登録する

> 📌 事前準備: 自分の GitHub アカウントを作り、管理者（先輩・先生）に
> `yasutake-lab/bus-passenger-counting` のメンバーとして追加してもらう。
> 招待メールが届いたら **Accept invitation** を押して参加しておく（参加していないと clone できない）。

1. GitHub にログインし、右上の自分のアイコン → **Settings**
2. 左のメニューの **SSH and GPG keys** → **New SSH key**
3. 入力する
   - Title: Pi のホスト名（例: `master2`）。どの機器の鍵か分かるようにする
   - Key type: Authentication Key のまま
   - Key: ステップ 4 でコピーした 1 行
4. **Add SSH key** を押す

> ⚠ この鍵を登録すると、その Pi から **自分の GitHub アカウントで** 操作できるようになる。
> 研究室を離れるときや Pi を手放すときは、同じ画面からこの鍵を **Delete** しておく。

<!-- 復活用（Deploy key で登録する場合の手順。研究室で共有する Pi を管理者が登録するとき用）:
### ステップ 5. 鍵を GitHub に登録する（Deploy key）

鍵は、このリポジトリだけに使える **Deploy key** として登録する（Pi を失くしても、影響がこのリポジトリだけで済む）。

> 📌 Deploy key の登録には、リポジトリの **Admin 権限**が必要。権限が無い場合は、ステップ 4 でコピーした 1 行を
> 管理者（先輩・先生）に送って登録してもらう。

登録する人の手順:

1. GitHub で `yasutake-lab/bus-passenger-counting` を開く
2. **Settings → Deploy keys → Add deploy key**
3. 入力する
   - Title: Pi のホスト名（例: `master2`）。どの Pi の鍵か分かるようにする
   - Key: ステップ 4 でコピーした 1 行
   - **Allow write access**: その Pi から push する予定があるときだけチェック（見るだけならチェックしない）
4. **Add key** を押す
-->

### ステップ 6. リポジトリを clone する

```bash
ssh -T git@github.com
```

初回は `Are you sure you want to continue connecting (yes/no/[fingerprint])?` と聞かれるので `yes` と入力する。

✅ 確認: `Hi <自分の GitHub ユーザー名>! You've successfully authenticated, but GitHub does not provide shell access.`
（後半の「shell access は無い」は正常なメッセージ）

- `Permission denied (publickey)` と出たら、ステップ 5 の鍵の登録ができていない
- `ssh -T` は成功するのに clone で `Repository not found` と出たら、リポジトリへの招待をまだ Accept していない

```bash
git clone git@github.com:yasutake-lab/bus-passenger-counting.git ~/bus-passenger-counting
```

✅ 確認: `ls ~/bus-passenger-counting` で `counter_record.py` や `setup.sh` が見える

### ステップ 7. セットアップを実行する

```bash
cd ~/bus-passenger-counting
./setup.sh
```

途中で `sudo` のパスワードを聞かれたら入力する。時間がかかるので、終わるまで待つ。

✅ 確認: 最後に次の表示が出る

```
============================================================
 インストール完了。Hailo ドライバを読み込むため再起動してください:
   sudo reboot
...
```

- 途中でエラーで止まった（ダウンロードが切れた等）ときは、**もう一度 `./setup.sh` を実行**すればよい。何度実行しても壊れない
- `WARNING: Retrying ...` は自動でやり直しているだけなので、待っていればよい

`setup.sh` がやっていること（参考）:

- apt で Hailo（4.20.0 に固定・自動更新しないよう hold）、カメラ、OpenCV などをインストール
- Python 仮想環境 `~/flowcount` を作成し、`requirements.txt` をインストール
- `.bashrc` に、ログイン時に仮想環境を有効にしてこのフォルダへ移動する設定を追記
- 出力フォルダ `data/` を作成

### ステップ 8. 再起動する

```bash
sudo reboot
```

Hailo のドライバは再起動しないと読み込まれない。

### ステップ 9. 動作確認

再起動後、もう一度ログインして実行する。

```bash
~/bus-passenger-counting/setup.sh --check
```

✅ 確認: すべて ✓ で、最後に `すべて OK です。` と出る（AI HAT+ 13 TOPS の場合の例）

```
  ✓ Hailo デバイス (/dev/hailo0)
  ✓ hailort.service 起動中
  ✓ Hailo ファームウェア 4.20.0
  ✓ Hailo チップ HAILO8L
  ✓ カメラ検出 (imx708_wide)
  ✓ models/hailo8l/yolov11n.hef
  ✓ models/hailo8l/repvgg_a0_person_reid_512.hef
  ✓ Python ライブラリの import
```

AI HAT+ 26 TOPS の場合は `HAILO8` と `models/hailo8/...` になる。

- `✗ カメラが見つからない` → 電源を抜いてからカメラケーブルを挿し直す
<!-- 復活用（トラブルシューティングを戻したらこちらに戻す）:
- それ以外の ✗ → [トラブルシューティング](#トラブルシューティング)
-->
- それ以外の ✗ → 表示されたメッセージを先輩・先生に見せて相談する

### ステップ 10. 起動してみる

```bash
cd ~/bus-passenger-counting
python3 counter_record.py
```

ログインするとプロンプトの先頭に `(flowcount)` が付いていれば、仮想環境は自動で有効になっている。

✅ 確認

- 最初に `Hailo チップ: hailo8l / 検出: yolov11n / Re-ID: repvgg_a0_person_reid_512` のように、使うチップとモデルが表示される
- `Running on http://192.168.11.XX:8080` と出るので、同じネットワークの PC のブラウザでその URL を開くと、映像とカウントが見られる
- 終了は **Ctrl+C**（Ctrl+Z は使わない。Hailo を使ったまま止まり、次に起動できなくなる）
- 初回は設定ファイル `config.toml` が自動で作られる（この Pi 専用。git には入らない）

設定（モデル・ドアの位置・モードなど）を変えるときは、設定画面を開く:

```bash
python3 counter_record.py --configure
```

↑↓ で項目を選び、←→ で値を変え、Enter で「保存して起動」などを選ぶ（Tab でページ切替、q で終了）。

ここまでできたらセットアップ完了。

<!-- ===== 一時的に非表示（セットアップ以外の章）=====
     復活させるときは、この行と最後の「===== ここまで非表示 =====」の行を削除する

## 実行

```bash
python3 counter_record.py              # ライブ（config.toml の設定ですぐ起動）
python3 counter_record.py --configure  # 設定画面（保存・今回だけ変えて起動・録画を選んで再生）
```

### 実証実験など、ケーブルを抜いても動かし続けたいとき（`start.sh`）

```bash
cd ~/bus-passenger-counting
./start.sh          # tmux の中で設定画面を開く → モードを選んで「保存して起動」
./start.sh --now    # 設定画面を飛ばして、保存してある設定ですぐ起動
```

- tmux の中で動くので、**起動したらそのままケーブルを抜いてよい**（PC を閉じても続く。Pi の電源がある限り）
- つなぎ直して **もう一度 `./start.sh`** を打つと、動いている画面に戻る（2つ目は起動しない）
- 止めるときは、画面に戻って **Ctrl+C** → 最終統計を読んだら Enter（tmux も閉じる）
- 上に流れた表示を見る: **マウスホイール**（または `Ctrl+b` → `[` のあと ↑↓ / PageUp）、`q` で戻る
- 画面の文字をドラッグしてコピーするときは **Shift を押しながら**（VSCode では Alt の場合も）
- 初回だけ `sudo apt install tmux` が必要（インターネットにつながっている所で）

設定は `config.toml`（Pi ごと・git 管理外）にあり、設定画面で変えるのが基本。
項目の説明は `docs/config_spec.md`。モード（normal / field_trial / production）で web配信・録画などをまとめて切り替えられる。

スクリプトで何通りも試すとき用（普段は設定画面で十分）:

```bash
python3 counter_record.py --replay data/recordings/2026-12-18/143220/rec_*.mp4 --set tracking.reid_match_thresh=0.8
```

### ログと録画の保存先・保存期間

起動するたびに、起動した日時のフォルダに保存する（`docs/recording_rotation_spec.md`）。

```
data/logs/2026-12-18/143220/          ← 1回の起動 = 1フォルダ（再生は 143220_replay/）
    events.csv    乗降イベント（通信部分 comm はこれを読んで送る）
    session.json  その回の設定・モデル・開始/終了時刻・カウント・ヘルスの要約
    timing.csv    フレームごとの処理時間
    health.csv    ヘルス監視の記録
    count.txt     従来の形式（乗車・降車のみ）
data/recordings/2026-12-18/143220/    ← 録画 ON のとき
    rec_001.mp4, rec_001_frames.csv, rec_002.mp4, ...
```

| 設定（`config.toml`） | 既定 | 意味 |
|---|---|---|
| `logs.enable` | `true` | ログを書く。OFF にすると何も書かない（**comm が乗降客数を送れなくなる**ので、起動時に警告を出す） |
| `logs.keep_days` | `7` | 起動したときに、この日数より前の日付フォルダを消す。`0` = 消さない |
| `recording.enable` | `false` | 録画する（モード field_trial では ON） |
| `recording.keep_days` | `0` | ログと同じ。`0` = 消さない。再生のときは録画を消さない |

- 消すのは `YYYY-MM-DD` の名前のフォルダだけ。それ以外のファイルやフォルダには触らない。
- 2026-12-18 より前の平置きのログ・録画と写真は `data/archive/` に移した（自動では消さない）。
  古い録画の再生は `--replay data/archive/recordings/rec_<日時>_*.mp4`、
  古いセッションとの比較は `python3 tools/compare_sessions.py --log-dir data/archive/logs <タグ>`。
- 写真の機能は廃止した（録画で代わりになるため）。`config.toml` に `[photo]` が残っていても警告を出して無視する。設定画面で保存すると消える。

ブラウザで表示される URL を開くと映像とカウントが見られる。終了は Ctrl+C（Ctrl+Z は使わない）。

普段の確認は **状態ページ `http://<Pi の IP>:8080/status`**（映像なし・軽い）で行う。
カメラから映像が来ているか・録画が続いているか・カウント・温度・電源を表示し、異常があれば赤や黄色になる
（`docs/health_monitor_spec.md`）。映像ページは見ている間だけ描画するので、開いていなければ処理は重くならない。

録画の負荷など、セッション同士の処理の重さを比べる:

```bash
python3 tools/compare_sessions.py --last 2     # 新しい順に2つのセッションを比べる
```

起動時に `Hailo チップ: hailo8l / 検出: yolov11n / Re-ID: repvgg_a0_person_reid_512` のように、使うチップとモデルが表示される。

録画データ（`data/`）は git に入っていないので、別の Pi の録画で再生したいときはコピーする:

```bash
# セッションのフォルダごとコピーする（mp4 と _frames.csv の両方が要る）
mkdir -p ~/bus-passenger-counting/data/recordings/2026-12-18
scp -r yaslab@<元の Pi>:~/bus-passenger-counting/data/recordings/2026-12-18/143220 ~/bus-passenger-counting/data/recordings/2026-12-18/
```

## フォルダ構成

```
bus-passenger-counting/
├── counter_record.py   メイン
├── counting.py         乗降判定ロジック
├── health.py           ヘルス監視（電源・温度・CPU・カメラ・録画）
├── storage.py          ログ・録画の保存先（日付フォルダ）と古いフォルダの削除
├── config/             設定（config.toml の読み込み・設定画面）
├── config.toml         設定ファイル（Pi ごと・git 管理外。無ければ自動で作られる）
├── hailo_reid.py       Hailo 上の Re-ID
├── BoT-SORT/           追跡（改造版）
├── models/             Hailo 用モデル（.hef）。起動時にチップの種類を見て自動で選ぶ
│   ├── hailo8/         AI HAT+ 26 TOPS 用（yolov11n/s, Re-ID 2048 次元）
│   ├── hailo8l/        AI HAT+ 13 TOPS 用（yolov11n/s, Re-ID 512 次元）
│   └── imx500/         AI カメラ（IMX500）用 yolo11n（自前で変換したもの）
├── data/               実行時の出力（git 管理外）
│   ├── logs/           ログ（<日付>/<時刻>/ に events.csv など）
│   ├── recordings/     録画（<日付>/<時刻>/ に mp4 + フレーム時刻 csv）
│   └── archive/        2026-12-18 より前の平置きのログ・録画・写真（この Pi のみ）
├── docs/               仕様メモ
├── tools/              補助スクリプト（compare_sessions.py など）
├── old/                旧スクリプト
├── start.sh            tmux の中で起動（ケーブルを抜いても動き続ける）
├── setup.sh            セットアップ
└── requirements.txt    pip パッケージ
```

## モデル

Hailo Model Zoo の公式コンパイル済みモデル（HailoRT 4.20 向け）。
`.hef` はチップの種類ごとにコンパイルされており、Hailo-8 用は Hailo-8L では動かない。

| ファイル | 入手元 |
|---|---|
| `hailo8/yolov11n.hef`, `hailo8/yolov11s.hef` | `https://hailo-model-zoo.s3.eu-west-2.amazonaws.com/ModelZoo/Compiled/v2.14.0/hailo8/` |
| `hailo8/repvgg_a0_person_reid_2048.hef` | `https://hailo-model-zoo.s3.eu-west-2.amazonaws.com/HailoNets/MCPReID/reid/repvgg_a0_person_reid_2048/2022-04-18/` |
| `hailo8l/yolov11n.hef`, `hailo8l/yolov11s.hef`, `hailo8l/repvgg_a0_person_reid_512.hef` | `https://hailo-model-zoo.s3.eu-west-2.amazonaws.com/ModelZoo/Compiled/v2.14.0/hailo8l/` |

- Hailo-8L 用の Re-ID は、公式には 512 次元版しかない（2048 次元版は Hailo-8 用のみ）。
  特徴量が違うため、`tracking.reid_match_thresh` と `botsort.appearance_thresh` はチップごとに調整が必要
- 検出モデルは設定画面の「検出モデル」で選ぶ（チップは自動判定）

### 比較用の大きいモデル（yolov11m / yolov11l）

デバイス選定などで比較するときだけ使う。大きいので git には入れず、必要な Pi で取得する。

```bash
./setup.sh --models        # 接続中のチップ用（models/<チップ>/ に保存）
./setup.sh --models all    # hailo8 / hailo8l 両方
```

取得したら、設定画面の「検出モデル」で yolov11m / yolov11l を選ぶ。

### IMX500（AI カメラ）用モデル

`models/imx500/yolo11n_imx_model/` は Model Zoo のものではなく、yolo11n を IMX500 用に変換したもの。
再入手できないため git で管理している。試験用スクリプト: `old/prototype/test_imx500.py`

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

で何も出なければ、電源を切ってからケーブルの向き・挿し込みを確認する（Pi 5 は 22 ピンの専用ケーブル）。

### `HEF format is not compatible with device`

チップとモデルが合っていない（例: Hailo-8 用の .hef を Hailo-8L で読み込んだ）。
通常は自動で選ばれるので、`config.toml` の `[model] hailo_arch` で違うチップを指定していないか確認する（通常は `"auto"`）。

### `Temporary failure in name resolution`（インターネットにつながらない）

IP アドレスを固定したときに、DNS やゲートウェイが空のままになっていることが多い。
`cat /etc/resolv.conf` に `nameserver` の行が無ければ、`sudo nmtui` →「Edit a connection」で
「DNS servers」と「Gateway」を設定し、「Activate a connection」で接続を入れ直す。

===== ここまで非表示 ===== -->
