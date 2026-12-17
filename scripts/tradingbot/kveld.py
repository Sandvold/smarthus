#!/usr/bin/env python3
"""Tradingbot kveldsjobb (papirhandel, ingen ekte penger). Kjøres hver børsdag om kvelden i GitHub Actions.

Gjør det Claude-oppgaven «papirhandel + datainnsamling» gjorde:
  1. Les alt som trengs fra Neon (én forespørsel), lukk forbindelsen.
  2. Hent meldinger (Newsweb) og laksepris (SSB).
  3. Hent kurser fra Yahoo (minst 3,2 s mellom kall, ingen retry-løkker): OSEBX, tickere med pending/open
     signaler, bokens 9 aksjer (med utbytte) og de 9 råvarene/valutaene.
  4. Åpne pending-signaler til dagens åpningskurs, lukk posisjoner etter hold_days, «hva hvis 30 dager» for
     lead20, last_price, equity for main/lead20/combo og boken.
  5. Skriv alt i ÉN transaksjon (én setning per tabell) og en kort rad i runs.

Env: NEON_URL (hemmelighet, skrives aldri ut). DRY_RUN=1: regn og skriv ut, men ikke skriv til Neon.
VERIFY=1: sjekk i tillegg nylig lukkede rader mot Yahoo-kursene (kun lesing).
"""
import datetime as dt
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tb_common import (OSL, Fetcher, SQL_CMD, SQL_MSGS, SQL_PX, SQL_RUN, SQL_SALMON, jarr, log,
                       newsweb_messages, read, salmon_weeks, write)

ACC = {"main": "main", "lead20": "lead20", "combo_lead": "combo", "combo_other": "combo", "konto_bb": "bb"}
COMBO_F = {"combo_lead": 0.33, "combo_other": 0.15}
CMD = ["BZ=F", "CL=F", "NG=F", "TTF=F", "GC=F", "HG=F", "ALI=F", "USDNOK=X", "EURNOK=X"]
BOOK_CAP = 100000.0
BOOK_START = "2026-12-02"
ACCOUNTS = ("main", "lead20", "combo", "bb")

SIG_COLS = ("id,msg_id,sign,track,status,entry_date::text as entry_date,entry_price::float as entry_price,"
            "shares::float as shares,cost_basis_nok::float as cost_basis_nok,exit_date::text as exit_date,"
            "exit_price::float as exit_price,net_return::float as net_return,pnl_nok::float as pnl_nok,hold_days,"
            "last_price::float as last_price,last_price_date::text as last_price_date,alt_exit_date::text as alt_exit_date,"
            "alt_exit_price::float as alt_exit_price,alt_return::float as alt_return,note,published_at::text as published_at")

SQL_BBNEW = ("insert into signals (msg_id,sign,issuer,published_at,title,detail,role,value_nok,track,hold_days,status,"
             "entry_date) select msg_id,sign,issuer,published_at,title,detail,role,value_nok,'konto_bb',20,'pending',"
             "coalesce(entry_date,(published_at at time zone 'Europe/Oslo')::date) from signals "
             "where track='shadow_bb' and status in ('pending','open','closed') on conflict (msg_id,track) do nothing")

UPD_SIGNALS = (
    "update signals s set track=x.track, status=x.status, entry_date=x.entry_date, entry_price=x.entry_price, shares=x.shares, "
    "cost_basis_nok=x.cost_basis_nok, exit_date=x.exit_date, exit_price=x.exit_price, net_return=x.net_return, "
    "pnl_nok=x.pnl_nok, last_price=x.last_price, last_price_date=x.last_price_date, alt_exit_date=x.alt_exit_date, "
    "alt_exit_price=x.alt_exit_price, alt_return=x.alt_return, note=x.note "
    "from json_to_recordset($1::json) as x(id int, track text, status text, entry_date date, entry_price numeric, shares numeric, "
    "cost_basis_nok numeric, exit_date date, exit_price numeric, net_return numeric, pnl_nok numeric, "
    "last_price numeric, last_price_date date, alt_exit_date date, alt_exit_price numeric, alt_return numeric, "
    "note text) where s.id=x.id")
SQL_IDX = ("insert into idx(day,open,close) select day,open,close from json_to_recordset($1::json) as x"
           "(day date, open numeric, close numeric) on conflict (day) do update set open=excluded.open, close=excluded.close")
SQL_IDX_RET = ("update signals s set idx_return = (select x.close from idx x where x.day=s.exit_date)/"
               "(select e.open from idx e where e.day=s.entry_date)-1 where s.status='closed' and s.idx_return is null "
               "and exists (select 1 from idx where day=s.exit_date) and exists (select 1 from idx where day=s.entry_date)")
SQL_EQ = ("insert into equity(day,account,equity_nok,cash_nok,open_positions) select day,account,equity_nok,cash_nok,"
          "open_positions from json_to_recordset($1::json) as x(day date, account text, equity_nok numeric, "
          "cash_nok numeric, open_positions int) on conflict (day,account) do update set "
          "equity_nok=excluded.equity_nok, cash_nok=excluded.cash_nok, open_positions=excluded.open_positions")
SQL_BDIV = ("insert into book_div(sign,ex_date,per_share,shares,total_nok) select sign,ex_date,per_share,shares,total_nok "
            "from json_to_recordset($1::json) as x(sign text, ex_date date, per_share numeric, shares int, total_nok numeric) "
            "on conflict do nothing")


def yh(sign):
    return sign.replace(" ", "-") + ".OL"


def idx_of(rows, day):
    for i, r in enumerate(rows):
        if r["day"] == day:
            return i
    return None


def first_trading_idx(rows, entry_date, today):
    for i, r in enumerate(rows):
        if entry_date <= r["day"] <= today:
            return i
    return None


def main():
    dry = os.environ.get("DRY_RUN") == "1"
    verify = os.environ.get("VERIFY") == "1"
    today = dt.datetime.now(OSL).date().isoformat()
    notes, report = [], {}

    # ---- 1. les ----
    q = {
        "state": ("select key,value from state where key in ('start_capital','alloc_fraction','courtage_min',"
                  "'courtage_pct','bench_notional')", []),
        "sigs": (f"select {SIG_COLS} from signals where status in ('pending','open') or "
                 "(track in ('shadow_mom','shadow_nores') and status='skipped_filter') or "
                 "(track='lead20' and status='closed' and alt_return is null) order by id", []),
        "base": ("select track, coalesce(sum(pnl_nok),0)::float as p from signals where status='closed' and "
                 "not (track='lead20' and alt_return is null) group by track", []),
        "bpos": ("select sign,shares,entry_date::text as entry_date,entry_price::float as entry_price,cost_nok::float as cost_nok "
                 "from book_pos order by sign", []),
        "bdiv": ("select sign,ex_date::text as ex_date,total_nok::float as total_nok from book_div", []),
        "bpx": ("select distinct on (sign) sign,day::text as day,close::float as close from px_daily "
                "where sign in (select sign from book_pos) order by sign,day desc", []),
        "cmdmax": ("select sym,max(day)::text as d from cmd_daily group by sym", []),
    }
    if verify:
        q["recent"] = (f"select {SIG_COLS} from signals where status='closed' and entry_date >= current_date-60 "
                       "order by id", [])
    R = read(q)
    # konto D (tilbakekjøp): hver shadow_bb-rad får en søsterrad konto_bb som handles med 20 % av kontoen
    if not dry:
        write([(SQL_BBNEW, [])])
        R["sigs"] = read({"sigs": q["sigs"]})["sigs"]
    st = {r["key"]: float(r["value"]) for r in R["state"]}
    start_cap, alloc = st["start_capital"], st["alloc_fraction"]
    cmin, cpct, bench = st["courtage_min"], st["courtage_pct"], st["bench_notional"]

    def fee(a):
        return max(cmin, cpct * a)

    sigs = R["sigs"]
    orig = {s["id"]: dict(s) for s in sigs}
    base = {a: 0.0 for a in ACCOUNTS}
    for r in R["base"]:
        if r["track"] in ACC:
            base[ACC[r["track"]]] += r["p"]

    # ---- 2. meldinger og laks (ikke Yahoo) ----
    msgs, mfail = newsweb_messages(3)
    salmon = salmon_weeks()
    if mfail:
        notes.append(f"newsweb feilet {mfail}")
    if salmon is None:
        notes.append("laks (SSB) feilet")
    log(f"meldinger {len(msgs)}, laks {None if salmon is None else len(salmon)}")

    # ---- 3. Yahoo ----
    F = Fetcher(deadline_s=25 * 60)
    bookpos = R["bpos"]
    book_signs = [p["sign"] for p in bookpos]
    sig_signs = sorted({s["sign"] for s in sigs})
    PX = {}       # sign -> rader (2 mnd)
    BOOKCH = {}   # sign -> Chart (med utbytte)
    px_rows = []  # til px_daily
    osebx = F.get("OSEBX.OL", "2mo")
    for s in sorted(set(sig_signs) | set(book_signs)):
        c = F.get(yh(s), "2mo", div=(s in book_signs))
        if c is None:
            continue
        if c.status == "ok" and c.rows:
            PX[s] = c.rows
            px_rows += [dict(sign=s, **r) for r in c.rows]
            if s in book_signs:
                BOOKCH[s] = c
        elif c.status == "none":
            notes.append(f"ingen data {s}")
    cmdmax = {r["sym"]: r["d"] for r in R["cmdmax"]}
    cm_rows = []
    for sym in CMD:
        gap_days = 99
        if sym in cmdmax:
            gap_days = (dt.date.fromisoformat(today) - dt.date.fromisoformat(cmdmax[sym])).days
        c = F.get(sym, "1mo" if gap_days > 4 else "5d")
        if c and c.rows:
            cm_rows += [dict(sym=sym, **r) for r in c.rows]
    log(f"Yahoo ferdig: px {len(px_rows)}, cmd {len(cm_rows)}, feil {len(F.errors)}, hoppet over {len(F.skipped)}")

    # ---- 4a. kontoverdier før handel ----
    cash = {a: start_cap + base[a] for a in ACCOUNTS}
    openc = {a: 0.0 for a in ACCOUNTS}
    for s in sigs:
        a = ACC.get(s["track"])
        if not a:
            continue
        if s["status"] == "open":
            cash[a] -= s["cost_basis_nok"]
            openc[a] += s["cost_basis_nok"]
        elif s["status"] == "closed":
            cash[a] += s["pnl_nok"] or 0.0
    eqsize = {a: cash[a] + openc[a] for a in ACCOUNTS}

    # ---- 4b. utelatte signaler simuleres også (sporet byttes til utelatt_*), så filtrene kan vurderes ----
    for s in sigs:
        if s["status"] == "skipped_filter" and s["track"] in ("shadow_mom", "shadow_nores"):
            s["track"] = "utelatt_" + s["track"].split("_")[1]
            s["status"] = "pending"
    # ---- 5. åpne pending ----
    opened, skipped = [], []
    pend = sorted((s for s in sigs if s["status"] == "pending"),
                  key=lambda s: (s["track"] == "combo_other", s["published_at"]))
    for s in pend:
        rows = PX.get(s["sign"])
        if not rows:
            continue
        i = first_trading_idx(rows, s["entry_date"], today)
        if i is None:
            continue
        op = rows[i]["open"]
        if op is None or op <= 0:
            notes.append(f"{s['sign']} mangler åpningskurs")
            continue
        tr = s["track"]
        if tr == "shadow_mom":
            if i < 21:
                notes.append(f"{s['sign']} shadow_mom: for lite historikk")
                continue
            if rows[i - 1]["close"] / rows[i - 21]["close"] - 1 < 0:
                s["track"] = tr = "utelatt_mom"  # filtrert bort, men simuleres videre som benchmark
                notes.append(f"{s['sign']} utelatt av momentumfilter (simuleres)")
        acc = ACC.get(tr)
        if tr in ("main", "lead20", "konto_bb"):
            amount = min(cash[acc], alloc * eqsize[acc])
        elif tr in COMBO_F:
            if any(o["sign"] == s["sign"] and o["status"] == "open" and ACC.get(o["track"]) == "combo" for o in sigs):
                s["status"] = "skipped_cooldown"
                skipped.append(f"{tr}:{s['sign']}:cooldown")
                continue
            amount = min(cash["combo"], COMBO_F[tr] * eqsize["combo"])
        else:
            amount = bench
        if acc and amount < 300:
            s["status"] = "skipped_cash"
            skipped.append(f"{tr}:{s['sign']}:cash")
            continue
        s.update(entry_date=rows[i]["day"], entry_price=op, shares=(amount - fee(amount)) / op,
                 cost_basis_nok=amount, status="open")
        if acc:
            cash[acc] -= amount
        opened.append(f"{tr}:{s['sign']}@{op:g}")

    # ---- 6. lukk ----
    closed = []
    for s in sigs:
        if s["status"] != "open":
            continue
        rows = PX.get(s["sign"])
        if not rows:
            continue
        i = idx_of(rows, s["entry_date"])
        if i is None:
            continue
        j = i + (s["hold_days"] or 10)
        if j < len(rows) and rows[j]["day"] <= today:
            ep = rows[j]["close"]
            gross = s["shares"] * ep
            proceeds = gross - fee(gross)
            s.update(exit_date=rows[j]["day"], exit_price=ep, pnl_nok=proceeds - s["cost_basis_nok"],
                     net_return=proceeds / s["cost_basis_nok"] - 1, status="closed")
            acc = ACC.get(s["track"])
            if acc:
                cash[acc] += proceeds
            closed.append((s["track"], s["sign"], s["net_return"], s["pnl_nok"]))
    # 6b. «hva hvis 30 dager» for lead20
    for s in sigs:
        if s["track"] == "lead20" and s["status"] == "closed" and s["alt_return"] is None:
            rows = PX.get(s["sign"])
            if not rows:
                continue
            i = idx_of(rows, s["entry_date"])
            if i is not None and i + 30 < len(rows) and rows[i + 30]["day"] <= today:
                ap = rows[i + 30]["close"]
                gross = s["shares"] * ap
                s.update(alt_exit_date=rows[i + 30]["day"], alt_exit_price=ap,
                         alt_return=(gross - fee(gross)) / s["cost_basis_nok"] - 1)

    # ---- 7. last_price og equity ----
    for s in sigs:
        if s["status"] == "open" and s["sign"] in PX:
            s["last_price"], s["last_price_date"] = PX[s["sign"]][-1]["close"], PX[s["sign"]][-1]["day"]
    eq_rows = []
    for a in ACCOUNTS:
        mine = [s for s in sigs if ACC.get(s["track"]) == a and s["status"] == "open"]
        val = sum(s["shares"] * (s["last_price"] or s["entry_price"]) for s in mine)
        eq_rows.append(dict(day=today, account=a, equity_nok=round(cash[a] + val, 2),
                            cash_nok=round(cash[a], 2), open_positions=len(mine)))
    report["konto"] = {r["account"]: r["equity_nok"] for r in eq_rows}

    # ---- boken ----
    have = {(d["sign"], d["ex_date"]) for d in R["bdiv"]}
    divs_total = sum(d["total_nok"] for d in R["bdiv"])
    new_divs, bval, bdays = [], 0.0, []
    dbpx = {r["sign"]: r for r in R["bpx"]}
    nopx = []
    for p in bookpos:
        c = BOOKCH.get(p["sign"])
        if c:
            for d, a in c.divs.items():
                if d > p["entry_date"] and (p["sign"], d) not in have:
                    tot = round(a * p["shares"], 2)
                    new_divs.append(dict(sign=p["sign"], ex_date=d, per_share=a, shares=p["shares"], total_nok=tot))
                    divs_total += tot
        last = None
        if p["sign"] in PX and PX[p["sign"]][-1]["day"] >= p["entry_date"]:
            last = (PX[p["sign"]][-1]["day"], PX[p["sign"]][-1]["close"])
        elif p["sign"] in dbpx and dbpx[p["sign"]]["day"] >= p["entry_date"]:
            last = (dbpx[p["sign"]]["day"], dbpx[p["sign"]]["close"])
        if last:
            bval += p["shares"] * last[1]
            bdays.append(last[0])
        else:
            bval += p["shares"] * p["entry_price"]
            nopx.append(p["sign"])
    bcash = BOOK_CAP - sum(p["cost_nok"] for p in bookpos)
    bday = max(bdays) if bdays else max(today, BOOK_START)
    beq = bval + bcash + divs_total
    eq_rows.append(dict(day=bday, account="book", equity_nok=round(beq, 2), cash_nok=round(bcash + divs_total, 2),
                        open_positions=len(bookpos)))
    report["bok"] = dict(dag=bday, verdi=round(beq), avk_pct=round((beq / BOOK_CAP - 1) * 100, 2),
                         utbytte=round(divs_total), nye_utbytter=len(new_divs), uten_kurs=nopx)

    # ---- endringer ----
    changed = []
    for s in sigs:
        if {k: s[k] for k in s} != orig[s["id"]]:
            changed.append({k: s[k] for k in ("id", "track", "status", "entry_date", "entry_price", "shares", "cost_basis_nok",
                                              "exit_date", "exit_price", "net_return", "pnl_nok", "last_price",
                                              "last_price_date", "alt_exit_date", "alt_exit_price", "alt_return",
                                              "note")})
    idx_rows = [dict(day=r["day"], open=r["open"], close=r["close"]) for r in (osebx.rows if osebx else [])
                if r["open"] is not None]
    if osebx is None:
        notes.append("OSEBX mangler")

    summary = (f"kveld {today} (Actions): åpnet {len(opened)} {opened[:6]}, lukket {len(closed)}, "
               f"hoppet over {len(skipped)}; kontoer {report['konto']}; bok {report['bok']['verdi']} kr "
               f"({report['bok']['avk_pct']} %, utbytte {report['bok']['utbytte']}); px {len(px_rows)}, "
               f"råvarer {len(cm_rows)}, meldinger {len(msgs)}, laks {0 if salmon is None else len(salmon)}; "
               f"Yahoo-feil {len(F.errors)}{' BLOKKERT' if F.blocked else ''}, hoppet over {len(F.skipped)}"
               f"{'; ' + '; '.join(notes) if notes else ''}")[:900]
    if F.errors:
        summary += " | feil: " + ", ".join(F.errors[:6])
        summary = summary[:1200]
    print(summary)

    if verify:
        verify_closed(R["recent"], PX, fee, today)
    if dry:
        print(json.dumps(dict(endringer=changed, equity=eq_rows, nye_utbytter=new_divs, opened=opened,
                              closed=closed, skipped=skipped, idx_rader=len(idx_rows)), ensure_ascii=False, indent=1))
        return

    # ---- 8. skriv: én transaksjon, én setning per tabell ----
    stm = []
    if px_rows:
        stm.append((SQL_PX, [jarr(px_rows)]))
    if cm_rows:
        stm.append((SQL_CMD, [jarr(cm_rows)]))
    if idx_rows:
        stm += [(SQL_IDX, [jarr(idx_rows)]), (SQL_IDX_RET, [])]
    if msgs:
        stm.append((SQL_MSGS, [jarr(msgs)]))
    if salmon:
        stm.append((SQL_SALMON, [jarr(salmon)]))
    if changed:
        stm.append((UPD_SIGNALS, [jarr(changed)]))
    stm.append((SQL_EQ, [jarr(eq_rows)]))
    if new_divs:
        stm.append((SQL_BDIV, [jarr(new_divs)]))
    stm.append((SQL_RUN, ["evening", summary]))
    write(stm)
    log("skrevet til Neon")


def verify_closed(recent, PX, fee, today):
    """Sjekk at logikken gir samme tall som allerede lagrede, lukkede rader (kun lesing)."""
    ok = bad = 0
    for s in recent:
        rows = PX.get(s["sign"])
        if not rows:
            continue
        i = idx_of(rows, s["entry_date"])
        if i is None or not s["exit_date"]:
            continue
        j = idx_of(rows, s["exit_date"])
        exp_exit = i + (s["hold_days"] or 10)
        probs = []
        if j != exp_exit:
            probs.append(f"exit-dag {s['exit_date']} != børsdag {exp_exit - i} fra entry")
        if abs(rows[i]["open"] - s["entry_price"]) > 0.011:
            probs.append(f"entry {s['entry_price']} != open {rows[i]['open']}")
        if j is not None and abs(rows[j]["close"] - s["exit_price"]) > 0.011:
            probs.append(f"exit {s['exit_price']} != close {rows[j]['close']}")
        if j is not None and s["shares"]:
            g = s["shares"] * rows[j]["close"]
            pn = g - fee(g) - s["cost_basis_nok"]
            if abs(pn - s["pnl_nok"]) > 1.0:
                probs.append(f"pnl {s['pnl_nok']:.1f} != {pn:.1f}")
        if probs:
            bad += 1
            print("VERIFY avvik", s["id"], s["track"], s["sign"], probs)
        else:
            ok += 1
    print(f"VERIFY: {ok} rader stemmer, {bad} avvik")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # logg feilen i runs (best effort) og la jobben feile synlig
        msg = f"kveld (Actions) FEILET: {type(e).__name__}: {e}"[:500]
        print(msg, file=sys.stderr)
        if os.environ.get("DRY_RUN") != "1":
            try:
                write([(SQL_RUN, ["evening", msg])])
            except Exception:
                pass
        sys.exit(1)
