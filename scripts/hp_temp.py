"""Setter innstilt temperatur (temp_set) på varmepumpen i Arendal. Kun denne ene kommandoen, 20-45 °C."""
import os, sys, time
from tuya_timers import call

DEV = "bfd14e6aab2c5f419al41c"
t = int(os.environ["TEMP"])
if not 20 <= t <= 45:
    sys.exit("temperatur må være 20-45")
token = call("GET", "/v1.0/token?grant_type=1")["access_token"]
call("POST", f"/v1.0/devices/{DEV}/commands", {"commands": [{"code": "temp_set", "value": t}]}, token)
time.sleep(5)
st = call("GET", f"/v1.0/devices/{DEV}/status", token=token) or []
now = next((x.get("value") for x in st if x.get("code") == "temp_set"), None)
print("Sendt", t, "- pumpa melder", now)
if now != t:
    sys.exit("Pumpa bekreftet ikke verdien")
