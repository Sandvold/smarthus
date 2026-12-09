"""Skrivebeskyttet: timeforbruk (kWh) for Microtemp siste 3 døgn, Oslo-tid."""
import os, sys, datetime, requests
U, P, K = (os.environ.get(x) for x in ("OJ_USERNAME", "OJ_PASSWORD", "OJ_API_KEY"))
if not (U and P and K): print("mangler secrets"); sys.exit(0)
HOST = os.environ.get("OJ_HOST") or "owd5-mh015-app.ojelectronics.com"
B = f"https://{HOST}"
r = requests.post(B + "/api/UserProfile/SignIn", timeout=30, json={"APIKEY": K, "ClientSWVersion": 1, "CustomerId": int(os.environ.get("OJ_CUSTOMER_ID") or 15), "UserName": U, "Password": P}).json()
sid = r.get("SessionId")
g = requests.get(B + "/api/Group/GroupContents", params={"sessionid": sid, "APIKEY": K}, timeout=30).json()
ser = [t["SerialNumber"] for grp in g["GroupContents"] for t in grp.get("Thermostats") or []][0]
now = datetime.datetime.utcnow()
for back in (0, 1, 2):
    d = now - datetime.timedelta(days=back)
    j = requests.post(B + "/api/EnergyUsage/GetEnergyUsage", params={"sessionid": sid, "APIKEY": K}, json={"APIKEY": K, "SessionId": sid, "ThermostatID": ser, "ViewType": 1, "DateTime": d.strftime("%Y-%m-%dT%H:%M:%S")}, timeout=30).json()
    for e in j.get("EnergyUsage") or []:
        v = [round(x.get("EnergyKWattHour") or 0, 2) for x in e.get("Usage", [])]
        print(d.date(), "n", len(v), "sum", round(sum(v), 2), v)
