from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import asmr_marked as app


class ContinuousRuntimeTests(unittest.TestCase):
    def test_supervisor_restarts_after_normal_return_and_error_return(self):
        results = iter([0, 1, 0])
        delays = []
        calls = []

        def run_once():
            calls.append(True)
            return next(results)

        result = app.run_continuous_supervisor(
            run_once=run_once,
            sleep_fn=delays.append,
            max_cycles=3,
        )

        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(delays, [
            app.AUTOMATION_SUPERVISOR_IDLE_POLL_SECONDS,
            app.AUTOMATION_SUPERVISOR_RETRY_BASE_SECONDS,
        ])

    def test_supervisor_preserves_explicit_user_interrupt(self):
        def interrupted():
            raise KeyboardInterrupt

        result = app.run_continuous_supervisor(
            run_once=interrupted,
            sleep_fn=lambda _seconds: self.fail("interrupt must not restart"),
            max_cycles=2,
        )
        self.assertEqual(result, 130)


if __name__ == "__main__":
    unittest.main()
