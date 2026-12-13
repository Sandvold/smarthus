"""Skrivebeskyttet: Inkbird-temperatur/utgang (Tuya) og Shelly-effekt hvert 10. sekund i 9 minutter."""
import os, sys, time, datetime, requests
sys.path.insert(0, os.path.dirname(__file__))
from tuya_timers import call
server = os.environ["SHELLY_SERVER"].strip().rstrip("/")
if not server.startswith("http"): server = "https://" + server
key = os.environ["SHELLY_AUTH_KEY"].strip()
token = call("GET", "/v1.0/token?grant_type=1")["access_token"]
t0 = time.time()
while time.time() - t0 < 540:
    t = datetime.datetime.now().strftime("%H:%M:%S")
    try:
        pr = call("GET", "/v2.0/cloud/thing/08353758d8bfc054d016/shadow/properties", token=token)["properties"]
        st = {x["code"]: x["value"] for x in pr}
        ink = f"temp {st.get('CurrentTempC')} set {st.get('SetTemp')} out {st.get('OutputState')} hot {st.get('hot')}"
    except Exception as e:
        ink = "tuya-feil " + str(e)[:60]
    try:
        j = requests.post(server + "/device/all_status", data={"auth_key": key}, timeout=30).json()
        w = j["data"]["devices_status"]["98a3167b1668"]["switch:2"].get("apower")
    except Exception as e:
        w = "shelly-feil"
    print(t, "W", w, "|", ink, flush=True)
    time.sleep(10)
