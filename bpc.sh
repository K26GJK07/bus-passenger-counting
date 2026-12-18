#!/usr/bin/env bash
# バス乗降客カウンター 操作スクリプト
#   ./bpc.sh start    起動
#   ./bpc.sh stop     停止
#   ./bpc.sh restart  再起動（プログラムを書き換えた後など）
#   ./bpc.sh status   状態確認（動作中か・URL・直近の検出速度）
#   ./bpc.sh logs     ログを流し続ける（Ctrl+C で表示終了。アプリは止まりません）
#   ./bpc.sh events   乗降記録（data/events.csv）の最新20件

APP_DIR="$HOME/ArduinoApps/bus-passenger-counting"
APP_ID="user:bus-passenger-counting"
IP="$(hostname -I | tr ' ' '\n' | grep -vE '^(172\.1[78]\.|$)' | head -1)"

app_status() {
  arduino-app-cli app ps --all 2>/dev/null | awk -v id="$APP_ID" '$1==id {print $2}'
}

show_urls() {
  echo "  映像（検出枠つき）: http://${IP}:4912/"
  echo "  カウント画面      : http://${IP}:7000/"
}

case "$1" in
  start)
    if [ "$(app_status)" = "running" ]; then
      echo "すでに起動しています。"
    else
      echo "起動しています…（初回は数分かかることがあります）"
      arduino-app-cli app start "$APP_DIR" || { echo "起動に失敗しました。'$0 logs' で確認してください。"; exit 1; }
      echo "起動しました。"
    fi
    show_urls
    ;;
  stop)
    if [ "$(app_status)" != "running" ]; then
      echo "動いていません。"
    else
      echo "停止しています…"
      arduino-app-cli app stop "$APP_DIR" && echo "停止しました。"
    fi
    ;;
  restart)
    echo "再起動しています…"
    arduino-app-cli app restart "$APP_DIR" && echo "再起動しました。" && show_urls
    ;;
  status)
    st="$(app_status)"
    case "$st" in
      running)  label="動作中" ;;
      starting) label="起動中" ;;
      stopping) label="停止処理中" ;;
      failed)   label="エラーで停止（'$0 logs' で確認してください）" ;;
      *)        label="停止中" ;;
    esac
    echo "状態: $label"
    if [ "$st" = "running" ]; then
      show_urls
      last="$(arduino-app-cli app logs "$APP_DIR" --tail 300 2>/dev/null | grep -E 'detector callbacks|boarded|alighted' | tail -3)"
      if [ -n "$last" ]; then
        echo "直近のログ:"
        echo "$last" | sed 's/^\[main\] /  /'
      fi
    fi
    ;;
  logs)
    arduino-app-cli app logs "$APP_DIR" --follow
    ;;
  events)
    f="$APP_DIR/data/events.csv"
    if [ -f "$f" ]; then
      head -1 "$f"; tail -n +2 "$f" | tail -20
    else
      echo "まだ乗降記録はありません。"
    fi
    ;;
  *)
    echo "使い方: $0 {start|stop|restart|status|logs|events}"
    exit 1
    ;;
esac
