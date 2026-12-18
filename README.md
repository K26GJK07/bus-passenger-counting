# 🚌 Bus Passenger Counting (UNO Q)

YOLOX-nano（`arduino:video_object_detection` Brick、CPU推論）で人物を検出し、
自作の軽量 ByteTrack（`python/bytetrack.py`、numpy不要）で追跡、
カウントラインを横切った方向で **乗車 / 降車** を数えます。

## 使い方
1. USBカメラをボードに接続（ドアの真上から見下ろす配置が推奨）
2. `arduino-app-cli app start ~/ArduinoApps/bus-passenger-counting`
3. ブラウザで `http://<ボードのIP>:7000/` を開き、ラインの向き・位置・乗車方向を設定
   - 検出枠つきの映像は `http://<ボードのIP>:4912/` でも見られます

## 記録
- `data/events.csv` … 乗降イベント（時刻、種別、トラックID、累計）
- `data/settings.json` … ライン設定（再起動後も保持）

## 調整のポイント（python/main.py 冒頭）
| 定数 | 意味 |
|---|---|
| `FRAME_W/FRAME_H` | カメラ解像度＝検出枠の座標系。ログに範囲外警告が出たら合わせる |
| `HIGH_THRESH / LOW_THRESH` | ByteTrack の高/低スコア閾値 |
| `MATCH_IOU` | 検出/秒が5未満なら 0.1 に下げると取りこぼしが減る |
| `MIN_HITS` | トラック確定に必要な検出回数 |
| `TRACK_BUFFER_SEC` | 見失ったトラックを保持する秒数 |
| `LINE_MARGIN` | ライン周辺の不感帯（揺れによる二重カウント防止） |

## 制約
- UNO Q には NPU がなく、検出はCPU。混雑時やFPS低下時は ID 切替で取りこぼしが起こり得ます
- 「車内（推定）」は乗車−降車の差分で、誤差は累積します
