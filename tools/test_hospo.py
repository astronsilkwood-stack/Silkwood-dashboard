"""Price rounding, flags, and the weekly what-if. No database."""
import unittest
from decimal import Decimal

import portal_hospo


class PriceTests(unittest.TestCase):
    def test_nearest_price_moves_up_when_it_would_miss_the_target(self):
        # $1.03 ex GST at 45% GP is about $2.06 inc. Nearest 5c is $2.05, which
        # is under 45%, so the price steps up to $2.10.
        price = portal_hospo.suggest_price(Decimal("1.03"), Decimal("0.45"), True, 5)
        self.assertEqual(price, Decimal("2.10"))
        self.assertGreaterEqual(portal_hospo.gp_ratio(price, Decimal("1.03"), True), Decimal("0.45"))

    def test_exact_target_stays_on_the_nearest_step(self):
        price = portal_hospo.suggest_price(Decimal("5.50"), Decimal("0.45"), True, 10)
        self.assertEqual(price, Decimal("11.00"))
        self.assertAlmostEqual(float(portal_hospo.gp_ratio(price, Decimal("5.50"), True)), 0.45, places=4)

    def test_ten_cent_step_also_holds_the_margin(self):
        self.assertEqual(portal_hospo.suggest_price(Decimal("1.03"), Decimal("0.45"), True, 10), Decimal("2.10"))

    def test_flags_use_a_five_percent_band(self):
        self.assertEqual(portal_hospo.flag(100, 100, True), "ok")
        self.assertEqual(portal_hospo.flag(96, 100, True), "warn")
        self.assertEqual(portal_hospo.flag(90, 100, True), "bad")
        self.assertEqual(portal_hospo.flag(90, 100, False), "ok")
        self.assertEqual(portal_hospo.flag(104, 100, False), "warn")
        self.assertEqual(portal_hospo.flag(110, 100, False), "bad")
        self.assertIsNone(portal_hospo.flag(None, 100, True))

    def test_what_if_splits_volume_price_hours_and_litres(self):
        base = {
            "fuel": Decimal("100"), "shop": Decimal("1000"), "kitchen": Decimal("200"),
            "online": Decimal("0"), "cogs": Decimal("400"), "wages": Decimal("200"),
            "hours": Decimal("40"), "other": Decimal("50"), "litres": Decimal("1000"),
        }
        volume = portal_hospo.what_if(base, 110, 100, None, Decimal("40"), Decimal("1000"))
        self.assertEqual(volume["shop"], Decimal("1100.00"))
        self.assertEqual(volume["cogs"], Decimal("440.00"))
        self.assertEqual(volume["net"], Decimal("510.00"))
        priced = portal_hospo.what_if(base, 100, 110, None, Decimal("40"), Decimal("1000"))
        self.assertEqual(priced["cogs"], Decimal("400.00"))
        self.assertEqual(priced["fuel"], Decimal("100.00"))
        margin = portal_hospo.what_if(base, 100, 100, Decimal("50"), Decimal("40"), Decimal("1000"))
        self.assertEqual(margin["cogs"], Decimal("500.00"))
        shorter = portal_hospo.what_if(base, 100, 100, None, Decimal("20"), Decimal("1000"))
        self.assertEqual(shorter["wages"], Decimal("100.00"))
        busier = portal_hospo.what_if(base, 100, 100, None, Decimal("40"), Decimal("2000"))
        self.assertEqual(busier["fuel"], Decimal("200.00"))
        self.assertEqual(busier["shop"], Decimal("1000.00"))


if __name__ == "__main__":
    unittest.main()
