# eagles-radio

Raspberry Pi と Bluetooth スピーカーで作る、**スピーカーの電源を入れるだけでネットラジオが流れる箱**です。
もともとは、楽天イーグルスの実況（Rakuten.FM TOHOKU）を、お風呂でボタンひとつで聴くために作りました。

- スピーカーの電源を入れる → 自動でつながって、数秒で流れる
- スピーカーの再生ボタン → 止める／また流す
- スピーカーの電源を切る → 止まって、次につながるまで待つ（スピーカーを切っている間は配信を受けない）
- スマホやパソコンの設定画面（`http://<ホスト名>.local:8080`）で、局の切り替え・番組名と曲名・スピーカーの切り替えとペアリング・電波の強さ・電池の残り（機種による）

作り方と、このコマンドの中で何をしているかは、note の記事に書いています。

## 入れ方

1. Raspberry Pi Imager で **Raspberry Pi OS Lite** を microSD に書く（ホスト名・Wi-Fi・ユーザー・SSH を設定）
2. SSH で入って、次の1行を打つ

```
curl -sL https://raw.githubusercontent.com/oyowork-art/eagles-radio/main/setup.sh | bash
```

電池の残りも見たいとき（bluez-alsa のハンズフリーを有効にします。やらなくても動きます）:

```
curl -sL https://raw.githubusercontent.com/oyowork-art/eagles-radio/main/setup.sh | bash -s -- --battery
```

3. 設定画面を開いて、配信の URL を入れ、スピーカーをペアリングする

## 試した物

- Raspberry Pi Zero W ＋ Raspberry Pi OS Lite（32-bit, trixie）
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
