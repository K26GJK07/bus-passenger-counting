# 録画・ログの整理と保持 仕様メモ（④）

> **読者**: この仕様を実装する人（Pi実機側 Claude ＋ 清水）。**決定権は清水**。
> **対象コード**: `main.py` の `Recorder`（L447-555）・`init_event_log`（L586）・`init_timing_log`（L271）。判定・描画は変えない。
>
> **改訂履歴**
> - 2026-12-03 初版（清水確認ずみ）
> - 2026-12-18 実装。清水の決定で次を変更（下の本文より優先）:
>   - 保持は「日付フォルダの**個数**」ではなく**保存期間（日数）**: `logs.keep_days`（既定 7）/ `recording.keep_days`（既定 0）。
>     起動時に「今日 − N日」より前の日付フォルダを消す（例: 12-18 に N=7 なら 12-10 以前を消し、12-11 以降を残す）。**0 = 消さない**。
>   - **`logs.enable` を追加**（既定 ON。保険として OFF にできる）。OFF なら何も書かない。comm が送れなくなるので起動時に警告を出す。
>     OFF でも古いフォルダの削除は `keep_days` どおり行う。`date_folders` キーは作らない（常に日付フォルダ）。
>   - **写真の機能はコードごと廃止**（`[photo]`・`paths.photo_dir`・`passenger_judge.py` の写真用フレーム保持）。
>     `config.toml` に残っていても警告して無視し、設定画面で保存すると消える。既存の `data/entry_photos/` は残す。
>   - 既存の平置きのログ・録画は**そのまま残す**（移さない・消さない）。
>   - 再生のログは `logs/<日付>/<時刻>_replay/`。再生のときは録画の削除をしない（再生する録画を消さないため）。
>   - `count.txt` はセッションのフォルダに入れる。ヘルスの CSV は `health.csv`。
>   - 共通処理は `log_storage.py`（`session_dir` / `cleanup_old_date_dirs`）。設定画面の再生ページ・`tools/compare_sessions.py` は新旧両方の形を読む。

---

## 1. 背景（方針の確定）

- **録画（動画）**: 本番運用では残さない（`recording.enable=false`）。**研究開発中だけ**残す。
- **「1週間分を保持」は“ログ（生データ）”の要件**。動画ではない。
- **動画の削除**: 開発中に消えると困るので、**既定は「削除しない」**。configで個数上限も設定できる。
- **写真**: 動画があるので**不要**。`photo.enable` を既定OFF（コード撤去は将来の別タスク）。
- **構造**: 日付ベース。ただし**同じ日に複数回起動**し得るので、**日付フォルダ＋セッション(時刻)サブフォルダ（案A）**。ファイル名は短くする。

---

## 2. スコープ

### やること
- 録画とログを **`<root>/YYYY-MM-DD/HHMMSS/`（案A）** に整理する（root = `recordings/` と `logs/`）。
- **ログ**: 新しい方から7日分の日付フォルダを残し、古い日付を自動削除（`keep=0` で無制限）。
- **録画**: 既定は削除しない（`keep=0`）。必要なら日付フォルダ個数の上限を設定。
- 写真機能は既定OFFにする。

### やらないこと
- 検出・追跡・乗降判定・描画・録画コーデック(mp4v)は変えない。
- 空き容量ガード（`min_free_gb`）は残す（§6）。
- 写真機能のコード撤去（今は既定OFFのみ）。

---

## 3. ディレクトリ構造（案A）

セッション開始時刻からパスを作る。`SESSION_TAG`（`YYYYMMDD_HHMMSS`, L182）から
`SESSION_DATE="YYYY-MM-DD"` / `SESSION_TIME="HHMMSS"` を導出。

```
recordings/
  2026-12-01/
    101500/                     ← セッション開始時刻（1回の起動＝1フォルダ）
      rec_001.mp4
      rec_001_frames.csv
      rec_002.mp4
    143022/                     ← 同じ日の2回目の起動
      rec_001.mp4
logs/
  2026-12-01/
    101500/
      events.csv
      session.json
      timing.csv
    143022/
      ...
```

- **1セッションの録画・ログは、開始日時のフォルダにまとめて入れる**（segmentが日跨ぎでも同じフォルダ。真夜中で分割しない）。
- **ファイル名は短く**（日付・時刻はパスが持つので `rec_001.mp4` / `events.csv`）。`rec_` の連番 `NNN` はセッション内通し。
- `recordings/<date>/<time>/` と `logs/<date>/<time>/` は**同じ `<date>/<time>` で対応**（1回の起動のデータが左右に揃う）。

---

## 4. 保持ルール（2系統）＋共通削除

| 対象 | root | 既定 `keep` | 動作 |
|---|---|---|---|
| ログ（生データ） | `logs/` | **7** | 新しい方から7個の日付フォルダを残し、古い順に削除 |
| 録画（動画） | `recordings/` | **0** | 0=削除しない（開発中の既定）。>0 なら日付フォルダ個数の上限 |

**共通関数 `cleanup_old_date_dirs(root, keep)`**（録画・ログ両方で使う）:
1. `root` 直下で **`^\d{4}-\d{2}-\d{2}$` に一致する日付フォルダだけ**を列挙（名前昇順＝日付順）。
2. `keep > 0` かつ 個数 > `keep` なら、**古い方から `(個数 - keep)` 個を `shutil.rmtree`**。
3. **`keep <= 0` は削除しない**。
4. **安全ガード**: `root` 配下の日付パターン一致フォルダのみ。**今日の日付フォルダは除外**（書き込み中を消さない）。日付パターン外（過去のフラットファイル等）は触らない。例外は握って処理を止めない。

**実行タイミング**: **起動時に1回**、`recordings/` と `logs/` の両rootに対して実行（セッションは開始日時フォルダにまとまるので、起動時掃除で十分）。※将来の無人長時間運用で日跨ぎが増える場合は定期掃除を足す（今は範囲外）。メインループでは実行しない。

---

## 5. 既存コードへの変更点

| 箇所 | 変更 |
|---|---|
| 起動時 | `SESSION_DATE` / `SESSION_TIME` を作る。`rec_session_dir = recordings_root/<date>/<time>`、`log_session_dir = logs_root/<date>/<time>` を `makedirs` |
| `Recorder` | 出力先を `rec_session_dir` に。ファイル名は `rec_<NNN>.mp4`（タグ無し）。起動時に `cleanup_old_date_dirs(recordings_root, cfg.recording.keep)` |
| `init_event_log`（L586） | `EVENT_LOG=log_session_dir/events.csv`、`SESSION_LOG=log_session_dir/session.json`。起動時に `cleanup_old_date_dirs(logs_root, cfg.logs.keep)` |
| `init_timing_log`（L271） | `TIMING_LOG_PATH=log_session_dir/timing.csv`（live時）。replay時は従来どおりでも可 |
| `count.txt`（L660、CWD直書き） | レガシー。`log_session_dir/count.txt` に寄せる（or 廃止。要判断・軽微） |
| 写真（L189, `ENABLE_PHOTO_CAPTURE`） | 既定OFF（`cfg.photo.enable=false`）。コードはそのまま残す |
| `session.json` | `date_folders`/`keep` などの実値を引き続き記録 |

`push()` / `_run()` / `_frames.csv` まわりは変更不要（csvは各mp4の隣なので自動でセッションフォルダ内）。

---

## 6. 空き容量ガードとの関係
- 既存 `min_free_gb`（空き容量がこれを切ったら録画停止）は残す。
- ログのローテーションが古い日を消すので、ログ保存先は枯れにくい。録画は既定削除しないので、**容量は録画が主因**。§8の見積りで保存先を確認。

---

## 7. 再生（⑥ / `--replay`）への影響
- `run_replay` はパス指定、`load_frame_times` はmp4パスから `_frames.csv` を導出 → **案Aの深いパスでもそのまま動く**（コード変更不要）。
- globの例を更新: `recordings/*/*/rec_*.mp4`（date/time の2階層）。

---

## 8. 容量の見積り・注意
- mp4v・720pでざっくり **~112MB/5分セグメント ≈ 1.35GB/時**（※実機で1セグメントの実サイズを測って補正）。
- 録画は既定で消さないので、**開発中は保存先の空きを定期的に見る**こと（または `recording.keep` に上限を設定）。
- ログは軽い（CSV/JSON）ので7日ローリングで十分小さい。

---

## 9. config（この機能の実装時に `config/schema.py` へ追加。`config_spec.md` §6.2）

- `[recording]`: `enable`（開発ON/本番OFF） / `date_folders` / `keep`（既定 **0＝削除しない**） / `segment_sec` / `min_free_gb` / `queue_size`
- `[logs]`（新設）: `date_folders` / `keep`（既定 **7**）
- `[photo]`: `enable` 既定 **false**（不要方針）

---

## 10. 決定事項（2026-12-03 清水確認ずみ）
- ✅ 構造は**案A**（日付フォルダ＋セッション時刻サブフォルダ、短いファイル名）。
- ✅ 保持は**2系統**（ログ=7日ローリング／録画=既定削除しない＋個数上限可）。
- ✅ **写真は不要**（既定OFF。動画で代替）。

---

## 11. 優先度
⑤に続く本命。⑥⑦より先でよい。
