# 乗降カウント 設定システム 仕様メモ（TOML config + ランチャー画面）

> **この文書の読者**: この仕様を実装する人（Pi実機側の Claude ＋ 清水）。
> コードベース（`counter_record.py` / `counting.py`）を見られる前提で書いている。
> **決定権は清水**。決定事項は §10 にまとめた。
>
> **改訂履歴**
> - 2026-12-03 初版（清水確認ずみ）
> - 2026-12-11 改訂: ランチャー画面（`--set` の代わりに画面で設定・今回だけ変更・再生選択）、
>   モデル指定を「チップ自動判定＋モデル名」に変更（Hailo-8 / Hailo-8L の2台運用）、
>   `config.toml` を Pi ごと・git 管理外に、今回は実装済み機能のキーだけ入れる、不足キーは補完して警告、パスを `data/` 配下の相対パスに。
>   同日追記: BoT-SORT のしきい値を `[botsort]` として追加（`get_args()` のコマンドライン読みを廃止）、`hailo_arch` を非表示に、
>   検証 `conf_threshold < track_high_thresh` を追加。

本家の流儀を踏襲する参照元（別リポジトリ、Pi には無いかもしれないので要点は本書に写した）:
`SELENE-Python-2026/Config/ConfigLoader.py` と `SELENE-Python-2026/Config/LaunchConfigEditor.py`。

---

## 1. 目的とスコープ

### やること
- モデル・解像度・ドア左右・ドア範囲・追跡しきい値・録画ON/OFF などを **コードを直接触らずに設定** できるようにする。
- 設定は **TOMLファイル**（`config.toml`）に外部化。起動時に読み、無ければテンプレから生成する。
- **ランチャー画面**（curses、矢印キーで選ぶ）で設定する。**値の調整はコマンド引数ではなく画面で行う**のが基本。
  - 画面から「保存して起動」「**今回だけ変えて起動**」「録画を選んで**再生**」までできる。
- SELENE 流の **strict検証 ＋ `--configure` ＋ `print_loaded`** を踏襲する（不足キーの扱いだけ緩める。§5）。
- **起動モード（normal / field_trial / production …）** を選べる3層設定（既定 ＋ モード上書き ＋ 今回だけの変更）。§4。

### やらないこと（この仕様の範囲外）
- 検出・追跡・乗降判定のロジックは**一切変えない**（`counting.py` の挙動は現状維持）。
- **まだ実装されていない機能のキーは今回入れない**。その機能を実装するときに、スキーマ（§6）へキーを足す。
  対象と追加先は §6.2 の表。例: 描画の分離・検出ログ（⑥）、見た目（⑦）、日付フォルダと保持（④）、自動起動（①）。
  - 理由: 画面に出ても選んで何も起きない項目は混乱のもと。不足キーは補完されるので（§5）、後からキーを足しても既存の `config.toml` は壊れない。

---

## 2. 前提（実機環境・確認済み）
- Raspberry Pi OS Bookworm、**Python 3.11.2**。→ TOML読みは標準ライブラリ **`tomllib`**（追加依存なし）。
- **システムPython直・venvなし**（numpy/scipy/Flask/picamera2/hailort は apt 由来）。ランチャー・ローダも `python3` 直で動かす。
- 書き込み（ランチャー保存）は **ライブラリ非依存**: 「値の部分だけ書き換え、コメント・並びは残す」方式（SELENE の `write_values` と同じ考え方）。
- **Pi は2台**。どちらも同じリポジトリ（lab）を使う。
  | Pi | チップ | モデル | Re-ID |
  |---|---|---|---|
  | 1台目 | AI HAT+ 26 TOPS（Hailo-8） | `models/hailo8/`（yolov11 n/s/m/l） | 2048次元 |
  | 2台目 | AI HAT+ 13 TOPS（Hailo-8L） | `models/hailo8l/`（yolov11 n/s） | 512次元 |
  - Re-ID の次元が違うので `reid_match_thresh` の適値は Pi ごとに違う。処理速度も違うので `tracker_fps` も違う。
    → **`config.toml` は Pi ごとに持つ**（§3）。

---

## 3. ファイル構成

```
bus-passenger-counting/
  config.toml                 # 設定ファイル（Pi ごと・git 管理外）。無ければテンプレから生成
  config/
    __init__.py
    schema.py                 # 全キーの定義（型・既定値・区分・選択肢）＝唯一の真実。テンプレ生成もここ
    loader.py                 # 読み込み・検証・モード合成・--set 適用・print_loaded
    launcher.py               # ランチャー画面（curses）。Hailo・カメラに依存しない
  counter_record.py           # 既存。先頭の定数群を cfg 参照に差し替える（§9）
  counting.py                 # 既存。CounterConfig.validate() を検証に流用（§8）
```

- **`config.toml` は `.gitignore` に入れる**。テンプレ（全キー・既定値・コメント）は `config/schema.py` が持ち、ファイルが無ければそこから書き出す。
- **ランチャーは独立したファイル**（`counter_record.py` には書かない）。
  - `counter_record.py` は読み込んだだけで `hailo_platform`・`picamera2`・Flask を import し、作業フォルダを `BoT-SORT/` に移すため。
  - 独立させれば **Hailo もカメラも無い PC（Mac 等）でも設定画面を開ける**。

### 起動のしかた（エントリポイント）

| コマンド | 動作 |
|---|---|
| `python3 counter_record.py` | `config.toml` の設定で**すぐ起動**（画面は出さない）。自動起動・本番もこれ |
| `python3 counter_record.py --configure` | **ランチャー画面**を開く。そこから保存・起動・再生まで（§7） |
| `python3 config/launcher.py [config.toml のパス]` | ランチャー単体。設定の編集と保存だけ（起動・再生はしない）。PC でも動く |
| `--replay MP4...` / `--set SECTION.KEY=VALUE` | **スクリプト用**（しきい値を何通りも自動で試す等）。README の目立つ所には書かない（§4.3） |

- `--configure` の処理は `counter_record.py` の**先頭**（重い import や定数の前）で行う。
  ランチャーが「起動」を返したら、その設定（＋今回だけの変更・再生ファイル）で続きを実行し、「終了」なら `sys.exit`。

---

## 4. 設定の3層とモード

設定は**3層**で解決する（優先順 低→高）:

1. **既定（defaults）**: §6 の全セクションの値。全モード共通のベース。
2. **モード（`[modes.<name>]`）**: 既定への**部分上書き**。`[mode].active` で選ぶ。**追加・保存できる**。
3. **今回だけの変更**: その起動だけ上書き。`config.toml` には書かない＝次の起動では元に戻る。
   入れ方は2つ: ランチャーの「今回だけ変えて起動」（基本）／ `--set`（スクリプト用）。

> SELENE の `StartMode` と同じ「起動時にモードを選ぶ」発想。文字列名で拡張しやすくした。

### 4.1 モードが持つ「運用トグル」
モードが上書きするのは**運用トグルだけ**。**検出パラメータ（model / zone / camera / tracking）はモードで変えず、既定(共通)に置く**
（開発でも実証でも同じ検出＝結果を比較可能にするため）。モードに運用トグル以外のキーを書いたら検証エラー（§8）。

| トグル | キー | 意味 | 今回 |
|---|---|---|---|
| web配信 | `live.web_stream` | Flask の web 表示（映像ページ・状態ページ）。false なら Flask を起動しない。描画は映像を見ている人がいるときだけ（`health_monitor_spec.md` §6） | ✅ |
| ブラウザ | `launch.open_browser` | 起動時に**状態ページ**（`/status`）を自動で開く。VSCode のターミナルなら手元の PC のブラウザで開く。普通の ssh では開けないので URL を表示する | ✅ |
| 録画 | `recording.enable` | 素の録画 | ✅ |
| 描画 | `live.draw_overlay` | フレームに重ね描き | ⑥で追加 |
| 検出ログ | `live.save_detect_log` | `detect.jsonl`（⑥デバッグ再生・PC での数え直し用） | ⑥で追加 |
| ヘルス | `health.enable` | ③ヘルス監視（電源・温度・CPU・カメラ・録画）の記録と状態ページの表示 | ✅（2026-12-11） |
| 自動起動 | `launch.auto_start` | ① | ①で追加 |

### 4.2 既定の3モード

| トグル | `normal`（開発・研究） | `field_trial`（実証実験） | `production`（本番・暫定） |
|---|---|---|---|
| `live.web_stream` | true | **true**（2026-12-11 変更。状態ページで確認するため） | false |
| `launch.open_browser` | true | **true**（2026-12-11 変更。開くのは状態ページ） | false |
| `recording.enable` | false | true | false |
| （⑥以降）`live.draw_overlay` | true | false | false |
| （⑥以降）`live.save_detect_log` | false | true | false |
| `health.enable` | true | true | true |
| （①以降）`launch.auto_start` | false | false | true |

- `production` は**暫定**（本番要件が固まるまで変わる前提）。
- よく使う組合せは**新モードとして保存**できる（ランチャーから。§7）。

TOML表現（例・差分だけ書く）:
```toml
[mode]
active = "normal"              # 起動時のモード

[live]                         # 運用トグルの既定
web_stream = true

[modes.normal]                 # normal は既定どおり（差分なし）

[modes.field_trial]
[modes.field_trial.live]
web_stream = true
[modes.field_trial.recording]
enable = true
[modes.field_trial.launch]
open_browser = false

[modes.production]             # 暫定
[modes.production.live]
web_stream = false
[modes.production.launch]
open_browser = false
```
（既定の `recording.enable` は false。モード側はセクション名つきの入れ子で書く）

### 4.3 `--set`（スクリプト用）
- 書式: `--set SECTION.KEY=VALUE`（例: `--set tracking.reid_match_thresh=0.8`）。スキーマに無い名前はエラー。値は型に合わせて変換し、範囲も検証。
- 現行の `--set REID_MATCH_THRESH=0.8`（大文字の定数名）は**廃止**。
- **普段は使わない**（設定はすべてランチャーでできる）。画面操作を自動化できない場面の抜け道。
- 用途の例（録画を何通りものしきい値で再生）:
  ```bash
  for t in 0.60 0.65 0.70 0.75 0.80; do
    python3 counter_record.py --replay data/recordings/rec_20261031_122759_*.mp4 --set tracking.reid_match_thresh=$t
  done
  ```

### 4.4 読み込みの順序
`config.toml 読み込み（検証）` → `modes[active] を deep-merge` → `今回だけの変更（ランチャー or --set）` → 派生値の計算（§9） → `CounterConfig.validate()` → 各初期化。
- **再生モードでは** 録画を強制的に OFF にする（現状どおり。再生で録画を上書き・増殖させないため）。

---

## 5. `config/loader.py` の設計

### 読み込み
- `tomllib.load()` で `config.toml` を読む（バイナリモードで開く）。
- 無ければ **テンプレ（`schema.py` から作るコメント付き TOML）** を書き出し、「生成しました」と表示してから読む。

### 検証
- **スキーマ**＝「section→{key: Field(型, 既定値, 区分, 選択肢/範囲)}」を `schema.py` の1か所に定義（テンプレ生成・検証・ランチャーが同じものを参照）。
- 通常起動の扱い:
  | 状況 | 扱い |
  |---|---|
  | **未知キー**（スキーマに無い。タイポ等） | 列挙して**停止** |
  | **型不一致**（例: float のはずが文字列） | 列挙して**停止**（int は float として受け付ける） |
  | **範囲外・選択肢外** | 列挙して**停止** |
  | **不足キー**（スキーマに在るのに config に無い） | **既定値で補って警告**（停止しない）。次にランチャーで保存すると書き足される |
  | モードに運用トグル以外のキー | **停止** |
  - 停止時の案内: `python3 counter_record.py --configure` で開いて直す。
  - 不足キーを停止にしない理由: 新機能でキーを足すたびに既存の `config.toml` で起動できなくなるのを避ける（§1）。
- `--configure` は不正な値があっても開ける（不正な値・未知キーは既定値に置き換え／捨てて、画面下に「保存すると直ります」と表示。保存で直る）。

### 値へのアクセス
- 合成後の dict をセクションごとの名前空間（`SimpleNamespace`）に詰める（例: `cfg.zone.door_side` / `cfg.tracking.reid_match_thresh` / `cfg.recording.enable`）。
  項目の定義は `schema.py` の1か所なので、セクションごとの dataclass は作らない。
- `resolution` は `"1280x720"` → `(1280, 720)` に分解して保持。
- パス（`[paths]`）は**プロジェクトフォルダ基準の相対パス**を絶対パスに直して保持（絶対パスを書けばそのまま）。

### `print_loaded()`
- 起動時に全設定を1画面で出す（チップ/モデル/解像度/ゾーン/追跡しきい値/録画/写真/モード名/今回だけ変えた項目）。監査と取り違え防止。

---

## 6. `config.toml` スキーマ

- **型**は TOML の型（int / float / bool / string）。
- **区分**: `基本`=ランチャー基本ページ / `詳細`=詳細ページ / `(非表示)`=config には在るがランチャーには出さない（手編集）。
- **操作**: `choices[...]`=←→で巡回 / `Number(step, low, high)`=←→で刻み変更（端で止まる・刻みにスナップ）。自由入力は無い。

### 6.1 今回入れるキー

#### `[mode]`
| キー | 型 | 既定値 | 区分 | 操作 | 備考 |
|---|---|---|---|---|---|
| `active` | string | `"normal"` | 基本 | choices=`[modes.*]` の名前 | 起動時のモード |

#### `[model]`
| キー | 型 | 既定値 | 区分 | 操作 | 備考 |
|---|---|---|---|---|---|
| `hailo_arch` | string | `"auto"` | (非表示) | — | auto=起動時に判定（現 `detect_hailo_arch()`）。自動判定が失敗したときだけ手編集で `"hailo8"` / `"hailo8l"` に固定。ランチャーには判定結果を表示（2行目） |
| `yolo_model` | string | `"yolov11n"` | 基本 | choices=`models/<チップ>/` の `*.hef`（reid を除く）を列挙 | 表示は `yolov11n` 等。Hailo-8L は n/s のみ |
| `conf_threshold` | float | `0.25` | 詳細 | Number(0.05, 0.05, 0.95) | 低スコアも BoT-SORT の2段目照合に使うため 0.25 |
| `resolution` | string | `"1280x720"` | 基本 | choices=`["640x480","1280x720","1920x1080"]` | |

- Re-ID モデルは**キーにしない**。チップごとに1つなので、現状どおり `models/<チップ>/` の `*reid*.hef` を自動で使う。
- 列挙した choices に現在値が無い（例: Hailo-8 用 config を 8L で開いた、`yolov11m.hef` 未取得）ときは、現在値を先頭に足して赤で表示（勝手に消さない）。起動時はファイルが無ければ停止（§8）。
- PC でランチャー単体を開いたとき（Hailo なし）: `auto` は「判定不可」と表示し、モデルの choices は `models/hailo8/` と `models/hailo8l/` の和集合。

#### `[zone]`
| キー | 型 | 既定値 | 区分 | 操作 | 備考 |
|---|---|---|---|---|---|
| `door_side` | string | `"left"` | 基本 | choices=`["left","right"]`（表示「左/右」） | 出入口の左右 |
| `door_ratio` | float | `0.40` | 基本 | Number(0.05, 0.05, 0.95) | door ゾーンの幅割合 |
| `exit_area_ratio` | float | `0.08` | 詳細 | Number(0.01, 0.01, 0.95) | 出口判定エリア幅。**0 < x < door_ratio**（§8） |

#### `[camera]`
| キー | 型 | 既定値 | 区分 | 操作 | 備考 |
|---|---|---|---|---|---|
| `flip_horizontal` | bool | `false` | 詳細 | choices=`[false,true]` | 取付向き |
| `flip_vertical` | bool | `true` | 詳細 | choices=`[false,true]` | 取付向き |

#### `[tracking]`（すべて詳細）
| キー | 型 | 既定値 | 操作 | 備考 |
|---|---|---|---|---|
| `tracker_fps` | int | `20` | Number(1, 1, 60) | BoT-SORT に渡すFPS（実測に合わせる。Pi ごとに違う） |
| `track_buffer_sec` | float | `1.5` | Number(0.5, 0.5, 10) | 見失い保持時間。`bot_args.track_buffer=round(track_buffer_sec*30)` |
| `entry_confirm_sec` | float | `0.4` | Number(0.1, 0.1, 3) | 乗車確定 |
| `exit_confirm_area_sec` | float | `0.4` | Number(0.1, 0.1, 5) | 降車確定（エリア内） |
| `exit_confirm_mid_sec` | float | `0.0` | Number(0.1, 0.0, 10) | **0.0 = track_buffer_sec に合わせる**（現状挙動。ランチャーには「自動(=1.5)」と表示） |
| `stable_frames` | int | `3` | Number(1, 1, 10) | 乗車判定の最小フレーム |
| `match_delay_sec` | float | `0.3` | Number(0.1, 0.0, 2) | 照合待ち。**≤ entry_confirm_sec**（§8） |
| `reid_match_thresh` | float | `0.75` | Number(0.01, 0.0, 1.0) | 同一人物の類似度しきい。**Pi ごとに調整**（2048次元/512次元で違う） |
| `gallery_ttl_sec` | float | `30.0` | Number(5, 5, 120) | 降車者の特徴量保持 |
| `person_ttl_sec` | float | `60.0` | Number(5, 5, 300) | 見失い人物の状態保持（現在は CounterConfig の既定値のまま） |
| `visible_margin_px` | int | `5` | Number(1, 0, 50) | 全身判定の画面端余白（同上） |

- `reid_match_thresh` は調整で細かく動かすので刻みを 0.01 にする（初版は 0.05）。

#### `[botsort]`（すべて詳細。BoT-SORT に渡すしきい値）
| キー | 型 | 既定値 | 操作 | 備考 |
|---|---|---|---|---|
| `track_high_thresh` | float | `0.5` | Number(0.05, 0.05, 0.95) | 1段目の照合に使う検出スコア。**`conf_threshold` より大きく**（§8） |
| `track_low_thresh` | float | `0.1` | Number(0.05, 0.0, 0.95) | 2段目の照合に使う検出スコアの下限（実際は `conf_threshold` 未満の検出は来ない） |
| `new_track_thresh` | float | `0.6` | Number(0.05, 0.05, 0.95) | 新しいトラックを作る検出スコア |
| `match_thresh` | float | `0.8` | Number(0.05, 0.05, 1.0) | 照合の距離の上限 |
| `proximity_thresh` | float | `0.5` | Number(0.05, 0.0, 1.0) | 枠の重なり（IoU）がこれ未満なら Re-ID で照合しない |
| `appearance_thresh` | float | `0.25` | Number(0.01, 0.0, 1.0) | Re-ID の距離（1−類似度）がこれ以下なら同じトラック。**Re-ID の次元で適値が変わる＝Pi ごとに調整**（`reid_match_thresh` と同様） |

- `get_args()` の残り（`with_reid` / `device` / `cmc_method` / `mot20` 等）は固定値のままでキーにしない。
- `get_args()` が `parse_known_args()` でコマンドラインを読むのは**やめる**（`--appearance_thresh 0.3` のような隠れた引数で値が変わらないように）。値は config からだけ取る。

#### `[live]`
| キー | 型 | 既定値 | 区分 | 操作 | 備考 |
|---|---|---|---|---|---|
| `web_stream` | bool | `true` | 基本 | choices=`[true,false]` | 運用トグル（§4.1） |

#### `[logs]`（④ 2026-12-18 追加。`docs/recording_rotation_spec.md`）
| キー | 型 | 既定値 | 区分 | 操作 | 備考 |
|---|---|---|---|---|---|
| `enable` | bool | `true` | 基本 | choices=`[true,false]` | ログを書く（`data/logs/<日付>/<時刻>/`）。OFF なら何も書かず、起動時に警告（comm が送れない） |
| `keep_days` | int | `7` | 基本 | Number(1, 0, 3650) | 保存期間（日）。起動時にこれより前の日付フォルダを消す。0 = 消さない |

#### `[recording]`
| キー | 型 | 既定値 | 区分 | 操作 | 備考 |
|---|---|---|---|---|---|
| `enable` | bool | `false` | 基本 | choices=`[false,true]` | 運用トグル。field_trial で ON |
| `keep_days` | int | `0` | 基本 | Number(1, 0, 3650) | 保存期間（日）。0 = 消さない（既定）。再生のときは消さない |
| `segment_sec` | int | `300` | 詳細 | Number(60, 60, 1800) | 1ファイル長 |
| `min_free_gb` | float | `2.0` | 詳細 | Number(0.5, 0.5, 50) | 空き容量フロア |
| `queue_size` | int | `40` | 詳細 | Number(10, 10, 200) | 保存待ち上限 |

#### `[health]`（③。詳細は `docs/health_monitor_spec.md` §8）
| キー | 型 | 既定値 | 区分 | 操作 | 備考 |
|---|---|---|---|---|---|
| `enable` | bool | `true` | 基本 | choices=`[true,false]` | 運用トグル。ヘルス監視と状態ページのヘルス欄 |
| `interval_sec` | int | `5` | 詳細 | Number(1, 1, 60) | 記録の間隔 |
| `log` | bool | `true` | 詳細 | choices=`[true,false]` | ログのフォルダの `health.csv` に記録（ログ OFF なら記録しない） |
| `log_pi_power` | bool | `false` | 詳細 | choices=`[false,true]` | Pi本体の電力も記録（表示しない） |

#### `[photo]`（2026-12-18 廃止）
写真の機能はコードごと廃止した（録画で代わりになるため）。`config.toml` に `[photo]` / `paths.photo_dir` が
残っていてもエラーにせず警告して無視し、設定画面で保存すると消える（`schema.REMOVED_SECTIONS` / `REMOVED_KEYS`）。

#### `[launch]`
| キー | 型 | 既定値 | 区分 | 操作 | 備考 |
|---|---|---|---|---|---|
| `open_browser` | bool | `true` | 詳細 | choices=`[true,false]` | 運用トグル。web_stream=false なら無視 |

#### `[paths]`（すべて (非表示)。手編集）
| キー | 型 | 既定値 | 備考 |
|---|---|---|---|
| `record_dir` | string | `"data/recordings"` | 録画先（プロジェクトフォルダ基準） |
| `log_dir` | string | `"data/logs"` | ログ先 |

- モデルの場所は `models/` 固定（キーにしない）。

### 6.2 後で追加するキー（その機能の実装時に）
| キー | 機能 | 仕様書 |
|---|---|---|
| `live.draw_overlay` / `live.save_detect_log` | ⑥ 描画の分離・検出ログ・PC での数え直し | `docs/debug_replay_spec.md` |
| `[overlay]`（show_counts_hud / show_zone_labels / show_trails / show_timing / font_scale） | ⑦ 見た目 | `docs/overlay_spec.md` |
| `launch.auto_start` | ① 自動起動 | （未作成） |

キーの中身（型・既定値・操作）は初版（2026-12-03）の表と各仕様書のとおり。

---

## 7. `config/launcher.py`（ランチャー画面）の設計

### 7.1 画面
```
 バス乗降カウンター 設定   [基本]  詳細   再生          Tab:ページ切替
 Pi: master / チップ: hailo8l（自動判定） / config.toml
 ─────────────────────────────────────────────────────
▶モード       : ◀ field_trial ▶
 検出モデル   : ◀ yolov11n ▶
 解像度       : ◀ 1280x720 ▶
 ドアの位置   : ◀ 左 ▶
 ドア幅の割合 : ◀ 0.40 ▶
 web配信      : ◀ OFF ▶          (モード)
 録画         : ◀ ON ▶           (モード)
 ─────────────────────────────────────────────────────
 ↑↓:項目  ←→:値  Tab:ページ  Enter:決定  q:終了     * = 未保存の変更
```
- **縦1列**（1項目1行）。選択行を反転表示。変更した項目に `*`。
- 2行目に **hostname とチップの種類**を出す（2台とも hostname が同じでも取り違えないように）。
- `↑ ↓` … 項目を移動。`← →` … 値を変える（choices は巡回、Number は刻みで増減）。
- `Tab` / `Shift+Tab` … ページ切替（基本 → 詳細 → 再生）。
- 項目が端末の高さを超えるときは縦スクロール（選択行を画面内に追従）。
- 検証に引っかかる値（§8）は**赤**で表示し、下に理由を1行出す。
- 運用トグルには `(モード)` と表示し、**選択中モードの実効値**を見せる・編集する（§7.3）。

### 7.2 ページ
- **基本**: `mode.active` / `model.yolo_model` / `model.resolution` / `zone.door_side` / `zone.door_ratio` / 運用トグル（`live.web_stream` / `recording.enable` / `health.enable`）
- **詳細**: 上記以外の表示対象すべて（`[paths]` は出さない）。
- **再生**（`counter_record.py --configure` から開いたときだけ。PC 単体では出さない＝Hailo が要るため）:
  ```
   再生する録画を選ぶ（Space:選択  Enter:決定）
   [x] 2026-10-31 12:27:59   4ファイル  20分00秒
   [ ] 2026-10-31 12:24:27   1ファイル   3分12秒
  ```
  - `record_dir` の `rec_<YYYYMMDD_HHMMSS>_<NNN>.mp4` をセッション（同じ日時タグ）ごとにまとめて新しい順に表示。`_frames.csv` が無いものは出さない。
  - 長さは `_frames.csv` の最初と最後の時刻から出す。
  - ④（日付フォルダ）実装後は、その構造に合わせて列挙を変える。

### 7.3 Enter（決定）メニュー
```
 ▶ 保存して起動
   今回だけ変えて起動        （config.toml には書かない）
   新しいモードとして保存…   （名前を付けて、今の運用トグルを [modes.<名前>] に）
   モードを削除…             （自分で作ったモードだけ。確認してから削除・保存）
   保存して終了
   保存せずに終了
```
- 再生ページで録画を選んでいれば「起動」は**再生モードで起動**になる（メニュー見出しに「再生: 2026-10-31 12:27:59（4ファイル）」と出す）。
- 「起動」2つは `counter_record.py --configure` から開いたときだけ。単体起動では「保存して終了／保存せずに終了」のみ。
- 保存時の振り分け: **運用トグルは `[modes.<active>]` へ**、それ以外（検出パラメータ等）は**既定（共通）へ**。
- 新しいモード名の入力だけは文字入力（英数字と `_`）。既存名と重なったら上書き確認。
- **モードの削除**: 消せるのは自分で作ったモードだけ（既定の normal / field_trial / production は一覧に出さない。
  他の仕様書からも参照しているため）。選択中のモードを消したら normal に戻す。削除はすぐ保存する。
- 不正な値が残っていると「保存」「起動」はできない（理由を表示）。
- 未保存の変更がある状態で `q` → 「保存せずに終了しますか？」と確認。

### 7.4 保存方式
- 「値だけ書き換え、コメント・並びを保持」。本家 `write_values` の TOML 版（`key = value` 行の値部分だけ差し替え、`#` コメント・空行はそのまま）。
  - 未知キー行は消す、不足キーはそのセクション末尾に足す、無いセクション（新モード等）はファイル末尾に足す。
  - `tomllib` に書き出しが無いので、この行ベース書き換えで対応（ライブラリ非依存）。
- 書き込みは一時ファイル → `os.replace` で置き換え（途中で電源が落ちても壊れない）。
- **ランチャーの項目とスキーマの一致を assert**（本家と同じ）。ズレたら起動時に落とす。

### 7.5 本家（LaunchConfigEditor）との対応
- 流用: `Field` / `Number` / `choices`・`enabled` の仕組み、値だけ書き換え保存、FIELDS↔スキーマの assert、矢印キーのエスケープシーケンス処理（`_read_key`）。
- 作り替え: 描画（散文 → 縦リスト）、移動（`↑↓`=行移動 / `←→`=値）、ページ（基本/詳細/再生）、Enter メニュー（起動・今回だけ・新モード）。

---

## 8. 検証ルール

`counting.py` の `CounterConfig.validate()` を**そのまま流用**:
- `door_side ∈ {left, right}`
- `0 < door_ratio < 1`
- `0 < exit_area_ratio < door_ratio`
- `match_delay_sec ≤ entry_confirm_sec`

スキーマ側で追加:
- 各値の型・範囲（`Number.low..high`）・選択肢。
- `conf_threshold < botsort.track_high_thresh`（以上だと BoT-SORT の2段目の照合に渡す検出が無くなるため）。
- `hailo_arch` を解決したあと、`models/<チップ>/<yolo_model>.hef` と `*reid*.hef` が在るか。**無ければ起動を停止**。
- `[modes.*]` には運用トグル（§4.1）以外を書けない。`mode.active` は存在するモード名。

ランチャーの保存・起動時にも同じ検証をかけ、**不正なら保存・起動させない**。

---

## 9. 既存コード（`counter_record.py`）との統合点

先頭の定数を **`cfg`（loader が返す設定）参照に差し替える**。ロジックは変えない。

| 現状の定数 | 置き換え先 |
|---|---|
| `get_run_args()`（`--replay` / `--set`） | `--configure` を追加。`--set` は `SECTION.KEY=VALUE` 書式で loader に渡す |
| `HAILO_ARCH` / `YOLO_MODEL` / `CONF_THRESHOLD` / `TARGET_RESOLUTION` | `cfg.model.*`（`hailo_arch="auto"` → `detect_hailo_arch()`） |
| `YOLO_HEF_PATH` / `REID_HEF_PATH` の組み立て | 現状のまま（`cfg.model` から作る） |
| `DOOR_SIDE` / `DOOR_RATIO` / `EXIT_AREA_RATIO` | `cfg.zone.*` |
| `FLIP_HORIZONTAL` / `FLIP_VERTICAL` | `cfg.camera.*` |
| `TRACKER_FPS` 〜 `GALLERY_TTL_SEC` | `cfg.tracking.*` |
| `EXIT_CONFIRM_MID_SEC = TRACK_BUFFER_SEC` ＋ `--set` 後の再計算 | 派生値: `exit_confirm_mid_sec == 0.0` なら `track_buffer_sec`（今回だけの変更を適用した後に計算） |
| `CounterConfig(...)` 構築 | `cfg.zone.*` / `cfg.tracking.*` から詰める（`person_ttl_sec` / `visible_margin_px` も渡す。既定値は同じなので挙動は変わらない） |
| `bot_args.track_buffer = int(round(TRACK_BUFFER_SEC*30))` | `cfg.tracking.track_buffer_sec` から |
| `get_args()`（BoT-SORT の引数。コマンドラインも読んでいる） | `parse_known_args([])` 等でコマンドラインを読まないようにし、しきい値6つを `cfg.botsort.*` で上書き |
| `ENABLE_PHOTO_CAPTURE` / `PHOTO_QUALITY` / `SHOW_PHOTO_COUNT` / `PHOTO_SAVE_DIR` | `cfg.photo.*` / `cfg.paths.photo_dir` |
| `ENABLE_RECORDING` / `RECORD_DIR` / `RECORD_SEGMENT_SEC` / `RECORD_MIN_FREE_GB` / `RECORD_QUEUE_SIZE` | `cfg.recording.*` / `cfg.paths.record_dir` |
| `LOG_DIR` | `cfg.paths.log_dir` |
| 再生時の録画・写真 OFF | 現状どおり（再生なら強制 OFF） |
| Flask の起動（`main()`） | `cfg.live.web_stream` が false なら起動しない。描画・フレームのコピーは `/video_feed` を見ている人がいるときだけ（web配信 ON でも見ていなければ省く） |
| `open_browser_when_ready` の呼び出し | `cfg.launch.open_browser` が false（または web_stream が false）なら呼ばない |
| `session_*.json`（`init_event_log`） | 合成後の最終値すべて、`mode`（モード名）、`overrides`（今回だけ変えた項目）、`hailo_arch`、hostname を記録 |

### 動作が変わる点（意図どおり）
- 写真: 現状は常に ON → **既定 OFF**。
- 録画: 現状は常に ON → **normal では OFF**、field_trial で ON。
- `--set` の書式が `REID_MATCH_THRESH=0.8` → `tracking.reid_match_thresh=0.8`。
- `--appearance_thresh` 等の BoT-SORT 引数はコマンドラインから効かなくなる（`[botsort]` で設定）。

---

## 10. 決定事項

### 2026-12-03（清水確認ずみ・今回の改訂でも有効）
- ✅ **モデル/ReIDファイルが見つからない時**: **起動を停止**。
- ✅ **`[paths]` はランチャーに出さない**（手編集）。
- ✅ **ページ切替キー**: `Tab` / `Shift+Tab`。
- ✅ **操作**: 縦リスト・`↑↓`項目移動・`←→`値変更。
- ✅ **モード（3層設定）**: 既定 ＋ `[modes.*]` 上書き ＋ 今回だけの変更。3モード normal/field_trial/production（暫定）。検出paramは共通、運用トグルをモードが持つ。
- ✅ `exit_confirm_mid_sec = 0.0` を「`track_buffer_sec` に合わせる」の印とする。

### 2026-12-11（清水確認ずみ）
- ✅ **値の調整は画面で**。ランチャーに「今回だけ変えて起動」と「再生」ページを持たせる。コマンド引数は設定画面を開く（`--configure`）のに使う。
- ✅ **`--set` はスクリプト用に残す**（`SECTION.KEY=VALUE` 書式。README の目立つ所には書かない）。何通りものしきい値で録画を自動再生する用途。
- ✅ **ランチャーは独立したファイル**（`config/launcher.py`）。PC でも設定を編集できる。
- ✅ **`config.toml` は Pi ごとに持ち、git 管理外**（Re-ID の次元・FPS が Pi ごとに違うため）。
- ✅ **モデルは「チップ自動判定＋モデル名」で指定**（フルパスをやめる）。Re-ID はキーにしない。
- ✅ **今回は実装済み機能のキーだけ**。他は各機能の実装時に追加（§6.2）。**不足キーは既定値で補って警告**。
- ✅ **BoT-SORT のしきい値を `[botsort]` に入れる**（特に `appearance_thresh` は Re-ID の次元で適値が変わる）。コマンドラインからは読まない。
- ✅ **`hailo_arch` はランチャーに出さない**（自動判定で決まる。失敗時の手編集用に非表示で残す）。
- ✅ **検証 `conf_threshold < track_high_thresh` を追加**。
- ✅ **field_trial は web配信 ON・録画 ON・ヘルス ON・ブラウザ自動起動 ON**（状態ページで常に確認するため。自動で開くのは状態ページ）。描画は映像を見ている人がいるときだけにして、本番と処理の重さをそろえる。`[health]` を追加（`docs/health_monitor_spec.md`）。
- ✅ **モードを削除できるようにする**（自分で作ったモードだけ。既定の3つは消せない）。
- ✅ **PC（Mac 等）での再生は「検出ログ方式」**（Pi で記録した追跡結果を PC で `counting.py` に流し直す）。詳細は `docs/debug_replay_spec.md`。config には ⑥ の実装時に `live.save_detect_log` を追加する。

---

## 11. 参考：SELENE との対応

| SELENE | バス側 | 備考 |
|---|---|---|
| `LaunchConfig.ini`（INI, C++/Python共有） | `config.toml`（TOML, Python単独） | C++共有が無いので型付きTOMLに最適化 |
| `DEFAULT_TEMPLATE`（文字列） | `schema.py` から作るコメント付きTOML | 唯一の真実。生成・検証・ランチャーが参照 |
| `EXPECTED_KEYS` / `_stopIfNotTemplate` | スキーマ ＋ 検証 | 未知/型不一致で停止、不足は補完して警告 |
| `getBool/getInt/getDouble/getString` | dataclass への型付き読み込み | TOMLが型を持つので手パース不要 |
| `--configure` | 同左（ランチャーを開く） | 起動・今回だけ・再生まで画面で |
| `printLoaded()` | `print_loaded()` | 起動時に全設定表示 |
| `LaunchConfigEditor`（散文, `←→`移動/`↑↓`値） | `config/launcher.py`（縦リスト, `↑↓`移動/`←→`値, `Tab`でページ, 再生ページ, Enterメニュー） | 仕組みは流用、描画と操作を作り替え |
