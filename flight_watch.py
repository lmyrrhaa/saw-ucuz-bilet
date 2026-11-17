#!/usr/bin/env python3
"""SAW Ucuz Bilet Avcısı
Sabiha Gökçen çıkışlı hafta sonu / uzun hafta sonu / resmi tatil
gidiş-dönüş biletlerini Aviasales (Travelpayouts) Data API'den tarar,
bölge bütçesinin altındakileri Telegram'a gönderir.

Ortam değişkenleri:
  TP_TOKEN            Travelpayouts API token
  TELEGRAM_BOT_TOKEN  BotFather'dan alınan token
  TELEGRAM_CHAT_ID    Mesajın gideceği chat id
  DRY_RUN=1           Telegram'a göndermeden ekrana yazar
"""
import csv
import datetime as dt
import json
import os
import sys
import time
import urllib.parse
from pathlib import Path

import requests
import yaml

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "data" / "notified.json"
HISTORY_FILE = ROOT / "data" / "price_history.csv"
CITIES_CACHE = ROOT / "data" / "cities.json"

API = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
CITIES_URL = "https://api.travelpayouts.com/data/en/cities.json"
WEEKDAYS_TR = ["Pzt", "Sal", "Çar", "Prş", "Cum", "Cmt", "Paz"]


# ---------- yardımcılar ----------
def to_date(v):
    return v if isinstance(v, dt.date) else dt.date.fromisoformat(str(v))


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def load_cities():
    """IATA şehir kodu -> (isim, ülke kodu). Haftada bir yenilenir."""
    fresh = CITIES_CACHE.exists() and (time.time() - CITIES_CACHE.stat().st_mtime) < 7 * 86400
    if not fresh:
        try:
            r = requests.get(CITIES_URL, timeout=60)
            r.raise_for_status()
            CITIES_CACHE.parent.mkdir(exist_ok=True)
            slim = {c["code"]: [c.get("name") or c["code"], c.get("country_code")] for c in r.json()}
            CITIES_CACHE.write_text(json.dumps(slim, ensure_ascii=False), encoding="utf-8")
        except Exception as e:
            print(f"[uyarı] şehir listesi indirilemedi: {e}", file=sys.stderr)
    return load_json(CITIES_CACHE, {})


def eur_try():
    for url in ("https://api.frankfurter.dev/v1/latest?base=EUR&symbols=TRY",
                "https://api.frankfurter.app/latest?from=EUR&to=TRY"):
        try:
            return float(requests.get(url, timeout=20).json()["rates"]["TRY"])
        except Exception:
            continue
    return None


# ---------- tarih pencereleri ----------
def build_windows(cfg, today):
    windows = []
    end = today + dt.timedelta(days=cfg["weekend_horizon_days"])
    d = today + dt.timedelta(days=1)
    while d <= end:
        for p in cfg["weekend_patterns"]:
            if d.weekday() == p["out"]:
                back = d + dt.timedelta(days=(p["back"] - p["out"]) % 7 or 7)
                windows.append({"label": p["name"], "out": d, "back": back})
        d += dt.timedelta(days=1)

    h_end = today + dt.timedelta(days=cfg["holiday_horizon_days"])
    for h in cfg.get("holiday_windows", []):
        out, back = to_date(h["out"]), to_date(h["back"])
        if today < out <= h_end:
            leave = h.get("leave", 0)
            label = f"🎉 {h['name']}" + (f" ({leave} gün izin)" if leave else "")
            windows.append({"label": label, "out": out, "back": back})

    # aynı tarih çifti hem hafta sonu hem tatilse tatil etiketini tut
    uniq = {}
    for w in windows:
        k = (w["out"], w["back"])
        if k not in uniq or w["label"].startswith("🎉"):
            uniq[k] = w
    return sorted(uniq.values(), key=lambda w: (w["out"], w["back"]))


# ---------- API ----------
def fetch(cfg, token, out, back):
    params = {
        "origin": cfg["origin"],
        "departure_at": out.isoformat(),
        "return_at": back.isoformat(),
        "one_way": "false",
        "direct": str(cfg["direct_only"]).lower(),
        "currency": cfg["currency"],
        "market": cfg["market"],
        "sorting": "price",
        "unique": "false",
        "limit": 1000,
    }
    for attempt in range(3):
        try:
            r = requests.get(API, params=params, headers={"X-Access-Token": token,
                             "Accept-Encoding": "gzip, deflate"}, timeout=30)
            if r.status_code == 429:
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            j = r.json()
            return j.get("data", []) if j.get("success") else []
        except Exception as e:
            print(f"[uyarı] {out}->{back}: {e}", file=sys.stderr)
            time.sleep(2)
    return []


# ---------- bütçe ----------
def region_of(country, cfg):
    for reg, codes in cfg["regions"].items():
        if country in codes:
            return reg
    return "uzun_mesafe"


def budget_for(city, country, cfg):
    if city in (cfg.get("city_budgets") or {}):
        return cfg["city_budgets"][city], "özel"
    reg = region_of(country, cfg)
    budget = cfg["budgets"][reg]
    if city in set(cfg.get("tier1_cities", [])):
        return budget, f"{reg} · T1"
    # Tier 2: bölge bütçesinin ekstra % altına inmeli
    budget *= 1 - cfg.get("tier2_extra_discount_pct", 15) / 100
    return budget, f"{reg} · T2"


# ---------- bildirim ----------
def gflights_link(origin, dest, out, back):
    q = f"Flights from {origin} to {dest} on {out} through {back}"
    return "https://www.google.com/travel/flights?q=" + urllib.parse.quote(q)


def fmt_deal(d, rate):
    try_txt = f" (~{d['price'] * rate:,.0f} TL)".replace(",", ".") if rate else ""
    out, back = d["out"], d["back"]
    nights = (back - out).days
    lines = [
        f"✈️ <b>{d['city_name']}</b> ({d['dest']}) — <b>{d['price']:.0f} €</b>{try_txt}",
        f"{d['label']} · {out:%d.%m} {WEEKDAYS_TR[out.weekday()]} → {back:%d.%m} "
        f"{WEEKDAYS_TR[back.weekday()]} · {nights} gece",
        f"{d['airline']} · bütçe {d['budget']:.0f} € ({d['region']})"
        + (f" · önceki bildirim {d['prev']:.0f} €" if d.get("prev") else ""),
        f"<a href=\"{d['link']}\">Aviasales</a> | "
        f"<a href=\"{gflights_link(d['origin'], d['dest'], out, back)}\">Google Flights</a>",
    ]
    return "\n".join(lines)


def send_telegram(text):
    if os.getenv("DRY_RUN") == "1":
        print("----- TELEGRAM -----\n" + text)
        return
    tok, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": text, "parse_mode": "HTML",
                            "disable_web_page_preview": "true"}, timeout=30)
    if not r.ok:
        print(f"[hata] Telegram: {r.text}", file=sys.stderr)


# ---------- ana akış ----------
def main(fetcher=None):
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    token = os.getenv("TP_TOKEN", "")
    if fetcher is None:
        if not token:
            sys.exit("TP_TOKEN tanımlı değil")
        fetcher = lambda o, b: fetch(cfg, token, o, b)

    today = dt.date.today()
    cities = load_cities()
    state = load_json(STATE_FILE, {})
    # süresi geçmiş kayıtları temizle
    state = {k: v for k, v in state.items() if to_date(k.split("|")[1]) >= today}

    windows = build_windows(cfg, today)
    print(f"{len(windows)} tarih penceresi taranıyor…")

    deals, history = {}, {}  # history: run başına şehir başı en ucuz
    now = dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M")
    for w in windows:
        for it in fetcher(w["out"], w["back"]):
            if cfg["direct_only"] and (it.get("transfers", 0) or it.get("return_transfers", 0)):
                continue
            if it.get("origin_airport", cfg["origin"]) != cfg["origin"]:
                continue
            dest = it["destination"]
            name, country = cities.get(dest, [dest, None])
            if country in cfg.get("exclude_countries", []):
                continue
            price = float(it["price"])
            budget, region = budget_for(dest, country, cfg)
            if dest not in history or price < history[dest][6]:
                history[dest] = [now, dest, name, country, w["out"], w["back"], round(price, 2), it.get("airline", "")]
            if price > budget:
                continue
            key = f"{dest}|{w['out']}|{w['back']}"
            if key in deals and deals[key]["price"] <= price:
                continue
            deals[key] = {
                "key": key, "origin": cfg["origin"], "dest": dest, "city_name": name,
                "price": price, "budget": budget, "region": region, "label": w["label"],
                "out": w["out"], "back": w["back"], "airline": it.get("airline", ""),
                "link": "https://www.aviasales.com" + it.get("link", ""),
            }
        time.sleep(0.25)

    # yeni veya belirgin şekilde ucuzlamış olanlar
    drop = 1 - cfg["renotify_drop_pct"] / 100
    fresh = []
    for k, d in deals.items():
        prev = state.get(k)
        if prev is None or d["price"] <= prev * drop:
            d["prev"] = prev
            fresh.append(d)
    # en iyi fırsat = bütçeye göre en düşük oran
    fresh.sort(key=lambda d: d["price"] / d["budget"])
    per_city, picked = {}, []
    for d in fresh:  # aynı şehir mesajı doldurmasın
        if per_city.get(d["dest"], 0) < cfg.get("max_per_city", 2):
            per_city[d["dest"]] = per_city.get(d["dest"], 0) + 1
            picked.append(d)
    fresh = picked[: cfg["max_alerts_per_run"]]

    print(f"{len(deals)} bütçe altı uçuş, {len(fresh)} yeni bildirim")
    if fresh:
        rate = eur_try()
        header = f"🔔 <b>SAW ucuz bilet — {len(fresh)} yeni fırsat</b>\n"
        chunk = header
        for d in fresh:
            block = fmt_deal(d, rate) + "\n\n"
            if len(chunk) + len(block) > 3800:   # Telegram 4096 karakter sınırı
                send_telegram(chunk)
                chunk = ""
            chunk += block
            state[d["key"]] = d["price"]
        send_telegram(chunk)

    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    new_file = not HISTORY_FILE.exists()
    with HISTORY_FILE.open("a", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        if new_file:
            wr.writerow(["checked_utc", "dest", "city", "country", "out", "back", "price_eur", "airline"])
        wr.writerows(sorted(history.values(), key=lambda r: r[6]))


if __name__ == "__main__":
    main()
