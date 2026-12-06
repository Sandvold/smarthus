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
def tryit(body):
    resp = requests.post(B + "/api/EnergyUsage/GetEnergyUsage", params={"sessionid": sid, "APIKEY": K}, json=body, timeout=20)
    try: j = resp.json()
    except Exception: return resp.status_code, resp.text[:150].replace(sid, "<sid>")
    eu = j.get("EnergyUsage") if isinstance(j, dict) else None
    if eu is None: return resp.status_code, str(j)[:200].replace(sid, "<sid>")
    out = []
    for e in eu:
        v = [x.get("EnergyKWattHour") for x in e.get("Usage", [])]
        out.append({"n": len(v), "sum": round(sum(x or 0 for x in v), 2), "v": [round(x or 0, 2) for x in v[:32]], "andre": [k for k in e if k != "Usage"]})
    return resp.status_code, out
for vt in (0, 1, 2, 3):
    for dt in (now, now - datetime.timedelta(days=1)):
        body = {"APIKEY": K, "SessionId": sid, "ThermostatID": tid, "ViewType": vt, "DateTime": dt.strftime("%Y-%m-%dT%H:%M:%S")}
        print("ViewType", vt, dt.date(), tryit(body))
body = {"APIKEY": K, "SessionId": sid, "ThermostatID": tid, "ViewType": 1, "DateTime": now.strftime("%Y-%m-%dT%H:%M:%S"), "HistoryCount": 7}
print("HistoryCount 7", tryit(body))
