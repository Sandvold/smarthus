#!/usr/bin/env python3
"""Tradingbot natt-/helgejobb: henter daglige kurser og volum for hele børsen (alle tickere i px_daily).

Per ticker: 1 måned tilbake hvis siste lagrede dag er mer enn 4 dager gammel (3 måneder hvis mer enn 25 dager),
ellers 5 dager. Minst 3,2 s mellom Yahoo-kall, ingen retry-løkker (feilede tickere tas igjen neste kjøring).
Lagrer i batcher på minst 1 500 rader (korte skrivinger; ingen åpen forbindelse mens vi venter) og skriver en
rad i runs (kind='collect').

Env: NEON_URL (hemmelighet). DRY_RUN=1: ikke skriv. MAX_TICKERS=N: bare de N første (test).
"""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tb_common import OSL, Fetcher, SQL_PX, SQL_RUN, jarr, log, read, write

BATCH = 1500


def yh(sign):
    return sign.replace(" ", "-") + ".OL"


def main():
    dry = os.environ.get("DRY_RUN") == "1"
    today = dt.datetime.now(OSL).date()
    R = read({"mx": ("select sign, max(day)::text as d from px_daily group by sign order by sign", [])})["mx"]
    signs = [(r["sign"], r["d"]) for r in R]
    if os.environ.get("MAX_TICKERS"):
        signs = signs[:int(os.environ["MAX_TICKERS"])]
    F = Fetcher(deadline_s=40 * 60)
    buf, saved, ok, none = [], 0, 0, 0
    newest = ""

    def flush():
        nonlocal buf, saved
        if buf and not dry:
            write([(SQL_PX, [jarr(buf)])])
        saved += len(buf)
        buf = []

    for n, (s, last) in enumerate(signs, 1):
        gap = (today - dt.date.fromisoformat(last)).days if last else 99
        rng = "3mo" if gap > 25 else "1mo" if gap > 4 else "5d"
        c = F.get(yh(s), rng)
        if c is None:
            if F.blocked:
                break
            continue
        if c.status == "ok":
            ok += 1
            buf += [dict(sign=s, **r) for r in c.rows]
            if c.rows:
                newest = max(newest, c.rows[-1]["day"])
        else:
            none += 1
        if len(buf) >= BATCH:
            flush()
        if n % 25 == 0:
            log(f"{n}/{len(signs)} tickere, {saved + len(buf)} rader, feil {len(F.errors)}")
    flush()
    left = len(signs) - ok - none - len(F.errors)
    summary = (f"natt (Actions): {ok} av {len(signs)} tickere hentet, {saved} rader, nyeste dag {newest or '-'}, "
               f"uten data {none}, Yahoo-feil {len(F.errors)}{' BLOKKERT' if F.blocked else ''}, "
               f"ikke forsøkt {max(left, 0)} (tas neste kjøring)")
    if F.errors:
        summary += " | feil: " + ", ".join(F.errors[:8])
    summary = summary[:1000]
    print(summary)
    if not dry:
        write([(SQL_RUN, ["collect", summary])])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        msg = f"natt (Actions) FEILET: {type(e).__name__}: {e}"[:500]
        print(msg, file=sys.stderr)
        if os.environ.get("DRY_RUN") != "1":
            try:
                write([(SQL_RUN, ["collect", msg])])
            except Exception:
                pass
        sys.exit(1)
