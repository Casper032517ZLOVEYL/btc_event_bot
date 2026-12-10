from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from math import erf, isfinite, log, sqrt

D = Decimal
ONE = D(1)
ZERO = D(0)
MICRO = D("0.000001")
FEE_UNIT = D("0.00001")
SIDES = ("Up", "Down")


def micros(amount: Decimal) -> int:
    return int((amount / MICRO).to_integral_value(rounding=ROUND_HALF_UP))


def usdc(amount: int) -> Decimal:
    return amount * MICRO


@dataclass(frozen=True)
class Settings:
    starting_cash: float = 1000
    max_stake: float = 20
    max_cash_fraction: float = 0.02
    daily_loss_limit: float = 60
    max_open: int = 2
    min_edge: float = 0.04
    max_spread: float = 0.08
    slippage: float = 0.005
    basis_sigma_bps: float = 5
    min_elapsed_sec: int = 30
    min_remaining_sec: int = 75

    def __post_init__(self):
        for value in vars(self).values():
            if not isfinite(value):
                raise ValueError("配置参数必须是有限数值")
        if not all(0.01 <= value <= 1_000_000_000 for value in (
            self.starting_cash, self.max_stake, self.daily_loss_limit
        )):
            raise ValueError("资金和风险额度须在 0.01 至 10 亿 USDC 之间")
        if not 0 < self.max_cash_fraction <= 1 or not 0 <= self.min_edge < 1:
            raise ValueError("仓位比例须在 (0, 1]，优势阈值须在 [0, 1)")
        if not 0 < self.max_spread < 1 or not 0 <= self.slippage < 1:
            raise ValueError("价差须在 (0, 1)，滑点须在 [0, 1)")
        if self.max_open < 1 or self.basis_sigma_bps <= 0:
            raise ValueError("持仓数量和基差信号误差必须为正")
        if self.min_elapsed_sec < 0 or self.min_remaining_sec < 60:
            raise ValueError("入场等待须非负，距到期须至少 60 秒")


@dataclass(frozen=True)
class Book:
    timestamp: float
    bid: float | None
    asks: list[list[float]]
    min_shares: float
    tick: float


@dataclass(frozen=True)
class Snapshot:
    slug: str
    condition_id: str
    start: int
    end: int
    observed: float
    price_to_beat: float
    opening_proxy: float
    spot: float
    spot_time: float
    sigma_minute: float
    fee_rate: float
    books: dict[str, Book]


@dataclass(frozen=True)
class Fill:
    side: str
    shares: int
    premium: int
    fee: int
    probability: float

    @property
    def cost(self) -> int:
        return self.premium + self.fee

    @property
    def edge(self) -> float:
        return self.probability - float(usdc(self.cost)) / self.shares


def probability_up(snapshot: Snapshot, settings: Settings) -> float:
    minutes = max(1, (snapshot.end - snapshot.observed) / 60)
    log_move = log(snapshot.spot / snapshot.opening_proxy)
    # Variance of a 60-second average of a Brownian price at the end of the window.
    sigma = sqrt(snapshot.sigma_minute**2 * (minutes - 2 / 3)
                 + (settings.basis_sigma_bps / 10_000)**2)
    # Shrink the model probability toward 50% to allow for model error.
    return 0.5 + 0.4 * erf(log_move / (sqrt(2) * sigma))


def simulate_fill(book: Book, side: str, probability: float, fee_rate: float,
                  budget: int, settings: Settings) -> Fill | None:
    if book.bid is None or not book.asks:
        return None
    spread = D(str(book.asks[0][0])) - D(str(book.bid))
    if not ZERO < spread <= D(str(settings.max_spread)):
        return None

    tick = D(str(book.tick))
    rate = D(str(fee_rate))
    remaining = usdc(budget)
    shares = 0
    premium = fee_total = ZERO
    for price, liquidity in book.asks:
        slipped = D(str(price)) + D(str(settings.slippage))
        execution = (slipped / tick).to_integral_value(rounding=ROUND_CEILING) * tick
        if execution >= ONE:
            break
        fee_per_share = rate * execution * (ONE - execution)
        unit_cost = execution + fee_per_share
        if D(str(probability)) - unit_cost < D(str(settings.min_edge)):
            break
        # Reserve rounding room for the fee on this fill.
        affordable = int(max(ZERO, remaining - FEE_UNIT) / unit_cost)
        quantity = min(int(liquidity), affordable)
        if not quantity:
            continue
        leg_premium = quantity * execution
        leg_fee = (quantity * fee_per_share).quantize(FEE_UNIT, rounding=ROUND_HALF_UP)
        premium += leg_premium
        fee_total += leg_fee
        remaining -= leg_premium + leg_fee
        shares += quantity
    if not shares or shares < book.min_shares:
        return None
    return Fill(side, shares, micros(premium), micros(fee_total), probability)


def signal(snapshot: Snapshot, budget: int, settings: Settings) -> tuple[Fill | None, str]:
    if snapshot.observed < snapshot.start + settings.min_elapsed_sec:
        return None, "等待入场窗口"
    if snapshot.observed > snapshot.end - settings.min_remaining_sec:
        return None, "距离到期过近"
    if not snapshot.start <= snapshot.spot_time <= snapshot.observed:
        return None, "BTC 行情时间无效"
    if snapshot.observed - snapshot.spot_time > 10:
        return None, "BTC 行情已过期"
    if set(snapshot.books) != set(SIDES) or any(
        not 0 <= snapshot.observed - book.timestamp <= 8 for book in snapshot.books.values()
    ):
        return None, "合约盘口缺失或已过期"

    up = probability_up(snapshot, settings)
    fills = (
        simulate_fill(snapshot.books[side], side, probability, snapshot.fee_rate, budget, settings)
        for side, probability in zip(SIDES, (up, 1 - up))
    )
    best = max((fill for fill in fills if fill), key=lambda fill: fill.edge, default=None)
    if best is None or best.edge < settings.min_edge:
        return None, "净优势、价差或可成交量未达阈值"
    return best, "模拟成交"
