import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, timedelta

CBR = "https://www.cbr.ru/scripts/"
_lock = threading.Lock()
_cache = None
_next_try = 0.0


def _load(path):
    req = urllib.request.Request(CBR + path, headers={"User-Agent": "Mozilla/5.0 LombardCRM"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return ET.fromstring(resp.read())


def _num(text):
    return float("".join(text.split()).replace(",", "."))


def _fetch():
    root = _load("XML_daily.asp")
    rates = {
        v.findtext("CharCode").lower(): round(_num(v.findtext("Value")) / int(v.findtext("Nominal")), 4)
        for v in root.findall("Valute")
        if v.findtext("CharCode") in ("USD", "EUR")
    }
    try:
        d1, d2 = (d.strftime("%d/%m/%Y") for d in (date.today() - timedelta(days=14), date.today()))
        metals = _load(f"xml_metall.asp?date_req1={d1}&date_req2={d2}")
        gold = [_num(r.findtext("Buy")) for r in metals.findall("Record") if r.get("Code") == "1"][-1]
    except Exception:
        gold = None
    return {"usd": rates["usd"], "eur": rates["eur"], "gold": gold, "date": root.get("Date"), "stale": False}


def get_rates():
    global _cache, _next_try
    with _lock:
        if time.monotonic() >= _next_try:
            try:
                _cache = _fetch()
                _next_try = time.monotonic() + 3600
            except Exception:  # нет интернета или сайт ЦБ недоступен
                if _cache:
                    _cache = {**_cache, "stale": True}
                _next_try = time.monotonic() + 300
        return _cache
