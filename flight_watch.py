#!/usr/bin/env python3
"""SAW Ucuz Bilet Avcısı
Sabiha Gökçen çıkışlı hafta sonu / uzun hafta sonu / resmi tatil
gidiş-dönüş biletlerini Aviasales (Travelpayouts) Data API'den ve
Pegasus'un fiyat takviminden (kampanyalar dahil) tarar,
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

from pegasus import Pegasus, month_chunks
from serpapi import SerpApi, allowance, pick_searches, save_usage
from ignav import run as ignav_run, special_watches, special_trips, long_haul

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "data" / "notified.json"
HISTORY_FILE = ROOT / "data" / "price_history.csv"
CITIES_CACHE = ROOT / "data" / "cities.json"
AIRPORTS_CACHE = ROOT / "data" / "airports.json"
SERP_USAGE = ROOT / "data" / "serpapi_usage.json"
SERP_CHECKED = ROOT / "data" / "serpapi_checked.json"
META_FILE = ROOT / "data" / "meta.json"
IGNAV_USAGE = ROOT / "data" / "ignav_usage.json"
MONTHLY_FILE = ROOT / "data" / "monthly_stats.json"
CITY_FILE = ROOT / "data" / "city_notified.json"   # şehir başına son bildirilen en iyi fiyat

# ---------- aylık toplu hesap (her ayın 1'inde Telegram raporu, bütçe ayarı için) ----------
STATS = {}


def stat(kind, key, name, price, budget, out, back, src):
    """Bu ay görülen en ucuz fiyatı ve bütçe altı gün sayısını tutar (bütçeden bağımsız)."""
    if price is None or not budget:
        return
    day = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date().isoformat()
    it = STATS.setdefault("items", {}).setdefault(f"{kind}|{key}", {
        "kind": kind, "name": name, "budget": budget, "min": None, "days": 0, "under_days": 0})
    it["budget"], it["name"] = budget, name
    if it["min"] is None or price < it["min"]:
        it.update({"min": round(float(price), 1), "out": str(out), "back": str(back), "src": src})
    if it.get("last_day") != day:
        it["last_day"], it["days"] = day, it["days"] + 1
    if price <= budget and it.get("last_under") != day:
        it["last_under"], it["under_days"] = day, it["under_days"] + 1


def monthly_report(month, st):
    """Geçen ayın özetini Telegram'a 3 mesaj halinde gönderir."""
    items = list((st.get("items") or {}).values())
    titles = {"sehir": "✈️ Kısa mesafe (gidiş-dönüş, direkt)", "tur": "🚆 Turlar",
              "uzun": "🌏 Uzun mesafe"}
    ig = (st.get("ignav_end") or 0) - (st.get("ignav_start") or 0)
    send_telegram(f"📊 <b>Aylık toplu hesap — {month}</b>\n"
                  f"Ignav: {ig} istek ≈ {ig * 0.002:.2f} $ · SerpApi: {st.get('serp_used', '?')} arama\n"
                  "Her satır: ayın en ucuzu / bütçe · bütçe altında geçen gün sayısı\n"
                  "Hedef sadece çok ucuz fiyatlar: ✅ hiç altına inmedi (normal) · 🟡 1-2 gün · "
                  "🔴 3+ gün altında (bütçe gevşek, düşürülmeli)")
    for kind in ("sehir", "tur", "uzun"):
        lst = sorted([i for i in items if i["kind"] == kind and i["min"] is not None],
                     key=lambda i: (-i["under_days"], i["min"] / i["budget"]))
        if not lst:
            continue
        lines = []
        for i in lst:
            mark = "✅" if i["under_days"] == 0 else ("🔴" if i["under_days"] >= 3 else "🟡")
            od = i.get("out", "")[5:].replace("-", ".")
            lines.append(f"{mark} {i['name']}: <b>{i['min']:.0f}€</b> / {i['budget']:.0f}€ · "
                         f"{i['under_days']}/{i['days']} gün · {od} {i.get('src', '')}")
        head, body = lines[:8], lines[8:]
        msg = f"<b>{titles[kind]}</b>\n" + "\n".join(head)
        if body:
            msg += "\n<blockquote expandable>" + "\n".join(body) + "</blockquote>"
        if len(msg) > 4000:   # Telegram sınırı: fazlasını kes ama etiketi kapat
            msg = msg[:3950].rsplit("\n", 1)[0] + ("</blockquote>" if body else "") + "\n…"
        send_telegram(msg)


IGNAV_CACHE = ROOT / "data" / "ignav_cache.json"
SPECIAL_STATE = ROOT / "data" / "special.json"
LONGHAUL_CACHE = ROOT / "data" / "longhaul_cache.json"
PENDING_FILE = ROOT / "data" / "pending.json"

API = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
CITIES_URL = "https://api.travelpayouts.com/data/en/cities.json"
AIRPORTS_URL = "https://api.travelpayouts.com/data/en/airports.json"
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


def load_airports():
    """Havalimanı kodu -> şehir kodu (örn. STN -> LON, BGY -> MIL)."""
    fresh = AIRPORTS_CACHE.exists() and (time.time() - AIRPORTS_CACHE.stat().st_mtime) < 7 * 86400
    if not fresh:
        try:
            r = requests.get(AIRPORTS_URL, timeout=60)
            r.raise_for_status()
            slim = {a["code"]: a.get("city_code") or a["code"] for a in r.json()}
            AIRPORTS_CACHE.write_text(json.dumps(slim), encoding="utf-8")
        except Exception as e:
            print(f"[uyarı] havalimanı listesi indirilemedi: {e}", file=sys.stderr)
    return load_json(AIRPORTS_CACHE, {})


def pegasus_fares(cfg, windows, today):
    """{'out': {tarih: {şehir: (fiyat, kampanya, port)}}, 'back': {...}}"""
    pg = Pegasus(cfg["origin"], cfg["currency"].upper(), cfg.get("pegasus_delay_sec", 0.4))
    airports = load_airports()
    try:
        dests = pg.destinations()
    except Exception as e:
        print(f"[uyarı] Pegasus rota listesi alınamadı: {e}", file=sys.stderr)
        return None
    need_out = {w["out"] for w in windows}
    need_back = {w["back"] for w in windows}
    out_starts, back_starts = month_chunks(need_out, today), month_chunks(need_back, today)
    res = {"out": {}, "back": {}}

    def put(side, day, city, price, camp, port):
        m = res[side].setdefault(day, {})
        if city not in m or price < m[city][0]:
            m[city] = (price, camp, port)

    t0 = time.time()
    for port, _country in dests:
        city = airports.get(port, port)
        if city in cfg.get("exclude_cities", []):
            continue
        for st in out_starts:
            for day, (p, camp) in pg.calendar(cfg["origin"], port, st).items():
                if day in need_out:
                    put("out", day, city, p, camp, port)
        for st in back_starts:
            for day, (p, camp) in pg.calendar(port, cfg["origin"], st).items():
                if day in need_back:
                    put("back", day, city, p, camp, port)
        if pg.errors > 20 and pg.errors > pg.calls / 2:
            print("[uyarı] Pegasus çok fazla hata veriyor, durduruluyor", file=sys.stderr)
            break
    print(f"Pegasus: {len(dests)} rota, {pg.calls} istek, {pg.errors} hata, {time.time()-t0:.0f} sn")
    return res


_FX = {}


def eur_try():
    """EUR/TRY kuru. Başarılı olunca kaydedilir; servis çökerse en fazla 3 günlük son kur kullanılır."""
    if "rate" in _FX:
        return _FX["rate"]
    fx_file = ROOT / "data" / "fx.json"
    for url in ("https://api.frankfurter.dev/v1/latest?base=EUR&symbols=TRY",
                "https://api.frankfurter.app/latest?from=EUR&to=TRY"):
        try:
            rate = float(requests.get(url, timeout=20).json()["rates"]["TRY"])
            fx_file.parent.mkdir(exist_ok=True)
            fx_file.write_text(json.dumps({"rate": rate, "ts": dt.datetime.now(dt.timezone.utc).isoformat()}))
            _FX["rate"] = rate
            return rate
        except Exception:
            continue
    saved = load_json(fx_file, {})
    if saved.get("rate"):
        age_h = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(saved["ts"])).total_seconds() / 3600
        if age_h <= 72:
            print(f"[uyarı] kur servisi yanıt vermedi, {age_h:.0f} saatlik kayıtlı kur kullanılıyor", file=sys.stderr)
            _FX["rate"] = saved["rate"]
            return saved["rate"]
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

    # köprü tatilleri: resmi tatile 1 gün izin ekleyerek en az 4 günlük boşluk yakalayan gidiş-dönüşler
    hol = {}
    for ph in cfg.get("public_holidays", []):
        d0, d1 = to_date(ph["start"]), to_date(ph.get("end", ph["start"]))
        while d0 <= d1:
            hol.setdefault(d0, ph["name"])
            d0 += dt.timedelta(days=1)
    off = lambda d: d.weekday() >= 5 or d in hol
    for h in sorted(hol):
        for k in range(-4, 5):
            L = h + dt.timedelta(days=k)
            if off(L):
                continue
            free = lambda d: off(d) or d == L
            a_, b_ = L, L
            while free(a_ - dt.timedelta(days=1)):
                a_ -= dt.timedelta(days=1)
            while free(b_ + dt.timedelta(days=1)):
                b_ += dt.timedelta(days=1)
            if not (a_ <= h <= b_) or (b_ - a_).days < 3 or not (today < a_ <= h_end):
                continue
            names = " + ".join(dict.fromkeys(hol[x] for x in sorted(hol) if a_ <= x <= b_))
            windows.append({"label": f"🎉 Köprü · {names} ({WEEKDAYS_TR[L.weekday()]} 1 gün izin)",
                            "out": a_, "back": b_})

    # aynı tarih çifti hem hafta sonu hem tatilse tatil etiketini tut
    uniq = {}
    for w in windows:
        k = (w["out"], w["back"])
        if k not in uniq or w["label"].startswith("🎉"):
            uniq[k] = w
    return sorted(uniq.values(), key=lambda w: (w["out"], w["back"]))


# ---------- API ----------
AV = {"t0": None, "n429": 0, "off": False}   # Aviasales hız sınırı koruması


def api_get(token, params, tag):
    """Aviasales isteği. Hız sınırına (429) takılırsa ya da toplam süre 6 dakikayı geçerse
    bu çalışmada kalan Aviasales istekleri atlanır (tarama kilitlenmesin)."""
    if AV["t0"] is None:
        AV["t0"] = time.time()
    if AV["off"]:
        return []
    if time.time() - AV["t0"] > 360:
        AV["off"] = True
        print("[uyarı] Aviasales süre sınırı (6 dk) doldu, kalan istekler atlandı", file=sys.stderr)
        return []
    base = {"sorting": "price", "unique": "false", "limit": 1000}
    for attempt in range(3):
        try:
            r = requests.get(API, params={**base, **params}, headers={"X-Access-Token": token,
                             "Accept-Encoding": "gzip, deflate"}, timeout=30)
            if r.status_code == 429:
                AV["n429"] += 1
                if AV["n429"] >= 6:
                    AV["off"] = True
                    print("[uyarı] Aviasales hız sınırı (429), bu çalışmada kalan istekler atlandı",
                          file=sys.stderr)
                    return []
                time.sleep(3 * (attempt + 1))
                continue
            r.raise_for_status()
            j = r.json()
            time.sleep(0.25)
            return j.get("data", []) if j.get("success") else []
        except Exception as e:
            print(f"[uyarı] {tag}: {e}", file=sys.stderr)
            time.sleep(2)
    return []


class Api:
    """Gidiş-dönüş + iki ayrı tek yön (kampanyalı tek yön biletleri yakalamak için)."""

    def __init__(self, cfg, token):
        self.cfg, self.token = cfg, token
        self.common = {"direct": str(cfg["direct_only"]).lower(),
                       "currency": cfg["currency"], "market": cfg["market"]}

    def round_trip(self, out, back):
        return api_get(self.token, {**self.common, "origin": self.cfg.get("search_origin", self.cfg["origin"]),
                       "departure_at": out.isoformat(), "return_at": back.isoformat(),
                       "one_way": "false"}, f"RT {out}->{back}")

    def long_haul_month(self, dest, month):
        """Uzun mesafe: aktarmalı (Çin/Körfez havayolları dahil) gidiş-dönüşler, gidiş ayına göre."""
        lh = self.cfg.get("long_haul") or {}
        return api_get(self.token, {"currency": self.cfg["currency"], "market": self.cfg["market"],
                       "origin": self.cfg.get("search_origin", self.cfg["origin"]), "destination": dest,
                       "departure_at": month, "one_way": "false", "direct": "false"},
                       f"LH {dest} {month}")

    def _month_pages(self, side, month):
        rows = []
        for page in range(1, self.cfg.get("one_way_max_pages", 5) + 1):
            data = api_get(self.token, {**self.common, side: self.cfg.get("search_origin", self.cfg["origin"]),
                           "departure_at": month, "one_way": "true", "page": page},
                           f"OW {side} {month} p{page}")
            rows += data
            if len(data) < 1000:
                break
        return rows

    def one_way_out(self, month):   # SAW -> her yer, ay bazında
        return self._month_pages("origin", month)

    def one_way_back(self, month):  # her yer -> SAW, ay bazında
        return self._month_pages("destination", month)


# ---------- bütçe ----------
def region_of(country, cfg):
    for reg, codes in cfg["regions"].items():
        if country in codes:
            return reg
    return "uzun_mesafe"


AIRLINES = {"CZ": "China Southern", "MU": "China Eastern", "CA": "Air China", "HU": "Hainan",
            "3U": "Sichuan", "ZH": "Shenzhen", "MF": "Xiamen", "KE": "Korean Air", "OZ": "Asiana",
            "QR": "Qatar", "EK": "Emirates", "EY": "Etihad", "TK": "THY", "PC": "Pegasus", "VF": "AJet",
            "FZ": "flydubai", "G9": "Air Arabia", "J9": "Jazeera", "SV": "Saudia", "WY": "Oman Air",
            "GF": "Gulf Air", "MS": "EgyptAir", "AI": "Air India", "UL": "SriLankan", "TG": "THAI",
            "SQ": "Singapore", "MH": "Malaysia", "VN": "Vietnam Airlines", "D7": "AirAsia X",
            "LH": "Lufthansa", "AF": "Air France", "KL": "KLM", "BA": "British Airways", "AY": "Finnair",
            "LO": "LOT", "JL": "JAL", "NH": "ANA", "CX": "Cathay", "BR": "EVA Air", "CI": "China Airlines",
            "ET": "Ethiopian", "KU": "Kuwait Airways", "RJ": "Royal Jordanian", "PS": "UIA", "A3": "Aegean"}


def airline_name(code):
    return AIRLINES.get(code, code)


def lh_budget_for(city, country, cfg):
    """Uzun mesafe: şehre özel bütçe varsa onu kullan."""
    b = ((cfg.get("long_haul") or {}).get("budgets") or {}).get(city)
    if b:
        return float(b), "uzun mesafe"
    return budget_for(city, country, cfg)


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
    origin = "Istanbul" if origin == "IST" else origin
    q = (f"Flights from {origin} to {dest} on {out} through {back}" if back
         else f"One way flights from {origin} to {dest} on {out}")
    return "https://www.google.com/travel/flights?q=" + urllib.parse.quote(q)


AP_NAMES = {"TLL": "Tallinn", "MQM": "Mardin", "GZT": "Gaziantep", "DIY": "Diyarbakır", "GNY": "Şanlıurfa",
            "BAL": "Batman", "ADF": "Adıyaman", "SAW": "Sabiha Gökçen", "IST": "İstanbul Havalimanı"}
CITY_COUNTRY = {}   # main() doldurur: şehir kodu -> ülke kodu (bayrak için)
MONTHS_TR = ["Oca", "Şub", "Mar", "Nis", "May", "Haz", "Tem", "Ağu", "Eyl", "Eki", "Kas", "Ara"]
SEP = "┈┈┈┈┈┈┈┈┈┈┈┈┈┈"


def flag(dest):
    if dest.startswith("TOUR-"):
        return "🚆"
    cc = CITY_COUNTRY.get(dest) or ""
    if len(cc) != 2 or not cc.isalpha():
        return "✈️"
    return "".join(chr(0x1F1E6 + ord(ch) - 65) for ch in cc.upper())


def day_txt(d):
    return f"{WEEKDAYS_TR[d.weekday()]} {d.day} {MONTHS_TR[d.month - 1]}"


def tl(eur, rate):
    return f"{eur * rate:,.0f} TL".replace(",", ".") if rate else ""


def fmt_deal(d, rate):
    """Tek fırsat kartı."""
    out, back = d["out"], d["back"]
    pct = (1 - d["price"] / d["budget"]) * 100
    badge = "🔥" if pct >= 40 else ("💚" if pct >= 25 else "👍")
    bar = "▰" * max(1, min(5, round(pct / 10))) + "▱" * (5 - max(1, min(5, round(pct / 10))))
    tour = d["dest"].startswith("TOUR-")
    title = d["city_name"].replace("🚆 ", "") if tour else d["city_name"]
    code = "" if tour else f" <code>{d['dest']}</code>"
    when = (f"📅 {day_txt(out)} → {day_txt(back)} · {(back - out).days} gece" if back
            else f"📅 {day_txt(out)} · <b>tek yön</b>")
    lines = [
        f"{flag(d['dest'])} <b>{title}</b>{code}",
        f"💶 <b>{d['price']:.0f} €</b>" + (f"  ≈ {tl(d['price'], rate)}" if rate else ""),
        f"{badge} bütçeden <b>%{pct:.0f}</b> ucuz {bar}  <i>(bütçe {d['budget']:.0f} €)</i>",
        when,
        f"{d['label']}",
    ]
    if d.get("airline"):
        lines.append(f"🛫 {d['airline']}")
    lines.append(f"<i>{d['kind']}</i>")
    if d.get("prev"):
        lines.append(f"📉 önceki bildirim {d['prev']:.0f} € → şimdi {d['price']:.0f} €")
    if d.get("live"):
        lines.append(f"🔗 <a href=\"{d['link']}\">Google Flights'ta aç</a>")
    else:
        src = "Pegasus" if "flypgs" in d["link"] else "Aviasales"
        lines.append(f"🔗 <a href=\"{d['link']}\">{src}</a> · "
                     f"<a href=\"{gflights_link(d['origin'], d['dest'], out, back)}\">Google Flights</a>")
    return "\n".join(lines)


def digest_header(title, groups):
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=3)))
    n_dates = sum(1 + len(o) for _b, o in groups)
    best = min((b for b, _o in groups), key=lambda b: b["price"])
    name = best["city_name"].replace("🚆 ", "")
    return (f"{title}\n<i>{day_txt(now.date())} · {now:%H:%M}</i>\n"
            f"📍 {len(groups)} yer · {n_dates} tarih · en ucuz <b>{name} {best['price']:.0f} €</b>\n"
            f"{SEP}\n\n")


def send_telegram(text):
    if os.getenv("DRY_RUN") == "1":
        print("----- TELEGRAM -----\n" + text)
        return
    tok, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    for attempt in range(3):
        r = requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": text, "parse_mode": "HTML",
                                "disable_web_page_preview": "true"}, timeout=30)
        if r.ok:
            time.sleep(1.5)            # gruplarda dakikada 20 mesaj sınırı: art arda mesajlar kaybolmasın
            return
        if r.status_code == 429:       # çok hızlı gönderim: Telegram'ın istediği kadar bekle, tekrar dene
            wait = (r.json().get("parameters") or {}).get("retry_after", 5)
            time.sleep(wait + 1)
            continue
        print(f"[hata] Telegram: {r.text}", file=sys.stderr)
        if "parse" in r.text.lower():  # HTML biçim hatası: biçimsiz düz metin olarak gönder
            import re
            plain = re.sub(r"<[^>]+>", "", text)
            requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                          data={"chat_id": chat, "text": plain, "disable_web_page_preview": "true"}, timeout=30)
        return


# ---------- ana akış ----------
def main(api=None):
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    # tek seferlik komutlar: data/once.json ({"preview": true, "burst": true}) — okunur ve silinir
    once_file = ROOT / "data" / "once.json"
    once = load_json(once_file, {})
    if once_file.exists():
        once_file.unlink()
    if once.get("burst"):      # günün kalan Ignav hakkının tamamını bu çalışmada kullan
        cfg["ignav_burst_runs"] = 1000
        cfg.setdefault("long_haul", {})["daily_requests"] = 40 * cfg.get("runs_per_day", 7)
    if api is None:
        token = os.getenv("TP_TOKEN", "")
        if not token:
            sys.exit("TP_TOKEN tanımlı değil")
        api = Api(cfg, token)

    today = dt.date.today()
    cities = load_cities()
    CITY_COUNTRY.update({k: v[1] for k, v in cities.items() if isinstance(v, (list, tuple)) and len(v) > 1})
    # havalimanı koduyla takip edilen yerlere (KEF, GYD, PRG...) şehir adı/ülke eşle
    _ap = load_airports()
    _codes = (list(cfg.get("ignav_airports", [])) + list((cfg.get("long_haul") or {}).get("cities", []))
              + [c for r in (cfg.get("tours") or {}).get("regions") or [] for c in r["cities"]])
    for _c in _codes:
        if _c not in cities and _ap.get(_c) in cities:
            cities[_c] = cities[_ap[_c]]
    state = load_json(STATE_FILE, {})
    # süresi geçmiş kayıtları temizle
    state = {k: v for k, v in state.items() if to_date(k.split("|")[1]) >= today}
    ow_ratio = cfg.get("one_way_budget_ratio", 0.5)

    def deal_key(c, out, back):
        return f"{c}|{out}|{back if back else 'OW'}"

    windows = build_windows(cfg, today)
    print(f"{len(windows)} tarih penceresi taranıyor…")
    origin = cfg["origin"]                       # Ignav kısa mesafe kalkışı (SAW)
    search_origin = cfg.get("search_origin", origin)  # Aviasales/Google: IST = SAW + İstanbul Havalimanı
    origins_ok = set(cfg.get("origin_airports", [origin]))

    def direct_ok(it, *keys):
        return not cfg["direct_only"] or not any(it.get(k, 0) for k in keys)

    # tek yön önbellekleri: tarih -> şehir -> en ucuz kayıt
    ow_out, ow_back = {}, {}
    raw = {"out": 0, "back": 0, "back_dest_airports": {}}
    if cfg.get("one_way_combos", True):
        months = sorted({d.strftime("%Y-%m") for w in windows for d in (w["out"], w["back"])})
        need_out = {w["out"] for w in windows}
        need_back = {w["back"] for w in windows}
        for mo in months:
            for it in api.one_way_out(mo):
                raw["out"] += 1
                day = to_date(it["departure_at"][:10])
                if day not in need_out or it.get("origin_airport") not in origins_ok or not direct_ok(it, "transfers"):
                    continue
                m, c = ow_out.setdefault(day, {}), it["destination"]
                if c not in m or it["price"] < m[c]["price"]:
                    m[c] = it
            for it in api.one_way_back(mo):
                raw["back"] += 1
                da = it.get("destination_airport")
                raw["back_dest_airports"][da] = raw["back_dest_airports"].get(da, 0) + 1
                day = to_date(it["departure_at"][:10])
                if day not in need_back or da not in origins_ok or not direct_ok(it, "transfers"):
                    continue
                m, c = ow_back.setdefault(day, {}), it["origin"]
                if c not in m or it["price"] < m[c]["price"]:
                    m[c] = it
        print(f"tek yön ham: {raw['out']} gidiş, {raw['back']} dönüş {raw['back_dest_airports']}")
        print(f"tek yön filtreli: {sum(map(len, ow_out.values()))} gidiş, "
              f"{sum(map(len, ow_back.values()))} dönüş")

    pg = None
    hour = dt.datetime.now(dt.timezone.utc).hour
    if cfg.get("pegasus", True) and (os.getenv("FORCE_PEGASUS") == "1"
                                     or os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
                                     or hour in cfg.get("pegasus_utc_hours", [5, 17])):
        pg = pegasus_fares(cfg, windows, today) if not hasattr(api, "pegasus") else api.pegasus(windows)

    deals, history = {}, {}  # history: run başına şehir başı en ucuz
    STATS.clear()
    STATS.update(load_json(MONTHLY_FILE, {}))
    tr_month = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).strftime("%Y-%m")
    if not STATS.get("month"):
        STATS.update({"month": tr_month, "items": {}, "started": today.isoformat(),
                      "ignav_start": load_json(IGNAV_USAGE, {}).get("total", 0)})
    cand_by_window = {}  # SerpApi için: (out, back, label) -> [(oran, havalimanı)]
    factor = cfg.get("serpapi_candidate_factor", 1.6)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    for w in windows:
        cands = {}  # şehir -> en ucuz seçenek
        for it in api.round_trip(w["out"], w["back"]):
            if it.get("origin_airport", origin) not in origins_ok or not direct_ok(it, "transfers", "return_transfers"):
                continue
            c = it["destination"]
            if c not in cands or it["price"] < cands[c]["price"]:
                cands[c] = {"price": float(it["price"]), "airline": it.get("airline", ""),
                            "kind": "gidiş-dönüş", "airport": it.get("destination_airport") or c,
                            "link": "https://www.aviasales.com" + it.get("link", "")}
        outs, backs = ow_out.get(w["out"], {}), ow_back.get(w["back"], {})
        for c in outs.keys() & backs.keys():
            a, b = outs[c], backs[c]
            p = float(a["price"]) + float(b["price"])
            if c not in cands or p < cands[c]["price"]:
                cands[c] = {"price": p, "airline": f"{a.get('airline','')}+{b.get('airline','')}",
                            "kind": f"2× tek yön ({a['price']:.0f}€ + {b['price']:.0f}€)",
                            "airport": a.get("destination_airport") or c,
                            "link": "https://www.aviasales.com" + a.get("link", "")}

        if pg:
            po, pb = pg["out"].get(w["out"], {}), pg["back"].get(w["back"], {})
            for c in po.keys() & pb.keys():
                (p1, k1, a1), (p2, k2, a2) = po[c], pb[c]
                p = p1 + p2
                if c not in cands or p < cands[c]["price"]:
                    tag = " 🔥kampanya" if (k1 or k2) else ""
                    cands[c] = {"price": p, "airline": "PC", "kind": f"Pegasus {p1:.0f}€ + {p2:.0f}€{tag}",
                                "airport": a1,
                                "link": "https://www.flypgs.com/"}

        for dest, cd in cands.items():
            name, country = cities.get(dest, [dest, None])
            if country in cfg.get("exclude_countries", []) or dest in cfg.get("exclude_cities", []):
                continue
            price = cd["price"]
            budget, region = budget_for(dest, country, cfg)
            if dest not in history or price < history[dest][6]:
                history[dest] = [now, dest, name, country, w["out"], w["back"], round(price, 2), cd["airline"]]
            stat("sehir", dest, name, price, budget, w["out"], w["back"], "Aviasales")
            if (price <= budget * factor and cd.get("airport")
                    and dest not in cfg.get("serpapi_exclude_cities", [])):
                cand_by_window.setdefault((w["out"], w["back"], w["label"]), []).append(
                    (price / budget, cd["airport"]))
            if price > budget:
                continue
            key = f"{dest}|{w['out']}|{w['back']}"
            deals[key] = {
                "key": key, "origin": search_origin, "dest": dest, "city_name": name,
                "price": price, "budget": budget, "region": region, "label": w["label"],
                "out": w["out"], "back": w["back"], "airline": cd["airline"],
                "kind": cd["kind"] + " · önbellek, doğrulanmadı", "link": cd["link"], "live": False,
            }

    # ---------- tek yön gidiş fırsatları (Aviasales önbelleği) ----------
    if cfg.get("one_way_alerts", True):
        out_label = {}
        for w in windows:
            out_label.setdefault(w["out"], w["label"])
        for day, m in ow_out.items():
            for c, it in m.items():
                name, country = cities.get(c, [c, None])
                if country in cfg.get("exclude_countries", []) or c in cfg.get("exclude_cities", []):
                    continue
                budget, region = budget_for(c, country, cfg)
                budget *= ow_ratio
                price = float(it["price"])
                if price <= budget * factor:
                    cand_by_window.setdefault((day, None, out_label[day]), []).append(
                        (price / budget, it.get("destination_airport") or c))
                if price > budget:
                    continue
                key = deal_key(c, day, None)
                deals[key] = {
                    "key": key, "origin": search_origin, "dest": c, "city_name": name,
                    "price": price, "budget": budget, "region": region, "label": out_label[day],
                    "out": day, "back": None, "airline": it.get("airline", ""),
                    "kind": "tek yön · önbellek, doğrulanmadı",
                    "link": "https://www.aviasales.com" + it.get("link", ""), "live": False,
                }

    # ---------- Aviasales uzun mesafe (aktarmalı; Çin/Körfez havayolları dahil) — günde bir kez ----------
    lh_cfg = cfg.get("long_haul") or {}
    meta_lh = load_json(META_FILE, {})
    tr_today = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date().isoformat()
    lh_cands = []   # Google doğrulaması için: (oran, şehir, havalimanı, gidiş, dönüş)
    lh_avia_cache = ROOT / "data" / "longhaul_aviasales.json"
    lh_avia = load_json(lh_avia_cache, {})
    if lh_cfg.get("aviasales", True) and lh_cfg.get("cities") and hasattr(api, "long_haul_month") and (
            meta_lh.get("lh_aviasales_day") != tr_today or os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"):
        months = sorted({(today + dt.timedelta(days=31 * k)).strftime("%Y-%m")
                         for k in range(lh_cfg.get("months_ahead", 7))}
                        | {str(w["start"])[:7] for w in lh_cfg.get("windows") or []})
        lh_avia = {}
        for c in lh_cfg["cities"]:
            for mo in months:
                for it in api.long_haul_month(c, mo):
                    if it.get("origin_airport") not in origins_ok or not it.get("return_at"):
                        continue
                    if max(it.get("transfers", 0), it.get("return_transfers", 0)) > lh_cfg.get("max_stops", 1):
                        continue
                    o_d, b_d = to_date(it["departure_at"][:10]), to_date(it["return_at"][:10])
                    nights = (b_d - o_d).days
                    lo, hi = (lh_cfg.get("night_ranges") or {}).get(
                        c, [lh_cfg.get("min_nights", 6), lh_cfg.get("max_nights", 15)])
                    if not (lo <= nights <= hi):
                        continue
                    k = f"{c}|{o_d}|{b_d}"
                    if k not in lh_avia or it["price"] < lh_avia[k]["price"]:
                        lh_avia[k] = {"price": float(it["price"]), "airline": it.get("airline", ""),
                                      "stops": max(it.get("transfers", 0), it.get("return_transfers", 0)),
                                      "airport": it.get("destination_airport") or c,
                                      "link": "https://www.aviasales.com" + it.get("link", "")}
                time.sleep(0.2)
        lh_avia_cache.write_text(json.dumps(lh_avia, separators=(",", ":")))
        meta_lh["lh_aviasales_day"] = tr_today
        META_FILE.write_text(json.dumps(meta_lh, indent=1), encoding="utf-8")
        print(f"Aviasales uzun mesafe: {len(lh_avia)} gidiş-dönüş (aktarmalı dahil)")
    for k, v in lh_avia.items():
        c, o_s, b_s = k.split("|")
        o_d, b_d = to_date(o_s), to_date(b_s)
        if o_d <= today:
            continue
        name, country = cities.get(c, [c, None])
        budget, region = lh_budget_for(c, country, cfg)
        stat("uzun", c, name, v["price"], budget, o_d, b_d, "Aviasales")
        if v["price"] <= budget * lh_cfg.get("google_factor", 1.3):
            lh_cands.append((v["price"] / budget, c, v["airport"], o_d, b_d))
        if v["price"] > budget:
            continue
        stops_txt = "aktarmasız" if v["stops"] == 0 else f"{v['stops']} aktarma"
        key = deal_key(c, o_d, b_d)
        deals[key] = {
            "key": key, "origin": search_origin, "dest": c, "city_name": name, "price": v["price"],
            "budget": budget, "region": region, "label": f"🌏 Uzun mesafe · {(b_d - o_d).days} gece",
            "out": o_d, "back": b_d, "airline": airline_name(v["airline"]),
            "kind": f"Aviasales · {stops_txt} · önbellek, doğrulanmadı", "link": v["link"], "live": False,
        }

    # ---------- Ignav: AJet/Pegasus dahil günlük fiyat takvimi (kampanya avcısı) ----------
    ig_key = os.getenv("IGNAV_KEY", "")
    special_res, lh_res, trip_res = [], [], []
    if ig_key and cfg.get("ignav", True):
        special_res, sp_used = special_watches(cfg, ig_key, IGNAV_USAGE, SPECIAL_STATE)
        trip_res, tr_used = special_trips(cfg, ig_key, IGNAV_USAGE, SPECIAL_STATE)
        sp_used += tr_used
        lh_res, lh_used = long_haul(cfg, ig_key, today, IGNAV_USAGE, LONGHAUL_CACHE)
        igd = ignav_run(cfg, ig_key, origin, windows, today, IGNAV_USAGE, IGNAV_CACHE,
                        reserved=sp_used + lh_used)
        rate_try = eur_try()
        if not rate_try:
            print("[uyarı] EUR/TRY kuru alınamadı, Ignav fiyatları kullanılamıyor", file=sys.stderr)
        else:
            ap2city = load_airports()
            ow_label = {}
            for w in windows:
                ow_label.setdefault(w["out"], w["label"])

            main_aps = set(cfg.get("ignav_airports", []))

            def by_city(m):  # {havalimanı: (fiyat_try, ts)} -> {şehir: (fiyat_eur, havalimanı, ts)}
                res = {}
                for ap, (p, ts) in m.items():
                    if ap not in main_aps:      # sadece tur için taranan şehirler normal fırsat olmaz
                        continue
                    c = ap2city.get(ap, ap)
                    if c not in res or p / rate_try < res[c][0]:
                        res[c] = (p / rate_try, ap, ts)
                return res

            def age_txt(ts):
                h = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(ts)).total_seconds() / 3600
                return f"{h:.0f} sa önce" if h >= 1 else "az önce"

            def add_deal(c, out, back, price, budget, region, label, kind, airline=""):
                name, _ = cities.get(c, [c, None])
                key = deal_key(c, out, back)
                if key in deals and deals[key].get("live") and deals[key]["price"] <= price:
                    return
                deals[key] = {
                    "key": key, "origin": search_origin, "dest": c, "city_name": name, "price": price,
                    "budget": budget, "region": region, "label": label, "out": out, "back": back,
                    "airline": airline, "kind": kind, "live": True, "src": "ignav",
                    "link": gflights_link(search_origin, c, out, back),
                }

            def skip(c, country):
                return country in cfg.get("exclude_countries", []) or c in cfg.get("exclude_cities", [])

            # tek yön gidiş
            for day, m in (igd["out"].items() if cfg.get("one_way_alerts", True) else []):
                if day not in ow_label:
                    continue
                for c, (price, ap, ts) in by_city(m).items():
                    name, country = cities.get(c, [c, None])
                    if skip(c, country):
                        continue
                    budget, region = budget_for(c, country, cfg)
                    budget *= ow_ratio
                    if price <= budget:
                        add_deal(c, day, None, price, budget, region, ow_label[day],
                                 f"🟢 Ignav canlı takvim · tek yön · {ap} ({age_txt(ts)})")
            # gidiş-dönüş = iki tek yön
            for w in windows:
                po, pb = by_city(igd["out"].get(w["out"], {})), by_city(igd["back"].get(w["back"], {}))
                for c in po.keys() & pb.keys():
                    name, country = cities.get(c, [c, None])
                    if skip(c, country):
                        continue
                    p = po[c][0] + pb[c][0]
                    budget, region = budget_for(c, country, cfg)
                    if c not in history or p < history[c][6]:
                        history[c] = [now, c, name, country, w["out"], w["back"], round(p, 2), "Ignav"]
                    stat("sehir", c, name, p, budget, w["out"], w["back"], "Ignav")
                    if p <= budget:
                        add_deal(c, w["out"], w["back"], p, budget, region, w["label"],
                                 f"🟢 Ignav canlı takvim · {po[c][0]:.0f}€ + {pb[c][0]:.0f}€ "
                                 f"({age_txt(min(po[c][2], pb[c][2]))})")
            # çok şehirli turlar: A şehrine uç, aradaki şehirleri trenle gez, B şehrinden dön
            tours = cfg.get("tours") or {}
            for tw in tours.get("windows") or []:
                ws_, we_ = to_date(tw["start"]), to_date(tw["end"])
                for reg in tours.get("regions") or []:
                    d = max(ws_, today + dt.timedelta(days=1))
                    while d <= we_:
                        b = d + dt.timedelta(days=tw["nights"])
                        po, pb = igd["out"].get(d, {}), igd["back"].get(b, {})
                        for A in reg["cities"]:
                            for B in reg["cities"]:
                                if A not in po or B not in pb:
                                    continue
                                if A == B and not tours.get("allow_same_city", False):
                                    continue
                                p = (po[A][0] + pb[B][0]) / rate_try
                                bud = (tw.get("budgets") or {}).get(reg["name"], reg["budget"])
                                stat("tur", f"{reg['name']}|{tw['name']}", f"{reg['name']} · {tw['name']}",
                                     p, bud, d, b, f"{A}→{B}")
                                if p > bud:
                                    continue
                                nm = lambda c: cities.get(ap2city.get(c, c), [c])[0]
                                key = f"TOUR-{reg['name']}|{d}|{b}"
                                if key in deals and deals[key]["price"] <= p:
                                    continue      # aynı tarihler için en ucuz giriş/çıkış ikilisi kalsın
                                deals[key] = {
                                    "key": key, "origin": search_origin, "dest": f"TOUR-{reg['name']}",
                                    "city_name": f"🚆 {reg['name']} turu", "price": p, "budget": bud,
                                    "region": "tur", "label": f"🧳 {tw['name']}", "out": d, "back": b,
                                    "airline": "",
                                    "kind": ("🧭 <b>Plan</b> (çok şehirli tur: bir şehre uç, trenle gez, başka şehirden dön)\n"
                                             f"1️⃣ ✈️ İstanbul → <b>{nm(A)}</b> · {day_txt(d)} · {po[A][0] / rate_try:.0f}€\n"
                                             f"2️⃣ 🚆 {' → '.join(nm(x) for x in [A] + [x for x in reg['cities'] if x not in (A, B)] + [B])}"
                                             " (tren/otobüs, kendin ayarlarsın)\n"
                                             f"3️⃣ ✈️ <b>{nm(B)}</b> → İstanbul · {day_txt(b)} · {pb[B][0] / rate_try:.0f}€\n"
                                             "💡 Fiyat = 2 uçuşun toplamı, tren dahil değil. Biletleri ayrı ayrı tek yön al."),
                                    "live": True, "src": "ignav",
                                    "link": gflights_link(search_origin, ap2city.get(A, A), d, None),
                                }
                        d += dt.timedelta(days=1)

            # uzun mesafe gidiş-dönüş (İstanbul'un iki havalimanı, 1 aktarmaya kadar)
            for c, o_d, b_d, p_try, ts, label in lh_res:
                name, country = cities.get(c, [c, None])
                if skip(c, country):
                    continue
                p = p_try / rate_try
                budget, region = lh_budget_for(c, country, cfg)
                if c not in history or p < history[c][6]:
                    history[c] = [now, c, name, country, o_d, b_d, round(p, 2), "Ignav uzun"]
                stat("uzun", c, name, p, budget, o_d, b_d, "Ignav")
                if p <= budget:
                    add_deal(c, o_d, b_d, p, budget, region, label,
                             f"🟢 Ignav canlı takvim · gidiş-dönüş ({age_txt(ts)})")

    # ---------- SerpApi / Google Flights: canlı doğrulama (ana kaynak) ----------
    serp_key = os.getenv("SERPAPI_KEY", "")
    if serp_key and cfg.get("serpapi", True):
        now_dt = dt.datetime.now(dt.timezone(dt.timedelta(hours=3)))
        n, usage = allowance(SERP_USAGE, cfg, now_dt)
        checked = {k: v for k, v in load_json(SERP_CHECKED, {}).items()
                   if to_date(k.split("|")[0]) >= today}
        # tek yön tarama: Aviasales'te görünmeyen kampanyalar için izleme listesini doğrudan sorgula
        groups = cfg.get("oneway_watch_groups") or []
        n_sweep = n // 2 + (1 if n % 2 and usage["used"] % 2 else 0) if groups else 0
        picks = pick_searches(cand_by_window, checked, n - n_sweep, today, cfg.get("serpapi_recheck_days", 2))
        out_days = sorted({w["out"] for w in windows if (w["out"] - today).days >= 1})
        out_label = {}
        for w in windows:
            out_label.setdefault(w["out"], w["label"])
        for i in range(n_sweep):
            g = groups[(usage["used"] + i) % len(groups)]
            # en uzun süredir bu grupla bakılmamış gidiş günü
            day = min(out_days, key=lambda d: checked.get(f"{d}|None|{','.join(g)}", "0000-00-00"))
            checked[f"{day}|None|{','.join(g)}"] = today.isoformat()
            picks.append((0, day, None, out_label[day], g))
        print(f"SerpApi: bu çalışmada {n} arama hakkı, ay içinde {usage['used']} kullanıldı, "
              f"{len(cand_by_window)} aday pencere")
        sp, airports = SerpApi(serp_key, cfg), load_airports()
        # uzun mesafe: günde 1 Google araması (en iyi aday, 1 aktarmaya kadar)
        meta_g = load_json(META_FILE, {})
        lh_cands = [x for x in lh_cands if f"{x[3]}|{x[4]}|lh|{x[1]}" not in checked]
        if n > 0 and lh_cands and meta_g.get("lh_google_day") != tr_today:
            _r, c, ap, o_d, b_d = min(lh_cands)
            try:
                res = sp.round_trip(",".join(sorted(origins_ok)), [ap], o_d, b_d,
                                    stops=(lh_cfg.get("max_stops", 1) + 1))
                usage["used"] += 1
                n -= 1
                checked[f"{o_d}|{b_d}|lh|{c}"] = today.isoformat()
                meta_g["lh_google_day"] = tr_today
                META_FILE.write_text(json.dumps(meta_g, indent=1), encoding="utf-8")
                name, country = cities.get(c, [c, None])
                budget, region = lh_budget_for(c, country, cfg)
                k = deal_key(c, o_d, b_d)
                if k in deals and not deals[k].get("live"):
                    deals.pop(k)          # Google'da kontrol edildi: önbellek fiyatı yerine canlı fiyat
                if res:
                    r = min(res, key=lambda x: x["price"])
                    print(f"SerpApi uzun mesafe {c} {o_d}->{b_d}: en ucuz {r['price']:.0f}€ {r['airline']}")
                    stat("uzun", c, name, r["price"], budget, o_d, b_d, "Google")
                    if r["price"] <= budget:
                        via = f" · {r['via']} aktarmalı" if r.get("via") else " · aktarmasız"
                        deals[k] = {
                            "key": k, "origin": search_origin, "dest": c, "city_name": name,
                            "price": r["price"], "budget": budget, "region": region,
                            "label": f"🌏 Uzun mesafe · {(b_d - o_d).days} gece", "out": o_d, "back": b_d,
                            "airline": r["airline"], "kind": f"✅ Google Flights canlı{via} · {r['flight_no']}",
                            "link": r["url"], "live": True,
                        }
            except Exception as e:
                print(f"[uyarı] SerpApi uzun mesafe {c}: {e}", file=sys.stderr)
        picks = picks[:max(0, n)]
        for _score, out, back, label, arrs in picks:
            try:
                res = sp.round_trip(",".join(sorted(origins_ok)), arrs, out, back)
            except Exception as e:
                print(f"[uyarı] SerpApi {out}->{back} {arrs}: {e}", file=sys.stderr)
                continue
            usage["used"] += 1
            checked[f"{out}|{back}"] = today.isoformat()
            print(f"SerpApi {out}->{back} {','.join(arrs)}: {len(res)} sonuç")
            # aranan şehirler için önbellek fırsatlarını canlı fiyatla değiştir
            searched = {airports.get(a, a) for a in arrs}
            for c in searched:
                k = deal_key(c, out, back)
                if k in deals and deals[k].get("src") != "ignav":
                    deals.pop(k)
            best = {}
            for r in res:
                c = airports.get(r["airport"], r["airport"])
                if c not in best or r["price"] < best[c]["price"]:
                    best[c] = r
            for c, r in best.items():
                name, country = cities.get(c, [c, None])
                if country in cfg.get("exclude_countries", []):
                    continue
                budget, region = budget_for(c, country, cfg)
                if back is None:
                    budget *= ow_ratio
                elif c not in history or r["price"] < history[c][6]:
                    history[c] = [now, c, name, country, out, back, r["price"], r["airline"] + " (GF)"]
                    stat("sehir", c, name, r["price"], budget, out, back, "Google")
                if r["price"] > budget:
                    continue
                key = deal_key(c, out, back)
                deals[key] = {
                    "key": key, "origin": search_origin, "dest": c, "city_name": name,
                    "price": r["price"], "budget": budget, "region": region, "label": label,
                    "out": out, "back": back, "airline": r["airline"],
                    "kind": ("✅ Google Flights canlı" + (" · tek yön" if back is None else "")
                             + f" · {r['flight_no']}"), "link": r["url"], "live": True,
                }
        save_usage(SERP_USAGE, usage)
        SERP_CHECKED.write_text(json.dumps(checked, indent=1))

    # ---------- özel aramalar (mesajlar özetlerden sonra, en alta gönderilir) ----------
    tr_now_s = dt.datetime.now(dt.timezone(dt.timedelta(hours=3)))
    special_msgs = []
    sp_state = load_json(SPECIAL_STATE, {})
    tl_ = lambda x: f"{x:,.0f}".replace(",", ".")
    nm = lambda c: AP_NAMES.get(c, c)
    for t, cur in trip_res:
        sk = "trip:" + t["name"]
        det = cur.get("detail") or {}
        if t.get("one_way"):
            o_d = to_date(t.get("date") or t.get("out"))
            combos = sorted((p, k) for k, p in (cur.get("ow") or {}).items())
        else:
            o_d, b_d = to_date(t["out"]), to_date(t["back"])
            combos = sorted((po + pb, f"{a}|{b}") for a, po in cur.get("out", {}).items()
                            for b, pb in cur.get("back", {}).items())
        if not combos:
            continue
        best = combos[0][0]
        rec = sp_state.get(sk, {})
        # diğerleriyle aynı mantık: sadece rekordan ucuzsa; rekora eşitse en fazla 7 günde bir
        cheaper = rec.get("last_sent") is None or best < rec["last_sent"] - 1
        last_ts = rec.get("sent_ts")
        same_again = (rec.get("last_sent") is not None and best <= rec["last_sent"] + 1 and
                      (last_ts and (dt.datetime.now(dt.timezone.utc)
                                       - dt.datetime.fromisoformat(last_ts)).days >= cfg.get("city_cooldown_days", 7)))
        if not (cheaper or same_again or once.get("digest")):
            continue
        lines = [f"🎯 <b>Özel arama · {t['name']}</b>"
                 + (" — <b>yeni en ucuz!</b>" if cheaper and rec.get("last_sent") else "")]
        if t.get("one_way"):
            lines.append(f"📅 {day_txt(o_d)} · tek yön · aktarmalı/aktarmasız")
            for i, (p, k) in enumerate(combos[:5]):
                a, b = k.split(">")
                d = det.get(f"{k}|{round(p)}", "") if i == 0 else ""
                lines.append(f"{'🥇' if i == 0 else '•'} <b>{tl_(p)} TL</b> (~{p / (eur_try() or 50):.0f}€) — "
                             f"{nm(a)} → {nm(b)}" + (f" ({d})" if d else ""))
            a0, b0 = combos[0][1].split(">")
            lines.append(f"🔗 <a href=\"{gflights_link(a0, 'Istanbul', o_d, None)}\">Google Flights'ta aç</a>")
        else:
            lines.append(f"📅 {day_txt(o_d)} → {day_txt(b_d)} · {t.get('origin', 'SAW')} çıkışlı, direkt")
            for i, (p, k) in enumerate(combos[:5]):
                a, b = k.split("|")
                da = det.get(f"out|{a}|{round(cur['out'][a])}", "") if i == 0 else ""
                db = det.get(f"back|{b}|{round(cur['back'][b])}", "") if i == 0 else ""
                lines.append(f"{'🥇' if i == 0 else '•'} <b>{tl_(p)} TL</b> — gidiş {nm(a)} {tl_(cur['out'][a])} TL"
                             + (f" ({da})" if da else "") + f" · dönüş {nm(b)} {tl_(cur['back'][b])} TL"
                             + (f" ({db})" if db else ""))
            a0, b0 = combos[0][1].split("|")
            lines.append(f"🔗 <a href=\"{gflights_link(t.get('origin', 'SAW'), a0, o_d, None)}\">Gidiş</a> · "
                         f"<a href=\"{gflights_link(b0, t.get('origin', 'SAW'), b_d, None)}\">Dönüş</a>")
        special_msgs.append("\n".join(lines))
        rec = load_json(SPECIAL_STATE, {}).get(sk, {})
        rec["last_sent"] = best if rec.get("last_sent") is None else min(rec["last_sent"], best)
        rec["sent_ts"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes")
        allst = load_json(SPECIAL_STATE, {})
        allst[sk] = rec
        SPECIAL_STATE.write_text(json.dumps(allst, ensure_ascii=False, indent=1), encoding="utf-8")

    # ---------- bildirim: canlı fırsatlar günde 2 özet + çok ucuzlar anında; Aviasales ayrı özet ----------
    drop = 1 - cfg["renotify_drop_pct"] / 100
    instant_ratio = 1 - cfg.get("instant_below_budget_pct", 40) / 100
    tr_now = dt.datetime.now(dt.timezone(dt.timedelta(hours=3)))
    # cron-job.org da "workflow_dispatch" ile tetiklediği için elle çalıştırma ayırt edilemez;
    # özet sadece 09/21'de (ya da data/once.json içinde {"digest": true} varsa) gönderilir
    manual = bool(once.get("digest"))
    last_digest = load_json(META_FILE, {}).get("last_digest")
    hours_since = ((dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last_digest)).total_seconds()
                   / 3600 if last_digest else 1e9)
    # özet saati (09/21) ya da GitHub gecikmesiyle kaçırıldıysa son özetten 10+ saat geçtiyse
    digest_now = (manual or tr_now.hour in cfg.get("digest_hours_tr", [9, 21])
                  or hours_since >= cfg.get("digest_max_gap_hours", 10))

    def ser(d):
        return {**{k: v for k, v in d.items() if k not in ("out", "back")},
                "out": d["out"].isoformat(), "back": d["back"].isoformat() if d["back"] else None}

    def deser(v):
        return {**v, "out": to_date(v["out"]), "back": to_date(v["back"]) if v.get("back") else None}

    pending = {}
    for k, v in load_json(PENDING_FILE, {}).items():
        if to_date(v["out"]) <= today:
            continue
        if v.get("src") == "ignav":          # Ignav önbelleği her çalışmada güncel: fiyatı eşitle ya da düşür
            if k in deals and deals[k].get("src") == "ignav":
                pending[k] = ser(deals[k])
        elif (dt.datetime.now(dt.timezone.utc)
              - dt.datetime.fromisoformat(v.get("found", "2000-01-01T00:00+00:00"))).total_seconds() < 86400:
            pending[k] = v                    # Google doğrulaması 24 saat geçerli
    # şehir rekoru: şehir başına son 30 günde bildirilen en düşük fiyat. Sadece rekorun altı bildirilir;
    # rekora eşit fiyat en fazla 7 günde bir gelir. 30 günü geçen rekor silinir (fiyatlar yükselirse sıfırlanır).
    cooldown_h = cfg.get("city_cooldown_days", 7) * 24
    record_h = cfg.get("city_record_days", 30) * 24
    now_c = dt.datetime.now(dt.timezone.utc)

    def age_h(ts):
        return (now_c - dt.datetime.fromisoformat(ts)).total_seconds() / 3600

    sd = cfg.get("shutdown") or {}
    sd_s, sd_e = (to_date(sd["start"]), to_date(sd["end"])) if sd else (None, None)

    def is_sd(d):     # tarihleri tamamen Ağustos shut-down dönemi içinde mi
        return bool(sd) and d["out"] >= sd_s and (d["back"] or d["out"]) <= sd_e

    def rkey(d):
        """Rekor anahtarı: şehir; shut-down tarihleri ve her tur dönemi ayrı rekor tutar."""
        k = d["dest"]
        if d["dest"].startswith("TOUR-"):
            k += "|" + d["label"]
        elif is_sd(d):
            k += "|SD"
        return k

    _raw = load_json(CITY_FILE, {})
    city_seen = {c: v for c, v in _raw.items() if isinstance(v, dict) and age_h(v["ts"]) < record_h}
    if _raw and not any("|" in c for c in _raw):
        # tek seferlik geçiş: dönem bazlı rekorları (tur dönemi / shut-down) daha önce bildirilenlerden kur
        tw_label = {}
        for tw in (cfg.get("tours") or {}).get("windows") or []:
            d0 = to_date(tw["start"])
            while d0 <= to_date(tw["end"]):
                tw_label[(d0, d0 + dt.timedelta(days=tw["nights"]))] = f"🧳 {tw['name']}"
                d0 += dt.timedelta(days=1)
        for k, v in state.items():
            c, o_s, b_s = k.split("|")
            if b_s == "OW":
                continue
            o_d, b_d = to_date(o_s), to_date(b_s)
            lab = tw_label.get((o_d, b_d), "") if c.startswith("TOUR-") else ""
            if c.startswith("TOUR-") and not lab:
                continue
            rk = rkey({"dest": c, "label": lab, "out": o_d, "back": b_d})
            if rk != c and (rk not in city_seen or v < city_seen[rk]["price"]):
                city_seen[rk] = {"price": round(v, 1), "ts": now_c.isoformat(timespec="minutes"),
                                 "sent": now_c.isoformat(timespec="minutes")}
        CITY_FILE.write_text(json.dumps(city_seen, indent=1), encoding="utf-8")
    if not CITY_FILE.exists():           # ilk kurulum: daha önce bildirilenlerden şehir başına en ucuzu al
        for k, v in state.items():
            c = k.split("|")[0]
            if c not in city_seen or v < city_seen[c]["price"]:
                city_seen[c] = {"price": round(v, 1), "ts": now_c.isoformat(timespec="minutes"),
                                "sent": now_c.isoformat(timespec="minutes")}
        CITY_FILE.write_text(json.dumps(city_seen, indent=1), encoding="utf-8")
    cached_new = []
    for k, d in deals.items():
        prev = state.get(k)
        if prev is not None and d["price"] > prev * drop:
            continue
        cs = city_seen.get(rkey(d))
        if cs and (d["price"] > cs["price"] + 0.5
                   or (d["price"] >= cs["price"] - 0.5 and age_h(cs.get("sent", cs["ts"])) < cooldown_h)):
            state[k] = d["price"]        # şehir rekorundan pahalı ya da eşit (yakında bildirildi): sessizce kaydet
            continue
        d["prev"] = prev
        if d.get("live"):
            if k not in pending or d["price"] <= pending[k]["price"]:
                pending[k] = {**ser(d), "found": pending.get(k, {}).get(
                    "found", dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes"))}
        else:
            cached_new.append(d)

    def grouped(items):
        """şehir başına en iyi fırsat + diğer tarihler"""
        by = {}
        for d in items:
            by.setdefault(d["dest"], []).append(d)
        out = []
        for lst in by.values():
            lst.sort(key=lambda d: d["price"])
            out.append((lst[0], lst[1:]))
        out.sort(key=lambda g: g[0]["price"] / g[0]["budget"])
        return out[: cfg.get("max_cities_per_message", 15)]

    def block(best, others, rate):
        txt = fmt_deal(best, rate)
        if others:
            lines = []
            for o in others[: cfg.get("max_dates_per_city", 30)]:
                if o["back"]:
                    lines.append(f"• {day_txt(o['out'])} → {day_txt(o['back'])} · "
                                 f"{(o['back'] - o['out']).days}g · <b>{o['price']:.0f} €</b>")
                else:
                    lines.append(f"• {day_txt(o['out'])} · <b>{o['price']:.0f} €</b>")
            extra = len(others) - len(lines)
            txt += (f"\n<blockquote expandable>📆 <b>Diğer tarihler ({len(others)})</b>\n"
                    + "\n".join(lines) + (f"\n… ve {extra} tarih daha" if extra > 0 else "")
                    + "</blockquote>")
        return txt + f"\n{SEP}\n\n"

    def send_groups(header, groups, rate):
        chunk = header
        for best, others in groups:
            b_txt = block(best, others, rate)
            if len(chunk) + len(b_txt) > 3800:   # Telegram 4096 karakter sınırı
                send_telegram(chunk)
                chunk = ""
            chunk += b_txt
            for d in [best] + others:
                state[d["key"]] = d["price"]
            now_s = dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes")
            for d in [best] + others:                     # her dönem/şehir için rekoru güncelle
                rk = rkey(d)
                cs = city_seen.get(rk)
                if not cs or d["price"] < cs["price"]:
                    city_seen[rk] = {"price": round(d["price"], 1), "ts": now_s, "sent": now_s}
                else:
                    cs["sent"] = now_s
        send_telegram(chunk)
        CITY_FILE.write_text(json.dumps(city_seen, indent=1), encoding="utf-8")

    live_all = [deser(v) for v in pending.values()]
    instant = [d for d in live_all if d["price"] <= d["budget"] * instant_ratio]
    to_send = live_all if digest_now else instant
    rate = eur_try() if (to_send or cached_new) else None
    sent_any = False

    def send_split(title, items):
        """Normal fırsatlar üstte; shut-down tarihleri ayrı başlıkla en altta."""
        norm, shut = grouped([d for d in items if not is_sd(d)]), grouped([d for d in items if is_sd(d)])
        if norm:
            send_groups(digest_header(title, norm), norm, rate)
        if shut:
            send_groups(digest_header(f"🏭 <b>SHUT-DOWN TARİHLERİ</b> · {sd_s.day} {MONTHS_TR[sd_s.month - 1]}"
                                      f" – {sd_e.day} {MONTHS_TR[sd_e.month - 1]}", shut), shut, rate)
        return norm + shut

    if to_send:
        groups = send_split("🔔 <b>GÜNLÜK ÖZET</b>" if digest_now else "⚡ <b>ÇOK UCUZ FIRSAT</b>", to_send)
        for best, others in groups:
            for d in [best] + others:
                pending.pop(d["key"], None)
        # özete sığmayan şehirler pending'de kalır, bir sonraki özette gönderilir
        sent_any = True

    # Aviasales (doğrulanmamış): ayrı mesaj, en fazla 6 saatte bir
    meta = load_json(META_FILE, {})
    if digest_now:
        meta["last_digest"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes")
    gap_h = cfg.get("aviasales_digest_hours", 6)
    last = meta.get("aviasales_last_sent")
    now_utc = dt.datetime.now(dt.timezone.utc)
    cached_ok = not last or (now_utc - dt.datetime.fromisoformat(last)).total_seconds() >= gap_h * 3600
    if cached_new and cached_ok:
        send_split("📦 <b>AVIASALES ÖZETİ</b> <i>(önbellek, doğrulanmadı)</i>", cached_new)
        meta["aviasales_last_sent"] = now_utc.isoformat()
        sent_any = True
    # tatil listesi bitmek üzereyse haftada bir hatırlat
    hol_dates = [to_date(h["out"]) for h in cfg.get("holiday_windows", [])]
    if hol_dates and (max(hol_dates) - today).days < cfg.get("holiday_reminder_days", 60):
        if meta.get("holiday_reminder") is None or (
                today - to_date(meta["holiday_reminder"])).days >= 7:
            send_telegram(f"📅 <b>Hatırlatma:</b> tatil listesi {max(hol_dates):%d.%m.%Y} tarihinde bitiyor. "
                          "Yeni yılın resmi tatillerini (Yılbaşı, Ramazan, Kurban vb.) config.yaml'a eklemek gerekiyor.")
            meta["holiday_reminder"] = today.isoformat()
    if once.get("preview") and deals:
        # yeni görünüm önizlemesi: bildirim durumunu değiştirmeden en iyi 5 yeri gönder
        saved_state, saved_max = dict(state), cfg.get("max_cities_per_message")
        saved_city = {c: dict(v) for c, v in city_seen.items()}
        cfg["max_cities_per_message"] = 5
        rate = rate or eur_try()
        send_split("🧪 <b>ÖNİZLEME</b> <i>(yeni görünüm, daha önce bildirilenler dahil)</i>",
                   list(deals.values()))
        state.clear()
        state.update(saved_state)
        CITY_FILE.write_text(json.dumps(saved_city, indent=1), encoding="utf-8")
        cfg["max_cities_per_message"] = saved_max
        sent_any = True

    for m in special_msgs:          # özel aramalar en altta
        send_telegram(m)
    print(f"{len(deals)} bütçe altı uçuş · bekleyen canlı: {len(pending)} · "
          f"gönderilen canlı: {len(to_send)} ({'özet' if digest_now else 'anlık'}) · "
          f"Aviasales yeni: {len(cached_new)}" + ("" if cached_ok else " (6 saatlik bekleme)"))
    PENDING_FILE.write_text(json.dumps(pending, indent=1, ensure_ascii=False), encoding="utf-8")
    META_FILE.write_text(json.dumps(meta, indent=1), encoding="utf-8")

    STATE_FILE.parent.mkdir(exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")
    # aylık toplu hesap: ay değişince (1'inde sabah 09'dan itibaren) geçen ayın raporu, sonra sıfırla
    ig_total = load_json(IGNAV_USAGE, {}).get("total", 0)
    STATS["ignav_end"] = ig_total
    STATS["serp_used"] = load_json(SERP_USAGE, {}).get("used", STATS.get("serp_used"))
    if STATS["month"] != tr_month and (tr_now.hour >= 9 or tr_now.day > 1):
        try:
            monthly_report(STATS["month"], STATS)
        except Exception as e:
            print(f"[uyarı] aylık rapor: {e}", file=sys.stderr)
        STATS.clear()
        STATS.update({"month": tr_month, "items": {}, "ignav_start": ig_total, "started": today.isoformat()})
    elif (not STATS.get("week_sent") and tr_now.hour >= 9
          and (today - to_date(STATS.get("started", today.isoformat()))).days >= 7):
        try:   # ilk haftanın sonunda ara rapor (sayaçlar sıfırlanmaz)
            monthly_report(f"{STATS['month']} · ilk hafta ara rapor", STATS)
        except Exception as e:
            print(f"[uyarı] ara rapor: {e}", file=sys.stderr)
        STATS["week_sent"] = True
    MONTHLY_FILE.write_text(json.dumps(STATS, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    # fiyat geçmişi 2 MB'ı geçerse son 90 günü tut
    if HISTORY_FILE.exists() and HISTORY_FILE.stat().st_size > 2_000_000:
        lines = HISTORY_FILE.read_text(encoding="utf-8").splitlines()
        cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=90)).strftime("%Y-%m-%d")
        HISTORY_FILE.write_text("\n".join([lines[0]] + [l for l in lines[1:] if l[:10] >= cutoff]) + "\n",
                                encoding="utf-8")
    new_file = not HISTORY_FILE.exists()
    with HISTORY_FILE.open("a", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        if new_file:
            wr.writerow(["checked_utc", "dest", "city", "country", "out", "back", "price_eur", "airline"])
        wr.writerows(sorted(history.values(), key=lambda r: r[6]))


def run_safely():
    """Hata olursa Telegram'a haber ver (aynı hata için günde en fazla 1 kez)."""
    import traceback
    err_file = ROOT / "data" / "last_error.json"
    try:
        main()
        if err_file.exists():
            prev = load_json(err_file, {})
            err_file.unlink()
            if prev.get("notified"):
                send_telegram("✅ Tarama tekrar normal çalışıyor.")
    except Exception as e:
        tb = traceback.format_exc()
        print(tb, file=sys.stderr)
        sig = f"{type(e).__name__}: {e}"[:300]
        prev = load_json(err_file, {})
        today_tr = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date().isoformat()
        notify = not (prev.get("sig") == sig and prev.get("day") == today_tr)
        if notify:
            last_line = [l for l in tb.strip().splitlines() if l.strip().startswith("File")][-1:] or [""]
            msg = ("⚠️ <b>Tarama hatası</b>\n"
                   f"<code>{sig.replace('<', '&lt;').replace('>', '&gt;')}</code>\n"
                   f"<code>{last_line[0].strip().replace('<', '&lt;').replace('>', '&gt;')[:200]}</code>\n"
                   "Ayrıntı: GitHub → Actions sekmesindeki son tarama.")
            try:
                send_telegram(msg)
            except Exception:
                pass
        err_file.parent.mkdir(exist_ok=True)
        err_file.write_text(json.dumps({"sig": sig, "day": today_tr if notify else prev.get("day"),
                                        "notified": True}, ensure_ascii=False))


if __name__ == "__main__":
    try:   # GitHub kayıtlarında çıktı anında görünsün (takılırsa nerede olduğu belli olsun)
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except Exception:
        pass
    run_safely()
