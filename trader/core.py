"""Underdog Auto-Trader core: multi-sport, stateless, serverless-friendly.

Strategy: watch live games (NFL/NBA/MLB/NHL/soccer/tennis) via ESPN's free
scoreboard API. Two entry modes:
  main   - CLOSE and LATE: buy STAKE_USD of the underdog, rest a
           take-profit limit sell. Per-run stop-loss closes cratered positions.
  bounce - EARLY and EXTREME: buy a smaller stake when the underdog's price
           collapses to an extreme low before the close-and-late window,
           expecting a bounce; cash out on the spike via take-profit.

Stateless design: each run reads open positions / open orders from
Polymarket instead of a local state file, so it works as a Vercel cron
(one run = one pass). Paper mode = dry run: evaluates triggers and
reports what it WOULD do, placing nothing.
"""

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# --- network bootstrap (sandbox egress; no-op on normal machines) ---
for _var in ("NO_PROXY", "no_proxy"):
    _v = os.environ.get(_var)
    if _v:
        os.environ[_var] = ",".join(
            p for p in _v.split(",") if not (p.startswith("[") and p.endswith("]")))
if os.path.exists("/etc/ssl/certs/ca-certificates.crt"):
    os.environ.setdefault("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")

import httpx  # noqa: E402

HERE = Path(__file__).resolve().parent.parent

DEFAULT_CONFIG = {
    "live_mode": False,          # env LIVE_MODE=true overrides
    "stake_usd": 0.50,
    "take_profit_mult": 2.5,
    "stop_loss_mult": 0.40,
    "min_buy_price": 0.05,
    "max_buy_price": 0.40,
    "reentry_cooldown_min": 30,   # don't re-enter a market this long after a stop-loss
    "waterfall_drop_mult": 0.5,   # skip buy if ask < this × max ask seen recently
    "waterfall_window_sec": 900,  # lookback window for the waterfall check
    "min_bid_ask_ratio": 0.7,     # skip buy if exit bid < this × ask (wide spread = starts underwater)
    "fee_coefficient": 0.11,     # Polymarket US taker fee: coeff × p × (1-p) per share
    "max_open_positions": 5,      # safety rail: bounds unrealized exposure
    "max_bets_per_day_total": 100,  # bug-breaker backstop only, not a target
    "bounce": {               # second mode: early + extreme, smaller stake
        "enabled": True,
        "stake_usd": 0.10,
        "take_profit_mult": 2.0,
        "stop_loss_mult": 0.40,
        "min_buy_price": 0.02,
        "max_buy_price": 0.10,
    },
    "poll_seconds": 20,          # local runs only; Vercel uses cron
    "sports": {
        "nfl": {"enabled": True, "espn": "football/nfl",
                "max_diff": 8, "late_period": 4, "late_clock_sec": 600,
                "clock": "down"},
        "nba": {"enabled": True, "espn": "basketball/nba",
                "max_diff": 8, "late_period": 4, "late_clock_sec": 600,
                "clock": "down"},
        "mlb": {"enabled": True, "espn": "baseball/mlb",
                "max_diff": 2, "late_period": 8,
                "clock": "none"},
        "nhl": {"enabled": True, "espn": "hockey/nhl",
                "max_diff": 1, "late_period": 3, "late_clock_sec": 600,
                "clock": "down"},
        "epl": {"enabled": True, "espn": "soccer/eng.1",
                "max_diff": 1, "late_period": 2, "late_clock_min": 80,
                "clock": "up"},
        "atp": {"enabled": True, "espn": "tennis/atp", "tennis": True,
                "max_diff": 2, "late_period": 3,
                "clock": "none"},
        "wta": {"enabled": True, "espn": "tennis/wta", "tennis": True,
                "max_diff": 2, "late_period": 3,
                "clock": "none"},
    },
}

# ---------------------------------------------------------------- config

def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    p = HERE / "config.json"
    if p.exists():
        user = json.loads(p.read_text())
        cfg.update({k: v for k, v in user.items() if k != "sports"})
        for sport, rules in user.get("sports", {}).items():
            if sport in cfg["sports"]:
                cfg["sports"][sport].update(rules)
            else:
                cfg["sports"][sport] = rules
    if os.environ.get("LIVE_MODE", "").lower() == "true":
        cfg["live_mode"] = True
    return cfg


# ---------------------------------------------------------------- logging

_log_lines = []

def log(msg):
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    _log_lines.append(line)


# ---------------------------------------------------------------- state
# Persisted between runs (state.json in repo root): daily bet/P&L caps
# plus paper-mode simulated positions so the dashboard has something
# real to show. Counters reset on a new day (ET).

ET = ZoneInfo("America/New_York")
MAX_DAILY_LOSS = 2.50


def state_path():
    return Path(os.environ.get("STATE_PATH", HERE / "state.json"))


def today_et():
    return datetime.now(ET).strftime("%Y-%m-%d")


def now_et_str():
    return datetime.now(ET).strftime("%Y-%m-%d %H:%M ET")


def load_state():
    # Daily counters reset each day; carried state survives midnight so
    # a position bought day D that does not close day D is not
    # forgotten (pre-fix, live_history was wiped and orphaned
    # positions were never settled in the books).
    blank = {"date": today_et(), "bets": 0, "bounce_bets": 0, "realized": 0.0,
             "paper_positions": [], "paper_history": [],
             "live_history": [], "settled_pending": {}}
    carried_keys = ("live_history", "paper_positions", "cooldowns",
                    "px_hist", "pending_fill_check", "balance",
                    "pending_credit", "unsettled_funds", "balance_total",
                    "balance_updated")
    p = state_path()
    if p.exists():
        try:
            st = json.loads(p.read_text())
            if st.get("date") == today_et():
                for k, v in blank.items():
                    st.setdefault(k, v)
                return st
            # new day: reset only the daily counters, carry the rest
            carried = {k: st.get(k) for k in carried_keys
                       if st.get(k) is not None}
            out = dict(blank)
            out.update(carried)
            # live_history is append-only: open AND closed entries carry
            if "live_history" not in carried:
                out["live_history"] = []
            return out
        except Exception as e:
            log(f"  state load failed: {e}")
    return blank


def save_state(st):
    try:
        state_path().write_text(json.dumps(st, indent=1))
    except Exception as e:
        log(f"  state save failed: {e}")


def taker_fee(price, qty, cfg):
    """Polymarket US taker fee for a paper trade: coeff × p × (1-p)
    per share. Paper P&L must be net of this or it overstates the
    strategy by ~9% of stake at underdog prices."""
    coeff = cfg.get("fee_coefficient", 0.11)
    p = min(1.0, max(0.0, price))
    return round(coeff * p * (1.0 - p) * qty, 4)


def paper_bid(q, side):
    """Current exit price of the side we hold (paper), or None when
    there is no usable quote. An empty/one-sided book reads 0 on the
    missing side; that must mean "no quote", never a price. Pre-fix,
    short bid = 1 - long_ask read 1.0 on an empty book and printed
    fake 0.99 take-profits (Dec 2026 CLV analysis, bug 2)."""
    if side == "long":
        bid = q.get("long_bid") or 0
        return bid if 0 < bid < 1 else None
    # short side ~= 1 - long ask (binary market)
    ask = q.get("long_ask") or 0
    if not (0 < ask < 1):
        return None
    return 1.0 - ask


def side_settlement_px(q, side):
    """Settlement/exit value of the side we hold, from bbo currentPx.
    currentPx is the LONG side's price; crediting it to a short
    position inverts wins and losses (Dec 2026 CLV analysis, bug 1:
    20 of 24 short settled trades recorded as ~0.99 wins for teams
    that lost). Returns None when currentPx is absent."""
    px = q.get("current_px")
    if px is None:
        return None
    px = min(1.0, max(0.0, px))
    return px if side == "long" else 1.0 - px


def manage_paper_positions(client, cfg, state, actions):
    still_open = []
    for pos in state["paper_positions"]:
        try:
            q = quotes(client, pos["market"])
        except Exception as e:
            log(f"  paper {pos['team']}: quote error ({e}), holding")
            still_open.append(pos)
            continue
        bid = paper_bid(q, pos["side"])
        closed_px, reason, unverified = None, None, False
        if q.get("state") and q["state"] != "MARKET_STATE_OPEN":
            # currentPx is the long side's price: convert to the side
            # held before booking anything (bug 1 fix).
            closed_px = side_settlement_px(q, pos["side"])
            if closed_px is None:
                # No current price: fall back to the held side's bid
                # only if a real two-sided quote exists. Empty book
                # (no current price, no bid) means there is no market
                # price to exit at; close unverified with no P&L
                # instead of inventing a win or a loss.
                if bid is None:
                    reason, unverified = "settled_unverified", True
                else:
                    closed_px = bid
            if not unverified:
                reason = "settled"
        elif bid is None:
            # Open market but empty/one-sided book: no quote, so no
            # take-profit or stop-loss may trigger. Hold (fail closed).
            log(f"  paper {pos['team']}: no usable quote, holding")
            still_open.append(pos)
            continue
        elif bid >= pos["tp"]:
            closed_px, reason = pos["tp"], "take-profit"
        elif bid <= pos["sl"]:
            closed_px, reason = bid, "stop-loss"
        if closed_px is None and not unverified:
            pos["last_bid"] = round(bid, 4)
            still_open.append(pos)
            continue
        if unverified:
            # No market price existed to exit at: close the slot with
            # no P&L. Understating paper P&L is acceptable; inventing
            # a win from a game result is what misled the Nov 22 read.
            state["paper_history"].append({**pos, "closed": now_et_str(),
                                          "exit": None, "pnl": None,
                                          "reason": reason})
            actions.append({"type": "paper_close", "team": pos["team"],
                            "reason": reason, "pnl": None})
            log(f"  PAPER CLOSE {pos['team']} ({reason}) no pnl recorded")
            continue
        gross = round((closed_px - pos["entry"]) * pos["qty"], 4)
        entry_fee = pos.get("entry_fee") or 0.0
        exit_fee = taker_fee(closed_px, pos["qty"], cfg)
        pnl = round(gross - entry_fee - exit_fee, 4)
        state["realized"] = round(state["realized"] + pnl, 4)
        state["paper_history"].append({**pos, "closed": now_et_str(),
                                      "exit": round(closed_px, 4),
                                      "gross_pnl": gross,
                                      "entry_fee": entry_fee,
                                      "exit_fee": exit_fee,
                                      "pnl": pnl, "reason": reason})
        if reason == "stop-loss":
            cds = state.setdefault("cooldowns", {})
            cds[pos["market"]] = time.time() + cfg["reentry_cooldown_min"] * 60
        actions.append({"type": "paper_close", "team": pos["team"],
                        "reason": reason, "pnl": pnl})
        log(f"  PAPER CLOSE {pos['team']} ({reason}) exit {closed_px:.4f} "
            f"pnl {pnl:+.4f}")
    state["paper_positions"] = still_open


# ---------------------------------------------------------------- client

def make_client(cfg):
    from polymarket_us import PolymarketUS
    key_id = os.environ.get("POLYMARKET_KEY_ID")
    secret = os.environ.get("POLYMARKET_SECRET_KEY")
    if cfg["live_mode"] and not (key_id and secret):
        raise RuntimeError("live_mode needs POLYMARKET_KEY_ID + POLYMARKET_SECRET_KEY env vars")
    return PolymarketUS(key_id=key_id, secret_key=secret)


# ---------------------------------------------------------------- ESPN

def _parse_clock(display_clock, clock_kind):
    """Return (sec_remaining | min_elapsed | None) depending on clock kind."""
    dc = (display_clock or "").strip()
    if clock_kind == "down" and ":" in dc:
        try:
            m, s = dc.split(":")
            return ("sec", int(m) * 60 + int(s))
        except (ValueError, TypeError):
            return (None, None)
    if clock_kind == "up":
        # soccer: "78'" or "45'+2'"
        num = "".join(ch for ch in dc.split("+")[0] if ch.isdigit())
        if num:
            return ("min", int(num))
    return (None, None)


def espn_games(sport_key, rules, dates=None):
    url = f"https://site.api.espn.com/apis/site/v2/sports/{rules['espn']}/scoreboard"
    if dates:
        url += f"?dates={dates}"
    try:
        r = httpx.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        log(f"ESPN {sport_key} fetch failed: {e}")
        return []
    games = []
    for ev in data.get("events", []):
        comp = ev["competitions"][0]
        st = comp["status"]["type"]
        teams = {}
        for t in comp["competitors"]:
            teams[t["homeAway"]] = {
                "abbr": t["team"].get("abbreviation", ""),
                "name": t["team"].get("displayName", ""),
                "short": t["team"].get("shortDisplayName", ""),
                "score": int(t.get("score") or 0),
            }
        kind, clock = _parse_clock(comp["status"].get("displayClock", ""),
                                  rules.get("clock"))
        games.append({
            "sport": sport_key,
            "away": teams.get("away", {}), "home": teams.get("home", {}),
            "live": st.get("name") == "STATUS_IN_PROGRESS",
            "over": bool(st.get("completed")),
            "period": comp["status"].get("period", 0),
            "clock_kind": kind, "clock": clock,
            "diff": abs(teams.get("away", {}).get("score", 0)
                        - teams.get("home", {}).get("score", 0)),
        })
    return games


def espn_tennis_games(sport_key, rules, dates=None):
    """Tennis scoreboard adapter (ATP/WTA, singles only).

    ESPN tennis nests matches one level deeper than team sports:
    leagues -> events (tournaments) -> groupings -> competitions (matches).
    Players carry per-set game scores in linescores[]; there is no clock.
    Output matches espn_games() shape so trigger logic is shared:
    period = current set number, diff = games difference in the current set.
    """
    url = f"https://site.api.espn.com/apis/site/v2/sports/{rules['espn']}/scoreboard"
    if dates:
        url += f"?dates={dates}"
    try:
        r = httpx.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        log(f"ESPN {sport_key} fetch failed: {e}")
        return []
    leagues = data.get("leagues", [])
    # NOTE: tennis "events" live at the TOP level of the feed, as a sibling
    # of "leagues" — leagues[0] holds only league metadata, no events.
    events = data.get("events", [])
    if not events and leagues:
        events = leagues[0].get("events", [])
    games = []
    for ev in events:
        for grp in ev.get("groupings", []):
            for comp in grp.get("competitions", []):
                comps = comp.get("competitors", [])
                if len(comps) != 2:
                    continue
                if any(c.get("type") != "athlete" for c in comps):
                    continue  # doubles: skip for now
                st = comp["status"]["type"]
                players = {}
                for c in comps:
                    ath = c.get("athlete", {}) or {}
                    name = ath.get("displayName", "")
                    abbr = name.split()[-1] if name else ""
                    lines = c.get("linescores", []) or []
                    sets_won = sum(1 for s in lines if s.get("winner"))
                    cur_games = 0
                    if lines:
                        try:
                            cur_games = int(lines[-1].get("value") or 0)
                        except (TypeError, ValueError):
                            cur_games = 0
                    ha = c.get("homeAway") or ("home" if c.get("order") == 1
                                               else "away")
                    players[ha] = {"abbr": abbr, "name": name,
                                   "score": sets_won,
                                   "_games": cur_games, "_sets": len(lines)}
                away = players.get("away", {})
                home = players.get("home", {})
                period = max(away.get("_sets", 0), home.get("_sets", 0),
                             comp["status"].get("period", 0) or 0)
                games.append({
                    "sport": sport_key,
                    "away": {"abbr": away.get("abbr", ""),
                             "name": away.get("name", ""),
                             "score": away.get("score", 0)},
                    "home": {"abbr": home.get("abbr", ""),
                             "name": home.get("name", ""),
                             "score": home.get("score", 0)},
                    "live": st.get("name") == "STATUS_IN_PROGRESS",
                    "over": bool(st.get("completed")),
                    "period": period,
                    "clock_kind": None, "clock": None,
                    "diff": abs(away.get("_games", 0) - home.get("_games", 0)),
                })
    return games


# NOTE: the ESPN game-result settlement path was deleted here
# (2026-11-30 honesty fix). ESPN remains the trigger source for
# finding live games, but a game result must NEVER supply a P&L
# number: settlement P&L is booked only from a Polymarket-side
# confirmation (settlement endpoint / live bid), or not at all.

def is_trigger(game, rules):
    """Close + late?"""
    if not game["live"] or game["over"]:
        return False
    if game["diff"] > rules["max_diff"]:
        return False
    if game["period"] < rules["late_period"]:
        return False
    ck = rules.get("clock")
    if ck == "down":
        return game["clock"] is not None and game["clock"] <= rules["late_clock_sec"]
    if ck == "up":
        return game["clock"] is not None and game["clock"] >= rules["late_clock_min"]
    return True  # "none" (MLB): inning is enough


def is_bounce_trigger(game, rules):
    """Early + extreme: live game NOT in the close-and-late window."""
    if not game["live"] or game["over"]:
        return False
    if is_trigger(game, rules):
        return False  # close-and-late belongs to the main mode
    return True


# ---------------------------------------------------------------- Polymarket: public

_market_cache = {}

def find_market(client, game):
    key = f"{game['away'].get('name')}|{game['home'].get('name')}"
    if key in _market_cache:
        return _market_cache[key]
    a, h = game["away"], game["home"]
    query = f"{a.get('abbr', '')} {h.get('abbr', '')}".strip()
    try:
        res = client.search.query({"query": query})
    except Exception as e:
        log(f"  market search failed: {e}")
        return None
    needles = {a.get("name", "").lower(), a.get("abbr", "").lower(),
               h.get("name", "").lower(), h.get("abbr", "").lower()} - {""}
    for ev in res.get("events", []):
        title = ev.get("title", "").lower()
        if sum(1 for n in needles if n in title) >= 2:
            for m in ev.get("markets", []):
                if len(m.get("marketSides", [])) >= 2:
                    out = {"event_slug": ev["slug"], "market_slug": m["slug"]}
                    _market_cache[key] = out
                    return out
    return None


def side_info(client, market_slug):
    m = client.markets.retrieve_by_slug(market_slug)["market"]
    out = {"tick": m.get("orderPriceMinTickSize", 0.0025),
           "min_qty": m.get("minimumTradeQty", 0.01)}
    for s in m.get("marketSides", []):
        out["long" if s.get("long") else "short"] = {
            "desc": s.get("description"), "price": float(s.get("price") or 0),
            "team_id": s.get("teamId"),
        }
    return out


def quotes(client, market_slug):
    bbo = client.markets.bbo(market_slug)["marketData"]
    def px(d, k):
        try:
            return float((d.get(k) or {}).get("value") or 0)
        except (TypeError, ValueError):
            return 0.0
    # currentPx absent (None) is different from currentPx = 0 (long
    # side settled worthless): keep them distinct so settlement can
    # book a real 0 instead of falling through to unverified.
    raw_current = (bbo.get("currentPx") or {}).get("value")
    try:
        current_px = float(raw_current) if raw_current is not None else None
    except (TypeError, ValueError):
        current_px = None
    return {
        "long_ask": px(bbo, "longQuote") or px(bbo, "bestAsk"),
        "short_ask": px(bbo, "shortQuote"),
        "long_bid": px(bbo, "bestBid"),
        "state": bbo.get("state"),
        "current_px": current_px,
    }


# ---------------------------------------------------------------- Polymarket: authenticated

def get_positions(client):
    """slug -> {qty, avg_px, cash_value, team_id, outcome}"""
    out = {}
    try:
        resp = client.portfolio.positions()
    except Exception as e:
        log(f"  positions read failed: {e}")
        return None
    for key, p in (resp.get("positions") or {}).items():
        meta = p.get("marketMetadata") or {}
        slug = meta.get("slug") or key
        try:
            qty = float(p.get("netPositionDecimal") or p.get("netPosition") or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty <= 0:
            continue
        avg = p.get("avgPx") or {}
        cash = p.get("cashValue") or {}
        out[slug] = {
            "qty": qty,
            "avg_px": float(avg.get("value") or 0),
            "cash_value": float(cash.get("value") or 0),
            "team_id": (meta.get("team") or {}).get("id") or meta.get("teamId"),
            "outcome": meta.get("outcome"),
            "title": meta.get("title"),
        }
    return out


def get_balance(client):
    """Account balances (USD) via the account API, or None if they
    cannot be read. Returns a dict:
      current -- cash on hand (currentBalance)
      pending_credit -- settled winnings not yet credited to cash
      unsettled -- funds in markets that have not resolved yet
      total -- current + pending_credit: the money that is, or soon
        will be, available to trade. Unsettled funds are at risk in
        open markets, so they are tracked separately and NOT counted
        in total.
    Informational only -- a failed read never blocks the pass; the
    last known values stay in state."""
    try:
        resp = client.account.balances()
    except Exception as e:
        log(f"  balance read failed: {e}")
        return None
    for b in resp.get("balances") or []:
        if (b.get("currency") or "").upper() in ("USD", "USDC"):
            try:
                raw_current = b.get("currentBalance")
                if raw_current is None:
                    return None
                current = round(float(raw_current), 4)
                pending = round(float(b.get("pendingCredit") or 0), 4)
                unsettled = round(float(b.get("unsettledFunds") or 0), 4)
            except (TypeError, ValueError):
                return None
            return {
                "current": current,
                "pending_credit": pending,
                "unsettled": unsettled,
                "total": round(current + pending, 4),
            }
    return None


def open_sell_exists(client, market_slug):
    try:
        try:
            orders = client.orders.list({"marketSlug": market_slug})
        except TypeError:
            orders = client.orders.list()
    except Exception as e:
        log(f"  open-orders read failed: {e}")
        return None
    items = orders.get("orders", orders) if isinstance(orders, dict) else orders
    for o in items or []:
        if not isinstance(o, dict):
            continue
        if o.get("marketSlug", market_slug) != market_slug:
            continue
        if o.get("side") == "ORDER_SIDE_SELL" and o.get("state") in (
                "ORDER_STATE_NEW", "ORDER_STATE_PENDING_NEW",
                "ORDER_STATE_PARTIALLY_FILLED"):
            return True
    return False


def has_open_order(client, market_slug):
    """True if any open (unfilled) order exists on this market, False if
    none, None if the read failed. Used before a live buy: a resting buy
    order is not a filled position, so the positions check alone cannot
    see it -- without this, every pass re-buys the same market while the
    trigger holds."""
    try:
        try:
            orders = client.orders.list({"marketSlug": market_slug})
        except TypeError:
            orders = client.orders.list()
    except Exception as e:
        log(f"  open-orders read failed: {e}")
        return None
    items = orders.get("orders", orders) if isinstance(orders, dict) else orders
    for o in items or []:
        if not isinstance(o, dict):
            continue
        if o.get("marketSlug", market_slug) != market_slug:
            continue
        if o.get("state") in ("ORDER_STATE_NEW", "ORDER_STATE_PENDING_NEW",
                              "ORDER_STATE_PARTIALLY_FILLED"):
            return True
    return False


def resolve_side(client, market_slug, pos):
    """Which side ('long'/'short') a position is on, via teamId/outcome."""
    info = side_info(client, market_slug)
    if pos.get("team_id"):
        for side in ("long", "short"):
            if info.get(side, {}).get("team_id") == pos["team_id"]:
                return side
    oc = (pos.get("outcome") or "").lower()
    if oc:
        for side in ("long", "short"):
            if (info.get(side, {}).get("desc") or "").lower() == oc:
                return side
    return None


def place_buy(client, cfg, market_slug, side, ask, errors=None):
    qty = round(cfg["stake_usd"] / ask, 4)
    intent = "ORDER_INTENT_BUY_LONG" if side == "long" else "ORDER_INTENT_BUY_SHORT"
    params = {"marketSlug": market_slug, "intent": intent,
              "type": "ORDER_TYPE_LIMIT",
              "price": {"value": f"{ask:.4f}", "currency": "USD"},
              "quantity": qty, "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL"}
    try:
        prev = client.orders.preview({"request": params})
        log(f"  preview ok: {str(prev)[:160]}")
    except Exception as e:
        log(f"  preview failed, skipping buy: {e}")
        if errors is not None:
            errors.append({"market": market_slug, "side": side, "ask": ask,
                           "stage": "preview", "error": str(e)[:300],
                           "time": now_et_str()})
        return None
    try:
        order = client.orders.create(params)
    except Exception as e:
        log(f"  order create failed, skipping buy: {e}")
        if errors is not None:
            errors.append({"market": market_slug, "side": side, "ask": ask,
                           "stage": "create", "error": str(e)[:300],
                           "time": now_et_str()})
        return None
    log(f"  LIVE BUY {qty} @ {ask:.4f} ({side}) id={order.get('id')}")
    return {"id": order.get("id"), "qty": qty, "price": ask}


def cancel_buy_order(client, market_slug, order_id):
    """Cancel a resting buy order so it cannot fill later unseen.
    Best-effort: try the single-order cancel, fall back to cancel-all
    for the market. Never raises."""
    try:
        client.orders.cancel(order_id, {"marketSlug": market_slug})
        return True
    except Exception as e:
        log(f"  cancel order {order_id} failed ({e}); trying cancel-all")
    try:
        client.orders.cancel_all({"marketSlug": market_slug})
        return True
    except Exception as e:
        log(f"  cancel-all for {market_slug} failed: {e}")
        return False


def verify_buy_fill(client, market_slug, order_id, qty, polls=4,
                    interval_s=10):
    """Poll an order until its fill state is known. Returns a dict:
      status -- "filled" | "partial" | "unfilled" | "error"
      price  -- fill price from avgPx (filled / partial only)
      qty    -- filled quantity (filled / partial only)
    A GTC limit at the ask usually fills at once or not at all, so a
    few polls over ~40s is enough; the pass never spins for minutes.
    Fail closed: on any API error the status is "error" and the caller
    must NOT record an open position."""
    last = None
    for attempt in range(polls):
        try:
            resp = client.orders.retrieve(order_id)
            order = (resp or {}).get("order", {}) if isinstance(resp, dict) else {}
        except Exception as e:
            log(f"  buy fill check failed for {order_id}: {e}")
            return {"status": "error", "order_id": order_id}
        st = order.get("state")
        leaves = order.get("leavesQuantity")
        filled_qty = None
        try:
            if order.get("cumQuantity") is not None:
                filled_qty = float(order.get("cumQuantity"))
            elif order.get("quantity") is not None and leaves is not None:
                filled_qty = float(order.get("quantity")) - float(leaves)
        except (TypeError, ValueError):
            filled_qty = None
        avg = order.get("avgPx") or {}
        try:
            fill_px = float(avg.get("value") or 0) or None
        except (TypeError, ValueError):
            fill_px = None
        if st == "ORDER_STATE_FILLED" or (
                st == "ORDER_STATE_PARTIALLY_FILLED" and not leaves):
            return {"status": "filled", "order_id": order_id,
                    "price": fill_px, "qty": filled_qty or qty}
        if st == "ORDER_STATE_PARTIALLY_FILLED" and leaves:
            # Partial fill with quantity still resting: record only
            # what filled, cancel the remainder.
            cancel_buy_order(client, market_slug, order_id)
            return {"status": "partial", "order_id": order_id,
                    "price": fill_px, "qty": filled_qty or qty}
        if st in ("ORDER_STATE_NEW", "ORDER_STATE_PENDING_NEW"):
            last = st
            if attempt + 1 < polls:
                time.sleep(interval_s)
            continue
        # Cancelled / rejected / anything else: not filled.
        return {"status": "unfilled", "order_id": order_id}
    # Still NEW after all polls: treat as unfilled and cancel the
    # resting order so it cannot fill later unseen.
    log(f"  buy order {order_id} still {last} after {polls} polls; cancelling")
    cancel_buy_order(client, market_slug, order_id)
    return {"status": "unfilled", "order_id": order_id}


def resolve_pending_fills(client, cfg, state, actions):
    """Resolve buy orders whose fill check failed on an earlier pass.
    Filled -> open the position (and rest a TP for main mode);
    unfilled -> record it and move on; still failing -> keep pending
    for the next pass."""
    pending = state.get("pending_fill_check") or {}
    if not pending:
        return
    for slug, ctx in list(pending.items()):
        if not isinstance(ctx, dict):
            pending.pop(slug, None)
            continue
        order_id = ctx.get("order_id")
        if not order_id:
            pending.pop(slug, None)
            continue
        fill = verify_buy_fill(client, slug, order_id,
                               ctx.get("qty") or 0, polls=1, interval_s=0)
        if fill["status"] == "error":
            log(f"  fill check still failing for {slug}; keeping pending")
            continue
        pending.pop(slug, None)
        if fill["status"] == "unfilled":
            log(f"  UNFILLED {slug} order {order_id} (resolved late); "
                "no position recorded")
            state["live_history"].append({
                "market": slug, "unfilled": now_et_str(),
                "order_id": order_id, "side": ctx.get("side"),
                "team": ctx.get("team"), "mode": ctx.get("mode")})
            continue
        entry_px = fill.get("price") or ctx.get("ask")
        fill_qty = fill.get("qty") or ctx.get("qty")
        if entry_px is None or fill_qty is None:
            continue
        mode = ctx.get("mode") or "main"
        state["live_history"].append({
            "market": slug, "opened": now_et_str(),
            "side": ctx.get("side"), "team": ctx.get("team"),
            "entry": entry_px, "qty": fill_qty, "mode": mode,
            "buy_order_id": order_id, "fill_status": "filled"})
        state["bets"] += 1
        if mode == "bounce":
            state["bounce_bets"] = state.get("bounce_bets", 0) + 1
        actions.append({"type": "buy", "market": slug, "side": ctx.get("side"),
                        "team": ctx.get("team"), "qty": fill_qty,
                        "stake": round(entry_px * fill_qty, 4),
                        "mode": mode, "resolved_late": True})
        log(f"  LATE FILL {slug}: {fill_qty} @ {entry_px:.4f} "
            "(buy recorded on a later pass)")
        if mode == "main":
            try:
                ensure_take_profit(client, cfg, slug, ctx.get("side"),
                                   entry_px, fill_qty, state)
            except Exception as e:
                log(f"  TP placement failed: {e} (will retry next run)")


def tp_target_for(cfg, entry):
    """Resting take-profit price for a main entry (2-decimal markets)."""
    return min(round(entry * cfg["take_profit_mult"], 2), 0.99)


def note_tp_order(state, slug, order_id, target):
    """Record the resting take-profit order on the position's open entry
    so a later pass can check whether it filled. Without this, a filled
    TP is invisible: the position leaves the portfolio, the manage loop
    never sees it, and the settled branch later records a phantom
    settlement for a position that already exited at a profit."""
    for h in reversed(state.get("live_history", [])):
        if h.get("market") == slug and "opened" in h:
            h["tp_order_id"] = order_id
            h["tp_target"] = target
            return


def ensure_take_profit(client, cfg, market_slug, side, entry_px, qty,
                       state=None):
    # markets allow 2-decimal prices only (0.975 was rejected); round the
    # target to cents so the TP order is accepted.
    target = tp_target_for(cfg, entry_px)
    exists = open_sell_exists(client, market_slug)
    if exists is None:
        log("  cannot verify open orders; skipping TP placement this run")
        return None
    if exists:
        return None
    intent = "ORDER_INTENT_SELL_LONG" if side == "long" else "ORDER_INTENT_SELL_SHORT"
    order = client.orders.create({
        "marketSlug": market_slug, "intent": intent,
        "type": "ORDER_TYPE_LIMIT",
        "price": {"value": f"{target:.4f}", "currency": "USD"},
        "quantity": qty, "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL"})
    log(f"  take-profit resting: sell {qty} @ {target:.4f} id={order.get('id')}")
    if state is not None and order.get("id"):
        note_tp_order(state, market_slug, order.get("id"), target)
    return order.get("id")


def check_tp_fills(client, cfg, state, actions):
    """Record take-profit closes for main positions whose resting TP
    order filled. Runs after the manage loop (which only sees positions
    still in the portfolio) and before the settled branch, so a filled
    TP is banked before the market resolves and the settled branch can
    no longer mis-record it as a settlement. Bounce has no TP order, so
    it is skipped. A failed order read is fail-soft: no close, no crash,
    and the settled branch keeps its existing behaviour."""
    opened = {}
    for h in state.get("live_history", []):
        if "opened" in h and h.get("mode") != "bounce":
            opened[h["market"]] = h
    for slug, entry_h in opened.items():
        # latest entry must be an open buy (a market bought, closed, then
        # re-bought after the cooldown is open again, not closed)
        if live_is_open(state, slug) is not True:
            continue
        tp_id = entry_h.get("tp_order_id")
        if not tp_id:
            continue
        side = entry_h.get("side")
        entry = entry_h.get("entry")
        qty = entry_h.get("qty")
        if side is None or entry is None or qty is None:
            continue
        target = entry_h.get("tp_target")
        if target is None:
            target = tp_target_for(cfg, entry)
        try:
            resp = client.orders.retrieve(tp_id)
            order = (resp or {}).get("order", {}) if isinstance(resp, dict) else {}
        except Exception as e:
            log(f"  TP order check failed for {slug}: {e}")
            continue
        st = order.get("state")
        filled = st == "ORDER_STATE_FILLED" or (
            st == "ORDER_STATE_PARTIALLY_FILLED"
            and not order.get("leavesQuantity"))
        if not filled:
            continue
        exit_px = None
        avg = order.get("avgPx") or {}
        try:
            exit_px = float(avg.get("value") or 0) or None
        except (TypeError, ValueError):
            exit_px = None
        if not exit_px:
            exit_px = target
        pnl = round((exit_px - entry) * qty, 4)
        state["realized"] = round(state["realized"] + pnl, 4)
        state["live_history"].append({"market": slug,
                                      "closed": now_et_str(),
                                      "pnl": pnl, "reason": "take-profit"})
        actions.append({"type": "take_profit", "market": slug, "pnl": pnl})
        log(f"  TAKE-PROFIT {slug} exit {exit_px:.4f} pnl {pnl:+.4f}")


def live_is_open(state, slug):
    """True if the bot's latest live_history entry for this market is an
    open buy, False if it is a close, None if the bot has no record of it
    (e.g. bought on a previous day -- manage normally). An "unfilled"
    record is not a position, so it is skipped while scanning."""
    for h in reversed(state.get("live_history", [])):
        if h.get("market") == slug:
            if "unfilled" in h:
                continue
            return "opened" in h
    return None


def live_mode_of(state, slug):
    """Mode ('main'/'bounce') of the most recent live buy of this market,
    or None if the bot has no record of buying it."""
    for h in reversed(state.get("live_history", [])):
        if h.get("market") == slug and "opened" in h:
            return h.get("mode")
    return None


# ---------------------------------------------------------------- one pass

def run_pass():
    global _log_lines
    _log_lines = []
    t0 = time.time()
    cfg = load_config()
    paper = not cfg["live_mode"]
    actions = []
    errors = []
    log(f"pass starting in {'PAPER (dry run)' if paper else 'LIVE'} mode")

    client = make_client(cfg)

    # public reachability check (works without keys)
    try:
        n = len(client.sports.list().get("sports", []))
        log(f"Polymarket US reachable ({n} sports)")
    except Exception as e:
        return {"ok": False, "error": f"Polymarket unreachable: {e}",
                "log": _log_lines}

    state = load_state()
    positions = {} if paper else get_positions(client)
    if positions is None:
        return {"ok": False, "error": "could not read positions; fail-closed",
                "log": _log_lines,
                "daily": {"date": state["date"], "bets": state["bets"],
                          "realized": state["realized"]}}

    # 1) manage existing positions
    if paper:
        manage_paper_positions(client, cfg, state, actions)
    else:
        for slug, pos in positions.items():
            if pos["qty"] <= 0 or pos["avg_px"] <= 0:
                continue
            # already closed today (e.g. stop-loss) but still showing in the
            # portfolio read: don't close it again or double-count the loss
            if live_is_open(state, slug) is False:
                log(f"  skipping {slug}: already closed today, stale read")
                continue
            side = resolve_side(client, slug, pos)
            entry = pos["avg_px"]
            # stop-loss on market value vs entry cost. The sale is
            # attempted FIRST: P&L is booked only after the close
            # succeeds, so a failed close never books a loss for a
            # position that is still held.
            if pos["cash_value"] and pos["cash_value"] < pos["qty"] * entry * cfg["stop_loss_mult"]:
                pnl = round(pos["cash_value"] - pos["qty"] * entry, 4)
                try:
                    client.orders.close_position({"marketSlug": slug})
                except Exception as e:
                    log(f"  STOP-LOSS close failed for {slug} ({e}); "
                        "cancelling open orders, keeping position open")
                    try:
                        client.orders.cancel_all({"marketSlug": slug})
                    except Exception as e2:
                        log(f"  cancel failed: {e2}")
                    continue
                state["realized"] = round(state["realized"] + pnl, 4)
                state["live_history"].append({"market": slug,
                                              "closed": now_et_str(),
                                              "pnl": pnl, "reason": "stop-loss"})
                actions.append({"type": "stop_loss", "market": slug, "pnl": pnl})
                log(f"  STOP-LOSS closing {slug} (pnl {pnl:+.4f})")
                cds = state.setdefault("cooldowns", {})
                cds[slug] = time.time() + cfg["reentry_cooldown_min"] * 60
                continue
            # make sure a take-profit is resting (main only -- bounce rides
            # to settlement and exits only on the stop-loss, so no TP order)
            if side and live_mode_of(state, slug) != "bounce":
                try:
                    ensure_take_profit(client, cfg, slug, side, entry,
                                       pos["qty"], state)
                except Exception as e:
                    log(f"  TP ensure failed for {slug}: {e}")

    # take-profit fills: a filled TP leaves the portfolio, so the manage
    # loop above never sees it. Bank it here, before the settled branch
    # below can mis-record it as a settlement (Ducks, Nov 24).
    if not paper:
        check_tp_fills(client, cfg, state, actions)
        # buy fills left pending by an earlier failed check
        resolve_pending_fills(client, cfg, state, actions)

    # reserve: worst-case additional loss if every open position exits
    # at its stop. The loss cap is checked against realized MINUS this
    # reserve, so the day cannot overshoot the cap (modulo gap slippage,
    # where a price jumps straight through the stop).
    open_reserves = []
    if paper:
        open_reserves = [max(0.0, p["qty"] * (p["entry"] - p["sl"]))
                         for p in state["paper_positions"]]
    else:
        open_reserves = [max(0.0, pos["qty"] * pos["avg_px"] * (1 - cfg["stop_loss_mult"]))
                         for pos in positions.values()]

    def loss_ok(extra_reserve=0.0):
        return (state["realized"] - sum(open_reserves) - extra_reserve
                > -MAX_DAILY_LOSS)

    # daily guardrails: the loss cap governs. Count/open caps below are
    # backstops only (bug breaker / unrealized-exposure bound).
    can_bet = True
    if state["bets"] >= cfg["max_bets_per_day_total"]:
        log(f"  daily bet backstop reached ({cfg['max_bets_per_day_total']}); no new entries")
        can_bet = False
    if not loss_ok():
        log(f"  daily loss cap hit incl. open reserve "
            f"({state['realized']:+.2f} - {sum(open_reserves):.2f}); no new entries today")
        can_bet = False

    # 2) scan games for new entries
    # Live buys the bot itself recorded, still open (no close entry):
    # the portfolio read is flaky -- positions come back empty for hours --
    # so the bot's own history is the reliable "already holding" source.
    # History now carries across days, so a position bought yesterday
    # still counts as held here. A stop-lossed market leaves this set
    # (its close entry removes it), so re-entry after the cooldown
    # still works. A TP-filled market stays blocked for the day: the win
    # is banked, no re-stack on the same game.
    # This set also feeds the 5-open cap below (len(held_slugs)).
    closed_live = {h["market"] for h in state.get("live_history", [])
                   if "closed" in h}
    open_bought = {h["market"] for h in state.get("live_history", [])
                   if "opened" in h} - closed_live
    if not paper:
        # A live position that settled never gets a close entry (the bot
        # only records stop-losses), so it would clog the 5-open cap and
        # the re-buy guard. Check each held market: if it resolved,
        # record the settlement and free the slot. Settlement P&L is
        # booked ONLY from a Polymarket-side source -- the live bid
        # while the book is still up, or the market's own settlement
        # price. A game result is never a P&L number: when the payout
        # cannot be confirmed, the slot is freed as settled_unverified
        # with pnl None. Understating P&L is acceptable; overstating
        # it is what produced $20.13 of phantom wins in Nov 2026.
        opened_by_market = {}
        for h in state.get("live_history", []):
            if "opened" in h:
                opened_by_market[h["market"]] = h
        still_open = set()
        resolved_flags = {}
        for slug in open_bought:
            try:
                q = quotes(client, slug)
            except Exception as e:
                log(f"  {slug}: quote error ({e}), keeping held")
                still_open.add(slug)
                continue
            resolved_flags[slug] = bool(q.get("state")
                                        and q["state"] != "MARKET_STATE_OPEN")
            if not resolved_flags[slug]:
                still_open.add(slug)
                continue
            entry_h = opened_by_market.get(slug, {})
            side, entry, qty = (entry_h.get("side"), entry_h.get("entry"),
                                entry_h.get("qty"))
            if side is None or entry is None or qty is None:
                log(f"  {slug} resolved; freeing slot, no pnl recorded")
                continue
            # The buy must be a confirmed fill. Legacy entries from
            # before fill verification carry no buy_order_id: they can
            # never be confirmed, so they close unverified, never with
            # a number.
            if entry_h.get("fill_status") != "filled":
                buy_id = entry_h.get("buy_order_id")
                if not buy_id:
                    state["live_history"].append({
                        "market": slug, "closed": now_et_str(),
                        "pnl": None, "reason": "settled_unverified"})
                    actions.append({"type": "settled", "market": slug,
                                    "pnl": None,
                                    "reason": "settled_unverified"})
                    log(f"  {slug} resolved; buy fill never verified, "
                        "freeing slot, no pnl recorded")
                    continue
                fill = verify_buy_fill(client, slug, buy_id, qty,
                                       polls=1, interval_s=0)
                if fill["status"] != "filled":
                    cancel_buy_order(client, slug, buy_id)
                    state["live_history"].append({
                        "market": slug, "closed": now_et_str(),
                        "pnl": None, "reason": "unfilled"})
                    log(f"  {slug} resolved; buy never filled, "
                        "freeing slot, no pnl recorded")
                    continue
            book_live = q.get("long_ask", 0) > 0 or q.get("long_bid", 0) > 0
            if book_live:
                # Only book the bid exit if the position is still in
                # the real portfolio: a position that already left it
                # (TP filled and banked, or stop-lossed) must not be
                # settled a second time. If it is absent, hold the
                # slot -- the portfolio read is flaky, and a later
                # pass (or the reconciliation step for carried
                # positions) resolves it.
                if slug not in positions:
                    log(f"  {slug} resolved; not in portfolio read, "
                        "holding slot")
                    still_open.add(slug)
                    continue
                held_bid = paper_bid(q, side)
                if held_bid is None:
                    # Book looks live on one side but the held side
                    # has no usable quote: hold the slot, book nothing.
                    log(f"  {slug} resolved; no usable quote for held "
                        "side, holding slot")
                    still_open.add(slug)
                    continue
                exit_px = min(1.0, max(0.0, held_bid))
                pnl = round((exit_px - entry) * qty, 4)
                state["realized"] = round(state["realized"] + pnl, 4)
                state["live_history"].append({"market": slug,
                                              "closed": now_et_str(),
                                              "pnl": pnl, "reason": "settled"})
                actions.append({"type": "settled", "market": slug, "pnl": pnl})
                log(f"  SETTLED {slug} exit {exit_px:.4f} pnl {pnl:+.4f}")
            else:
                # Empty book: confirm the payout from Polymarket's own
                # settlement price (the long side's settlement value:
                # 1.0 if long won, 0.0 if it lost). Only an exact binary
                # value is trusted; anything else, or any failure,
                # closes unverified with no P&L. NOTE: this reading of
                # the settlement field comes from the client library's
                # types, not a live resolved market -- confirm it
                # against one real settlement before trusting a booked
                # number from this path.
                exit_px = None
                try:
                    stl = client.markets.settlement(slug)
                    raw = (stl or {}).get("settlement")
                    if raw in (0, 0.0, 1, 1.0):
                        s = float(raw)
                        exit_px = s if side == "long" else 1.0 - s
                except Exception as e:
                    log(f"  {slug} settlement read failed ({e})")
                if exit_px is None:
                    state["live_history"].append({
                        "market": slug, "closed": now_et_str(),
                        "pnl": None, "reason": "settled_unverified"})
                    actions.append({"type": "settled", "market": slug,
                                    "pnl": None,
                                    "reason": "settled_unverified"})
                    bal = get_balance(client)
                    log(f"  {slug} resolved, book empty; payout "
                        "unconfirmed, freeing slot, no pnl recorded"
                        + (f" (balance now: {bal})" if bal else ""))
                else:
                    pnl = round((exit_px - entry) * qty, 4)
                    state["realized"] = round(state["realized"] + pnl, 4)
                    state["live_history"].append({
                        "market": slug, "closed": now_et_str(),
                        "pnl": pnl, "reason": "settled"})
                    actions.append({"type": "settled", "market": slug,
                                    "pnl": pnl})
                    log(f"  SETTLED {slug} via Polymarket settlement "
                        f"exit {exit_px:.2f} pnl {pnl:+.4f}")
        # Reconcile carried positions against the real portfolio: an
        # open entry from a previous day, for a market that has
        # resolved, whose slug is absent from the portfolio and has no
        # open order (no resting buy, no resting TP) is stale -- mark
        # it orphaned_reconciled with pnl None instead of letting it
        # clog the 5-open cap forever. Same-day entries are never
        # reconciled, and neither are entries for markets that have
        # not resolved: the portfolio read is flaky, and a live
        # position may simply be mid-fill or mid-read.
        for slug in list(still_open):
            if not resolved_flags.get(slug):
                continue
            entry_h = opened_by_market.get(slug, {})
            opened = (entry_h.get("opened") or "")[:10]
            if not opened or opened == today_et():
                continue
            if slug in positions:
                continue
            open_order = has_open_order(client, slug)
            if open_order is not False:
                continue
            state["live_history"].append({
                "market": slug, "closed": now_et_str(),
                "pnl": None, "reason": "orphaned_reconciled"})
            actions.append({"type": "settled", "market": slug,
                            "pnl": None, "reason": "orphaned_reconciled"})
            log(f"  {slug}: carried position absent from portfolio "
                "with no open orders; marking orphaned_reconciled")
            still_open.discard(slug)
        open_bought = still_open
    held_slugs = (set(positions)
                  | {p["market"] for p in state["paper_positions"]}
                  | open_bought)
    for sport_key, rules in cfg["sports"].items():
        if not rules.get("enabled"):
            continue
        games = (espn_tennis_games(sport_key, rules) if rules.get("tennis")
                 else espn_games(sport_key, rules))
        for g in games:
            if not g["live"] or g["over"]:
                continue
            gid = f"{sport_key}:{g['away'].get('abbr')}@{g['home'].get('abbr')}"
            mode = None
            if is_trigger(g, rules):
                mode = "main"
            elif cfg["bounce"]["enabled"] and is_bounce_trigger(g, rules):
                mode = "bounce"
            log(f"{gid} Q{g['period']} diff={g['diff']} clock={g['clock']} mode={mode}")
            if not mode:
                continue
            # per-bet re-check: loss cap (incl. this bet's own reserve)
            # governs; total backstop and open-position cap are rails
            cand_reserve = (cfg["stake_usd"] if mode == "main"
                            else cfg["bounce"]["stake_usd"]) * (
                                1 - (cfg["stop_loss_mult"] if mode == "main"
                                     else cfg["bounce"]["stop_loss_mult"]))
            if (not can_bet
                    or not loss_ok(cand_reserve)
                    or state["bets"] >= cfg["max_bets_per_day_total"]
                    or len(held_slugs) >= cfg["max_open_positions"]):
                log(f"  daily limit reached, skipping")
                continue
            try:
                meta = find_market(client, g)
            except Exception as e:
                log(f"  market lookup error: {e}")
                continue
            if not meta:
                log(f"  no Polymarket market for {gid}")
                continue
            if meta["market_slug"] in held_slugs:
                log("  already holding this game, skipping")
                continue
            if not paper:
                # live only: a resting buy order is not a filled position,
                # so check open orders too -- otherwise every pass re-buys
                # the same market while the trigger holds.
                open_order = has_open_order(client, meta["market_slug"])
                if open_order is None:
                    log("  cannot verify open orders; skipping buy this run")
                    continue
                if open_order:
                    log("  already have an open order on this game, skipping")
                    continue
            cd_until = (state.get("cooldowns") or {}).get(meta["market_slug"], 0)
            if time.time() < cd_until:
                log("  in stop-loss cooldown, skipping")
                continue
            try:
                info = side_info(client, meta["market_slug"])
                q = quotes(client, meta["market_slug"])
            except Exception as e:
                log(f"  market data error: {e}")
                continue
            dog = "long" if info["long"]["price"] < info["short"]["price"] else "short"
            ask = q["long_ask"] if dog == "long" else q["short_ask"]
            desc = info[dog]["desc"]
            log(f"  underdog: {desc} ask {ask:.4f}")
            bcfg = cfg if mode == "main" else cfg["bounce"]
            if not (bcfg["min_buy_price"] <= ask <= bcfg["max_buy_price"]) or ask <= 0:
                log(f"  ask outside {mode} buy window, skipping")
                continue
            # spread filter: positions exit at the bid, so a wide spread
            # means starting deep underwater -> instant stop-outs
            exit_bid = paper_bid(q, dog)
            if exit_bid is None or exit_bid < cfg["min_bid_ask_ratio"] * ask:
                log(f"  spread too wide (bid {exit_bid} vs ask {ask:.4f}), skipping")
                continue
            # waterfall filter: don't buy into a collapsing price
            now_ts = time.time()
            pxh = [(t, p) for t, p in (state.get("px_hist") or {}).get(meta["market_slug"], [])
                   if now_ts - t <= cfg["waterfall_window_sec"]]
            if pxh and ask < cfg["waterfall_drop_mult"] * max(p for _, p in pxh):
                log(f"  price waterfalling ({max(p for _, p in pxh):.4f} -> {ask:.4f}), skipping")
                pxh.append((now_ts, ask))
                state.setdefault("px_hist", {})[meta["market_slug"]] = pxh
                continue
            pxh.append((now_ts, ask))
            state.setdefault("px_hist", {})[meta["market_slug"]] = pxh
            qty = round(bcfg["stake_usd"] / ask, 4)
            if qty < info.get("min_qty", 0):
                log(f"  qty {qty} below market minimum, skipping")
                continue
            action = {"type": "buy", "game": gid, "market": meta["market_slug"],
                      "side": dog, "team": desc, "ask": round(ask, 4),
                      "qty": qty, "stake": bcfg["stake_usd"], "mode": mode}
            actions.append(action)
            if paper:
                # bounce rides to settlement: TP at 99c, so paper only exits
                # on the stop-loss (or settlement) -- same as live
                tp = 0.99 if mode == "bounce" else min(
                    round(ask * bcfg["take_profit_mult"], 4), 0.99)
                sl = round(ask * bcfg["stop_loss_mult"], 4)
                state["paper_positions"].append({
                    "market": meta["market_slug"], "game": gid, "side": dog,
                    "team": desc, "entry": round(ask, 4), "qty": qty,
                    "entry_fee": taker_fee(ask, qty, cfg),
                    "tp": tp, "sl": sl, "opened": now_et_str(),
                    "mode": mode, "last_bid": round(ask, 4)})
                state["bets"] += 1
                if mode == "bounce":
                    state["bounce_bets"] = state.get("bounce_bets", 0) + 1
                held_slugs.add(meta["market_slug"])
                open_reserves.append(qty * ask * (1 - bcfg["stop_loss_mult"]))
                log(f"  PAPER BUY [{mode}] {qty} {desc} @ {ask:.4f} "
                    f"(${(qty*ask):.2f}), TP @ {tp:.4f}, SL @ {sl:.4f}")
            else:
                buy = place_buy(client, bcfg, meta["market_slug"], dog, ask,
                                errors)
                if buy:
                    # The order existing is not a fill: verify it before
                    # recording any open position. Unfilled -> no open
                    # entry, no bet counted. Failed check -> fail closed
                    # and leave it pending for the next pass.
                    fill = verify_buy_fill(client, meta["market_slug"],
                                           buy["id"], buy["qty"])
                    if fill["status"] == "error":
                        state.setdefault("pending_fill_check", {})[
                            meta["market_slug"]] = {
                                "order_id": buy["id"], "side": dog,
                                "team": desc, "mode": mode,
                                "ask": ask, "qty": buy["qty"]}
                        log(f"  fill check failed for {meta['market_slug']}; "
                            "skipping buy this pass")
                        continue
                    if fill["status"] == "unfilled":
                        log(f"  UNFILLED {meta['market_slug']} "
                            f"order {buy['id']}; no position recorded")
                        state["live_history"].append({
                            "market": meta["market_slug"],
                            "unfilled": now_et_str(),
                            "order_id": buy["id"], "side": dog,
                            "team": desc, "mode": mode})
                        continue
                    # filled or partial: only the filled quantity is
                    # held, at the fill price (not the requested ask).
                    entry_px = fill.get("price") or buy["price"]
                    fill_qty = fill.get("qty") or buy["qty"]
                    if fill["status"] == "partial":
                        log(f"  PARTIAL FILL {meta['market_slug']}: "
                            f"{fill_qty} @ {entry_px:.4f} "
                            f"(of {buy['qty']} requested)")
                    held_slugs.add(meta["market_slug"])
                    open_reserves.append(fill_qty * entry_px
                                         * (1 - bcfg["stop_loss_mult"]))
                    state["bets"] += 1
                    if mode == "bounce":
                        state["bounce_bets"] = state.get("bounce_bets", 0) + 1
                    state["live_history"].append({
                        "market": meta["market_slug"], "opened": now_et_str(),
                        "side": dog, "team": desc, "entry": entry_px,
                        "qty": fill_qty, "mode": mode,
                        "buy_order_id": buy["id"], "fill_status": "filled"})
                    # bounce rides to settlement: no take-profit order, the
                    # stop-loss (0.4x, managed in the pass) is the only exit
                    if mode == "main":
                        try:
                            ensure_take_profit(client, bcfg, meta["market_slug"],
                                               dog, entry_px, fill_qty,
                                               state)
                        except Exception as e:
                            log(f"  TP placement failed: {e} (will retry next run)")
                    else:
                        log("  bounce rides: no take-profit placed (stop-loss only)")

    # account balance (live only): informational, never blocks the pass;
    # a failed read keeps the last known values and their timestamp.
    # balance stays cash-on-hand so the $8 floor watch keeps its
    # meaning; pending/unsettled/total are stored alongside so the
    # true account value is visible instead of just the cash.
    if not paper:
        fresh = get_balance(client)
        if fresh is not None:
            state["balance"] = fresh["current"]
            state["pending_credit"] = fresh["pending_credit"]
            state["unsettled_funds"] = fresh["unsettled"]
            state["balance_total"] = fresh["total"]
            state["balance_updated"] = now_et_str()
            log(f"  balance ${fresh['current']:.2f} cash + "
                f"${fresh['pending_credit']:.2f} pending + "
                f"${fresh['unsettled']:.2f} unsettled = "
                f"${fresh['total']:.2f} total")
    dt = round(time.time() - t0, 1)
    log(f"pass done in {dt}s, {len(actions)} action(s)")
    save_state(state)
    return {"ok": True, "mode": "paper" if paper else "live",
            "duration_s": dt, "actions": actions, "errors": errors,
            "log": _log_lines,
            "balance": state.get("balance"),
            "pending_credit": state.get("pending_credit"),
            "unsettled_funds": state.get("unsettled_funds"),
            "balance_total": state.get("balance_total"),
            "balance_updated": state.get("balance_updated"),
            "paper_positions": state["paper_positions"],
            "paper_history": state["paper_history"][-10:],
            "live_positions": positions,
            "live_history": state["live_history"][-10:],
            "daily": {"date": state["date"], "bets": state["bets"],
                      "bounce_bets": state.get("bounce_bets", 0),
                      "max_total": cfg["max_bets_per_day_total"],
                      "max_open": cfg["max_open_positions"],
                      "realized": round(state["realized"], 4)}}
