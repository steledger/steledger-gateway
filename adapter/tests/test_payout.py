"""A keyed payout is made at most once, however the caller retries.

    cd adapter && uv run --with fastapi --with httpx --with pydantic-settings \
        python -m unittest discover -s tests
"""
from __future__ import annotations

import asyncio
import unittest

from fastapi.testclient import TestClient

from app import main, payout
from app.rpc import RPCError

ADDR = "EdCh5nZ9QuTrPbkmZXGm4e5r3iPpHS8xKM"
OTHER = "EdCh5nZ9QuTrPbkmZXGm4e5r3iPpHS8xKN"


class FakeWallet:
    """A wallet that records what it sends, the way the node does: the payment
    exists in `listtransactions` as soon as `sendtoaddress` has run, whether or
    not the caller ever hears back."""

    def __init__(self, send_error=None, list_error=None, delay=0.0):
        self.txs: list[dict] = []
        self.calls: list[str] = []
        self.send_error = send_error
        self.list_error = list_error
        self.delay = delay

    async def call(self, method, *params):
        self.calls.append(method)
        if method == "listtransactions":
            if self.list_error:
                raise self.list_error
            return list(self.txs)
        if method == "sendtoaddress":
            if self.send_error:
                raise self.send_error
            await asyncio.sleep(self.delay)
            address, amount, comment = params
            txid = f"tx{len(self.txs) + 1}"
            self.txs.append({"category": "send", "address": address, "amount": -amount,
                             "comment": comment, "txid": txid})
            return txid
        raise AssertionError(method)

    @property
    def sends(self):
        return [c for c in self.calls if c == "sendtoaddress"]


def run(coro):
    return asyncio.run(coro)


class SendOnce(unittest.TestCase):
    def test_first_send_pays(self):
        w = FakeWallet()
        out = run(payout.send_once(w, ADDR, 5.0, "swap order 1"))
        self.assertEqual(out, {"txid": "tx1", "already_sent": False})

    def test_retry_after_a_lost_answer_does_not_pay_again(self):
        # The node sent; the caller timed out and never learned the txid.
        w = FakeWallet()
        run(payout.send_once(w, ADDR, 5.0, "swap order 2"))
        out = run(payout.send_once(w, ADDR, 5.0, "swap order 2"))
        self.assertEqual(out, {"txid": "tx1", "already_sent": True})
        self.assertEqual(len(w.sends), 1)

    def test_five_simultaneous_duplicates_pay_once(self):
        w = FakeWallet(delay=0.05)

        async def burst():
            return await asyncio.gather(
                *(payout.send_once(w, ADDR, 5.0, "swap order 3") for _ in range(5))
            )

        outs = run(burst())
        self.assertEqual(len(w.sends), 1)
        self.assertEqual({o["txid"] for o in outs}, {"tx1"})
        self.assertEqual(sum(not o["already_sent"] for o in outs), 1)

    def test_a_refused_send_can_be_retried(self):
        # Insufficient funds: the node sent nothing, so a later try may pay.
        w = FakeWallet(send_error=RPCError(-6, "Insufficient funds"))
        with self.assertRaises(RPCError):
            run(payout.send_once(w, ADDR, 5.0, "swap order 4"))
        w.send_error = None
        out = run(payout.send_once(w, ADDR, 5.0, "swap order 4"))
        self.assertFalse(out["already_sent"])
        self.assertEqual(len(w.txs), 1)

    def test_if_the_wallet_cannot_be_asked_nothing_is_sent(self):
        w = FakeWallet(list_error=RPCError(None, "node unreachable: ReadTimeout"))
        with self.assertRaises(RPCError):
            run(payout.send_once(w, ADDR, 5.0, "swap order 5"))
        self.assertEqual(w.sends, [])

    def test_the_same_key_for_another_payment_is_refused(self):
        w = FakeWallet()
        run(payout.send_once(w, ADDR, 5.0, "swap order 6"))
        for address, amount in ((OTHER, 5.0), (ADDR, 6.0)):
            with self.assertRaises(payout.KeyConflict):
                run(payout.send_once(w, address, amount, "swap order 6"))
        self.assertEqual(len(w.sends), 1)

    def test_other_keys_and_other_wallet_entries_are_ignored(self):
        w = FakeWallet()
        w.txs.append({"category": "receive", "address": ADDR, "amount": 5.0,
                      "comment": "swap order 7", "txid": "in1"})
        run(payout.send_once(w, ADDR, 5.0, "swap order 70"))
        out = run(payout.send_once(w, ADDR, 5.0, "swap order 7"))
        self.assertFalse(out["already_sent"])


class Endpoint(unittest.TestCase):
    def client(self, wallet):
        main.app.dependency_overrides[main.get_rpc] = lambda: wallet
        self.addCleanup(main.app.dependency_overrides.clear)
        return TestClient(main.app)

    def test_keyed_retry_returns_the_same_txid(self):
        w = FakeWallet()
        c = self.client(w)
        body = {"address": ADDR, "amount": 5.0, "idempotency_key": "swap order 8"}
        a = c.post("/wallet/send", json=body).json()
        b = c.post("/wallet/send", json=body).json()
        self.assertEqual((a["txid"], a["already_sent"]), ("tx1", False))
        self.assertEqual((b["txid"], b["already_sent"]), ("tx1", True))
        self.assertEqual(len(w.sends), 1)

    def test_key_reuse_for_another_payment_is_409(self):
        c = self.client(FakeWallet())
        c.post("/wallet/send", json={"address": ADDR, "amount": 5.0, "idempotency_key": "k"})
        r = c.post("/wallet/send", json={"address": ADDR, "amount": 9.0, "idempotency_key": "k"})
        self.assertEqual(r.status_code, 409)

    def test_unkeyed_send_is_unchanged(self):
        w = FakeWallet()
        r = self.client(w).post("/wallet/send", json={"address": ADDR, "amount": 1.0, "comment": "c"})
        self.assertEqual(r.json(), {"txid": "tx1", "address": ADDR, "amount": 1.0})
        self.assertNotIn("listtransactions", w.calls)

    def test_node_error_while_looking_is_502_and_sends_nothing(self):
        w = FakeWallet(list_error=RPCError(None, "node unreachable"))
        r = self.client(w).post("/wallet/send", json={"address": ADDR, "amount": 1.0, "idempotency_key": "k"})
        self.assertEqual(r.status_code, 502)
        self.assertEqual(w.sends, [])


if __name__ == "__main__":
    unittest.main()


class InternalKey(unittest.TestCase):
    def test_gate_accepts_only_the_exact_key(self):
        from app.config import settings

        old, settings.internal_key = settings.internal_key, "s3cret"
        self.addCleanup(setattr, settings, "internal_key", old)
        c = TestClient(main.app)
        main.app.dependency_overrides[main.get_rpc] = lambda: FakeWallet()
        self.addCleanup(main.app.dependency_overrides.clear)
        body = {"address": ADDR, "amount": 1.0, "idempotency_key": "gate"}
        self.assertEqual(c.post("/wallet/send", json=body).status_code, 401)
        self.assertEqual(c.post("/wallet/send", json=body, headers={"X-Internal-Key": "s3cre"}).status_code, 401)
        self.assertEqual(c.post("/wallet/send", json=body, headers={"X-Internal-Key": "s3cret"}).status_code, 200)
