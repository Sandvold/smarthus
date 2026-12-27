"""Lagrer Salus-rommene (fra site/salus2.json) som historikk i Neon-tabellen salus_readings. Kun lesing av Salus-data."""
import json, os, sys
import psycopg

try:
    d = json.load(open("site/salus2.json", encoding="utf-8"))
except (OSError, ValueError):
    print("Salus-logg: ingen salus2.json"); sys.exit(0)
ts, devs = d.get("updated"), d.get("devices") or []
if not ts or not devs:
    print("Salus-logg: ingen målinger"); sys.exit(0)
with psycopg.connect(os.environ["NEON_DATABASE_URL"]) as con:
    con.execute("""create table if not exists salus_readings (ts timestamptz not null, code text not null, name text,
        temp real, setpoint real, running boolean, hum real, primary key (code, ts))""")
    n = 0
    for x in devs:
        run = x.get("running")
        # samme tidsstempel (gammel fil fra cache) lagres ikke to ganger
        n += con.execute("""insert into salus_readings (ts, code, name, temp, setpoint, running, hum)
            values (%s,%s,%s,%s,%s,%s,%s) on conflict do nothing""",
            (ts, x.get("code"), x.get("name"), x.get("temp"), x.get("setpoint"), None if run is None else bool(run), x.get("hum"))).rowcount
print("Salus-logg: nye rader", n)
