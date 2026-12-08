#!/usr/bin/env python3
"""
Portfolio Watch Bot
Posts three kinds of alerts for every stock in your portfolio into ONE Telegram
channel or group:
  📰  latest news
  📊  price action, only when volume spikes well above normal for that time of day
  🟢🔴 insider buys / sells (open-market, from SEC Form 4 filings via Finnhub)

Run continuously:   python bot.py
Run one check only: python bot.py --once      (for cron / scheduled runners)
Send a test message: python bot.py --test
Status snapshot:     python bot.py --once --status   (also sent on GitHub "Run workflow" clicks)
"""
import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import pandas as pd
import requests
import yfinance as yf

log = logging.getLogger("portfolio-bot")

CONFIG_PATH = os.environ.get("BOT_CONFIG", "config.json")
STATE_PATH = os.environ.get("BOT_STATE", "state.json")
FINNHUB = "https://finnhub.io/api/v1"
SEEN_LIMIT = 500  # remembered ids per ticker per category

DEFAULTS = {
    "poll_minutes": 5,
    "status_every_minutes": 90,   # automatic status check (0 = only on manual runs)
    "news": {"enabled": True, "max_age_hours": 24, "max_per_ticker_per_check": 3},
    "volume": {
        "enabled": True,
        "interval": "5m",
        "spike_multiple": 2.0,
        "min_bar_volume": 50000,
        "extended_hours": True,           # also watch pre-market & after-hours (US)
        "min_bar_volume_extended": 20000, # floor for thin pre/after-hours bars
        "min_move_pct": 0.0,
        "cooldown_minutes": 30,
    },
    # Pre-market / after-hours price-move alerts (Yahoo has no extended-hours volume)
    "extended_moves": {
        "enabled": True,
        "window_minutes": 15,     # alert on a move of...
        "move_pct": 2.0,          # ...at least this % within the window
        "levels_pct": [3, 5],     # alert once per session when crossing ±3% / ±5% vs last close
        "cooldown_minutes": 30,   # max one 15-min-move alert per stock per 30 min
    },
    "insiders": {
        "enabled": True,
        "check_minutes": 30,
        "lookback_days": 30,
        "only_buys_and_sells": True,
        "min_value_usd": 0,
    },
}


# ───────────────────────── helpers ─────────────────────────
def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def load_config():
    try:
        with open(CONFIG_PATH, encoding="utf-8-sig") as f:  # -sig: tolerate Notepad's BOM
            cfg = json.load(f)
    except FileNotFoundError:
        cfg = None
    except json.JSONDecodeError as e:
        sys.exit(f"config.json has a typo near line {e.lineno}: {e.msg}. Check quotes and commas.")
    if cfg is None:
        if os.environ.get("TELEGRAM_BOT_TOKEN"):
            cfg = {}  # cloud mode (GitHub Actions): everything comes from secrets
        else:
            sys.exit(f"Config file not found: {CONFIG_PATH} (copy config.example.json to config.json)")
    for key, val in DEFAULTS.items():
        if isinstance(val, dict):
            cfg[key] = {**val, **cfg.get(key, {})}
        else:
            cfg.setdefault(key, val)
    # Secrets can also come from environment variables
    cfg["telegram_bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", cfg.get("telegram_bot_token", ""))
    cfg["telegram_chat_id"] = os.environ.get("TELEGRAM_CHAT_ID", cfg.get("telegram_chat_id", ""))
    cfg["finnhub_api_key"] = os.environ.get("FINNHUB_API_KEY", cfg.get("finnhub_api_key", ""))
    # Strip spaces / invisible characters picked up by copy-paste
    tok = re.sub(r"[^A-Za-z0-9:_-]", "", str(cfg["telegram_bot_token"]))
    cfg["telegram_bot_token"] = tok[3:] if tok.lower().startswith("bot") else tok
    cfg["telegram_chat_id"] = str(cfg["telegram_chat_id"]).strip()
    cfg["finnhub_api_key"] = str(cfg["finnhub_api_key"]).strip()
    if os.environ.get("SPIKE_MULTIPLE", "").strip():  # optional GitHub secret, e.g. 2 or 2.5
        cfg["volume"]["spike_multiple"] = float(os.environ["SPIKE_MULTIPLE"])
    tickers = cfg.get("tickers", [])
    if os.environ.get("TICKERS", "").strip():  # e.g. "AAPL, NVDA, TSLA"
        tickers = re.split(r"[,\s]+", os.environ["TICKERS"])
    cfg["tickers"] = [t.strip().upper() for t in tickers if t.strip()]
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for t in cfg["tickers"]:  # hide ticker names in public GitHub logs
            print(f"::add-mask::{t}", flush=True)
    if not cfg["telegram_bot_token"] or not cfg["telegram_chat_id"]:
        sys.exit("telegram_bot_token and telegram_chat_id are required in config.json")
    if not cfg["tickers"]:
        sys.exit("Add your stocks to 'tickers' in config.json")
    return cfg


def esc(s):
    return html.escape(str(s or ""), quote=False)


def fmt_num(n):
    n = float(n)
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return f"{n / div:.2f}{unit}"
    return f"{n:,.0f}"


def arrow(pct):
    return f"▲{pct:.2f}%" if pct >= 0 else f"▼{abs(pct):.2f}%"


def is_us(ticker):
    # Non-US Yahoo tickers carry an exchange suffix, e.g. 2222.SR, VOD.L, SHOP.TO
    return "." not in ticker


def fh_symbol(ticker):
    return ticker.replace("-", ".")  # Yahoo BRK-B -> Finnhub BRK.B


def remember(lst, item_id):
    lst.append(item_id)
    del lst[:-SEEN_LIMIT]


# ───────────────────────── Telegram ─────────────────────────
class Telegram:
    def __init__(self, token, chat_id):
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id

    def send(self, text):
        for _ in range(4):
            try:
                r = requests.post(
                    self.url,
                    json={
                        "chat_id": self.chat_id,
                        "text": text,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                    timeout=20,
                )
                if r.status_code == 429:
                    wait = r.json().get("parameters", {}).get("retry_after", 5)
                    log.warning("Telegram rate limit, waiting %ss", wait)
                    time.sleep(wait + 1)
                    continue
                if not r.ok:
                    log.error("Telegram error %s: %s", r.status_code, r.text)
                time.sleep(3)  # stay under Telegram's ~20 msgs/minute per chat
                return r.ok
            except requests.RequestException as e:
                log.warning("Telegram send failed: %s", e)
                time.sleep(3)
        return False


# ───────────────────────── data sources ─────────────────────────
def finnhub(cfg, path, **params):
    if not cfg.get("finnhub_api_key"):
        return None
    params["token"] = cfg["finnhub_api_key"]
    try:
        r = requests.get(f"{FINNHUB}/{path}", params=params, timeout=20)
        if r.status_code == 429:
            log.warning("Finnhub rate limit hit")
            time.sleep(5)
            return None
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError) as e:
        log.warning("Finnhub %s failed: %s", path, e)
        return None


def _to_epoch(ts):
    if isinstance(ts, (int, float)):
        return int(ts)
    if isinstance(ts, str):
        try:
            return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())
        except ValueError:
            return 0
    return 0


def get_news(ticker, cfg):
    items = []
    today = datetime.now(timezone.utc).date()
    if is_us(ticker) and cfg.get("finnhub_api_key"):
        data = finnhub(
            cfg, "company-news", symbol=fh_symbol(ticker),
            **{"from": str(today - timedelta(days=2)), "to": str(today)},
        )
        for a in data or []:
            items.append({
                "id": f"fh-{a.get('id') or a.get('url')}",
                "title": a.get("headline"),
                "source": a.get("source"),
                "url": a.get("url"),
                "ts": _to_epoch(a.get("datetime")),
            })
    else:  # non-US stocks or no Finnhub key: Yahoo Finance news
        try:
            raw = yf.Ticker(ticker).news or []
        except Exception as e:
            log.warning("Yahoo news failed for %s: %s", ticker, e)
            raw = []
        for a in raw:
            c = a.get("content") or a
            url = ((c.get("canonicalUrl") or {}).get("url")
                   or (c.get("clickThroughUrl") or {}).get("url")
                   or c.get("link"))
            items.append({
                "id": f"yf-{a.get('id') or c.get('id') or url}",
                "title": c.get("title"),
                "source": (c.get("provider") or {}).get("displayName") or c.get("publisher"),
                "url": url,
                "ts": _to_epoch(c.get("providerPublishTime") or c.get("pubDate")),
            })
    items = [i for i in items if i["title"] and i["url"]]
    items.sort(key=lambda i: i["ts"])
    return items


def get_insiders(ticker, cfg):
    if not is_us(ticker) or not cfg.get("finnhub_api_key"):
        return []
    ic = cfg["insiders"]
    today = datetime.now(timezone.utc).date()
    data = finnhub(
        cfg, "stock/insider-transactions", symbol=fh_symbol(ticker),
        **{"from": str(today - timedelta(days=ic["lookback_days"])), "to": str(today)},
    )
    out = []
    for t in (data or {}).get("data", []):
        code = t.get("transactionCode")
        if ic["only_buys_and_sells"] and code not in ("P", "S"):
            continue
        value = abs((t.get("change") or 0) * (t.get("transactionPrice") or 0))
        if value < ic["min_value_usd"]:
            continue
        key = "|".join(str(t.get(k)) for k in (
            "name", "filingDate", "transactionDate", "change", "transactionPrice", "transactionCode"))
        out.append({**t, "id": key, "value": value})
    out.sort(key=lambda t: str(t.get("filingDate")))
    return out


def analyze_volume(df, vc, now, after=None):
    """Check completed bars newer than `after` (or just the latest bar when
    `after` is None). Returns (spike_info_or_None, latest_completed_bar_time).
    Each bar's volume is compared with the median volume of the SAME time slot
    on previous days, so the normal heavy open/close isn't flagged."""
    if df is None or df.empty:
        return None, None
    minutes = int(vc["interval"].rstrip("m"))
    step = pd.Timedelta(minutes=minutes)
    done = df[df.index + step <= now].copy()
    if len(done) < 20:
        return None, None
    done["date"] = done.index.date
    done["slot"] = done.index.time
    latest = done.index[-1]

    if after is None:
        positions = [len(done) - 1]
    else:
        after = pd.Timestamp(after)
        positions = [i for i in range(len(done))
                     if done.index[i] > after and done["date"].iloc[i] == done["date"].iloc[-1]]
    for i in reversed(positions):  # newest first
        spike = _bar_spike(done, i, vc, minutes)
        if spike:
            return spike, latest
    return None, latest


def _bar_spike(done, i, vc, minutes):
    bar_time = done.index[i]
    bar = done.iloc[i]
    if bar["Volume"] <= 0:
        return None

    earlier = done[done["date"] < bar["date"]]
    same_slot = earlier.loc[(earlier["slot"] == bar["slot"]) & (earlier["Volume"] > 0), "Volume"]
    if len(same_slot) < 3 or earlier.empty:
        return None
    baseline = same_slot.median()
    if baseline <= 0:
        return None
    ratio = bar["Volume"] / baseline

    session = session_of(bar_time)
    min_vol = vc["min_bar_volume"] if session == "regular" else vc["min_bar_volume_extended"]
    bar_chg = (bar["Close"] / bar["Open"] - 1) * 100 if bar["Open"] else 0.0
    if (ratio < vc["spike_multiple"]
            or bar["Volume"] < min_vol
            or abs(bar_chg) < vc["min_move_pct"]):
        return None

    prev_close = ref_close(done, bar_time, session)
    today = done[(done["date"] == bar["date"]) & (done.index <= bar_time)]
    day_vol = today["Volume"].sum()
    prev_cum = (earlier[earlier["slot"] <= bar["slot"]]
                .groupby("date")["Volume"].sum())
    pace = day_vol / prev_cum.mean() if len(prev_cum) and prev_cum.mean() > 0 else None

    return {
        "bar_time": bar_time,
        "price": float(bar["Close"]),
        "bar_chg": bar_chg,
        "day_chg": (bar["Close"] / prev_close - 1) * 100,
        "bar_vol": float(bar["Volume"]),
        "baseline": float(baseline),
        "ratio": float(ratio),
        "day_vol": float(day_vol),
        "pace": pace,
        "minutes": minutes,
        "session": session,
    }


def ref_close(done, bar_time, session):
    """Previous REGULAR-session close: pre-market & regular -> yesterday's close,
    after-hours -> today's close."""
    if session == "regular":
        ref = done[done.index.date < bar_time.date()]
    else:
        ref = done[done.index < bar_time]
    reg = ref[[session_of(t) == "regular" for t in ref.index]]
    ref = reg if not reg.empty else ref
    return float(ref["Close"].iloc[-1]) if not ref.empty else None


def analyze_ext_moves(df, cfg, now, after=None):
    """For pre-market / after-hours: biggest move within the window among bars newer than
    `after`, plus the latest price vs the last regular close. None outside extended hours."""
    ec = cfg["extended_moves"]
    minutes = int(cfg["volume"]["interval"].rstrip("m"))
    done = df[(df.index + pd.Timedelta(minutes=minutes) <= now) & df["Close"].notna()]
    if done.empty:
        return None
    t_last = done.index[-1]
    session = session_of(t_last)
    if session == "regular" or (now - t_last) > pd.Timedelta(minutes=60):
        return None
    base = ref_close(done, t_last, session)
    if not base:
        return None
    today = done[done.index.date == t_last.date()]
    new = today[[session_of(t) == session for t in today.index]]
    if after is not None:
        new = new[new.index > pd.Timestamp(after)]
    best = None
    win = pd.Timedelta(minutes=ec["window_minutes"])
    for t in new.index:
        start = today[today.index <= t - win]
        if start.empty:
            continue
        p0, p1 = float(start["Close"].iloc[-1]), float(today.loc[t, "Close"])
        chg = (p1 / p0 - 1) * 100
        if best is None or abs(chg) > abs(best["chg"]):
            best = {"chg": chg, "bar_time": t, "from": p0, "price": p1}
    price = float(done["Close"].iloc[-1])
    return {
        "session": session,
        "session_key": f"{t_last.date()}-{session}",
        "bar_time": t_last,
        "price": price,
        "ref_close": base,
        "vs_close": (price / base - 1) * 100,
        "window": ec["window_minutes"],
        "best": best,
    }


REF_LABEL = {"pre": "yesterday's close", "post": "today's close"}


def msg_ext_move(ticker, m):
    b = m["best"]
    return (f"⚡ {SESSION_LABEL[m['session']]}<b>{esc(ticker)}</b> moved <b>{arrow(b['chg'])}</b> in {m['window']} min\n"
            f"Price: {b['from']:,.2f} → {b['price']:,.2f} ({arrow(m['vs_close'])} vs {REF_LABEL[m['session']]})\n"
            f"<i>Bar: {b['bar_time'].strftime('%b %d %H:%M %Z')} · volume n/a outside market hours</i>")


def msg_ext_level(ticker, m, level):
    return (f"🚨 {SESSION_LABEL[m['session']]}<b>{esc(ticker)}</b> is {arrow(m['vs_close'])} vs "
            f"{REF_LABEL[m['session']]} (crossed {'+' if level > 0 else '−'}{abs(level):g}%)\n"
            f"Price: {m['price']:,.2f} · last close {m['ref_close']:,.2f}\n"
            f"<i>Bar: {m['bar_time'].strftime('%b %d %H:%M %Z')}</i>")


def session_of(ts):
    """US session for a bar timestamp in exchange time. Non-US markets fall inside 9:30–16:00
    or are never extended, so they always read as 'regular'."""
    m = ts.hour * 60 + ts.minute
    if m < 9 * 60 + 30:
        return "pre"
    if m >= 16 * 60:
        return "post"
    return "regular"


SESSION_LABEL = {"pre": "🌅 PRE-MARKET · ", "post": "🌙 AFTER-HOURS · ", "regular": ""}


def fetch_bars(ticker, cfg):
    vc = cfg["volume"]
    period = "5d" if vc["interval"] == "1m" else "1mo"
    try:
        df = yf.Ticker(ticker).history(period=period, interval=vc["interval"], prepost=vc["extended_hours"])
    except Exception as e:
        log.warning("Price data failed for %s: %s", ticker, e)
        return None
    return None if df is None or df.empty else df


def check_volume(ticker, cfg, after=None, df=None):
    df = fetch_bars(ticker, cfg) if df is None else df
    if df is None:
        return None, None
    return analyze_volume(df, cfg["volume"], pd.Timestamp.now(tz=df.index.tz), after)


def snapshot_line(ticker, df, cfg):
    """One status line: latest completed bar, its session, and volume vs normal for that time."""
    if df is None:
        return f"• <b>{esc(ticker)}</b>: ⚠️ no price data from Yahoo"
    vc = cfg["volume"]
    minutes = int(vc["interval"].rstrip("m"))
    now = pd.Timestamp.now(tz=df.index.tz)
    done = df[df.index + pd.Timedelta(minutes=minutes) <= now]
    if done.empty:
        return f"• <b>{esc(ticker)}</b>: no completed bars yet"
    t, bar = done.index[-1], done.iloc[-1]
    prior = done[(done.index.date < t.date()) & (done.index.time == t.time()) & (done["Volume"] > 0)]["Volume"]
    ratio = f"{bar['Volume'] / prior.median():.1f}× normal" if len(prior) >= 3 and prior.median() > 0 else "no baseline yet"
    sess = session_of(t)
    label = {"pre": "🌅 pre-market", "post": "🌙 after-hours", "regular": "🔔 regular"}[sess]
    age = int((now - t).total_seconds() // 60)
    if sess != "regular" and bar["Volume"] <= 0:
        base = ref_close(done, t, sess)
        vs = f"{arrow((bar['Close'] / base - 1) * 100)} vs {REF_LABEL[sess]}" if base else ""
        return (f"• <b>{esc(ticker)}</b>: {label} · {t.strftime('%H:%M %Z')} ({age}m ago) · "
                f"${bar['Close']:,.2f} · {vs} (price alerts active)")
    return (f"• <b>{esc(ticker)}</b>: {label} · {t.strftime('%H:%M %Z')} ({age}m ago) · "
            f"${bar['Close']:,.2f} · vol {fmt_num(bar['Volume'])} ({ratio})")


# ───────────────────────── message formats ─────────────────────────
def msg_news(ticker, n):
    when = datetime.fromtimestamp(n["ts"], timezone.utc).strftime("%b %d %H:%M UTC") if n["ts"] else ""
    return (f"📰 <b>{esc(ticker)}</b>\n"
            f"<a href=\"{html.escape(n['url'], quote=True)}\">{esc(n['title'])}</a>\n"
            f"<i>{esc(n['source'])}{' · ' + when if when else ''}</i>")


def msg_volume(ticker, v):
    pace = f"\nDay volume so far: {v['pace']:.1f}× the usual pace" if v["pace"] else ""
    since = {"pre": "vs yesterday's close", "post": "vs today's close"}.get(v.get("session"), "today")
    return (f"📊 {SESSION_LABEL.get(v.get('session'), '')}<b>{esc(ticker)}</b> volume spike — "
            f"<b>{v['ratio']:.1f}×</b> normal for this time\n"
            f"Price: {v['price']:,.2f} ({arrow(v['bar_chg'])} in {v['minutes']}m · {arrow(v['day_chg'])} {since})\n"
            f"{v['minutes']}m volume: {fmt_num(v['bar_vol'])} vs ~{fmt_num(v['baseline'])} usual"
            f"{pace}\n"
            f"<i>Bar: {v['bar_time'].strftime('%b %d %H:%M %Z')}</i>")


def msg_insider(ticker, t):
    code = t.get("transactionCode")
    icon, label = {"P": ("🟢", "INSIDER BUY"), "S": ("🔴", "INSIDER SELL")}.get(code, ("⚪", f"INSIDER ({code})"))
    shares = t.get("change") or 0
    price = t.get("transactionPrice") or 0
    price_part = f" @ ${price:,.2f} ≈ ${fmt_num(t['value'])}" if price else ""
    return (f"{icon} <b>{esc(ticker)}</b> {label}\n"
            f"{esc(t.get('name'))}: {fmt_num(abs(shares))} shares{price_part}\n"
            f"Now holds {fmt_num(t.get('share') or 0)} shares\n"
            f"<i>Traded {esc(t.get('transactionDate'))} · filed {esc(t.get('filingDate'))}</i>")


# ───────────────────────── main loop ─────────────────────────
def run_cycle(cfg, state, tg):
    first_run = not state.get("_meta", {}).get("initialized")
    meta = state.setdefault("_meta", {})
    now = time.time()
    do_insiders = cfg["insiders"]["enabled"] and (
        now - meta.get("last_insider_check", 0) >= cfg["insiders"]["check_minutes"] * 60)

    hide = os.environ.get("GITHUB_ACTIONS") == "true"
    # A manual "Run workflow" click on GitHub (or --status locally) also posts a status snapshot
    every = cfg.get("status_every_minutes", 0) * 60
    want_status = (os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" or "--status" in sys.argv
                   or (every > 0 and now - meta.get("last_status_at", 0) >= every - 120))
    status_lines = []
    for ticker in cfg["tickers"]:
        # In public GitHub repos, store state under a hashed name so state.json doesn't reveal tickers
        key = "t_" + hashlib.sha256(ticker.encode()).hexdigest()[:12] if hide else ticker
        st = state.setdefault(key, {"news": [], "insider": [], "last_spike_bar": None, "last_spike_at": 0})
        st.setdefault("last_checked_bar", None)

        # News
        if cfg["news"]["enabled"]:
            max_age = now - cfg["news"]["max_age_hours"] * 3600
            fresh = [n for n in get_news(ticker, cfg) if n["id"] not in st["news"]]
            sendable = [n for n in fresh if n["ts"] >= max_age][-cfg["news"]["max_per_ticker_per_check"]:]
            for n in fresh:
                if not first_run and n in sendable:
                    tg.send(msg_news(ticker, n))
                remember(st["news"], n["id"])

        # Insider buys / sells
        if do_insiders:
            for t in get_insiders(ticker, cfg):
                if t["id"] in st["insider"]:
                    continue
                if not first_run:
                    tg.send(msg_insider(ticker, t))
                remember(st["insider"], t["id"])

        # Volume-confirmed price action
        if cfg["volume"]["enabled"]:
            df = fetch_bars(ticker, cfg)
            if want_status:
                status_lines.append(snapshot_line(ticker, df, cfg))
            v, latest = check_volume(ticker, cfg, st["last_checked_bar"], df=df) if df is not None else (None, None)
            cooldown = cfg["volume"]["cooldown_minutes"] * 60
            if v and str(v["bar_time"]) != st["last_spike_bar"] and now - st["last_spike_at"] >= cooldown:
                tg.send(msg_volume(ticker, v))
                st["last_spike_bar"] = str(v["bar_time"])
                st["last_spike_at"] = now
            ec = cfg["extended_moves"]
            if ec["enabled"] and df is not None:
                m = analyze_ext_moves(df, cfg, pd.Timestamp.now(tz=df.index.tz), st["last_checked_bar"])
                if m:
                    b = m["best"]
                    if (b and abs(b["chg"]) >= ec["move_pct"]
                            and now - st.get("ext_move_at", 0) >= ec["cooldown_minutes"] * 60):
                        tg.send(msg_ext_move(ticker, m))
                        st["ext_move_at"] = now
                    lv = st.get("ext_levels") or {}
                    if lv.get("key") != m["session_key"]:
                        lv = {"key": m["session_key"], "hit": []}
                    crossed = [s * L for L in sorted(ec["levels_pct"]) for s in (1, -1)
                               if s * m["vs_close"] >= L and str(s * L) not in lv["hit"]]
                    if crossed:
                        tg.send(msg_ext_level(ticker, m, max(crossed, key=abs)))
                        lv["hit"] += [str(c) for c in crossed]
                    st["ext_levels"] = lv
            if latest is not None:
                st["last_checked_bar"] = str(latest)

        save_json(STATE_PATH, state)

    if do_insiders:
        meta["last_insider_check"] = now
    if first_run:
        meta["initialized"] = True
        tg.send("✅ <b>Portfolio bot is live</b>\nWatching: " + ", ".join(esc(t) for t in cfg["tickers"])
                + "\nYou'll get new news, volume spikes and insider buys/sells here.")
    if want_status and status_lines:
        meta["last_status_at"] = now
        tg.send("🔎 <b>Status check</b> (latest 5-min bar per stock)\n" + "\n".join(status_lines)
                + f"\n<i>Market hours: volume alert at ≥{cfg['volume']['spike_multiple']:g}× normal. "
                f"Pre/after-hours: alert on ±{cfg['extended_moves']['move_pct']:g}% in "
                f"{cfg['extended_moves']['window_minutes']} min or crossing "
                + "/".join(f"±{x:g}%" for x in cfg['extended_moves']['levels_pct']) + " vs close.</i>")
    save_json(STATE_PATH, state)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()
    tg = Telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"])

    if "--test" in sys.argv:
        ok = tg.send("👋 Test message from your portfolio bot.")
        sys.exit(0 if ok else "Test failed — check the token, chat id, and that the bot is an admin of the channel.")

    if not cfg.get("finnhub_api_key"):
        log.warning("No finnhub_api_key: insider alerts are off and news falls back to Yahoo.")

    state = load_json(STATE_PATH, {})
    while True:
        log.info("Checking %d stocks…", len(cfg["tickers"]))
        try:
            run_cycle(cfg, state, tg)
        except Exception:
            log.exception("Cycle failed; will retry next round")
        if "--once" in sys.argv:
            break
        time.sleep(cfg["poll_minutes"] * 60)


if __name__ == "__main__":
    main()
