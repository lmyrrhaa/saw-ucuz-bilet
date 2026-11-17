"""Pegasus fiyat takvimi (flypgs.com'un kendi sitesinde kullandığı uç noktalar).

Resmi API değildir; site değişirse bozulabilir. Hata olursa sistem
Aviasales verisiyle çalışmaya devam eder.
"""
import datetime as dt
import sys
import time

import requests

BASE = "https://www.flypgs.com/apint"
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://www.flypgs.com",
    "Referer": "https://www.flypgs.com/",
    "Accept-Language": "tr-TR,tr;q=0.9",
}


class Pegasus:
    def __init__(self, origin="SAW", currency="EUR", delay=0.4):
        self.origin, self.currency, self.delay = origin, currency, delay
        self.s = requests.Session()
        self.s.headers.update(HEADERS)
        self.calls = self.errors = 0

    def destinations(self):
        """SAW'dan aktarmasız uçulan yurt dışı havalimanları: [(port, ülke)]."""
        r = self.s.get(f"{BASE}/pm/arr/tr/{self.origin}", timeout=30)
        r.raise_for_status()
        out = []
        for c in r.json().get("list", []):
            for p in c.get("ports", []):
                code = p.get("portCode", "")
                if p.get("domestic") or not p.get("isDirectFlight") or "_" in code:
                    continue
                out.append((code, c.get("countryCode")))
        return sorted(set(out))

    def calendar(self, dep, arr, start):
        """start ayından itibaren ~3 ayın günlük en ucuz tek yön fiyatı: {tarih: (fiyat, kampanya)}."""
        body = {"depPort": dep, "arrPort": arr, "flightDate": start.isoformat(),
                "currency": self.currency}
        for attempt in range(2):
            try:
                self.calls += 1
                r = self.s.post(f"{BASE}/cheapfare/flight-calender-prices", json=body, timeout=30)
                time.sleep(self.delay)
                if r.status_code in (403, 429):
                    self.errors += 1
                    time.sleep(5)
                    continue
                r.raise_for_status()
                days = {}
                for m in r.json().get("cheapFareFlightCalenderModelList") or []:
                    for d in m.get("days") or []:
                        fare = d.get("cheapFare")
                        if fare and fare.get("amount"):
                            days[dt.date.fromisoformat(d["flightDate"])] = (
                                float(fare["amount"]), bool(d.get("campaignFare")))
                return days
            except Exception as e:
                self.errors += 1
                print(f"[uyarı] Pegasus {dep}->{arr} {start}: {e}", file=sys.stderr)
                time.sleep(2)
        return {}


def month_chunks(dates, today):
    """İhtiyaç duyulan ayları 3'erli bloklara ayırır, her bloğun başlangıç tarihini döner."""
    months = sorted({d.replace(day=1) for d in dates})
    starts, cover_until = [], None
    for m in months:
        if cover_until and m < cover_until:
            continue
        starts.append(max(m, today))
        y, mo = m.year + (m.month + 2) // 12, (m.month + 2) % 12 + 1
        cover_until = dt.date(y, mo, 1)
    return starts
