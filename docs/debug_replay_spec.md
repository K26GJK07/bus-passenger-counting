# デバッグ再生（描画版）仕様メモ（⑥）

> **読者**: この仕様を実装する人（Pi実機側 Claude ＋ 清水）。**決定権は清水**。
> **関連**: 保存構造は `docs/recording_rotation_spec.md`（案A）、モード/configは `docs/config_spec.md`（§4）。
>
> **改訂履歴**
> - 2026-12-03 初版（清水確認ずみ）
> - 2026-12-11 追記: **PC での数え直し（§5.5）**。追跡結果と Re-ID 特徴量も記録し、PC で `passenger_judge.py` を流し直して
>   判定パラメータ（Re-ID しきい値・ドア幅・確定時間など）を変えた結果を見られるようにする。

---

## 1. 目的と方針

実証実験では **素の映像だけ録画**し（リアルタイムの描画・web配信はしない＝軽く純粋な結果を得る）、
あとで **手動計測 vs 生データ(events.csv)** を突き合わせ、食い違ったら
**録画＋検出ログを元に“検出の様子”を描画して原因を目で確認**する。

### 重要な設計判断（確定）
- **デバッグでAIを再実行しない**。ライブで実際に出た検出結果を `detect.jsonl` に残しておき、**それを録画の上に描くだけ**。
  - → **Hailo不要なので Mac（Pi以外）で動く**。
  - → 描くのは「生データを生んだまさにその結果」＝**完全に忠実**（再実行のズレが無い）。
- **却下した案**: ライブ映像＋データをリアルタイムにMacへ送信（＝重いのはエンコード＋送信で web配信と同程度。WiFi依存で脆く、純粋計測に反する）。**デバッグはオフライン再生**で行う。
- 現 `--replay`（Piで録画にAIを再実行）は**用途が別**（検出・追跡も含めた調整）として温存。
- **（2026-12-11 追加）PC での数え直し**: AI（検出・追跡）は再実行しないが、**乗降判定（`passenger_judge.py`）は PC で再実行できる**ようにする。
  Pi で記録した追跡結果（トラックID・枠・Re-ID特徴量）を `passenger_judge.py` に流し直し、判定パラメータを変えた結果を描画・集計する（§5.5）。
  - 検出・追跡の結果は Pi で記録したものに固定 → **判定パラメータを変えた影響だけ**を忠実に見られる。
  - 検出しきい値・`track_buffer_sec`・BoT-SORT 側のパラメータ（`[botsort]`。Re-ID の `appearance_thresh` を含む）は変えられない（それは Pi の `--replay` で行う）。

---

## 2. 全体像

```
[Pi] ライブ（field_trial モード）
  検出 → 判定(passenger_judge.py) → 毎フレームの描画データ d を detect.jsonl に追記
                            → 素のフレームを録画（recordings/<date>/<time>/）
  ※ draw_overlay=false / web_stream=false（計測は軽く）

      │  scp/rsync でセッションフォルダを持ち出し
      ▼
[Mac] debug_replay.py
  動画 + frames.csv + detect.jsonl を読む
  → draw.py で各フレームに重ね描き → ウィンドウ or web で再生（再生/一時停止/コマ送り/シーク）
  ※ Hailo不要（opencvのみ）
```

---

## 3. 描画の分離：`draw.py`（新設・Hailo非依存）

現在 `process_frame()`（`main.py`）に埋まっている **cv2 の描画コードを `draw.py` に切り出す**。
中身は変えず置き場所を移すだけ（挙動は同じ。見た目の変更＝⑦は後で `draw.py` を1か所直す）。

`draw.py` が描くもの（今あるもの）:
- ゾーン境界線（黄）・出口エリア線（マゼンタ）・ゾーンラベル（Door/Inside/Exit）
- 人物box（状態別の色）＋ラベル＋ドア側エッジ点
- 追跡の軌跡（trails）
- FPS・ReID等のHUD（⑦で総数などを追加予定）

```python
# draw.py （opencvのみ。Pi/Mac どちらでも動く）
def render(frame, d) -> frame:
    # d = 1フレーム分の描画データ（下の detect.jsonl と同じ構造）
    # ゾーン線・人物box・軌跡・HUD を cv2 で描く
    return frame
```

- **live(Pi)**: `d` を作って `detect.jsonl` に追記（`save_detect_log=true`のとき）。`draw_overlay=true`なら `draw.render` で画面にも出す（従来のweb表示）。
- **debug(Mac)**: `detect.jsonl` から `d` を読んで `draw.render` で描く。
- `passenger_judge.py` の `draw_items()` は既に「各人物の描画情報」を返す（Hailo非依存）。`draw.py` はそれ＋ゾーン幾何＋軌跡＋総数を受けて描く。

---

## 4. `detect.jsonl`（毎フレームの描画データ）

1フレーム＝1行の JSON（JSONL）。`recordings/<date>/<time>/detect.jsonl`。軽い（数百B/フレーム）。

```json
{"frame": 1234, "ts": 1733200000.123456,
 "zone": {"boundary_x": 512, "exit_x": 102, "door_side": "left"},
 "items": [
   {"kind": "entered", "box": [120,80,210,360], "label": "P003 IN", "edge": 120.0, "in_area": false},
   {"kind": "exiting", "box": [60,90,140,350], "label": "P007 out? 0.6s [area]", "edge": 60.0, "in_area": true}
 ],
 "trails": {"7": [[180,230],[182,235]], "3": [[420,210]]},
 "counts": {"entry": 5, "exit": 3, "current": 2},
 "fps": 18.2}
```

- `items` = `counter.draw_items(now)` の出力そのまま（kind/box/label/edge/in_area）。
- `zone` = `counter.last_geometry`（boundary_x, exit_x）＋ door_side。
- `trails` = `track_history`（tracker_id → 点列、間引き可）。
- `counts` = entry/exit/current、`fps` = 表示用。
- `frame`/`ts` は録画の `_frames.csv`（frame_no, timestamp）と**同じ値**で突き合わせる。
- 実装：`process_frame` の描画直前に `d` を組み立て、`save_detect_log` のとき1行 append（flushは数十フレームごと）。

### 4.5 数え直し用の追跡結果（2026-12-11 追加）

`passenger_judge.py` に入れているもの（`counter.update(now, w, h, observations)`）を**そのまま**残す。

- `detect.jsonl` の各行に追加:
  ```json
  "w": 1280, "h": 720,
  "obs": [{"tid": 7, "box": [60,90,140,350], "f": 1523}, {"tid": 3, "box": [420,80,510,370], "f": 1524}]
  ```
  - `obs` = その時の `observations`（`TrackObs` の tracker_id と box）。`now` は既存の `ts`。
  - `f` = 特徴量ファイルの中の番号（特徴量が無いトラックは `null`）。
- **特徴量は JSON に入れず、別のバイナリファイル `feats.bin` に追記**する（JSON にすると数倍に膨らむため）。
  - 1レコード = `smooth_feat` と `curr_feat`（どちらも `passenger_judge.py` が使う）を **float16** で並べたもの。
    レコード長は次元で決まるので、ファイル先頭に次元数（2048 / 512）を書く。
  - float16 にすると類似度が 0.001 程度ずれうる（しきい値ちょうどのケース以外は結果に影響しない見込み）。
- **サイズの目安**（3人が映り続けて 20fps の場合）: 2048次元で約 1.7GB/時、512次元で約 0.4GB/時。
  実際は人が映っていない時間が長いので、これより小さい見込み。field_trial（実証実験）で `save_detect_log` を ON にする前提。
  - 大きすぎたら、`curr_feat` を照合に使うフレーム（新しいトラックが出た直後）だけ残す等で削れる（実測を見て判断）。
- 写真用の `frame` は渡さない（数え直しでは写真を作らない）。

---

## 5. `debug_replay.py`（Mac・新規）

- 入力: セッションフォルダ（`<date>/<time>/`）、または `動画 + frames.csv + detect.jsonl` を個別指定。
- 処理: 動画を `cv2.VideoCapture` で読み、フレームごとに対応する `detect.jsonl` の行を取り（`frame`番号 or 行順で対応）、`draw.render(frame, d)` で描いて表示。
- 表示: OpenCVウィンドウ（既定）／または Flask web（Pi側と同じ見た目で見たいとき）。
- 操作: `space`=再生/一時停止、`←`/`→`=コマ送り、`,`/`.`または `-`/`+`=速度、`s`/トラックバー=シーク、`q`=終了。
- 依存: `opencv-python` + `numpy` のみ（Hailo・picamera2・BoT-SORT 不要）。`passenger_judge.py` は読まなくても描けるが、`draw.py` は共有。

---

## 6. ライブ側（Pi）の変更点

- `process_frame`：描画コードを `draw.py` に移動。`live.draw_overlay` が true のときだけ `draw.render` を呼ぶ。`live.save_detect_log` が true のとき `d` を `detect.jsonl` に追記。
- `video_feed`/Flask：`live.web_stream` が false のとき起動しない（計測を軽く）。
- これらは**モードで決まる**（config_spec §4。field_trial＝draw off/web off/log on、normal＝draw on/web on/log off）。

---

## 5.5 PC での数え直し（2026-12-11 追加）

`debug_replay.py` に「数え直し」を持たせる。

- 起動時に判定パラメータを指定する。値の調整は**画面で選ぶ方針**（`docs/config_spec.md` §1）に合わせ、
  `config/schema.py` の判定パラメータ（`[zone]`・`[tracking]` のうち `passenger_judge.py` が使うもの）を同じ操作（↑↓/←→）で変える画面を出す。
  - 初期値は、その録画を撮ったときの `session_*.json` に残っている値。
- 処理: `detect.jsonl` の `obs` と `feats.bin` から `TrackObs` を作り、`PassengerCounter.update()` を `ts` の時刻で順に呼ぶ。
  - 描画は**数え直した結果**（`draw_items()`・カウント）で行う。元の結果（`items`・`counts`）との切替もできるとよい。
- 出力: 数え直した `events_recount_<日時>.csv` と、使ったパラメータを書いた json（Pi の再生と同じ形式）。
  → 人が数えた正解と比べて、どの値が良いかを判断する。
- 描画なしで全フレームを一気に処理するモードも持つ（しきい値を何通りも試すとき。`--set` と同じ書式で指定できるようにする）。
- 依存: `opencv-python` + `numpy` ＋ `passenger_judge.py` ＋ `config/`（Hailo・picamera2・BoT-SORT 不要）。

---

## 7. 現 `--replay` との違い（両立）

| | `debug_replay.py`（描画のみ） | `debug_replay.py`（数え直し・§5.5） | 現 `--replay`（温存） |
|---|---|---|---|
| 何をする | ログを録画に**描くだけ** | 記録した追跡結果で**判定だけ再実行**して描く | 録画にYOLO+BoT-SORT+ReIDを**再実行** |
| どこで | **Mac可** | **Mac可** | Pi only（Hailo必須） |
| 変えられる値 | なし | **判定パラメータ**（Re-ID しきい値・ドア幅・確定時間など） | **すべて**（検出・追跡・判定） |
| 忠実性 | ライブと完全一致 | 検出・追跡はライブと一致 | 再実行のズレあり得る |
| 用途 | 結果の食い違いの**原因を見る** | **判定のしきい値調整** | 検出・追跡も含めた調整 |
| 使える録画 | `save_detect_log` ON で撮ったもの | 同左 | すべて |

---

## 8. 持ち込み（Pi→Mac）
- 案Aのセッションフォルダ `recordings/<date>/<time>/`（mp4＋frames.csv＋detect.jsonl）を丸ごと `scp`/`rsync`。
- 必要なら簡単な取得ヘルパ（`rsync` ラッパ）を用意。

---

## 9. 決定事項（2026-12-03 清水確認ずみ）
- ✅ デバッグは**ログ描画のオフライン再生**（AI再実行しない）。**Mac可**。
- ✅ リアルタイムMac送信は**却下**（web配信と同程度に重く、脆い）。
- ✅ 描画を `draw.py` に**分離**（live/デバッグ/模擬環境で共有、⑦の変更も1か所）。
- ✅ `detect.jsonl` は**結果ログ events.csv とは別**（events.csv が研究の生データで常時出力）。

### 2026-12-11（清水確認ずみ）
- ✅ **PC で判定だけ数え直せるようにする**（§4.5・§5.5）。追跡結果と Re-ID 特徴量を記録し、PC で `passenger_judge.py` を流し直す。
- ✅ PC 用に別の検出エンジン（ultralytics / ONNX）を用意する案は**採らない**（Hailo の量子化モデルと結果がずれ、PC で合わせた値が Pi で合わなくなるため）。

## 10. 優先度
⑤（config・draw.py分離の受け皿）に続く。⑦は `draw.py` の中身（見た目）を触るので⑥の後が自然。
