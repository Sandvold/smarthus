"""Effekttrinn-vakt for Arendal: pauser Zaptec-lading (506) hvis timesforbruket i Arendal
er på vei over månedens effekttrinn-grense, og gjenopptar lading (507) ved neste klokketime.
Kun for Arendal (Oslo har ikke Zaptec-lader). Innstillinger lagres i smarthus_cfg ('effektvakt').
Skriver site/effektvakt.json."""
import datetime as dt
import json
import os
import sys
from zoneinfo import ZoneInfo
import psycopg
import requests

TZ = ZoneInfo("Europe/Oslo")
SITE = "Arendal"
OWN_CHARGERS = {"8ee4fdf5-b4f3-4093-980c-09f964153f25"}  # nabos lader på kontoen skal aldri styres
DEFAULT_CFG = {
    "enabled": False,
    "site": SITE,
    "margin_kw": 0.4,
    "max_kw": None,
    "trinn": [2, 5, 10, 15, 20, 25],
}

URL = os.environ.get("NEON_DATABASE_URL")
Z_USER = os.environ.get("ZAPTEC_USERNAME")
Z_PASS = os.environ.get("ZAPTEC_PASSWORD")


def load_cfg(con):
    con.execute(
        "create table if not exists smarthus_cfg (key text primary key, value jsonb not null, updated_at timestamptz not null default now())"
    )
    row = con.execute("select value from smarthus_cfg where key = 'effektvakt'").fetchone()
    cfg = dict(DEFAULT_CFG)
    if row and isinstance(row[0], dict):
        cfg.update(row[0])
    st_row = con.execute("select value from smarthus_cfg where key = 'effektvakt_state'").fetchone()
    state = dict(st_row[0]) if st_row and isinstance(st_row[0], dict) else {}
    return cfg, state


def save_state(con, state):
    con.execute(
        """insert into smarthus_cfg (key, value, updated_at) values ('effektvakt_state', %s::jsonb, now())
           on conflict (key) do update set value = excluded.value, updated_at = now()""",
        (json.dumps(state),),
    )


def log_ctl(con, did, action, code, msg):
    con.execute(
        "create table if not exists ctl_log (ts timestamptz not null default now(), email text, did text, action text, code int, message text)"
    )
    con.execute(
        "insert into ctl_log (email, did, action, code, message) values ('effektvakt', %s, %s, %s, %s)",
        (did, action, code, str(msg)[:120] if msg is not None else None),
    )


def calc_limit(con, cfg, now_oslo):
    """Beregner maks kWh for inneværende time i Arendal for å bli på nåværende effekttrinn."""
    margin = float(cfg.get("margin_kw") if cfg.get("margin_kw") is not None else 0.4)
    manual = cfg.get("max_kw")
    if manual is not None:
        raw = float(manual)
        return max(1.0, raw - margin), {"mode": "manuell", "raw_kw": raw, "margin_kw": margin}

    month_start = now_oslo.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    rows = con.execute(
        "select ts_from, kwh from power_hourly where lower(site) like '%arendal%' and ts_from >= %s and kwh is not null",
        (month_start,),
    ).fetchall()
    by_day = {}
    for ts, kwh in rows:
        d = ts.astimezone(TZ).date().isoformat()
        v = float(kwh)
        if d not in by_day or v > by_day[d]:
            by_day[d] = v
    top = sorted(by_day.values(), reverse=True)[:3]
    trinn = cfg.get("trinn") or DEFAULT_CFG["trinn"]
    if not top:
        raw = float(trinn[1])  # standard 5 kW hvis ingen data i måneden ennå
        return max(1.0, raw - margin), {"mode": "auto", "raw_kw": raw, "margin_kw": margin, "top": []}

    avg = sum(top) / len(top)
    nxt = next((float(x) for x in trinn if avg < x), None)
    if nxt is None:
        return None, {"mode": "auto", "raw_kw": None, "margin_kw": margin, "top": [round(x, 2) for x in top], "avg": round(avg, 2)}
    if len(top) == 3:
        raw = max(top[2], 3.0 * nxt - top[0] - top[1])
    else:
        raw = nxt
    return max(1.0, raw - margin), {
        "mode": "auto",
        "raw_kw": round(raw, 2),
        "next_trinn": nxt,
        "margin_kw": margin,
        "avg": round(avg, 2),
        "top": [round(x, 2) for x in top],
    }


def estimate_hour(con, now_oslo):
    """Anslår totalt forbruk (kWh) for inneværende klokketime i Arendal fra Tibber Pulse."""
    hour_start = now_oslo.replace(minute=0, second=0, microsecond=0)
    day_start = now_oslo.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = con.execute(
        "select ts, w, acc_kwh from pulse_readings where lower(site) like '%arendal%' and ts >= %s order by ts",
        (hour_start - dt.timedelta(minutes=30),),
    ).fetchall()
    if not rows:
        return None
    latest_ts, latest_w, latest_acc = rows[-1]
    age_min = (dt.datetime.now(dt.timezone.utc) - latest_ts).total_seconds() / 60.0
    if age_min > 25 or latest_w is None:
        return None

    w_now = float(latest_w)
    elapsed_min = max(1.0, (now_oslo - hour_start).total_seconds() / 60.0)
    rem_min = max(0.0, 60.0 - elapsed_min)

    # Bruk acc_kwh hvis vi har en måling fra samme døgn rett før eller tidlig i timen
    base_acc = None
    for ts, _w, acc in rows:
        if acc is None:
            continue
        ts_oslo = ts.astimezone(TZ)
        if ts_oslo >= day_start and ts_oslo <= hour_start + dt.timedelta(minutes=5):
            base_acc = float(acc)
    if base_acc is not None and latest_acc is not None and float(latest_acc) >= base_acc:
        used_kwh = float(latest_acc) - base_acc
    else:
        # Integrer watt-målinger innenfor inneværende time
        in_hour = [(ts, float(w)) for ts, w, _ in rows if ts.astimezone(TZ) >= hour_start and w is not None]
        if len(in_hour) >= 2:
            avg_w = sum(w for _, w in in_hour) / len(in_hour)
        else:
            avg_w = w_now
        used_kwh = (avg_w / 1000.0) * (elapsed_min / 60.0)

    proj_kwh = used_kwh + (w_now / 1000.0) * (rem_min / 60.0)
    return {
        "w_now": round(w_now),
        "used_kwh": round(used_kwh, 2),
        "proj_kwh": round(proj_kwh, 2),
        "elapsed_min": round(elapsed_min),
        "pulse_age_min": round(age_min, 1),
    }


def zaptec_login():
    t = requests.post(
        "https://api.zaptec.com/oauth/token",
        data={"grant_type": "password", "username": Z_USER, "password": Z_PASS},
        timeout=20,
    )
    if t.status_code != 200:
        raise RuntimeError(f"Zaptec-innlogging feilet (HTTP {t.status_code})")
    return {"Authorization": "Bearer " + t.json()["access_token"]}


def zaptec_state(hdr, cid):
    st = requests.get(f"https://api.zaptec.com/api/chargers/{cid}/state", headers=hdr, timeout=20).json()
    m = {x["StateId"]: x.get("ValueAsString") for x in (st or [])}
    return {
        "mode": int(float(m[710])) if m.get(710) is not None else None,
        "final": str(m.get(718) or ""),
        "w": float(m[513]) if m.get(513) is not None else 0.0,
    }


def zaptec_cmd(hdr, cid, cmd_id):
    r = requests.post(
        f"https://api.zaptec.com/api/chargers/{cid}/sendCommand/{cmd_id}",
        headers={**hdr, "content-type": "application/json"},
        timeout=20,
    )
    return 200 <= r.status_code < 300, r.status_code


def main():
    if not URL:
        print("NEON_DATABASE_URL mangler, hopper over effektvakt")
        return
    now_oslo = dt.datetime.now(TZ)
    hour_key = now_oslo.strftime("%Y-%m-%dT%H")
    out = {
        "updated": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "site": SITE,
        "enabled": False,
        "action": "ingen",
        "error": None,
    }

    with psycopg.connect(URL) as con:
        cfg, state = load_cfg(con)
        out["enabled"] = bool(cfg.get("enabled", False))
        out["config"] = {
            "enabled": out["enabled"],
            "max_kw": cfg.get("max_kw"),
            "margin_kw": cfg.get("margin_kw", 0.4),
        }
        limit_kwh, lim_info = calc_limit(con, cfg, now_oslo)
        est = estimate_hour(con, now_oslo)
        out["limit_kwh"] = round(limit_kwh, 2) if limit_kwh is not None else None
        out["limit_info"] = lim_info
        out["estimate"] = est
        out["paused_by_guard"] = bool(state.get("paused_by_guard"))
        out["last_action"] = state.get("last_action")
        out["last_action_ts"] = state.get("last_action_ts")

        if not out["enabled"]:
            out["action"] = "avslått"
        elif not (Z_USER and Z_PASS):
            out["action"] = "mangler Zaptec-innlogging"
        elif limit_kwh is None or est is None:
            out["action"] = "venter på fersk Pulse/Tibber-måling"
        else:
            try:
                hdr = zaptec_login()
                chs = requests.get("https://api.zaptec.com/api/chargers", headers=hdr, timeout=20).json().get("Data") or []
                for ch in [c for c in chs if c["Id"] in OWN_CHARGERS]:
                    cid = ch["Id"]
                    cname = ch.get("Name") or ch.get("DeviceId") or cid
                    zs = zaptec_state(hdr, cid)
                    # 1) Pause hvis laderen lader og anslått timeforbruk passerer grensen
                    if zs["mode"] == 3 and est["proj_kwh"] >= limit_kwh:
                        ok, sc = zaptec_cmd(hdr, cid, 506)
                        msg = f"Pauset {cname}: anslag {est['proj_kwh']} kWh >= grense {round(limit_kwh, 2)} kWh ({est['w_now']} W nå)"
                        log_ctl(con, "zaptec:" + cid, "pause", 0 if ok else sc, msg)
                        if ok:
                            state.update(
                                paused_by_guard=True,
                                charger_id=cid,
                                charger_name=cname,
                                paused_hour=hour_key,
                                last_action=msg,
                                last_action_ts=out["updated"],
                            )
                            save_state(con, state)
                            out["paused_by_guard"] = True
                            out["action"] = msg
                            out["last_action"] = msg
                            out["last_action_ts"] = out["updated"]
                        else:
                            out["error"] = f"Pause feilet (HTTP {sc})"
                        break
                    # 2) Gjenoppta ved ny klokketime hvis vakten selv pauset laderen
                    if state.get("paused_by_guard") and state.get("charger_id") == cid:
                        if zs["mode"] != 5 or zs["final"] != "1":
                            state["paused_by_guard"] = False
                            save_state(con, state)
                            out["paused_by_guard"] = False
                        elif state.get("paused_hour") != hour_key and (est["w_now"] / 1000.0) < max(1.0, limit_kwh - 1.0):
                            ok, sc = zaptec_cmd(hdr, cid, 507)
                            msg = f"Gjenopptok {cname} i ny time ({est['w_now']} W nå, grense {round(limit_kwh, 2)} kWh)"
                            log_ctl(con, "zaptec:" + cid, "resume", 0 if ok else sc, msg)
                            if ok:
                                state.update(
                                    paused_by_guard=False,
                                    last_action=msg,
                                    last_action_ts=out["updated"],
                                )
                                save_state(con, state)
                                out["paused_by_guard"] = False
                                out["action"] = msg
                                out["last_action"] = msg
                                out["last_action_ts"] = out["updated"]
                            else:
                                out["error"] = f"Gjenopptakelse feilet (HTTP {sc})"
                            break
            except Exception as e:
                out["error"] = f"{type(e).__name__}: {str(e)[:120]}"

    os.makedirs("site", exist_ok=True)
    with open("site/effektvakt.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)
    print("Effektvakt Arendal:", out["action"], "| anslag:", (out.get("estimate") or {}).get("proj_kwh"), "| grense:", out.get("limit_kwh"), "| feil:", out.get("error"))


if __name__ == "__main__":
    main()
