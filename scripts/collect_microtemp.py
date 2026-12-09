"""Henter gulvvarmetermostater fra Microtemp/OJ Electronics-skyen (uoffisielt API), lagrer i Neon og skriver site/microtemp.json."""
import sys as _s, os as _o; _s.path.insert(0, _o.path.dirname(__file__)); import incr
import json, os, sys
import requests, psycopg

U, P, K = (os.environ.get(x) for x in ("OJ_USERNAME", "OJ_PASSWORD", "OJ_API_KEY"))
if not (U and P and K):
    print("OJ_USERNAME/OJ_PASSWORD/OJ_API_KEY mangler, hopper over Microtemp"); sys.exit(0)
CUST = int(os.environ.get("OJ_CUSTOMER_ID") or 15)
HOST = os.environ.get("OJ_HOST") or "owd5-mh015-app.ojelectronics.com"
SITE = "Oslo"
OUT = {"error": None, "customer": CUST, "thermostats": []}

def done():
    incr.preserve_on_error("site/microtemp.json", "thermostats", OUT)
    os.makedirs("site", exist_ok=True)
    json.dump(OUT, open("site/microtemp.json", "w"))

def val(d, *keys):
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None

try:
    r = requests.post(f"https://{HOST}/api/UserProfile/SignIn", timeout=30,
                      json={"APIKEY": K, "ClientSWVersion": 1, "CustomerId": CUST, "UserName": U, "Password": P}).json()
    if r.get("ErrorCode") not in (0, None) or not r.get("SessionId"):
        OUT["error"] = f"Innlogging avvist (ErrorCode {r.get('ErrorCode')}). Sjekk kunde-ID, brukernavn og passord."
        done(); print(OUT["error"]); sys.exit(0)
    sid = r["SessionId"]; g = {}; tried = []
    for method, path in (("GET", "/api/Group/GroupContents"),):
        q = {"sessionid": sid, "APIKEY": K}
        resp = requests.request(method, f"https://{HOST}{path}", timeout=30, params=q if method == "GET" else None,
                                json=None if method == "GET" else {"SessionId": sid, "APIKEY": K})
        try:
            j = resp.json()
        except Exception:
            j = {}
        tried.append(f"{method} {path.split('/')[-1]}: HTTP {resp.status_code} " + (str(j.get("Message") or j.get("MessageDetail") or sorted(j.keys()))[:120] if isinstance(j, dict) else "liste"))
        if resp.status_code == 200 and isinstance(j, dict) and "GroupContents" in j:
            g = j; break
    if not g:
        OUT["error"] = "Fant ikke riktig endepunkt for termostatlisten."; done(); print(OUT["error"]); sys.exit(0)
    if g.get("ErrorCode") not in (0, None):
        OUT["error"] = f"Henting feilet (ErrorCode {g.get('ErrorCode')})"; done(); print(OUT["error"]); sys.exit(0)
    gc = g.get("GroupContents") or []
    found = []
    for grp in g.get("GroupContents") or []:
        for t in (grp.get("Thermostats") or grp.get("Thermostat") or grp.get("Devices") or []):
            c = lambda x: None if x is None else round(float(x) / 100, 1)
            found.append({"serial": str(val(t, "SerialNumber", "Id")), "name": val(t, "ThermostatName", "Name") or grp.get("GroupName"),
                          "room": c(val(t, "RoomTemperature")), "floor": c(val(t, "FloorTemperature")),
                          "set": c(val(t, "ManualModeSetpoint")) if val(t, "RegulationMode") == 3 else None,
                          "heating": bool(val(t, "Heating")), "mode": val(t, "RegulationMode"), "online": val(t, "Online")})
    with psycopg.connect(os.environ["NEON_DATABASE_URL"]) as con:
        con.execute("""create table if not exists microtemp_readings (ts timestamptz not null default now(), serial text, name text,
            room numeric, floor numeric, setpoint numeric, heating boolean, mode int)""")
        con.execute("create index if not exists microtemp_ts on microtemp_readings (ts)")
        for t in found:
            con.execute("insert into microtemp_readings (serial,name,room,floor,setpoint,heating,mode) values (%s,%s,%s,%s,%s,%s,%s)",
                        (t["serial"], t["name"], t["room"], t["floor"], t["set"], t["heating"], t["mode"]))
        # Energi (kWh per døgn). Endepunktet vil ha serienummeret som ThermostatID, svarer nyeste dag først, 7 dager per kall.
        import datetime as _dt
        from zoneinfo import ZoneInfo
        con.execute("create table if not exists microtemp_energy (serial text, day date, kwh numeric, primary key (serial, day))")
        today = _dt.datetime.now(ZoneInfo("Europe/Oslo")).date()
        for t in found:
            for off in (0, 7, 14, 21, 28):
                d0 = today - _dt.timedelta(days=off)
                try:
                    e = requests.post(f"https://{HOST}/api/EnergyUsage/GetEnergyUsage", params={"sessionid": sid, "APIKEY": K}, timeout=30,
                                      json={"APIKEY": K, "SessionId": sid, "ThermostatID": t["serial"], "ViewType": 2, "DateTime": d0.strftime("%Y-%m-%dT12:00:00")}).json()
                    vals = [x.get("EnergyKWattHour") for x in (e.get("EnergyUsage") or [{}])[0].get("Usage", [])]
                except Exception:
                    continue
                for i, v in enumerate(vals):
                    if v:  # 0 betyr ikke rapportert ennå
                        con.execute("insert into microtemp_energy (serial,day,kwh) values (%s,%s,%s) on conflict (serial,day) do update set kwh = excluded.kwh",
                                    (t["serial"], d0 - _dt.timedelta(days=i + 1), v))
        OUT["energy"] = {}
        for s_, d_, k_ in con.execute("select serial, day, kwh from microtemp_energy where day > %s order by day", (today - _dt.timedelta(days=60),)).fetchall():
            OUT["energy"].setdefault(s_, []).append({"day": d_.isoformat(), "kwh": float(k_)})
        out = {}
        f = lambda x: None if x is None else float(x)
        PREV, SINCE = incr.prev_entities("site/microtemp.json", "thermostats", lambda e: e.get("serial"))
        for s, n, ts, ro, fl, st, he, mo in con.execute("select serial,name,ts,room,floor,setpoint,heating,mode from microtemp_readings where ts > %s order by ts", (SINCE or incr.window(30),)).fetchall():
            d = out.setdefault(s, {"serial": s, "name": n, "site": SITE, "rows": []})
            d["rows"].append({"t": ts.isoformat(), "room": f(ro), "floor": f(fl), "set": f(st), "heat": he, "mode": mo})
    OUT["thermostats"] = list(incr.merge(out, PREV, 30).values())
    if not found:
        OUT["error"] = "Innlogging OK, men ingen termostater i svaret."
    print("Microtemp: termostater", len(found))
except Exception as e:
    OUT["error"] = "Feil: " + type(e).__name__
    print(OUT["error"])
done()
