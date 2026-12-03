# 電源・温度ヘルス監視 仕様メモ（③ デスコープ版）

> **読者**: この仕様を実装する人（Pi実機側 Claude ＋ 清水）。**決定権は清水**。
>
> **背景（なぜ“消費電力”をやめたか）**: 実機確認の結果、**AI HAT+ は電力測定に非対応**
> （`hailortcli measure-power` → `HAILO_CONTROL_OPCODE_SET_POWER_MEASUREMENT is not supported on the current board` / `UNSUPPORTED_OPCODE`）。
> また `vcgencmd pmic_read_adc` は **Pi本体のレールのみ**で Hailo(M.2) 分を含まない。
> → **Pi5＋AI HAT+・追加HWなしでは、総消費電力もHailo電力もソフトで取得不可**。
> よって③は「消費電力の可視化」をやめ、**電源・熱の異常検知と記録**に絞る（②＝バス電源の不安定さと、実証実験のデバッグに効かせる）。

---

## 1. スコープ

### やること
- `throttle/低電圧フラグ`（`vcgencmd get_throttled`）と`温度`を定期取得して**記録**する。
- 低電圧/スロットルを検知したら**警告を1行**ログ（コンソール＋イベントログ）。
- セッション終了時に「この走行で低電圧/スロットルが起きたか・最高温度」を**セッションJSONに残す**（走行後の原因究明用）。

### やらないこと
- **消費電力の数値表示（ゲージ）は作らない。**
- Hailo電力・総電力は測らない（この基板では不可）。
- 映像への焼き込みは③ではしない（必要になれば⑦で）。

---

## 2. 取得する信号

| 信号 | 取得元 | 備考 |
|---|---|---|
| 温度 | `/sys/class/thermal/thermal_zone0/temp`（ミリ℃） | subprocess不要で軽い。代替 `vcgencmd measure_temp`（`temp=47.2'C`） |
| throttle/低電圧 | `vcgencmd get_throttled` → `throttled=0xNNNN` | `int(x,16)` でビット判定（下表） |
| 入力電圧 EXT5V（任意） | `vcgencmd pmic_read_adc` の `EXT5V_V` | 低電圧フラグが立つ“手前”の兆候。診断に有効 |
| Pi本体電力（任意・既定OFF・**非表示**） | `pmic_read_adc` の各レール `A×V` 合算 | `log_pi_power=true` のときだけ CSV に残す。画面には出さない |

### `get_throttled` ビット
| bit | 16進 | 意味 |
|---|---|---|
| 0 | `0x1` | 低電圧（現在） |
| 1 | `0x2` | ARM周波数制限（現在） |
| 2 | `0x4` | スロットル中（現在） |
| 3 | `0x8` | ソフト温度制限（現在） |
| 16 | `0x10000` | 低電圧が**発生した**（起動後・ラッチ） |
| 17 | `0x20000` | 周波数制限が発生した |
| 18 | `0x40000` | スロットルが発生した |
| 19 | `0x80000` | ソフト温度制限が発生した |

- **bit16〜19 はラッチ**（起動後に一度でも起きれば立ちっぱなし）。短いクランキング降下も取りこぼさないので、**サンプリングは粗くてよい**（5秒で十分）。
- `pmic_read_adc` のパーサ（Pi電力を残す場合）: `名前_A current(n)=…A` と `名前_V volt(m)=…V` を**名前で突き合わせて `A×V` を合算**。`EXT5V_V`/`BATT_V` は電流が無いので電力には入れず、`EXT5V_V` は電圧監視として使う。

---

## 3. サンプリング・記録

- **別スレッド**、`interval_sec`（既定 5s）。`process_frame` 内では呼ばない。
- 記録先: `LOG_DIR/health_<SESSION_TAG>.csv`。列:
  `timestamp, temp_c, throttled_hex, uv_now, uv_occurred, throttle_now, throttle_occurred[, ext5v_v][, pi_power_w]`
- **異常検知**: ラッチビット（低電圧=bit16 / スロットル=bit18 等）が `0→1` に変わった瞬間、`⚠ UNDERVOLTAGE` / `⚠ THROTTLE` をコンソール＋イベントログに1行。
- **終了時**: 既存のセッションJSON（`init_event_log` の `session` dict、`counter_record.py` L594-615）に `health` を追記:
  `{ "max_temp_c": .., "undervolt_occurred": bool, "throttle_occurred": bool, "soft_temp_occurred": bool }`。

---

## 4. Web（任意・最小）

- `/stats` に**小バッジ1個**: 緑=正常 / 赤=低電圧 or スロットル発生。`show_badge`（既定 true）。
- **電力数値は出さない。**（温度は出しても可だが必須ではない）

---

## 5. config（`config.toml` に `[health]` を追加）

`docs/config_spec.md` の §4 にも反映済み。

| キー | 型 | 既定 | 操作 | 備考 |
|---|---|---|---|---|
| `enable` | bool | `true` | choices | ヘルス監視ON/OFF |
| `interval_sec` | int | `5` | Number(1,1,60) | サンプリング間隔 |
| `log` | bool | `true` | choices | `health_<session>.csv` に記録 |
| `show_badge` | bool | `true` | choices | Webに緑/赤バッジ |
| `log_pi_power` | bool | `false` | choices | Pi本体電力もCSVに記録（**表示しない**） |

区分は「詳細」（エディタの詳細ページに出す。自由入力なし）。

---

## 6. 権限・前提
- `vcgencmd`（`get_throttled` / `pmic_read_adc` / `measure_temp`）は既定ユーザー（`video` グループ）で **sudo不要**。
- 温度の sysfs 読みも一般ユーザーで可。

---

## 7. 優先度
②（電源）と実証実験デバッグの**“おまけ”**。④⑥⑦より後でよい。独立機能として急がない。
