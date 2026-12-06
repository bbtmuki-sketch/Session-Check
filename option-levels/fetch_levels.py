#!/usr/bin/env python3
"""
AMS Option Levels – holt CBOE Delayed Options (NDX, SPX) und berechnet
Call Wall, Put Wall, Gamma Flip (ca.) und die Top-Open-Interest-Strikes.

Ausgabe (im selben Ordner):
  levels.txt  – einfaches Format für den ATAS-Indikator
  levels.json – dasselbe für Menschen / Dashboard

Nur Standardbibliothek, läuft in GitHub Actions ohne pip install.
Lokaler Test:  python fetch_levels.py --input-dir testdata
"""
import argparse
import json
import math
import os
import re
import sys
import urllib.request
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

# Index-Symbol bei CBOE  ->  Future-Kürzel im Chart
UNDERLYINGS = {
    "NQ": {"cboe": "_NDX", "strike_step": 100},
    "ES": {"cboe": "_SPX", "strike_step": 25},
}

MAX_DTE = 45          # nur Verfälle in den nächsten 45 Tagen
RANGE_PCT = 0.06      # Levels nur innerhalb ±6 % um den Kurs
TOP_OI = 5            # Anzahl Top-OI-Strikes

SYM_RE = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")


def fetch_json(symbol: str, input_dir: str | None) -> dict:
    if input_dir:
        with open(os.path.join(input_dir, f"{symbol}.json"), encoding="utf-8") as f:
            return json.load(f)
    url = f"https://cdn.cboe.com/api/global/delayed_quotes/options/{symbol}.json"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (AMS-Option-Levels; GitHub Actions)",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def last_close_utc(now_utc: datetime) -> datetime:
    """Letzter regulärer Index-Schluss (16:00 New York) vor 'now'. Feiertage ignoriert."""
    ny = now_utc.astimezone(NY)
    d = ny.date()
    close_today = datetime.combine(d, time(16, 0), NY)
    if ny < close_today or d.weekday() >= 5:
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


def compute(raw: dict, today: date) -> dict:
    data = raw.get("data", raw)
    spot = num(data.get("current_price") or data.get("close") or data.get("prev_day_close"))
    if spot <= 0:
        raise ValueError("Kein Kurs (current_price) in den CBOE-Daten")

    call_oi = defaultdict(float)
    put_oi = defaultdict(float)
    gex = defaultdict(float)
    used = 0

    for o in data.get("options", []):
        m = SYM_RE.match(str(o.get("option", "")))
        if not m:
            continue
        _, ymd, cp, strike_raw = m.groups()
        exp = datetime.strptime(ymd, "%y%m%d").date()
        dte = (exp - today).days
        if dte < 0 or dte > MAX_DTE:
            continue
        strike = int(strike_raw) / 1000.0
        if abs(strike - spot) / spot > RANGE_PCT:
            continue
        oi = num(o.get("open_interest"))
        if oi <= 0:
            continue
        g = num(o.get("gamma"))
        # GEX-Konvention: Händler long Calls, short Puts
        g_exp = g * oi * 100 * spot * spot * 0.01
        if cp == "C":
            call_oi[strike] += oi
            gex[strike] += g_exp
        else:
            put_oi[strike] += oi
            gex[strike] -= g_exp
        used += 1

    if not used:
        raise ValueError("Keine verwertbaren Optionen gefunden")

    strikes = sorted(set(call_oi) | set(put_oi))
    above = [s for s in strikes if s >= spot]
    below = [s for s in strikes if s <= spot]
    call_wall = max(above, key=lambda s: call_oi[s]) if above else None
    put_wall = max(below, key=lambda s: put_oi[s]) if below else None

    # Gamma Flip (ca.): Vorzeichenwechsel des kumulierten Netto-GEX, am nächsten zum Kurs
    flip = None
    if any(gex.values()):
        cum, prev_s, prev_c, cands = 0.0, None, None, []
        for s in strikes:
            cum += gex[s]
            if prev_c is not None and (prev_c < 0 <= cum or prev_c > 0 >= cum):
                # linear zwischen den Strikes interpolieren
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

    return {"spot": round(spot, 2), "options_used": used, "levels": levels}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input-dir", help="Testdaten statt Download (Dateien _NDX.json/_SPX.json)")
    ap.add_argument("--out-dir", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--now", help="ISO-Zeit für Tests, z.B. 2026-12-04T22:00:00Z")
    args = ap.parse_args()

    now = (datetime.fromisoformat(args.now.replace("Z", "+00:00"))
           if args.now else datetime.now(timezone.utc))
    ref = last_close_utc(now)
    today = now.astimezone(NY).date()

    out_json = {"generated_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "ref_close_utc": ref.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "source": "CBOE delayed quotes (ca. 15 Min verzögert), Index-Optionen",
                "markets": {}}
    lines = [
        "# AMS Option Levels – erzeugt " + out_json["generated_utc"],
        "# Format: REF;Future;RefZeitUTC;IndexKurs  |  LVL;Future;Typ;Name;IndexStrike;OI",
    ]
    errors = 0
    for fut, cfg in UNDERLYINGS.items():
        try:
            res = compute(fetch_json(cfg["cboe"], args.input_dir), today)
        except Exception as e:  # ein Markt darf ausfallen, der andere bleibt
            print(f"[{fut}] FEHLER: {e}", file=sys.stderr)
            errors += 1
            continue
        lines.append(f"REF;{fut};{out_json['ref_close_utc']};{res['spot']}")
        for typ, name, strike, oi in res["levels"]:
            lines.append(f"LVL;{fut};{typ};{name};{strike:g};{int(oi)}")
        out_json["markets"][fut] = {
            "index": cfg["cboe"].lstrip("_"), "index_spot": res["spot"],
            "options_used": res["options_used"],
            "levels": [{"type": t, "name": n, "index_strike": s, "oi": int(o)}
                       for t, n, s, o in res["levels"]],
        }
        print(f"[{fut}] Kurs {res['spot']} | {len(res['levels'])} Levels | "
              f"{res['options_used']} Kontrakte")

    if errors == len(UNDERLYINGS):
        print("Alle Märkte fehlgeschlagen – alte Dateien bleiben stehen.", file=sys.stderr)
        return 1

    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "levels.txt"), "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    with open(os.path.join(args.out_dir, "levels.json"), "w", encoding="utf-8") as f:
        json.dump(out_json, f, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
