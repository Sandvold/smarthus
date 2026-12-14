"""Laster site/*.json opp i Neon (tabell site_files), så de kan leveres bak innlogging.
Lagrer også en gzip-komprimert kopi (gz, base64) som funksjonen «data» sender til nettleseren,
og laster bare opp filer som faktisk er endret (md5), så nettleseren bare henter det som er nytt.
Med filnavn som argument lastes bare de opp (brukes av homey.yml, som har gamle kopier av de andre filene)."""
import base64, glob, gzip, hashlib, os, sys, psycopg
url = os.environ.get("NEON_DATABASE_URL")
if not url:
    print("NEON_DATABASE_URL mangler"); sys.exit(0)
with psycopg.connect(url) as con:
    con.execute("create table if not exists site_files (name text primary key, body text not null, updated_at timestamptz not null default now())")
    con.execute("alter table site_files add column if not exists gz text")
    con.execute("alter table site_files add column if not exists md5 text")
    have = dict(con.execute("select name, md5 from site_files where gz is not null").fetchall())
    n = skip = 0; raw = packed = 0
    files = sys.argv[1:] or sorted(glob.glob("site/*.json"))  # valgfritt: bare navngitte filer
    skip_names = {x.strip() for x in os.environ.get("SKIP_FILES", "").split(",") if x.strip()}  # filer en annen jobb eier (unngår å overskrive nyere kopi)
    files = [f for f in files if os.path.basename(f) not in skip_names]
    for f in [f for f in files if not os.path.exists(f)]: print("Finnes ikke i denne kjøringen, hopper over:", f)
    files = [f for f in files if os.path.exists(f)]
    for p in files:
        name = os.path.basename(p)
        body = open(p, encoding="utf-8").read()
        h = hashlib.md5(body.encode()).hexdigest()
        if have.get(name) == h:
            skip += 1; continue
        gz = base64.b64encode(gzip.compress(body.encode(), 9, mtime=0)).decode()
        raw += len(body); packed += len(gz)
        con.execute("""insert into site_files (name, body, gz, md5, updated_at) values (%s,%s,%s,%s,now())
            on conflict (name) do update set body=excluded.body, gz=excluded.gz, md5=excluded.md5, updated_at=now()""", (name, body, gz, h))
        n += 1
print(f"Lastet opp {n} endrede filer ({raw//1024} kB, komprimert {packed//1024} kB), {skip} uendret")
