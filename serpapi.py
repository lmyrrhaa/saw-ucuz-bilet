"""SerpApi Google Flights — canlı fiyat (Pegasus/AJet kampanyaları dahil).

Aylık arama kotası data/serpapi_usage.json'da tutulur ve gün içindeki
çalışmalara eşit dağıtılır.
"""
import calendar
import datetime as dt
import json
import sys

import requests

URL = "https://serpapi.com/search.json"


class SerpApi:
    def __init__(self, key, cfg):
        self.key, self.cfg = key, cfg

    def round_trip(self, origin, arrivals, out, back, stops=None):
        """back=None ise tek yön arama yapar."""
        params = {
            "engine": "google_flights", "api_key": self.key, "type": 2 if back is None else 1,
            "departure_id": origin, "arrival_id": ",".join(arrivals),
            "outbound_date": out.isoformat(),
            "currency": self.cfg["currency"].upper(), "hl": "tr", "gl": "tr",
            "stops": stops if stops is not None else (1 if self.cfg["direct_only"] else 0), "sort_by": 2,
        }
        if back is not None:
            params["return_date"] = back.isoformat()
        r = requests.get(URL, params=params, timeout=90)
        r.raise_for_status()
        j = r.json()
        if j.get("error"):
            raise RuntimeError(j["error"])
        url = (j.get("search_metadata") or {}).get("google_flights_url", "")
        res = []
        for it in (j.get("best_flights") or []) + (j.get("other_flights") or []):
            legs = it.get("flights") or []
            if not legs or not it.get("price"):
                continue
            res.append({
                "airport": legs[-1]["arrival_airport"]["id"],
                "price": float(it["price"]),
                "airline": ", ".join(sorted({l.get("airline", "") for l in legs})),
                "flight_no": " ".join(l.get("flight_number", "") for l in legs),
                "via": ",".join(l["arrival_airport"]["id"] for l in legs[:-1]),
                "url": url,
            })
        return res


# ---------- kota ----------
def _cycle(now, reset_day):
    """SerpApi kotası hesap açılış gününde yenilenir: (dönem başı, sonraki dönem başı)."""
    def mk(y, m):
        d = min(reset_day, calendar.monthrange(y, m)[1])
        return dt.date(y, m, d)
    today = now.date()
    start = mk(today.year, today.month)
    if today < start:
        y, m = (today.year, today.month - 1) if today.month > 1 else (today.year - 1, 12)
        start = mk(y, m)
    y, m = (start.year, start.month + 1) if start.month < 12 else (start.year + 1, 1)
    return start, mk(y, m)


def allowance(usage_path, cfg, now):
    """Bu çalışmada kaç arama yapılabilir (dönem kotasını kalan çalışmalara eşit böler)."""
    start, nxt = _cycle(now, cfg.get("serpapi_reset_day", 1))
    try:
        u = json.loads(usage_path.read_text())
    except Exception:
        u = {}
    if u.get("month") != start.isoformat():
        u = {"month": start.isoformat(), "used": 0}
    quota = cfg.get("serpapi_monthly_quota", 250) - cfg.get("serpapi_reserve", 10)
    remaining = max(0, quota - u["used"])
    days_left = max(1, (nxt - now.date()).days)
    runs_left = max(1, days_left * cfg.get("runs_per_day", 8))
    n = round(remaining / runs_left) or (1 if remaining > runs_left / 2 else 0)
    return min(n, remaining, cfg.get("serpapi_max_per_run", 3)), u


def save_usage(usage_path, u):
    usage_path.write_text(json.dumps(u))


# ---------- aday seçimi ----------
def pick_searches(cand_by_window, checked, n, today, recheck_days, max_airports=7):
    """En umut verici (pencere, havalimanları) gruplarını seçer.

    cand_by_window: {(out, back, label): [(oran, havalimanı)]}  — oran = önbellek fiyatı / bütçe
    checked: {"out|back": "YYYY-MM-DD"} — son SerpApi kontrol tarihi (tek yönde back=None)
    """
    ranked = []
    for (out, back, label), lst in cand_by_window.items():
        last = checked.get(f"{out}|{back}")
        if last and (today - dt.date.fromisoformat(last)).days < recheck_days:
            continue
        lst = sorted(lst)[:max_airports]
        score = lst[0][0] - 0.02 * len(lst)  # en iyi oran + çok aday bonusu
        ranked.append((score, out, back, label, [a for _, a in lst]))
    ranked.sort(key=lambda x: (x[0], x[1]))
    return ranked[:n]
