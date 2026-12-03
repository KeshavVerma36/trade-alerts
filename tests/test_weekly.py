import unittest

import numpy as np
import pandas as pd

import helpers
import weekly


class WeeklyTests(unittest.TestCase):
    def setUp(self):
        idx = pd.bdate_range("2026-01-05", periods=12)
        self.opens = pd.DataFrame({"AAA": np.linspace(100, 111, 12), "BBB": np.full(12, 50.0)}, index=idx)
        self.nifty = pd.Series(np.linspace(200, 202.2, 12), index=idx)
        self.idx = idx

    def picks(self, day):
        return pd.DataFrame([{"signal_date": day, "symbol": "AAA"}, {"signal_date": day, "symbol": "BBB"}],
                            columns=weekly.COLS)

    def test_scores_finished_week(self):
        p = weekly.score(self.picks("2026-01-05"), self.opens, self.nifty)
        a = p.iloc[0]
        self.assertEqual((a.entry_date, a.exit_date), ("2026-01-06", "2026-01-13"))
        self.assertAlmostEqual(a.ret, 106 / 101 - 1)
        self.assertLess(a.net_ret, a.ret)
        self.assertAlmostEqual(p.iloc[1].ret, 0.0)
        self.assertAlmostEqual(a.nifty_ret, 201.2 / 200.2 - 1)

    def test_unfinished_week_left_open(self):
        p = weekly.score(self.picks("2026-01-15"), self.opens, self.nifty)
        self.assertTrue(p.ret.isna().all())

    def test_scorecard(self):
        self.assertIn("no finished weeks", weekly.scorecard(self.picks("2026-01-15")))
        p = weekly.score(self.picks("2026-01-05"), self.opens, self.nifty)
        text = weekly.scorecard(p)
        self.assertIn("after 1 weeks", text)
        self.assertIn("Beat Nifty in 1 of 1 weeks", text)


if __name__ == "__main__":
    unittest.main()
