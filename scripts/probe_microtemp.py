"""Skrivebeskyttet undersøkelse av OJ/Microtemp: viser feltnavn og enkle verdier for termostaten, og leter etter energi-endepunkt."""
import os, json, sys, datetime
import requests
U, P, K = (os.environ.get(x) for x in ("OJ_USERNAME", "OJ_PASSWORD", "OJ_API_KEY"))
if not (U and P and K):
    print("mangler OJ-secrets"); sys.exit(0)
CUST = int(os.environ.get("OJ_CUSTOMER_ID") or 15)
HOST = os.environ.get("OJ_HOST") or "owd5-mh015-app.ojelectronics.com"
B = f"https://{HOST}"
r = requests.post(B + "/api/UserProfile/SignIn", timeout=30, json={"APIKEY": K, "ClientSWVersion": 1, "CustomerId": CUST, "UserName": U, "Password": P}).json()
sid = r.get("SessionId")
print("innlogging", "ok" if sid else "feilet", r.get("ErrorCode"))
if not sid: sys.exit(0)
g = requests.get(B + "/api/Group/GroupContents", params={"sessionid": sid, "APIKEY": K}, timeout=30).json()
tid = None
for grp in g.get("GroupContents") or []:
    print("GRUPPE-felt:", sorted(k for k in grp.keys() if k not in ("Thermostats",)))
    for k, v in grp.items():
        if k != "Thermostats" and not isinstance(v, (dict, list)) and "name" not in k.lower():
            print("  ", k, "=", v)
    for t in grp.get("Thermostats") or []:
        tid = t.get("Id") or t.get("ThermostatId") or t.get("SerialNumber")
        print("TERMOSTAT-felt:")
        for k, v in sorted(t.items()):
            if isinstance(v, (dict, list)):
                print("  ", k, "= <", type(v).__name__, len(v), ">")
            elif "name" in k.lower() or "mac" in k.lower():
                print("  ", k, "= <skjult>")
            else:
                print("  ", k, "=", v)
print("tid", tid)
now = datetime.datetime.utcnow()
cands = [
    ("GET", "/api/EnergyUsage/GetEnergyUsage"), ("POST", "/api/EnergyUsage/GetEnergyUsage"),
    ("GET", "/api/Energy/GetEnergyUsage"), ("POST", "/api/Energy/GetEnergyUsage"),
    ("GET", "/api/Thermostat/GetEnergyUsage"), ("POST", "/api/Thermostat/GetEnergyUsage"),
    ("GET", "/api/Group/GetEnergyUsage"), ("POST", "/api/Group/GetEnergyUsage"),
    ("GET", "/api/Thermostat/GetThermostatEnergyUsage"), ("POST", "/api/Thermostat/GetThermostatEnergyUsage"),
]
for m, p in cands:
    q = {"sessionid": sid, "APIKEY": K}
    body = {"APIKEY": K, "SessionId": sid, "ThermostatID": tid, "ThermostatId": tid, "Interval": 1, "DateTime": now.strftime("%Y-%m-%dT%H:%M:%S"), "ViewType": 1, "HistoryType": 1}
    try:
        resp = requests.request(m, B + p, params=q, json=None if m == "GET" else body, timeout=20)
        txt = resp.text.replace(sid, "<sid>")[:300]
        print(m, p, resp.status_code, txt)
    except Exception as e:
        print(m, p, "feil", type(e).__name__)
