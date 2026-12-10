#!/usr/bin/env python3
"""
Portfolio Watch Bot
Posts three kinds of alerts for every stock in your portfolio into ONE Telegram
channel or group:
  📰  latest news
  📊  price action, only when volume spikes well above normal for that time of day
  🟢🔴 insider buys / sells (open-market, from SEC Form 4 filings via Finnhub)

Chat commands (type in your channel/group, or DM the bot):
  insiders          latest insider buys/sells for all your stocks
  insiders NVDA     one stock, more detail
  movers            your stocks ranked by today's % move
  topbuys           biggest insider buys in the whole market (last 30 days, market cap ≥ $3B)
  status            price / volume status now
  help

Run continuously:   python bot.py             (news ~1 min, commands instant)
Run for N minutes:  python bot.py --loop-for 340   (GitHub Actions)
Run one check only: python bot.py --once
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
    "poll_minutes": 1,            # how often prices/volume are checked
    "movers_every_minutes": 30,   # automatic movers update at :00 and :30 while markets are live (0 = off)
    "status_every_minutes": 0,    # automatic status check: off (type `status` to get one)
    "news": {
        "enabled": True,
        "max_age_hours": 24,
        "max_per_ticker_per_check": 3,
        "mode": "main",            # "main" = only important headlines, "all" = everything
        "extra_keywords": [],      # add your own words that make a headline important
        "block_phrases": [
            "stocks to buy", "stock to buy", "should you buy", "should you sell", "buy now",
            "better buy", "best stocks", "top stocks", "top stock", "here's why", "here is why",
            "what to know", "things to know", "reasons to", "could make you", "millionaire",
            "passive income", "price prediction", "stock prediction", "vs.", " or ", "is it too late",
            "right now?", "worth buying", "should investors", "analysts say",
        ],
        "block_sources": ["Motley Fool", "Zacks", "InvestorPlace", "24/7 Wall St", "Insider Monkey"],
        "trusted_sources": ["Reuters", "Bloomberg", "Associated Press", "AP News", "Wall Street Journal",
                            "WSJ", "CNBC", "Barron", "Financial Times", "Dow Jones"],
    },
    "commands": {"enabled": True, "max_age_minutes": 20},
    # 'topbuys' chat command: biggest insider purchases across the whole US market
    "market_scan": {"days": 30, "min_market_cap_billion": 3.0, "top_n": 10, "max_lookups": 80},
    "volume": {
        "enabled": True,
        "interval": "1m",             # fetch 1-minute bars...
        "window_minutes": 5,          # ...and watch the volume of the last 5 minutes, updated every minute
        "spike_multiple": 3.0,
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
        "command_lookback_days": 90,   # how far back the 'insiders' chat command looks
    },
}

# Headline words that make news "main" (earnings, deals, legal, management, big moves ...)
NEWS_KEYWORDS = [
    r"earnings", r"\beps\b", r"revenue", r"guidance", r"outlook", r"forecast", r"profit", r"quarter",
    r"results", r"\bbeats?\b", r"\bmiss(es|ed)?\b", r"upgrad", r"downgrad", r"price target",
    r"\braises?\b", r"\bcuts?\b", r"\blowers?\b", r"acqui", r"merger", r"buyout", r"takeover", r"\bdeal\b",
    r"\bstake\b", r"lawsuit", r"\bsues?\b", r"\bsued\b", r"settle", r"\bprobe\b", r"investigat",
    r"subpoena", r"\bsec\b", r"\bfda\b", r"approv", r"recall", r"\bban(s|ned)?\b", r"tariff", r"sanction",
    r"antitrust", r"\bceo\b", r"\bcfo\b", r"resign", r"steps? down", r"appoint", r"layoff", r"job cuts",
    r"restructur", r"buyback", r"repurchase", r"dividend", r"stock split", r"offering", r"bankrupt",
    r"\bdefault", r"delist", r"\bhalts?\b", r"contract", r"partnership", r"unveil", r"announce",
    r"plunge", r"surge", r"soar", r"tumble", r"\bjumps?\b", r"\bsinks?\b", r"crash", r"\brall(y|ies)\b",
    r"all-time high", r"record high", r"spin-?off", r"\bipo\b", r"short seller", r"short report",
    r"data breach", r"outage", r"export", r"chip", r"launch",
]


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
    ids = os.environ.get("TELEGRAM_USER_IDS", "") or ",".join(str(x) for x in cfg.get("telegram_user_ids", []))
    cfg["allowed_user_ids"] = {int(x) for x in re.findall(r"-?\d+", ids)}  # who may DM commands
    if os.environ.get("SPIKE_MULTIPLE", "").strip():  # optional GitHub secret, e.g. 2 or 2.5
        cfg["volume"]["spike_multiple"] = float(os.environ["SPIKE_MULTIPLE"])
    tickers = cfg.get("tickers", [])
    if os.environ.get("TICKERS", "").strip():  # e.g. "AAPL, NVDA, TSLA"
        tickers = re.split(r"[,\s]+", os.environ["TICKERS"])
    cfg["tickers"] = list(dict.fromkeys(t.strip().upper() for t in tickers if t.strip()))  # no duplicates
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
def split_message(text, limit=3800):
    chunks, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        chunks.append(cur)
    return chunks or [""]


class Telegram:
    def __init__(self, token, chat_id):
        self.base = f"https://api.telegram.org/bot{token}"
        self.url = self.base + "/sendMessage"
        self.chat_id = chat_id

    def send(self, text, to=None):
        ok = True
        for chunk in split_message(text):
            ok = self._send_one(chunk, to) and ok
        return ok

    def _send_one(self, text, to=None):
        for _ in range(4):
            try:
                r = requests.post(
                    self.url,
                    json={
                        "chat_id": to if to is not None else self.chat_id,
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
                time.sleep(0.5 if to is not None else 3)  # channel limit is ~20 msgs/minute
                return r.ok
            except requests.RequestException as e:
                log.warning("Telegram send failed: %s", e)
                time.sleep(3)
        return False

    def get_updates(self, offset=None, wait=0):
        """New messages sent to the bot. `wait` = long-poll seconds (returns at once if one arrives)."""
        params = {"timeout": wait, "allowed_updates": json.dumps(["message", "channel_post"])}
        if offset is not None:
            params["offset"] = offset
        try:
            r = requests.get(self.base + "/getUpdates", params=params, timeout=wait + 15)
            if r.ok:
                return r.json().get("result", [])
            log.warning("getUpdates error %s: %s", r.status_code, r.text[:200])
        except (requests.RequestException, ValueError) as e:
            log.warning("getUpdates failed: %s", e)
        time.sleep(5)
        return []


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


_NAME_SUFFIX = re.compile(r"\b(inc|corp|corporation|co|company|ltd|limited|plc|holdings?|group|class [a-c]|"
                          r"incorporated|n\.?v\.?|s\.?a\.?|ag)\b\.?|\.com", re.I)


def clean_name(name):
    words = [w for w in re.sub(r"[,]", " ", _NAME_SUFFIX.sub(" ", name or "")).split() if w]
    if not words:
        return None
    return words[0] if len(words[0]) >= 4 else " ".join(words[:2])


def get_company_name(ticker, cfg, st):
    """Company short name (e.g. 'Nvidia'), cached; None when unknown."""
    if "name" in st:
        return st["name"] or None
    if not is_us(ticker) or not cfg.get("finnhub_api_key"):
        return None
    data = finnhub(cfg, "stock/profile2", symbol=fh_symbol(ticker))
    if data is None:
        return None  # lookup failed: try again next time
    st["name"] = clean_name(data.get("name")) or ""
    return st["name"] or None


def title_key(title):
    return re.sub(r"[^a-z0-9]", "", (title or "").lower())[:60]


def is_main_news(n, ticker, name, nc):
    """True for headlines worth an instant alert: about the company, not clickbait,
    and either from a top outlet or about earnings / deals / legal / management / big moves."""
    if nc.get("mode", "main") == "all":
        return True
    title, low = n["title"], n["title"].lower()
    src = (n.get("source") or "").lower()
    if any(p.lower() in low for p in nc["block_phrases"]) or any(b.lower() in src for b in nc["block_sources"]):
        return False
    if name:  # headline must be about THIS company (ticker or name), not just a passing mention
        base = re.split(r"[.\-]", ticker)[0]
        about = (len(base) >= 2 and re.search(rf"\b{re.escape(base)}\b", title)) or \
            re.search(rf"\b{re.escape(name)}", title, re.I)
        if not about:
            return False
    if any(t.lower() in src for t in nc["trusted_sources"]):
        return True
    pats = NEWS_KEYWORDS + [re.escape(k.lower()) for k in nc.get("extra_keywords", [])]
    return any(re.search(p, low) for p in pats)


def get_insiders(ticker, cfg, days=None):
    if not is_us(ticker) or not cfg.get("finnhub_api_key"):
        return []
    ic = cfg["insiders"]
    today = datetime.now(timezone.utc).date()
    data = finnhub(
        cfg, "stock/insider-transactions", symbol=fh_symbol(ticker),
        **{"from": str(today - timedelta(days=days or ic["lookback_days"])), "to": str(today)},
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
    win = max(1, int(vc.get("window_minutes", minutes)) // minutes)
    if win > 1:   # rolling volume of the last `window_minutes`, recomputed on every new 1-minute bar
        grp = done.groupby(done.index.date)
        done["Volume"] = grp["Volume"].transform(lambda x: x.rolling(win).sum())
        done["Open"] = grp["Open"].transform(lambda x: x.shift(win - 1))
        done = done.dropna(subset=["Volume", "Open"])
        minutes *= win
        if done.empty:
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
    period = "7d" if vc["interval"] == "1m" else "1mo"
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


def mover_row(ticker, df, cfg):
    """Today's move for one stock: change vs yesterday's close, volume vs usual, and the live session."""
    if df is None:
        return None
    minutes = int(cfg["volume"]["interval"].rstrip("m"))
    now = pd.Timestamp.now(tz=df.index.tz)
    done = df[(df.index + pd.Timedelta(minutes=minutes) <= now) & df["Close"].notna()]
    if done.empty:
        return None
    t = done.index[-1]
    sess = session_of(t)
    price = float(done["Close"].iloc[-1])
    reg = done[[session_of(x) == "regular" for x in done.index]]
    prev = reg[reg.index.date < t.date()]
    prev_close = float(prev["Close"].iloc[-1]) if not prev.empty else None
    today_reg = reg[reg.index.date == t.date()]
    day_last = float(today_reg["Close"].iloc[-1]) if not today_reg.empty else None
    row = {"ticker": ticker, "price": price, "session": sess, "age": int((now - t).total_seconds() // 60),
           "day_chg": None, "ext_chg": None, "vol_x": None}
    if prev_close:
        if sess == "regular":
            row["day_chg"] = (price / prev_close - 1) * 100
        elif sess == "post" and day_last:
            row["day_chg"] = (day_last / prev_close - 1) * 100
            row["ext_chg"] = (price / day_last - 1) * 100
        else:  # pre-market: no regular session yet today
            row["ext_chg"] = (price / prev_close - 1) * 100
    if not today_reg.empty:  # volume so far today vs the same stretch on earlier days
        last_slot = today_reg.index[-1].time()
        past = reg[reg.index.date < t.date()]
        usual = past[[x.time() <= last_slot for x in past.index]].groupby(past[[x.time() <= last_slot for x in past.index]].index.date)["Volume"].sum()
        if len(usual) >= 3 and usual.mean() > 0 and today_reg["Volume"].sum() > 0:
            row["vol_x"] = float(today_reg["Volume"].sum() / usual.mean())
    row["sort"] = row["day_chg"] if row["day_chg"] is not None else (row["ext_chg"] or 0.0)
    return row


def collect_movers(cfg):
    rows, missing = [], []
    for t in cfg["tickers"]:
        r = mover_row(t, fetch_bars(t, cfg), cfg)
        (rows.append(r) if r else missing.append(t))
    return rows, missing


def movers_if_due(cfg, state, tg):
    """Post the movers list every `movers_every_minutes` (on the clock: :00 and :30).
    Skipped when prices are stale (market closed, weekend, overnight) so you never get old numbers."""
    every = cfg.get("movers_every_minutes", 0) * 60
    if every <= 0:
        return
    meta = state.setdefault("_meta", {})
    now = time.time()
    if int(now // every) <= int(meta.get("last_movers_at", 0) // every):
        return
    meta["last_movers_at"] = now
    rows, missing = collect_movers(cfg)
    if rows and min(r["age"] for r in rows) <= 20:
        tg.send(msg_movers(rows, missing))
    else:
        log.info("Movers skipped: prices are not live")
    save_json(STATE_PATH, state)


def msg_movers(rows, missing):
    rows = sorted(rows, key=lambda r: r["sort"], reverse=True)
    sess = {"pre": "🌅 pre-market", "post": "🌙 after-hours", "regular": "🔔 market open"}
    head = f"📈 <b>Movers</b> — {sess.get(rows[0]['session'], '')}" if rows else "📈 <b>Movers</b>"
    lines = [head]
    for i, r in enumerate(rows, 1):
        main = r["day_chg"] if r["day_chg"] is not None else r["ext_chg"]
        icon = "🟢" if (main or 0) >= 0 else "🔴"
        extra = []
        if r["day_chg"] is not None and r["ext_chg"] is not None:
            extra.append(f"{'🌙' if r['session'] == 'post' else '🌅'} {arrow(r['ext_chg'])}")
        if r["vol_x"]:
            extra.append(f"vol {r['vol_x']:.1f}× usual")
        label = "" if r["day_chg"] is not None else " vs close"
        lines.append(f"{i}. {icon} <b>{esc(r['ticker'])}</b> {arrow(main or 0)}{label} · ${r['price']:,.2f}"
                     + (" · " + " · ".join(extra) if extra else ""))
    if missing:
        lines.append("<i>No data: " + ", ".join(esc(m) for m in missing) + "</i>")
    lines.append("<i>Change vs previous close · volume vs the same time on earlier days</i>")
    return "\n".join(lines)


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


def msg_insider(ticker, t, role=None):
    code = t.get("transactionCode")
    icon, label = {"P": ("🟢", "INSIDER BUY"), "S": ("🔴", "INSIDER SELL")}.get(code, ("⚪", f"INSIDER ({code})"))
    shares = t.get("change") or 0
    price = t.get("transactionPrice") or 0
    price_part = f" @ ${price:,.2f} ≈ ${fmt_num(t['value'])}" if price else ""
    who = esc(t.get("name")) + (f" — <i>{esc(role)}</i>" if role else "")
    return (f"{icon} <b>{esc(ticker)}</b> {label}\n"
            f"{who}: {fmt_num(abs(shares))} shares{price_part}\n"
            f"Now holds {fmt_num(t.get('share') or 0)} shares\n"
            f"<i>Traded {esc(t.get('transactionDate'))} · filed {esc(t.get('filingDate'))}</i>")


def _trade_line(icon, name, role, qty, price, value, when):
    who = f"<b>{esc(name)}</b>" + (f" — <i>{esc(role)}</i>" if role else "")
    val = f" ≈ ${fmt_num(value)}" if value else ""
    px = f" @ ${price:,.2f}" if price else ""
    return f"{icon} {who}: {fmt_num(qty)} sh{px}{val} <i>({esc(when)})</i>"


def insider_summary_line(ticker, cfg, days, limit):
    if not is_us(ticker):
        return f"• <b>{esc(ticker)}</b>: insider data is US stocks only"
    rows = fetch_ticker_trades(ticker, days)          # has the person's role
    if rows is not None:
        if not rows:
            return f"• <b>{esc(ticker)}</b>: no open-market insider buys/sells"
        parts = [_trade_line("🟢" if r["type"] == "P" else "🔴", r["insider"], r["title"], r["qty"],
                             r["price"], r["value"], r["trade_date"]) for r in rows[:limit]]
        more = f"\n   <i>+{len(rows) - limit} older</i>" if len(rows) > limit else ""
        return f"• <b>{esc(ticker)}</b>:\n   " + "\n   ".join(parts) + more
    if not cfg.get("finnhub_api_key"):                # fallback: Finnhub (no roles)
        return f"• <b>{esc(ticker)}</b>: ⚠️ insider data unavailable right now"
    trades = get_insiders(ticker, cfg, days)
    if not trades:
        return f"• <b>{esc(ticker)}</b>: no open-market insider buys/sells"
    parts = [_trade_line("🟢" if t.get("transactionCode") == "P" else "🔴", t.get("name"), None,
                         abs(t.get("change") or 0), t.get("transactionPrice"), t["value"],
                         t.get("transactionDate")) for t in reversed(trades[-limit:])]
    return f"• <b>{esc(ticker)}</b> <i>(roles unavailable)</i>:\n   " + "\n   ".join(parts)


def institutional_changes(ticker):
    """Biggest institutional (13F) position changes for a stock from Yahoo: list of dicts, or None."""
    try:
        df = yf.Ticker(ticker).institutional_holders
    except Exception as e:
        log.warning("Institutional data failed for %s: %s", ticker, e)
        return None
    if df is None or getattr(df, "empty", True) or "pctChange" not in df.columns:
        return None
    out = []
    for _, r in df.iterrows():
        pc, sh, val = r.get("pctChange"), r.get("Shares"), r.get("Value")
        if pd.isna(pc) or pd.isna(sh) or not sh or pc == 0 or pc <= -1:
            continue
        delta = float(sh) - float(sh) / (1 + float(pc))
        px = float(val) / float(sh) if val and not pd.isna(val) else 0
        out.append({"holder": str(r.get("Holder")), "pct": float(pc) * 100, "delta": delta,
                    "delta_val": delta * px, "date": str(r.get("Date Reported"))[:10]})
    return out


def institution_block(ticker, limit):
    ch = institutional_changes(ticker)
    if ch is None:
        return "   🏦 <i>institutional data unavailable</i>"
    if not ch:
        return "   🏦 <i>no institutional changes reported</i>"
    key = lambda c: abs(c["delta_val"]) or abs(c["delta"])
    buys = sorted([c for c in ch if c["delta"] > 0], key=key, reverse=True)[:limit]
    sells = sorted([c for c in ch if c["delta"] < 0], key=key, reverse=True)[:limit]
    when = max((c["date"] for c in ch), default="")
    fmt = lambda c, ic: (f"{ic} {esc(c['holder'])}: {'+' if c['delta'] > 0 else '−'}{fmt_num(abs(c['delta']))} sh "
                         f"({c['pct']:+.1f}%)")
    lines = [fmt(c, "🟢") for c in buys] + [fmt(c, "🔴") for c in sells]
    return f"   🏦 <i>Institutions (13F, as of {esc(when)}):</i>\n   " + "\n   ".join(lines)


# ───────────────────────── market-wide insider buys ─────────────────────────
OPENINSIDER = "http://openinsider.com/screener"
BROWSER_UA = "Mozilla/5.0 (compatible; portfolio-bot/1.0)"


def _cell_text(raw):
    return html.unescape(re.sub(r"<[^>]+>", "", raw)).replace("\xa0", " ").strip()


def _num(text):
    t = re.sub(r"[^0-9.\-]", "", text or "")
    try:
        return float(t) if t not in ("", "-", ".") else 0.0
    except ValueError:
        return 0.0


def parse_openinsider(page, types=("P",)):
    """Rows of open-market purchases from an OpenInsider results table (no extra libraries needed)."""
    m = re.search(r'<table[^>]*class="tinytable"[^>]*>(.*?)</table>', page, re.S | re.I)
    if not m:
        return None
    cols, out = None, []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1), re.S | re.I):
        cells = [_cell_text(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)]
        if cols is None:
            names = [re.sub(r"[^a-z]", "", c.lower()) for c in cells]
            if "ticker" in names and "value" in names:
                cols = {n: i for i, n in enumerate(names)}
            continue
        try:
            g = lambda k: cells[cols[k]]
            ttype = g("tradetype").upper()[:1]
            if ttype not in types:
                continue
            out.append({
                "type": ttype,
                "ticker": g("ticker").upper(), "company": g("companyname"), "insider": g("insidername"),
                "title": g("title"), "price": _num(g("price")), "qty": abs(_num(g("qty"))),
                "value": abs(_num(g("value"))), "trade_date": g("tradedate")[:10],
                "filing_date": g("filingdate")[:10],
            })
        except (KeyError, IndexError):
            continue
    return out


def _oi_get(params, types=("P",)):
    try:
        r = requests.get(OPENINSIDER, params=params, headers={"User-Agent": BROWSER_UA}, timeout=40)
        r.raise_for_status()
    except requests.RequestException as e:
        log.warning("OpenInsider fetch failed: %s", e)
        return None
    rows = parse_openinsider(r.text, types)
    if rows is None:
        log.warning("OpenInsider page layout not recognised")
    return rows


def _oi_params(**over):
    base = {"s": "", "o": "", "pl": "", "ph": "", "ll": "", "lh": "", "fd": "30", "fdr": "", "td": "0",
              "tdr": "", "fdlyl": "", "fdlyh": "", "daysago": "", "xp": "1", "vl": "", "vh": "", "ocl": "",
              "och": "", "sic1": "-1", "sicl": "100", "sich": "9999", "grp": "0", "nfl": "", "nfh": "",
              "nil": "", "nih": "", "nol": "", "noh": "", "v2l": "", "v2h": "", "oc2l": "", "oc2h": "",
              "sortcol": "0", "cnt": "1000", "page": "1"}
    base.update(over)
    return base


def fetch_market_buys(days):
    """All open-market insider purchases filed in the last `days` days, largest first (None = site unreachable)."""
    rows = _oi_get(_oi_params(fd=str(days), xp="1"))
    if rows is None:
        return None
    rows = [x for x in rows if x["ticker"] and x["value"] > 0]
    rows.sort(key=lambda x: x["value"], reverse=True)
    return rows


_OI_CACHE = {}   # in memory only (never saved), so your tickers don't end up in the public repo


def fetch_ticker_trades(ticker, days):
    """Open-market buys AND sells by insiders of one company, with their role, newest first."""
    key = (ticker, days)
    hit = _OI_CACHE.get(key)
    if hit and time.time() - hit[0] < 1800:
        return hit[1]
    rows = _oi_get(_oi_params(s=ticker.split(".")[0], fd=str(days), xp="1", xs="1", cnt="200"), types=("P", "S"))
    if rows is not None:
        rows = [x for x in rows if x["ticker"] == ticker.split(".")[0].upper()]
        rows.sort(key=lambda x: (x["filing_date"], x["trade_date"]), reverse=True)
        _OI_CACHE[key] = (time.time(), rows)
        time.sleep(0.5)   # be polite to the site
    return rows


def _name_tokens(name):
    return set(re.findall(r"[a-z]+", (name or "").lower()))


def role_for_trade(ticker, name, cfg):
    """Best-effort job title (CEO, CFO, Director, 10% owner…) for a Finnhub insider name."""
    if not is_us(ticker):
        return None
    rows = fetch_ticker_trades(ticker, 90)
    a = _name_tokens(name)
    for r in rows or []:
        b = _name_tokens(r["insider"])
        if a and b and (a == b or (min(len(a), len(b)) >= 2 and (a <= b or b <= a))):
            return r["title"] or None
    return None


def market_cap_billion(ticker, cfg, cache):
    """Market cap in $ billions (cached 7 days). None if unknown."""
    ck = hashlib.sha256(ticker.encode()).hexdigest()[:12]   # hashed: state.json is public
    hit = cache.get(ck)
    if hit and time.time() - hit[1] < 7 * 86400:
        return hit[0]
    cap = None
    if cfg.get("finnhub_api_key"):
        d = finnhub(cfg, "stock/profile2", symbol=fh_symbol(ticker))
        if d and d.get("marketCapitalization"):
            cap = float(d["marketCapitalization"]) / 1000.0   # Finnhub reports millions
    if cap is None:
        try:
            mc = yf.Ticker(ticker).fast_info["market_cap"]
            cap = float(mc) / 1e9 if mc else None
        except Exception:
            cap = None
    if cap is not None:
        cache[ck] = [cap, time.time()]
    return cap


def fmt_cap(b):
    return f"${b / 1000:.2f}T" if b >= 1000 else f"${b:.1f}B"


def top_market_buys(cfg, state, days=None):
    """(rows, error). Largest insider purchases among companies above the market-cap floor."""
    mc = cfg["market_scan"]
    days = days or mc["days"]
    meta = state.setdefault("_meta", {})
    cache = state.setdefault("_mcap", {})
    cached = meta.get("topbuys_raw")
    if cached and cached["days"] == days and time.time() - cached["ts"] < 6 * 3600:
        rows = cached["rows"]
    else:
        rows = fetch_market_buys(days)
        if rows is None:
            return None, "Couldn't read the insider-trading site right now. Try again in a few minutes."
        meta["topbuys_raw"] = {"ts": time.time(), "days": days, "rows": rows[:400]}
    picked, lookups = [], 0
    for r in rows:
        if len(picked) >= mc["top_n"] or lookups >= mc["max_lookups"]:
            break
        known = hashlib.sha256(r["ticker"].encode()).hexdigest()[:12] in cache
        cap = market_cap_billion(r["ticker"], cfg, cache)
        lookups += 0 if known else 1
        if cap is not None and cap >= mc["min_market_cap_billion"]:
            picked.append({**r, "cap": cap})
    return picked, None


def msg_topbuys(rows, cfg, days):
    mc = cfg["market_scan"]
    head = (f"🏆 <b>Largest insider buys</b> — last {days} days · market cap ≥ "
            f"${mc['min_market_cap_billion']:g}B · whole US market")
    if not rows:
        return head + "\nNo qualifying open-market purchases found."
    lines = [head]
    for i, r in enumerate(rows, 1):
        title = f" ({esc(r['title'])})" if r["title"] else ""
        lines.append(f"{i}. 🟢 <b>{esc(r['ticker'])}</b> · {esc(r['company'])} · <b>${fmt_num(r['value'])}</b>\n"
                     f"   {esc(r['insider'])}{title}\n"
                     f"   {fmt_num(r['qty'])} sh @ ${r['price']:,.2f} · traded {esc(r['trade_date'])} · "
                     f"mkt cap {fmt_cap(r['cap'])}")
    lines.append("<i>Source: SEC Form 4 filings via OpenInsider. Filings can lag trades by up to 2 business days.</i>")
    return "\n".join(lines)


def build_status(cfg, lines):
    return ("🔎 <b>Status check</b> (latest 5-min bar per stock)\n" + "\n".join(lines)
            + f"\n<i>Market hours: volume alert at ≥{cfg['volume']['spike_multiple']:g}× normal. "
            f"Pre/after-hours: alert on ±{cfg['extended_moves']['move_pct']:g}% in "
            f"{cfg['extended_moves']['window_minutes']} min or crossing "
            + "/".join(f"±{x:g}%" for x in cfg['extended_moves']['levels_pct']) + " vs close.</i>")


# ───────────────────────── chat commands ─────────────────────────
HELP_TEXT = ("🤖 <b>Commands</b>\n"
             "<code>insiders</code> — insider buys/sells (with their role) + institutional changes, all your stocks\n"
             "<code>insiders NVDA</code> — one stock, more detail\n"
             "<code>topbuys</code> — biggest insider buys in the whole market (last 30 days, market cap ≥ $3B); "
             "<code>topbuys 7</code> for the last 7 days\n"
             "<code>movers</code> — your stocks ranked by today's move, with volume vs usual "
             "(also posted automatically every 30 min while markets are live)\n"
             "<code>status</code> — price / volume status right now\n"
             "<code>help</code> — this message")
INSIDER_WORDS = {"insiders", "insider", "trades", "buys", "sells"}
TOPBUY_WORDS = {"topbuys", "bigbuys", "marketbuys"}
MOVER_WORDS = {"movers", "mover", "gainers"}


def parse_command(text):
    parts = text.strip().lstrip("/").split()
    if not parts:
        return None, ""
    cmd = parts[0].split("@")[0].lower()
    return cmd, (parts[1].upper() if len(parts) > 1 else "")


def is_authorized(cfg, m):
    chat = m["chat"]
    target = str(cfg["telegram_chat_id"]).lower()
    if str(chat.get("id")) == target or ("@" + (chat.get("username") or "")).lower() == target:
        return True  # typed in your own channel / group
    return chat.get("type") == "private" and (m.get("from") or {}).get("id") in cfg["allowed_user_ids"]


def run_command(cfg, tg, to, cmd, arg, state_ref=None):
    if cmd in INSIDER_WORDS:
        ic = cfg["insiders"]
        days = ic["command_lookback_days"]
        if arg and not re.fullmatch(r"[A-Z0-9.\-]{1,10}", arg):
            tg.send("Send <code>insiders</code> or <code>insiders NVDA</code>.", to=to)
            return
        tickers, limit = ([arg], 10) if arg else (cfg["tickers"], 3)
        inst_limit = 3 if arg else 2
        lines = [insider_summary_line(t, cfg, days, limit) + "\n" + institution_block(t, inst_limit)
                 for t in tickers]
        tg.send(f"🕵️ <b>Insider &amp; institutional buys/sells</b> — insiders last {days} days\n"
                + "\n".join(lines)
                + "\n<i>🏦 Institutions file quarterly (13F), up to ~45 days after quarter end — "
                  "Yahoo shows each stock's top 10 holders.</i>", to=to)
    elif cmd in TOPBUY_WORDS:
        days = int(arg) if arg.isdigit() and 1 <= int(arg) <= 90 else cfg["market_scan"]["days"]
        tg.send("⏳ Scanning the market for the biggest insider buys…", to=to)
        rows, err = top_market_buys(cfg, state_ref, days)
        tg.send(("⚠️ " + err) if err else msg_topbuys(rows, cfg, days), to=to)
        save_json(STATE_PATH, state_ref)
    elif cmd in MOVER_WORDS:
        rows, missing = collect_movers(cfg)
        tg.send(msg_movers(rows, missing) if rows else "⚠️ No price data right now. Try again in a minute.", to=to)
    elif cmd == "status":
        lines = [snapshot_line(t, fetch_bars(t, cfg), cfg) for t in cfg["tickers"]]
        tg.send(build_status(cfg, lines), to=to)
    elif cmd in ("help", "start", "commands"):
        tg.send(HELP_TEXT, to=to)


def handle_commands(cfg, state, tg, wait=0):
    """Answer commands typed to the bot since last time. Returns how many it handled."""
    meta = state.setdefault("_meta", {})
    updates = tg.get_updates(meta.get("tg_offset"), wait)
    handled = 0
    for u in updates:
        meta["tg_offset"] = u["update_id"] + 1
        m = u.get("message") or u.get("channel_post")
        if not m or not m.get("text"):
            continue
        if time.time() - m.get("date", 0) > cfg["commands"]["max_age_minutes"] * 60:
            continue  # stale (e.g. sent while the bot was off)
        chat_id = m["chat"]["id"]
        if not is_authorized(cfg, m):
            if m["chat"].get("type") == "private":
                tg.send(f"⛔ Not authorized. Your Telegram user id is <code>{(m.get('from') or {}).get('id')}</code>."
                        " Add it to the TELEGRAM_USER_IDS secret to allow commands in DMs.", to=chat_id)
            continue
        cmd, arg = parse_command(m["text"])
        if cmd in INSIDER_WORDS or cmd in TOPBUY_WORDS or cmd in MOVER_WORDS or cmd in ("status", "help", "start", "commands"):
            try:
                run_command(cfg, tg, chat_id, cmd, arg, state)
                handled += 1
            except Exception:
                log.exception("Command failed: %s", cmd)
                tg.send("⚠️ Sorry, that command failed. Try again in a minute.", to=chat_id)
        elif m["chat"].get("type") == "private":
            tg.send(HELP_TEXT, to=chat_id)
    if updates:
        save_json(STATE_PATH, state)
    return handled


# ───────────────────────── main loop ─────────────────────────
_MANUAL = {"pending": False}   # set once at start when launched by hand ("Run workflow" / --status)


def run_cycle(cfg, state, tg, news=True, volume=True):
    first_run = not state.get("_meta", {}).get("initialized")
    meta = state.setdefault("_meta", {})
    now = time.time()
    do_insiders = cfg["insiders"]["enabled"] and (
        now - meta.get("last_insider_check", 0) >= cfg["insiders"]["check_minutes"] * 60)

    hide = os.environ.get("GITHUB_ACTIONS") == "true"
    # A manual "Run workflow" click on GitHub (or --status locally) also posts a status snapshot
    every = cfg.get("status_every_minutes", 0) * 60
    want_status = (_MANUAL["pending"]
                   or (every > 0 and now - meta.get("last_status_at", 0) >= every - 120))
    run_volume = volume or want_status
    status_lines = []
    for ticker in cfg["tickers"]:
        # In public GitHub repos, store state under a hashed name so state.json doesn't reveal tickers
        key = "t_" + hashlib.sha256(ticker.encode()).hexdigest()[:12] if hide else ticker
        st = state.setdefault(key, {"news": [], "insider": [], "last_spike_bar": None, "last_spike_at": 0})
        st.setdefault("last_checked_bar", None)

        # News (only "main" headlines are posted; everything is remembered so nothing repeats)
        if news and cfg["news"]["enabled"]:
            nc = cfg["news"]
            max_age = now - nc["max_age_hours"] * 3600
            name = get_company_name(ticker, cfg, st) if nc["mode"] == "main" else None
            fresh, batch = [], set()
            for n in get_news(ticker, cfg):
                tk = "t-" + title_key(n["title"])  # same story from several outlets = one alert
                if n["id"] in st["news"] or tk in st["news"] or tk in batch:
                    continue
                n["tk"] = tk
                batch.add(tk)
                fresh.append(n)
            sendable = [n for n in fresh if n["ts"] >= max_age and is_main_news(n, ticker, name, nc)]
            sendable = sendable[-nc["max_per_ticker_per_check"]:]
            for n in fresh:
                if not first_run and n in sendable:
                    tg.send(msg_news(ticker, n))
                remember(st["news"], n["id"])
                remember(st["news"], n["tk"])

        # Insider buys / sells
        if do_insiders:
            for t in get_insiders(ticker, cfg):
                if t["id"] in st["insider"]:
                    continue
                if not first_run:
                    tg.send(msg_insider(ticker, t, role_for_trade(ticker, t.get("name"), cfg)))
                remember(st["insider"], t["id"])

        # Volume-confirmed price action
        if run_volume and cfg["volume"]["enabled"]:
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
    if run_volume:
        meta["last_volume_at"] = now
    if want_status and status_lines:
        meta["last_status_at"] = now
        _MANUAL["pending"] = False
        tg.send(build_status(cfg, status_lines))
    save_json(STATE_PATH, state)


def run_loop(cfg, state, tg, minutes):
    """Stay alive for `minutes`: answer chat commands instantly, check news about once a minute,
    prices/volume every poll_minutes, insiders every check_minutes."""
    end = time.time() + minutes * 60
    meta = state.setdefault("_meta", {})
    news_every = max(60, len(cfg["tickers"]) * 3)   # stay inside Finnhub's free 60 calls/min
    last_news = 0
    while time.time() < end:
        try:
            if cfg["commands"]["enabled"]:
                handle_commands(cfg, state, tg, wait=15)   # long-poll: replies within ~1 second
            else:
                time.sleep(15)
            now = time.time()
            news_due = now - last_news >= news_every
            vol_due = now - meta.get("last_volume_at", 0) >= cfg["poll_minutes"] * 60
            if news_due or vol_due:
                log.info("Checking %d stocks (news=%s, prices=%s)…", len(cfg["tickers"]), news_due, vol_due)
                run_cycle(cfg, state, tg, news=news_due, volume=vol_due)
                if news_due:
                    last_news = now
            movers_if_due(cfg, state, tg)
        except Exception:
            log.exception("Cycle failed; will retry")
            time.sleep(10)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = load_config()
    tg = Telegram(cfg["telegram_bot_token"], cfg["telegram_chat_id"])

    if "--test" in sys.argv:
        ok = tg.send("👋 Test message from your portfolio bot.")
        sys.exit(0 if ok else "Test failed — check the token, chat id, and that the bot is an admin of the channel.")

    if not cfg.get("finnhub_api_key"):
        log.warning("No finnhub_api_key: insider alerts are off and news falls back to Yahoo.")

    # "Run workflow" clicks post a status snapshot; automatic hand-offs between sessions (CHAINED) don't
    _MANUAL["pending"] = "--status" in sys.argv
    state = load_json(STATE_PATH, {})
    if "--once" in sys.argv:
        if cfg["commands"]["enabled"]:
            handle_commands(cfg, state, tg)
        run_cycle(cfg, state, tg)
        return
    minutes = 10 ** 9
    if "--loop-for" in sys.argv:
        minutes = float(sys.argv[sys.argv.index("--loop-for") + 1])
    run_loop(cfg, state, tg, minutes)


if __name__ == "__main__":
    main()
