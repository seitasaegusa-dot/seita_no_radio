# -*- coding: utf-8 -*-
"""
晴太のらぢお ― 住所録（feed.xml）を「確実に」最新へ保つ係

住所録の組み立て方そのものは generate_feed.py のまま（番組名などの設定もあちら）。
このファイルは、その前後を固める役目です。

  1. stand.fm が読めない・中身がおかしいときは、feed.xml に一切さわらない。
  2. 一度載せた回は、stand.fm のRSSが古い回を出さなくなっても消さない。
  3. 中身が変わったときだけ保存する（毎回の「空更新」をやめた）。
  4. 木曜は配信の前から張り込み、新しい回が stand.fm のRSSに出た瞬間に反映する。
  5. 保存したあと、公開されている feed.xml が本当に新しくなったかまで確かめる。

使い方:
    python3 auto_update.py           # 1回だけ安全に作り直す（手元で試すとき。保存や公開はしない）
    python3 auto_update.py --auto    # GitHubの自動更新用（張り込み → 保存 → 公開の確認まで）
"""
from __future__ import annotations
import argparse, json, os, re, subprocess, sys, time, urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import generate_feed as gf          # 住所録の組み立て（従来のまま使う）

# ============ 配信の曜日・時刻が変わったら、ここだけ直す ============
SLOT_WEEKDAY   = 3      # 配信の曜日（月=0 火=1 水=2 木=3 金=4 土=5 日=6）
SLOT_HOUR_JST  = 20     # 配信の時刻（日本時間・時）
SLOT_MIN_JST   = 0      # 配信の時刻（分）
WATCH_BEFORE   = 315    # 配信の何分前から張り込むか（315分＝14:45から）
WATCH_AFTER    = 210    # 配信の何分後まで待つか（210分＝23:30まで）
JOB_BUDGET     = 340    # 1回の実行で粘れる上限（分）。GitHubの上限は6時間
MAX_REMOVE     = 2      # 1回の更新で消してよい回の数。これを超えたら異常とみなして止める
RELAY_MIN_WAIT = 90     # リレーの待ち時間（GitHubの待合室 relay-wait に120分を設定）が効いているかの下限（分）
HEARTBEAT_DAYS = 20     # 変化がなくても、この日数が空いたら日付だけ更新する（60日動きがないとGitHubが自動更新を止めるため）
# ====================================================================

HERE = gf.HERE
FEED = HERE / "feed.xml"
NS = gf.NS
JST = timezone(timedelta(hours=9))
FIELDS = ("title", "desc", "pub", "dur", "audio", "type", "image")
STAMP_RE = re.compile(r"<lastBuildDate>(.*?)</lastBuildDate>")
AGENT = "seita-radio-feed/1.0"
RELAY_TITLE = "張り込みリレー"     # update-feed.yml の run-name と同じ文字にする


class Problem(Exception):
    """feed.xml を書き換えてはいけない異常。"""


def log(msg: str = "") -> None:
    print(msg, flush=True)


def now_ts() -> float:
    return time.time()


def sleep(sec: float) -> None:
    if sec > 0:
        time.sleep(sec)


def jst(ts: float) -> str:
    return datetime.fromtimestamp(ts, JST).strftime("%m/%d %H:%M:%S")


def pub_ts(s: str) -> float | None:
    try:
        return parsedate_to_datetime(s).timestamp()
    except Exception:                               # noqa: BLE001
        return None


# ---------------------------------------------------------------- 材料を読む

def rss_address() -> str:
    f = HERE / "new_rss.txt"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    return ""


def fetch(url: str, tries: int = 4, timeout: int = 30) -> bytes:
    """ネットから読む。失敗したら間をあけてやり直す。古い写し（キャッシュ）をつかまないよう毎回ちがう印を付ける。"""
    last: Exception | None = None
    for n in range(tries):
        try:
            u = url + ("&" if "?" in url else "?") + "t=" + str(int(now_ts() * 1000))
            req = urllib.request.Request(u, headers={
                "User-Agent": AGENT, "Cache-Control": "no-cache", "Pragma": "no-cache"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:                      # noqa: BLE001
            last = e
            if n + 1 < tries:
                sleep(5 * (n + 1) * (n + 1))        # 5秒 → 20秒 → 45秒
    raise Problem(f"読めませんでした: {url}（{last}）")


def parse_new(raw: bytes, past_max: int) -> tuple[list[dict], list[str]]:
    """stand.fm のRSSから、過去台帳より新しい回（#52以降）を拾う。番号のない放送は載せずに名前だけ返す。"""
    try:
        ch = ET.fromstring(raw).find("channel")
    except ET.ParseError as e:
        raise Problem(f"stand.fm のRSSが壊れています（{e}）")
    if ch is None:
        raise Problem("stand.fm のRSSの形がいつもと違います（channel がありません）")
    out, skipped = [], []
    for it in ch.findall("item"):
        t = (it.findtext("title") or "").strip()
        m = re.search(r"#\s*(\d+)", t)
        if not m:
            skipped.append(t)
            continue
        ep = int(m.group(1))
        if ep <= past_max:
            continue
        enc = it.find("enclosure")
        if enc is None or not enc.get("url"):
            skipped.append(t)
            continue
        img = it.find("itunes:image", NS)
        out.append({
            "ep": ep, "title": t,
            "desc": it.findtext("description") or "",
            "pub": (it.findtext("pubDate") or "").strip(),
            "dur": (it.findtext("itunes:duration", default="", namespaces=NS) or "").strip(),
            "audio": enc.get("url"), "type": enc.get("type") or "audio/x-m4a",
            "image": (img.get("href") if img is not None else ""),
            "guid": "seita-radio-" + str(ep),
        })
    return out, skipped


def read_feed(past_max: int) -> tuple[str, dict[int, dict], str]:
    """いまの feed.xml を読む → (全文, そこに載っている #52以降 の回, 最終更新の日付)。無ければ空。"""
    if not FEED.exists():
        return "", {}, ""
    text = FEED.read_text(encoding="utf-8")
    kept: dict[int, dict] = {}
    try:
        ch = ET.fromstring(text.encode("utf-8")).find("channel")
        for it in (ch.findall("item") if ch is not None else []):
            n = (it.findtext("itunes:episode", default="", namespaces=NS) or "").strip()
            enc = it.find("enclosure")
            if not n.isdigit() or int(n) <= past_max or enc is None:
                continue
            img = it.find("itunes:image", NS)
            ep = int(n)
            kept[ep] = {
                "ep": ep, "title": it.findtext("title") or "",
                "desc": it.findtext("description") or "",
                "pub": it.findtext("pubDate") or "",
                "dur": it.findtext("itunes:duration", default="", namespaces=NS) or "",
                "audio": enc.get("url"), "type": enc.get("type") or "audio/x-m4a",
                "image": (img.get("href") if img is not None else ""),
                "guid": "seita-radio-" + str(ep),
            }
    except ET.ParseError:
        kept = {}                                   # 壊れていたら控えなしで作り直す
    m = STAMP_RE.search(text)
    return text, kept, (m.group(1) if m else "")


def merge(kept: dict[int, dict], rss: list[dict]) -> tuple[dict[int, dict], list[int], list[int], list[int]]:
    """いまの住所録（kept）に stand.fm のRSS（rss）を重ねる → (結果, 増えた回, 中身が変わった回, 消えた回)"""
    by_ep: dict[int, dict] = {}
    for it in rss:
        by_ep.setdefault(it["ep"], it)              # RSSは新しい順。同じ番号が2つあれば新しい方を採る
    if not by_ep:
        raise Problem("stand.fm のRSSに、載せられる回が1つもありません")
    oldest = min(by_ep)
    out = {ep: it for ep, it in kept.items() if ep < oldest}        # RSSが出さなくなった古い回は、消さずに残す
    removed = sorted(ep for ep in kept if ep >= oldest and ep not in by_ep)   # stand.fm で消された回は外す
    added = sorted(ep for ep in by_ep if ep not in kept)
    changed = sorted(ep for ep in by_ep if ep in kept
                     and any(by_ep[ep][k] != kept[ep][k] for k in FIELDS))
    out.update(by_ep)
    return out, added, changed, removed


# ---------------------------------------------------------------- 住所録を作って確かめる

def build(items: list[dict], stamp: str) -> str:
    """generate_feed.py の組み立てをそのまま使い、更新日付だけ指定のものにする。"""
    return STAMP_RE.sub(lambda _: f"<lastBuildDate>{stamp}</lastBuildDate>", gf.build(items), count=1)


def check(xml: str, items: list[dict], past: list[dict], old_count: int) -> None:
    """公開してよい中身かを確かめる。1つでもおかしければ Problem（＝書き換えない）。"""
    bad: list[str] = []
    try:
        ch = ET.fromstring(xml.encode("utf-8")).find("channel")
    except ET.ParseError as e:
        raise Problem(f"作った feed.xml がXMLとして読めません（{e}）")
    got = ch.findall("item") if ch is not None else []
    if not (ch is not None and (ch.findtext("title") or "").strip()):
        bad.append("番組名がありません")
    if len(got) != len(items) or not got:
        bad.append(f"回の数が合いません（{len(got)} / {len(items)}）")
    guids = [(g.findtext("guid") or "").strip() for g in got]
    if len(set(guids)) != len(guids) or "" in guids:
        bad.append("同じ回が二重に入っているか、番号のない回があります")
    for g in got:
        t = (g.findtext("title") or "").strip()
        enc = g.find("enclosure")
        if not t:
            bad.append("題名のない回があります")
        if enc is None or not (enc.get("url") or "").startswith("https://"):
            bad.append(f"音声のアドレスがおかしい回があります: {t}")
        if pub_ts(g.findtext("pubDate") or "") is None:
            bad.append(f"公開日がおかしい回があります: {t}")
    have = {i["ep"] for i in items}
    lost = [p["ep"] for p in past if p["ep"] not in have]
    if lost:
        bad.append(f"過去の回が抜けています: {lost[:5]}")
    if old_count and len(items) < old_count - MAX_REMOVE:
        bad.append(f"回の数が急に減りました（{old_count} → {len(items)}）")
    if bad:
        raise Problem("作った feed.xml に問題があります: " + " / ".join(dict.fromkeys(bad)))


def update_once(tries: int = 4) -> dict:
    """stand.fm を読み、必要なら feed.xml を書き換える。何をしたかを返す。異常なら Problem（feed.xml はそのまま）。"""
    past = gf.load_past()
    past_max = max(p["ep"] for p in past)
    old_text, kept, old_stamp = read_feed(past_max)
    rep = {"wrote": False, "added": [], "changed": [], "removed": [], "skipped": [], "message": ""}

    url = rss_address()
    if not url:
        raise Problem("new_rss.txt に stand.fm のRSSのアドレスがありません")
    new, rep["skipped"] = parse_new(fetch(url, tries=tries), past_max)
    merged, rep["added"], rep["changed"], rep["removed"] = merge(kept, new)
    if len(rep["removed"]) > MAX_REMOVE:
        raise Problem(f"stand.fm のRSSから {len(rep['removed'])} 回ぶんが一度に消えています"
                      f"（#{rep['removed'][0]} など）。異常の可能性があるので書き換えません")
    items = past + list(merged.values())
    rep["total"] = len(items)
    rep["newest"] = max(i["ep"] for i in items)
    rep["oldest"] = min(i["ep"] for i in items)

    same = bool(old_text) and build(items, old_stamp) == old_text
    old_ts = pub_ts(old_stamp)
    stale = old_ts is None or now_ts() - old_ts > HEARTBEAT_DAYS * 86400
    if same and not stale:
        return rep                                  # 変化なし → さわらない

    stamp = datetime.fromtimestamp(now_ts(), timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
    xml = build(items, stamp)
    check(xml, items, past, old_text.count("<item>"))
    FEED.write_text(xml, encoding="utf-8")
    rep["wrote"] = True
    what = []
    if rep["added"]:
        what.append("、".join(f"#{e}" for e in rep["added"]) + " を追加")
    if rep["changed"]:
        what.append("、".join(f"#{e}" for e in rep["changed"]) + " の中身を更新")
    if rep["removed"]:
        what.append("、".join(f"#{e}" for e in rep["removed"]) + " を削除")
    rep["message"] = "feed.xml を更新（" + (" / ".join(what) if what else "日付のみ") + "）"
    return rep


def say(rep: dict) -> None:
    if rep["wrote"]:
        log(f"{rep['message']}  全{rep['total']}回  最新: #{rep['newest']}  最古: #{rep['oldest']}")
    else:
        log(f"変化なし  全{rep['total']}回  最新: #{rep['newest']}")
    for t in rep["skipped"]:
        log(f"★注意★ 番号（#数字）のない放送は載せていません: {t}")


# ---------------------------------------------------------------- ここから下は GitHub の自動更新（--auto）専用

def git(*a: str, ok_fail: bool = False) -> subprocess.CompletedProcess:
    r = subprocess.run(["git", *a], cwd=HERE, capture_output=True, text=True)
    if r.returncode != 0 and not ok_fail:
        raise Problem(f"git {' '.join(a[:2])} に失敗: {(r.stderr or r.stdout).strip()[:300]}")
    return r


def publish(tries: int = 4) -> dict:
    """最新の状態に合わせる → 作り直す → 変化があれば GitHub に保存。ぶつかったらやり直す。"""
    for n in range(1, 4):
        git("fetch", "-q", "origin", "main")
        git("reset", "-q", "--hard", "FETCH_HEAD")
        rep = update_once(tries=tries)
        if not rep["wrote"]:
            return rep
        git("add", "feed.xml")
        git("commit", "-q", "-m", rep["message"])
        if git("push", "-q", "origin", "HEAD:main", ok_fail=True).returncode == 0:
            return rep
        log(f"保存がぶつかったので、やり直します（{n}回目）")
        sleep(5 * n)
    raise Problem("GitHub への保存に3回失敗しました")


def slot_window(ts: float) -> tuple[float, float, float] | None:
    """いまが張り込みの時間帯なら (配信時刻, 張り込み開始, 張り込み終了) を返す。"""
    n = datetime.fromtimestamp(ts, JST)
    base = n.replace(hour=SLOT_HOUR_JST, minute=SLOT_MIN_JST, second=0, microsecond=0)
    for d in range(-7, 8):
        c = base + timedelta(days=d)
        if c.weekday() != SLOT_WEEKDAY:
            continue
        s = c.timestamp()
        if s - WATCH_BEFORE * 60 <= ts < s + WATCH_AFTER * 60:
            return s, s - WATCH_BEFORE * 60, s + WATCH_AFTER * 60
    return None


def arrived(slot: float) -> list[int]:
    """今週ぶんの回（配信時刻の12時間前以降に公開された回）が、もう住所録に載っているか。"""
    past_max = max(p["ep"] for p in gf.load_past())
    _, kept, _ = read_feed(past_max)
    return sorted(ep for ep, it in kept.items() if (pub_ts(it["pub"]) or 0) >= slot - 12 * 3600)


def api(method: str, path: str, body: dict | None = None):
    """GitHub に問い合わせる。失敗したら None（自動更新そのものは止めない）。"""
    tok = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not tok or not repo:
        return None
    try:
        req = urllib.request.Request(
            os.environ.get("GITHUB_API_URL", "https://api.github.com") + f"/repos/{repo}{path}",
            method=method, data=(json.dumps(body).encode() if body is not None else None),
            headers={"Authorization": "Bearer " + tok, "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": AGENT})
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except Exception as e:                          # noqa: BLE001
        log(f"（GitHubへの問い合わせに失敗: {method} {path} {e}）")
        return None


def iso_ts(s: str) -> float:
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def wf_file() -> str:
    return os.environ.get("GITHUB_WORKFLOW_REF", "").split("@")[0].rsplit("/", 1)[-1]


def keep_relay_alive() -> str:
    """張り込みリレー（2時間ごとに自分を予約し直す仕組み）を絶やさない。GitHubの時計に頼らないための本命。

    ・リレーの1走（RELAY=yes）：次の走を予約する。ただし、より新しいリレーがすでにあれば（2本立ちを防ぐため）予約しない。
      また待ち時間が効いていない（待合室の設定が消えた等）ときは、空回りを防ぐため予約しない。
    ・それ以外の実行（定時・手押し・保存時）：生きているリレーが1本も無ければ、リレーを立て直す。
    """
    wf = wf_file()
    me = int(os.environ.get("GITHUB_RUN_ID", "0") or 0)
    if not wf or not me:
        return ""
    d = api("GET", f"/actions/workflows/{wf}/runs?per_page=60")
    if d is None:
        return "★リレーの確認に失敗（GitHubに問い合わせられず）"
    runs = d.get("workflow_runs", [])
    alive = [r for r in runs if r.get("display_title") == RELAY_TITLE
             and r.get("status") != "completed" and int(r.get("id", 0)) != me]
    if os.environ.get("RELAY") == "yes":
        if any(int(r["id"]) > me for r in alive):
            return "リレーが2本あったので、古い方（この走）で止めました"
        mine = api("GET", f"/actions/runs/{me}")
        try:
            waited = (now_ts() - iso_ts(mine["created_at"])) / 60
        except Exception:                           # noqa: BLE001
            waited = None
        if waited is not None and waited < RELAY_MIN_WAIT:
            return f"★リレーの待ち時間が効いていません（{waited:.0f}分）。空回りを防ぐため次の予約をやめました（待合室 relay-wait の設定を確認）"
    elif alive:
        return "リレーは動いています"
    ok = api("POST", f"/actions/workflows/{wf}/dispatches",
             {"ref": os.environ.get("GITHUB_REF_NAME") or "main", "inputs": {"relay": "yes"}})
    if ok is None:
        return "★リレーの予約に失敗"
    return "次のリレーを予約しました（約2時間後）" if os.environ.get("RELAY") == "yes" else "リレーが止まっていたので立て直しました"


def someone_else_watching() -> bool:
    """自分より先に動き出した実行が、まだ動いているか（＝張り込み役はすでにいるか）。"""
    wf = wf_file()
    me = os.environ.get("GITHUB_RUN_ID", "")
    if not wf or not me.isdigit():
        return False
    d = api("GET", f"/actions/workflows/{wf}/runs?per_page=60")
    for r in (d or {}).get("workflow_runs", []):
        try:
            started = iso_ts(r.get("run_started_at") or r.get("created_at"))
            if (r.get("status") == "in_progress" and int(r["id"]) < int(me)
                    and now_ts() - started < (JOB_BUDGET + 15) * 60):
                log(f"先に動いている実行（#{r.get('run_number')}）が張り込み中なので、待つのはそちらに任せます")
                return True
        except Exception:                           # noqa: BLE001
            continue
    return False


def has_news() -> bool:
    """stand.fm のRSSに、まだ住所録へ写していない変化があるか（1回だけ軽く読む）。"""
    past_max = max(p["ep"] for p in gf.load_past())
    _, kept, _ = read_feed(past_max)
    new, _ = parse_new(fetch(rss_address(), tries=1, timeout=20), past_max)
    _, added, changed, removed = merge(kept, new)
    return bool(added or changed or removed)


def stakeout(slot: float, deadline: float) -> list[int]:
    """張り込み。今週ぶんの回が載るか、締め切りが来るまで stand.fm のRSSを見張る。載った回の番号を返す。"""
    log(f"張り込み開始  配信 {jst(slot)} ／ 締め切り {jst(deadline)}")
    last_note = now_ts()
    misses = 0
    while True:
        got = arrived(slot)
        if got:
            return got
        t = now_ts()
        if t >= deadline:
            return []
        if t < slot - 120:
            step = min(600, slot - 120 - t)         # 配信前は10分おき（早めに出た回も拾う）
        elif t < slot + 25 * 60:
            step = 30                               # 配信〜25分後は30秒おき（stand.fmのRSSは約15分後に出る）
        else:
            step = 120                              # そのあとは2分おき
        sleep(max(1, min(step, deadline - t)))
        try:
            if has_news():
                say(publish(tries=2))
            misses = 0
        except Problem as e:
            misses += 1
            if misses in (1, 10) or misses % 50 == 0:
                log(f"（見張り中の読み取り失敗 {misses}回目: {e}）")
        if now_ts() - last_note >= 1800:
            last_note = now_ts()
            log(f"… 張り込み中 {jst(now_ts())}")


def fingerprint(text: str) -> tuple:
    """feed.xml の中身の指紋（更新日付と、各回の番号・音声アドレス・題名）。"""
    m = STAMP_RE.search(text)
    return (m.group(1) if m else "",
            tuple(re.findall(r"<guid[^>]*>(.*?)</guid>", text)),
            tuple(re.findall(r"<enclosure url=\"(.*?)\"", text)),
            tuple(re.findall(r"<item>\s*<title>(.*?)</title>", text)))


def public_matches() -> bool:
    try:
        pub = fetch(os.environ.get("FEED_PUBLIC_URL", gf.BASE_URL + "/feed.xml"), tries=1, timeout=20)
        return fingerprint(pub.decode("utf-8", "replace")) == fingerprint(FEED.read_text(encoding="utf-8"))
    except Exception:                               # noqa: BLE001
        return False


def verify_public(wait: int = 600) -> None:
    """公開されている feed.xml が、保存したものと同じになるまで確かめる。ならなければ公開をやり直させる。"""
    for attempt in (1, 2):
        end = now_ts() + wait
        while True:
            git("fetch", "-q", "origin", "main")
            git("reset", "-q", "--hard", "FETCH_HEAD")
            if public_matches():
                log("公開の確認 OK（公開中の feed.xml は最新です）")
                return
            if now_ts() >= end:
                break
            sleep(15)
        if attempt == 1:
            log("★注意★ 公開中の feed.xml がまだ古いままです。GitHub Pages に公開のやり直しを頼みます")
            api("POST", "/pages/builds")
    raise Problem("保存はできましたが、公開中の feed.xml が20分たっても新しくなりません（GitHub Pages の不調の可能性）")


def summary(lines: list[str]) -> None:
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def auto() -> int:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        log("--auto は GitHub の自動更新専用です（手元では付けずに実行してください）")
        return 2
    t0 = now_ts()
    git("config", "user.name", "feed-bot")
    git("config", "user.email", "actions@github.com")
    notes: list[str] = []
    relay = keep_relay_alive()
    if relay:
        log(relay)
        notes.append(relay)
    first_error: Problem | None = None
    try:
        rep = publish()
        say(rep)
        notes.append(rep["message"] if rep["wrote"] else f"変化なし（最新 #{rep['newest']}）")
    except Problem as e:
        first_error = e
        log(f"★注意★ {e}")

    win = slot_window(now_ts())
    if win and not arrived(win[0]) and not someone_else_watching():
        slot, _, end = win
        got = stakeout(slot, min(end, t0 + JOB_BUDGET * 60))
        if got:
            first_error = None
            msg = "張り込み成功: " + "、".join(f"#{e}" for e in got) + f" を {jst(now_ts())} に反映"
        else:
            msg = f"張り込み終了: {jst(now_ts())} まで待ちましたが、新しい回は出ませんでした（収録のない週なら正常です）"
        log(msg)
        notes.append(msg)
    if first_error:
        summary(["### 住所録の自動更新", f"- ★失敗★ {first_error}"])
        return 1
    try:
        verify_public()
    except Problem as e:
        log(f"★注意★ {e}")
        summary(["### 住所録の自動更新"] + [f"- {n}" for n in notes] + [f"- ★失敗★ {e}"])
        return 1
    summary(["### 住所録の自動更新"] + [f"- {n}" for n in notes] + ["- 公開の確認 OK"])
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--auto", action="store_true", help="GitHubの自動更新用（張り込み → 保存 → 公開の確認）")
    a = ap.parse_args()
    try:
        if a.auto:
            sys.exit(auto())
        say(update_once())
    except Problem as e:
        log(f"★注意★ {e}")
        if not a.auto:
            log("　feed.xml は書き換えていません（いまのものがそのまま残ります）。")
        sys.exit(1)
