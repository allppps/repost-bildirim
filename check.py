"""
GitHub Actions'ta çalışan TikTok repost takibi.
Yeni ve kaldırılan repostlar için ntfy bildirimi gönderir.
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
STATE = json.loads(os.environ["TT_STATE"].lstrip("﻿").strip())
SEEN_FILE = Path("state/seen.json")

FAILS_BEFORE_ALERT = 3      # art arda bu kadar başarısız kontrolden sonra "durdu" uyarısı
MISSING_BEFORE_REMOVED = 2  # bir repost art arda bu kadar kontrolde yoksa "kaldırıldı" say


def log(*a):
    print(time.strftime("%H:%M"), *a, flush=True)


def notify(title: str, body: str, url: str | None = None) -> None:
    headers = {"Title": title.encode("utf-8"), "Tags": "repeat"}
    if url:
        headers["Click"] = url
    req = urllib.request.Request(
        f"https://ntfy.sh/{NTFY_TOPIC}", data=body.encode("utf-8"), headers=headers, method="POST"
    )
    urllib.request.urlopen(req, timeout=15)


def load() -> dict:
    d = {}
    if SEEN_FILE.exists():
        d = json.loads(SEEN_FILE.read_text())
    d.setdefault("seen", None)       # bugüne kadar görülen tüm repostlar
    d.setdefault("current", None)    # son tam kontrolde listede olanlar
    d.setdefault("info", {})         # id -> yazar
    d.setdefault("missing", {})      # id -> kaç kontroldür yok
    d.setdefault("fails", 0)
    d.setdefault("alerted", False)
    return d


def save(d: dict) -> None:
    SEEN_FILE.parent.mkdir(exist_ok=True)
    SEEN_FILE.write_text(json.dumps(d))


def fetch() -> list[dict] | None:
    """Repost listesinin tamamını (kaydırarak) toplar. Sekme yoksa None döner."""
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
        sel = '[data-e2e="user-repost-item"] a[href*="/video/"]'
        try:
            page.goto(f"https://www.tiktok.com/@{USERNAME}", wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector('[data-e2e="repost-tab"]', timeout=45000)
            except Exception:
                return None
            page.wait_for_timeout(2000)
            # Açılan panelleri kapat ve sekmeye doğrudan (sayfa içinden) tıkla
            for _ in range(3):
                page.keyboard.press("Escape")
                page.evaluate("document.querySelector('[data-e2e=\"repost-tab\"]').click()")
                page.wait_for_timeout(2500)
                if page.get_attribute('[data-e2e="repost-tab"]', "aria-selected") == "true":
                    break
            try:
                page.wait_for_selector('[data-e2e="user-repost-item"]', timeout=20000)
            except Exception:
                pass
            page.wait_for_timeout(3000)

            # Listenin sonuna kadar kaydır: son kutucuğu görünür yap, yeni yükleme bekle (en fazla 40 tur)
            last, stable = -1, 0
            for _ in range(40):
                n = page.locator(sel).count()
                if n == last:
                    stable += 1
                    if stable >= 5:
                        break
                else:
                    stable = 0
                last = n
                page.evaluate("""() => {
                    const it = document.querySelectorAll('[data-e2e="user-repost-item"]');
                    if (it.length) it[it.length - 1].scrollIntoView({block: 'center'});
                    window.scrollBy(0, 1500);
                }""")
                page.mouse.wheel(0, 3000)
                page.wait_for_timeout(3000)

            hrefs = page.eval_on_selector_all(sel, "els => els.map(e => e.getAttribute('href'))")
            diag = page.evaluate("""() => {
                const c = {};
                document.querySelectorAll('[data-e2e]').forEach(e => {
                    const k = e.getAttribute('data-e2e'); c[k] = (c[k] || 0) + 1; });
                const tab = document.querySelector('[data-e2e="repost-tab"]');
                return {sel: tab && tab.getAttribute('aria-selected'),
                        links: document.querySelectorAll('a[href*="/video/"]').length,
                        e2e: Object.entries(c).sort((a, b) => b[1] - a[1]).slice(0, 25)};
            }""")
            log("Teşhis:", json.dumps({"api": len(api_items), "dom": len(hrefs or []), **diag}))
        finally:
            browser.close()

    items: dict[str, dict] = {}
    # 1) TikTok'un kendi repost listesi yanıtı (en güvenilir kaynak)
    for it in api_items:
        vid = str(it.get("id", ""))
        if not vid:
            continue
        author = (it.get("author") or {}).get("uniqueId") or ""
        items.setdefault(vid, {"id": vid, "author": author, "desc": (it.get("desc") or "").strip()})
    # 2) Sayfadaki repost kutucuklarından, yanıtta olmayanları ekle
    if True:
        for h in hrefs or []:
            try:
                left, vid = h.split("/video/")
            except ValueError:
                continue
            vid = vid.split("?")[0].split("/")[0]
            author = left.rstrip("/").split("@")[-1]
            items.setdefault(vid, {"id": vid, "author": author, "desc": ""})
    if not items:
        return None  # boş liste: büyük ihtimalle sayfa düzgün yüklenmedi
    return list(items.values())


def video_url(author: str, vid: str) -> str:
    return f"https://www.tiktok.com/@{author}/video/{vid}"


def label(author: str) -> str:
    return f"@{author}" if author and not author.isdigit() else "Bir video"


def check_once(d: dict) -> None:
    try:
        items = fetch()
    except Exception as e:
        items = None
        log("Kontrol hatası:", type(e).__name__)

    if items is None:
        d["fails"] += 1
        log(f"Repost listesi alınamadı ({d['fails']}. kez).")
        if d["fails"] >= FAILS_BEFORE_ALERT and not d["alerted"]:
            notify("TikTok takibi durdu", "Oturum kapanmış olabilir. Oturum bilgisini yenilemen gerekebilir.")
            d["alerted"] = True
        save(d)
        return

    if d["alerted"]:
        notify("TikTok takibi yeniden çalışıyor", "Repost listesi tekrar okunabiliyor.")
    d["fails"] = 0
    d["alerted"] = False

    ids = [it["id"] for it in items]
    for it in items:
        d["info"][it["id"]] = it["author"]

    # İlk kurulum
    if d["seen"] is None:
        d["seen"] = ids
        d["current"] = ids
        save(d)
        notify("Takip başladı", f"Bulutta takip çalışıyor ({len(ids)} mevcut repost kaydedildi).")
        log("İlk kurulum tamam.")
        return

    # Eski sürümden geçiş: 'current' yoksa şimdiki listeyi temel al, kaldırma bildirimi atma
    if not d["current"]:
        d["current"] = ids
        d["seen"] = sorted(set(d["seen"]) | set(ids))
        save(d)
        log(f"Liste kaydedildi ({len(ids)}), kaldırma takibi başladı.")
        return

    seen = set(d["seen"])
    prev_list = list(d["current"])          # en yeni başta
    prev = set(prev_list)
    cur = set(ids)
    # Gerçek yeni repostlar listenin en üstünde çıkar. Bilinen ilk videonun altında
    # beliren tanıdık olmayanlar, kaydırmayla yüklenen eski repostlardır: sessizce eklenir.
    first_known = next((i for i, v in enumerate(ids) if v in prev), len(ids))
    new = [it for it in items[:first_known] if it["id"] not in prev]
    if not prev & cur:
        new = []  # hiç ortak video yoksa liste güvenilmez, bildirim atma
    for it in new:
        desc = it["desc"][:120] or "Videoyu açmak için dokun"
        notify("Yeni repost", f"{label(it['author'])}: {desc}", video_url(it["author"], it["id"]))

    # Kaldırılanlar. Güvenlik önlemleri:
    #  - liste eksik yüklendiyse kontrol atlanır,
    #  - yeni repost gelince listenin sonundan taşan en eski videolar "kaldırıldı" sayılmaz,
    #  - video art arda MISSING_BEFORE_REMOVED kontrolde yoksa bildirilir.
    removed: list[str] = []
    pending: list[str] = []
    if len(ids) >= min(0.8 * len(prev_list), len(prev_list) - 5):
        tail = set(prev_list[-len(new):]) if new else set()
        # Yüklenen listenin kapsadığı son konum: bundan sonrası bu kontrolde hiç yüklenmemiş sayılır
        last_known = max((i for i, x in enumerate(prev_list) if x in cur), default=-1)
        beyond: list[str] = []
        for idx, vid in enumerate(prev_list):
            if vid in cur:
                d["missing"].pop(vid, None)
                continue
            # Daha önce kayıp sayılan video listenin sonuna taşınır; onu atlama, saymaya devam et
            if vid not in d["missing"]:
                if idx > last_known:
                    beyond.append(vid)  # liste buraya kadar yüklenmedi, karar verme
                    continue
                if vid in tail:
                    continue  # sayfa sonundan taştı, sessizce bırak
            d["missing"][vid] = d["missing"].get(vid, 0) + 1
            if d["missing"][vid] >= MISSING_BEFORE_REMOVED:
                removed.append(vid)
                d["missing"].pop(vid, None)
            else:
                pending.append(vid)
        for vid in removed:
            author = d["info"].get(vid, "")
            notify("Repost kaldırıldı", f"{label(author)} videosunun repostunu geri aldı.", video_url(author or "_", vid))
        d["current"] = ids + pending + [x for x in beyond if x not in tail]
    else:
        log(f"Liste eksik yüklendi ({len(ids)}/{len(prev_list)}), kaldırma kontrolü atlandı.")
        d["current"] = ids + [v for v in prev_list if v not in cur]

    d["seen"] = sorted(seen | cur)
    save(d)
    log(f"Kontrol tamam: {len(ids)} repost, yeni {len(new)}, kaldırılan {len(removed)}")


def main() -> int:
    loop_min = int(os.environ.get("LOOP_MINUTES", "0"))
    every = int(os.environ.get("EVERY_MINUTES", "10"))
    end = time.time() + loop_min * 60
    d = load()
    while True:
        try:
            check_once(d)
        except Exception as e:
            log("Hata:", type(e).__name__)
        if time.time() + every * 60 > end:
            break
        time.sleep(every * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
