from decimal import Decimal as D
from itertools import combinations, product
from unittest import TestCase

from planner.catalog import Station
from planner.errors import CoverageError
from planner.fuel import MILE, Offer, optimize


def plan(miles, stops=(), origin="3.50"):
    offers = [
        Offer(D(mile) * MILE, Station(i, "Test", "Main", "Test", "IL", (-89, 40), D(price), "ref"))
        for i, (mile, price) in enumerate(stops)
    ]
    return optimize(D(miles) * MILE, offers, D(origin))


def exhaustive(end, stops):
    """All possible arrivals and 10-gallon purchases, in 100-mile units."""
    costs = {5: 0}
    last = 0
    for pos, price in stops:
        following = {}
        for fuel, cost in costs.items():
            arrival = fuel - (pos - last)
            if arrival < 0:
                continue
            for buy in range(6 - arrival):
                amount = cost + 10 * buy * price
                following[arrival + buy] = min(amount, following.get(arrival + buy, amount))
        costs, last = following, pos
    return min((cost for fuel, cost in costs.items() if fuel >= end - last), default=None)


class FuelTests(TestCase):
    def test_starting_fuel_and_range_boundary(self):
        for miles, cost in [(100, "35.00"), (500, "175.00")]:
            result = plan(miles)
            self.assertEqual(result.purchases, ())
            self.assertEqual(result.total, D(cost))
            self.assertEqual(result.gallons, miles // 10)
        with self.assertRaises(CoverageError):
            plan("500.001")

    def test_cheaper_stop_and_final_purchase(self):
        result = plan(1200, [(300, 4), (470, 3), (700, 2), (960, 5)])
        self.assertEqual([(p.offer.position / MILE, p.gallons) for p in result.purchases], [(470, 20), (700, 50)])
        self.assertEqual((result.cash, result.gallons, result.total), (160, 120, 335))

    def test_partial_top_up_and_coincident_prices(self):
        result = plan(800, [(200, 4), (200, 3), (200, 3), (600, 2)])
        self.assertEqual([(p.offer.station.price, p.gallons) for p in result.purchases], [(3, 10), (2, 20)])
        self.assertEqual(result.cash, 70)

    def test_round_each_charge_before_adding(self):
        result = plan(510, [(400, "2.005")], "3.0001")
        self.assertEqual((result.initial_cost, result.cash, result.total), (D("150.01"), D("2.01"), D("152.02")))

    def test_all_small_routes_against_independent_oracle(self):
        for end in range(1, 11):
            for size in range(min(4, end - 1) + 1):
                for positions in combinations(range(1, end), size):
                    for prices in product((2, 3, 4), repeat=size):
                        stops = list(zip(positions, prices))
                        expected = exhaustive(end, stops)
                        try:
                            result = plan(100 * end, [(100 * p, c) for p, c in stops])
                        except CoverageError:
                            self.assertIsNone(expected, (end, stops))
                            continue
                        paid = sum(p.gallons * p.offer.station.price for p in result.purchases)
                        self.assertEqual(paid, expected, (end, stops))
                        fuel, last = 50, 0
                        for purchase in result.purchases:
                            mile = purchase.offer.position / MILE
                            fuel -= (mile - last) / 10
                            self.assertGreaterEqual(fuel, 0)
                            self.assertGreater(purchase.gallons, 0)
                            fuel += purchase.gallons
                            self.assertLessEqual(fuel, 50)
                            last = mile
                        self.assertEqual(fuel - (100 * end - last) / 10, max(0, 50 - 10 * end))
