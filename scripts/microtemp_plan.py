"""Styrer Microtemp-gulvvarmen i Oslo etter config/microtemp_schedule.json (Oslo-tid).
Kjøres som steg i innsamlingen (ca. hvert kvarter). Setter manuell temperatur bare hvis termostaten står på noe annet.
Trygt å kjøre mange ganger. Bytter til sparetemp mens Oslo er stengt. enabled=false gir tilbake egen timeplan én gang."""
import datetime as dt, json, os, sys
from zoneinfo import ZoneInfo
import requests

def wanted(cfg, now):
    t = now.strftime("%H:%M")
    for a, b in cfg["windows"]:
        if a <= t < b:
            return float(cfg["comfort"])
    return float(cfg["setback"])

def main():
    U, P, K = (os.environ.get(x) for x in ("OJ_USERNAME", "OJ_PASSWORD", "OJ_API_KEY"))
    if not (U and P and K):
        print("Microtemp-plan: OJ-secrets mangler, hopper over"); return
    cfg = json.load(open("config/microtemp_schedule.json", encoding="utf-8"))
    serial = str(cfg["serial"])
    now = dt.datetime.now(ZoneInfo("Europe/Oslo"))
    want = wanted(cfg, now)
    closed = False
    url = os.environ.get("NEON_DATABASE_URL")
    con = None
    if url:
        try:
            import psycopg
            con = psycopg.connect(url, autocommit=True)
            con.execute("create table if not exists microtemp_plan_log (ts timestamptz not null default now(), serial text, action text, setpoint numeric)")
            row = con.execute("select value from smarthus_cfg where key = 'closed_places'").fetchone()
            closed = bool(row and isinstance(row[0], dict) and (row[0].get("oslo") or {}).get("closed"))
        except Exception as e:
            print("Microtemp-plan: Neon utilgjengelig:", type(e).__name__)
    if closed:
        want = float(cfg["setback"])
    if not (5 <= want <= 35) or round(want * 2) != want * 2:
        print("Microtemp-plan: ugyldig temperatur i konfig"); return
    CUST = int(os.environ.get("OJ_CUSTOMER_ID") or 15)
    HOST = os.environ.get("OJ_HOST") or "owd5-mh015-app.ojelectronics.com"
    B = f"https://{HOST}"
    r = requests.post(B + "/api/UserProfile/SignIn", timeout=30, json={"APIKEY": K, "ClientSWVersion": 1, "CustomerId": CUST, "UserName": U, "Password": P}).json()
    sid = r.get("SessionId")
    if not sid:
        print("Microtemp-plan: innlogging avvist"); return
    g = requests.get(B + "/api/Group/GroupContents", params={"sessionid": sid, "APIKEY": K}, timeout=30).json()
    th = None
    for grp in g.get("GroupContents") or []:
        for t in grp.get("Thermostats") or []:
            if str(t.get("SerialNumber")) == serial:
                th = t
    if not th:
        print("Microtemp-plan: fant ikke termostaten"); return
    if not cfg.get("enabled", True):
        if th.get("RegulationMode") == 3:
            mode, sp, label = 1, th.get("ManualModeSetpoint"), "tilbake til egen timeplan"
        else:
            print("Microtemp-plan: av, står allerede i timeplan"); return
    else:
        sp = int(round(want * 100))
        if sp < th.get("MinSetpoint", 0) or sp > th.get("MaxSetpoint", 99999):
            print("Microtemp-plan: utenfor termostatens grenser"); return
        if th.get("RegulationMode") == 3 and th.get("ManualModeSetpoint") == sp:
            print(f"Microtemp-plan: OK ({want:g} °C manuell)"); return
        mode, label = 3, f"manuell {want:g} °C"
    body = {"APIKEY": K, "SetGroup": {
        "ExcludeVacationData": False, "GroupId": th["GroupId"], "GroupName": th["GroupName"],
        "BoostEndTime": th["BoostEndTime"], "ComfortEndTime": th["ComfortEndTime"], "ComfortSetpoint": th["ComfortSetpoint"],
        "LastPrimaryModeIsAuto": True if mode == 1 else (th["LastPrimaryModeIsAuto"] if th.get("RegulationMode") == 3 else th.get("RegulationMode") == 1),
        "ManualModeSetpoint": sp, "RegulationMode": mode, "Schedule": th["Schedule"],
        "VacationEnabled": th["VacationEnabled"], "VacationBeginDay": th["VacationBeginDay"], "VacationEndDay": th["VacationEndDay"], "VacationTemperature": th["VacationTemperature"],
    }}
    res = requests.post(B + "/api/Group/UpdateGroup", params={"sessionid": sid}, json=body, timeout=30).json()
    ok = (res.get("ErrorCode") in (0, None)) and (res.get("ErrorCode") == 0 or res.get("Success"))
    print(f"Microtemp-plan: {label} -> " + ("OK" if ok else f"FEIL {res.get('ErrorCode')}"))
    if con is not None:
        try:
            con.execute("insert into microtemp_plan_log (serial, action, setpoint) values (%s,%s,%s)", (serial, label if ok else "feil: " + label, sp / 100))
        except Exception:
            pass

main()
