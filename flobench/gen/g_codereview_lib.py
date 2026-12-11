"""Library of correct, realistic Python functions for the code-review generators.

Each `Fn` holds the source of one function (ASCII only), its docstring is the specification,
and `tests` are hand-written (args, expected) pairs that the source must satisfy. The bug
generators (g_codereview_findbug.py) inject one mutation and execute original and mutant on
these inputs. Every test input is inside the domain the docstring defines.

This module registers no generator; it is only data plus a tiny runner.
"""
from __future__ import annotations

import builtins
import copy
import sys
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable


class Raises:
    """Expected outcome: the call raises this exception type."""

    def __init__(self, exc: type[BaseException]):
        self.name = exc.__name__

    def __repr__(self) -> str:
        return f"Raises({self.name})"


@dataclass(frozen=True)
class Fn:
    name: str
    module: str
    src: str
    tests: tuple  # of (args tuple | zero-arg callable returning args, expected | Raises)
    imports: tuple = ()
    deps: tuple = ()  # other library functions this one calls (shown before it)
    same_type: tuple = ()  # groups of local names of the same type (wrong-variable mutations)
    herrings: tuple = ()  # (old_stripped_line, new_stripped_line): equivalent, suspicious-looking rewrites
    custom: tuple = ()  # (old_stripped_line, new_stripped_line, subtlety_class, label)

    @property
    def n_lines(self) -> int:
        return len(self.src.strip("\n").split("\n"))


def _scripted(responses):
    queue = list(responses)

    def call():
        return queue.pop(0)  # IndexError once the script runs out

    return call


def _src(text: str) -> str:
    import textwrap

    s = textwrap.dedent(text).strip("\n")
    assert s.isascii(), "library source must be ASCII (ast columns are byte offsets)"
    return s


D = date
_INH = {"admin": ["editor"], "editor": ["viewer"]}
_RES = {"owner_id": 7, "acl": {"read": ["viewer"], "write": ["editor"], "transfer": ["viewer"]}}
_RESOURCES = [
    {"id": "r1", "owner_id": 7, "acl": {"read": ["viewer"]}},
    {"id": "r2", "owner_id": 7, "acl": {"read": ["admin"]}},
    {"id": "r3", "owner_id": 1, "acl": {}},
    {"id": "r4", "owner_id": 9, "acl": {"read": ["viewer"], "write": ["viewer"]}},
    {"id": "r5", "owner_id": 9, "acl": {"write": ["viewer"]}},
]
_ROWS = [
    {"team": "a", "pts": 3}, {"team": "b", "pts": 5}, {"team": "a", "pts": 4},
    {"pts": 9}, {"team": "b"}, {"team": "c", "pts": 1},
]

LIBRARY: tuple[Fn, ...] = (
    # ------------------------------------------------------------------ billing
    Fn(
        name="parse_amount", module="billing",
        src=_src('''
            def parse_amount(text):
                """Parse a money string into an integer number of cents.

                Surrounding whitespace is ignored. A leading '-' or wrapping
                parentheses (never both) make the amount negative. Then come an
                optional '$', digits with optional ',' thousands separators, and
                optionally '.' followed by one or two decimal digits.
                Examples: "1,234.5" -> 123450, "(12.00)" -> -1200, "-$0.07" -> -7,
                "$3" -> 300. Anything else raises ValueError, including three or
                more decimals.
                """
                s = text.strip()
                negative = False
                if s.startswith("(") and s.endswith(")"):
                    negative = True
                    s = s[1:-1].strip()
                elif s.startswith("-"):
                    negative = True
                    s = s[1:]
                if s.startswith("$"):
                    s = s[1:]
                s = s.replace(",", "")
                whole, _, frac = s.partition(".")
                if not whole.isdigit() or (frac and not frac.isdigit()):
                    raise ValueError(f"bad amount: {text!r}")
                if len(frac) > 2:
                    raise ValueError(f"too many decimals: {text!r}")
                cents = int(whole) * 100 + int(frac.ljust(2, "0"))
                return -cents if negative else cents
        '''),
        tests=(
            (("1,234.5",), 123450), (("(12.00)",), -1200), (("-$0.07",), -7), (("$3",), 300),
            ((" 42.10 ",), 4210), (("1.234",), Raises(ValueError)), (("abc",), Raises(ValueError)),
            (("0.5",), 50), (("$1,000,000",), 100000000), (("( 8.25 )",), -825), (("12.3x",), Raises(ValueError)),
        ),
        same_type=(("whole", "frac", "s"),),
        herrings=(
            ('if len(frac) > 2:', 'if len(frac) >= 3:'),
            ('cents = int(whole) * 100 + int(frac.ljust(2, "0"))', 'cents = int(whole) * 100 + int((frac + "00")[:2])'),
        ),
        custom=(
            ('whole, _, frac = s.partition(".")', 'whole, _, frac = s.rpartition(".")', 3, "wrong_method"),
            ('s = text.strip()', 's = text.lstrip()', 3, "wrong_method"),
        ),
    ),
    Fn(
        name="apply_discount", module="billing",
        src=_src('''
            def apply_discount(subtotal_cents, percent, cap_cents=None):
                """Return the discount in cents for an order.

                The discount is `percent` percent of the subtotal, rounded down to
                a whole cent. If `cap_cents` (>= 0) is given, the discount is at
                most that much. A subtotal of zero or less (a refund) gets no
                discount. `percent` is a number from 0 to 100 and may be a float.
                """
                if subtotal_cents <= 0 or percent <= 0:
                    return 0
                discount = subtotal_cents * percent // 100
                if cap_cents is not None:
                    discount = min(discount, cap_cents)
                return max(0, min(discount, subtotal_cents))
        '''),
        tests=(
            ((10000, 15), 1500), ((10000, 15, 1000), 1000), ((999, 10), 99), ((0, 50), 0), ((-500, 10), 0),
            ((1999, 12.5), 249), ((300, 100, None), 300), ((250, 10, 0), 0), ((5000, 0), 0), ((7, 50, 100), 3),
        ),
        same_type=(("subtotal_cents", "cap_cents", "discount"),),
        herrings=(('if subtotal_cents <= 0 or percent <= 0:', 'if subtotal_cents < 1 or percent <= 0:'),),
    ),
    Fn(
        name="allocate_cents", module="billing",
        src=_src('''
            def allocate_cents(total_cents, weights):
                """Split `total_cents` into integer parts proportional to `weights`.

                Each part starts as floor(total_cents * w / sum(weights)). The cents
                left over are then handed out one each to the parts with the
                largest fractional remainders; ties go to the earlier position.
                The parts always add up to `total_cents`. `total_cents` >= 0 and
                every weight is a positive integer.
                """
                weight_sum = sum(weights)
                parts = []
                remainders = []
                for i, w in enumerate(weights):
                    share, rem = divmod(total_cents * w, weight_sum)
                    parts.append(share)
                    remainders.append((rem, i))
                leftover = total_cents - sum(parts)
                remainders.sort(key=lambda r: (-r[0], r[1]))
                for _, i in remainders[:leftover]:
                    parts[i] += 1
                return parts
        '''),
        tests=(
            ((100, [1, 1, 1]), [34, 33, 33]), ((1000, [1, 2, 3, 4]), [100, 200, 300, 400]),
            ((10, [3, 3, 4]), [3, 3, 4]), ((7, [1, 1]), [4, 3]), ((5, [2, 3, 1]), [2, 2, 1]),
            ((0, [5, 5]), [0, 0]), ((101, [3, 1]), [76, 25]), ((2, [1, 1, 1]), [1, 1, 0]),
        ),
        same_type=(("total_cents", "weight_sum", "leftover"), ("share", "rem")),
        herrings=(('leftover = total_cents - sum(parts)', 'leftover = total_cents - sum(parts)  # always < len(weights)'),),
    ),
    Fn(
        name="invoice_total", module="billing", deps=("parse_amount", "apply_discount"),
        src=_src('''
            def invoice_total(lines, percent=0, cap_cents=None, tax_bp=0):
                """Total an invoice; return a dict of integer cent amounts.

                `lines` is a list of (amount_text, quantity) pairs: amount_text is
                parsed with parse_amount and quantity is a positive integer.
                  subtotal = sum of amount * quantity
                  discount = apply_discount(subtotal, percent, cap_cents)
                  tax      = (subtotal - discount) * tax_bp / 10000, rounded half
                             up to a whole cent; 0 when subtotal - discount <= 0
                             (1 basis point = 0.01%)
                  total    = subtotal - discount + tax
                """
                subtotal = 0
                for amount_text, quantity in lines:
                    subtotal += parse_amount(amount_text) * quantity
                discount = apply_discount(subtotal, percent, cap_cents)
                taxable = subtotal - discount
                tax = 0
                if taxable > 0:
                    tax = (taxable * tax_bp + 5000) // 10000
                return {
                    "subtotal": subtotal,
                    "discount": discount,
                    "tax": tax,
                    "total": subtotal - discount + tax,
                }
        '''),
        tests=(
            (([("$10.00", 2), ("4.99", 1)], 10, None, 825), {"subtotal": 2499, "discount": 249, "tax": 186, "total": 2436}),
            (([("(5.00)", 1), ("3.00", 1)], 50, None, 1000), {"subtotal": -200, "discount": 0, "tax": 0, "total": -200}),
            (([("100", 3)], 20, 2500, 1000), {"subtotal": 30000, "discount": 2500, "tax": 2750, "total": 30250}),
            (([("0.05", 1)], 0, None, 1000), {"subtotal": 5, "discount": 0, "tax": 1, "total": 6}),
            (([("1.50", 4), ("0.25", 2)],), {"subtotal": 650, "discount": 0, "tax": 0, "total": 650}),
            (([("2.00", 1)], 100, None, 500), {"subtotal": 200, "discount": 200, "tax": 0, "total": 0}),
            (([("19.99", 3)], 15, 500, 700), {"subtotal": 5997, "discount": 500, "tax": 385, "total": 5882}),
        ),
        same_type=(("subtotal", "taxable", "discount", "tax"),),
        herrings=(('if taxable > 0:', 'if taxable >= 1:'),),
    ),
    # ------------------------------------------------------------------ dates
    Fn(
        name="days_in_month", module="dates",
        src=_src('''
            def days_in_month(year, month):
                """Number of days in `month` (1-12) of `year`.

                Gregorian leap years: divisible by 4, except century years,
                which are leap years only when divisible by 400.
                """
                if month == 2:
                    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
                    return 29 if leap else 28
                if month in (4, 6, 9, 11):
                    return 30
                return 31
        '''),
        tests=(
            ((2024, 2), 29), ((1900, 2), 28), ((2000, 2), 29), ((2023, 2), 28), ((2024, 4), 30),
            ((2024, 12), 31), ((2024, 1), 31), ((2100, 2), 28), ((2023, 9), 30), ((2023, 8), 31),
        ),
        herrings=(('leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)',
                   'leap = year % 400 == 0 or (year % 4 == 0 and year % 100 != 0)'),),
    ),
    Fn(
        name="add_months", module="dates", deps=("days_in_month",), imports=("from datetime import date, timedelta",),
        src=_src('''
            def add_months(d, months):
                """Return the date `months` calendar months after `d` (negative = before).

                If the target month is shorter, the day is clamped to that month's
                last day: add_months(date(2024, 1, 31), 1) == date(2024, 2, 29).
                """
                month_index = d.year * 12 + (d.month - 1) + months
                year, month0 = divmod(month_index, 12)
                month = month0 + 1
                day = min(d.day, days_in_month(year, month))
                return date(year, month, day)
        '''),
        tests=(
            ((D(2024, 1, 31), 1), D(2024, 2, 29)), ((D(2023, 1, 31), 1), D(2023, 2, 28)),
            ((D(2024, 11, 15), 3), D(2025, 2, 15)), ((D(2024, 3, 31), -1), D(2024, 2, 29)),
            ((D(2024, 12, 1), 1), D(2025, 1, 1)), ((D(2024, 1, 10), -1), D(2023, 12, 10)),
            ((D(2024, 5, 31), 0), D(2024, 5, 31)), ((D(2024, 8, 31), 1), D(2024, 9, 30)),
            ((D(2023, 12, 31), 2), D(2024, 2, 29)),
        ),
        same_type=(("year", "month", "month0", "day", "months", "month_index"),),
        herrings=(('month_index = d.year * 12 + (d.month - 1) + months', 'month_index = d.year * 12 + d.month - 1 + months'),),
    ),
    Fn(
        name="business_days", module="dates", imports=("from datetime import date, timedelta",),
        src=_src('''
            def business_days(start, end, holidays=()):
                """Count business days in the half-open range [start, end).

                A business day is Monday to Friday and not in `holidays` (a
                collection of dates). Returns 0 when end <= start.
                """
                if end <= start:
                    return 0
                holiday_set = set(holidays)
                count = 0
                day = start
                while day < end:
                    if day.weekday() < 5 and day not in holiday_set:
                        count += 1
                    day += timedelta(days=1)
                return count
        '''),
        tests=(
            ((D(2024, 1, 1), D(2024, 1, 8)), 5), ((D(2024, 1, 1), D(2024, 1, 1)), 0),
            ((D(2024, 1, 6), D(2024, 1, 8)), 0), ((D(2024, 1, 5), D(2024, 1, 9)), 2),
            ((D(2024, 1, 1), D(2024, 1, 8), [D(2024, 1, 2)]), 4), ((D(2024, 1, 10), D(2024, 1, 3)), 0),
            ((D(2024, 1, 1), D(2024, 1, 15), [D(2024, 1, 6)]), 10), ((D(2024, 1, 4), D(2024, 1, 5)), 1),
        ),
        same_type=(("start", "end", "day"),),
        herrings=(('if day.weekday() < 5 and day not in holiday_set:', 'if day.weekday() not in (5, 6) and day not in holiday_set:'),),
    ),
    Fn(
        name="days_overdue", module="dates",
        src=_src('''
            def days_overdue(due, paid_on, today, grace_days=0):
                """Days a payment is late, after a grace period.

                `paid_on` of None means not paid yet; count as if paid `today`.
                A payment made on or before due + grace_days is not late: 0.
                Otherwise the result is the number of days after `due` (the
                grace period does not reduce the count once it is exceeded).
                """
                paid = paid_on if paid_on is not None else today
                late_by = (paid - due).days
                if late_by <= grace_days:
                    return 0
                return late_by
        '''),
        tests=(
            ((D(2024, 3, 1), D(2024, 3, 1), D(2024, 4, 1)), 0), ((D(2024, 3, 1), D(2024, 3, 4), D(2024, 4, 1), 3), 0),
            ((D(2024, 3, 1), D(2024, 3, 5), D(2024, 4, 1), 3), 4), ((D(2024, 3, 1), None, D(2024, 3, 11), 5), 10),
            ((D(2024, 3, 1), D(2024, 2, 20), D(2024, 4, 1)), 0), ((D(2024, 3, 1), D(2024, 3, 2), D(2024, 4, 1)), 1),
            ((D(2024, 3, 1), None, D(2024, 3, 3), 5), 0),
        ),
        same_type=(("paid", "today", "due", "paid_on"), ("late_by", "grace_days")),
        herrings=(('if late_by <= grace_days:', 'if late_by < grace_days + 1:'),),
    ),
    Fn(
        name="billing_periods", module="dates", deps=("add_months",), imports=("from datetime import date, timedelta",),
        src=_src('''
            def billing_periods(start, count, months_per_period=1):
                """Return `count` consecutive billing periods as (first_day, last_day).

                Period k (0-based) starts on add_months(start, k * months_per_period)
                and ends the day before the next period starts. Clamping always
                works from `start`, never from the previous period, so a plan
                starting on Jan 31 has periods starting Jan 31, Feb 29 (or 28),
                Mar 31, Apr 30, and so on.
                """
                periods = []
                for k in range(count):
                    first = add_months(start, k * months_per_period)
                    nxt = add_months(start, (k + 1) * months_per_period)
                    periods.append((first, nxt - timedelta(days=1)))
                return periods
        '''),
        tests=(
            ((D(2024, 1, 31), 3), [(D(2024, 1, 31), D(2024, 2, 28)), (D(2024, 2, 29), D(2024, 3, 30)),
                                   (D(2024, 3, 31), D(2024, 4, 29))]),
            ((D(2024, 1, 15), 2, 3), [(D(2024, 1, 15), D(2024, 4, 14)), (D(2024, 4, 15), D(2024, 7, 14))]),
            ((D(2024, 1, 1), 0), []),
            ((D(2023, 12, 1), 1), [(D(2023, 12, 1), D(2023, 12, 31))]),
        ),
        same_type=(("start", "first", "nxt"),),
        herrings=(('periods.append((first, nxt - timedelta(days=1)))',
                   'periods.append((first, nxt - timedelta(days=1)))  # not add_months(first, ...): clamp from start'),),
    ),
    # ------------------------------------------------------------------ pagination
    Fn(
        name="page_count", module="pagination",
        src=_src('''
            def page_count(total_items, per_page):
                """Number of pages needed to show `total_items` items, `per_page` per page.

                An empty result still has one (empty) page, so the minimum is 1.
                `per_page` below 1 raises ValueError.
                """
                if per_page < 1:
                    raise ValueError("per_page must be >= 1")
                if total_items <= 0:
                    return 1
                return (total_items + per_page - 1) // per_page
        '''),
        tests=(
            ((0, 10), 1), ((1, 10), 1), ((10, 10), 1), ((11, 10), 2), ((25, 5), 5), ((26, 5), 6),
            ((5, 0), Raises(ValueError)), ((3, 1), 3), ((24, 5), 5),
        ),
        same_type=(("total_items", "per_page"),),
        herrings=(('return (total_items + per_page - 1) // per_page', 'return -(-total_items // per_page)'),),
    ),
    Fn(
        name="paginate", module="pagination", deps=("page_count",),
        src=_src('''
            def paginate(items, page, per_page):
                """Return one page of `items` as a dict.

                Pages are numbered from 1. A page number below 1 is treated as 1
                and one past the last page as the last page (see page_count).
                Keys: "page" (the page actually used), "pages" (page_count),
                "items" (the items on that page), "has_prev", "has_next".
                """
                pages = page_count(len(items), per_page)
                page = max(1, min(page, pages))
                start = (page - 1) * per_page
                end = start + per_page
                return {
                    "page": page,
                    "pages": pages,
                    "items": items[start:end],
                    "has_prev": page > 1,
                    "has_next": page < pages,
                }
        '''),
        tests=(
            ((list(range(1, 24)), 1, 5), {"page": 1, "pages": 5, "items": [1, 2, 3, 4, 5], "has_prev": False, "has_next": True}),
            ((list(range(1, 24)), 5, 5), {"page": 5, "pages": 5, "items": [21, 22, 23], "has_prev": True, "has_next": False}),
            ((list(range(1, 24)), 9, 5), {"page": 5, "pages": 5, "items": [21, 22, 23], "has_prev": True, "has_next": False}),
            ((list(range(1, 24)), 0, 5), {"page": 1, "pages": 5, "items": [1, 2, 3, 4, 5], "has_prev": False, "has_next": True}),
            ((list(range(1, 24)), 3, 5), {"page": 3, "pages": 5, "items": [11, 12, 13, 14, 15], "has_prev": True, "has_next": True}),
            (([], 1, 10), {"page": 1, "pages": 1, "items": [], "has_prev": False, "has_next": False}),
            (([1, 2, 3, 4], 2, 2), {"page": 2, "pages": 2, "items": [3, 4], "has_prev": True, "has_next": False}),
        ),
        same_type=(("page", "pages", "start", "end", "per_page"),),
        herrings=(('page = max(1, min(page, pages))', 'page = min(max(page, 1), pages)'),),
    ),
    Fn(
        name="page_window", module="pagination",
        src=_src('''
            def page_window(current, pages, width=5):
                """Page numbers to show in a pager, as a list.

                Shows `width` consecutive page numbers (all pages if there are
                fewer), as centred on `current` as possible; when `width` is even
                the extra page goes after `current`. The window never goes below 1
                or above `pages`: at the edges it is shifted, not shrunk.
                1 <= current <= pages and width >= 1.
                """
                width = min(width, pages)
                first = current - (width - 1) // 2
                first = max(1, first)
                first = min(first, pages - width + 1)
                return list(range(first, first + width))
        '''),
        tests=(
            ((1, 10, 5), [1, 2, 3, 4, 5]), ((5, 10, 5), [3, 4, 5, 6, 7]), ((10, 10, 5), [6, 7, 8, 9, 10]),
            ((9, 10, 5), [6, 7, 8, 9, 10]), ((2, 3, 5), [1, 2, 3]), ((5, 10, 4), [4, 5, 6, 7]),
            ((1, 1, 5), [1]), ((6, 10, 1), [6]), ((3, 10, 4), [2, 3, 4, 5]), ((2, 10, 5), [1, 2, 3, 4, 5]),
        ),
        same_type=(("current", "pages", "width", "first"),),
        herrings=(('first = min(first, pages - width + 1)', 'first = min(first, pages + 1 - width)'),),
    ),
    Fn(
        name="parse_page_params", module="pagination",
        src=_src('''
            def parse_page_params(params, default_per_page=20, max_per_page=100):
                """Read "page" and "per_page" from a dict of query-string values.

                A missing or non-integer value falls back to page 1 and
                `default_per_page`. per_page is clamped to [1, max_per_page] and
                page is at least 1. Returns (page, per_page) as ints.
                """
                def to_int(value, fallback):
                    try:
                        return int(value)
                    except (TypeError, ValueError):
                        return fallback

                page = to_int(params.get("page"), 1)
                per_page = to_int(params.get("per_page"), default_per_page)
                per_page = max(1, min(per_page, max_per_page))
                return max(page, 1), per_page
        '''),
        tests=(
            (({},), (1, 20)), (({"page": "3", "per_page": "50"},), (3, 50)), (({"page": "x"},), (1, 20)),
            (({"per_page": "500"},), (1, 100)), (({"per_page": "0", "page": "-2"},), (1, 1)),
            (({"page": "2", "per_page": "7"}, 10, 5), (2, 5)), (({"per_page": "abc", "page": "4"}, 15), (4, 15)),
        ),
        same_type=(("page", "per_page", "default_per_page", "max_per_page"),),
        herrings=(('return max(page, 1), per_page', 'return (page if page > 0 else 1), per_page'),),
    ),
    # ------------------------------------------------------------------ retry
    Fn(
        name="backoff_delays", module="retry",
        src=_src('''
            def backoff_delays(attempts, base=0.5, factor=2.0, cap=30.0):
                """Seconds to wait before each retry, as a list of floats.

                There are `attempts` tries in total, so attempts - 1 waits (none
                when attempts <= 1). Wait k (0-based) is base * factor ** k, but
                never more than `cap`.
                """
                delays = []
                for k in range(attempts - 1):
                    delays.append(min(cap, base * factor ** k))
                return delays
        '''),
        tests=(
            ((1,), []), ((0,), []), ((4,), [0.5, 1.0, 2.0]), ((5, 1.0, 3.0, 10.0), [1.0, 3.0, 9.0, 10.0]),
            ((3, 2.0, 1.0, 1.5), [1.5, 1.5]), ((2, 4.0), [4.0]),
        ),
        same_type=(("base", "factor", "cap"),),
        herrings=(('for k in range(attempts - 1):', 'for k in range(attempts - 1):  # attempts tries -> attempts - 1 waits'),),
    ),
    Fn(
        name="should_retry", module="retry",
        src=_src('''
            def should_retry(status, attempt, max_attempts):
                """Decide whether to retry after a failed HTTP call.

                `attempt` is the 1-based number of the attempt that just failed.
                Retry only if attempt < max_attempts and the status is retryable:
                408, 425, 429, or any 5xx status except 501 (Not Implemented) and
                505 (HTTP Version Not Supported). `status` is an int from 100 to 599.
                """
                retryable = (408, 425, 429)
                if attempt >= max_attempts:
                    return False
                if status in retryable:
                    return True
                return 500 <= status <= 599 and status not in (501, 505)
        '''),
        tests=(
            ((503, 1, 3), True), ((503, 3, 3), False), ((501, 1, 3), False), ((505, 1, 3), False),
            ((429, 2, 3), True), ((404, 1, 3), False), ((599, 1, 5), True), ((500, 1, 2), True),
            ((408, 1, 1), False), ((499, 1, 5), False), ((502, 4, 5), True),
        ),
        same_type=(("attempt", "max_attempts", "status"),),
        herrings=(('return 500 <= status <= 599 and status not in (501, 505)',
                   'return status // 100 == 5 and status not in (501, 505)'),),
    ),
    Fn(
        name="run_with_retry", module="retry", deps=("backoff_delays", "should_retry"),
        src=_src('''
            def run_with_retry(call, max_attempts=3, base=0.5):
                """Call `call()` until it succeeds or retries run out.

                `call` returns (status, body); status 200-299 is success. After a
                failed attempt number n (1-based), retry when
                should_retry(status, n, max_attempts) is true, first waiting
                backoff_delays(max_attempts, base)[n - 1] seconds. Waiting is
                simulated: it only adds to the total. Returns
                (status, body, attempts_used, total_wait_seconds) where status and
                body come from the last call.
                """
                delays = backoff_delays(max_attempts, base)
                total_wait = 0.0
                attempt = 0
                while True:
                    attempt += 1
                    status, body = call()
                    if 200 <= status < 300:
                        return status, body, attempt, total_wait
                    if not should_retry(status, attempt, max_attempts):
                        return status, body, attempt, total_wait
                    total_wait += delays[attempt - 1]
        '''),
        tests=(
            (lambda: (_scripted([(503, "x"), (200, "ok")]), 3), (200, "ok", 2, 0.5)),
            (lambda: (_scripted([(503, "a"), (502, "b"), (500, "c")]), 3), (500, "c", 3, 1.5)),
            (lambda: (_scripted([(404, "nf")]),), (404, "nf", 1, 0.0)),
            (lambda: (_scripted([(429, "a"), (429, "b"), (204, "")]), 4, 1.0), (204, "", 3, 3.0)),
            (lambda: (_scripted([(201, "c")]),), (201, "c", 1, 0.0)),
            (lambda: (_scripted([(500, "a"), (501, "b")]), 5), (501, "b", 2, 0.5)),
            (lambda: (_scripted([(300, "r")]), 3), (300, "r", 1, 0.0)),
        ),
        same_type=(("status", "attempt", "max_attempts"),),
        herrings=(('total_wait += delays[attempt - 1]', 'total_wait += delays[attempt - 1]  # attempt is 1-based'),),
    ),
    # ------------------------------------------------------------------ access
    Fn(
        name="effective_roles", module="access",
        src=_src('''
            def effective_roles(roles, inherits):
                """All roles a user has, directly or through inheritance, as a set.

                `inherits` maps a role to the roles it includes, for example
                {"admin": ["editor"], "editor": ["viewer"]}. Inheritance is
                transitive and the mapping may contain cycles.
                """
                result = set()
                stack = list(roles)
                while stack:
                    role = stack.pop()
                    if role in result:
                        continue
                    result.add(role)
                    stack.extend(inherits.get(role, ()))
                return result
        '''),
        tests=(
            ((["admin"], _INH), {"admin", "editor", "viewer"}), ((["viewer"], _INH), {"viewer"}),
            (([], _INH), set()), ((["a"], {"a": ["b"], "b": ["a", "c"]}), {"a", "b", "c"}),
            ((["x", "viewer"], {"x": ["y"]}), {"x", "y", "viewer"}), ((["editor"], _INH), {"editor", "viewer"}),
        ),
        same_type=(("result", "roles"),),
    ),
    Fn(
        name="can_access", module="access", deps=("effective_roles",),
        src=_src('''
            def can_access(user, action, resource, inherits):
                """Decide whether `user` may perform `action` on `resource`.

                user: dict with "id", "roles" (list) and optional "suspended" (bool).
                resource: dict with "owner_id" and "acl", a dict mapping an action
                to the list of roles allowed to do it.
                Rules, first match wins:
                1. A suspended user may do nothing.
                2. "transfer" is allowed exactly when the user's effective roles
                   (see effective_roles) include "admin", owner or not.
                3. The owner may do anything else.
                4. Otherwise the action is allowed if any effective role of the
                   user is listed in acl[action]; an action missing from the acl
                   is allowed to nobody.
                """
                if user.get("suspended", False):
                    return False
                roles = effective_roles(user["roles"], inherits)
                if action == "transfer":
                    return "admin" in roles
                if user["id"] == resource["owner_id"]:
                    return True
                allowed = resource["acl"].get(action, [])
                return any(role in roles for role in allowed)
        '''),
        tests=(
            (({"id": 1, "roles": ["viewer"]}, "read", _RES, _INH), True),
            (({"id": 1, "roles": ["viewer"]}, "write", _RES, _INH), False),
            (({"id": 1, "roles": ["admin"]}, "write", _RES, _INH), True),
            (({"id": 7, "roles": []}, "delete", _RES, _INH), True),
            (({"id": 7, "roles": []}, "transfer", _RES, _INH), False),
            (({"id": 1, "roles": ["viewer"]}, "transfer", _RES, _INH), False),
            (({"id": 2, "roles": ["admin"]}, "transfer", _RES, _INH), True),
            (({"id": 7, "roles": ["admin"], "suspended": True}, "read", _RES, _INH), False),
            (({"id": 1, "roles": ["editor"]}, "delete", _RES, _INH), False),
            (({"id": 3, "roles": ["editor"], "suspended": False}, "read", _RES, _INH), True),
        ),
        same_type=(("roles", "allowed"),),
        herrings=(('allowed = resource["acl"].get(action, [])', 'allowed = resource["acl"].get(action) or []'),),
        custom=(('return any(role in roles for role in allowed)', 'return all(role in roles for role in allowed)', 2, "any_all"),),
    ),
    Fn(
        name="visible_ids", module="access", deps=("can_access",),
        src=_src('''
            def visible_ids(user, resources, inherits, limit=None):
                """Ids of the resources `user` may "read" (see can_access), in input order.

                `resources` is a list of dicts with an "id" key plus the keys
                can_access needs. If `limit` is given, return at most `limit` ids
                (the first ones found); limit=0 returns [].
                """
                found = []
                for res in resources:
                    if limit is not None and len(found) >= limit:
                        break
                    if can_access(user, "read", res, inherits):
                        found.append(res["id"])
                return found
        '''),
        tests=(
            (({"id": 1, "roles": ["viewer"]}, _RESOURCES, _INH), ["r1", "r3", "r4"]),
            (({"id": 1, "roles": ["viewer"]}, _RESOURCES, _INH, 2), ["r1", "r3"]),
            (({"id": 1, "roles": ["viewer"]}, _RESOURCES, _INH, 0), []),
            (({"id": 5, "roles": ["admin"]}, _RESOURCES, _INH), ["r1", "r2", "r4"]),
            (({"id": 9, "roles": []}, _RESOURCES, _INH, 5), ["r4", "r5"]),
            (({"id": 1, "roles": ["viewer"], "suspended": True}, _RESOURCES, _INH), []),
        ),
        herrings=(('if limit is not None and len(found) >= limit:', 'if limit is not None and not len(found) < limit:'),),
    ),
    # ------------------------------------------------------------------ stats
    Fn(
        name="moving_average", module="stats",
        src=_src('''
            def moving_average(values, window):
                """Trailing moving averages of `values` (a list of numbers).

                Result item j is the mean of values[j : j + window], for every j
                where that slice is full, so the result has
                max(0, len(values) - window + 1) items. Uses a running sum.
                `window` >= 1.
                """
                result = []
                running = 0.0
                for i, v in enumerate(values):
                    running += v
                    if i >= window:
                        running -= values[i - window]
                    if i >= window - 1:
                        result.append(running / window)
                return result
        '''),
        tests=(
            (([1, 2, 3, 4, 5], 2), [1.5, 2.5, 3.5, 4.5]), (([1, 2, 3, 4, 5], 5), [3.0]), (([1, 2], 3), []),
            (([4, 8, 6], 1), [4.0, 8.0, 6.0]), (([10, 20, 30, 40], 3), [20.0, 30.0]), (([3, 5, 7, 9], 2), [4.0, 6.0, 8.0]),
        ),
        same_type=(("i", "window"), ("running", "v")),
        herrings=(('if i >= window:', 'if i - window >= 0:'),),
    ),
    Fn(
        name="percentile", module="stats", imports=("import math",),
        src=_src('''
            def percentile(values, p):
                """Nearest-rank percentile of a non-empty list of numbers.

                Sort the values; the rank is ceil(p / 100 * n), but at least 1;
                return the value at that 1-based rank. 0 <= p <= 100.
                """
                ordered = sorted(values)
                n = len(ordered)
                rank = math.ceil(p / 100 * n)
                rank = max(rank, 1)
                return ordered[rank - 1]
        '''),
        tests=(
            (([15, 20, 35, 40, 50], 30), 20), (([15, 20, 35, 40, 50], 40), 20), (([15, 20, 35, 40, 50], 100), 50),
            (([15, 20, 35, 40, 50], 0), 15), (([3, 1, 2], 50), 2), (([7], 95), 7), (([1, 2, 3, 4], 75), 3),
            (([50, 10, 40, 20, 30], 50), 30),
        ),
        same_type=(("rank", "n"),),
        herrings=(('rank = max(rank, 1)', 'rank = rank or 1'),),
    ),
    Fn(
        name="group_totals", module="stats",
        src=_src('''
            def group_totals(rows, key, field, into=None):
                """Sum `field` per value of `key` over `rows` (a list of dicts).

                Rows without `field` count as 0; rows without `key` are skipped.
                If `into` is given, totals are added into that dict and it is
                returned; otherwise a new dict is created on every call.
                """
                if into is None:
                    into = {}
                for row in rows:
                    if key not in row:
                        continue
                    group = row[key]
                    into[group] = into.get(group, 0) + row.get(field, 0)
                return into
        '''),
        tests=(
            ((_ROWS, "team", "pts"), {"a": 7, "b": 5, "c": 1}),
            (([{"team": "c", "pts": 1}], "team", "pts"), {"c": 1}),
            (([{"team": "c", "pts": 1}], "team", "pts", {"c": 10}), {"c": 11}),
            (([], "team", "pts"), {}),
            (([{"x": 1}], "team", "pts"), {}),
        ),
        same_type=(("key", "field"),),
        custom=(('def group_totals(rows, key, field, into=None):', 'def group_totals(rows, key, field, into={}):', 4, "mutable_default"),),
    ),
    Fn(
        name="top_k", module="stats",
        src=_src('''
            def top_k(counts, k):
                """The k entries of `counts` (a dict name -> int) with the highest
                counts, as a list of (name, count) pairs, highest first. Ties are
                broken by name, alphabetically. If k is larger than the number of
                entries, return them all. k >= 1.
                """
                ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
                return ranked[:k]
        '''),
        tests=(
            (({"b": 3, "a": 3, "c": 5}, 2), [("c", 5), ("a", 3)]), (({"x": 1}, 3), [("x", 1)]),
            (({"p": 2, "q": 9, "r": 4}, 1), [("q", 9)]), (({"m": 4, "n": 4, "o": 4}, 3), [("m", 4), ("n", 4), ("o", 4)]),
        ),
    ),
    Fn(
        name="summarize", module="stats", deps=("group_totals", "top_k", "percentile"),
        src=_src('''
            def summarize(rows, key, field, k=3):
                """Summarize `rows` grouped by `key`, summing `field` (see group_totals).

                Returns a dict with:
                  "top":   top_k(totals, k) of the group totals
                  "p50":   percentile of the group totals at p=50 (None if no groups)
                  "share": the top group's total as a percentage of the sum of all
                           group totals, rounded with round(x, 1); 0.0 if that
                           sum is 0; None if there are no groups
                k >= 1.
                """
                totals = group_totals(rows, key, field)
                if not totals:
                    return {"top": [], "p50": None, "share": None}
                top = top_k(totals, k)
                grand = sum(totals.values())
                share = round(100 * top[0][1] / grand, 1) if grand else 0.0
                return {"top": top, "p50": percentile(list(totals.values()), 50), "share": share}
        '''),
        tests=(
            ((_ROWS, "team", "pts", 2), {"top": [("a", 7), ("b", 5)], "p50": 5, "share": 53.8}),
            (([], "team", "pts"), {"top": [], "p50": None, "share": None}),
            (([{"team": "x", "pts": 0}], "team", "pts"), {"top": [("x", 0)], "p50": 0, "share": 0.0}),
            (([{"g": "u", "v": 2}, {"g": "w", "v": 6}, {"g": "u", "v": 1}], "g", "v", 1), {"top": [("w", 6)], "p50": 3, "share": 66.7}),
        ),
        same_type=(("totals", "top"),),
    ),
    # ------------------------------------------------------------------ text
    Fn(
        name="wrap_words", module="text",
        src=_src('''
            def wrap_words(text, width):
                """Greedy word wrap; returns a list of lines.

                Words are separated by runs of whitespace. Each line holds as many
                words as fit, joined by single spaces, with length <= width. A
                word longer than `width` goes on a line of its own (it is not
                split). Empty or blank text gives [].
                """
                lines = []
                current = ""
                for word in text.split():
                    if not current:
                        current = word
                    elif len(current) + 1 + len(word) <= width:
                        current += " " + word
                    else:
                        lines.append(current)
                        current = word
                if current:
                    lines.append(current)
                return lines
        '''),
        tests=(
            (("the quick brown fox jumps", 10), ["the quick", "brown fox", "jumps"]), (("aaaa bbbb", 9), ["aaaa bbbb"]),
            (("aaaa bbbb", 8), ["aaaa", "bbbb"]), (("", 5), []), (("supercalifragilistic is long", 6), ["supercalifragilistic", "is", "long"]),
            (("  a   b  ", 3), ["a b"]), (("one two three", 100), ["one two three"]),
        ),
        same_type=(("current", "word"),),
        herrings=(('elif len(current) + 1 + len(word) <= width:', 'elif len(current) + len(word) < width:'),),
    ),
    Fn(
        name="slugify", module="text", imports=("import re",),
        src=_src('''
            def slugify(title, max_len=40):
                """URL slug for `title`.

                Lowercase the title; every run of characters other than a-z and
                0-9 becomes a single '-'; no leading or trailing '-'. If the slug is
                longer than max_len, cut it to its first max_len characters and
                then strip any trailing '-'.
                """
                slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
                if len(slug) > max_len:
                    slug = slug[:max_len].rstrip("-")
                return slug
        '''),
        tests=(
            (("Hello, World!",), "hello-world"), (("A very long title that goes on and on", 12), "a-very-long"),
            (("abc", 3), "abc"), (("abcd-efgh", 5), "abcd"), (("---",), ""), (("  Spaces   and__under  ",), "spaces-and-under"),
            (("abcdef", 4), "abcd"),
        ),
        herrings=(('slug = slug[:max_len].rstrip("-")', 'slug = slug[:max_len].rstrip("-")  # cut first, then strip'),),
        custom=(('slug = slug[:max_len].rstrip("-")', 'slug = slug.rstrip("-")[:max_len]', 3, "order_swap"),),
    ),
    Fn(
        name="parse_query", module="text",
        src=_src('''
            def parse_query(qs):
                """Parse a URL query string into a dict mapping key -> list of values.

                Pairs are separated by '&'; empty pairs are ignored. Each pair is
                split at its FIRST '='; a pair without '=' has the value "". '+'
                means a space, in keys and values. Values of a repeated key are
                kept in order. There is no percent-decoding.
                """
                result = {}
                for pair in qs.split("&"):
                    if not pair:
                        continue
                    key, _, value = pair.partition("=")
                    key = key.replace("+", " ")
                    value = value.replace("+", " ")
                    result.setdefault(key, []).append(value)
                return result
        '''),
        tests=(
            (("a=1&b=2&a=3",), {"a": ["1", "3"], "b": ["2"]}), (("x=1=2&&flag",), {"x": ["1=2"], "flag": [""]}),
            (("q=hello+world",), {"q": ["hello world"]}), (("",), {}), (("a+b=c",), {"a b": ["c"]}),
        ),
        same_type=(("key", "value"),),
        custom=(('key, _, value = pair.partition("=")', 'key, _, value = pair.rpartition("=")', 3, "wrong_method"),),
    ),
    Fn(
        name="truncate", module="text",
        src=_src('''
            def truncate(text, limit, ellipsis="..."):
                """Shorten `text` to at most `limit` characters.

                Text of length <= limit is returned unchanged. If limit is
                smaller than len(ellipsis), return ellipsis[:limit]. Otherwise
                keep the first limit - len(ellipsis) characters; if that kept part
                has a space at an index greater than 0, cut it at the last such
                space (dropping the space and everything after it); then append
                the ellipsis.
                """
                if len(text) <= limit:
                    return text
                if limit < len(ellipsis):
                    return ellipsis[:limit]
                keep = text[: limit - len(ellipsis)]
                space = keep.rfind(" ")
                if space > 0:
                    keep = keep[:space]
                return keep + ellipsis
        '''),
        tests=(
            (("hello world", 20), "hello world"), (("hello world", 11), "hello world"), (("hello world foo", 12), "hello..."),
            (("abcdefghij", 8), "abcde..."), (("hello", 2), ".."), (("a bcdefgh", 6), "a..."), ((" abcdefgh", 6), " ab..."),
            (("hello world", 10, "~"), "hello~"), (("abcdef", 3), "..."),
        ),
        same_type=(("keep", "text"), ("space", "limit")),
        herrings=(('keep = text[: limit - len(ellipsis)]', 'keep = text[: limit - len(ellipsis)]  # room left for the ellipsis'),),
    ),
)

# ---------------------------------------------------------------------- tier 1: beginner scripts (5-15 lines)
BEGINNER: tuple[Fn, ...] = (
    Fn(
        name="average", module="beginner",
        src=_src('''
            def average(numbers):
                """Return the average (mean) of a list of numbers, or 0 for an empty list."""
                if len(numbers) == 0:
                    return 0
                total = 0
                for n in numbers:
                    total = total + n
                return total / len(numbers)
        '''),
        tests=(
            (([2, 4, 6],), 4.0), (([],), 0), (([5],), 5.0), (([1, 2],), 1.5), (([10, 0, 5, 5],), 5.0),
        ),
    ),
    Fn(
        name="letter_grade", module="beginner",
        src=_src('''
            def letter_grade(score):
                """Turn a test score (0-100) into a letter: 90 or more is "A", 80 or
                more is "B", 70 or more is "C", 60 or more is "D", anything lower is "F"."""
                if score >= 90:
                    return "A"
                elif score >= 80:
                    return "B"
                elif score >= 70:
                    return "C"
                elif score >= 60:
                    return "D"
                else:
                    return "F"
        '''),
        tests=(
            ((95,), "A"), ((90,), "A"), ((89,), "B"), ((80,), "B"), ((75,), "C"), ((70,), "C"), ((60,), "D"),
            ((59,), "F"), ((0,), "F"), ((100,), "A"),
        ),
    ),
    Fn(
        name="shopping_total", module="beginner",
        src=_src('''
            def shopping_total(prices, quantities):
                """Total cost of a shopping list: prices[i] times quantities[i],
                added up over every item. Both lists have the same length."""
                total = 0
                for i in range(len(prices)):
                    total += prices[i] * quantities[i]
                return total
        '''),
        tests=(
            (([2, 3], [1, 4]), 14), (([], []), 0), (([5], [3]), 15), (([1, 2, 3], [1, 1, 1]), 6), (([10, 1], [0, 7]), 7),
        ),
    ),
    Fn(
        name="count_passed", module="beginner",
        src=_src('''
            def count_passed(scores, pass_mark=50):
                """Count how many scores are at or above the pass mark."""
                count = 0
                for s in scores:
                    if s >= pass_mark:
                        count += 1
                return count
        '''),
        tests=(
            (([50, 49, 80],), 2), (([],), 0), (([10, 20], 30), 0), (([30, 30], 30), 2), (([100],), 1),
        ),
    ),
    Fn(
        name="largest", module="beginner",
        src=_src('''
            def largest(numbers):
                """Return the largest number in a non-empty list."""
                best = numbers[0]
                for n in numbers[1:]:
                    if n > best:
                        best = n
                return best
        '''),
        tests=(
            (([3, 9, 2],), 9), (([-5, -2, -9],), -2), (([7],), 7), (([1, 2, 3, 4],), 4), (([4, 4, 1],), 4),
        ),
    ),
    Fn(
        name="describe_temperature", module="beginner",
        src=_src('''
            def describe_temperature(celsius):
                """Describe a temperature in Celsius: below 0 is "freezing", from 0 up
                to (not including) 15 is "cold", from 15 up to (not including) 25 is
                "mild", and 25 or more is "hot"."""
                if celsius < 0:
                    return "freezing"
                if celsius < 15:
                    return "cold"
                if celsius < 25:
                    return "mild"
                return "hot"
        '''),
        tests=(
            ((-1,), "freezing"), ((0,), "cold"), ((14,), "cold"), ((15,), "mild"), ((24.5,), "mild"), ((25,), "hot"),
            ((30,), "hot"), ((-10,), "freezing"),
        ),
    ),
)

# ---------------------------------------------------------------------- tier 2: office scripts
OFFICE: tuple[Fn, ...] = (
    Fn(
        name="total_by_category", module="office",
        src=_src('''
            def total_by_category(csv_lines):
                """Add up the amounts per category from CSV lines "date,category,amount".

                The first line is a header and is skipped; blank lines are skipped.
                Returns a dict mapping each category to its total, rounded with
                round(total, 2).
                """
                totals = {}
                for line in csv_lines[1:]:
                    if not line.strip():
                        continue
                    date_text, category, amount = line.split(",")
                    totals[category] = totals.get(category, 0) + float(amount)
                return {cat: round(value, 2) for cat, value in totals.items()}
        '''),
        tests=(
            ((["date,category,amount", "2024-01-02,food,12.50", "2024-01-03,travel,30", "2024-01-05,food,7.25", ""],),
             {"food": 19.75, "travel": 30.0}),
            ((["date,category,amount"],), {}),
            ((["date,category,amount", "2024-02-01,a,1.10", "2024-02-02,a,2.20"],), {"a": 3.3}),
            ((["date,category,amount", "2024-03-01,x,5", "   ", "2024-03-02,y,0.5"],), {"x": 5.0, "y": 0.5}),
        ),
        same_type=(("date_text", "category", "amount"),),
    ),
    Fn(
        name="overtime_pay", module="office",
        src=_src('''
            def overtime_pay(hours, rate, threshold=40):
                """Weekly pay. Hours up to `threshold` are paid at `rate`; every hour
                above the threshold is paid at 1.5 times `rate`."""
                if hours <= threshold:
                    return hours * rate
                extra = hours - threshold
                return threshold * rate + extra * rate * 1.5
        '''),
        tests=(
            ((40, 20), 800), ((45, 20), 950.0), ((10, 15), 150), ((41, 10), 415.0), ((0, 25), 0), ((50, 10, 45), 525.0),
        ),
        same_type=(("hours", "threshold", "extra"),),
    ),
    Fn(
        name="age_on", module="office",
        src=_src('''
            def age_on(birth, on_date):
                """Age in whole years on `on_date` of someone born on `birth` (dates).

                The age goes up on the birthday itself. Someone born on 29 February
                has their birthday on 1 March in years that are not leap years.
                """
                age = on_date.year - birth.year
                birthday_passed = (on_date.month, on_date.day) >= (birth.month, birth.day)
                if not birthday_passed:
                    age -= 1
                return age
        '''),
        tests=(
            ((D(1990, 5, 10), D(2024, 5, 10)), 34), ((D(1990, 5, 10), D(2024, 5, 9)), 33),
            ((D(2000, 2, 29), D(2001, 2, 28)), 0), ((D(2000, 2, 29), D(2001, 3, 1)), 1),
            ((D(2000, 2, 29), D(2004, 2, 29)), 4), ((D(1985, 12, 31), D(2024, 1, 1)), 38),
        ),
        same_type=(("birth", "on_date"),),
    ),
)

# ---------------------------------------------------------------------- tier 5: systems code
_ZEROS = bytes(256)
SYSTEMS: tuple[Fn, ...] = (
    Fn(
        name="read_varint", module="wire",
        src=_src('''
            def read_varint(buf, pos):
                """Decode an unsigned LEB128 varint from bytes `buf` starting at index `pos`.

                Each byte carries 7 bits of the value, least significant group
                first; the high bit (0x80) is set on every byte except the last.
                Returns (value, next_pos). Raises ValueError if `buf` ends before
                the last byte, or if the varint is longer than 10 bytes.
                """
                value = 0
                shift = 0
                for i in range(10):
                    if pos + i >= len(buf):
                        raise ValueError("truncated varint")
                    byte = buf[pos + i]
                    value |= (byte & 0x7F) << shift
                    if byte & 0x80 == 0:
                        return value, pos + i + 1
                    shift += 7
                raise ValueError("varint too long")
        '''),
        tests=(
            ((b"\x00", 0), (0, 1)), ((b"\x7f", 0), (127, 1)), ((b"\x80\x01", 0), (128, 2)), ((b"\xac\x02", 0), (300, 2)),
            ((b"\xff\xff\x03", 0), (65535, 3)), ((b"\x05\x96\x01", 1), (150, 3)), ((b"\x80", 0), Raises(ValueError)),
            ((b"\x80" * 10 + b"\x01", 0), Raises(ValueError)), ((b"\xe5\x8e\x26", 0), (624485, 3)),
            ((b"\x01\x80\x80\x01", 1), (16384, 4)), ((b"\x80\x80\x80\x80\x10", 0), (4294967296, 5)),
            ((b"\xff\xff\xff\xff\x1f", 0), (8589934591, 5)),
        ),
        same_type=(("value", "shift", "pos", "i"),),
        herrings=(('if byte & 0x80 == 0:', 'if not byte & 0x80:'),),
        custom=(('value |= (byte & 0x7F) << shift', 'value |= ((byte & 0x7F) << shift) & 0xFFFFFFFF', 4, "rare_path"),),
    ),
    Fn(
        name="encode_varint", module="wire",
        src=_src('''
            def encode_varint(n):
                """Encode a non-negative int as an unsigned LEB128 varint (bytes); the
                inverse of read_varint."""
                out = bytearray()
                while True:
                    low = n & 0x7F
                    n >>= 7
                    if n:
                        out.append(low | 0x80)
                    else:
                        out.append(low)
                        return bytes(out)
        '''),
        tests=(
            ((0,), b"\x00"), ((127,), b"\x7f"), ((128,), b"\x80\x01"), ((300,), b"\xac\x02"),
            ((624485,), b"\xe5\x8e\x26"), ((16384,), b"\x80\x80\x01"), ((255,), b"\xff\x01"),
        ),
        same_type=(("n", "low"),),
        herrings=(('if n:', 'if n > 0:'),),
    ),
    Fn(
        name="parse_frames", module="wire", deps=("read_varint",),
        src=_src('''
            def parse_frames(buf):
                """Split a byte stream into frames.

                Each frame is a varint payload length L (see read_varint), then one
                type byte, then L payload bytes; L does NOT count the type byte.
                Returns (frames, rest): frames lists (type, payload) for every
                complete frame in order, and rest holds the bytes of a trailing
                incomplete frame (b"" if there is none). A truncated varint at the
                end also counts as an incomplete frame.
                """
                frames = []
                pos = 0
                while pos < len(buf):
                    try:
                        length, body = read_varint(buf, pos)
                    except ValueError:
                        break
                    end = body + 1 + length
                    if end > len(buf):
                        break
                    frames.append((buf[body], buf[body + 1:end]))
                    pos = end
                return frames, buf[pos:]
        '''),
        tests=(
            ((b"\x02\x07ab\x00\x09",), ([(7, b"ab"), (9, b"")], b"")), ((b"\x03\x01xy",), ([], b"\x03\x01xy")),
            ((b"",), ([], b"")), ((b"\x01\x05z\x80",), ([(5, b"z")], b"\x80")), ((b"\x01\x05z\x01",), ([(5, b"z")], b"\x01")),
            ((b"\x00\x02\x01\x03Q",), ([(2, b""), (3, b"Q")], b"")), ((b"\x01\x05z\x01\x06",), ([(5, b"z")], b"\x01\x06")),
        ),
        same_type=(("pos", "body", "end", "length"),),
        herrings=(('end = body + 1 + length', 'end = body + 1 + length  # +1: the type byte'),),
    ),
    Fn(
        name="internet_checksum", module="wire",
        src=_src('''
            def internet_checksum(data):
                """RFC 1071 Internet checksum of `data` (bytes), as an int 0-65535.

                Add up the data as big-endian 16-bit words (an odd final byte is
                padded with a zero byte on its right), fold any carry above 16 bits
                back into the low 16 bits until none is left, and return the ones'
                complement of the sum, masked to 16 bits.
                """
                total = 0
                for i in range(0, len(data) - 1, 2):
                    total += (data[i] << 8) | data[i + 1]
                if len(data) % 2:
                    total += data[-1] << 8
                while total >> 16:
                    total = (total & 0xFFFF) + (total >> 16)
                return ~total & 0xFFFF
        '''),
        tests=(
            ((b"",), 65535), ((b"\x00\x01",), 65534), ((b"\x01",), 65279), ((b"\xff\xff\x00\x01",), 65534),
            ((b"\x00\x01\xf2\x03\xf4\xf5\xf6\xf7",), 8717), ((b"\x12\x34\x56",), 38859), ((b"\x41",), 0xBEFF),
        ),
        custom=(('total += (data[i] << 8) | data[i + 1]', 'total += (data[i + 1] << 8) | data[i]', 4, "endianness"),
                ('total += data[-1] << 8', 'total += data[-1]', 4, "rare_path")),
        herrings=(('while total >> 16:', 'while total > 0xFFFF:'),),
    ),
    Fn(
        name="decode_packet", module="wire", deps=("internet_checksum",),
        src=_src('''
            def decode_packet(buf):
                """Decode one packet: a 2-byte big-endian payload length N, then N
                payload bytes, then the 2-byte big-endian Internet checksum of the
                payload (see internet_checksum). Returns the payload. Raises
                ValueError if buf is not exactly 4 + N bytes long or the checksum
                does not match.
                """
                if len(buf) < 4:
                    raise ValueError("short packet")
                n = (buf[0] << 8) | buf[1]
                if len(buf) != 4 + n:
                    raise ValueError("bad length")
                payload = buf[2:2 + n]
                expected = (buf[2 + n] << 8) | buf[3 + n]
                if internet_checksum(payload) != expected:
                    raise ValueError("bad checksum")
                return payload
        '''),
        tests=(
            ((b"\x00\x00\xff\xff",), b""), ((b"\x00\x02\x00\x01\xff\xfe",), b"\x00\x01"),
            ((b"\x00\x03\x12\x34\x56\x97\xcb",), b"\x12\x34\x56"), ((b"\x00\x03\x12\x34\x56\x97\xcc",), Raises(ValueError)),
            ((b"\x00\x05ab\x00\x00",), Raises(ValueError)), ((b"\x01",), Raises(ValueError)),
            ((b"\x01\x00" + _ZEROS + b"\xff\xff",), _ZEROS), ((b"\x00\x01\x41\xbe\xff",), b"\x41"),
        ),
        same_type=(("n", "expected"),),
        custom=(
            ('n = (buf[0] << 8) | buf[1]', 'n = (buf[1] << 8) | buf[0]', 4, "endianness"),
            ('expected = (buf[2 + n] << 8) | buf[3 + n]', 'expected = (buf[3 + n] << 8) | buf[2 + n]', 4, "endianness"),
        ),
        herrings=(('if len(buf) < 4:', 'if len(buf) <= 3:'),),
    ),
    Fn(
        name="rotl32", module="bits",
        src=_src('''
            def rotl32(x, r):
                """Rotate the 32-bit unsigned value x left by r bits (0 <= r < 32):
                bits shifted out at the top come back in at the bottom."""
                r %= 32
                return ((x << r) | (x >> (32 - r))) & 0xFFFFFFFF
        '''),
        tests=(
            ((1, 1), 2), ((0x80000000, 1), 1), ((0x12345678, 8), 0x34567812), ((0xFFFFFFFF, 5), 0xFFFFFFFF),
            ((1, 0), 1), ((0x80000001, 4), 24),
        ),
        herrings=(('r %= 32', 'r &= 31'),),
    ),
    Fn(
        name="fnv1a_32", module="bits",
        src=_src('''
            def fnv1a_32(data):
                """32-bit FNV-1a hash of `data` (bytes): start from 2166136261; for each
                byte, XOR it into the hash, then multiply by 16777619 modulo 2**32."""
                h = 2166136261
                for b in data:
                    h ^= b
                    h = (h * 16777619) & 0xFFFFFFFF
                return h
        '''),
        tests=(((b"",), 0x811C9DC5), ((b"a",), 0xE40C292C), ((b"foobar",), 0xBF9CF968), ((b"key",), 0x6815C86C)),
    ),
    Fn(
        name="bloom_positions", module="bits", deps=("rotl32", "fnv1a_32"),
        src=_src('''
            def bloom_positions(key, k, m):
                """The k bit positions (each in [0, m)) a Bloom filter uses for `key`
                (bytes): h1 = fnv1a_32(key), h2 = rotl32(h1, 13) | 1, and position j
                is ((h1 + j * h2) mod 2**32) mod m, for j = 0 .. k-1."""
                h1 = fnv1a_32(key)
                h2 = rotl32(h1, 13) | 1
                return [((h1 + j * h2) & 0xFFFFFFFF) % m for j in range(k)]
        '''),
        tests=(
            ((b"", 3, 1000), [261, 432, 899]), ((b"a", 3, 1000), [220, 549, 174]), ((b"foobar", 4, 64), [40, 27, 14, 1]),
            ((b"key", 4, 64), [44, 47, 50, 53]), ((b"a", 1, 7), [3826002220 % 7]),
        ),
        same_type=(("h1", "h2"),),
    ),
    Fn(
        name="bitset_set", module="bits",
        src=_src('''
            def bitset_set(words, i):
                """Set bit i of a bitset stored as a list of 32-bit ints: bit i lives in
                words[i // 32] at position i % 32 (bit 0 is the least significant).
                The list grows with zero words as needed. Returns the list."""
                word = i >> 5
                while len(words) <= word:
                    words.append(0)
                words[word] |= 1 << (i & 31)
                return words
        '''),
        tests=(
            (([], 0), [1]), (([], 33), [0, 2]), (([0], 31), [2147483648]), (([5], 1), [7]), (([0, 0], 63), [0, 2147483648]),
            (([], 32), [0, 1]),
        ),
        herrings=(('word = i >> 5', 'word = i // 32'),),
    ),
    Fn(
        name="bitset_count_range", module="bits",
        src=_src('''
            def bitset_count_range(words, lo, hi):
                """Number of set bits with index in [lo, hi) in a bitset laid out as in
                bitset_set. Bits beyond the end of the list are 0."""
                count = 0
                for i in range(lo, hi):
                    word = i >> 5
                    if word < len(words) and (words[word] >> (i & 31)) & 1:
                        count += 1
                return count
        '''),
        tests=(
            (([0b1011], 0, 4), 3), (([0b1011], 1, 3), 1), (([0xFFFFFFFF, 1], 30, 33), 3), (([1], 0, 100), 1),
            (([0, 4], 34, 35), 1), (([7], 3, 3), 0), (([0x80000000], 31, 32), 1),
        ),
        same_type=(("lo", "hi"),),
        herrings=(('if word < len(words) and (words[word] >> (i & 31)) & 1:',
                   'if word < len(words) and words[word] >> (i & 31) & 1:'),),
    ),
    Fn(
        name="ring_push", module="ring",
        src=_src('''
            def ring_push(ring, item):
                """Append `item` to a ring buffer dict {"buf", "head", "size"}: buf is a
                fixed-size list, head the index of the oldest item, size the number
                of items. When the buffer is full the oldest item is overwritten and
                head moves on. Returns the overwritten item, or None if none was."""
                cap = len(ring["buf"])
                tail = (ring["head"] + ring["size"]) % cap
                dropped = None
                if ring["size"] == cap:
                    dropped = ring["buf"][tail]
                    ring["head"] = (ring["head"] + 1) % cap
                else:
                    ring["size"] += 1
                ring["buf"][tail] = item
                return dropped
        '''),
        tests=(
            (({"buf": [None] * 3, "head": 0, "size": 0}, "a"), None), (({"buf": ["x", "y", "z"], "head": 1, "size": 3}, "w"), "y"),
            (({"buf": ["x", None, "z"], "head": 2, "size": 2}, "w"), None), (({"buf": [1, 2], "head": 0, "size": 2}, 3), 1),
            (({"buf": [1, 2, 3], "head": 2, "size": 3}, 4), 3),
        ),
        same_type=(("cap", "tail"),),
        herrings=(('if ring["size"] == cap:', 'if ring["size"] >= cap:'),),
    ),
    Fn(
        name="ring_pop", module="ring",
        src=_src('''
            def ring_pop(ring):
                """Remove and return the oldest item of a ring buffer (see ring_push).
                Raises IndexError if it is empty."""
                if ring["size"] == 0:
                    raise IndexError("pop from empty ring")
                item = ring["buf"][ring["head"]]
                ring["buf"][ring["head"]] = None
                ring["head"] = (ring["head"] + 1) % len(ring["buf"])
                ring["size"] -= 1
                return item
        '''),
        tests=(
            (({"buf": ["x", "y", "z"], "head": 2, "size": 2},), "z"), (({"buf": [None, None], "head": 0, "size": 0},), Raises(IndexError)),
            (({"buf": ["a", None], "head": 0, "size": 1},), "a"), (({"buf": [5, 6, 7, 8], "head": 1, "size": 4},), 6),
        ),
    ),
    Fn(
        name="ring_items", module="ring",
        src=_src('''
            def ring_items(ring):
                """The items of a ring buffer (see ring_push), oldest first, as a list."""
                cap = len(ring["buf"])
                return [ring["buf"][(ring["head"] + i) % cap] for i in range(ring["size"])]
        '''),
        tests=(
            (({"buf": ["c", "a", "b"], "head": 1, "size": 3},), ["a", "b", "c"]), (({"buf": [1, 2, 3, 4], "head": 3, "size": 2},), [4, 1]),
            (({"buf": [None], "head": 0, "size": 0},), []), (({"buf": [9, 8, 7], "head": 0, "size": 2},), [9, 8]),
        ),
    ),
    Fn(
        name="ring_replay", module="ring", deps=("ring_push", "ring_pop", "ring_items"),
        src=_src('''
            def ring_replay(capacity, ops):
                """Run `ops` on a new, empty ring buffer of `capacity` (>= 1) and report.

                ops is a list of ("push", item) and ("pop",). Returns
                (popped, dropped, final): the items returned by pops, the items
                overwritten by pushes, and ring_items at the end. A pop on an empty
                buffer is skipped and records nothing. Items are never None.
                """
                ring = {"buf": [None] * capacity, "head": 0, "size": 0}
                popped, dropped = [], []
                for op in ops:
                    if op[0] == "push":
                        old = ring_push(ring, op[1])
                        if old is not None:
                            dropped.append(old)
                    elif ring["size"] > 0:
                        popped.append(ring_pop(ring))
                return popped, dropped, ring_items(ring)
        '''),
        tests=(
            ((3, [("push", 1), ("push", 2), ("push", 3), ("push", 4), ("pop",), ("push", 5)]), ([2], [1], [3, 4, 5])),
            ((2, [("pop",), ("push", "a"), ("pop",), ("pop",), ("push", "b"), ("push", "c"), ("push", "d")]), (["a"], ["b"], ["c", "d"])),
            ((1, [("push", 7), ("push", 8), ("push", 9)]), ([], [7, 8], [9])),
            ((4, []), ([], [], [])),
            ((3, [("push", 1), ("pop",), ("push", 2), ("push", 3), ("push", 4), ("push", 5), ("pop",), ("pop",)]), ([1, 3, 4], [2], [5])),
        ),
        same_type=(("popped", "dropped"),),
    ),
    Fn(
        name="schedule_order", module="sched", imports=("import heapq",),
        src=_src('''
            def schedule_order(tasks):
                """Order in which a single worker runs `tasks`, as (name, start, finish).

                tasks is a list of (name, arrival, duration, priority) with int
                times; duration >= 1. The worker starts at time 0. Whenever it is
                free it starts the waiting task (arrival <= now) with the LOWEST
                priority number; ties go to the earlier arrival, then to the earlier
                position in `tasks`. If nothing is waiting it idles until the next
                arrival. A started task runs to completion.
                """
                pending = sorted(range(len(tasks)), key=lambda i: (tasks[i][1], i))
                ready = []
                now = 0
                out = []
                k = 0
                while k < len(pending) or ready:
                    while k < len(pending) and tasks[pending[k]][1] <= now:
                        i = pending[k]
                        heapq.heappush(ready, (tasks[i][3], tasks[i][1], i))
                        k += 1
                    if not ready:
                        now = tasks[pending[k]][1]
                        continue
                    _, _, i = heapq.heappop(ready)
                    name, _, duration, _ = tasks[i]
                    out.append((name, now, now + duration))
                    now += duration
                return out
        '''),
        tests=(
            (([("a", 0, 3, 2), ("b", 1, 1, 1), ("c", 2, 2, 1)],), [("a", 0, 3), ("b", 3, 4), ("c", 4, 6)]),
            (([("x", 5, 2, 0), ("y", 0, 1, 5)],), [("y", 0, 1), ("x", 5, 7)]),
            (([("p", 0, 1, 1), ("q", 0, 1, 1), ("r", 0, 1, 0)],), [("r", 0, 1), ("p", 1, 2), ("q", 2, 3)]),
            (([],), []),
            (([("late", 3, 1, 0), ("early", 0, 5, 9)],), [("early", 0, 5), ("late", 5, 6)]),
            (([("a", 2, 2, 1), ("b", 2, 1, 1), ("c", 0, 1, 3)],), [("c", 0, 1), ("a", 2, 4), ("b", 4, 5)]),
            (([("m", 0, 2, 5), ("n", 1, 2, 5), ("o", 1, 1, 9)],), [("m", 0, 2), ("n", 2, 4), ("o", 4, 5)]),
            (([("a", 0, 5, 1), ("b", 3, 1, 2), ("c", 2, 1, 2)],), [("a", 0, 5), ("c", 5, 6), ("b", 6, 7)]),
        ),
        custom=(('heapq.heappush(ready, (tasks[i][3], tasks[i][1], i))',
                 'heapq.heappush(ready, (tasks[i][3], i, tasks[i][1]))', 4, "rare_path"),),
        same_type=(("now", "duration"), ("k", "i")),
    ),
    Fn(
        name="lru_run", module="lru",
        src=_src('''
            def lru_run(capacity, keys):
                """Simulate an LRU cache holding at most `capacity` (>= 1) keys over a
                sequence of key accesses. A hit makes the key the most recently used;
                a miss inserts it, first evicting the least recently used key if the
                cache is full. Returns (hits, evicted), evicted in eviction order.
                """
                order = []  # least recently used first
                hits = 0
                evicted = []
                for key in keys:
                    if key in order:
                        hits += 1
                        order.remove(key)
                    elif len(order) >= capacity:
                        evicted.append(order.pop(0))
                    order.append(key)
                return hits, evicted
        '''),
        tests=(
            ((2, ["a", "b", "a", "c", "b"]), (1, ["b", "a"])), ((1, ["x", "x", "y", "x"]), (1, ["x", "y"])),
            ((3, []), (0, [])), ((3, [1, 2, 3, 1, 4, 2]), (1, [2, 3])), ((2, ["a", "b", "c", "a"]), (0, ["a", "b"])),
            ((2, ["a", "a", "a"]), (2, [])),
        ),
        same_type=(("order", "evicted"),),
        herrings=(('elif len(order) >= capacity:', 'elif len(order) == capacity:'),),
    ),
)

SYSTEMS_MORE: tuple[Fn, ...] = (
    Fn(
        name="to_signed32", module="bits",
        src=_src('''
            def to_signed32(x):
                """Interpret an unsigned 32-bit value x (0 <= x < 2**32) as a two's-
                complement signed 32-bit int: values from 2**31 up are negative."""
                if x >= 0x80000000:
                    return x - 0x100000000
                return x
        '''),
        tests=(((0,), 0), ((1,), 1), ((0x7FFFFFFF,), 2147483647), ((0x80000000,), -2147483648), ((0xFFFFFFFF,), -1),
               ((0x80000001,), -2147483647)),
        herrings=(('if x >= 0x80000000:', 'if x & 0x80000000:'),),
    ),
    Fn(
        name="sum32_le", module="bits", deps=("to_signed32",),
        src=_src('''
            def sum32_le(data):
                """Add up `data` (bytes) as little-endian unsigned 32-bit words modulo
                2**32 and return the sum as a signed 32-bit int (see to_signed32).
                A final partial word is padded with zero bytes at its high end."""
                total = 0
                for i in range(0, len(data), 4):
                    chunk = data[i:i + 4]
                    word = 0
                    for j, b in enumerate(chunk):
                        word |= b << (8 * j)
                    total = (total + word) & 0xFFFFFFFF
                return to_signed32(total)
        '''),
        tests=(
            ((b"",), 0), ((b"\x01\x00\x00\x00",), 1), ((b"\xff\xff\xff\xff",), -1), ((b"\x00\x00\x00\x80",), -2147483648),
            ((b"\xff\xff\xff\x7f\x01",), -2147483648), ((b"\x01\x02",), 513),
            ((b"\xff\xff\xff\xff\x02\x00\x00\x00",), 1), ((b"\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff\xff",), -3),
        ),
        same_type=(("total", "word"), ("i", "j")),
        herrings=(('word |= b << (8 * j)', 'word += b << (8 * j)'),),
    ),
    Fn(
        name="seq_lt", module="seq",
        src=_src('''
            def seq_lt(a, b):
                """True if 16-bit sequence number a comes before b in RFC 1982 serial
                number arithmetic: a != b and (b - a) mod 65536 is below 32768."""
                return a != b and (b - a) & 0xFFFF < 0x8000
        '''),
        tests=(((1, 2), True), ((2, 1), False), ((65535, 0), True), ((0, 65535), False), ((5, 5), False),
               ((0, 32767), True), ((0, 32768), False), ((40000, 7000), True)),
    ),
    Fn(
        name="reorder", module="seq", deps=("seq_lt",),
        src=_src('''
            def reorder(packets, next_seq):
                """Deliver packets in sequence order through a reordering buffer.

                packets: (seq, payload) pairs in arrival order; seq numbers are 16-bit
                and wrap from 65535 to 0. next_seq is the first one expected. The
                expected packet is delivered at once, followed by any buffered
                packets that are now next in line. A later packet (seq_lt(next_seq,
                seq)) is buffered unless that seq is already buffered; anything else
                (old or duplicate) is dropped. Returns (payloads delivered in order,
                next_seq at the end, number of packets still buffered).
                """
                buffer = {}
                delivered = []
                for seq, payload in packets:
                    if seq == next_seq:
                        delivered.append(payload)
                        next_seq = (next_seq + 1) & 0xFFFF
                        while next_seq in buffer:
                            delivered.append(buffer.pop(next_seq))
                            next_seq = (next_seq + 1) & 0xFFFF
                    elif seq_lt(next_seq, seq) and seq not in buffer:
                        buffer[seq] = payload
                return delivered, next_seq, len(buffer)
        '''),
        tests=(
            (([(1, "a"), (2, "b")], 1), (["a", "b"], 3, 0)), (([(2, "b"), (1, "a")], 1), (["a", "b"], 3, 0)),
            (([(65535, "x"), (1, "z"), (0, "y")], 65535), (["x", "y", "z"], 2, 0)),
            (([(5, "e"), (3, "c"), (4, "d"), (4, "dup")], 3), (["c", "d", "e"], 6, 0)),
            (([(7, "g"), (7, "g2")], 5), ([], 5, 1)), (([(0, "a")], 65534), ([], 65534, 1)),
            (([(65534, "p"), (65535, "q"), (0, "r")], 65534), (["p", "q", "r"], 1, 0)),
            (([(9, "i"), (8, "h")], 10), ([], 10, 0)),
        ),
        same_type=(("seq", "next_seq"), ("delivered", "buffer")),
    ),
    Fn(
        name="token_bucket", module="rate",
        src=_src('''
            def token_bucket(arrivals, rate, burst):
                """Admit or reject requests with a token bucket; returns a list of bools.

                The bucket holds at most `burst` tokens and starts full. Tokens refill
                continuously at `rate` per second, never above `burst`. `arrivals`
                are request times in seconds, in non-decreasing order. A request is
                admitted if at least 1 token is available when it arrives, and then
                uses up 1 token.
                """
                tokens = float(burst)
                last = None
                out = []
                for t in arrivals:
                    if last is not None:
                        tokens = min(burst, tokens + (t - last) * rate)
                    last = t
                    if tokens >= 1:
                        tokens -= 1
                        out.append(True)
                    else:
                        out.append(False)
                return out
        '''),
        tests=(
            (([0, 0, 0], 1.0, 2), [True, True, False]), (([0, 1, 2, 3], 1.0, 1), [True, True, True, True]),
            (([0, 0, 1, 1, 1], 0.5, 2), [True, True, False, False, False]), (([0, 0, 4], 0.5, 2), [True, True, True]),
            (([], 1.0, 3), []), (([0, 0, 0, 2, 2, 2], 0.5, 3), [True, True, True, True, False, False]),
            (([0, 10], 1.0, 1), [True, True]), (([0, 0, 10, 10, 10], 1.0, 2), [True, True, True, True, False]),
        ),
        same_type=(("tokens", "burst"), ("t", "last")),
        custom=(('tokens = min(burst, tokens + (t - last) * rate)', 'tokens = tokens + (t - last) * rate', 4, "rare_path"),),
    ),
)

SYSTEMS_LONG: tuple[Fn, ...] = (
    Fn(
        name="decode_tlv", module="wire", deps=("read_varint",),
        src=_src('''
            def decode_tlv(buf):
                """Decode a record of tag-length-value fields into {field_number: value}.

                Each field starts with one tag byte. The field number is tag >> 2 and
                the tag's low 2 bits give the layout of the value that follows:
                  0: a varint (see read_varint)
                  1: 2 bytes, big-endian unsigned
                  2: 4 bytes, little-endian unsigned
                  3: a varint length L, then L bytes of UTF-8 text
                A field number seen again replaces the earlier value. A truncated
                field raises ValueError (read_varint's ValueError passes through).
                """
                out = {}
                pos = 0
                while pos < len(buf):
                    tag = buf[pos]
                    pos += 1
                    field_no, kind = tag >> 2, tag & 0x03
                    if kind == 0:
                        value, pos = read_varint(buf, pos)
                    elif kind == 1:
                        if pos + 2 > len(buf):
                            raise ValueError("truncated u16")
                        value = (buf[pos] << 8) | buf[pos + 1]
                        pos += 2
                    elif kind == 2:
                        if pos + 4 > len(buf):
                            raise ValueError("truncated u32")
                        value = int.from_bytes(buf[pos:pos + 4], "little")
                        pos += 4
                    else:
                        length, pos = read_varint(buf, pos)
                        if pos + length > len(buf):
                            raise ValueError("truncated text")
                        value = buf[pos:pos + length].decode("utf-8")
                        pos += length
                    out[field_no] = value
                return out
        '''),
        tests=(
            ((b"\x04\x96\x01",), {1: 150}), ((b"\x09\x01\x02",), {2: 258}),
            ((b"\x0e\x01\x00\x00\x80",), {3: 2147483649}), ((b"\x13\x02hi",), {4: "hi"}),
            ((b"\x04\x01\x04\x02",), {1: 2}), ((b"\x09\x01",), Raises(ValueError)), ((b"\x13\x05hi",), Raises(ValueError)),
            ((b"",), {}), ((b"\x04\x05\x09\xff\xfe\x13\x00",), {1: 5, 2: 65534, 4: ""}), ((b"\x0e\x01\x02",), Raises(ValueError)),
            ((b"\x0e\x01\x02\x03\x04\x09\x00\x01",), {3: 0x04030201, 2: 1}),
        ),
        same_type=(("pos", "length", "value"), ("field_no", "kind", "tag")),
        herrings=(('field_no, kind = tag >> 2, tag & 0x03', 'field_no, kind = divmod(tag, 4)'),),
        custom=(('value = (buf[pos] << 8) | buf[pos + 1]', 'value = (buf[pos + 1] << 8) | buf[pos]', 4, "endianness"),
                ('value = int.from_bytes(buf[pos:pos + 4], "little")', 'value = int.from_bytes(buf[pos:pos + 4], "big")',
                 4, "endianness")),
    ),
    Fn(
        name="compact_log", module="log",
        src=_src('''
            def compact_log(entries):
                """Compact a key-value write-ahead log.

                entries: list of (seq, key, value) in log order with strictly
                increasing seq; a value of None is a tombstone (a delete). For every
                key only its last entry survives, and a key whose last entry is a
                tombstone disappears entirely. Survivors keep their (seq, key, value)
                and stay in seq order. Values other than None (0, "", False) are
                ordinary values.
                """
                last = {}
                for i, (seq, key, value) in enumerate(entries):
                    last[key] = i
                out = []
                for i, (seq, key, value) in enumerate(entries):
                    if last[key] != i:
                        continue
                    if value is None:
                        continue
                    out.append((seq, key, value))
                return out
        '''),
        tests=(
            (([(1, "a", 1), (2, "b", 2), (3, "a", 3)],), [(2, "b", 2), (3, "a", 3)]), (([(1, "a", 1), (2, "a", None)],), []),
            (([(1, "a", None), (2, "a", 5)],), [(2, "a", 5)]), (([],), []),
            (([(5, "x", 0), (6, "y", None), (7, "z", 1)],), [(5, "x", 0), (7, "z", 1)]),
            (([(1, "k", "v"), (2, "j", ""), (3, "k", "w")],), [(2, "j", ""), (3, "k", "w")]),
        ),
        same_type=(("i", "seq"),),
        custom=(('if value is None:', 'if not value:', 4, "rare_path"),),
    ),
    Fn(
        name="apply_log", module="log",
        src=_src('''
            def apply_log(snapshot, snapshot_seq, entries):
                """Rebuild key-value state from a snapshot plus a log.

                snapshot: dict taken after applying every entry with seq <=
                snapshot_seq. entries: (seq, key, value) in increasing seq order,
                possibly including entries the snapshot already covers. Only entries
                with seq > snapshot_seq are applied; a None value deletes the key (if
                present). Returns (new dict, highest seq applied, or snapshot_seq if
                none was). The snapshot dict itself is not modified.
                """
                state = dict(snapshot)
                high = snapshot_seq
                for seq, key, value in entries:
                    if seq <= snapshot_seq:
                        continue
                    if value is None:
                        state.pop(key, None)
                    else:
                        state[key] = value
                    high = seq
                return state, high
        '''),
        tests=(
            (({"a": 1}, 2, [(1, "a", 0), (2, "b", 5), (3, "a", 9)]), ({"a": 9}, 3)),
            (({}, 0, [(1, "x", 1), (2, "x", None)]), ({}, 2)),
            (({"k": 1}, 5, [(4, "k", 2), (5, "k", 3)]), ({"k": 1}, 5)), (({"k": 1}, 5, []), ({"k": 1}, 5)),
            (({"a": 1}, 1, [(2, "b", None), (3, "c", 3)]), ({"a": 1, "c": 3}, 3)),
            (({"a": 1}, 3, [(3, "a", None), (4, "b", 2)]), ({"a": 1, "b": 2}, 4)),
        ),
        same_type=(("seq", "snapshot_seq", "high"),),
        herrings=(('if seq <= snapshot_seq:', 'if not seq > snapshot_seq:'),),
    ),
)

LIBRARY = LIBRARY + BEGINNER + OFFICE + SYSTEMS + SYSTEMS_MORE + SYSTEMS_LONG

# Which user tiers (levels) each module serves. Tier 1 everyday, 2 office, 3 builder, 4 engineer, 5 systems.
MODULE_TIERS: dict[str, tuple[int, ...]] = {
    "beginner": (1,),
    "office": (2,),
    "billing": (2, 4),
    "dates": (2, 4),
    "pagination": (3, 4),
    "access": (3, 4),
    "text": (3, 4),
    "retry": (4,),
    "stats": (4,),
    "wire": (5,),
    "bits": (5,),
    "ring": (5,),
    "sched": (5,),
    "lru": (5,),
    "seq": (5,),
    "rate": (5,),
    "log": (5,),
}

BY_NAME: dict[str, Fn] = {f.name: f for f in LIBRARY}
MODULES: dict[str, list[Fn]] = {}
for _f in LIBRARY:
    MODULES.setdefault(_f.module, []).append(_f)


def dep_closure(names) -> list[str]:
    """Names plus their transitive deps, in library order (deps before users)."""
    need: set[str] = set()
    stack = list(names)
    while stack:
        n = stack.pop()
        if n in need:
            continue
        need.add(n)
        stack.extend(BY_NAME[n].deps)
    order = [f.name for f in LIBRARY]
    return sorted(need, key=order.index)


# ---------------------------------------------------------------- runner

class _Budget(Exception):
    pass


STEP_LIMIT = 20000


def _call_with_budget(fn: Callable, args: tuple) -> Any:
    steps = [0]

    def tracer(frame, event, arg):
        if event == "line":
            steps[0] += 1
            if steps[0] > STEP_LIMIT:
                raise _Budget("step limit")
        return tracer

    old = sys.gettrace()
    sys.settrace(tracer)
    try:
        return fn(*args)
    finally:
        sys.settrace(old)


def run_suite(code: str, fn_names) -> dict[tuple[str, int], tuple[str, Any]]:
    """Execute `code` and run the library tests of `fn_names`, in that order, in one namespace.

    Returns {(fn_name, test_index): ("ok", value) | ("exc", exception type name)}.
    Calls share the namespace on purpose, so state leaking between calls (a mutable
    default) shows up. A compile/exec failure maps every test to ("exc", ...).
    """
    ns: dict[str, Any] = {"__builtins__": builtins, "__name__": "flobench_cr_snippet"}
    out: dict[tuple[str, int], tuple[str, Any]] = {}
    try:
        exec(compile(code, "<snippet>", "exec"), ns)
    except Exception as exc:  # noqa: BLE001
        for name in fn_names:
            for i in range(len(BY_NAME[name].tests)):
                out[(name, i)] = ("exc", "exec:" + type(exc).__name__)
        return out
    for name in fn_names:
        fn = ns.get(name)
        for i, (args, _exp) in enumerate(BY_NAME[name].tests):
            a = args() if callable(args) else copy.deepcopy(args)
            try:
                out[(name, i)] = ("ok", _call_with_budget(fn, a))
            except _Budget:
                out[(name, i)] = ("exc", "Timeout")
            except Exception as exc:  # noqa: BLE001
                out[(name, i)] = ("exc", type(exc).__name__)
    return out


def expected_of(name: str, i: int) -> tuple[str, Any]:
    exp = BY_NAME[name].tests[i][1]
    if isinstance(exp, Raises):
        return ("exc", exp.name)
    return ("ok", exp)


def suite_matches_expected(results: dict) -> list[str]:
    """Mismatches between run_suite results and the hand-written expectations."""
    bad = []
    for (name, i), got in results.items():
        if got != expected_of(name, i):
            bad.append(f"{name}#{i}: got {got!r}, expected {expected_of(name, i)!r}")
    return bad


def run_isolated(code: str, keys) -> dict[tuple[str, int], tuple[str, Any]]:
    """Like run_suite, but every (fn_name, test_index) call gets a fresh namespace."""
    out = {}
    for name, i in keys:
        one = run_suite(code, [name])
        out[(name, i)] = one[(name, i)]
    return out


# ---------------------------------------------------------------- fuzzers (valid inputs only)
# Each fuzzer draws arguments inside the docstring's domain, all with the same shape, so a list of
# drawn calls looks near-identical. The verified original is the oracle for these calls.

def _cksum_ref(data: bytes) -> int:
    """Independent RFC 1071 checksum (used only to build valid packets)."""
    if len(data) % 2:
        data = data + b"\x00"
    s = sum(int.from_bytes(data[i:i + 2], "big") for i in range(0, len(data), 2))
    while s > 0xFFFF:
        s = (s & 0xFFFF) + (s >> 16)
    return 0xFFFF - s


def _fz_read_varint(r):
    n = r.randint(1, 8)
    body = [r.randrange(128, 256) for _ in range(n - 1)]
    last = r.randrange(0, 128) if r.random() < 0.9 else r.randrange(128, 256)
    prefix = bytes(r.randrange(256) for _ in range(r.randint(0, 1)))
    return (prefix + bytes(body + [last]), len(prefix))


def _fz_parse_frames(r):
    out = b""
    for _ in range(r.randint(1, 3)):
        n = r.randint(0, 3)
        out += bytes([n, r.randrange(1, 10)]) + bytes(r.randrange(97, 123) for _ in range(n))
    cut = r.choice((0, 0, 1, 2))
    return (out[: len(out) - cut] if cut else out,)


def _fz_decode_packet(r):
    payload = bytes(r.randrange(256) for _ in range(r.randint(0, 5)))
    c = _cksum_ref(payload)
    if r.random() < 0.2:
        c ^= 1 << r.randrange(16)
    return (len(payload).to_bytes(2, "big") + payload + c.to_bytes(2, "big"),)


def _fz_ring_replay(r):
    ops, nxt = [], 1
    for _ in range(r.randint(12, 30)):
        if r.random() < 0.65:
            ops.append(("push", nxt))
            nxt += 1
        else:
            ops.append(("pop",))
    return (r.randint(2, 5), ops)


def _fz_reorder(r):
    start = r.choice((0, 65533, 65534, 65535, r.randrange(65536)))
    n = r.randint(6, 10)
    seqs = [(start + d) & 0xFFFF for d in range(n)]
    r.shuffle(seqs)
    if r.random() < 0.4:
        seqs.append(r.choice(seqs))
    letters = "pqrstuvwxy"
    return ([(s, letters[(s - start) & 0xFFFF] if (s - start) & 0xFFFF < 10 else "z") for s in seqs], start)


def _fz_seq_lt(r):
    a = r.randrange(65536)
    d = r.choice((1, -1, 32767, 32768, -32767, r.randrange(65536)))
    return (a, (a + d) & 0xFFFF)


def _fz_bytes(lo, hi, high_bias=False):
    def f(r):
        return (bytes(r.choice((0, 0xFF, r.randrange(256))) if high_bias else r.randrange(256)
                      for _ in range(r.randint(lo, hi))),)
    return f


def _fz_page_window(r):
    pages = r.randint(1, 20)
    return (r.randint(1, pages), pages, r.randint(1, 7))


def _fz_paginate(r):
    n = r.randint(0, 12)
    per = r.randint(1, 5)
    return (list(range(1, n + 1)), r.randint(-1, n // per + 3), per)


def _fz_business_days(r):
    start = D(2024, 1, r.randint(1, 20))
    end = D(2024, 1, start.day + r.randint(0, 10))
    hol = [D(2024, 1, d) for d in sorted(r.sample(range(1, 31), r.randint(0, 2)))]
    return (start, end, hol)


def _fz_days_overdue(r):
    due = D(2024, 3, 10)
    paid = None if r.random() < 0.25 else D(2024, 3, r.randint(1, 25))
    return (due, paid, D(2024, 3, r.randint(10, 25)), r.randint(0, 5))


def _date_ok(r):
    y, m = r.choice((2023, 2024)), r.randint(1, 12)
    day = r.choice((1, 15, 28, 29, 30, 31))
    while True:
        try:
            return D(y, m, day)
        except ValueError:
            day -= 1


def _fz_decode_tlv(r):
    out = b""
    for _ in range(r.randint(1, 4)):
        field = r.randint(0, 5)
        kind = r.randint(0, 3)
        out += bytes([(field << 2) | kind])
        if kind == 0:
            v = r.randrange(0, 2 ** r.choice((7, 14, 35)))
            while True:
                low, v = v & 0x7F, v >> 7
                out += bytes([low | (0x80 if v else 0)])
                if not v:
                    break
        elif kind == 1:
            out += r.randrange(65536).to_bytes(2, "big")
        elif kind == 2:
            out += r.getrandbits(32).to_bytes(4, "little")
        else:
            text = "".join(r.choice("abxyz") for _ in range(r.randint(0, 3))).encode()
            out += bytes([len(text)]) + text
    if r.random() < 0.15:
        out = out[:-1]
    return (out,)


def _fz_log(r):
    seq, out = 0, []
    for _ in range(r.randint(2, 6)):
        seq += r.randint(1, 2)
        out.append((seq, r.choice("abc"), r.choice((None, 0, 1, 2, "", "v"))))
    return out


_WORDS = ("a", "to", "the", "data", "queue", "packet", "buffer", "on", "is", "late")

FUZZ: dict[str, Callable] = {
    # systems
    "read_varint": _fz_read_varint,
    "encode_varint": lambda r: (r.randrange(0, 2 ** r.choice((7, 14, 21, 28, 35))),),
    "parse_frames": _fz_parse_frames,
    "internet_checksum": _fz_bytes(0, 7),
    "decode_packet": _fz_decode_packet,
    "rotl32": lambda r: (r.getrandbits(32), r.randrange(32)),
    "bitset_count_range": lambda r: (lambda lo: ([r.getrandbits(32) for _ in range(r.randint(1, 3))], lo,
                                                 lo + r.randint(0, 40)))(r.randrange(0, 70)),
    "bloom_positions": lambda r: (bytes(r.randrange(97, 123) for _ in range(r.randint(0, 4))), r.randint(1, 4),
                                  r.choice((7, 64, 100, 1000))),
    "ring_replay": _fz_ring_replay,
    "schedule_order": lambda r: ([(nm, r.randint(0, 12), r.randint(1, 3), r.randint(0, 2))
                                  for nm in "abcdefgh"[: r.randint(5, 8)]],),
    "lru_run": lambda r: (r.randint(2, 4), [r.choice("abcdef") for _ in range(r.randint(12, 25))]),
    "to_signed32": lambda r: (r.choice((r.getrandbits(32), 0x80000000 + r.randint(-2, 2), r.randint(0, 5),
                                        0xFFFFFFFF - r.randint(0, 3))),),
    "sum32_le": _fz_bytes(0, 9, high_bias=True),
    "seq_lt": _fz_seq_lt,
    "reorder": _fz_reorder,
    "decode_tlv": _fz_decode_tlv,
    "compact_log": lambda r: (_fz_log(r),),
    "apply_log": lambda r: (lambda log: ({k: 1 for k in r.sample("abc", r.randint(0, 2))}, r.randint(0, 4), log))(_fz_log(r)),
    "token_bucket": lambda r: (sorted(r.randint(0, 12) for _ in range(r.randint(10, 16))), r.choice((0.5, 1.0, 2.0)),
                               r.randint(1, 3)),
    # engineer tier
    "page_window": _fz_page_window,
    "paginate": _fz_paginate,
    "page_count": lambda r: (r.randint(0, 30), r.randint(1, 8)),
    "business_days": _fz_business_days,
    "days_overdue": _fz_days_overdue,
    "add_months": lambda r: (_date_ok(r), r.randint(-14, 14)),
    "allocate_cents": lambda r: (r.randint(0, 200), [r.randint(1, 5) for _ in range(r.randint(2, 4))]),
    "wrap_words": lambda r: (" ".join(r.choice(_WORDS) for _ in range(r.randint(0, 7))), r.randint(3, 12)),
    "truncate": lambda r: (" ".join(r.choice(_WORDS) for _ in range(r.randint(1, 5))), r.randint(0, 16)),
    "should_retry": lambda r: (r.choice((200, 404, 408, 425, 429, 499, 500, 501, 502, 503, 505, 599)),
                               r.randint(1, 4), r.randint(1, 4)),
    "backoff_delays": lambda r: (r.randint(0, 6), r.choice((0.5, 1.0, 2.0)), r.choice((2.0, 3.0)),
                                 r.choice((2.0, 5.0, 30.0))),
    "moving_average": lambda r: ([r.randint(1, 9) for _ in range(r.randint(0, 6))], r.randint(1, 4)),
}


def run_calls(code: str, name: str, arg_list) -> list[tuple[str, Any]]:
    """Call `name` once per args tuple, each in a fresh namespace of the compiled `code`."""
    compiled = compile(code, "<snippet>", "exec")
    out = []
    for args in arg_list:
        ns: dict[str, Any] = {"__builtins__": builtins, "__name__": "flobench_cr_snippet"}
        exec(compiled, ns)
        try:
            out.append(("ok", _call_with_budget(ns[name], copy.deepcopy(args))))
        except _Budget:
            out.append(("exc", "Timeout"))
        except Exception as exc:  # noqa: BLE001
            out.append(("exc", type(exc).__name__))
    return out


def call_steps(code: str, name: str, args: tuple) -> int:
    """Executed source lines for one call of `name`: how much mental execution the call takes."""
    ns: dict[str, Any] = {"__builtins__": builtins, "__name__": "flobench_cr_snippet"}
    exec(compile(code, "<snippet>", "exec"), ns)
    steps = [0]

    def tracer(frame, event, arg):
        if event == "line":
            steps[0] += 1
            if steps[0] > STEP_LIMIT:
                raise _Budget("step limit")
        return tracer

    old = sys.gettrace()
    sys.settrace(tracer)
    try:
        ns[name](*copy.deepcopy(args))
    except Exception:  # noqa: BLE001
        pass
    finally:
        sys.settrace(old)
    return steps[0]
