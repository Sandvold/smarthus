"""Henter romtemperatur og innstilt temperatur fra Adax, lagrer i Neon og skriver site/adax.json."""
import json, os, sys, requests, psycopg
import incr
ID, PW = os.environ.get("ADAX_ACCOUNT_ID", "").strip(), os.environ.get("ADAX_PASSWORD", "").strip()
if not ID or not PW:
    print("Adax-secrets mangler, hopper over"); sys.exit(0)
API = "https://api-1.adax.no/client-api"
_CFG = json.load(open("config/adax.json"))
NAMES = _CFG.get("homes", {})
IGNORE = set(_CFG.get("ignore_rooms", []))
try:
    HOLD = json.load(open("config/adax_hold.json")).get("rooms", {})
except Exception:
    HOLD = {}
def hold_target(sched):
    """Ønsket måltemperatur nå (Oslo-tid): siste tidspunkt som har passert, ellers gårsdagens siste."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Europe/Oslo")).strftime("%H:%M")
    s = sorted(sched, key=lambda x: x["time"])
    prev = [x for x in s if x["time"] <= now]
    return (prev[-1] if prev else s[-1])["target"]
t = requests.post(API + "/auth/token", data={"grant_type": "password", "username": ID, "password": PW}, timeout=30)
t.raise_for_status()
j = requests.get(API + "/rest/v1/content/", headers={"Authorization": "Bearer " + t.json()["access_token"]}, timeout=30).json()
homes = {h["id"]: h["name"] for h in j.get("homes", [])}
with psycopg.connect(os.environ["NEON_DATABASE_URL"]) as con:
    con.execute("create table if not exists smarthus_cfg (key text primary key, value jsonb not null, updated_at timestamptz not null default now())")
    cp_row = con.execute("select value from smarthus_cfg where key = 'closed_places'").fetchone()
    closed_places = cp_row[0] if (cp_row and isinstance(cp_row[0], dict)) else {}
    os.makedirs("site", exist_ok=True)
    json.dump(closed_places, open("site/closed_places.json", "w", encoding="utf-8"), ensure_ascii=False)
    # Håndhev stengt-temperatur hvis Adax-appens eget ukesprogram har overstyrt rommet
    fix_rooms, fix_names = [], []
    closed_ids = set()  # rom på stengte steder: tidsplanen skal aldri røre disse
    for r in j.get("rooms", []):
        if r["id"] in IGNORE: continue
        hname = NAMES.get(homes.get(r.get("homeId")), homes.get(r.get("homeId")) or "")
        txt = f"{hname} {r.get('name') or ''}".lower()
        pl = "drivhus" if ("drivhus" in txt or "oppvarmet" in txt) else ("oslo" if "oslo" in txt else "arendal")
        cp = closed_places.get(pl) or {}
        if cp.get("closed"): closed_ids.add(r["id"])
        want_c = cp.get("adax")
        if cp.get("closed") and isinstance(want_c, (int, float)):
            want_100 = int(round(want_c * 100))
            if r.get("targetTemperature") != want_100:
                fix_rooms.append({"id": r["id"], "targetTemperature": str(want_100)})
                fix_names.append((r, want_100, pl, f"{r.get('name')} ({r.get('targetTemperature', 0)/100:.1f}->{want_c})"))
    # Tidsplan-vakt (test): hold rommet på ønsket temperatur etter config/adax_hold.json
    hold_names = []
    for r in j.get("rooms", []):
        h = HOLD.get(str(r["id"]))
        if not h or r["id"] in IGNORE or r["id"] in closed_ids: continue
        want_100 = int(round(hold_target(h["schedule"]) * 100))
        if r.get("targetTemperature") != want_100:
            fix_rooms.append({"id": r["id"], "targetTemperature": str(want_100)})
            hold_names.append((r, want_100, f"{r.get('name')} ({r.get('targetTemperature', 0)/100:.1f}->{want_100/100:.0f})"))
    if hold_names:
        try:
            cr = requests.post(API + "/rest/v1/control/", headers={"Authorization": "Bearer " + t.json()["access_token"], "content-type": "application/json"},
                               json={"rooms": [f for f in fix_rooms if any(f["id"] == x[0]["id"] for x in hold_names)]}, timeout=30)
            if cr.ok:
                for r, want_100, _ in hold_names: r["targetTemperature"] = want_100
            msg = ", ".join(x[2] for x in hold_names)[:120]
            con.execute("create table if not exists ctl_log (ts timestamptz not null default now(), email text, did text, action text, code int, message text)")
            con.execute("insert into ctl_log (email, did, action, code, message) values ('adax-hold', 'adax', 'hold plan', %s, %s)", (0 if cr.ok else cr.status_code, msg))
            print("Adax hold:", "OK" if cr.ok else f"HTTP {cr.status_code}", msg)
        except Exception as e:
            print("Adax hold feilet:", type(e).__name__, str(e)[:100])
        fix_rooms = [f for f in fix_rooms if not any(f["id"] == x[0]["id"] for x in hold_names)]
    if fix_rooms:
        try:
            cr = requests.post(API + "/rest/v1/control/", headers={"Authorization": "Bearer " + t.json()["access_token"], "content-type": "application/json"},
                               json={"rooms": fix_rooms}, timeout=30)
            ok = cr.ok
            if ok:
                for r, want_100, _, _ in fix_names:
                    r["targetTemperature"] = want_100
            msg = ", ".join(x[3] for x in fix_names)[:120]
            con.execute("create table if not exists ctl_log (ts timestamptz not null default now(), email text, did text, action text, code int, message text)")
            con.execute("insert into ctl_log (email, did, action, code, message) values ('stengt-vakt', 'adax', 'hold stengt', %s, %s)", (0 if ok else cr.status_code, msg))
            print("Adax stengt-vakt:", "OK" if ok else f"HTTP {cr.status_code}", msg)
        except Exception as e:
            print("Adax stengt-vakt feilet:", type(e).__name__, str(e)[:100])
    con.execute("""create table if not exists adax_readings (ts timestamptz not null default now(),
        room_id bigint, home text, room text, temp numeric, target numeric, heating boolean)""")
    for r in j.get("rooms", []):
        con.execute("insert into adax_readings (room_id,home,room,temp,target,heating) values (%s,%s,%s,%s,%s,%s)",
            (r["id"], homes.get(r.get("homeId")), r["name"],
             r["temperature"] / 100 if r.get("temperature") is not None else None,
             r["targetTemperature"] / 100 if r.get("targetTemperature") is not None else None,
             r.get("heatingEnabled")))
    prev, since = incr.prev_entities("site/adax.json", "rooms", lambda e: int(e["id"]) if str(e.get("id", "")).isdigit() else None)
    rows = con.execute("select room_id, home, room, ts, temp, target, heating from adax_readings where ts > %s order by ts", (since or incr.window(14),)).fetchall()
out = {}
for rid, home, room, ts, temp, target, heating in rows:
    if rid in IGNORE: continue
    d = out.setdefault(rid, {"id": str(rid), "home": NAMES.get(home, home), "name": room, "rows": []})
    d["rows"].append({"t": ts.isoformat(), "temp": None if temp is None else float(temp), "target": None if target is None else float(target), "on": heating})
out = {k: v for k, v in incr.merge(out, prev, 14).items() if k not in IGNORE}
import time
hdr = {"Authorization": "Bearer " + t.json()["access_token"]}
now = int(time.time() * 1000)
for rid, d in out.items():
    try:
        q = requests.get(f"{API}/rest/v1/energy_log/{rid}?fromTime={now - 15 * 86400000}&toTime={now}", headers=hdr, timeout=30)
        d["energy"] = [[p["fromTime"], p["toTime"], round(p["energyWh"] / 1000, 3)] for p in (q.json().get("points") or []) if p.get("energyWh") is not None] if q.status_code == 200 else []
    except Exception as e:
        d["energy"] = []; print("Adax energi feilet", rid, type(e).__name__)
json.dump({"rooms": list(out.values())}, open("site/adax.json", "w"), ensure_ascii=False)
print("Adax: rom", len(out), "rader", len(rows))
