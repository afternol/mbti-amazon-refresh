"""MBTIキャリア: Amazon商品画像データの定期更新（GitHub Actions から12時間ごとに実行）

asins.json の全ASINについて Creators API の GetItems で画像URL・商品ページURLを取得し、
public/amazon_products.json を書き出す（ワークフローが GitHub Pages に公開する）。
サイト側の assets/amz.js が https://afternol.github.io/mbti-amazon-refresh/amazon_products.json を読む。

- 価格は取得・表示しない（画像のみ）
- 規約: 画像は保存せずURL参照のみ。URLは24時間以内に再取得（amz.js は24hを超えたデータを使わない）
必要な環境変数（GitHub Secrets）:
  AMAZON_CREATORS_CLIENT_ID / AMAZON_CREATORS_CLIENT_SECRET / AMAZON_CREATORS_VERSION / AMAZON_PARTNER_TAG
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

TOKEN_URL = {"3.1": "https://api.amazon.com/auth/o2/token",
             "3.2": "https://api.amazon.co.uk/auth/o2/token",
             "3.3": "https://api.amazon.co.jp/auth/o2/token"}
API = "https://creatorsapi.amazon/catalog/v1/getItems"
MARKET = "www.amazon.co.jp"
HERE = Path(__file__).parent


def token(ver):
    r = requests.post(TOKEN_URL[ver], timeout=30, json={
        "grant_type": "client_credentials", "scope": "creatorsapi::default",
        "client_id": os.environ["AMAZON_CREATORS_CLIENT_ID"],
        "client_secret": os.environ["AMAZON_CREATORS_CLIENT_SECRET"]})
    r.raise_for_status()
    return r.json()["access_token"]


def fetch(asins):
    """GetItems を10件ずつ。回数制限（429）のときは待って取り直す。続けて当たるときは打ち切り、残りは前回の分を使う（load_prev）"""
    ver = os.environ["AMAZON_CREATORS_VERSION"].lstrip("v")
    tok, tok_at = token(ver), time.time()
    items, errors, streak = {}, [], 0
    for i in range(0, len(asins), 10):
        batch = asins[i:i + 10]
        if time.time() - tok_at > 2400:
            tok, tok_at = token(ver), time.time()
        for attempt in range(5):
            r = requests.post(API, timeout=30, json={
                "itemIds": batch, "partnerTag": os.environ["AMAZON_PARTNER_TAG"], "marketplace": MARKET,
                "resources": ["images.primary.medium"]},
                headers={"Authorization": f"Bearer {tok}, Version {ver}", "x-marketplace": MARKET})
            if r.status_code == 429:
                time.sleep(3 * 2 ** attempt)
                continue
            break
        if r.status_code != 200:
            errors.append(f"{r.status_code} {batch}: {r.text[:200]}")
            streak += 1
            if streak >= 6:
                errors.append(f"続けて失敗したので打ち切り（残り {len(asins) - i - 10} 件は前回の分を使う）")
                break
            continue
        streak = 0
        at = datetime.now(timezone.utc).isoformat()
        for it in r.json().get("itemsResult", {}).get("items", []):
            img = ((it.get("images", {}).get("primary") or {}).get("medium") or {}).get("url")
            items[it["asin"]] = {"url": it["detailPageURL"], "image": img, "at": at}
        time.sleep(1.2)   # 1 TPS
    return items, errors


PAGES = "https://afternol.github.io/mbti-amazon-refresh/"
REFETCH_H = 6 if os.environ.get("GITHUB_EVENT_NAME") != "push" else 12   # これより新しい分は取り直さない（ASIN を足したときは新しい商品だけ取ればよい）
KEEP_H = 20      # 取れなかった商品は、この時間までは前回の分を使う（規約の24時間を超えない）


def hours(at):
    return (datetime.now(timezone.utc) - datetime.fromisoformat(at)).total_seconds() / 3600


def load_prev(sub):
    """いま公開中のデータ（商品ごとの取得時刻つき）。2026-12-16：回数制限に当たった回が、取れた分だけで全体を上書きして画像が半分消えた"""
    try:
        d = requests.get(f"{PAGES}{sub + '/' if sub else ''}amazon_products.json?t={int(time.time())}", timeout=60).json()
        prev = {a: {**it, "at": it.get("at") or d["fetched_at"]} for a, it in d["items"].items()}
        return {a: it for a, it in prev.items() if hours(it["at"]) < KEEP_H}
    except Exception as e:
        print("前回のデータを読めない：", type(e).__name__)
        return {}


def write(out, items):
    """全体のファイル（従来の読み方のため）と、ASIN の末尾1文字で分けた小さいファイル（s/<文字>.json）を書く。
    サイト側は、そのページに出す商品の分だけを読む（2026-12-16）"""
    (out / "s").mkdir(parents=True, exist_ok=True)
    at = datetime.now(timezone.utc).isoformat()
    dump = lambda p, d: p.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    dump(out / "amazon_products.json", {"fetched_at": at, "items": items})
    shard, oldest = {}, {}
    for a, it in items.items():
        if it.get("image"):
            shard.setdefault(a[-1], {})[a] = it["image"]
            oldest[a[-1]] = min(oldest.get(a[-1], at), it.get("at", at))   # サイト側は24時間で使うのをやめる → いちばん古い商品の時刻に合わせる
    for c in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        dump(out / "s" / f"{c}.json", {"fetched_at": oldest.get(c, at), "img": shard.get(c, {})})


def main():
    out = HERE / "public"
    ok = 0
    # asins.json＝MBTIキャリア（public/）、asins_gadget.json＝gadget suite（public/g/）、asins_tebiki.json＝AIのてびき（public/t/）
    # asins_rz.json＝リインフォースの5媒体（public/rz/。2026-12-22。reinforz-media12/tools/books/amz_sync.py が書く）
    for name, sub in (("asins.json", ""), ("asins_gadget.json", "g"), ("asins_tebiki.json", "t"), ("asins_rz.json", "rz")):
        f = HERE / name
        if not f.exists():
            continue
        asins = json.loads(f.read_text(encoding="utf-8"))
        prev = load_prev(sub)
        todo = sorted((a for a in asins if a not in prev or hours(prev[a]["at"]) >= REFETCH_H), key=lambda a: (a in prev, prev.get(a, {}).get("at", "")))   # ない商品 → 古い商品の順
        got, errors = fetch(todo) if todo else ({}, [])
        items = {a: got.get(a) or prev.get(a) for a in asins if got.get(a) or prev.get(a)}
        print(f"{name}: asins {len(asins)} / 取りに行った {len(todo)} / fetched {len(got)} / 前回の分 {len(items) - len(got)} / ない {len(asins) - len(items)} / errors {len(errors)}")
        for e in errors:
            print("  ", e)
        if not items:
            if not sub:
                sys.exit("no items fetched")
            continue
        (out / sub).mkdir(parents=True, exist_ok=True)
        write(out / sub, items)
        ok += len(items)
    (out / "index.html").write_text("<!doctype html><meta charset=utf-8><title>data</title>", encoding="utf-8")
    print("total", ok)


if __name__ == "__main__":
    main()
