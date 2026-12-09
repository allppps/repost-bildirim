"""
GitHub Actions'ta çalışan tek seferlik kontrol.
Ayarlar gizli değişkenlerden (Secrets) gelir; loglara hassas bilgi yazılmaz.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

USERNAME = os.environ["TT_USER"].strip().lstrip("@")
NTFY_TOPIC = os.environ["NTFY_TOPIC"].strip()
STATE = json.loads(os.environ["TT_STATE"].lstrip("\ufeff").strip())
SEEN_FILE = Path("state/seen.json")


def notify(title: str, body: str, url: str | None = None) -> None:
    headers = {"Title": title.encode("utf-8"), "Tags": "repeat"}
    if url:
        headers["Click"] = url
    req = urllib.request.Request(
        f"https://ntfy.sh/{NTFY_TOPIC}", data=body.encode("utf-8"), headers=headers, method="POST"
    )
    urllib.request.urlopen(req, timeout=15)


def load() -> dict:
    if SEEN_FILE.exists():
        return json.loads(SEEN_FILE.read_text())
    return {"seen": None, "alerted": False}


def save(d: dict) -> None:
    SEEN_FILE.parent.mkdir(exist_ok=True)
    SEEN_FILE.write_text(json.dumps(d))


def fetch() -> list[dict] | None:
    api_items: list[dict] = []

    def on_response(resp):
        if "/api/repost/item_list" in resp.url:
            try:
                api_items.extend(resp.json().get("itemList") or [])
            except Exception:
                pass

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(
            storage_state=STATE,
            viewport={"width": 1280, "height": 900},
            locale="tr-TR",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
            ),
        )
        page = ctx.new_page()
        page.on("response", on_response)
        try:
            page.goto(f"https://www.tiktok.com/@{USERNAME}", wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector('[data-e2e="repost-tab"]', timeout=45000)
            except Exception:
                return None
            page.keyboard.press("Escape")
            page.locator('[data-e2e="repost-tab"]').first.click(force=True)
            try:
                page.wait_for_selector('[data-e2e="user-repost-item"]', timeout=20000)
            except Exception:
                pass
            page.wait_for_timeout(3000)
            hrefs = page.eval_on_selector_all(
                '[data-e2e="user-repost-item"] a[href*="/video/"]',
                "els => els.map(e => e.getAttribute('href'))",
            )
        finally:
            browser.close()

    items: dict[str, dict] = {}
    for it in api_items:
        if "id" in it:
            items[str(it["id"])] = it
    for h in hrefs or []:
        try:
            left, vid = h.split("/video/")
        except ValueError:
            continue
        vid = vid.split("?")[0].split("/")[0]
        author = left.rstrip("/").split("@")[-1]
        if author.lower() == USERNAME.lower():
            continue
        items.setdefault(vid, {"id": vid, "author": {"uniqueId": author}, "desc": ""})
    return list(items.values())


def check_once(d: dict) -> int:
    try:
        items = fetch()
    except Exception as e:
        print("Kontrol hatası:", type(e).__name__)
        return 0

    if items is None:
        print("Repost sekmesi görünmedi.")
        if not d.get("alerted"):
            notify("TikTok takibi durdu", "Oturum kapanmış olabilir. Oturum bilgisini yenilemen gerekebilir.")
            d["alerted"] = True
            save(d)
        return 0

    d["alerted"] = False
    ids = {str(it["id"]) for it in items}
    if d["seen"] is None:
        d["seen"] = sorted(ids)
        save(d)
        notify("Takip başladı", f"Bulutta takip çalışıyor ({len(ids)} mevcut repost kaydedildi).")
        print("İlk kurulum tamam.")
        return 0

    seen = set(d["seen"])
    new = 0
    for it in items:
        vid = str(it["id"])
        if vid in seen:
            continue
        author = (it.get("author") or {}).get("uniqueId", "?")
        desc = (it.get("desc") or "").strip()[:120] or "Videoyu açmak için dokun"
        who = f"@{author}" if not author.isdigit() else "Bir video"
        notify("Yeni repost", f"{who}: {desc}", f"https://www.tiktok.com/@{author}/video/{vid}")
        new += 1
    d["seen"] = sorted(seen | ids)
    save(d)
    print(f"Kontrol tamam, yeni: {new}")
    return 0


def main() -> int:
    loop_min = int(os.environ.get("LOOP_MINUTES", "0"))
    every = int(os.environ.get("EVERY_MINUTES", "10"))
    end = time.time() + loop_min * 60
    d = load()
    while True:
        try:
            check_once(d)
        except Exception as e:
            print("Hata:", type(e).__name__)
        if time.time() + every * 60 > end:
            break
        time.sleep(every * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
