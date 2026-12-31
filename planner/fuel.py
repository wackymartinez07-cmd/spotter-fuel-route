"""Distance is also the fuel balance: one gallon buys exactly ten miles of range."""
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP

from .catalog import Station
from .errors import CoverageError

MILE = Decimal("1609.344")
PER_GALLON = MILE * 10
RANGE = MILE * 500


@dataclass(frozen=True, slots=True)
class Offer:
    position: Decimal
    station: Station


@dataclass(frozen=True, slots=True)
class Purchase:
    offer: Offer
    gallons: Decimal
    cost: Decimal


@dataclass(frozen=True, slots=True)
class FuelPlan:
    gallons: Decimal
    initial_cost: Decimal
    purchases: tuple[Purchase, ...]

    @property
    def cash(self):
        return sum((p.cost for p in self.purchases), Decimal("0.00"))

    @property
    def total(self):
        return self.initial_cost + self.cash


def _charge(meters, price):
    return (meters * price / PER_GALLON).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def optimize(distance_m, offers, origin_price):
    """Minimize purchase cost along a fixed, ordered sequence with an initially full tank."""
    # Each offer enters and leaves the stack at most once. The destination is free.
    cheaper = [(distance_m, Decimal(0))]
    targets = []
    for offer in reversed(offers):
        price = offer.station.price
        while cheaper[-1][1] >= price:
            cheaper.pop()
        targets.append(min(RANGE, cheaper[-1][0] - offer.position))
        cheaper.append((offer.position, price))

    balance = RANGE
    previous = Decimal(0)
    purchases = []
    for offer, target in zip(offers, reversed(targets)):
        if not previous <= offer.position <= distance_m:
            raise ValueError("Offers must be in road order and inside the trip.")
        balance -= offer.position - previous
        if balance < 0:
            raise CoverageError()
        if target > balance:
            amount = target - balance
            purchases.append(Purchase(offer, amount / PER_GALLON, _charge(amount, offer.station.price)))
            balance = target
        previous = offer.position
    if distance_m - previous > balance:
        raise CoverageError()
    initial = _charge(min(distance_m, RANGE), origin_price)
    return FuelPlan(distance_m / PER_GALLON, initial, tuple(purchases))
