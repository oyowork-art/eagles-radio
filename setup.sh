#!/bin/bash
# イーグルスラジオを1行で入れる
#   curl -sL https://raw.githubusercontent.com/oyowork-art/eagles-radio/main/setup.sh | bash
# 電池の残りの表示（bluez-alsa のハンズフリー）も一緒に入る。いらないときは最後に --no-battery を付ける
#   curl -sL https://raw.githubusercontent.com/oyowork-art/eagles-radio/main/setup.sh | bash -s -- --no-battery
#
# Raspberry Pi OS Lite（trixie）に、Raspberry Pi Imager で書き込み、SSH で入ったあとに打つ。
# 古いパソコンに Debian 13（画面なし）を入れた物でも動く。curl がないときは:
#   wget -qO- https://raw.githubusercontent.com/oyowork-art/eagles-radio/main/setup.sh | bash
# やっていることは、note の記事の手順と同じ。
set -euo pipefail

REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/oyowork-art/eagles-radio/main}"
APP_DIR=/opt/eagles-radio
BATTERY=yes
case "${1:-}" in --no-battery*) BATTERY=no ;; esac

say() { printf '\n\033[1;31m==>\033[0m %s\n' "$1"; }

# 「curl … | bash」で途中のコマンドが残りの文を読んでしまわないよう、全部を main にまとめてから動かす
main() {
if [ "$(id -u)" -eq 0 ]; then
  echo "root ではなく、ふだんのユーザーで打ってください（途中で sudo のパスワードを聞きます）"; exit 1
fi

say "1/6 ソフトを入れる（Zero W だと数分〜10分ほど。途中でもう一度パスワードを聞かれることがあります）"
sudo apt-get update
# --no-install-recommends: 「おすすめ」（画面や動画のための部品）は入れない。ラジオには要らない
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends bluez bluez-alsa-utils libasound2-plugin-bluez mpv python3-evdev \
  curl avahi-daemon rfkill
# curl・avahi-daemon（「名前.local」で開ける仕組み）・rfkill はラズパイには最初から入っている。パソコンの Debian 用

say "2/6 スピーカーのボタンを受け取る仕組み（uinput）を有効にする"
grep -qx uinput /etc/modules || echo uinput | sudo tee -a /etc/modules >/dev/null
sudo modprobe uinput

say "3/6 Bluetooth のブロックを外す（Lite は最初ブロックされている）"
sudo rfkill unblock bluetooth

# ふたを閉じても眠らないようにする（ノートパソコンのときだけ）
if ls /proc/acpi/button/lid/* >/dev/null 2>&1; then
  sudo mkdir -p /etc/systemd/logind.conf.d
  printf '[Login]\nHandleLidSwitch=ignore\nHandleLidSwitchExternalPower=ignore\nHandleLidSwitchDocked=ignore\n' \
    | sudo tee /etc/systemd/logind.conf.d/eagles-radio.conf >/dev/null
  sudo systemctl kill -s HUP systemd-logind
fi

say "4/6 プログラムを置く（$APP_DIR）"
sudo mkdir -p "$APP_DIR"
sudo chown "$(id -un):$(id -gn)" "$APP_DIR"
curl -fsSL "$REPO_RAW/eagles_radio.py" -o "$APP_DIR/eagles_radio.py"

say "5/6 電源を入れたら自動で動くようにする"
curl -fsSL "$REPO_RAW/eagles-radio.service" | sudo tee /etc/systemd/system/eagles-radio.service >/dev/null

if [ "$BATTERY" = yes ]; then
  say "電池の残りを見られるようにする（ハンズフリーを有効に。出るかはスピーカーしだい）"
  sudo mkdir -p /etc/systemd/system/bluealsa.service.d
  printf '[Service]\nExecStart=\nExecStart=/usr/bin/bluealsa -S -p a2dp-source -p a2dp-sink -p hfp-ag\n' \
    | sudo tee /etc/systemd/system/bluealsa.service.d/battery.conf >/dev/null
fi

sudo systemctl daemon-reload
[ "$BATTERY" = yes ] && sudo systemctl restart bluealsa
sudo systemctl enable --now eagles-radio

say "6/6 できました"
cat <<EOF

  スマホやパソコンで、次を開いてください（家の Wi-Fi の中から）
    http://$(hostname).local:8080

  1. 「放送局の設定」→「Rakuten.FM TOHOKU」の「編集」で配信の URL を入れて「保存」
     （URL の探し方は note の記事に書いてあります。ほかの局は「局を足す」から）
  2. 「＋ スピーカーを足す」→ スピーカーをペアリングモードにして「ペアリング」
  3. スピーカーの電源を入れ直すと、自動で流れます

  動きを見るとき:  journalctl -u eagles-radio -f
EOF
}

main "$@" </dev/null
