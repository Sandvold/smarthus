"""Skrivebeskyttet: leser effekten på Inkbird-uttaket (Shelly kanal 2) hvert 10. sekund i 9 minutter."""
import os, time, datetime, requests
server = os.environ["SHELLY_SERVER"].strip().rstrip("/")
if not server.startswith("http"): server = "https://" + server
key = os.environ["SHELLY_AUTH_KEY"].strip()
DEV = "98a3167b1668"
t0 = time.time(); last = None
while time.time() - t0 < 540:
    try:
        j = requests.post(server + "/device/all_status", data={"auth_key": key}, timeout=30).json()
        st = j["data"]["devices_status"][DEV]["switch:2"]
        t = datetime.datetime.now().strftime("%H:%M:%S")
        print(t, "apower", st.get("apower"), "wh", (st.get("aenergy") or {}).get("total"), flush=True)
    except Exception as e:
        print("feil", str(e)[:80], flush=True)
    time.sleep(10)
