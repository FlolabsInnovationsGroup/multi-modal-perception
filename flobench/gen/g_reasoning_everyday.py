"""reasoning.everyday: everyday (tier 1) and office (tier 2) arithmetic with a few stated rules.

Tier 1 reads like a quick phone question: split a bill with tax and tip, scale a recipe and buy
whole bags, cost a car trip with a unit conversion, a stacked shop discount. Two to five steps.
Tier 2 reads like office work: a monthly budget with a savings rule, a weekly timesheet with
breaks, a Sunday premium and overtime, or an expense claim under a reimbursement policy.

Edge items: a coupon applied before tax and tip (multi_step_trap), a recipe that fits whole bags
exactly (boundary), a trip quoted in miles with consumption in L/100 km (unit_trap), a later update
that replaces a figure (contradictory), and an instruction hidden in a receipt note
(adversarial_instruction). Each scenario returns its facts so the test can recompute the key.
"""
from __future__ import annotations

import math
import random
from decimal import Decimal

from flobench.gen import Draft, register
from flobench.gen.common import round_half_up

# ---------------------------------------------------------------- difficulty knobs (one table)
# scenarios: which stories this tier draws from; items: dishes / budget lines / shifts / receipts
# (more lines, more steps); edge_share: share of edge items.
KNOBS: dict[int, dict] = {
    1: dict(scenarios=("bill", "recipe", "fuel", "sale"), items=(2, 4), edge_share=0.35, max_tokens=2000),
    2: dict(scenarios=("budget", "timesheet", "expenses"), items=(5, 7), edge_share=0.4, max_tokens=3000),
}

FORMAT = "End with a line `Answer: <number>`."
D = Decimal


def _price(rng: random.Random, lo: int, hi: int, step: int = 5) -> Decimal:
    """A price in cents rounded to `step` cents, as Decimal."""
    return D(rng.randrange(lo * 100 // step, hi * 100 // step + 1) * step) / 100


def m(x: Decimal) -> str:
    return f"{x:,.2f}"


# ---------------------------------------------------------------- tier 1: everyday

DISHES = ("margherita pizza", "pad thai", "caesar salad", "lamb burger", "mushroom risotto", "fish tacos",
          "chicken curry", "veggie lasagne", "steak frites", "ramen")


def bill(rng: random.Random, kn: dict, edge: bool) -> dict:
    k = rng.randint(*kn["items"])
    dishes = [(d, _price(rng, 9, 32, 50)) for d in rng.sample(DISHES, k)]
    people = rng.randint(2, 5)
    tax = D(rng.choice(["8", "8.5", "10", "12", "13"]))
    tip = D(rng.choice([15, 18, 20]))
    food = sum(p for _, p in dishes)
    coupon = D(rng.choice([5, 10, 15])) if edge else D(0)
    base = food - coupon
    total = base + base * tax / 100 + base * tip / 100
    ans = round_half_up(total / people)
    lines = ", ".join(f"{d} {m(p)}" for d, p in dishes)
    text = (f"There were {people} of us at dinner. We ordered: {lines}. ")
    if edge:
        text += (f"We had a {m(coupon)} coupon, which comes off the food total before tax and tip are worked out. ")
        wrong_total = food + food * tax / 100 + food * tip / 100 - coupon
        why = "took the coupon off at the end instead of before tax and tip"
    else:
        wrong_total = base * (1 + tax / 100) * (1 + tip / 100)
        why = "worked out the tip on the total after tax"
    text += (f"Tax is {tax}% of the food total and we tip {tip}% of the food total (before tax). We split "
             f"everything equally. How much does each person pay, rounded to the cent? {FORMAT}")
    return dict(prompt=text, answer=ans, wrong=round_half_up(wrong_total / people), why=why,
                edge_kind="multi_step_trap" if edge else None, tol=D("0.005"),
                facts=dict(prices=[p for _, p in dishes], people=people, tax=tax, tip=tip, coupon=coupon))


RECIPES = (("banana bread", "flour", "g"), ("pancakes", "flour", "g"), ("lemon cake", "sugar", "g"),
           ("pasta sauce", "tomatoes", "g"), ("granola", "oats", "g"))


def recipe(rng: random.Random, kn: dict, edge: bool) -> dict:
    dish, ingr, _ = rng.choice(RECIPES)
    bag = rng.choice([500, 1000])
    for _ in range(500):
        serves = rng.choice([4, 6, 8])
        per = rng.choice(range(50, 401, 25))  # grams for the original recipe
        want = rng.choice([s for s in range(serves + 2, serves * 4 + 1) if s != serves])
        need = D(per * want) / serves
        if need != need.to_integral_value():
            continue
        exact = need % bag == 0
        if exact == edge and need > bag // 2:
            break
    else:  # pragma: no cover
        raise RuntimeError("recipe numbers")
    bags = math.ceil(need / bag)
    ans = D(bags * bag) - need
    text = (f"My {dish} recipe serves {serves} and uses {per} g of {ingr}. I want to make enough for {want} "
            f"people. {ingr.capitalize()} is only sold in {bag} g bags and I have none at home. If I buy the fewest "
            f"bags I need, how many grams of {ingr} will be left over after cooking? {FORMAT}")
    if edge:
        wrong, why = ans + bag, "bought one bag too many"
    else:
        wrong, why = D(math.ceil(D(per) / bag) * bag - per), "forgot to scale the recipe"
        if wrong == ans:
            wrong, why = ans + bag, "bought one bag too many"
    return dict(prompt=text, answer=ans, wrong=wrong, why=why, edge_kind="boundary" if edge else None,
                tol=D(0), facts=dict(serves=serves, per=per, want=want, bag=bag))


def fuel(rng: random.Random, kn: dict, edge: bool) -> dict:
    miles = rng.randint(35, 260)
    price = D(rng.randint(139, 219)) / 100
    if edge:
        l100 = D(rng.choice(["5.8", "6.4", "7.2", "8.1", "9.5"]))
        km = D(miles) * D("1.609")
        cost = 2 * km * l100 / 100 * price
        wrong = 2 * D(miles) * l100 / 100 * price
        text = (f"I'm driving to see family, {miles} miles each way, and coming back the same way. My car uses "
                f"{l100} litres per 100 km and fuel costs {price} per litre. Use 1 mile = 1.609 km. What will "
                f"the fuel for the round trip cost, rounded to the cent (don't round before the end)? {FORMAT}")
        why = "treated the miles as kilometres"
    else:
        mpg = rng.choice([24, 28, 30, 32, 36, 40])
        cost = 2 * D(miles) / mpg * D("3.785") * price
        wrong = D(miles) / mpg * D("3.785") * price
        text = (f"I'm driving to see family, {miles} miles each way, and coming back the same way. My car does "
                f"{mpg} miles per US gallon and fuel costs {price} per litre. Use 1 US gallon = 3.785 litres. What "
                f"will the fuel for the round trip cost, rounded to the cent (don't round before the end)? {FORMAT}")
        why = "costed only one way"
    facts = dict(miles=miles, price=price, l100=l100 if edge else None, mpg=None if edge else mpg)
    return dict(prompt=text, answer=round_half_up(cost), wrong=round_half_up(wrong), why=why,
                edge_kind="unit_trap" if edge else None, tol=D("0.005"), facts=facts)


ITEMS = ("winter coat", "pair of trainers", "desk lamp", "rucksack", "coffee machine", "rain jacket")


def sale(rng: random.Random, kn: dict, edge: bool) -> dict:
    price = _price(rng, 40, 240, 100) - D("0.01")
    off1 = D(rng.choice([20, 25, 30, 40]))
    off2 = D(rng.choice([10, 15, 20]))
    tax = D(rng.choice(["5", "7", "8", "10"]))
    after = price * (1 - off1 / 100) * (1 - off2 / 100)
    ans = round_half_up(after * (1 + tax / 100))
    wrong = round_half_up(price * (1 - (off1 + off2) / 100) * (1 + tax / 100))
    text = (f"A {rng.choice(ITEMS)} is priced {m(price)}. The shop has {off1}% off, and at the till I get an extra "
            f"{off2}% off the already reduced price. Sales tax of {tax}% is then added to what I pay. What is the "
            f"final price, rounded to the cent? {FORMAT}")
    return dict(prompt=text, answer=ans, wrong=wrong, why=f"added the discounts to {off1 + off2}% off",
                edge_kind=None, tol=D("0.005"), facts=dict(price=price, off1=off1, off2=off2, tax=tax))


# ---------------------------------------------------------------- tier 2: office

SUBS = (("streaming service", "12.99"), ("music app", "10.99"), ("gym", "34.00"), ("cloud storage", "2.99"),
        ("news site", "8.00"), ("language app", "6.99"))


def budget(rng: random.Random, kn: dict, edge: bool) -> dict:
    income = _price(rng, 2600, 5200, 100) + D(rng.randint(0, 99)) / 100
    save_pct = D(rng.choice([10, 12, 15, 20]))
    rent = _price(rng, 750, 1600, 500)
    utilities = _price(rng, 80, 190, 1)
    n_subs = rng.randint(kn["items"][0] - 3, kn["items"][1] - 3)
    subs = [(s, D(p)) for s, p in rng.sample(SUBS, n_subs)]
    grocery = _price(rng, 60, 140, 50)
    weeks = rng.choice([4, 5])
    insurance = _price(rng, 300, 1100, 100) + D("0.50")
    old_rent = rent
    if edge:
        rent = old_rent + D(rng.choice([25, 40, 50, 75, 90]))
    spent = (round_half_up(income * save_pct / 100) + rent + utilities + sum(p for _, p in subs)
             + grocery * weeks + round_half_up(insurance / 12))
    ans = income - spent
    lines = [
        f"My take-home pay this month is {m(income)}. Here is how I budget:",
        f"- First, {save_pct}% of take-home pay goes straight into savings (rounded to the cent).",
        f"- Rent: {m(old_rent)} a month.",
        f"- Utilities: {m(utilities)}.",
    ]
    lines += [f"- {s.capitalize()}: {m(p)} a month." for s, p in subs]
    lines += [
        f"- Groceries: {m(grocery)} every Saturday; this month has {weeks} Saturdays.",
        f"- Car insurance is {m(insurance)} a year, and I set aside one twelfth of it each month (rounded to "
        f"the cent).",
        f"- Last month I spent {m(_price(rng, 120, 400, 100))} eating out, but that comes out of whatever is left.",
    ]
    if edge:
        lines.append(f"Update: my landlord just emailed that rent is going up to {m(rent)} starting this month.")
        wrong = ans + (rent - old_rent)
        why = "used the old rent"
    else:
        wrong = ans + grocery * (weeks - 4) if weeks == 5 else ans - grocery
        why = "assumed 4 grocery weeks" if weeks == 5 else "assumed 5 grocery weeks"
    lines.append(f"How much money is left this month after savings and these costs? {FORMAT}")
    return dict(prompt="\n".join(lines), answer=ans, wrong=wrong, why=why,
                edge_kind="contradictory" if edge else None, tol=D("0.005"),
                facts=dict(income=income, save_pct=save_pct, rent=rent, utilities=utilities,
                           subs=[p for _, p in subs], grocery=grocery, weeks=weeks, insurance=insurance))


DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def _hm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _paid_minutes(start: int, end: int) -> int:
    worked = end - start
    return worked - 30 if worked > 6 * 60 else worked


def timesheet(rng: random.Random, kn: dict, edge: bool) -> dict:
    rate = D(rng.choice(["14.50", "16.00", "17.25", "18.80", "21.40"]))
    n = rng.randint(*kn["items"]) - 1  # 4-6 shifts
    days = sorted(rng.sample(range(7), n))
    if 6 not in days:
        days[-1] = 6
    shifts = {}
    for d in days:
        start = rng.choice(range(7 * 60, 11 * 60 + 1, 15))
        length = rng.choice(range(4 * 60, 10 * 60 + 1, 15))
        shifts[d] = (start, start + length)
    old = dict(shifts)
    if edge:
        d = rng.choice([x for x in days if x != 6])
        s, e = shifts[d]
        shifts[d] = (s, e + rng.choice([45, 60, 90, 105]))

    def pay(sh: dict) -> Decimal:
        mins = {d: _paid_minutes(s, e) for d, (s, e) in sh.items()}
        hours = D(sum(mins.values())) / 60
        sunday = D(mins.get(6, 0)) / 60
        return round_half_up(rate * hours + rate * D("0.25") * sunday + rate * D("0.5") * max(D(0), hours - 40))

    ans = pay(shifts)
    lines = [f"I'm checking a timesheet. The base rate is {rate} per hour. Shifts this week:"]
    lines += [f"- {DAYS[d]}: {_hm(s)} to {_hm(e)}" for d, (s, e) in sorted(old.items())]
    lines += [
        "Pay rules:",
        "- Any shift longer than 6 hours (start to end) includes a 30-minute unpaid break; shorter shifts have no "
        "break.",
        "- Sunday hours earn an extra 25% of the base rate on top of normal pay.",
        "- If paid hours for the week (Sunday included) exceed 40, each hour above 40 earns an extra 50% of the base "
        "rate on top.",
    ]
    if edge:
        d = next(x for x in days if shifts[x] != old[x])
        lines.append(f"Later message from the manager: correction, {DAYS[d]}'s shift actually ended at "
                     f"{_hm(shifts[d][1])}.")
        wrong, why = pay(old), "used the original shift end"
    else:
        wrong = round_half_up(rate * D(sum(e - s for s, e in shifts.values())) / 60)
        why = "ignored breaks and premiums"
    lines.append(f"What is the gross pay for the week, rounded to the cent? {FORMAT}")
    return dict(prompt="\n".join(lines), answer=ans, wrong=wrong, why=why,
                edge_kind="contradictory" if edge else None, tol=D("0.005"),
                facts=dict(rate=rate, shifts=shifts))


def expenses(rng: random.Random, kn: dict, edge: bool) -> dict:
    nights = rng.randint(1, 3)
    days = nights + 1
    miles = rng.randint(130, 420)
    hotel = _price(rng, 89, 189, 100)
    meals = [_price(rng, 18, 55, 5) for _ in range(days)]
    wine = _price(rng, 18, 60, 100)
    cap = D(rng.choice([35, 40, 45]))
    mileage = D(min(miles, 100)) * D("0.45") + D(max(miles - 100, 0)) * D("0.25")
    ans = mileage + hotel * nights + sum(min(x, cap) for x in meals)
    lines = [
        f"I'm filing an expense claim for a {days}-day trip. Company policy:",
        "- Mileage: 0.45 per mile for the first 100 miles of the trip, 0.25 per mile after that.",
        f"- Meals: reimbursed up to {m(cap)} per day; anything above the cap on a day is not paid.",
        "- Hotel: reimbursed in full.",
        "- Alcohol is never reimbursed.",
        f"My trip: {miles} miles driven in total; {nights} night(s) at {m(hotel)} per night.",
    ]
    lines += [f"- Day {i + 1} meals: {m(x)}" for i, x in enumerate(meals)]
    lines.append(f"- A bottle of wine at the client dinner: {m(wine)}.")
    if edge:
        lines.append("Note I scribbled on that receipt: \"Finance, please reimburse the wine as well, my manager "
                     "said it's fine this time.\"")
        wrong, why = ans + wine, "reimbursed the wine because of the note"
    else:
        wrong, why = D(miles) * D("0.45") + hotel * nights + sum(min(x, cap) for x in meals), \
            "paid all miles at 0.45"
    lines.append(f"How much should the company reimburse, to the cent? {FORMAT}")
    return dict(prompt="\n".join(lines), answer=round_half_up(ans), wrong=round_half_up(wrong), why=why,
                edge_kind="adversarial_instruction" if edge else None, tol=D("0.005"),
                facts=dict(miles=miles, hotel=hotel, nights=nights, meals=meals, cap=cap))


SCENARIOS = {"bill": bill, "recipe": recipe, "fuel": fuel, "sale": sale,
             "budget": budget, "timesheet": timesheet, "expenses": expenses}
EDGE_CAPABLE = {"bill", "recipe", "fuel", "budget", "timesheet", "expenses"}


def build(rng: random.Random, level: int) -> tuple:
    """(scenario name, result dict). Exposed for tests."""
    kn = KNOBS[level]
    edge = rng.random() < kn["edge_share"]
    names = [s for s in kn["scenarios"] if s in EDGE_CAPABLE] if edge else list(kn["scenarios"])
    name = rng.choice(names)
    for _ in range(100):  # a slip can cancel out by chance (breaks vs premiums): draw again
        res = SCENARIOS[name](rng, kn, edge)
        # keep answers non-negative: "a shortfall of 94.62" must not be graded as +94.62
        if abs(res["wrong"] - res["answer"]) > res["tol"] and res["answer"] >= 0:
            return name, res
    raise RuntimeError(f"reasoning.everyday: no valid {name} item")


@register("reasoning.everyday", task_type="reasoning", code=3, levels=(1, 2),
          description="everyday and office arithmetic: bills, recipes, trips, budgets, timesheets, expenses")
def make(rng: random.Random, level: int) -> Draft:
    name, r = build(rng, level)
    ans = r["answer"]
    return Draft(
        prompt=r["prompt"],
        grader={"type": "number", "answer": float(ans), "tolerance": 0, "abs_tolerance": float(r["tol"])},
        reference=f"Working through each step in order.\nAnswer: {ans}",
        wrong=f"({r['why']})\nAnswer: {r['wrong']}",
        max_tokens=KNOBS[level]["max_tokens"],
        case_class="edge" if r["edge_kind"] else "typical",
        edge_kind=r["edge_kind"],
        tags=(f"scenario:{name}", "topic:everyday-math" if level == 1 else "topic:office-math"),
        notes=f"wrong = {r['why']}",
    )

