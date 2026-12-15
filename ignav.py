"""Ignav — "en ucuz tarihler" ile rota başına 31 günlük tek yön fiyat takvimi.

Kampanyaları kaçırmamak için: her (yön, havalimanı, ay) kombinasyonu,
ay ne kadar yakınsa o kadar sık yenilenir. Günlük istek bütçesi
gün içindeki çalışmalara bölünür.
"""
import calendar
import datetime as dt
import json
import math
import sys
import time

import requests

URL = "https://ignav.com/api/fares/cheapest-dates"


def ts_short(t):
    """Önbellek için kısa zaman damgası: 2611221853 (yyMMddHHmm, UTC)."""
    return t.strftime("%y%m%d%H%M")


def ts_parse(s):
    if len(s) == 10 and s.isdigit():
        return dt.datetime.strptime(s, "%y%m%d%H%M").replace(tzinfo=dt.timezone.utc)
    return dt.datetime.fromisoformat(s)
URL_OW = "https://ignav.com/api/fares/one-way"


class Ignav:
    def __init__(self, key, market="TR"):
        self.key, self.market = key, market
        self.calls = self.errors = 0

    def cheapest(self, origin, dest, start, end, max_stops=0, stay_days=None):
        """{gidiş tarihi: fiyat (piyasa para birimi) | None}; stay_days verilirse gidiş-dönüş fiyatı"""
        body = {"origin": origin, "destination": dest, "max_stops": max_stops,
                "market": self.market, "adults": 1,
                "departure_date_range": {"start": start.isoformat(), "end": end.isoformat()}}
        if stay_days is not None:
            body["stay_days"] = stay_days
        r = requests.post(URL, json=body, timeout=40,
                          headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        self.calls += 1
        if r.status_code == 424:          # faturalanmaz, sonra tekrar denenir
            raise RuntimeError("424 unable_to_complete_request")
        r.raise_for_status()
        out = {}
        for d in r.json().get("dates") or []:
            p = d.get("price")
            out[d["departure_date"]] = float(p["amount"]) if p and p.get("amount") else None
        return out


    def one_way_best(self, origin, dest, day, max_stops=0):
        """En ucuz uçuşun ayrıntısı: (fiyat, 'AJet VF59 15:00')"""
        body = {"origin": origin, "destination": dest, "departure_date": day,
                "max_stops": max_stops, "market": self.market}
        r = requests.post(URL_OW, json=body, timeout=40,
                          headers={"X-Api-Key": self.key, "Content-Type": "application/json"})
        self.calls += 1
        r.raise_for_status()
        its = r.json().get("itineraries") or []
        if not its:
            return None
        it = min(its, key=lambda x: x["price"]["amount"])
        seg = (it.get("outbound") or {}).get("segments") or [{}]
        s0 = seg[0]
        desc = (f"{it['outbound'].get('carrier', '')} {s0.get('marketing_carrier_code', '')}"
                f"{s0.get('flight_number', '')} {str(s0.get('departure_time_local', ''))[11:16]}").strip()
        return float(it["price"]["amount"]), desc


def special_watches(cfg, key, usage_path, state_path):
    """Normal sistemden ayrı özel takipler (ör. belirli tarihlerde dönüş bileti).
    Döner: [(watch, {(havalimanı, tarih): fiyat_try}, en_iyi, detay)] ve kullanılan istek sayısı."""
    watches = cfg.get("special_watches") or []
    if not watches:
        return [], 0
    try:
        u = json.loads(usage_path.read_text())
    except Exception:
        u = {}
    day = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date().isoformat()
    if u.get("day") != day:
        u.update({"day": day, "used_day": 0})
    cap = cfg.get("ignav_total_cap")
    try:
        st = json.loads(state_path.read_text())
    except Exception:
        st = {}
    ig = Ignav(key, cfg.get("ignav_market", "TR"))
    today = dt.date.today()
    out = []
    for w in watches:
        start, end = dt.date.fromisoformat(str(w["dates"][0])), dt.date.fromisoformat(str(w["dates"][1]))
        if end <= today:
            continue
        start = max(start, today + dt.timedelta(days=1))
        prev = st.get(w["name"], {})
        fetched = prev.get("fetched")
        age_h = ((dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(fetched)).total_seconds() / 3600
                 if fetched else 1e9)
        if age_h < w.get("refresh_hours", cfg.get("special_refresh_hours", 8)) and prev.get("prices"):
            prices = {tuple(k.split("|")): p for k, p in prev["prices"].items()}
            best = min(prices.items(), key=lambda kv: kv[1]) if prices else None
            out.append((w, prices, best, prev.get("detail")))
            continue
        prices = {}
        for o in w["origins"]:
            if cap and u.get("total", 0) + ig.calls >= cap:
                break
            try:
                res = ig.cheapest(o, w["dest"], start, end, w.get("max_stops", 0))
            except Exception as e:
                print(f"[uyarı] Özel takip {o}->{w['dest']}: {e}", file=sys.stderr)
                continue
            for d, p in res.items():
                if p:
                    prices[(o, d)] = p
        best = min(prices.items(), key=lambda kv: kv[1]) if prices else None
        detail = None
        wkey = w["name"]
        prev = st.get(wkey, {})
        if best:
            (o, d), p = best
            if prev.get("best") == [o, d, p] and prev.get("detail"):
                detail = prev["detail"]
            elif not (cap and u.get("total", 0) + ig.calls >= cap):
                try:
                    r = ig.one_way_best(o, w["dest"], d, w.get("max_stops", 0))
                    detail = r[1] if r else None
                except Exception as e:
                    print(f"[uyarı] Özel takip ayrıntı: {e}", file=sys.stderr)
        out.append((w, prices, best, detail))
        if prices:
            st.setdefault(w["name"], {}).update({
                "prices": {f"{o}|{d}": p for (o, d), p in prices.items()},
                "fetched": dt.datetime.now(dt.timezone.utc).isoformat(timespec="minutes")})
    state_path.write_text(json.dumps(st, indent=1, ensure_ascii=False))
    if ig.calls:
        u["used_day"] = u.get("used_day", 0) + ig.calls
        u["total"] = u.get("total", 0) + ig.calls
        usage_path.write_text(json.dumps(u))
    return out, ig.calls


def special_trips(cfg, key, usage_path, state_path):
    """Kullanıcının özel aramaları: sabit gidiş/dönüş günü, birden çok varış havalimanı (açık uçlu dahil).
    Döner: ([(trip, {'out': {ap: fiyat_try}, 'back': {...}, 'detail': {...}, 'ts': ...})], kullanılan istek)"""
    trips = cfg.get("special_trips") or []
    if not trips:
        return [], 0
    try:
        u = json.loads(usage_path.read_text())
    except Exception:
        u = {}
    day = dt.datetime.now(dt.timezone(dt.timedelta(hours=3))).date().isoformat()
    if u.get("day") != day:
        u.update({"day": day, "used_day": 0})
    u.setdefault("total", 0)
    try:
        st = json.loads(state_path.read_text())
    except Exception:
        st = {}
    ig = Ignav(key, cfg.get("ignav_market", "TR"))
    today = dt.date.today()
    now = dt.datetime.now(dt.timezone.utc)
    res = []
    for t in trips:
        o_d = dt.date.fromisoformat(str(t.get("out") or t.get("date")))
        b_d = dt.date.fromisoformat(str(t["back"])) if t.get("back") else None
        if o_d <= today:
            continue
        sk = "trip:" + t["name"]
        prev = st.get(sk, {})
        age = (now - dt.datetime.fromisoformat(prev["ts"])).total_seconds() / 3600 if prev.get("ts") else 1e9
        if age < t.get("refresh_hours", 8) or u["used_day"] >= cfg.get("ignav_daily_requests", 155):
            if prev.get("out") or prev.get("ow"):
                res.append((t, prev))
            continue
        if t.get("one_way"):
            # tek yön: birden çok kalkış × varış, tek gün, aktarma serbest
            ow, detail = {}, dict(prev.get("detail") or {})
            for a in t["from"]:
                for b in t["to"]:
                    r = None
                    for ms in (t.get("max_stops", 2), 1):
                        try:
                            r = ig.cheapest(a, b, o_d, o_d, ms)
                            break
                        except Exception as e:
                            if "424" in str(e):
                                break
                            print(f"[uyarı] Özel arama {a}->{b} (aktarma {ms}): {e}", file=sys.stderr)
                    p = (r or {}).get(o_d.isoformat())
                    if p:
                        ow[f"{a}>{b}"] = p
                    time.sleep(0.2)
            if ow:
                k = min(ow, key=ow.get)
                dk = f"{k}|{round(ow[k])}"
                if dk not in detail:
                    try:
                        a, b = k.split(">")
                        r = ig.one_way_best(a, b, o_d.isoformat(), t.get("max_stops", 2))
                        if r:
                            detail[dk] = r[1]
                    except Exception as e:
                        print(f"[uyarı] Özel arama ayrıntı: {e}", file=sys.stderr)
            cur = {"ow": ow, "detail": detail, "ts": now.isoformat(timespec="minutes"),
                   "last_sent": prev.get("last_sent"), "last_daily": prev.get("last_daily")}
            st[sk] = cur
            res.append((t, cur))
            continue
        org, out_p, back_p = t.get("origin", "SAW"), {}, {}
        for ap in t["airports"]:
            for direction, (a, b, d) in (("out", (org, ap, o_d)), ("back", (ap, org, b_d))):
                try:
                    r = ig.cheapest(a, b, d, d, t.get("max_stops", 0))
                except Exception as e:
                    if "424" not in str(e):
                        print(f"[uyarı] Özel arama {a}->{b}: {e}", file=sys.stderr)
                    continue
                p = r.get(d.isoformat())
                if p:
                    (out_p if direction == "out" else back_p)[ap] = p
                time.sleep(0.2)
        detail = dict(prev.get("detail") or {})
        if out_p and back_p:   # en ucuz bacakların havayolu/saat bilgisi (değiştiyse)
            for direction, prices, d in (("out", out_p, o_d), ("back", back_p, b_d)):
                ap = min(prices, key=prices.get)
                dk = f"{direction}|{ap}|{round(prices[ap])}"
                if dk not in detail:
                    try:
                        a, b = (org, ap) if direction == "out" else (ap, org)
                        r = ig.one_way_best(a, b, d.isoformat(), t.get("max_stops", 0))
                        if r:
                            detail[dk] = r[1]
                    except Exception as e:
                        print(f"[uyarı] Özel arama ayrıntı: {e}", file=sys.stderr)
        cur = {"out": out_p, "back": back_p, "detail": detail, "ts": now.isoformat(timespec="minutes"),
               "last_sent": prev.get("last_sent"), "last_daily": prev.get("last_daily")}
        st[sk] = cur
        res.append((t, cur))
    u["used_day"] += ig.calls
    u["total"] += ig.calls
    usage_path.write_text(json.dumps(u))
    state_path.write_text(json.dumps(st, ensure_ascii=False, indent=1))
    if ig.calls:
        print(f"Özel arama: {ig.calls} istek")
    return res, ig.calls


def month_block(month_start, today):
    last = calendar.monthrange(month_start.year, month_start.month)[1]
    return max(month_start, today + dt.timedelta(days=1)), month_start.replace(day=last)


def tour_dates(cfg, today):
    """Tur pencerelerinin gidiş ve dönüş tarihleri: (gidiş seti, dönüş seti)."""
    outs, backs = set(), set()
    for w in (cfg.get("tours") or {}).get("windows") or []:
        s_, e_ = dt.date.fromisoformat(str(w["start"])), dt.date.fromisoformat(str(w["end"]))
        d = s_
        while d <= e_:
            if d > today:
                outs.add(d)
                backs.add(d + dt.timedelta(days=w["nights"]))
            d += dt.timedelta(days=1)
    return outs, backs


def tour_only_cities(cfg):
    main = set(cfg.get("ignav_airports", []))
    return sorted({c for r in (cfg.get("tours") or {}).get("regions") or [] for c in r["cities"]} - main)


def plan(cfg, need_out, need_back, checked, today, now):
    """Bu çalışmada sorgulanacak (yön, havalimanı, ay) listesini öncelik sırasıyla döner."""
    intervals = cfg.get("ignav_refresh_hours", [20, 20, 44, 44, 68])
    t_out, t_back = tour_dates(cfg, today)
    combos = []
    for direction, days, t_days in (("out", need_out, t_out), ("back", need_back, t_back)):
        main_months = sorted({d.replace(day=1) for d in (days | t_days) if d > today})
        tour_months = sorted({d.replace(day=1) for d in t_days})
        for ap in list(cfg.get("ignav_airports", [])) + tour_only_cities(cfg):
            months = main_months if ap in cfg.get("ignav_airports", []) else tour_months
            for m in months:
                ahead = (m.year - today.year) * 12 + m.month - today.month
                want_h = intervals[min(ahead, len(intervals) - 1)]
                key = f"{direction}|{ap}|{m:%Y-%m}"
                last = checked.get(key)
                age_h = (now - ts_parse(last)).total_seconds() / 3600 if last else 1e9
                if age_h >= want_h:
                    combos.append((age_h / want_h, ahead, direction, ap, m, key))
    combos.sort(key=lambda c: (-c[0], c[1]))
    return combos


def run(cfg, key, origin, windows, today, usage_path, cache_path, reserved=0):
    """Ignav taramasını yapar, önbelleği günceller ve döner:
    {'out': {tarih: {havalimanı: (fiyat, kontrol_zamanı)}}, 'back': {...}}"""
    now = dt.datetime.now(dt.timezone.utc)
    try:
        cache = json.loads(cache_path.read_text())
    except Exception:
        cache = {}
    prices, checked = cache.get("prices", {}), cache.get("checked", {})
    try:
        u = json.loads(usage_path.read_text())
    except Exception:
        u = {}
    day = now.astimezone(dt.timezone(dt.timedelta(hours=3))).date().isoformat()
    if u.get("day") != day:
        u.update({"day": day, "used_day": 0})
    u.setdefault("total", 0)

    daily = cfg.get("ignav_daily_requests", 160)
    per_run = math.ceil(daily / cfg.get("runs_per_day", 8))
    n = min(per_run * cfg.get("ignav_burst_runs", 1) - reserved, daily - u["used_day"])
    cap = cfg.get("ignav_total_cap")
    if cap:
        n = min(n, cap - u["total"])
    n = max(0, n)

    need_out = {w["out"] for w in windows}
    need_back = {w["back"] for w in windows}
    todo = plan(cfg, need_out, need_back, checked, today, now)[:n]
    ig = Ignav(key, cfg.get("ignav_market", "TR"))
    t0 = time.time()
    for _r, _ahead, direction, ap, m, ckey in todo:
        if time.time() - t0 > cfg.get("ignav_time_budget_s", 300):   # Ignav yavaşsa çalışmayı kilitlemesin
            print("[uyarı] Ignav süre sınırı doldu, kalanlar sonraki çalışmaya", file=sys.stderr)
            break
        start, end = month_block(m, today)
        if end < start:
            continue
        org = (cfg.get("ignav_origin_overrides") or {}).get(ap, origin)
        o, d = (org, ap) if direction == "out" else (ap, org)
        fb = cfg.get("ignav_origin_fallback")
        try:
            try:
                res = ig.cheapest(o, d, start, end, 0 if cfg["direct_only"] else 1)
            except Exception as e0:
                # SAW'dan direkt uçuş yoksa (424, ücretsiz) aynı ayı İstanbul Havalimanı'ndan dene
                if "424" not in str(e0) or not fb or org == fb:
                    raise
                o, d = (fb, ap) if direction == "out" else (ap, fb)
                res = ig.cheapest(o, d, start, end, 0 if cfg["direct_only"] else 1)
        except Exception as e:
            if "424" in str(e):   # o tarihlerde uçuş/fiyat yok — faturalanmaz, bir dahaki periyotta tekrar bakılır
                checked[ckey] = now.isoformat(timespec="minutes")
                continue
            ig.errors += 1
            checked[ckey] = now.isoformat(timespec="minutes")   # hata/zaman aşımı: hemen tekrar deneme
            print(f"[uyarı] Ignav {o}->{d} {m:%Y-%m}: {e}", file=sys.stderr)
            if ig.errors >= 5 and ig.errors > ig.calls / 2:
                print("[uyarı] Ignav çok hata veriyor, durduruluyor", file=sys.stderr)
                break
            continue
        u["used_day"] += 1
        u["total"] += 1
        ts = ts_short(now)
        checked[ckey] = ts
        bucket = prices.setdefault(f"{direction}|{ap}", {})
        for date_s, p in res.items():
            if p:
                bucket[date_s] = [int(round(p)), ts]
            else:
                bucket.pop(date_s, None)      # o gün uçuş/fiyat yok: eski fiyatı da sil
        time.sleep(0.2)

    # temizlik: geçmiş tarihler ve artık listede olmayan şehirler (dosya küçük kalsın)
    keep = set(cfg.get("ignav_airports", [])) | set(tour_only_cities(cfg))
    prices = {k: v for k, v in prices.items() if k.split("|")[1] in keep}
    checked = {k: v for k, v in checked.items() if k.split("|")[1] in keep}
    for b in prices.values():
        for date_s in [k for k in b if k <= today.isoformat()]:
            del b[date_s]
    cache_path.write_text(json.dumps({"prices": prices, "checked": checked}, separators=(",", ":")))
    usage_path.write_text(json.dumps(u))
    print(f"Ignav: {len(todo)} istek planlandı, {ig.calls} yapıldı, {ig.errors} hata; "
          f"bugün {u['used_day']}/{daily}, toplam {u['total']}" + (f"/{cap}" if cap else ""))

    max_age = cfg.get("ignav_max_age_hours", 72)
    out = {"out": {}, "back": {}}
    for k, b in prices.items():
        direction, ap = k.split("|")
        for date_s, (p, ts) in b.items():
            if p is None:
                continue
            t = ts_parse(ts)
            if (now - t).total_seconds() / 3600 > max_age:
                continue
            out[direction].setdefault(dt.date.fromisoformat(date_s), {})[ap] = (p, t.isoformat())
    return out


def long_haul(cfg, key, today, usage_path, cache_path):
    """Uzun mesafe gidiş-dönüş: her şehir için aylık takvim (sabit kalış süresi) + özel pencereler.
    Döner: ([(şehir, gidiş, dönüş, fiyat_try, ts, etiket)], kullanılan istek)"""
    lh = cfg.get("long_haul") or {}
    cities = lh.get("cities") or []
    if not cities:
        return [], 0
    now = dt.datetime.now(dt.timezone.utc)
    try:
        cache = json.loads(cache_path.read_text())
    except Exception:
        cache = {}
    prices, checked = cache.get("prices", {}), cache.get("checked", {})
    try:
        u = json.loads(usage_path.read_text())
    except Exception:
        u = {}
    day = now.astimezone(dt.timezone(dt.timedelta(hours=3))).date().isoformat()
    if u.get("day") != day:
        u.update({"day": day, "used_day": 0})
    u.setdefault("total", 0)
    n = min(math.ceil(lh.get("daily_requests", 25) / cfg.get("runs_per_day", 7)),
            cfg.get("ignav_daily_requests", 160) - u["used_day"])

    # görevler: (anahtar, şehir, başlangıç, bitiş, kalış, yenileme_saat, etiket)
    tasks = []
    stay = lh.get("stay_days", 9)
    for k in range(lh.get("months_ahead", 7)):
        y, m = today.year + (today.month - 1 + k) // 12, (today.month - 1 + k) % 12 + 1
        ms = dt.date(y, m, 1)
        start, end = month_block(ms, today)
        if end < start:
            continue
        for c in cities:
            for st_ in [stay] + list((lh.get("extra_stays") or {}).get(c, [])):
                tasks.append((f"lh|{c}|{ms:%Y-%m}|{st_}", c, start, end, st_,
                              lh.get("refresh_hours", 168), f"🌏 Uzun mesafe · {st_} gece"))
    for w in lh.get("windows") or []:
        ws, we = dt.date.fromisoformat(str(w["start"])), dt.date.fromisoformat(str(w["end"]))
        if we <= today:
            continue
        for c in cities:
            tasks.append((f"lhw|{c}|{ws}|{w['stay_days']}", c, max(ws, today + dt.timedelta(days=1)), we,
                          w["stay_days"], w.get("refresh_hours", 72), f"🏖 {w['name']}"))
    due = []
    for t in tasks:
        last = checked.get(t[0])
        age = (now - dt.datetime.fromisoformat(last)).total_seconds() / 3600 if last else 1e9
        if age >= t[5]:
            due.append((age / t[5], t))
    due.sort(key=lambda x: -x[0])
    ig = Ignav(key, cfg.get("ignav_market", "TR"))
    t0 = time.time()
    for _r, (tk, c, start, end, st, _rh, label) in due[:max(0, n)]:
        if time.time() - t0 > cfg.get("ignav_lh_time_budget_s", 180):
            print("[uyarı] Ignav uzun mesafe süre sınırı doldu", file=sys.stderr)
            break
        try:
            res = ig.cheapest(lh.get("origin", "IST"), c, start, end, lh.get("max_stops", 1), st)
        except Exception as e:
            if "424" not in str(e):
                print(f"[uyarı] Uzun mesafe {c} {start}: {e}", file=sys.stderr)
            checked[tk] = now.isoformat(timespec="minutes")
            continue
        ts = now.isoformat(timespec="minutes")
        checked[tk] = ts
        prices[tk] = {"label": label, "stay": st, "ts": ts,
                      "dates": {d: p for d, p in res.items() if p}}
        time.sleep(0.2)
    # süresi geçenleri temizle
    for tk in list(prices):
        prices[tk]["dates"] = {d: p for d, p in prices[tk]["dates"].items() if d > today.isoformat()}
    cache_path.write_text(json.dumps({"prices": prices, "checked": checked}, separators=(",", ":")))
    if ig.calls:
        u["used_day"] += ig.calls
        u["total"] += ig.calls
        usage_path.write_text(json.dumps(u))
    print(f"Ignav uzun mesafe: {ig.calls} istek, {len(due)} bekleyen görev")

    out = []
    max_age = lh.get("max_age_hours", 200)
    for tk, v in prices.items():
        if (now - dt.datetime.fromisoformat(v["ts"])).total_seconds() / 3600 > max_age:
            continue
        c = tk.split("|")[1]
        for d, p in v["dates"].items():
            o = dt.date.fromisoformat(d)
            out.append((c, o, o + dt.timedelta(days=v["stay"]), p, v["ts"], v["label"]))
    return out, ig.calls
