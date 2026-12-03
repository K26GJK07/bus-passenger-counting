# 乗降カウント 設定システム 仕様メモ（TOML config + ConfigLoader + 編集エディタ）

> **この文書の読者**: この仕様を実装する人（Pi実機側の Claude ＋ 清水）。
> コードベース（`counter_record.py` / `counting.py`）を見られる前提で書いている。
> **決定権は清水**。この文書は「ここまで決めた方針」であり、未決事項は §9 にまとめた。

本家の流儀を踏襲する参照元（別リポジトリ、Pi には無いかもしれないので要点は本書に写した）:
`SELENE-Python-2026/Config/ConfigLoader.py` と `SELENE-Python-2026/Config/LaunchConfigEditor.py`。

---

## 1. 目的とスコープ

### やること
- モデル選択・解像度・ドア左右・ドア範囲・録画ON/OFF などを **コードを直接触らずに設定** できるようにする。
- 設定は **TOMLファイル**（`config.toml`）に外部化。起動時に読み、無ければ生成する。
- **矢印キーの編集エディタ**（SELENE の `LaunchConfigEditor` 相当）で設定する。
- SELENE 流の **strict検証 ＋ `--configure` 自己修復 ＋ `print_loaded`** を踏襲する。
- **起動モード（normal / field_trial / production …）** を選べる3層設定（既定 ＋ モード上書き ＋ 一時 `--set`）。詳細 §3.5。

### やらないこと（この仕様の範囲外）
- 検出・追跡・乗降判定のロジックは**一切変えない**（`counting.py` の挙動は現状維持）。
- 自動起動（①）の systemd 本体はここでは作らない。**`launch.auto_start` フラグを config に用意するだけ**（将来、起動ラッパ or systemd 側がこれを読む）。
- 録画・ログの日付整理と保持（④）の実装本体は別タスク（`docs/recording_rotation_spec.md`）。**config のキー（`[recording]` / `[logs]`）だけ先に定義**しておく。写真は不要方針で `[photo].enable` 既定OFF。
- 電源・温度ヘルス（③）の実装本体も別タスク（`docs/health_monitor_spec.md`）。**config の `[health]` キーだけ先に定義**しておく。
- 描画・配色の見直し（⑦）の実装本体も別タスク（`docs/overlay_spec.md`）。**config の `[overlay]` キーだけ先に定義**しておく。

---

## 2. 前提（実機環境・確認済み）
- Raspberry Pi OS Bookworm、**Python 3.11.2**。→ TOML読みは標準ライブラリ **`tomllib`**（追加依存なし）。
- `toml 0.10.2` もインストール済み（使ってもよいが、読みは `tomllib` を優先）。
- **システムPython直・venvなし**（numpy/scipy/Flask/picamera2/hailort は apt 由来）。エディタ・ローダも `python3` 直で動かす。
- 書き込み（エディタ保存）は **ライブラリ非依存**にする：後述のとおり「値の部分だけ書き換え、コメント・並びは残す」方式（SELENE の `write_values` と同じ考え方）。

---

## 3. ファイル構成（提案）

```
bus-passenger-counting/
  config.toml                 # 設定ファイル。起動時に読む。無ければテンプレから生成
  Config/
    __init__.py
    config_loader.py          # ConfigLoader相当：読み・検証(strict)・--configure・テンプレ生成・print_loaded
    config_editor.py          # LaunchConfigEditor相当：curses, ←→↑↓, 基本/詳細ページ
  counter_record.py           # 既存。先頭の定数群を cfg 参照に差し替える（§7）
  counting.py                 # 既存。CounterConfig.validate() を検証に流用（§8）
```

### エントリポイント
- `python3 counter_record.py` … `config.toml` を strict で読んで起動。
- `python3 counter_record.py --configure` … エディタを開く（SELENE の `bmain.py --configure` 相当）。
- `python3 Config/config_editor.py [config.toml のパス]` … 単体でも起動（カメラ無しPCでも試せる）。
- `--set NAME=VALUE`（既存）… **config を読んだ後に上書きする一時オーバーライド**として残す（実験用。恒久設定は config.toml）。

---

## 3.5 モード（3層設定）

設定は**3層**で解決する（優先順 低→高）:

1. **既定（defaults）**: §4 の全セクションの値。全モード共通のベース。
2. **モード（`[modes.<name>]`）**: 既定への**部分上書き**。起動時に `[mode].active` で選ぶ。**追加・保存できる**。
3. **`--set NAME=VALUE`（一時）**: その起動だけ上書き。保存しない＝**停止すると既定（モードの値）に戻る**。

> SELENE の `StartMode` と同じ「起動時にモードを選ぶ」発想。文字列名で拡張しやすくした。

### モードが持つ「運用トグル」
モードは主に以下の**運用トグル**を上書きする。**検出パラメータ（model / zone / tracking）はモードで変えず、既定(共通)に置く**（開発でも実証でも同じ検出＝結果を比較可能にするため）。

| トグル | キー | 意味 |
|---|---|---|
| 描画 | `live.draw_overlay` | フレームに重ね描き |
| web配信 | `live.web_stream` | Flask の web 表示 |
| 検出ログ | `live.save_detect_log` | `detect.jsonl`（⑥デバッグ再生用。**結果ログ events.csv とは別**。常時出す events.csv が研究の生データ） |
| 録画 | `recording.enable` | 素の録画 |
| ヘルス | `health.enable` | ③電源・温度記録 |
| 自動起動 | `launch.auto_start` | ①（今はフラグのみ・配線は後） |
| ブラウザ | `launch.open_browser` | 自動でブラウザを開く |

### 既定の3モード

| トグル | `normal`（開発・研究） | `field_trial`（実証実験） | `production`（本番・暫定） |
|---|---|---|---|
| `live.draw_overlay` | true | false | false |
| `live.web_stream` | true | false | false |
| `live.save_detect_log` | **false** | true | false |
| `recording.enable` | false | true | false |
| `health.enable` | true | true | true |
| `launch.auto_start` | false | false | true |
| `launch.open_browser` | true | false | false |

- `production` は**暫定**（本番要件が固まるまで変わる前提。モードの追加・編集を試す場も兼ねる）。
- どの値も固定ではない: `--set` で一時変更、よく使う組合せは**新モードとして保存**（名前＋トグル）。
- `normal.save_detect_log` は OFF（研究で毎フレームの検出を解析/描き直したいときだけ ON。`--set` で一時ONも可）。

### TOML表現（例・差分だけ書く）
```toml
[mode]
active = "normal"              # 起動時のモード

[live]                         # 既定(defaults)側の運用トグル
draw_overlay    = true
web_stream      = true
save_detect_log = false

[modes.field_trial]            # 既定との差分だけ
draw_overlay    = false
web_stream      = false
save_detect_log = true
[modes.field_trial.recording]
enable = true
[modes.field_trial.launch]
auto_start   = false
open_browser = false

[modes.normal]
[modes.normal.recording]
enable = false                 # normal は録画OFF（他は既定と同じなので省略）

[modes.production]             # 暫定
draw_overlay = false
web_stream   = false
[modes.production.recording]
enable = false
[modes.production.launch]
auto_start   = true
open_browser = false
```

### 読み込みの優先順
`既定（全セクション）` → `modes[active] を deep-merge` → `--set` → `CounterConfig.validate()`。
`session.json` には**合成後の最終値**と `active` モード名を記録する。

---

## 4. `config.toml` スキーマ（全キー）

- **型**は TOML の型（int / float / bool / string）。
- **区分**: `基本`=エディタ基本ページ / `詳細`=詳細ページ / `(非表示)`=config には在るがエディタには出さない（§6 のとおりエディタは自由入力を持たないため、パス類は手編集）。
- **エディタ操作**: `choices[...]`=↑↓で巡回 / `Number(step, low, high)`=↑↓で刻み変更（端で折り返し・刻みにスナップ）。

### `[mode]` / `[modes.*]`（§3.5）
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `mode.active` | string | `"normal"` | 基本 | choices=既存モード名を列挙 | 起動時のモード |
| `[modes.<name>]` | table | — | — | モード編集／新規追加 | 既定への部分上書き（差分だけ） |

### `[live]`（運用トグルの既定。モードが上書きする。§3.5）
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `draw_overlay` | bool | `true` | 基本 | choices=`[true,false]` | フレームに重ね描き（⑦） |
| `web_stream` | bool | `true` | 基本 | choices=`[true,false]` | Flask web 表示 |
| `save_detect_log` | bool | `false` | 詳細 | choices=`[false,true]` | `detect.jsonl`（⑥）。結果ログ events.csv とは別 |

### `[overlay]`（描画の表示オプション。`draw.py` が読む。⑦ `docs/overlay_spec.md`）
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `show_counts_hud` | bool | `true` | 詳細 | choices=`[true,false]` | 在車/乗車/降車/FPS のHUD |
| `show_zone_labels` | bool | `true` | 詳細 | choices=`[true,false]` | Door/Inside ラベル |
| `show_trails` | bool | `true` | 詳細 | choices=`[true,false]` | 追跡の軌跡 |
| `show_timing` | bool | `false` | 詳細 | choices=`[false,true]` | 処理時間(ms)overlay。**既定OFF＝開発時のみ** |
| `font_scale` | float | `1.0` | 詳細 | Number(0.1, 0.5, 2.0) | 文字サイズ |

### `[model]`
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `yolo_hef` | string | `/home/yaslab/models/yolov11n.hef` | 基本 | choices=`models/*.hef` を列挙 | モデル選択。表示は basename（yolov11n 等） |
| `reid_hef` | string | `/home/yaslab/models/repvgg_a0_person_reid_2048.hef` | 詳細 | choices=`models/*reid*.hef` を列挙 | Re-IDモデル |
| `conf_threshold` | float | `0.25` | 詳細 | Number(0.05, 0.05, 0.95) | 低スコアも2段目照合に使うため現状0.25 |
| `resolution` | string | `"1280x720"` | 基本 | choices=`["640x480","1280x720","1920x1080"]` | ロード時に `(w,h)` に分解 |

### `[zone]`
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `door_side` | string | `"left"` | 基本 | choices=`["left","right"]`（表示「左/右」） | 出入口の左右 |
| `door_ratio` | float | `0.40` | 基本 | Number(0.05, 0.05, 0.95) | door ゾーンの幅割合 |
| `exit_area_ratio` | float | `0.08` | 詳細 | Number(0.01, 0.01, 0.95) | 出口判定エリア幅。**0 < x < door_ratio**（§8検証） |

### `[camera]`
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `flip_horizontal` | bool | `false` | 詳細 | choices=`[false,true]` | 取付向き |
| `flip_vertical` | bool | `true` | 詳細 | choices=`[false,true]` | 取付向き |

### `[tracking]`（すべて詳細）
| キー | 型 | 既定値 | エディタ操作 | 備考 |
|---|---|---|---|---|
| `tracker_fps` | int | `20` | Number(1, 1, 60) | BoT-SORT に渡すFPS。`bot_args.track_buffer=round(track_buffer_sec*30)` の計算も忘れず |
| `track_buffer_sec` | float | `1.5` | Number(0.5, 0.5, 10) | 見失い保持時間 |
| `entry_confirm_sec` | float | `0.4` | Number(0.1, 0.1, 3) | 乗車確定 |
| `exit_confirm_area_sec` | float | `0.4` | Number(0.1, 0.1, 5) | 降車確定（エリア内） |
| `exit_confirm_mid_sec` | float | `0.0` | Number(0.1, 0.0, 10) | **0.0 = track_buffer_sec に追従**（現状挙動を維持。§7の派生値を参照） |
| `stable_frames` | int | `3` | Number(1, 1, 10) | 乗車判定の最小フレーム |
| `match_delay_sec` | float | `0.3` | Number(0.1, 0.0, 2) | 照合待ち。**≤ entry_confirm_sec**（§8検証） |
| `reid_match_thresh` | float | `0.75` | Number(0.05, 0.0, 1.0) | 同一人物の類似度しきい |
| `gallery_ttl_sec` | float | `30.0` | Number(5, 5, 120) | 降車者の特徴量保持 |
| `person_ttl_sec` | float | `60.0` | Number(5, 5, 300) | 見失い人物の状態保持（CounterConfig の既定） |
| `visible_margin_px` | int | `5` | Number(1, 0, 50) | 全身判定の画面端余白 |

### `[recording]`
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `enable` | bool | `true` | 基本 | choices=`[true,false]` | 録画ON/OFF |
| `segment_sec` | int | `300` | 詳細 | Number(60, 60, 1800) | 1ファイル長 |
| `min_free_gb` | float | `2.0` | 詳細 | Number(0.5, 0.5, 50) | 空き容量フロア |
| `queue_size` | int | `40` | 詳細 | Number(10, 10, 200) | 保存待ち上限 |
| `date_folders` | bool | `true` | 詳細 | choices=`[true,false]` | ④ 案A: `recordings/YYYY-MM-DD/HHMMSS/` に分ける |
| `keep` | int | `0` | 詳細 | Number(1, 0, 60) | ④ 残す日付フォルダの個数（新しい方からN日分）。**0=削除しない（開発中の既定）**。`docs/recording_rotation_spec.md` |

### `[logs]`（④ ログ＝生データの整理・保持。実装 `docs/recording_rotation_spec.md`）
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `date_folders` | bool | `true` | 詳細 | choices=`[true,false]` | 案A: `logs/YYYY-MM-DD/HHMMSS/` に分ける |
| `keep` | int | `7` | 詳細 | Number(1, 0, 60) | 残す日付フォルダの個数（新しい方からN日分）。**0=無制限** |

### `[photo]`
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `enable` | bool | `false` | 詳細 | choices=`[false,true]` | 乗降写真の保存。**動画があるため既定OFF（不要方針）**。将来コードごと撤去も可 |
| `quality` | int | `95` | 詳細 | Number(5, 50, 100) | JPEG品質 |
| `show_count` | bool | `false` | 詳細 | choices=`[false,true]` | ブラウザに写真枚数表示 |

### `[launch]`
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `auto_start` | bool | `false` | 基本 | choices=`[false,true]` | ① 自動起動のON/OFF。**今は config に持つだけ**（読むのは将来の起動ラッパ/systemd） |
| `open_browser` | bool | `true` | 詳細 | choices=`[true,false]` | ヘッドレス本番は false。`open_browser_when_ready` を gate する |

### `[health]`（③ 電源・温度ヘルス。実装本体は `docs/health_monitor_spec.md`）
| キー | 型 | 既定値 | 区分 | エディタ操作 | 備考 |
|---|---|---|---|---|---|
| `enable` | bool | `true` | 詳細 | choices=`[true,false]` | ヘルス監視ON/OFF |
| `interval_sec` | int | `5` | 詳細 | Number(1, 1, 60) | サンプリング間隔。ラッチビットがあるので粗くてよい |
| `log` | bool | `true` | 詳細 | choices=`[true,false]` | `health_<session>.csv` に記録 |
| `show_badge` | bool | `true` | 詳細 | choices=`[true,false]` | Webに緑/赤バッジ（電力数値は出さない） |
| `log_pi_power` | bool | `false` | 詳細 | choices=`[false,true]` | Pi本体電力もCSVに記録（**表示はしない**） |

### `[paths]`（すべて (非表示)。手編集。エディタには出さない）
| キー | 型 | 既定値 | 備考 |
|---|---|---|---|
| `record_dir` | string | `/home/yaslab/bus-passenger-counting/recordings/` | 録画先 |
| `log_dir` | string | `/home/yaslab/bus-passenger-counting/logs/` | ログ先 |
| `photo_save_dir` | string | `/home/yaslab/bus-passenger-counting/entry_photos/` | 写真先 |
| `models_dir` | string | `/home/yaslab/models/` | モデル列挙の元（エディタの choices 生成に使う） |

---

## 5. `config_loader.py`（ConfigLoader相当）の設計

### 読み込み
- `tomllib.load()` で `config.toml` を読む（バイナリモードで開く）。
- 無ければ **テンプレ（コメント付き TOML 文字列。全キー・既定値を持つ唯一の真実）** を書き出してから読み直す（SELENE の `writeDefaultTemplate` と同じ）。

### 検証（strict） — SELENE の `_stopIfNotTemplate` 相当
- **スキーマ**＝「section→{key: (型, 既定値)}」を1か所に定義（テンプレ生成・検証・エディタが同じものを参照）。
- 通常起動は strict：
  - **未知キー**（スキーマに無い）→ 列挙して**停止**。
  - **不足キー**（スキーマに在るのに config に無い）→ 列挙して**停止**。
  - **型不一致**（例: int のはずが文字列）→ 停止。
  - 直し方メッセージ: `python3 counter_record.py --configure` を案内。
- `--configure` は strict=False で読み、エディタ保存時にスキーマへ揃える（未知キー削除・不足キー追加）。

### 値へのアクセス
- TOML は型付きなので、**読み込んだ dict を dataclass 群に詰める**のがきれい（SELENE の `getInt/getDouble` 手パースは不要）。
  例: `cfg.zone.door_side` / `cfg.tracking.reid_match_thresh` / `cfg.recording.enable` 等。
- `resolution` は `"1280x720"` → `(1280, 720)` に分解してから保持。
- `exit_confirm_mid_sec == 0.0` のとき `track_buffer_sec` を入れる（派生値。§7）。

### `print_loaded()` — SELENE の `printLoaded` 相当
- 起動時に全設定を1画面出す（モデル/解像度/ゾーン/追跡しきい値/録画/写真/launch）。監査と取り違え防止。

---

## 6. `config_editor.py`（LaunchConfigEditor相当）の設計

**UX（`curses`）** — ※本家 `LaunchConfigEditor` は散文・`←→`移動・`↑↓`値変更だが、**バス側は縦リストにし、キーを入れ替える**:
- **レイアウトは縦1列**（1項目1行の設定メニュー形式）。各行 `ラベル : [値]`、選択行を反転表示。本家の散文レイアウト（`LINES`/`_draw`）は作り替える。
- `↑ ↓` … **項目間を移動**（選択行を上下）。
- `← →` … 選択中の項目の**値を変える**。`choices` は巡回、`Number` は刻みで増減（端で折り返し・刻みにスナップ）。**自由入力は無い**。
- `Tab` / `Shift+Tab` … 基本ページ / 詳細ページを切り替え（`←→↑↓` を値と移動に使うため、ページ切替は別キー）。
- `Enter` … 保存して終わる（検証、§8。不正なら保存せずエラー表示）。
- `q / Esc` … 保存せず終わる。
- 今の設定で**無意味な項目は赤**で出す（`enabled(values)` が False のとき）。
- 詳細ページは項目が多いので、**端末の高さを超えるなら縦スクロール**（選択行を画面内に追従）。
- 矢印キーのエスケープシーケンス handling は本家 `_read_key` を流用。

**本家から流用するもの / 作り替えるもの**:
- 流用: `Field` / `Number` / `choices`・`enabled` の仕組み、値だけ書き換え保存（コメント保持）、FIELDS↔スキーマの assert。
- 作り替え: 描画（縦リスト）と移動（`↑↓`=行移動 / `←→`=`cycle`）、ページ切替。

**本家との違い（バス向けの追加）**:
1. **基本 / 詳細の2ページ**（`Tab` で切替）。
   - 基本: **`mode.active`（モード選択）** / `yolo_hef` / `resolution` / `zone.door_side` / `zone.door_ratio` / 運用トグル（`live.draw_overlay` / `live.web_stream` / `recording.enable` / `launch.auto_start`）
   - 詳細: 上記以外の表示対象すべて（`[paths]` は出さない）。
   - **モード対応（§3.5）**: 運用トグルは**選択中モードの実効値**を表示・編集し `[modes.<active>]` へ保存。検出param（model/zone/tracking）は**共通＝既定(base)へ保存**。「**新しいモードとして保存**」（名前＋現在のトグル）も用意。一時変更は `--set`。
2. **choices を動的生成**する項目:
   - `yolo_hef` … `paths.models_dir` の `*.hef` を列挙（表示は basename）。
   - `reid_hef` … 同 `*reid*.hef`。
   - 列挙が空/欠けていたら、現在値を choices 先頭に足して消さない（本家の `DecryptionKey` の作法と同じ）。
3. **保存は「値だけ書き換え、コメント・並びを保持」**。本家 `write_values` の TOML 版を作る（`key = value` 行の値部分だけ差し替え、`#` コメント・空行はそのまま。未知キー行は消す／不足キーはそのセクション末尾に足す）。`tomllib` には書き出しが無いので、この行ベース書き換えで対応（ライブラリ非依存）。
4. **`enabled`（赤表示）の例**: `exit_area_ratio` は `recording` とは無関係だが、例えば将来「録画OFF時の録画系パラメータ」を赤にする等に使える。最低限 `door_side`/`door_ratio` 等は常時有効でよい。
5. **FIELDS とスキーマの一致を assert**（本家と同じ）。ズレたら config を直せなくなるため、起動時に落とす。

---

## 7. 既存コード（`counter_record.py`）との統合点

先頭の定数（§4.〜6.5、行番号は現状）を **`cfg = load_config()` 参照に差し替える**。ロジックは変えない。

| 現状 | 置き換え先 |
|---|---|
| `YOLO_HEF_PATH` / `REID_HEF_PATH` / `CONF_THRESHOLD`（L141-145） | `cfg.model.*` |
| `TARGET_RESOLUTION`（L147） | `cfg.model.resolution` → `(w,h)` |
| `DOOR_SIDE` / `DOOR_RATIO` / `EXIT_AREA_RATIO`（L151-153） | `cfg.zone.*` |
| `FLIP_HORIZONTAL` / `FLIP_VERTICAL`（L157-158） | `cfg.camera.*` |
| `TRACKER_FPS`〜`GALLERY_TTL_SEC`（L168-176） | `cfg.tracking.*` |
| `EXIT_CONFIRM_MID_SEC = TRACK_BUFFER_SEC`（L172） | 派生値: `cfg.tracking.exit_confirm_mid_sec==0.0` なら `track_buffer_sec`。**`--set` 上書き時の再計算（L228-229）と同じ意図を保つ** |
| `ENABLE_PHOTO_CAPTURE`/`PHOTO_QUALITY`/`SHOW_PHOTO_COUNT`（L189-192） | `cfg.photo.*`。`PHOTO_SAVE_DIR`→`cfg.paths.photo_save_dir` |
| `ENABLE_RECORDING`/`RECORD_*`（L199-203） | `cfg.recording.*`。`RECORD_DIR`→`cfg.paths.record_dir` |
| `LOG_DIR`（L181） | `cfg.paths.log_dir` |
| `CounterConfig(...)` 構築（L238-244） | `cfg.zone.*` / `cfg.tracking.*` から詰める |
| `bot_args.track_buffer=int(round(TRACK_BUFFER_SEC*30))`（L340） | `cfg.tracking.track_buffer_sec` から |
| `model = HailoYOLODetector(YOLO_HEF_PATH, ...)`（L363） | `cfg.model.yolo_hef` / `conf_threshold` |
| `init_camera()` の `TARGET_RESOLUTION`（L374） | `cfg.model.resolution` |
| `apply_flip`（L385-392） | `cfg.camera.*` |
| `open_browser_when_ready`（L680-693）呼び出し | `cfg.launch.open_browser` が False なら呼ばない |

**④の保存先（案A）**: ログ/録画は `<root>/YYYY-MM-DD/HHMMSS/`（セッション開始の日時）に置き、ファイル名は短く（`rec_001.mp4` / `events.csv`）。`init_event_log`・`init_timing_log`・`Recorder` の出力先をこのセッションフォルダに変更。詳細は `docs/recording_rotation_spec.md`。

**順序**: `config 読み込み（strict）` → `modes[active] を deep-merge` → `--set オーバーライド` → `CounterConfig.validate()` → 各初期化。
**`session_*.json`**（L594-615）: 実際に使った最終値（`--set` 適用後）を引き続き記録。config とズレない監査ログになる。

---

## 8. 検証ルール

`counting.py` の `CounterConfig.validate()`（L39-48）を**そのまま流用**:
- `door_side ∈ {left, right}`
- `0 < door_ratio < 1`
- `0 < exit_area_ratio < door_ratio`
- `match_delay_sec ≤ entry_confirm_sec`

スキーマ側で追加:
- `resolution ∈ {640x480, 1280x720, 1920x1080}`
- 各数値は型・範囲（`Number.low..high`）内。
- `yolo_hef` / `reid_hef` のファイルが存在するか。**無ければ起動を停止**（§9決定）。

エディタ保存時にも同じ検証をかけ、**不正なら保存させない**（画面にエラー表示）。

---

## 9. 決定事項・残りの既定（2026-12-03 清水確認ずみ）

### 決定
- ✅ **モデル/ReIDファイルが見つからない時**: **起動を停止**（§8に反映）。
- ✅ **基本/詳細の項目割り当て**（§6）: この分け方で確定（一旦。あとで入れ替え可）。
- ✅ **`[paths]` はエディタに出さない**（手編集）。パスは固定運用の方針。
- ✅ **ページ切替キー**: `Tab` / `Shift+Tab`。
- ✅ **エディタUX**: 縦リスト・`↑↓`項目移動・`←→`値変更（§6）。
- ✅ **モード（3層設定・§3.5）**: 既定 ＋ `[modes.*]` 上書き ＋ 一時 `--set`。3モード normal/field_trial/production（暫定）。検出paramは共通、運用トグルをモードが持つ。`normal.save_detect_log=OFF`（config/`--set`で変更可）。
- 🔸 **`record_dir` の具体パス**: 未定（おそらく固定になる予定）。決まるまで §4 `[paths].record_dir` の既定値は暫定。

### 推奨のまま確定（異議がなければこれで実装）
- `config.toml` はリポジトリ直下に置く。
- `exit_confirm_mid_sec = 0.0` を「`track_buffer_sec` 追従」のセンチネルとする（現状挙動を維持）。
- strict検証＋`--configure` 自己修復を採用（タイポ検出のため本家どおり）。
- `launch.auto_start` は本タスクでは**フラグ定義まで**（実際に読むのは将来の起動ラッパ/systemd）。

---

## 10. 参考：SELENE との対応

| SELENE | バス側 | 備考 |
|---|---|---|
| `LaunchConfig.ini`（INI, C++/Python共有） | `config.toml`（TOML, Python単独） | C++共有が無いので型付きTOMLに最適化 |
| `DEFAULT_TEMPLATE`（文字列） | コメント付きTOMLテンプレ文字列 | 唯一の真実。生成・検証・エディタが参照 |
| `EXPECTED_KEYS` / `_stopIfNotTemplate` | スキーマ（section→{key:(型,既定)}）＋ strict検証 | 未知/不足/型不一致で停止 |
| `getBool/getInt/getDouble/getString` | dataclass への型付き読み込み | TOMLが型を持つので手パース不要 |
| `--configure`（strict=Falseで開き保存で直す） | 同左 | 自己修復 |
| `printLoaded()` | `print_loaded()` | 起動時に全設定表示 |
| `LaunchConfigEditor`（散文, `←→`移動/`↑↓`値, Number, 赤=無効, 値だけ書換え） | `config_editor.py`（**縦リスト, `↑↓`移動/`←→`値, `Tab`でページ**, choices動的生成） | 仕組みは流用、描画と移動を作り替え |
