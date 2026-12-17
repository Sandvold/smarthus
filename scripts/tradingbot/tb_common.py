"""Felles hjelpere for tradingbot-jobbene (papirhandel på Oslo Børs). Kun stdlib.

Neon-prosjektet «tradingbot» nås over Neons HTTPS-endepunkt (/sql) med env NEON_URL (repo-hemmelighet).
Hver `read`/`write` er ÉN forespørsel (flere setninger = én transaksjon), og det holdes aldri en åpen
forbindelse mens vi venter på Yahoo. NEON_URL skrives aldri ut.
"""
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

OSL = ZoneInfo("Europe/Oslo")
UA = "event-study-research/0.1 (personal, low volume)"
YAHOO_PAUSE = 3.2          # minst 3 s mellom Yahoo-spørringer
MAX_CONSEC_ERRORS = 5      # så mange feil på rad = Yahoo regnes som blokkert i denne kjøringen
_last_yahoo = [0.0]


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, file=sys.stderr, flush=True)


def _scrub(text):
    url = os.environ.get("NEON_URL", "")
    return text.replace(url, "***") if url else text


def _post(payload):
    url = os.environ["NEON_URL"]
    host = re.search(r"@([^/?]+)", url).group(1)
    req = urllib.request.Request(
        f"https://{host}/sql",
        data=json.dumps(payload).encode(),
        headers={"Neon-Connection-String": url, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read()[:300].decode("utf8", "replace")
        raise RuntimeError(_scrub(f"Neon HTTP {e.code}: {body}"))
    except Exception as e:
        raise RuntimeError(_scrub(f"Neon-feil: {type(e).__name__}: {e}"))


def read(queries):
    """queries: dict navn -> (sql, params). Én forespørsel. Returnerer dict navn -> liste av rader (dict)."""
    names = list(queries)
    res = _post({"queries": [{"query": queries[n][0], "params": queries[n][1]} for n in names]})
    return {n: r["rows"] for n, r in zip(names, res["results"])}


def write(statements):
    """statements: liste av (sql, params). Én forespørsel = én transaksjon (alt eller ingenting)."""
    if not statements:
        return
    _post({"queries": [{"query": s, "params": p} for s, p in statements]})


def jarr(rows):
    return json.dumps(rows, ensure_ascii=False)


# ---------- Yahoo ----------
def _yahoo_wait():
    d = YAHOO_PAUSE - (time.time() - _last_yahoo[0])
    if d > 0:
        time.sleep(d)
    _last_yahoo[0] = time.time()


class Chart:
    """Resultat av ett Yahoo-kall: status 'ok' | 'none' (404/ingen data) | 'err' (429, timeout, 5xx)."""

    def __init__(self, status, rows=None, divs=None, info=""):
        self.status, self.rows, self.divs, self.info = status, rows or [], divs or {}, info


def yahoo_chart(symbol, rng, div=False):
    """Ett kall, ingen retry. rows: [{day, open, high, low, close, volume}] stigende (Oslo-dato)."""
    _yahoo_wait()
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
           f"?interval=1d&range={rng}" + ("&events=div" if div else ""))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=20) as r:
            j = json.load(r)
    except urllib.error.HTTPError as e:
        return Chart("none" if e.code == 404 else "err", info=f"HTTP {e.code}")
    except Exception as e:
        return Chart("err", info=type(e).__name__)
    try:
        res = j["chart"]["result"][0]
    except Exception:
        return Chart("none", info="tomt svar")
    rows = []
    if res.get("timestamp"):
        q = res["indicators"]["quote"][0]
        for t, o, h, l, c, v in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"], q["volume"]):
            if c is None:
                continue
            day = dt.datetime.fromtimestamp(t, dt.timezone.utc).astimezone(OSL).date().isoformat()
            rows.append(dict(day=day, open=o, high=h, low=l, close=c, volume=v))
    divs = {}
    for v in (res.get("events", {}) or {}).get("dividends", {}).values():
        divs[time.strftime("%Y-%m-%d", time.gmtime(v["date"]))] = v["amount"]
    return Chart("ok", rows, divs)


class Fetcher:
    """Holder tellere slik at jobben avbryter (uten lange ventetider) når Yahoo åpenbart blokkerer."""

    def __init__(self, deadline_s):
        self.consec = 0
        self.blocked = False
        self.errors = []      # symboler som feilet
        self.skipped = []     # ikke forsøkt (blokkert/tidsfrist)
        self.t_end = time.time() + deadline_s

    def get(self, symbol, rng, div=False):
        if self.blocked or time.time() > self.t_end:
            self.skipped.append(symbol)
            return None
        c = yahoo_chart(symbol, rng, div)
        if c.status == "err":
            self.errors.append(f"{symbol}:{c.info}")
            self.consec += 1
            if self.consec >= MAX_CONSEC_ERRORS:
                self.blocked = True
                log(f"Yahoo regnes som blokkert etter {self.consec} feil på rad ({c.info})")
            return None
        self.consec = 0
        return c


# ---------- Newsweb og laks ----------
def http_json(url, data=None, tries=2, wait=2):
    for a in range(tries):
        try:
            hdr = {"User-Agent": UA}
            if data is not None:
                hdr["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(), headers=hdr)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            time.sleep(wait * (a + 1))
        except Exception:
            time.sleep(wait * (a + 1))
    return None


def newsweb_messages(days=3):
    rows, failed = [], []
    d0 = dt.datetime.now(OSL).date()
    for i in range(days):
        day = (d0 - dt.timedelta(days=i)).isoformat()
        j = http_json("https://api3.oslo.oslobors.no/v1/newsreader/list?"
                      + urllib.parse.urlencode({"fromDate": day, "toDate": day, "market": "XOSL"}))
        if not j:
            failed.append(day)
            continue
        for m in j["data"]["messages"]:
            if m.get("test"):
                continue
            rows.append(dict(msg_id=m["id"], sign=m["issuerSign"], issuer=m["issuerName"],
                             published_at=m["publishedTime"],
                             category=(m["category"][0]["category_en"] if m["category"] else ""),
                             title=m["title"][:300]))
        time.sleep(0.3)
    return rows, failed


def salmon_weeks():
    q = {"query": [{"code": "VareGrupper2", "selection": {"filter": "item", "values": ["01"]}},
                   {"code": "ContentsCode", "selection": {"filter": "item", "values": ["Vekt", "Kilopris"]}},
                   {"code": "Tid", "selection": {"filter": "top", "values": ["12"]}}],
         "response": {"format": "json-stat2"}}
    j = http_json("https://data.ssb.no/api/v0/no/table/03024", data=q)
    if not j:
        return None
    weeks = list(j["dimension"]["Tid"]["category"]["index"].keys())
    v = j["value"]
    return [dict(week=w, tonnes=v[i * 2], price=v[i * 2 + 1]) for i, w in enumerate(weeks) if v[i * 2 + 1] is not None]


# ---------- SQL for felles skriving ----------
SQL_PX = ("insert into px_daily(sign,day,open,high,low,close,volume) "
          "select sign,day,open,high,low,close,volume from json_to_recordset($1::json) as x"
          "(sign text,day date,open numeric,high numeric,low numeric,close numeric,volume bigint) "
          "on conflict (sign,day) do update set open=excluded.open,high=excluded.high,low=excluded.low,"
          "close=excluded.close,volume=excluded.volume")
SQL_CMD = ("insert into cmd_daily(sym,day,open,high,low,close,volume) "
           "select sym,day,open,high,low,close,volume from json_to_recordset($1::json) as x"
           "(sym text,day date,open numeric,high numeric,low numeric,close numeric,volume bigint) "
           "on conflict (sym,day) do update set open=excluded.open,high=excluded.high,low=excluded.low,"
           "close=excluded.close,volume=excluded.volume")
SQL_MSGS = ("insert into msgs(msg_id,sign,issuer,published_at,category,title) "
            "select msg_id,sign,issuer,published_at,category,title from json_to_recordset($1::json) as x"
            "(msg_id bigint,sign text,issuer text,published_at timestamptz,category text,title text) "
            "on conflict (msg_id) do nothing")
SQL_SALMON = ("insert into salmon_weekly(week,tonnes,price_nok_kg) select week,tonnes,price from "
              "json_to_recordset($1::json) as x(week text,tonnes numeric,price numeric) "
              "on conflict (week) do update set tonnes=excluded.tonnes, price_nok_kg=excluded.price_nok_kg")
SQL_RUN = "insert into runs(kind,summary) values ($1,$2)"
