"""Read-only market analysis using the sales report's receipt scope."""
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta

from country_names import normalize_country
from fx_rates import payment_to_usd


@dataclass
class Totals:
    usd: float = 0
    orders: set = field(default_factory=set)
    customers: set = field(default_factory=set)
    receipts: int = 0

    def add(self, pi, amount):
        self.usd += amount
        self.orders.add(pi.id)
        self.customers.add(pi.customer_id)
        self.receipts += 1


def ranges(today):
    prior = today.replace(day=1) - timedelta(days=1)
    start = today.replace(month=1, day=1)
    return {
        '本月': (today.replace(day=1), today),
        '上月': (prior.replace(day=1), prior),
        '本季度': (today.replace(month=1 + (today.month-1)//3*3, day=1), today),
        '今年': (start, today),
        '去年': (start.replace(year=start.year-1), start-timedelta(days=1)),
        '全部': (None, None),
    }


def period_name(day, unit):
    if unit == 'quarter':
        return f'{day.year} Q{(day.month-1)//3+1}'
    return day.isoformat()[:{'year': 4, 'month': 7, 'day': 10}[unit]]


def ranked(groups):
    return sorted(groups.items(), key=lambda item: (-item[1].usd, item[0]))


def summarize(rows, unit, country, salesperson):
    total = Totals()
    markets, team, buyers, periods = (defaultdict(Totals) for _ in range(4))
    leaders = defaultdict(lambda: defaultdict(Totals))
    countries, sellers = set(), set()
    for payment, pi, received in rows:
        market = normalize_country(pi.customer.country if pi.customer else '') or '未填写'
        seller = pi.salesperson or '未分配'
        countries.add(market)
        sellers.add(seller)
        if (country and country != market) or (salesperson and salesperson != seller):
            continue
        day = date.fromisoformat(received) if isinstance(received, str) else received
        period = period_name(day, unit)
        amount = payment_to_usd(payment, pi)
        buyer = (pi.customer.name if pi.customer else '未知客户', market, pi.customer_id, bool(pi.customer and not pi.customer.deleted_at))
        for group in (total, markets[market], team[seller], buyers[buyer],
                      periods[period]):
            group.add(pi, amount)
        if market != '未填写':
            leaders[period][market].add(pi, amount)
    return dict(total=total, markets=ranked(markets), team=ranked(team),
                buyers=ranked(buyers)[:10], countries=sorted(countries | ({country} if country else set())),
                sellers=sorted(sellers | ({salesperson} if salesperson else set())),
                market_count=len(set(markets) - {'未填写'}),
                periods=[(key, periods[key], ranked(leaders[key])[:3]) for key in sorted(periods, reverse=True)],
                peak=max((p.usd for p in periods.values()), default=0))
