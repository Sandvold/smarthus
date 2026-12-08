"""Kjører tidsplanen i config/engo_schedule.json for Engo-termostatene i Oslo (gang og Kristians rom).
Startes av GitHub Actions rundt hvert skifte. Finner hvilken verdi som skal gjelde nå (Oslo-tid)
og sender den bare hvis termostaten står på noe annet. Trygt å kjøre mange ganger."""
import datetime as dt, json, os, sys, time
from zoneinfo import ZoneInfo
sys.path.insert(0, os.path.dirname(__file__))
from tuya_timers import call

def wanted(cfg, now):
    # Gå bakover dag for dag til vi finner siste skifte før nå
    for back in range(0, 8):
        day = now - dt.timedelta(days=back)
        idx = (day.weekday() + 1) % 7  # loops: søndag først
        cands = [t for t in cfg["timers"] if t["loops"][idx] == "1"]
        cands = [t for t in cands if back > 0 or t["time"] <= now.strftime("%H:%M")]
        if cands:
            return max(cands, key=lambda t: t["time"])
    return None

def load_cfg():
    cfg = json.load(open("config/engo_schedule.json", encoding="utf-8"))
    closed_oslo = None
    url = os.environ.get("NEON_DATABASE_URL")
    if url:
        try:
            import psycopg
            with psycopg.connect(url) as con:
                con.execute("create table if not exists smarthus_cfg (key text primary key, value jsonb not null, updated_at timestamptz not null default now())")
                row = con.execute("select value from smarthus_cfg where key = 'engo_schedule'").fetchone()
                if row and isinstance(row[0], dict) and row[0].get("timers"):
                    # Repo-filen er grunnlaget (enheter, faste verdier). Neon-raden (Program-fanen) gir bare tider, pause og overstyringer.
                    for k in ("timers", "paused", "overrides", "device_timers"):
                        if k in row[0]:
                            cfg[k] = row[0][k]
                cp_row = con.execute("select value from smarthus_cfg where key = 'closed_places'").fetchone()
                if cp_row and isinstance(cp_row[0], dict) and (cp_row[0].get("oslo") or {}).get("closed"):
                    closed_oslo = cp_row[0]["oslo"]
        except Exception as e:
            print("Engo-plan: klarte ikke lese fra Neon, bruker fil:", str(e)[:100])
    os.makedirs("site", exist_ok=True)
    with open("site/engo_schedule.json", "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False)
    return cfg, closed_oslo

def enforce_holiday(dev, name, token, engo_cfg):
    st = {x["code"]: x["value"] for x in call("GET", f"/v1.0/devices/{dev}/status", token=token)}
    want_temp = int(round(float(engo_cfg.get("holiday", 12)) * 10))
    want_floor = int(round(float(engo_cfg.get("floor", 5)) * 10))
    if st.get("run_mode") == "holiday" and st.get("min_heat_temp_set_f") == want_floor and st.get("warm_floor") == "OFF":
        print(f"{name}: Oslo er stengt og står i ferie, OK"); return
    print(f"{name}: Oslo er stengt, men stod på run_mode={st.get('run_mode')} gulv={st.get('min_heat_temp_set_f')} — setter ferie")
    cmds = [
        {"code": "min_heat_temp_set_f", "value": want_floor},
        {"code": "warm_floor", "value": "OFF"},
        {"code": "holiday_temp_set", "value": want_temp},
        {"code": "holiday_days_set", "value": 30},
    ]
    call("POST", f"/v1.0/devices/{dev}/commands", {"commands": cmds}, token)
    time.sleep(1)
    call("POST", f"/v1.0/devices/{dev}/commands", {"commands": [{"code": "run_mode", "value": "holiday"}]}, token)
    print(f"{name}: ferie sendt")

def main():
    cfg, closed_oslo = load_cfg()
    if closed_oslo:
        token = call("GET", "/v1.0/token?grant_type=1")["access_token"]
        engo_cfg = closed_oslo.get("engo") or {}
        for dev, name in (cfg.get("devices") or {cfg["device"]: "Engo"}).items():
            try:
                enforce_holiday(dev, name, token, engo_cfg)
            except Exception as e:
                print(f"{name}: ferie-feil {str(e)[:120]}")
        return
    if cfg.get("paused"):
        print("Tidsplanen er satt på pause"); return
    now = dt.datetime.now(ZoneInfo("Europe/Oslo"))
    t = wanted(cfg, now)
    if not t and not cfg.get("device_timers"):
        print("Ingen regel"); return
    token = call("GET", "/v1.0/token?grant_type=1")["access_token"]
    for dev, name in (cfg.get("devices") or {cfg["device"]: "Engo"}).items():
        try:
            one(cfg, t, now, dev, name, token)
        except Exception as e:  # én termostat som feiler skal ikke stoppe den andre
            print(f"{name}: feil {str(e)[:120]}")

def one(cfg, t, now, dev, name, token):
    own = (cfg.get("device_timers") or {}).get(dev)
    if own:  # egne tider for denne termostaten
        t = wanted({"timers": own}, now)
    if not t:
        print(f"{name}: ingen regel"); return
    st = {x["code"]: x["value"] for x in call("GET", f"/v1.0/devices/{dev}/status", token=token)}
    if st.get("run_mode") == "holiday":
        print(f"{name}: står på ferie, tidsplanen hopper over"); return
    want = dict(t["set"])
    for k, m in cfg.get("overrides", {}).get(dev, {}).items():  # egne verdier per termostat, f.eks. høyere nattsenking
        if k in want and isinstance(m, dict) and str(want[k]) in m:
            want[k] = m[str(want[k])]
    diff = [{"code": k, "value": v} for k, v in want.items() if st.get(k) != v]
    print(f"{name} {now:%a %H:%M}: regel {t['time']} «{t['alias']}» -> {want} (avvik: {[d['code'] for d in diff]})")
    if diff:
        call("POST", f"/v1.0/devices/{dev}/commands", {"commands": diff}, token)
        print("Sendt")
    for f in cfg.get("fixed", []):
        if st.get(f["code"]) != f["value"]:
            call("POST", f"/v1.0/devices/{dev}/commands", {"commands": [f]}, token)
            print("Rettet fast verdi", f)

if __name__ == "__main__":
    main()
