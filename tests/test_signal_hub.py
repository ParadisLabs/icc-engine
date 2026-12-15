"""Phase 6A: the setup Telegram already received must also reach OpsHub.

The engine's signal ledger is local SQLite on an ephemeral runner, so without
this outbox the dashboard has no durable copy of a signal. These tests pin the
contract: one queued event per setup+status, no duplicates under re-emit, no
crash when the hub is unreachable, and no price invented on the way out.
"""

import os
import sqlite3
import sys
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "engine"))

import engine  # noqa: E402
import hub_emit  # noqa: E402


def setup(**over):
    now = int(time.time())
    p = {
        "symbol": "XAUUSD", "tf": "15m", "direction": 1, "tier": "TAKE",
        "entry": 2650.0, "sl": 2645.0, "tp": 1.5,
        "quality": 82.0, "momentum": 71.0, "session": "LDN", "regime": 1,
        "created_at": now, "bar_ts": now - 300, "reason": "HIST+CURRENT",
    }
    p.update(over)
    return p


def outbox(con):
    return con.execute("SELECT event_id, type, payload FROM outbox ORDER BY rowid").fetchall()


class SignalOutboxTests(unittest.TestCase):
    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.con.execute(
            """CREATE TABLE IF NOT EXISTS outbox(
                event_id TEXT PRIMARY KEY, type TEXT, payload TEXT,
                created_at TEXT, sent INTEGER DEFAULT 0)"""
        )

    def tearDown(self):
        self.con.close()

    def test_pending_signal_is_queued_for_the_hub(self):
        p = setup()
        self.assertTrue(hub_emit.emit_signal(self.con, p, "pending", "HIST+CURRENT"))
        rows = outbox(self.con)
        self.assertEqual(len(rows), 1)
        event_id, ev_type, payload = rows[0]
        self.assertEqual(ev_type, "signal.emitted")
        self.assertEqual(event_id, f"sig-{engine.signal_id(p)}-pending-{p['created_at']}")
        import json
        body = json.loads(payload)
        self.assertEqual(body["symbol"], "XAUUSD")
        self.assertEqual(body["side"], "BUY")
        self.assertEqual(body["entry"], 2650.0)
        self.assertEqual(body["sl"], 2645.0)
        self.assertEqual(body["tp_r"], 1.5)
        self.assertEqual(body["tp"], 2657.5, "the hub gets a real TP price, not the R multiple")
        self.assertEqual(body["tp_price"], 2657.5)
        self.assertEqual(body["status"], "pending")
        self.assertEqual(body["source"], "icc-engine")
        self.assertEqual(body["signal_id"], engine.signal_id(p))

    def test_status_transitions_queue_once_each(self):
        p = setup()
        hub_emit.emit_signal(self.con, p, "pending", "HIST+CURRENT")
        hub_emit.emit_signal(self.con, p, "opened", "tier=TAKE")
        hub_emit.emit_signal(self.con, p, "closed", "+1.20R managed")
        rows = outbox(self.con)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r[1] for r in rows],
                         ["signal.emitted", "signal.updated", "signal.updated"])

    def test_managed_close_carries_realized_r_and_exit_price(self):
        import json
        p = setup(realized_r=0.8, exit_price=2654.0)
        hub_emit.emit_signal(self.con, p, "closed", "+0.80R managed")
        body = json.loads(outbox(self.con)[0][2])
        self.assertEqual(body["realized_r"], 0.8)
        self.assertEqual(body["exit_price"], 2654.0)

    def test_gbpusd_keeps_five_decimals_and_real_tp(self):
        import json
        p = setup(symbol="GBPUSD", direction=-1, entry=1.28261, sl=1.28531, tp=1.45)
        self.assertEqual(engine.fmt_price("GBPUSD", 1.28261), "1.28261")
        self.assertEqual(engine.fmt_price("GBPUSD", 1.27869), "1.27869")
        hub_emit.emit_signal(self.con, p, "pending", "x")
        body = json.loads(outbox(self.con)[0][2])
        self.assertAlmostEqual(body["tp_price"], 1.28261 - 0.0027 * 1.45, places=6)

    def test_re_emitting_the_same_status_is_idempotent(self):
        p = setup()
        hub_emit.emit_signal(self.con, p, "pending", "first")
        hub_emit.emit_signal(self.con, p, "pending", "second")
        rows = outbox(self.con)
        self.assertEqual(len(rows), 1, "a repeated scan must not duplicate the signal")

    def test_emit_never_raises_for_bad_input(self):
        self.assertFalse(hub_emit.emit_signal(self.con, None, "pending"))
        # Missing entry/sl: the payload is still written defensively rather than
        # crashing the scan, and the hub's own validation rejects it.
        self.assertTrue(hub_emit.emit_signal(self.con, {"symbol": "XAUUSD", "direction": 1}, "pending"))

    def test_engine_record_signal_writes_both_ledgers(self):
        self.con.execute(engine.SIGNALS_DDL)
        p = setup()
        engine.record_signal(self.con, p, "pending", "HIST+CURRENT")
        sig = self.con.execute("SELECT status FROM signals").fetchall()
        self.assertEqual(sig, [("pending",)])
        rows = outbox(self.con)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "signal.emitted")

        engine.record_signal(self.con, p, "opened", "tier=TAKE")
        self.assertEqual(self.con.execute("SELECT status FROM signals").fetchone()[0], "opened")
        self.assertEqual(len(outbox(self.con)), 2)

    def test_backfill_queues_recent_ledger_rows_once(self):
        import hub_sync
        now = int(time.time())
        self.con.execute(engine.SIGNALS_DDL)
        for i, (status, age) in enumerate([("pending", 3600), ("opened", 86400), ("pending", 40 * 86400)]):
            self.con.execute(
                "INSERT INTO signals(signal_id,symbol,direction,tf,entry,sl,tp_r,tier,quality,"
                "momentum,session,regime,status,reason,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"XAUUSD|1|265{i}.00000|{now - age}", "XAUUSD", 1, "15m", 2650.0 + i, 2645.0,
                 1.5, "TAKE", 80.0, 70.0, "LDN", 1, status, "HIST+CURRENT", now - age, now - age),
            )
        self.con.commit()

        self.assertEqual(hub_sync.backfill_signals(self.con), 2, "rows older than the window stay out")
        self.assertEqual(len(outbox(self.con)), 2)
        # A second run must not duplicate or resend the same ledger rows.
        self.assertEqual(hub_sync.backfill_signals(self.con), 0)
        self.assertEqual(len(outbox(self.con)), 2)

    def test_hub_sync_identifies_itself(self):
        """The hub's edge rejects the default Python agent with 403 before the
        signature is checked, which silently dropped every sync."""
        import hub_sync
        import urllib.request
        captured = {}

        class FakeResp:
            status = 200
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False

        def fake_urlopen(req, timeout=15):
            captured["ua"] = req.get_header("User-agent")
            return FakeResp()

        original = urllib.request.urlopen
        urllib.request.urlopen = fake_urlopen
        try:
            status = hub_sync.send('{"type":"signal.emitted"}')
        finally:
            urllib.request.urlopen = original
        self.assertEqual(status, 200)
        self.assertTrue(captured["ua"].startswith("ICC-Engine/"), captured["ua"])
    def test_requeue_repairs_and_offers_only_signal_events(self):
        import json

        import hub_sync

        self.con.execute("INSERT INTO outbox (event_id,type,payload,created_at,sent) VALUES ('s1','signal.emitted','{\"symbol\": \"BTC\"}','',1)")
        self.con.execute("INSERT INTO outbox (event_id,type,payload,created_at,sent) VALUES ('t1','trade.opened','{\"type\": \"trade.opened\"}','',1)")
        self.con.execute("INSERT INTO outbox (event_id,type,payload,created_at,sent) VALUES ('s2','signal.updated','{\"type\": \"signal.updated\"}','',0)")
        self.con.commit()

        self.assertEqual(hub_sync.requeue_signal_events(self.con), 2)
        sent = dict(self.con.execute("SELECT event_id, sent FROM outbox").fetchall())
        self.assertEqual(sent, {"s1": 0, "t1": 1, "s2": 0}, "trade events keep their state")
        repaired = json.loads(dict(self.con.execute("SELECT event_id, payload FROM outbox").fetchall())["s1"])
        self.assertEqual(repaired["type"], "signal.emitted", "a payload written without its type is repaired")

    def test_emitted_payload_carries_its_type(self):
        import json

        hub_emit.emit_signal(self.con, setup(), "pending", "HIST+CURRENT")
        payload = json.loads(self.con.execute("SELECT payload FROM outbox").fetchone()[0])
        self.assertEqual(payload["type"], "signal.emitted", "the hub routes on this field")

    def test_trade_events_keep_working(self):
        f = {"symbol": "XAUUSD", "direction": 1, "opened_ts": 1700000000,
             "entry": 2650.0, "sl": 2645.0, "tier": "TAKE", "mfe": 1.2, "mae": -0.3,
             "peak_r": 1.4}
        hub_emit.emit_opened(self.con, f)
        hub_emit.emit_closed(self.con, f, 1.2, {"peak_r": 1.4})
        rows = outbox(self.con)
        self.assertEqual([r[1] for r in rows], ["trade.opened", "trade.closed"])


if __name__ == "__main__":
    unittest.main()
