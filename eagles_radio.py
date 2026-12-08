#!/usr/bin/env python3
"""イーグルス専用ラジオ（設定画面つき）
Bluetooth スピーカーの電源を入れると、つながってネットラジオが流れる。
再生ボタンで止める／また流す。電源を切ると止めて、次につながるまで待つ。
スマホやパソコンで http://eagles-radio.local:8080 を開くと設定画面が出る
（放送局の切り替え・番組名と曲名・スピーカーのつなぎ替え）。

使い方: eagles_radio.py <スピーカーの MAC アドレス> [2台目の MAC アドレス ...]
設定は config.json（このファイルと同じ場所）に保存する。
"""
import datetime
import ipaddress
import json
import os
import re
import select
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import evdev
from evdev import ecodes

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "config.json")
MPV_SOCK = "/run/eagles-radio-mpv.sock"
WEB_PORT = 8080
# つながってから自動で再生するまでの秒数。配信を開くのに約3秒かかり、その間に
# 音の通り道ができるので、待たずに始める（2026-12-08 3秒→0秒。鳴るまでが約3秒早くなる）
AUTO_PLAY_DELAY = 0

# 最初の放送局（config.json がないときだけ使う）。URL は公式ページから探して入れる
DEFAULT_STATION = {
    "id": "rakuten",
    "name": "Rakuten.FM TOHOKU",
    "url": "ここに探したURLを入れる",
    "timetable": "rakutenfm",
}
# Rakuten.FM の番組表は作者の家だけで使う機能。config.json に "rakutenfm_timetable_url" が
# 入っているときだけ、番組名と今日の番組表を出す（入っていなければ何も出ない）

# スピーカーによって送ってくるキーが違うので、どれでも「切り替え」にする
PLAY_KEYS = {ecodes.KEY_PLAYCD, ecodes.KEY_PAUSECD, ecodes.KEY_PLAYPAUSE,
             ecodes.KEY_PLAY, ecodes.KEY_PAUSE}

lock = threading.RLock()
player = None       # 再生中の mpv
want_play = False   # ユーザーが「再生」にしているか
connected = None    # つながっているスピーカーの入力デバイス名
last_press = 0.0
cfg = {}


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ---------- 設定 ----------

def load_config():
    global cfg
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {"stations": [DEFAULT_STATION], "current": DEFAULT_STATION["id"],
               "speakers": []}
    for mac in sys.argv[1:]:  # service に書いた MAC も覚えておく
        if mac.upper() not in [m.upper() for m in cfg["speakers"]]:
            cfg["speakers"].append(mac.upper())
    save_config()


def save_config():
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    try:  # 手で直せるよう、置き場所の持ち主のファイルにしておく
        st = os.stat(HERE)
        os.chown(tmp, st.st_uid, st.st_gid)
    except OSError:
        pass
    os.replace(tmp, CONFIG)


def current_station():
    for s in cfg["stations"]:
        if s["id"] == cfg.get("current"):
            return s
    return cfg["stations"][0] if cfg["stations"] else None


# ---------- 再生 ----------

def start():
    global player
    with lock:
        if player and player.poll() is None:
            return
        st = current_station()
        if not st:
            return
        if not re.match(r"https?://", st.get("url", "")):
            if not getattr(start, "warned", False):
                log("配信の URL がまだ入っていません。設定画面の「放送局の設定」で入れてください")
                start.warned = True
            return
        start.warned = False
        log(f"再生: {st['name']}")
        player = subprocess.Popen([
            "mpv", "--no-video", "--no-terminal", "--ytdl=no",
            "--audio-device=alsa/bluealsa:PROFILE=a2dp",  # 音楽用の通り道だけを使う
            "--cache=yes", "--cache-secs=15", "--network-timeout=15",
            # 流し始めにためが無く、Wi-Fi が遅いと最初の1〜2分ブツブツ切れた（2026-12-06）
            # → 5秒ためてから鳴らす（取り始める位置は今までどおりなので、遅れは増えない）
            "--cache-pause-initial=yes", "--cache-pause-wait=5",
            "--audio-buffer=1",  # 音の出口に1秒ためて、途切れにくくする
            "--input-ipc-server=" + MPV_SOCK,
            st["url"],
        ], preexec_fn=lambda: os.nice(-5))  # 音を優先する


def stop():
    global player, paused_at
    with lock:
        if player and player.poll() is None:
            log("停止")
            player.terminate()
            try:
                player.wait(5)
            except subprocess.TimeoutExpired:
                player.kill()
        player = None
        paused_at = 0.0


# ▶ で止めたときは、すぐには配信を切らずに一時停止にしておく。開き直すと鳴るまで
# 7〜11秒かかったので（2026-12-08）、HOLD_SECS 以内に ▶ を押せばすぐ続きが鳴る。
# 止めている間も配信は読み続け、再開のときに読んだぶんをとばすので、遅れは増えない。
# HOLD_SECS たったら配信も止める（止めっぱなしで受け続けないように）
HOLD_SECS = 60
paused_at = 0.0     # 一時停止にした時刻（0 なら一時停止ではない）


def pause():
    global paused_at
    with lock:
        if not (player and player.poll() is None):
            return
        if (mpv_cmd("set_property", "cache-secs", HOLD_SECS + 15) is None
                or mpv_cmd("set_property", "pause", True) is None):
            stop()
            return
        paused_at = time.time()
        log(f"一時停止（{HOLD_SECS}秒たったら配信も止める）")


def resume():
    """一時停止からすぐ再開する。できなければ False"""
    global paused_at
    with lock:
        if not (paused_at and player and player.poll() is None):
            return False
        paused_at = 0.0
        if mpv_cmd("set_property", "pause", False) is None:
            stop()
            return False
        mpv_cmd("set_property", "cache-secs", 15)
        # 止めている間に読んだぶんをとばして、元の遅れに戻す（5秒はためておく）
        ahead = mpv_get("demuxer-cache-duration") or 0
        if ahead > 5:
            mpv_cmd("seek", round(ahead - 5, 1), "relative")
        log("再開")
        return True


def set_play(on, hold=False):
    global want_play
    with lock:
        want_play = on
        if on:
            if not resume():
                start()  # 流れていなければ開く（流れているときは何もしない）
        elif hold:
            pause()
        else:
            stop()


def power_off():
    """設定画面の「電源を切る」。ラジオを止めてから本体を止める。
    いきなり電源を抜くと SD の中身がこわれることがあった（2026-12-08 Wi-Fi の設定が消えた）"""
    log("電源を切る（設定画面から）")
    set_play(False)
    time.sleep(2)  # 画面への答えが届くのを待つ
    subprocess.run(["systemctl", "poweroff"])


def toggle():
    global last_press
    now = time.time()
    if now - last_press < 1.0:  # 1回押しで2回届くスピーカー対策
        return
    last_press = now
    set_play(not want_play, hold=True)


def mpv_cmd(*args):
    """再生中の mpv に命令を送る。答え（dict）を返す。うまくいかなければ None"""
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(1)
            s.connect(MPV_SOCK)
            s.sendall(json.dumps({"command": list(args)}).encode() + b"\n")
            buf = b""
            while True:
                while b"\n" not in buf:
                    chunk = s.recv(4096)
                    if not chunk:
                        return None
                    buf += chunk
                line, buf = buf.split(b"\n", 1)
                ans = json.loads(line)
                if "error" in ans:  # 答えの前に届く知らせ（event）は読みとばす
                    return ans if ans["error"] == "success" else None
    except (OSError, ValueError):
        return None


def mpv_get(prop):
    """再生中の mpv に聞く（曲名など）。答えがなければ None"""
    ans = mpv_cmd("get_property", prop)
    return ans.get("data") if ans else None


# ---------- 番組表（Rakuten.FM TOHOKU） ----------

_tt = {"at": 0, "data": None}


def program_now(kind):
    if kind != "rakutenfm":
        return None
    if time.time() - _tt["at"] > 3600:  # 1時間に1回だけ読む
        _tt["at"] = time.time()
        try:
            url = cfg.get("rakutenfm_timetable_url", "")
            if not url.startswith("http"):
                return None
            raw = urllib.request.urlopen(url, timeout=10).read().decode("utf-8-sig")
            s = raw[raw.index("(") + 1:raw.rindex(")")].replace("　", " ")
            _tt["data"] = json.loads(re.sub(r",\s*([}\]])", r"\1", s))
        except Exception as e:
            log(f"番組表を読めなかった: {e}")
    for e in timetable_today(kind) or []:
        if e["now"]:
            return e["title"]
    return None


def timetable_today(kind):
    """今日の番組表。放送の1日は 1:00〜翌1:00（番組表は 25:00 まで書いてある）"""
    d = _tt["data"] if kind == "rakutenfm" else None
    if not d:
        return None
    days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
    now = datetime.datetime.now()
    hhmm = now.hour * 100 + now.minute
    day = days[now.weekday()]
    if hhmm < 100:  # 1時より前は、前の日の 24〜25時
        day, hhmm = days[now.weekday() - 1], hhmm + 2400

    def hm(v):
        v = int(v)
        h, m = divmod(v, 100)
        return (f"翌{h - 24}:{m:02d}" if h >= 24 else f"{h}:{m:02d}")
    return [{"start": hm(e["start"]), "end": hm(e["end"]),
             "title": e["title"].strip().strip("[]"),
             "now": int(e["start"]) <= hhmm < int(e["end"])} for e in d.get(day, [])]


# ---------- Bluetooth ----------

def low():
    """画面のための調べ物は、音より後回しにする（Zero W は CPU が1つ）"""
    os.nice(15)


def bt(*args, timeout=15):
    try:
        r = subprocess.run(["bluetoothctl", *args], capture_output=True,
                           text=True, timeout=timeout, preexec_fn=low)
        return r.stdout
    except subprocess.TimeoutExpired:
        return ""


def bt_devices(which=None):
    out = bt("devices", which) if which else bt("devices")
    res = []
    for line in out.splitlines():
        m = re.match(r"Device ([0-9A-F:]{17}) (.*)", line.strip())
        if m:
            res.append({"mac": m.group(1), "name": m.group(2)})
    return res


def rssi(mac):
    """BR/EDR の RSSI は「ちょうどよい範囲」からの差。0 がよい、マイナスほど弱い"""
    try:
        out = subprocess.run(["hcitool", "rssi", mac], capture_output=True,
                             text=True, timeout=5, preexec_fn=low).stdout
        m = re.search(r"(-?\d+)", out)
        return int(m.group(1)) if m else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def busprop(path, iface, *props):
    try:
        out = subprocess.run(["busctl", "get-property", "org.bluez", path, iface, *props],
                             capture_output=True, text=True, timeout=5, preexec_fn=low).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    vals = []
    for line in out.splitlines():
        t, _, v = line.partition(" ")
        vals.append(v.strip('"') if t == "s" else v == "true" if t == "b" else int(v) if t == "y" else v)
    return vals if len(vals) == len(props) else None


def battery(mac):
    """スピーカーの電池の残り（%）。届かない機種は None
    ハンズフリーのつなぎ方（bluealsa の hfp-ag）で、スピーカーが知らせてきたときだけ取れる"""
    v = busprop("/org/bluez/hci0/dev_" + mac.replace(":", "_"), "org.bluez.Battery1", "Percentage")
    return v[0] if v else None


# スピーカーの様子は、画面が開いている間だけ、10秒に1回まとめて調べる
# （画面を開いている人が何人いても、調べるのは1回）
btinfo = {"until": 0, "at": 0, "now": False, "speaker": None, "paired": [], "tree_at": 0, "macs": []}


def bt_refresh():
    if time.time() - btinfo["tree_at"] > 60 or btinfo["now"]:
        try:
            out = subprocess.run(["busctl", "tree", "--list", "org.bluez"], capture_output=True,
                                 text=True, timeout=10, preexec_fn=low).stdout
            btinfo["macs"] = [l.rsplit("dev_", 1)[1].replace("_", ":") for l in out.split()
                              if re.fullmatch(r"/org/bluez/hci0/dev_[0-9A-F_]{17}", l)]
            btinfo["tree_at"] = time.time()
        except (OSError, subprocess.TimeoutExpired):
            pass
    macs = list(dict.fromkeys(btinfo["macs"] + cfg["speakers"]))
    paired, spk = [], None
    for mac in macs:
        v = busprop("/org/bluez/hci0/dev_" + mac.replace(":", "_"), "org.bluez.Device1",
                    "Paired", "Connected", "Alias")
        if not v or not v[0]:
            continue
        paired.append({"mac": mac, "name": v[2]})
        if v[1] and not spk:
            spk = {"mac": mac, "name": v[2], "rssi": rssi(mac), "battery": battery(mac)}
    btinfo.update(paired=paired, speaker=spk, at=time.time(), now=False)


def bt_watch():
    while True:
        if time.time() < btinfo["until"] and (btinfo["now"] or time.time() - btinfo["at"] >= 10):
            try:
                bt_refresh()
            except Exception as e:
                log(f"スピーカーの様子を調べられなかった: {e}")
        time.sleep(1)


class BtSession:
    """bluetoothctl を対話で動かす（探す → ペアリングは scan on のまま行う）"""

    def __init__(self):
        self.p = subprocess.Popen(["bluetoothctl"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  text=True, bufsize=1)
        self.lines = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.p.stdout:
            self.lines.append(re.sub(r"\x1b\[[0-9;]*m|\r", "", line))

    def send(self, cmd):
        self.p.stdin.write(cmd + "\n")
        self.p.stdin.flush()

    def wait_for(self, pattern, timeout):
        end = time.time() + timeout
        while time.time() < end:
            if any(re.search(pattern, l) for l in self.lines):
                return True
            time.sleep(0.3)
        return False

    def close(self):
        try:
            self.send("scan off")
            self.send("quit")
            self.p.wait(5)
        except Exception:
            self.p.kill()


scan = {"running": False, "found": {}, "msg": ""}


def bt_scan():
    if scan["running"]:
        return
    scan.update(running=True, found={}, msg="探しています（15秒）")
    s = BtSession()
    try:
        s.send("power on")
        s.send("scan on")
        end = time.time() + 15
        while time.time() < end:
            for l in list(s.lines):
                m = re.search(r"\[NEW\] Device ([0-9A-F:]{17}) (.+)", l)
                if m and m.group(2).replace("-", ":") != m.group(1):
                    scan["found"][m.group(1)] = m.group(2).strip()
            time.sleep(0.5)
    finally:
        s.close()
        scan.update(running=False, msg=f"{len(scan['found'])} 台見つかりました")


def bt_pair(mac):
    """スキャンしたまま pair → trust → connect。scan off は最後"""
    scan.update(running=True, msg=f"{mac} とペアリングしています")
    s = BtSession()
    ok = False
    try:
        s.send("power on")
        s.send("agent NoInputNoOutput")
        s.send("default-agent")
        s.send("scan on")
        if not s.wait_for(mac, 30):
            scan["msg"] = "見つかりませんでした。スピーカーをペアリングモードにしてください"
            return
        s.send(f"pair {mac}")
        s.wait_for(r"Pairing successful|Failed to pair|AlreadyExists", 25)
        s.send(f"trust {mac}")
        time.sleep(1)
        s.send(f"connect {mac}")
        ok = s.wait_for(r"Connection successful", 20)
        scan["msg"] = "つながりました" if ok else "つなげませんでした。もう一度試してください"
    finally:
        s.close()
        scan["running"] = False
    if ok:
        with lock:
            cfg["speakers"] = [mac] + [m for m in cfg["speakers"] if m != mac]
            save_config()


def bt_switch(mac):
    """ほかのスピーカーを切ってから、選んだスピーカーにつなぐ"""
    scan.update(running=True, msg="スピーカーを切り替えています")
    try:
        with lock:
            cfg["speakers"] = [mac] + [m for m in cfg["speakers"] if m != mac]
            save_config()
        for d in bt_devices("Connected"):
            if d["mac"] != mac:
                bt("disconnect", d["mac"])
        time.sleep(2)
        ok = "Connection successful" in bt("connect", mac, timeout=25)
        scan["msg"] = ("切り替えました" if ok else
                       "つなげませんでした。スピーカーの電源が入っているか確かめてください")
    finally:
        scan["running"] = False


def bt_remove(mac):
    bt("disconnect", mac)
    bt("remove", mac)
    with lock:
        cfg["speakers"] = [m for m in cfg["speakers"] if m != mac]
        save_config()


# ---------- 設定画面 ----------

def status():
    st = current_station() or {}
    playing = bool(player and player.poll() is None and not paused_at)
    title = None
    if playing:
        meta = mpv_get("metadata") or {}
        title = meta.get("icy-title") or meta.get("StreamTitle")
    btinfo["until"] = time.time() + 30  # 画面が開いている間だけ調べる
    if not btinfo["at"]:
        bt_refresh()
    spk = btinfo["speaker"]
    paired = btinfo["paired"]
    known = [p["mac"] for p in paired]
    # 登録が消えていても、設定に覚えているスピーカーは「もう一度ペアリング」で出す
    names = cfg.setdefault("names", {})
    if any(names.get(p["mac"]) != p["name"] for p in paired):
        with lock:
            names.update({p["mac"]: p["name"] for p in paired})
            save_config()
    lost = [{"mac": m, "name": names.get(m, m)} for m in cfg["speakers"] if m not in known]
    return {
        "playing": playing, "want_play": want_play,
        "station": {"id": st.get("id"), "name": st.get("name"), "url": st.get("url")},
        "need_url": not re.match(r"https?://", st.get("url", "")),
        "program": program_now(st.get("timetable")),
        "timetable": timetable_today(st.get("timetable")),
        "title": title,
        "speaker": spk,
        "stations": [{"id": s["id"], "name": s["name"], "url": s["url"],
                      "timetable": s.get("timetable")} for s in cfg["stations"]],
        "paired": paired, "lost": lost,
        "scan": {"running": scan["running"], "msg": scan["msg"],
                 "found": [{"mac": m, "name": n} for m, n in scan["found"].items()
                           if m not in [p["mac"] for p in paired]]},
    }


class Web(BaseHTTPRequestHandler):
    def _ok_client(self):
        ip = ipaddress.ip_address(self.client_address[0])
        return ip.is_private or ip.is_loopback  # 家の中からだけ

    def _send(self, code, body, ctype):
        b = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(b)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def do_GET(self):
        if not self._ok_client():
            return self._send(403, "forbidden", "text/plain")
        path = self.path.split("?")[0]
        if path == "/":
            return self._send(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/status":
            return self._json(200, status())
        self._send(404, "not found", "text/plain")

    def do_POST(self):
        # 別のサイトから押されないよう、画面の fetch が付ける印を確かめる
        if not self._ok_client() or self.headers.get("X-Radio") != "1":
            return self._send(403, "forbidden", "text/plain")
        n = int(self.headers.get("Content-Length") or 0)
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._json(400, {"error": "bad json"})
        p = self.path
        mac = str(req.get("mac", "")).upper()
        if mac and not re.fullmatch(r"[0-9A-F:]{17}", mac):
            return self._json(400, {"error": "MAC アドレスの形が違います"})
        if p == "/api/play":
            set_play(True)
        elif p == "/api/stop":
            set_play(False, hold=True)
        elif p == "/api/station":
            with lock:
                if not any(s["id"] == req.get("id") for s in cfg["stations"]):
                    return self._json(400, {"error": "その局はありません"})
                cfg["current"] = req["id"]
                save_config()
                if want_play:
                    stop()
                    start()
                elif paused_at:
                    stop()  # 一時停止中の前の局は捨てる（再開で前の局が鳴らないように）
        elif p == "/api/station/add":
            name, url = str(req.get("name", "")).strip(), str(req.get("url", "")).strip()
            if not name or not re.match(r"https?://", url):
                return self._json(400, {"error": "名前と http で始まる URL を入れてください"})
            with lock:
                new = {"id": uuid.uuid4().hex[:8], "name": name, "url": url}
                cfg["stations"].append(new)
                # 今の局の URL がまだ入っていなければ、足した局を選ぶ
                cur = current_station() or {}
                if not re.match(r"https?://", cur.get("url", "")):
                    cfg["current"] = new["id"]
                    if want_play:
                        start()
                save_config()
        elif p == "/api/station/edit":
            name, url = str(req.get("name", "")).strip(), str(req.get("url", "")).strip()
            if not name or not re.match(r"https?://", url):
                return self._json(400, {"error": "名前と http で始まる URL を入れてください"})
            with lock:
                st = next((x for x in cfg["stations"] if x["id"] == req.get("id")), None)
                if not st:
                    return self._json(400, {"error": "その局はありません"})
                url_changed = st["url"] != url
                st.update(name=name, url=url)
                save_config()
                # 流している局の URL を変えたら、新しい URL で流し直す
                if url_changed and st["id"] == cfg.get("current"):
                    if want_play:
                        stop()
                        start()
                    elif paused_at:
                        stop()
        elif p == "/api/station/delete":
            with lock:
                if len(cfg["stations"]) <= 1:
                    return self._json(400, {"error": "最後の1局は消せません"})
                cfg["stations"] = [s for s in cfg["stations"] if s["id"] != req.get("id")]
                if not any(s["id"] == cfg["current"] for s in cfg["stations"]):
                    cfg["current"] = cfg["stations"][0]["id"]
                save_config()
        elif p == "/api/bt/scan":
            threading.Thread(target=bt_scan, daemon=True).start()
        elif p == "/api/bt/pair" and mac:
            if scan["running"]:
                return self._json(409, {"error": "ほかの作業中です。少し待ってください"})
            threading.Thread(target=bt_pair, args=(mac,), daemon=True).start()
        elif p == "/api/bt/connect" and mac:
            if scan["running"]:
                return self._json(409, {"error": "ほかの作業中です。少し待ってください"})
            threading.Thread(target=bt_switch, args=(mac,), daemon=True).start()
        elif p == "/api/bt/remove" and mac:
            bt_remove(mac)
        elif p == "/api/poweroff":
            threading.Thread(target=power_off, daemon=True).start()
        else:
            return self._json(404, {"error": "not found"})
        btinfo["now"] = True  # 操作のあとは、すぐ調べ直す
        self._json(200, {"ok": True})

    def log_message(self, *a):
        pass


PAGE = r"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#6e0f22">
<title>Eagles Radio</title><style>
:root{--bg:#f4f1ec;--card:#fff;--fg:#17202f;--muted:#6b7280;--line:#e7e2da;--accent:#a3123a;--ok:#16a34a;--shadow:0 1px 2px #0000000d,0 8px 24px #0000000f}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#181b22;--fg:#eef0f4;--muted:#9aa3b2;--line:#262b35;--shadow:none}}
[hidden]{display:none!important}*{box-sizing:border-box}html,body{margin:0}body{font-family:"Hiragino Sans","Noto Sans JP",system-ui,sans-serif;background:var(--bg);color:var(--fg);-webkit-font-smoothing:antialiased}
main{max-width:560px;margin:0 auto;padding:max(16px,env(safe-area-inset-top)) 16px 96px}
header{display:flex;align-items:center;justify-content:space-between;margin:4px 2px 14px}
.brand{font-weight:800;letter-spacing:.14em;font-size:.8rem;color:var(--muted)}.brand b{color:var(--accent)}
.pill{font-size:.75rem;padding:4px 10px;border-radius:999px;background:var(--card);border:1px solid var(--line);color:var(--muted)}
.pill.live{color:#fff;background:var(--ok);border-color:var(--ok)}
.hero{position:relative;overflow:hidden;border-radius:24px;padding:22px 20px 20px;color:#fff;background:radial-gradient(120% 140% at 0% 0%,#c21d47 0%,#7a0f28 45%,#2a0710 100%);box-shadow:var(--shadow)}
.hero:after{content:"";position:absolute;right:-60px;top:-60px;width:200px;height:200px;border-radius:50%;background:radial-gradient(circle,#c9a22755,transparent 70%);pointer-events:none}
.label{font-size:.72rem;letter-spacing:.12em;opacity:.75;text-transform:uppercase}
.station{font-size:1.55rem;font-weight:800;margin:6px 0 12px;line-height:1.25}
.meta{display:grid;gap:8px}.chip{display:flex;gap:10px;align-items:baseline;background:#ffffff1a;border:1px solid #ffffff26;border-radius:14px;padding:9px 12px}
.chip span{font-size:.72rem;opacity:.75;min-width:2.6em}.chip b{font-weight:600}
.controls{display:flex;align-items:center;gap:16px;margin-top:18px}
.playbtn{width:64px;height:64px;border-radius:50%;border:0;background:#fff;color:#7a0f28;display:grid;place-items:center;cursor:pointer;box-shadow:0 6px 20px #0004;transition:transform .15s}
.playbtn:active{transform:scale(.94)}.playbtn svg{width:26px;height:26px}
.bars{display:flex;gap:3px;align-items:flex-end;height:22px}.bars i{width:4px;background:#fff;border-radius:2px;height:4px;opacity:.85}
.playing .bars i{animation:eq 1s infinite ease-in-out}.bars i:nth-child(2){animation-delay:.2s}.bars i:nth-child(3){animation-delay:.4s}.bars i:nth-child(4){animation-delay:.1s}
@keyframes eq{0%,100%{height:4px}50%{height:22px}}
.status{font-size:.85rem;opacity:.9}
.url{margin-top:14px;font-size:.7rem;opacity:.6;word-break:break-all}
h2{font-size:.8rem;letter-spacing:.1em;color:var(--muted);font-weight:700;margin:26px 4px 10px}
.list{display:grid;grid-template-columns:minmax(0,1fr);gap:10px}
.item{display:flex;align-items:center;gap:10px;background:var(--card);border:1.5px solid var(--line);border-radius:18px;padding:14px;box-shadow:var(--shadow);transition:border-color .2s}
.item.sel{border-color:var(--accent)}.item .grow{flex:1;min-width:0}.item .t{font-weight:700}.item .s{font-size:.75rem;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.item .s.wrap{white-space:normal}
.icon{width:40px;height:40px;border-radius:12px;display:grid;place-items:center;background:#a3123a1f;color:var(--accent);flex:none}.icon svg{width:20px;height:20px}
.btn{font:inherit;font-size:.85rem;font-weight:600;border-radius:999px;padding:8px 14px;border:0;cursor:pointer;background:var(--accent);color:#fff;white-space:nowrap}
.btn.ghost{background:transparent;color:var(--muted);border:1px solid var(--line)}.btn.wide{width:100%;padding:13px}.btn:disabled{opacity:.45}
.tag{font-size:.7rem;font-weight:700;color:var(--ok);white-space:nowrap}
.bat{display:inline-flex;align-items:center;gap:3px;margin-left:8px;font-size:.75rem;font-weight:700;color:var(--muted)}.bat svg{width:18px;height:11px}
.sig{display:inline-flex;gap:2px;align-items:flex-end;height:12px;margin-left:6px}.sig i{width:3px;border-radius:1px;background:var(--line)}.sig i.on{background:var(--ok)}
details.add{background:var(--card);border:1.5px dashed var(--line);border-radius:18px;padding:12px 14px;margin-top:10px}
details.add summary{cursor:pointer;font-weight:600;color:var(--accent);list-style:none}details.add summary::-webkit-details-marker{display:none}
input{font:inherit;width:100%;padding:12px;margin:8px 0 0;border:1px solid var(--line);border-radius:12px;background:var(--bg);color:var(--fg)}
.hint{font-size:.75rem;color:var(--muted);margin:8px 4px 0}
.toast{position:fixed;left:50%;bottom:max(20px,env(safe-area-inset-bottom));transform:translateX(-50%) translateY(140px);background:#17202f;color:#fff;padding:12px 18px;border-radius:14px;font-size:.88rem;box-shadow:0 10px 30px #0005;transition:transform .3s;max-width:90vw}
.toast.show{transform:translateX(-50%) translateY(0)}.toast.err{background:#b91c1c}
.chips{display:flex;gap:8px;overflow-x:auto;margin:0 -20px 14px;padding:2px 20px;scrollbar-width:none}.chips::-webkit-scrollbar{display:none}
.sc{flex:none;font:inherit;font-size:.82rem;font-weight:600;color:#fff;background:#ffffff1f;border:1px solid #ffffff33;border-radius:999px;padding:7px 14px;cursor:pointer;white-space:nowrap}
.sc.on{background:#fff;color:#7a0f28;border-color:#fff}
.skip{width:44px;height:44px;border-radius:50%;border:1px solid #ffffff40;background:#ffffff14;color:#fff;display:grid;place-items:center;cursor:pointer}.skip svg{width:20px;height:20px}.skip:disabled{opacity:.3}
.edit{display:none;width:100%}.item.editing{flex-wrap:wrap}.item.editing .edit{display:block}.item.editing .view{display:none}
.row2{display:flex;gap:8px;margin-top:10px}.row2 .btn{flex:1;padding:11px}
.links{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:12px}
.tt{background:var(--card);border:1.5px solid var(--line);border-radius:18px;padding:6px 14px 10px;margin-top:14px;box-shadow:var(--shadow)}
.tt summary{cursor:pointer;font-weight:700;font-size:.85rem;color:var(--muted);padding:8px 0;list-style:none}.tt summary::-webkit-details-marker{display:none}
.tr{display:flex;gap:12px;padding:8px 6px;border-radius:10px;font-size:.88rem}.tr .tm{color:var(--muted);min-width:7.5em;font-variant-numeric:tabular-nums}
.tr.now{background:#a3123a14;font-weight:700}.tr.now .tm{color:var(--accent)}.tr.past{opacity:.45}
.warn{display:block;width:100%;text-align:left;font:inherit;font-size:.85rem;font-weight:600;color:#7a0f28;background:#fff;border:0;border-radius:14px;padding:11px 14px;margin:0 0 12px;cursor:pointer}
.picker{display:flex;align-items:center;justify-content:space-between;gap:10px;width:100%;font:inherit;color:#fff;background:#ffffff1f;border:1px solid #ffffff38;border-radius:16px;padding:12px 14px;margin:0 0 14px;cursor:pointer;text-align:left}
.picker .pn{font-size:1.35rem;font-weight:800;line-height:1.25}.picker .pc{font-size:.72rem;opacity:.75}.picker svg{width:20px;height:20px;flex:none;opacity:.85}
.scrim{position:fixed;inset:0;background:#0007;z-index:20;opacity:0;pointer-events:none;transition:opacity .25s}.scrim.open{opacity:1;pointer-events:auto}
.half{position:fixed;left:0;right:0;bottom:0;z-index:21;max-height:75vh;display:flex;flex-direction:column;background:var(--card);border-radius:22px 22px 0 0;transform:translateY(105%);transition:transform .3s ease;box-shadow:0 -10px 30px #0003;padding-bottom:env(safe-area-inset-bottom)}
.half.open{transform:none}.half .grip{width:40px;height:5px;border-radius:3px;background:var(--line);margin:10px auto 4px}
.half .hd{display:flex;justify-content:space-between;align-items:center;padding:4px 18px 8px}.half .hd b{font-size:1rem}
.half input{margin:0 18px 8px;width:calc(100% - 36px)}
.opts{overflow:auto;padding:0 10px 14px}.opt{display:flex;align-items:center;gap:12px;width:100%;font:inherit;text-align:left;background:none;border:0;border-radius:14px;padding:12px 10px;color:var(--fg);cursor:pointer}
.opt:hover{background:var(--bg)}.opt .grow{flex:1;min-width:0}.opt .t{font-weight:700}.opt .s{font-size:.72rem;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.opt .ck{width:22px;height:22px;border-radius:50%;border:2px solid var(--line);flex:none;display:grid;place-items:center}.opt.on .ck{border-color:var(--accent);background:var(--accent)}.opt.on .ck:after{content:"";width:8px;height:8px;border-radius:50%;background:#fff}
.sheet{position:fixed;inset:0;background:var(--bg);z-index:10;overflow:auto;transform:translateY(100%);transition:transform .3s ease}
.sheet.open{transform:none}.sheet main{padding-top:max(16px,env(safe-area-inset-top))}
.back{font:inherit;font-weight:600;background:none;border:0;color:var(--accent);cursor:pointer;padding:6px 0}
.empty{text-align:center;color:var(--muted);padding:28px 10px;font-size:.88rem}
.spin{display:inline-block;width:12px;height:12px;border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:sp .8s linear infinite;vertical-align:-2px;margin-right:6px}@keyframes sp{to{transform:rotate(360deg)}}
</style></head><body><main>
<header><div class="brand"><b>EAGLES</b> RADIO</div><div class="pill" id="pill">—</div></header>
<section class="hero" id="hero">
<div class="label" style="margin-bottom:8px">Now Playing</div>
<button class="warn" id="needurl" hidden>⚠ この局の配信の URL がまだ入っていません。ここを押して「放送局の設定」で入れてください</button>
<button class="picker" id="openpick" aria-haspopup="listbox"><div><div class="pn" id="st">—</div><div class="pc" id="stcount"></div></div><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><path d="m6 9 6 6 6-6"/></svg></button>
<div class="meta"><div class="chip"><span>番組</span><b id="prog">—</b></div><div class="chip"><span>曲</span><b id="title">—</b></div></div>
<div class="controls"><button class="skip" id="prev" aria-label="前の局"></button><button class="playbtn" id="toggle" aria-label="再生／停止"></button><button class="skip" id="next" aria-label="次の局"></button><div class="bars"><i></i><i></i><i></i><i></i></div><div class="status" id="state"></div></div>
<div class="url" id="url"></div></section>
<details class="tt" id="ttbox" open hidden><summary>今日の番組表</summary><div id="tt"></div></details>
<h2>スピーカー</h2><div class="list" id="speakers"></div>
<div class="links"><button class="btn ghost" id="openst">放送局の設定</button><button class="btn ghost" id="openadd">＋ スピーカーを足す</button></div>
<button class="btn ghost wide" id="poweroff" style="margin-top:28px">電源を切る</button>
<p class="hint">電源を抜く前に押してください。いきなり抜くと、中の設定がこわれることがあります。</p>
</main>
<section class="sheet" id="offsheet" aria-label="電源を切っています"><main><div class="empty" style="padding-top:30vh"><div style="font-size:1.1rem;font-weight:800;color:var(--fg);margin-bottom:12px">電源を切っています</div>本体のランプが消えるまで、30秒ほど待ってから電源を抜いてください。<br>また使うときは、電源を挿し直すだけです。</div></main></section>
<section class="sheet" id="stsheet" aria-label="放送局の設定"><main>
<header><button class="back" data-close="stsheet">‹ もどる</button><div class="brand">放送局の設定</div></header>
<h2>登録している局</h2><div class="list" id="stations"></div>
<h2>局を足す</h2><div class="item" style="display:block">
<input id="nname" placeholder="局の名前"><input id="nurl" placeholder="配信の URL（.m3u8 / .mp3 / .aac など）" inputmode="url">
<button class="btn wide" id="add" style="margin-top:10px">足す</button>
<p class="hint">URL は、局のページで再生してブラウザの開発者ツールの「ネットワーク」から探します。最後が .m3u8 .mp3 .aac .pls .m3u の物が目印です。</p></div>
</main></section>
<section class="sheet" id="sheet" aria-label="スピーカーを足す"><main>
<header><button class="back" data-close="sheet">‹ もどる</button><div class="brand">スピーカーを足す</div></header>
<div class="list"><div class="item"><div class="icon">①</div><div class="grow"><div class="t">ペアリングモードにする</div><div class="s wrap">スピーカーの電源を入れ、ランプが速く点滅する状態にします。スマホの Bluetooth は切っておくと確実です</div></div></div>
<div class="item"><div class="icon">②</div><div class="grow"><div class="t">探す</div><div class="s wrap">15秒ほど探して、見つかった物が下に出ます</div></div></div>
<div class="item"><div class="icon">③</div><div class="grow"><div class="t">「ペアリング」を押す</div><div class="s wrap">つながると、音がそのスピーカーに移ります</div></div></div></div>
<div style="margin-top:14px"><button class="btn wide" id="scan">探す</button></div>
<h2>見つかったスピーカー</h2><div class="list" id="found"></div>
</main></section><div class="scrim" id="scrim"></div>
<section class="half" id="pick" role="dialog" aria-label="放送局を選ぶ"><div class="grip"></div>
<div class="hd"><b>放送局を選ぶ</b><button class="back" id="closepick">閉じる</button></div>
<input id="pickq" placeholder="局の名前でしぼりこむ" autocomplete="off">
<div class="opts" id="opts" role="listbox"></div></section>
<div class="toast" id="toast"></div>
<script>
const $=id=>document.getElementById(id);
const I={play:'<svg viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>',pause:'<svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 5h4v14H6zm8 0h4v14h-4z"/></svg>',
radio:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="2"/><path d="M16.2 7.8a6 6 0 0 1 0 8.4M7.8 16.2a6 6 0 0 1 0-8.4M19 5a10 10 0 0 1 0 14M5 19A10 10 0 0 1 5 5"/></svg>',
spk:'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="5" y="2" width="14" height="20" rx="3"/><circle cx="12" cy="14" r="3.5"/><circle cx="12" cy="6.5" r="1"/></svg>'};
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let S=null,tt,lastMsg='',pairing=false,editing=null,off=false;
function renderOpts(){if(!S)return;const q=$('pickq').value.trim().toLowerCase();
 const L=S.stations.filter(x=>!q||x.name.toLowerCase().includes(q));
 $('opts').innerHTML=L.map(x=>'<button class="opt'+(x.id===S.station.id?' on':'')+'" role="option" data-pick="'+x.id+'"><span class="ck"></span><span class="grow"><div class="t">'+esc(x.name)+'</div><div class="s">'+esc(x.url)+'</div></span></button>').join('')||'<div class="empty">見つかりません</div>'}
function picker(o){if(o){$('pickq').value='';renderOpts()}$('pick').classList.toggle('open',o);$('scrim').classList.toggle('open',o)}
const SH={sheet:'#add',stsheet:'#stations'};
function sheet(o,id){id=id||'sheet';$(id).classList.toggle('open',o);if(o)history.pushState({s:1},'',SH[id]);else if(location.hash===SH[id])history.back()}
window.addEventListener('popstate',()=>{for(const k in SH)$(k).classList.toggle('open',location.hash===SH[k])});
I.prev='<svg viewBox="0 0 24 24" fill="currentColor"><path d="M6 6h2v12H6zm3.5 6 8.5 6V6z"/></svg>';I.next='<svg viewBox="0 0 24 24" fill="currentColor"><path d="M16 6h2v12h-2zM6 18l8.5-6L6 6z"/></svg>';
function stepStation(k){if(!S)return;const L=S.stations,i=L.findIndex(x=>x.id===S.station.id);if(L.length<2)return;post('/api/station',{id:L[(i+k+L.length)%L.length].id})}
function toast(m,err){if(!m)return;const t=$('toast');t.textContent=m;t.className='toast show'+(err?' err':'');clearTimeout(tt);tt=setTimeout(()=>t.className='toast',3000)}
async function post(p,b){const r=await fetch(p,{method:'POST',headers:{'Content-Type':'application/json','X-Radio':'1'},body:JSON.stringify(b||{})});const j=await r.json().catch(()=>({}));if(!r.ok)toast(j.error||('エラー '+r.status),true);setTimeout(refresh,300);return r.ok}
function sig(v){if(v==null)return'';const n=v>=0?4:v>=-3?3:v>=-6?2:1;return '<span class="sig" title="電波 '+v+'">'+[1,2,3,4].map(k=>'<i class="'+(k<=n?'on':'')+'" style="height:'+(k*3)+'px"></i>').join('')+'</span>'}
function bat(v){if(v==null)return'';const c=v<=20?'#dc2626':v<=50?'#d97706':'#16a34a';return '<span class="bat" title="電池の残り"><svg viewBox="0 0 26 14"><rect x="1" y="1" width="21" height="12" rx="3" fill="none" stroke="currentColor" stroke-width="1.6"/><rect x="23" y="4.5" width="2.2" height="5" rx="1" fill="currentColor"/><rect x="3" y="3" width="'+(17*v/100).toFixed(1)+'" height="8" rx="1.5" fill="'+c+'"/></svg>'+v+'%</span>'}
function spkItem(name,sub,right,sel){return '<div class="item'+(sel?' sel':'')+'"><div class="icon">'+I.spk+'</div><div class="grow"><div class="t">'+name+'</div><div class="s wrap">'+sub+'</div></div>'+right+'</div>'}
async function refresh(){if(off)return;try{S=await (await fetch('/api/status',{cache:'no-store'})).json()}catch(e){$('pill').textContent='つながりません';return}
 const s=S;$('hero').classList.toggle('playing',s.playing);
 $('st').textContent=s.station.name||'—';$('url').textContent=s.station.url||'';
 $('prog').textContent=s.program||'—（この局は取れません）';$('title').textContent=s.title||'—（この局は取れません）';
 $('needurl').hidden=!s.need_url;
 $('ttbox').hidden=!s.timetable;
 if(s.timetable){let past=true;$('tt').innerHTML=s.timetable.map(e=>{if(e.now)past=false;const c=e.now?' now':(past?' past':'');return '<div class="tr'+c+'"><span class="tm">'+esc(e.start)+'〜'+esc(e.end)+'</span><span>'+esc(e.title)+(e.now?' ・ 放送中':'')+'</span></div>'}).join('')}
 $('toggle').innerHTML=s.want_play?I.pause:I.play;$('prev').innerHTML=I.prev;$('next').innerHTML=I.next;
 const one=s.stations.length<2;$('prev').disabled=one;$('next').disabled=one;
 $('stcount').textContent=one?'登録している局は1つ':'タップして選ぶ（'+s.stations.length+'局）';
 if(!$('pick').classList.contains('open'))renderOpts();
 $('state').textContent=s.playing?'再生中':(s.need_url?'URL を入れてください':(s.speaker?'停止中':'スピーカーを待っています'));
 $('pill').textContent=s.playing?'● ON AIR':(s.speaker?'待機':'スピーカーなし');$('pill').className='pill'+(s.playing?' live':'');
 if(!editing)$('stations').innerHTML=s.stations.map(x=>{const sel=x.id===s.station.id;return '<div class="item'+(sel?' sel':'')+'" id="row-'+x.id+'"><div class="icon view">'+I.radio+'</div><div class="grow view"><div class="t">'+esc(x.name)+'</div><div class="s">'+esc(x.url)+'</div></div>'+(sel?'<span class="tag view">選択中</span>':'')+'<button class="btn ghost view" data-edit="'+x.id+'">編集</button><button class="btn ghost view" data-del="'+x.id+'" aria-label="消す">✕</button>'
 +'<div class="edit"><input id="en-'+x.id+'" value="'+esc(x.name)+'" placeholder="局の名前"><input id="eu-'+x.id+'" value="'+esc(x.url)+'" placeholder="配信の URL" inputmode="url"><div class="row2"><button class="btn ghost" data-cancel="1">やめる</button><button class="btn" data-save="'+x.id+'">保存</button></div></div></div>'}).join('');
 const con=s.speaker?s.speaker.mac:'',busy=s.scan.running;let h='';
 if(s.speaker)h+=spkItem(esc(s.speaker.name)+sig(s.speaker.rssi)+bat(s.speaker.battery),'つながっています','<span class="tag">使用中</span>',true);
 h+=s.paired.filter(p=>p.mac!==con).map(p=>spkItem(esc(p.name),'登録済み','<button class="btn" data-con="'+p.mac+'"'+(busy?' disabled':'')+'>切り替え</button><button class="btn ghost" data-rm="'+p.mac+'" data-name="'+esc(p.name)+'" aria-label="登録を消す">✕</button>')).join('');
 h+=(s.lost||[]).map(m=>spkItem(esc(m.name),'登録が消えています。ペアリングモードにして「探す」から、もう一度ペアリングしてください','')).join('');
 $('speakers').innerHTML=h||'<div class="hint">スピーカーがありません</div>';
 $('scan').disabled=busy;$('scan').innerHTML=busy?'<span class="spin"></span>'+esc(s.scan.msg):'探す';
 if(!busy&&s.scan.msg&&s.scan.msg!==lastMsg&&lastMsg!=='')toast(s.scan.msg);lastMsg=s.scan.msg||'-';
 $('found').innerHTML=s.scan.found.map(p=>spkItem(esc(p.name),p.mac,'<button class="btn" data-pair="'+p.mac+'"'+(busy?' disabled':'')+'>ペアリング</button>')).join('')||'<div class="empty">'+(busy?'探しています…':'まだありません。「探す」を押してください')+'</div>';
 if(pairing&&!busy){pairing=false;if(s.speaker)setTimeout(()=>sheet(false,'sheet'),800)}}
document.addEventListener('click',async e=>{const b=e.target.closest('button');if(!b)return;const d=b.dataset;
 if(b.id==='toggle')post(S&&S.want_play?'/api/stop':'/api/play');
 else if(b.id==='scan')post('/api/bt/scan');
 else if(b.id==='openadd'){sheet(true);if(S&&!S.scan.running)post('/api/bt/scan')}
 else if(d.close){editing=null;sheet(false,d.close)}
 else if(b.id==='openst'||b.id==='needurl')sheet(true,'stsheet');
 else if(b.id==='openpick')picker(true);else if(b.id==='closepick')picker(false);
 else if(d.pick){picker(false);if(d.pick!==S.station.id){await post('/api/station',{id:d.pick});toast('切り替えました')}}
 else if(b.id==='prev')stepStation(-1);else if(b.id==='next')stepStation(1);
 else if(b.id==='add'){if(await post('/api/station/add',{name:$('nname').value,url:$('nurl').value})){$('nname').value='';$('nurl').value='';toast('局を足しました')}}
 else if(d.st)post('/api/station',{id:d.st});
 else if(d.edit){if(editing)$('row-'+editing).classList.remove('editing');editing=d.edit;$('row-'+d.edit).classList.add('editing');$('en-'+d.edit).focus()}
 else if(d.cancel){editing=null;refresh()}
 else if(d.save){const id=d.save;if(await post('/api/station/edit',{id,name:$('en-'+id).value,url:$('eu-'+id).value})){editing=null;toast('保存しました');refresh()}}
 else if(d.del&&confirm('この局を一覧から消しますか？'))post('/api/station/delete',{id:d.del});
 else if(d.con)post('/api/bt/connect',{mac:d.con});
 else if(d.rm&&confirm('「'+d.name+'」の登録を消しますか？\n消すと、次に使うときはもう一度ペアリングが必要です。\n（切り替えるだけなら「切り替え」を押してください）'))post('/api/bt/remove',{mac:d.rm});
 else if(d.pair){pairing=true;post('/api/bt/pair',{mac:d.pair})}
 else if(b.id==='poweroff'&&confirm('ラジオの電源を切りますか？\n切ったあと、本体のランプが消えるまで30秒ほど待ってから電源を抜いてください。')){if(await post('/api/poweroff')){off=true;$('offsheet').classList.add('open')}}});
$('scrim').addEventListener('click',()=>picker(false));$('pickq').addEventListener('input',renderOpts);
refresh();setInterval(()=>{if(!document.hidden)refresh()},5000);
</script></body></html>"""


# ---------- スピーカーのボタン ----------

def find_speaker():
    """スピーカーがつながると BlueZ が作る「AVRCP」の入力デバイスを探す"""
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        if "AVRCP" in dev.name:
            return dev
        dev.close()
    return None


def try_connect():
    """スピーカーから来ない機種のため、こちらからもつなぎにいく"""
    for mac in list(cfg["speakers"]):
        if scan["running"]:
            return
        bt("connect", mac, timeout=20)
        dev = find_speaker()
        if dev:
            dev.close()
            return


def main():
    global want_play, connected
    load_config()
    server = ThreadingHTTPServer(("0.0.0.0", WEB_PORT), Web)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=bt_watch, daemon=True).start()
    log(f"待機中（設定画面 http://{socket.gethostname()}.local:{WEB_PORT}）")
    last_try = 0.0
    while True:
        dev = find_speaker()
        if dev is None:
            if time.time() - last_try > 15:
                try_connect()
                last_try = time.time()
            time.sleep(0.5)  # つながったのにすぐ気づけるよう、見るのは0.5秒ごと（電波は使わない）
            continue

        log(f"スピーカーがつながった: {dev.name}")
        connected = dev.name
        # つながったら自動で再生する（音の通り道ができるまで少し待つ）
        time.sleep(AUTO_PLAY_DELAY)
        set_play(True)
        try:
            while True:
                ready, _, _ = select.select([dev], [], [], 1)
                # 配信が切れたら、再生のままならつなぎ直す
                with lock:
                    dead = want_play and player and player.poll() is not None
                    if paused_at and time.time() - paused_at > HOLD_SECS:
                        stop()  # 止めて HOLD_SECS たったので、配信も止める
                if dead:
                    log("配信が切れたのでつなぎ直す")
                    time.sleep(3)
                    with lock:
                        globals()["player"] = None
                    start()
                if not ready:
                    continue
                for ev in dev.read():
                    if (ev.type == ecodes.EV_KEY and ev.code in PLAY_KEYS
                            and ev.value == 1):
                        toggle()
        except OSError:
            log("スピーカーが切れた。待機に戻る")
        finally:
            connected = None
            set_play(False)
            dev.close()


if __name__ == "__main__":
    main()
