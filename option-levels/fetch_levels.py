#!/usr/bin/env python3
"""
AMS Option Levels – holt Optionsketten (Yahoo Finance über yfinance) für NDX und SPX
und berechnet Call Wall, Put Wall, Gamma Flip (ca.) und die Top-Open-Interest-Strikes.
Fällt der Index aus, wird das ETF (QQQ bzw. SPY) genommen und auf Indexpunkte skaliert.

Ausgabe (im selben Ordner):
  levels.txt  – einfaches Format für den ATAS-Indikator
  levels.json – dasselbe für Menschen / Dashboard

Lokaler Test ohne Internet:  python fetch_levels.py --selftest
"""
import argparse
import json
import math
import os
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

# Future-Kürzel im Chart -> Index (Yahoo) + ETF-Ersatz
UNDERLYINGS = {
    "NQ": {"index": "^NDX", "etf": "QQQ"},
    "ES": {"index": "^SPX", "etf": "SPY"},
}

MAX_DTE = 45          # nur Verfälle in den nächsten 45 Tagen
RANGE_PCT = 0.06      # Levels nur innerhalb ±6 % um den Kurs
TOP_OI = 5            # Anzahl Top-OI-Strikes
RATE = 0.04           # Zins für Black-Scholes-Gamma


def last_close_utc(now_utc: datetime) -> datetime:
    """Letzter regulärer Index-Schluss (16:00 New York) vor 'now'. Feiertage ignoriert."""
    ny = now_utc.astimezone(NY)
    d = ny.date()
    if ny < datetime.combine(d, time(16, 0), NY) or d.weekday() >= 5:
        d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return datetime.combine(d, time(16, 0), NY).astimezone(timezone.utc)


def num(v) -> float:
    try:
        x = float(v)
        return x if math.isfinite(x) else 0.0
    except (TypeError, ValueError):
        return 0.0


def bs_gamma(spot: float, strike: float, iv: float, years: float) -> float:
    if spot <= 0 or strike <= 0 or iv <= 0 or years <= 0:
        return 0.0
    d1 = (math.log(spot / strike) + (RATE + 0.5 * iv * iv) * years) / (iv * math.sqrt(years))
    return math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi) / (spot * iv * math.sqrt(years))


# ---------------------------------------------------------------- Daten holen

def last_close(yf, symbol: str) -> float:
    hist = yf.Ticker(symbol).history(period="10d", interval="1d")
    closes = [num(c) for c in hist["Close"].tolist() if num(c) > 0]
    if not closes:
        raise ValueError(f"kein Kurs für {symbol}")
    return closes[-1]


def chain_rows(yf, symbol: str, today: date):
    """Liefert (expiry, 'C'/'P', strike, oi, iv) für Verfälle innerhalb MAX_DTE."""
    t = yf.Ticker(symbol)
    rows = []
    for exp_s in t.options or ():
        exp = datetime.strptime(exp_s, "%Y-%m-%d").date()
        dte = (exp - today).days
        if dte < 0:
            continue
        if dte > MAX_DTE:
            break
        ch = t.option_chain(exp_s)
        for cp, df in (("C", ch.calls), ("P", ch.puts)):
            for s, oi, iv in zip(df["strike"], df["openInterest"], df["impliedVolatility"]):
                rows.append((exp, cp, num(s), num(oi), num(iv)))
    return rows


def fetch_market(cfg: dict, today: date):
    import yfinance as yf

    index_spot = last_close(yf, cfg["index"])
    errors = []
    for sym, is_etf in ((cfg["index"], False), (cfg["etf"], True)):
        try:
            rows = chain_rows(yf, sym, today)
            if not any(r[3] > 0 for r in rows):
                raise ValueError("keine Kontrakte mit Open Interest")
            scale = 1.0
            if is_etf:
                scale = index_spot / last_close(yf, sym)
                rows = [(e, cp, s * scale, oi, iv) for e, cp, s, oi, iv in rows]
            return index_spot, rows, sym, scale
        except Exception as e:  # nächste Quelle versuchen
            errors.append(f"{sym}: {e}")
    raise RuntimeError(" | ".join(errors))


# ---------------------------------------------------------------- Rechnen

def max_pain(rows, today: date, min_dte: int = 0):
    """Max Pain des nächsten Verfalls: der Strike, an dem die Optionskäufer am wenigsten auszahlen."""
    exps = sorted({e for e, cp, s, oi, iv in rows if (e - today).days >= min_dte and oi > 0})
    if not exps:
        return None, None
    exp = exps[0]
    calls, puts = defaultdict(float), defaultdict(float)
    for e, cp, strike, oi, iv in rows:
        if e != exp or oi <= 0:
            continue
        (calls if cp == "C" else puts)[round(strike, 2)] += oi
    strikes = sorted(set(calls) | set(puts))
    if len(strikes) < 3:
        return None, None

    def payout(k):
        return (sum(oi * (k - s) for s, oi in calls.items() if s < k)
                + sum(oi * (s - k) for s, oi in puts.items() if s > k))

    return min(strikes, key=payout), exp


def compute(spot: float, rows, today: date, min_dte: int = 0) -> dict:
    call_oi, put_oi, gex = defaultdict(float), defaultdict(float), defaultdict(float)
    used = 0
    for exp, cp, strike, oi, iv in rows:
        dte = (exp - today).days
        if dte < 0 or dte > MAX_DTE or oi <= 0:
            continue
        if abs(strike - spot) / spot > RANGE_PCT:
            continue
        strike = round(strike, 2)
        g = bs_gamma(spot, strike, iv, max(dte, 0.5) / 365.0)
        g_exp = g * oi * 100 * spot * spot * 0.01   # Händler long Calls, short Puts
        if cp == "C":
            call_oi[strike] += oi
            gex[strike] += g_exp
        else:
            put_oi[strike] += oi
            gex[strike] -= g_exp
        used += 1

    if not used:
        raise ValueError("keine verwertbaren Optionen im Bereich")

    strikes = sorted(set(call_oi) | set(put_oi))
    above = [s for s in strikes if s >= spot]
    below = [s for s in strikes if s <= spot]
    call_wall = max(above, key=lambda s: call_oi[s]) if above else None
    put_wall = max(below, key=lambda s: put_oi[s]) if below else None

    flip = None
    cum, prev_s, prev_c, cands = 0.0, None, None, []
    for s in strikes:
        cum += gex[s]
        if prev_c is not None and (prev_c < 0 <= cum or prev_c > 0 >= cum):
            frac = abs(prev_c) / (abs(prev_c) + abs(cum)) if (prev_c - cum) else 0.5
            cands.append(prev_s + (s - prev_s) * frac)
        prev_s, prev_c = s, cum
    if cands:
        flip = min(cands, key=lambda x: abs(x - spot))

    total = {s: call_oi[s] + put_oi[s] for s in strikes}
    skip = {call_wall, put_wall}
    top = [s for s in sorted(total, key=total.get, reverse=True) if s not in skip][:TOP_OI]

    levels = []
    if call_wall is not None:
        levels.append(("CW", "Call Wall", call_wall, call_oi[call_wall]))
    if put_wall is not None:
        levels.append(("PW", "Put Wall", put_wall, put_oi[put_wall]))
    if flip is not None:
        levels.append(("GF", "Gamma Flip ca.", round(flip, 2), 0))
    for i, s in enumerate(top, 1):
        levels.append(("OI", f"OI #{i}", s, total[s]))

    mp, mp_exp = max_pain(rows, today, min_dte)
    if mp is not None:
        levels.append(("MP", f"Max Pain {mp_exp:%d.%m.}", mp, 0))
    return {"spot": round(spot, 2), "options_used": used, "levels": levels}


def selftest_rows(spot: float, step: int, today: date):
    rows = []
    for dte in (0, 3, 10, 20, 40, 80):
        exp = today + timedelta(days=dte)
        k = int(spot * 0.9) // step * step
        while k < spot * 1.1:
            for cp in "CP":
                oi = (500 if k % (step * 5) == 0 else 100) + (k % 7) * 10
                if cp == "C" and k == int(spot * 1.03) // step * step:
                    oi *= 8
                if cp == "P" and k == int(spot * 0.98) // step * step:
                    oi *= 8
                rows.append((exp, cp, float(k), float(oi), 0.18))
            k += step
    return rows


# ---------------------------------------------------------------- Ausgabe

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--selftest", action="store_true", help="Testdaten statt Download")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    ref = last_close_utc(now)
    today = now.astimezone(NY).date()
    # Nach Kassa-Schluss (16:00 NY) ist der heutige Verfall abgelaufen -> Max Pain vom nächsten Verfall
    mp_min_dte = 1 if now.astimezone(NY).time() >= time(16, 0) else 0

    out = {"generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "ref_close_utc": ref.strftime("%Y-%m-%dT%H:%M:%SZ"),
           "source": "Yahoo Finance (yfinance), Index-Optionen, ETF als Ersatz",
           "markets": {}}
    lines = [
        "# AMS Option Levels – erzeugt " + out["generated_utc"],
        "# Format: REF;Future;RefZeitUTC;IndexKurs  |  LVL;Future;Typ;Name;IndexStrike;OI",
    ]
    errors = 0
    for fut, cfg in UNDERLYINGS.items():
        try:
            if args.selftest:
                spot = 26850.0 if fut == "NQ" else 7320.0
                rows, src, scale = selftest_rows(spot, 100 if fut == "NQ" else 25, today), "selftest", 1.0
            else:
                spot, rows, src, scale = fetch_market(cfg, today)
            res = compute(spot, rows, today, mp_min_dte)
        except Exception as e:  # ein Markt darf ausfallen, der andere bleibt
            print(f"[{fut}] FEHLER: {e}", file=sys.stderr)
            errors += 1
            continue
        lines.append(f"REF;{fut};{out['ref_close_utc']};{res['spot']}")
        for typ, name, strike, oi in res["levels"]:
            lines.append(f"LVL;{fut};{typ};{name};{strike:g};{int(oi)}")
        out["markets"][fut] = {
            "index": cfg["index"], "options_from": src, "scale": round(scale, 4),
            "index_spot": res["spot"], "options_used": res["options_used"],
            "levels": [{"type": t, "name": n, "index_strike": s, "oi": int(o)}
                       for t, n, s, o in res["levels"]],
        }
        print(f"[{fut}] Quelle {src} | Index {res['spot']} | {len(res['levels'])} Levels | "
              f"{res['options_used']} Kontrakte")
        for typ, name, strike, oi in res["levels"]:
            print(f"      {name:<15} {strike:>10g}  OI {int(oi):,}")

    if errors == len(UNDERLYINGS):
        print("Alle Märkte fehlgeschlagen – alte Dateien bleiben stehen.", file=sys.stderr)
        return 1

    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "levels.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    with open(os.path.join(args.out_dir, "levels.json"), "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
