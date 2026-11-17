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


class Ignav:
    def __init__(self, key, market="TR"):
        self.key, self.market = key, market
        self.calls = self.errors = 0

    def cheapest(self, origin, dest, start, end, max_stops=0):
        """{tarih: fiyat (piyasa para birimi) | None}"""
        body = {"origin": origin, "destination": dest, "max_stops": max_stops,
                "market": self.market, "adults": 1,
                "departure_date_range": {"start": start.isoformat(), "end": end.isoformat()}}
        r = requests.post(URL, json=body, timeout=90,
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


def month_block(month_start, today):
    last = calendar.monthrange(month_start.year, month_start.month)[1]
    return max(month_start, today + dt.timedelta(days=1)), month_start.replace(day=last)


def plan(cfg, need_out, need_back, checked, today, now):
    """Bu çalışmada sorgulanacak (yön, havalimanı, ay) listesini öncelik sırasıyla döner."""
    intervals = cfg.get("ignav_refresh_hours", [20, 20, 44, 44, 68])
    combos = []
    for direction, days in (("out", need_out), ("back", need_back)):
        months = sorted({d.replace(day=1) for d in days if d > today})
        for ap in cfg.get("ignav_airports", []):
            for m in months:
                ahead = (m.year - today.year) * 12 + m.month - today.month
                want_h = intervals[min(ahead, len(intervals) - 1)]
                key = f"{direction}|{ap}|{m:%Y-%m}"
                last = checked.get(key)
                age_h = (now - dt.datetime.fromisoformat(last)).total_seconds() / 3600 if last else 1e9
                if age_h >= want_h:
                    combos.append((age_h / want_h, ahead, direction, ap, m, key))
    combos.sort(key=lambda c: (-c[0], c[1]))
    return combos


def run(cfg, key, origin, windows, today, usage_path, cache_path):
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
    n = min(per_run * cfg.get("ignav_burst_runs", 1), daily - u["used_day"])
    cap = cfg.get("ignav_total_cap")
    if cap:
        n = min(n, cap - u["total"])
    n = max(0, n)

    need_out = {w["out"] for w in windows}
    need_back = {w["back"] for w in windows}
    todo = plan(cfg, need_out, need_back, checked, today, now)[:n]
    ig = Ignav(key, cfg.get("ignav_market", "TR"))
    for _r, _ahead, direction, ap, m, ckey in todo:
        start, end = month_block(m, today)
        if end < start:
            continue
        o, d = (origin, ap) if direction == "out" else (ap, origin)
        try:
            res = ig.cheapest(o, d, start, end, 0 if cfg["direct_only"] else 1)
        except Exception as e:
            ig.errors += 1
            print(f"[uyarı] Ignav {o}->{d} {m:%Y-%m}: {e}", file=sys.stderr)
            if ig.errors >= 5 and ig.errors > ig.calls / 2:
                print("[uyarı] Ignav çok hata veriyor, durduruluyor", file=sys.stderr)
                break
            continue
        u["used_day"] += 1
        u["total"] += 1
        ts = now.isoformat(timespec="minutes")
        checked[ckey] = ts
        bucket = prices.setdefault(f"{direction}|{ap}", {})
        for date_s, p in res.items():
            bucket[date_s] = [p, ts]
        time.sleep(0.2)

    # süresi geçmiş tarihleri temizle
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
            age = (now - dt.datetime.fromisoformat(ts)).total_seconds() / 3600
            if age > max_age:
                continue
            out[direction].setdefault(dt.date.fromisoformat(date_s), {})[ap] = (p, ts)
    return out
