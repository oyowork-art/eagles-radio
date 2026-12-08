# eagles-radio

Raspberry Pi と Bluetooth スピーカーで作る、**スピーカーの電源を入れるだけでネットラジオが流れる箱**です。
もともとは、楽天イーグルスの実況（Rakuten.FM TOHOKU）を、お風呂でボタンひとつで聴くために作りました。

- スピーカーの電源を入れる → 自動でつながって、数秒で流れる
- スピーカーの再生ボタン → 止める／また流す（1分以内ならすぐ続きから。1分たつと配信も止める）
- 本体の電源を抜くときは、先に設定画面のいちばん下の「電源を切る」を押し、ランプが消えてから抜く（いきなり抜くと、SD の中の設定がこわれることがある）
- スピーカーの電源を切る → 止まって、次につながるまで待つ（スピーカーを切っている間は配信を受けない）
- スマホやパソコンの設定画面（`http://<ホスト名>.local:8080`）で、局の切り替え・番組名と曲名・スピーカーの切り替えとペアリング・電波の強さ・電池の残り（機種による）

作り方と、このコマンドの中で何をしているかは、note の記事に書いています。

## 入れ方

1. Raspberry Pi Imager で **Raspberry Pi OS Lite** を microSD に書く（ホスト名・Wi-Fi・ユーザー・SSH を設定）
2. SSH で入って、次の1行を打つ

```
curl -sL https://raw.githubusercontent.com/oyowork-art/eagles-radio/main/setup.sh | bash
```

電池の残り（スピーカーが知らせてくる機種だけ）も一緒に見られるようになります。いらないときは:

```
curl -sL https://raw.githubusercontent.com/oyowork-art/eagles-radio/main/setup.sh | bash -s -- --no-battery
```

3. 設定画面を開いて、配信の URL を入れ、スピーカーをペアリングする

## 古いパソコンで動かすとき（ラズパイの代わり）

使わなくなったパソコンに **Debian 13（画面なし）** を入れれば、ラズパイと同じ1行で動きます。

- Debian は「netinst」でよい。**パソコンの CPU に合う物**をえらぶ（setup.sh は CPU を問いません）
  - 64ビットのパソコン（だいたい2008年ごろより新しい物）→ `amd64`（**Intel の CPU でもこれ**。名前は AMD でも、64ビットのふつうのパソコン全部用）
  - 32ビットしか動かない古いパソコン → Debian 13 には入れる物がありません。Debian 12 の `i386` なら入りますが、試していません
  - ラズパイ以外の小さなボード（ARM）→ そのボード向けの Debian（`arm64` など）
- root のパスワードは空にする（ふだんのユーザーが sudo を使えるようになる）。ソフトの選択はデスクトップを外して「SSH サーバ」「標準システムユーティリティ」だけ
- Debian の最小構成には curl がないので、1行は次でも打てます

```
wget -qO- https://raw.githubusercontent.com/oyowork-art/eagles-radio/main/setup.sh | bash
```

- ノートパソコンは、ふたを閉じても眠らないように setup.sh が設定します

Intel・Realtek・Atheros の部品ならたいていそのまま動きます。**Broadcom の部品**だと、次の手直しが要ることがあります（setup.sh ではやりません。部品によって要る・要らないが違い、途中で通信が切れることもあるため）。
部品は `lsusb`（Bluetooth）と `lspci -nn | grep -i net`（Wi-Fi）で分かります。

### スピーカーが1台も見つからない（Bluetooth が Broadcom BCM20702 など）

`sudo dmesg | grep -i bluetooth` に `Opcode 0x0402 failed` が出ていたら、ファームウェアが足りません。
[winterheart/broadcom-bt-firmware](https://github.com/winterheart/broadcom-bt-firmware) から、`lsusb` の番号（例: `0a5c:21f3`）に合う `.hcd` を置きます。

```
sudo mkdir -p /lib/firmware/brcm
sudo curl -fsSL -o /lib/firmware/brcm/BCM20702A1-0a5c-21f3.hcd https://github.com/winterheart/broadcom-bt-firmware/raw/master/brcm/BCM20702A1-0a5c-21f3.hcd
sudo modprobe -r btusb; sudo modprobe btusb
sudo systemctl restart bluetooth bluealsa
```

### Wi-Fi が Broadcom（BCM4322x など、ドライバが b43）

Debian が最初に使う b43 では、**2.4GHz の Wi-Fi につないでいる間、Bluetooth のスピーカーが見つからない**ことがあります（Wi-Fi と Bluetooth が同じ部品で、電波を譲り合えない）。5GHz も「つながった」と出るのに通信できないことがあります。

Broadcom 公式のドライバ（wl）に替えて、Wi-Fi を **5GHz** にすると直ります（Bluetooth は 2.4GHz なのでぶつからない）。**LAN ケーブルをつないだ状態で**やってください。

1. `/etc/apt/sources.list` の各行の `non-free-firmware` の前に `non-free` を足す
2. 次を打って、再起動する（入れ替えただけでは効かず、再起動が要ります）

```
sudo nmcli radio wifi off
sudo apt update
sudo apt install linux-headers-$(uname -r) broadcom-sta-dkms
sudo reboot
```

3. Wi-Fi につなぐ（`sudo nmtui`）。前に b43 でつないでいた設定があるなら、名前が変わるので直す（`ip link` で新しい名前を見る。例: `wlp2s0`）

```
sudo nmcli connection modify "<Wi-Fi の名前>" connection.interface-name wlp2s0
sudo nmcli connection modify "<Wi-Fi の名前>" 802-11-wireless.band a
sudo nmcli connection up "<Wi-Fi の名前>"
```

`band a` が 5GHz に固定する設定です。ルーターが 5GHz を出していないときは、LAN ケーブルで使うか、USB の Bluetooth アダプタを挿すのが近道です。

### LAN ケーブルを抜くと、Wi-Fi なのに流れない

Debian のインストーラーは LAN を別の仕組み（`/etc/network/interfaces`）で管理していて、LAN を抜くと名前の引き方（DNS）の設定まで消えます。LAN の行を消して、Wi-Fi と同じ NetworkManager に任せます（`enp3s0` は `ip link` で見た LAN の名前に合わせる）。

```
sudo sed -i '/enp3s0/d' /etc/network/interfaces
sudo reboot
```

## 試した物

- Raspberry Pi Zero W ＋ Raspberry Pi OS Lite（32-bit, trixie）
- Lenovo ThinkPad Edge E135 ＋ Debian 13（画面なし）。上の Broadcom の手直しをすべてして、Wi-Fi（5GHz）だけで動いた
- スピーカー: CIO Portable Bath Speaker、Anker SoundCore 2、VTIN Q1
- 電池の残りが出た: SoundCore 2、VTIN Q1（CIO は出ない）

## 注意

- 配信の URL は入っていません。各局の公式ページから探して、設定画面で入れてください。局ごとの使い方の決まりを守って、個人で聴く範囲で使ってください
- ログインが必要な配信（radiko など）は流せません
- 本体に音量ボタンがないスピーカーは、音量を下げられないので使いにくいです
- Zero W は CPU が1つなので、設定画面を開いている間は音が途切れることがあります
- 個人で作った物で、球団・放送局とは関係ありません

## ファイル

| ファイル | 中身 |
|---|---|
| `setup.sh` | 1行で入れるためのスクリプト |
| `eagles_radio.py` | 本体（再生・スピーカーのボタン・設定画面） |
| `eagles-radio.service` | 電源を入れたら自動で動かす設定（systemd） |
## ライセンス

MIT（自由に使ってかまいません。ただし、何が起きても保証はしません）
