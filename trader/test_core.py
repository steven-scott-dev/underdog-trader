"""Tests for the 2026-11-30 honesty fixes (A-D + stop-loss reorder).

Stdlib unittest, mocked client only -- no network, no real keys, no
live orders. Run from the repo root:
  ~/workspace/polymarket-trader/venv/bin/python -m pytest trader/test_core.py
  ~/workspace/polymarket-trader/venv/bin/python -m unittest trader.test_core
"""
import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from trader import core


# ---------------------------------------------------------------- fakes

class FakeOrders:
    def __init__(self):
        self.created = []
        self.retrieve_map = {}
        self.retrieve_exc = None
        self.cancelled = []
        self.cancel_all_calls = []
        self.closed = []
        self.close_fail = False
        self.list_orders = []
        self._next = 0

    def preview(self, params):
        return {}

    def create(self, params):
        self._next += 1
        oid = f"ord-{self._next}"
        self.created.append((oid, params))
        return {"id": oid}

    def retrieve(self, oid):
        if self.retrieve_exc is not None:
            raise self.retrieve_exc
        return {"order": dict(self.retrieve_map.get(
            oid, {"state": "ORDER_STATE_NEW"}))}

    def cancel(self, oid, params):
        self.cancelled.append(oid)

    def cancel_all(self, params=None):
        self.cancel_all_calls.append(params or {})

    def close_position(self, params):
        if self.close_fail:
            raise RuntimeError("close boom")
        self.closed.append(params)

    def list(self, params=None):
        return {"orders": list(self.list_orders)}


class FakeMarkets:
    def __init__(self):
        self.bbo_map = {}
        self.settlement_map = {}
        self.settlement_exc = None

    def bbo(self, slug):
        return {"marketData": self.bbo_map.get(slug, {
            "state": "MARKET_STATE_OPEN",
            "longQuote": {"value": "0.60"},
            "shortQuote": {"value": "0.40"},
            "bestBid": {"value": "0.50"},
            "currentPx": {"value": "0.50"},
        })}

    def settlement(self, slug):
        if self.settlement_exc is not None:
            raise self.settlement_exc
        return {"slug": slug, "settlement": self.settlement_map.get(slug)}

    def retrieve_by_slug(self, slug):
        return {"market": {
            "orderPriceMinTickSize": 0.0025, "minimumTradeQty": 0.01,
            "marketSides": [
                {"long": True, "description": "Team A", "price": 0.8,
                 "teamId": "t1"},
                {"long": False, "description": "Team B", "price": 0.2,
                 "teamId": "t2"},
            ]}}


class FakeAccount:
    def __init__(self, balances=None, exc=None):
        self._balances = balances
        self._exc = exc

    def balances(self):
        if self._exc is not None:
            raise self._exc
        return {"balances": self._balances}


class FakePortfolio:
    def __init__(self, positions=None):
        self._positions = positions or {}

    def positions(self):
        return {"positions": self._positions}


class FakeSports:
    def list(self):
        return {"sports": []}


class FakeClient:
    def __init__(self, balances=None):
        self.orders = FakeOrders()
        self.markets = FakeMarkets()
        self.account = FakeAccount(balances if balances is not None else [
            {"currency": "USDC", "currentBalance": 10.0,
             "pendingCredit": 2.5, "unsettledFunds": 0.69}])
        self.portfolio = FakePortfolio()
        self.sports = FakeSports()


# ---------------------------------------------------------------- helpers

YESTERDAY = (datetime.now(core.ET) - timedelta(days=1)).strftime("%Y-%m-%d")


def pos_entry(slug, qty=1.0, avg=0.25, cash=0.30, outcome="Team A",
              team_id="t1"):
    return {
        "marketMetadata": {"slug": slug, "outcome": outcome,
                           "title": f"{slug} title",
                           "team": {"id": team_id}},
        "netPositionDecimal": qty,
        "avgPx": {"value": str(avg)},
        "cashValue": {"value": str(cash)},
    }


def open_entry(slug, opened=None, side="long", entry=0.25, qty=1.0,
               mode="main", team="Team A", **extra):
    e = {"market": slug, "opened": opened or core.now_et_str(),
         "side": side, "team": team, "entry": entry, "qty": qty,
         "mode": mode, "buy_order_id": "buy-1", "fill_status": "filled"}
    e.update(extra)
    return e


def base_state(**over):
    st = {"date": core.today_et(), "bets": 0, "bounce_bets": 0,
          "realized": 0.0, "paper_positions": [], "paper_history": [],
          "live_history": [], "settled_pending": {}}
    st.update(over)
    return st


def resolved_empty():
    return {"state": "MARKET_STATE_CLOSED"}


def resolved_live():
    return {"state": "MARKET_STATE_CLOSED",
            "longQuote": {"value": "0.90"},
            "bestBid": {"value": "0.80"},
            "currentPx": {"value": "0.85"}}


def closes_of(state, slug):
    return [h for h in state.get("live_history", [])
            if h.get("market") == slug and "closed" in h]


class PassCase(unittest.TestCase):
    """run_pass() with a mocked client and a temp state file."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self._old_state_path = os.environ.get("STATE_PATH")
        os.environ["STATE_PATH"] = str(self.state_path)
        self.client = FakeClient()
        self.cfg = copy.deepcopy(core.DEFAULT_CONFIG)
        self.cfg["live_mode"] = True
        self.cfg["sports"] = {}
        self._patches = [
            mock.patch.object(core, "load_config", return_value=self.cfg),
            mock.patch.object(core, "make_client",
                              return_value=self.client),
        ]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        if self._old_state_path is None:
            os.environ.pop("STATE_PATH", None)
        else:
            os.environ["STATE_PATH"] = self._old_state_path
        self.tmp.cleanup()

    def write_state(self, st):
        self.state_path.write_text(json.dumps(st))

    def read_state(self):
        return json.loads(self.state_path.read_text())


# ---------------------------------------------------------------- Fix A

class TestVerifyBuyFill(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.orders = self.client.orders

    def test_filled(self):
        self.orders.retrieve_map["o1"] = {
            "state": "ORDER_STATE_FILLED",
            "avgPx": {"value": "0.30"}, "cumQuantity": 2.0,
            "quantity": 2, "leavesQuantity": 0}
        r = core.verify_buy_fill(self.client, "slug", "o1", 2.0,
                                 polls=1, interval_s=0)
        self.assertEqual(r["status"], "filled")
        self.assertEqual(r["price"], 0.30)
        self.assertEqual(r["qty"], 2.0)
        self.assertEqual(self.orders.cancelled, [])

    def test_partially_filled_no_leaves_is_filled(self):
        self.orders.retrieve_map["o1"] = {
            "state": "ORDER_STATE_PARTIALLY_FILLED",
            "avgPx": {"value": "0.30"}, "cumQuantity": 2.0,
            "quantity": 2, "leavesQuantity": 0}
        r = core.verify_buy_fill(self.client, "slug", "o1", 2.0,
                                 polls=1, interval_s=0)
        self.assertEqual(r["status"], "filled")
        self.assertEqual(self.orders.cancelled, [])

    def test_partial_fill_records_only_filled_qty_and_cancels(self):
        self.orders.retrieve_map["o1"] = {
            "state": "ORDER_STATE_PARTIALLY_FILLED",
            "avgPx": {"value": "0.30"}, "cumQuantity": 2.0,
            "quantity": 3, "leavesQuantity": 1}
        r = core.verify_buy_fill(self.client, "slug", "o1", 3.0,
                                 polls=1, interval_s=0)
        self.assertEqual(r["status"], "partial")
        self.assertEqual(r["price"], 0.30)
        self.assertEqual(r["qty"], 2.0)
        self.assertEqual(self.orders.cancelled, ["o1"])

    def test_unfilled_cancels_resting_order(self):
        self.orders.retrieve_map["o1"] = {"state": "ORDER_STATE_NEW"}
        r = core.verify_buy_fill(self.client, "slug", "o1", 2.0,
                                 polls=1, interval_s=0)
        self.assertEqual(r["status"], "unfilled")
        self.assertEqual(self.orders.cancelled, ["o1"])

    def test_retrieve_error_fails_closed(self):
        self.orders.retrieve_exc = RuntimeError("boom")
        r = core.verify_buy_fill(self.client, "slug", "o1", 2.0,
                                 polls=1, interval_s=0)
        self.assertEqual(r["status"], "error")
        self.assertEqual(self.orders.cancelled, [])


class TestResolvePendingFills(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.cfg = copy.deepcopy(core.DEFAULT_CONFIG)

    def _state(self, ctx):
        return {"live_history": [], "bets": 0, "bounce_bets": 0,
                "pending_fill_check": {"slug": ctx}}

    def test_late_fill_opens_position(self):
        self.client.orders.retrieve_map["o1"] = {
            "state": "ORDER_STATE_FILLED",
            "avgPx": {"value": "0.30"}, "cumQuantity": 2.0,
            "quantity": 2, "leavesQuantity": 0}
        st = self._state({"order_id": "o1", "side": "long",
                          "team": "Team A", "mode": "main",
                          "ask": 0.25, "qty": 2.0})
        actions = []
        core.resolve_pending_fills(self.client, self.cfg, st, actions)
        self.assertEqual(st["pending_fill_check"], {})
        self.assertEqual(len(st["live_history"]), 1)
        h = st["live_history"][0]
        self.assertEqual(h["entry"], 0.30)
        self.assertEqual(h["qty"], 2.0)
        self.assertEqual(h["fill_status"], "filled")
        self.assertEqual(st["bets"], 1)
        self.assertTrue(any(a.get("resolved_late") for a in actions))

    def test_late_unfilled_records_nothing_open(self):
        self.client.orders.retrieve_map["o1"] = {"state": "ORDER_STATE_NEW"}
        st = self._state({"order_id": "o1", "side": "long",
                          "team": "Team A", "mode": "main",
                          "ask": 0.25, "qty": 2.0})
        core.resolve_pending_fills(self.client, self.cfg, st, [])
        self.assertEqual(st["pending_fill_check"], {})
        self.assertEqual(len(st["live_history"]), 1)
        self.assertIn("unfilled", st["live_history"][0])
        self.assertEqual(st["bets"], 0)

    def test_still_failing_stays_pending(self):
        self.client.orders.retrieve_exc = RuntimeError("boom")
        st = self._state({"order_id": "o1", "side": "long",
                          "team": "Team A", "mode": "main",
                          "ask": 0.25, "qty": 2.0})
        core.resolve_pending_fills(self.client, self.cfg, st, [])
        self.assertIn("slug", st["pending_fill_check"])
        self.assertEqual(st["live_history"], [])


class TestBuyCallSite(PassCase):
    """The run_pass buy path only records an open on a verified fill."""

    def _run_with_verify(self, verify_result):
        # only the nfl sport is enabled, so the trigger game is
        # evaluated exactly once (other sports would re-trigger it)
        self.cfg["sports"] = {
            "nfl": copy.deepcopy(core.DEFAULT_CONFIG["sports"]["nfl"])}
        game = {"sport": "nfl", "away": {"abbr": "FOO", "name": "Foo"},
                "home": {"abbr": "BAR", "name": "Bar"}, "live": True,
                "over": False, "period": 4, "clock_kind": "sec",
                "clock": 500, "diff": 3}
        patches = [
            mock.patch.object(core, "espn_games", return_value=[game]),
            mock.patch.object(core, "espn_tennis_games", return_value=[]),
            mock.patch.object(core, "find_market", return_value={
                "market_slug": "aec-nfl-foo-bar-20261130",
                "event_slug": "ev"}),
            mock.patch.object(core, "side_info", return_value={
                "tick": 0.0025, "min_qty": 0.01,
                "long": {"desc": "Foo", "price": 0.25, "team_id": "t1"},
                "short": {"desc": "Bar", "price": 0.75, "team_id": "t2"}}),
            mock.patch.object(core, "quotes", return_value={
                "long_ask": 0.25, "short_ask": 0.75, "long_bid": 0.24,
                "state": "MARKET_STATE_OPEN", "current_px": 0.25}),
            mock.patch.object(core, "verify_buy_fill",
                              return_value=verify_result),
        ]
        for p in patches:
            p.start()
        try:
            self.write_state(base_state())
            return core.run_pass()
        finally:
            for p in patches:
                p.stop()

    def test_filled_buy_records_open_at_fill_price(self):
        res = self._run_with_verify({"status": "filled", "price": 0.30,
                                     "qty": 2.0, "order_id": "ord-1"})
        self.assertTrue(res["ok"])
        st = self.read_state()
        opened = [h for h in st["live_history"] if "opened" in h]
        self.assertEqual(len(opened), 1)
        self.assertEqual(opened[0]["entry"], 0.30)
        self.assertEqual(opened[0]["qty"], 2.0)
        self.assertEqual(opened[0]["buy_order_id"], "ord-1")
        self.assertEqual(opened[0]["fill_status"], "filled")
        self.assertEqual(st["bets"], 1)
        # a take-profit was placed for the filled main entry
        intents = [p.get("intent") for _, p in self.client.orders.created]
        self.assertIn("ORDER_INTENT_SELL_LONG", intents)

    def test_unfilled_buy_records_no_open(self):
        res = self._run_with_verify({"status": "unfilled",
                                     "order_id": "ord-1"})
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual([h for h in st["live_history"] if "opened" in h],
                         [])
        self.assertEqual(len([h for h in st["live_history"]
                              if "unfilled" in h]), 1)
        self.assertEqual(st["bets"], 0)
        # no take-profit: only the buy order itself was created
        self.assertEqual(len(self.client.orders.created), 1)

    def test_fill_check_error_fails_closed(self):
        res = self._run_with_verify({"status": "error", "order_id": "ord-1"})
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual([h for h in st["live_history"] if "opened" in h],
                         [])
        self.assertEqual(st["bets"], 0)
        self.assertIn("aec-nfl-foo-bar-20261130",
                      st.get("pending_fill_check", {}))


# ---------------------------------------------------------------- Fix B

class TestSettledBranch(PassCase):
    SLUG = "aec-nfl-foo-bar-20261130"

    def _run(self, entry, positions=None, bbo=None, settlement=None,
             settlement_exc=False):
        self.client.portfolio = FakePortfolio(positions or {})
        if bbo is not None:
            self.client.markets.bbo_map[self.SLUG] = bbo
        if settlement is not None:
            self.client.markets.settlement_map[self.SLUG] = settlement
        if settlement_exc:
            self.client.markets.settlement_exc = RuntimeError("no settle")
        self.write_state(base_state(live_history=[entry]))
        return core.run_pass()

    def test_open_market_stays_held(self):
        res = self._run(open_entry(self.SLUG), bbo={
            "state": "MARKET_STATE_OPEN", "longQuote": {"value": "0.60"},
            "bestBid": {"value": "0.50"}})
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.0)
        self.assertEqual(closes_of(st, self.SLUG), [])
        self.assertTrue(core.live_is_open(st, self.SLUG))

    def test_empty_book_nonbinary_settlement_is_unverified(self):
        res = self._run(open_entry(self.SLUG), bbo=resolved_empty(),
                        settlement=0.5)
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.0)
        cl = closes_of(st, self.SLUG)
        self.assertEqual(len(cl), 1)
        self.assertEqual(cl[0]["reason"], "settled_unverified")
        self.assertIsNone(cl[0]["pnl"])

    def test_empty_book_settlement_error_is_unverified(self):
        res = self._run(open_entry(self.SLUG), bbo=resolved_empty(),
                        settlement_exc=True)
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.0)
        cl = closes_of(st, self.SLUG)
        self.assertEqual(cl[0]["reason"], "settled_unverified")
        self.assertIsNone(cl[0]["pnl"])

    def test_empty_book_binary_win_books_from_settlement(self):
        res = self._run(open_entry(self.SLUG), bbo=resolved_empty(),
                        settlement=1.0)
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.75)  # (1.00 - 0.25) * 1.0
        cl = closes_of(st, self.SLUG)
        self.assertEqual(cl[0]["reason"], "settled")
        self.assertEqual(cl[0]["pnl"], 0.75)

    def test_empty_book_binary_loss_books_from_settlement(self):
        res = self._run(open_entry(self.SLUG), bbo=resolved_empty(),
                        settlement=0.0)
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], -0.25)  # (0.00 - 0.25) * 1.0
        self.assertEqual(closes_of(st, self.SLUG)[0]["reason"], "settled")

    def test_live_book_in_portfolio_books_bid_once(self):
        res = self._run(
            open_entry(self.SLUG),
            positions={self.SLUG: pos_entry(self.SLUG)},
            bbo=resolved_live())
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.55)  # (0.80 - 0.25) * 1.0
        cl = closes_of(st, self.SLUG)
        self.assertEqual(len(cl), 1)
        self.assertEqual(cl[0]["reason"], "settled")

    def test_live_book_not_in_portfolio_holds_no_booking(self):
        res = self._run(open_entry(self.SLUG), bbo=resolved_live())
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.0)
        self.assertEqual(closes_of(st, self.SLUG), [])
        self.assertTrue(core.live_is_open(st, self.SLUG))

    def test_legacy_entry_without_order_id_is_unverified(self):
        entry = open_entry(self.SLUG)
        del entry["fill_status"]
        del entry["buy_order_id"]
        res = self._run(entry, bbo=resolved_empty(), settlement=1.0)
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.0)
        cl = closes_of(st, self.SLUG)
        self.assertEqual(cl[0]["reason"], "settled_unverified")
        self.assertIsNone(cl[0]["pnl"])

    def test_legacy_entry_never_filled_closes_unfilled(self):
        entry = open_entry(self.SLUG)
        del entry["fill_status"]
        entry["buy_order_id"] = "buy-9"
        self.client.orders.retrieve_map["buy-9"] = {
            "state": "ORDER_STATE_NEW"}
        res = self._run(entry, bbo=resolved_empty(), settlement=1.0)
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.0)
        cl = closes_of(st, self.SLUG)
        self.assertEqual(cl[0]["reason"], "unfilled")
        self.assertIsNone(cl[0]["pnl"])
        self.assertIn("buy-9", self.client.orders.cancelled)

    def test_tp_filled_position_is_not_settled_twice(self):
        # the TP order (first create in the pass) fills at 0.60
        self.client.orders.retrieve_map["ord-1"] = {
            "state": "ORDER_STATE_FILLED",
            "avgPx": {"value": "0.60"}, "cumQuantity": 1.0,
            "quantity": 1, "leavesQuantity": 0}
        res = self._run(
            open_entry(self.SLUG),
            positions={self.SLUG: pos_entry(self.SLUG)},
            bbo=resolved_live())
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.35)  # (0.60 - 0.25) * 1.0
        cl = closes_of(st, self.SLUG)
        self.assertEqual(len(cl), 1)
        self.assertEqual(cl[0]["reason"], "take-profit")


class TestEspnSettlementGone(unittest.TestCase):
    def test_no_espn_settlement_path(self):
        for name in ("settle_from_result", "espn_game_won",
                     "espn_game_won_from_slug"):
            self.assertFalse(hasattr(core, name), name)
        # ESPN still drives triggers
        self.assertTrue(callable(core.espn_games))


class TestPaperSettlement(unittest.TestCase):
    def _run_paper(self, bbo):
        client = FakeClient()
        client.markets.bbo_map["m1"] = bbo
        state = {"paper_positions": [{
            "market": "m1", "team": "Team A", "side": "long",
            "entry": 0.25, "qty": 2.0, "tp": 0.62, "sl": 0.10,
            "opened": "x", "mode": "main", "last_bid": 0.25}],
            "paper_history": [], "realized": 0.0}
        actions = []
        core.manage_paper_positions(client, core.DEFAULT_CONFIG, state,
                                    actions)
        return state, actions

    def test_empty_book_is_unverified_not_a_win(self):
        state, _ = self._run_paper({"state": "MARKET_STATE_CLOSED"})
        self.assertEqual(state["paper_positions"], [])
        self.assertEqual(len(state["paper_history"]), 1)
        h = state["paper_history"][0]
        self.assertEqual(h["reason"], "settled_unverified")
        self.assertIsNone(h["pnl"])
        self.assertIsNone(h["exit"])
        self.assertEqual(state["realized"], 0.0)

    def test_live_price_settles_at_market_price(self):
        state, _ = self._run_paper({
            "state": "MARKET_STATE_CLOSED",
            "currentPx": {"value": "0.80"}})
        h = state["paper_history"][0]
        self.assertEqual(h["reason"], "settled")
        # gross (0.80 - 0.25) * 2.0 = 1.1, net of exit taker fee
        # 0.11 * 0.80 * 0.20 * 2.0 = 0.0352 (no entry_fee recorded)
        self.assertEqual(h["gross_pnl"], 1.1)
        self.assertEqual(h["exit_fee"], 0.0352)
        self.assertEqual(h["pnl"], 1.0648)


class TestPaperSideAndBookFixes(unittest.TestCase):
    """2026-12-12 fixes: side-adjusted settlement, empty-book guard,
    taker-fee deduction. Regression tests for the fake +$38 paper
    profit (CLV analysis 2026-12-12)."""

    def _run_paper(self, pos, bbo):
        client = FakeClient()
        client.markets.bbo_map[pos["market"]] = bbo
        state = {"paper_positions": [pos], "paper_history": [],
                 "realized": 0.0}
        actions = []
        core.manage_paper_positions(client, core.DEFAULT_CONFIG, state,
                                    actions)
        return state, actions

    def _pos(self, side, entry=0.10, qty=2.5, tp=0.99, sl=0.04):
        return {"market": "m1", "team": "Bruins", "side": side,
                "entry": entry, "qty": qty, "tp": tp, "sl": sl,
                "opened": "x", "mode": "bounce", "last_bid": entry}

    def test_short_settled_long_won_is_a_loss_not_a_win(self):
        # The Bruins case: held short, long won, currentPx = 0.99.
        # Pre-fix this booked exit 0.99 / +$2.225. Fixed: exit 0.01.
        state, _ = self._run_paper(self._pos("short"), {
            "state": "MARKET_STATE_CLOSED",
            "currentPx": {"value": "0.99"}})
        h = state["paper_history"][0]
        self.assertEqual(h["reason"], "settled")
        self.assertEqual(h["exit"], 0.01)
        self.assertLess(h["pnl"], 0)
        # gross (0.01 - 0.10) * 2.5 = -0.225, minus exit fee
        self.assertEqual(h["gross_pnl"], -0.225)

    def test_short_settled_short_won_is_a_win(self):
        state, _ = self._run_paper(self._pos("short"), {
            "state": "MARKET_STATE_CLOSED",
            "currentPx": {"value": "0.01"}})
        h = state["paper_history"][0]
        self.assertEqual(h["exit"], 0.99)
        self.assertGreater(h["pnl"], 0)

    def test_short_settled_current_px_zero_books_full_win(self):
        # currentPx present as exactly 0 = long settled worthless.
        state, _ = self._run_paper(self._pos("short"), {
            "state": "MARKET_STATE_CLOSED",
            "currentPx": {"value": "0"}})
        h = state["paper_history"][0]
        self.assertEqual(h["reason"], "settled")
        self.assertEqual(h["exit"], 1.0)

    def test_long_settled_current_px_zero_books_full_loss(self):
        state, _ = self._run_paper(self._pos("long"), {
            "state": "MARKET_STATE_CLOSED",
            "currentPx": {"value": "0"}})
        h = state["paper_history"][0]
        self.assertEqual(h["exit"], 0.0)
        self.assertLess(h["pnl"], 0)

    def test_empty_book_open_market_no_fake_take_profit(self):
        # Game over, book empty, market still OPEN, long_ask reads 0.
        # Pre-fix: synthetic short bid = 1.0 -> take-profit at 0.99.
        state, _ = self._run_paper(self._pos("short"), {
            "state": "MARKET_STATE_OPEN"})
        self.assertEqual(len(state["paper_positions"]), 1)  # held
        self.assertEqual(state["paper_history"], [])
        self.assertEqual(state["realized"], 0.0)

    def test_empty_book_open_market_no_stop_loss_at_zero(self):
        state, _ = self._run_paper(self._pos("long"), {
            "state": "MARKET_STATE_OPEN"})
        self.assertEqual(len(state["paper_positions"]), 1)
        self.assertEqual(state["paper_history"], [])

    def test_paper_bid_none_on_empty_or_degenerate_book(self):
        self.assertIsNone(core.paper_bid(
            {"long_bid": 0, "long_ask": 0}, "long"))
        self.assertIsNone(core.paper_bid(
            {"long_bid": 0, "long_ask": 0}, "short"))
        self.assertIsNone(core.paper_bid(
            {"long_bid": 0.5, "long_ask": 1.0}, "short"))
        self.assertAlmostEqual(core.paper_bid(
            {"long_bid": 0.5, "long_ask": 0.6}, "short"), 0.4)
        self.assertEqual(core.paper_bid(
            {"long_bid": 0.5, "long_ask": 0.6}, "long"), 0.5)

    def test_real_take_profit_still_triggers(self):
        # Genuine quote: long_ask 0.05 -> short bid 0.95 >= tp 0.90.
        state, _ = self._run_paper(self._pos("short", tp=0.90), {
            "state": "MARKET_STATE_OPEN",
            "longQuote": {"value": "0.05"},
            "bestBid": {"value": "0.03"}})
        h = state["paper_history"][0]
        self.assertEqual(h["reason"], "take-profit")
        self.assertEqual(h["exit"], 0.90)

    def test_taker_fee_formula(self):
        cfg = core.DEFAULT_CONFIG
        self.assertEqual(core.taker_fee(0.10, 2.5, cfg), 0.0248)
        self.assertEqual(core.taker_fee(0.50, 1.0, cfg), 0.0275)
        self.assertEqual(core.taker_fee(0.99, 1.0, cfg), 0.0011)
        self.assertEqual(core.taker_fee(0.0, 1.0, cfg), 0.0)

    def test_close_pnl_net_of_entry_and_exit_fees(self):
        pos = self._pos("long", entry=0.25, qty=2.0, tp=0.62, sl=0.10)
        pos["entry_fee"] = core.taker_fee(0.25, 2.0,
                                          core.DEFAULT_CONFIG)
        state, _ = self._run_paper(pos, {
            "state": "MARKET_STATE_CLOSED",
            "currentPx": {"value": "0.80"}})
        h = state["paper_history"][0]
        # gross 1.1 - entry fee 0.0413 - exit fee 0.0352
        self.assertEqual(h["entry_fee"], 0.0413)
        self.assertEqual(h["pnl"], round(1.1 - 0.0413 - 0.0352, 4))
        self.assertEqual(state["realized"], h["pnl"])


# ---------------------------------------------------------------- Fix C

class TestLoadStateCarry(unittest.TestCase):
    def test_new_day_carries_open_positions_and_resets_counters(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            with mock.patch.dict(os.environ, {"STATE_PATH": str(p)}):
                st = base_state(
                    date=YESTERDAY, bets=5, bounce_bets=2, realized=1.5,
                    live_history=[
                        open_entry("slug-open",
                                   opened=f"{YESTERDAY} 10:00 ET"),
                        {"market": "slug-closed",
                         "closed": f"{YESTERDAY} 11:00 ET",
                         "pnl": 0.5, "reason": "take-profit"}],
                    paper_positions=[{"market": "paper-1"}],
                    paper_history=[{"market": "paper-0"}],
                    cooldowns={"x": 123.0},
                    px_hist={"y": [[1, 0.5]]},
                    balance=1.79)
                p.write_text(json.dumps(st))
                out = core.load_state()
        self.assertEqual(out["date"], core.today_et())
        self.assertEqual(out["bets"], 0)
        self.assertEqual(out["bounce_bets"], 0)
        self.assertEqual(out["realized"], 0.0)
        self.assertEqual(out["paper_history"], [])
        self.assertEqual(len(out["live_history"]), 2)
        self.assertTrue(any("opened" in h
                            for h in out["live_history"]
                            if h["market"] == "slug-open"))
        self.assertTrue(any("closed" in h
                            for h in out["live_history"]
                            if h["market"] == "slug-closed"))
        self.assertEqual(out["paper_positions"], [{"market": "paper-1"}])
        self.assertEqual(out["cooldowns"], {"x": 123.0})
        self.assertEqual(out["balance"], 1.79)

    def test_same_day_state_returned_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            with mock.patch.dict(os.environ, {"STATE_PATH": str(p)}):
                st = base_state(bets=3, realized=0.5)
                p.write_text(json.dumps(st))
                out = core.load_state()
        self.assertEqual(out["bets"], 3)
        self.assertEqual(out["realized"], 0.5)


class TestReconciliation(PassCase):
    SLUG = "aec-nfl-foo-bar-20261130"

    def _run(self, entry, bbo):
        self.client.portfolio = FakePortfolio({})
        self.client.markets.bbo_map[self.SLUG] = bbo
        self.write_state(base_state(live_history=[entry]))
        return core.run_pass()

    def test_carried_stale_entry_is_reconciled(self):
        res = self._run(
            open_entry(self.SLUG, opened=f"{YESTERDAY} 10:00 ET"),
            resolved_live())
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.0)
        cl = closes_of(st, self.SLUG)
        self.assertEqual(len(cl), 1)
        self.assertEqual(cl[0]["reason"], "orphaned_reconciled")
        self.assertIsNone(cl[0]["pnl"])
        self.assertFalse(core.live_is_open(st, self.SLUG))

    def test_unresolved_carried_entry_is_not_reconciled(self):
        res = self._run(
            open_entry(self.SLUG, opened=f"{YESTERDAY} 10:00 ET"),
            {"state": "MARKET_STATE_OPEN",
             "longQuote": {"value": "0.60"}, "bestBid": {"value": "0.50"}})
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(closes_of(st, self.SLUG), [])
        self.assertTrue(core.live_is_open(st, self.SLUG))

    def test_same_day_entry_is_not_reconciled(self):
        res = self._run(open_entry(self.SLUG), resolved_live())
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(closes_of(st, self.SLUG), [])
        self.assertTrue(core.live_is_open(st, self.SLUG))


# ---------------------------------------------------------------- Fix D

class TestBalanceMapping(PassCase):
    def test_run_pass_stores_all_four_balance_keys(self):
        self.write_state(base_state())
        res = core.run_pass()
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["balance"], 10.0)
        self.assertEqual(st["pending_credit"], 2.5)
        self.assertEqual(st["unsettled_funds"], 0.69)
        self.assertEqual(st["balance_total"], 12.5)
        self.assertEqual(res["balance"], 10.0)
        self.assertEqual(res["pending_credit"], 2.5)
        self.assertEqual(res["unsettled_funds"], 0.69)
        self.assertEqual(res["balance_total"], 12.5)
        self.assertTrue(any(
            "balance $10.00 cash + $2.50 pending + $0.69 unsettled "
            "= $12.50 total" in line for line in res["log"]))


# ---------------------------------------------------------------- stop-loss

class TestStopLossOrdering(PassCase):
    SLUG = "aec-nfl-foo-bar-20261130"

    def _run(self, close_fail):
        self.client.orders.close_fail = close_fail
        self.client.portfolio = FakePortfolio({
            self.SLUG: pos_entry(self.SLUG, qty=1.0, avg=0.25, cash=0.05)})
        self.write_state(base_state(live_history=[open_entry(self.SLUG)]))
        return core.run_pass()

    def test_close_success_books_loss(self):
        res = self._run(close_fail=False)
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], -0.20)  # 0.05 - 0.25
        cl = closes_of(st, self.SLUG)
        self.assertEqual(len(cl), 1)
        self.assertEqual(cl[0]["reason"], "stop-loss")
        self.assertEqual(len(self.client.orders.closed), 1)
        self.assertIn(self.SLUG, st.get("cooldowns", {}))

    def test_close_failure_books_nothing_and_keeps_position(self):
        res = self._run(close_fail=True)
        self.assertTrue(res["ok"])
        st = self.read_state()
        self.assertEqual(st["realized"], 0.0)
        self.assertEqual(closes_of(st, self.SLUG), [])
        self.assertTrue(core.live_is_open(st, self.SLUG))
        self.assertTrue(self.client.orders.cancel_all_calls)
        self.assertNotIn(self.SLUG, st.get("cooldowns", {}))


if __name__ == "__main__":
    unittest.main()
