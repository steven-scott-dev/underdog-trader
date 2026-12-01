"""Tests for get_balance (true account value: cash + pending credit).

Run from the repo root with the polymarket-trader venv python:
  ~/workspace/polymarket-trader/venv/bin/python -m pytest trader/test_balance.py
or directly:
  ~/workspace/polymarket-trader/venv/bin/python trader/test_balance.py

The 10th balance test (run_pass maps the dict onto the four state
keys) lives in trader/test_core.py, where the pass harness already
exists.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    from trader.core import get_balance
except ImportError:  # run from inside trader/
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from core import get_balance


class FakeAccount:
    def __init__(self, balances=None, exc=None):
        self._balances = balances
        self._exc = exc

    def balances(self):
        if self._exc is not None:
            raise self._exc
        return {"balances": self._balances}


class FakeClient:
    def __init__(self, balances=None, exc=None):
        self.account = FakeAccount(balances, exc)


def check(name, got, want):
    assert got == want, f"{name}: got {got!r}, want {want!r}"
    print(f"  ok: {name}")


def main():
    print("get_balance tests")

    # 1. Full fields: cash + pending + unsettled, total = cash + pending
    c = FakeClient([{"currency": "USDC", "currentBalance": 1.7897,
                     "pendingCredit": 2.0, "unsettledFunds": 0.69}])
    check("full fields", get_balance(c),
          {"current": 1.7897, "pending_credit": 2.0,
           "unsettled": 0.69, "total": 3.7897})

    # 2. Pending/unsettled absent -> default 0, total == cash
    c = FakeClient([{"currency": "USD", "currentBalance": 6.3434}])
    check("missing pending/unsettled default 0", get_balance(c),
          {"current": 6.3434, "pending_credit": 0,
           "unsettled": 0, "total": 6.3434})

    # 3. currentBalance missing -> None (never report $0 for unknown cash)
    c = FakeClient([{"currency": "USDC", "pendingCredit": 2.0}])
    check("missing currentBalance -> None", get_balance(c), None)

    # 4. currentBalance unparseable -> None
    c = FakeClient([{"currency": "USDC", "currentBalance": "n/a"}])
    check("unparseable currentBalance -> None", get_balance(c), None)

    # 5. API raises -> None (fail-soft, never blocks the pass)
    c = FakeClient(exc=RuntimeError("boom"))
    check("api error -> None", get_balance(c), None)

    # 6. Non-USD balance skipped, USD one found
    c = FakeClient([{"currency": "EUR", "currentBalance": 99.0},
                    {"currency": "usdc", "currentBalance": 5.5,
                     "pendingCredit": 1.25}])
    check("skips non-USD, finds USDC", get_balance(c),
          {"current": 5.5, "pending_credit": 1.25,
           "unsettled": 0, "total": 6.75})

    # 7. No USD/USDC balance at all -> None
    c = FakeClient([{"currency": "EUR", "currentBalance": 99.0}])
    check("no USD/USDC -> None", get_balance(c), None)

    # 8. Empty balances list -> None
    c = FakeClient([])
    check("empty balances -> None", get_balance(c), None)

    # 9. Rounding to 4dp
    c = FakeClient([{"currency": "USDC", "currentBalance": 1.23456789,
                     "pendingCredit": 0.00005}])
    got = get_balance(c)
    check("rounds to 4dp", got,
          {"current": 1.2346, "pending_credit": 0.0001,
           "unsettled": 0, "total": 1.2347})

    print("all get_balance tests passed")


if __name__ == "__main__":
    main()
