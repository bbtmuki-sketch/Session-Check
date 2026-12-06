// fetch-daily.mjs
// Läuft in GitHub Actions (Node 20+, eingebautes fetch). Kein API-Key nötig.
// Schreibt data/daily.json. Bei Fehlern wird der Fehler pro Quelle geloggt, der Rest läuft weiter.
//
// QUELLEN (Stand: im echten Betrieb beobachtet):
//   Forex Factory  -> Feed hat: title, country, date, impact, forecast, previous.
//                     KEIN Feld für das tatsächliche Ergebnis (actual) -> wird nicht angezeigt.
//   CBOE VIX       -> offizielle CSV, liefert nur Tagesschlusskurse (Vortag).
//   SPX            -> Stooq blockt GitHub-Server (HTTP 403), Yahoo springt ein (inoffiziell).
//   CFTC TFF       -> Marktcode 13874A = E-mini S&P 500, Stand wöchentlich, bis zu ~8 Tage alt.
//
// WICHTIG: GitHub startet geplante Läufe oft Stunden nach der Cron-Zeit. Die Seite zeigt
// deshalb "Stand der Daten" und warnt, wenn die Daten nicht von heute sind.

import { writeFile, readFile } from "node:fs/promises";

const OUT_PATH = new URL("../data/daily.json", import.meta.url);
const VIENNA_TZ = "Europe/Vienna";

// Forex Factory nicht öfter als nötig abrufen (Sperrgefahr). Mehrere Läufe pro Tag sind ok,
// der Feed wird aber höchstens alle 5 Stunden neu geholt.
const CALENDAR_MIN_AGE_MS = 5 * 60 * 60 * 1000;

// Datum (YYYY-MM-DD) und Uhrzeit (HH:MM) in Wiener Zeit
function viennaParts(d = new Date()) {
  const p = Object.fromEntries(
    new Intl.DateTimeFormat("en-CA", {
      timeZone: VIENNA_TZ,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    })
      .formatToParts(d)
      .map((x) => [x.type, x.value])
  );
  return { date: `${p.year}-${p.month}-${p.day}`, time: `${p.hour}:${p.minute}` };
}

// ---------- 1. Forex Factory Kalender ----------
// https://nfs.faireconomy.media/ff_calendar_thisweek.json  (nextweek-Feed existiert nicht, 404)
// Gespeichert werden ALLE roten USD-Termine der Woche mit Datum. Welche davon "heute" sind,
// entscheidet die Seite beim Öffnen anhand des aktuellen Datums.
async function fetchCalendar() {
  const res = await fetch("https://nfs.faireconomy.media/ff_calendar_thisweek.json", {
    headers: { "User-Agent": "session-bias-dashboard/1.0 (personal use)" },
  });
  if (!res.ok) throw new Error(`Forex Factory: HTTP ${res.status}`);
  const rows = await res.json();
  if (!Array.isArray(rows)) throw new Error("Forex Factory: unerwartetes Format");

  return rows
    .filter((r) => r.country === "USD" && r.impact === "High")
    .map((r) => {
      const d = new Date(r.date);
      if (Number.isNaN(d.getTime())) return null;
      const v = viennaParts(d);
      return {
        date: v.date,
        time_vienna: v.time,
        title: String(r.title ?? ""),
        forecast: r.forecast || null,
        previous: r.previous || null,
      };
    })
    .filter(Boolean)
    .sort((x, y) => (x.date + x.time_vienna).localeCompare(y.date + y.time_vienna));
}

// ---------- 2. CBOE VIX ----------
// Offizielle CSV: http://www.cboe.com/publish/ScheduledTask/MktData/datahouse/vixcurrent.csv
async function fetchVix() {
  const res = await fetch(
    "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"
  ).catch(() => null);

  // Primäre bekannte URL zuerst versuchen, Fallback auf die klassische vixcurrent.csv
  let text;
  if (res && res.ok) {
    text = await res.text();
  } else {
    const res2 = await fetch(
      "https://www.cboe.com/publish/ScheduledTask/MktData/datahouse/vixcurrent.csv"
    );
    if (!res2.ok) throw new Error(`CBOE VIX: HTTP ${res2.status}`);
    text = await res2.text();
  }

  const lines = text.trim().split("\n").filter(Boolean);
  // Header-Zeile suchen (beginnt mit "DATE" oder "Date")
  const headerIdx = lines.findIndex((l) => /^date/i.test(l));
  if (headerIdx === -1) throw new Error("CBOE VIX: Header nicht gefunden, Format geprüft?");
  const dataLines = lines.slice(headerIdx + 1);
  const last = dataLines[dataLines.length - 1].split(",");
  const prev = dataLines[dataLines.length - 2].split(",");

  const close = parseFloat(last[4] ?? last[last.length - 1]);
  const prevClose = parseFloat(prev[4] ?? prev[prev.length - 1]);

  return {
    close,
    prev_close: prevClose,
    change_pct: Number((((close - prevClose) / prevClose) * 100).toFixed(2)),
    as_of: last[0],
  };
}

// ---------- 3. SPX (Stooq, Fallback Yahoo) ----------
function describe(e) {
  const c = e && e.cause ? ` | Ursache: ${e.cause.code || e.cause.message}` : "";
  return `${e.message}${c}`;
}

function lastTwo(rows) {
  const last = rows[rows.length - 1];
  const prev = rows[rows.length - 2];
  return {
    close: last.close,
    prev_close: prev.close,
    change_pct: Number((((last.close - prev.close) / prev.close) * 100).toFixed(2)),
    as_of: last.date,
  };
}

async function fetchSpxStooq() {
  const res = await fetch("https://stooq.com/q/d/l/?s=%5Espx&i=d");
  if (!res.ok) throw new Error(`Stooq SPX: HTTP ${res.status}`);
  const lines = (await res.text()).trim().split("\n").filter(Boolean);
  if (lines.length < 3) throw new Error("Stooq SPX: unerwartet wenig Daten");
  const rows = lines.slice(1).map((l) => {
    const c = l.split(",");
    return { date: c[0], close: parseFloat(c[4]) };
  });
  return { source: "Stooq", ...lastTwo(rows) };
}

// Inoffizieller Yahoo-Chart-Endpunkt, nur als Fallback. Nicht garantiert stabil.
async function fetchSpxYahoo() {
  const res = await fetch(
    "https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=10d&interval=1d",
    { headers: { "User-Agent": "Mozilla/5.0 (compatible; session-bias-dashboard/1.0)" } }
  );
  if (!res.ok) throw new Error(`Yahoo SPX: HTTP ${res.status}`);
  const j = await res.json();
  const r = j?.chart?.result?.[0];
  const ts = r?.timestamp;
  const closes = r?.indicators?.quote?.[0]?.close;
  if (!ts || !closes) throw new Error("Yahoo SPX: unerwartetes Antwortformat");
  const rows = ts
    .map((t, i) => ({ date: new Date(t * 1000).toISOString().slice(0, 10), close: closes[i] }))
    .filter((p) => p.close != null);
  if (rows.length < 2) throw new Error("Yahoo SPX: zu wenig Datenpunkte");
  return { source: "Yahoo Finance (inoffiziell)", ...lastTwo(rows) };
}

async function fetchSpx() {
  try {
    return await fetchSpxStooq();
  } catch (e1) {
    console.error("Stooq fehlgeschlagen, versuche Yahoo:", describe(e1));
    return await fetchSpxYahoo();
  }
}

// ---------- 4. CFTC TFF (unverifiziert) ----------
async function fetchCftc() {
  // 13874A = E-mini S&P 500 (Mikro-Kontrakt hat 13874U, das haben wir im ersten Lauf gesehen).
  const params = new URLSearchParams({
    "$where": "cftc_contract_market_code='13874A'",
    "$order": "report_date_as_yyyy_mm_dd DESC",
    "$limit": "1",
  });
  const url = `https://publicreporting.cftc.gov/resource/gpe5-46if.json?${params.toString()}`;

  const res = await fetch(url);
  if (!res.ok) throw new Error(`CFTC: HTTP ${res.status}`);
  const rows = await res.json();
  if (!rows.length) throw new Error("CFTC: keine Zeilen für Marktcode 13874A");

  const r = rows[0];
  const market = r.market_and_exchange_names || "";
  console.log("CFTC Markt:", market, "| Stand:", r.report_date_as_yyyy_mm_dd);
  if (!/E-MINI S&P 500/i.test(market) || /MICRO/i.test(market)) {
    throw new Error(`CFTC: falscher Markt geliefert (${market}). Marktcode prüfen.`);
  }

  const required = [
    "report_date_as_yyyy_mm_dd",
    "dealer_positions_long_all",
    "dealer_positions_short_all",
    "lev_money_positions_long",
    "lev_money_positions_short",
  ];
  const missing = required.filter((f) => !(f in r));
  if (missing.length) throw new Error(`CFTC: Felder fehlen (${missing.join(", ")})`);

  const reportDate = r.report_date_as_yyyy_mm_dd.slice(0, 10);
  const ageDays = Math.round((Date.now() - new Date(reportDate).getTime()) / 86400000);
  return {
    status: "ok",
    market,
    report_date: reportDate,
    age_days: ageDays,
    dealer_net: Number(r.dealer_positions_long_all) - Number(r.dealer_positions_short_all),
    leveraged_net: Number(r.lev_money_positions_long) - Number(r.lev_money_positions_short),
  };
}

// ---------- Orchestrierung ----------
async function main() {
  let previous = {};
  try {
    previous = JSON.parse(await readFile(OUT_PATH, "utf-8"));
  } catch {
    /* kein vorheriger Stand, ok */
  }

  const out = { ...previous, generated_at: new Date().toISOString() };
  delete out.note;

  // Kalender: nur neu holen, wenn der letzte Abruf älter als 5 Stunden ist
  const pc = previous.calendar;
  const calendarFresh =
    pc &&
    !pc.error &&
    Array.isArray(pc.events_week_high_impact_usd) &&
    pc.refreshed_at &&
    Date.now() - new Date(pc.refreshed_at).getTime() < CALENDAR_MIN_AGE_MS;

  if (calendarFresh) {
    console.log("Kalender: vor weniger als 5 Stunden geholt, Feed wird geschont.");
  } else {
    try {
      const events = await fetchCalendar();
      out.calendar = {
        source: "Forex Factory (nfs.faireconomy.media)",
        refreshed_at: new Date().toISOString(),
        events_week_high_impact_usd: events,
      };
      console.log(`Kalender: ${events.length} rote USD-Termine in dieser Woche.`);
    } catch (e) {
      console.error("Kalender-Fehler:", describe(e));
      out.calendar = {
        source: "Forex Factory (nfs.faireconomy.media)",
        refreshed_at: pc?.refreshed_at ?? null,
        error: describe(e),
      };
    }
  }

  try {
    out.vix = { source: "CBOE", ...(await fetchVix()) };
  } catch (e) {
    console.error("VIX-Fehler:", describe(e));
    out.vix = { ...previous.vix, error: describe(e) };
  }

  try {
    out.spx = await fetchSpx();
  } catch (e) {
    console.error("SPX-Fehler:", describe(e));
    out.spx = { ...previous.spx, error: describe(e) };
  }

  try {
    out.cftc_tff = {
      source: "CFTC Traders in Financial Futures",
      ...(await fetchCftc()),
    };
  } catch (e) {
    console.error("CFTC-Fehler:", describe(e));
    out.cftc_tff = {
      source: "CFTC Traders in Financial Futures",
      status: "error",
      error: describe(e),
    };
  }

  await writeFile(OUT_PATH, JSON.stringify(out, null, 2) + "\n", "utf-8");
  console.log("data/daily.json geschrieben.");
}

main().catch((e) => {
  console.error("Unerwarteter Fehler:", e);
  process.exit(1);
});
