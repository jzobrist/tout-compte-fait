"""Contribution au commun à reste à vivre égal (J6)."""
from dataclasses import dataclass
import json
import logging
import math
from datetime import datetime, timedelta, timezone

from app.extensions import db
from app.services.request_cache import memo, memo_object, memo_objects
from app.models.budget import BudgetMonth
from app.models.category import Category
from app.models.contribution import (
    ContributionCap, ContributionPlan, ContributionShare, ContributionValidation, ProvisionAllocation,
)
from app.models.pot import Pot
from app.models.refloat import RefloatPlan
from app.models.user import User
from app.services.budget_service import (
    current_budget_month, dynamic_brut, fixed_amount_for, get_or_create_budget_month,
    recalculate_budget_month,
    spent_for_category, target_budget_month,
)

COMMON_TRANSFER_ROLE = 'common_transfer'
logger = logging.getLogger(__name__)


class ContributionError(Exception):
    pass


@dataclass
class MemberBase:
    user: User
    salary: float
    constrained: float
    salary_known: bool

    @property
    def value(self):
        return self.salary - self.constrained


def _constrained_categories(personal_pot):
    return Category.query.filter(
        Category.pot_id == personal_pot.id, Category.constrained.is_(True),
        Category.type.in_(('fixed_auto', 'fixed_amount'))).all()


def constrained_total(personal_pot, year, month):
    """Σ amount for budget month (year, month) of the personal pot's constrained fixed categories."""
    return sum(fixed_amount_for(c, year, month) for c in _constrained_categories(personal_pot))


def member_base(user, year, month):
    """Salary of the member's personal budget month (same year/month) minus constrained fixed charges.
    Memoized per request."""
    salary, constrained = memo(('member_base', user.id, year, month),
                               lambda: _member_base_uncached(user, year, month))
    return MemberBase(user=user, salary=salary, constrained=constrained, salary_known=salary > 0)


def _member_base_uncached(user, year, month):
    pot = Pot.query.filter_by(owner_id=user.id, kind='personal').one()
    bm = BudgetMonth.query.filter_by(pot_id=pot.id, year=year, month=month).first()
    salary = float(bm.total_income or 0.0) if bm else 0.0
    return salary, constrained_total(pot, year, month)


def split_equal_rav(bases, need):
    """Water-filling split of `need` so every contributor keeps the same reste à vivre.

    bases: {user_id: base}. Members whose base is below R contribute 0. Rounded to cents;
    the highest user id among the active members absorbs the rounding.
    """
    shares = {uid: 0.0 for uid in bases}
    if need <= 0 or not bases:
        return shares
    active = sorted(bases)
    while True:
        r = (sum(bases[u] for u in active) - need) / len(active)
        low = [u for u in active if bases[u] - r < 0]
        if not low:
            break
        active = [u for u in active if u not in low]
    total = round(need, 2)
    others = 0.0
    for u in active[:-1]:
        shares[u] = round(bases[u] - r, 2) if bases[u] - r > 0 else 0.0
        others += shares[u]
    shares[active[-1]] = round(total - others, 2)
    return shares


def split_with_caps(bases, need, caps):
    """Equal-reste-à-vivre split where each member's share may be capped.

    caps: {user_id: cap or None}; missing/None = no cap. Members whose equal-RAV share
    exceeds their cap are fixed at the cap and the rest is re-split among the others.
    Returns (shares, adjusted, uncovered): `adjusted` is True when a cap bound,
    `uncovered` is the part of `need` nobody could absorb (>= 0).
    """
    shares = {uid: 0.0 for uid in bases}
    active = dict(bases)
    remaining = round(max(need, 0.0), 2)
    adjusted = False
    while active and remaining > 0:
        part = split_equal_rav(active, remaining)
        over = [u for u in active
                if caps.get(u) is not None and part[u] > caps[u]]
        if not over:
            shares.update(part)
            remaining = 0.0
            break
        adjusted = True
        for u in over:
            shares[u] = round(float(max(caps[u], 0.0)), 2)
            remaining = round(remaining - shares[u], 2)
            del active[u]
    return shares, adjusted, round(max(remaining, 0.0), 2)


def round_shares(shares, caps):
    """Transfers in whole euros, rounded UP (the extra euros stay on the common pot). A capped
    member never goes above the cap (min(ceil, cap)); a share at 0 stays 0. ONE place for the
    real plan and the simulation; shortfall/adjusted are computed from the unrounded split."""
    out = {}
    for uid, share in shares.items():
        if share <= 0:
            out[uid] = 0.0
            continue
        value = float(math.ceil(round(share, 6)))
        cap = caps.get(uid)
        if cap is not None:
            value = min(value, round(float(max(cap, 0.0)), 2))
        out[uid] = value
    return out


def effective_caps(caps, advances):
    """A cap bounds what leaves the personal account (the transfer): the share may exceed it by
    the charges the member pays directly for the common pot."""
    return {u: (c + advances.get(u, 0.0) if c is not None else None) for u, c in caps.items()}


def to_transfers(shares, advances):
    """What each member transfers: share − charges paid from their personal account, rounded up
    to the euro, never below 0. Shared by the real plan and the simulation."""
    out = {}
    for uid, share in shares.items():
        net = share - advances.get(uid, 0.0)
        out[uid] = float(math.ceil(round(net, 6))) if net > 0 else 0.0
    return out


def shortfall_from_split(bases, shares, uncovered):
    """Amount by which contributors' shares exceed what their bases allow, plus what nobody
    could absorb because of the caps. Shared by the real plan and the simulation."""
    over = sum(max(0.0, shares[u] - bases[u]) for u in shares if shares[u] > 0)
    return round(over + uncovered, 2)


def shortfall_for(bases, need, caps):
    shares, _, uncovered = split_with_caps(bases, need, caps)
    return shortfall_from_split(bases, shares, uncovered)


def member_cap(user, year, month, today, salary_in_balance=None, salary=None):
    """Most the member can transfer to the common pot for month (year, month) without their
    personal accounts going below (authorised overdraft + household margin); None if unknown.

    Projection of the personal balance at the transfer date: balance, plus the salary of M when
    it is not yet in the balance (`salary`, 0 when None), minus the constrained charges still to
    be debited (rest of the current month, plus all of M when M is later) and minus what the
    member still owes the common pot for the current common month. Never creates budget months.
    """
    from app.models.bank_account import BankAccount
    from app.services.balance_service import pot_balance
    pot = Pot.query.filter_by(owner_id=user.id, kind='personal').first()
    if pot is None:
        return None
    balance = pot_balance(pot)
    if not balance.known or balance.as_of is None or balance.as_of.date() < today - timedelta(days=1):
        return None
    bm = BudgetMonth.query.filter_by(pot_id=pot.id, year=year, month=month).first()
    if salary_in_balance is None:
        salary_in_balance = bm is not None and (bm.total_income or 0.0) > 0
    projection = balance.value + (0.0 if salary_in_balance else (salary or 0.0))
    common = _common_of(pot)
    if common is not None and get_plan(common, year, month) is not None:
        # what the member already transferred for M has left the balance: it is part of the cap
        from app.services.pointage_service import contribution_received
        projection += contribution_received(common, user, year, month)

    constrained_cats = _constrained_categories(pot)
    constrained = sum(fixed_amount_for(c, year, month) for c in constrained_cats)
    current = target_budget_month(today, pot.income_start_day or 1)
    current_bm = bm if current == (year, month) else BudgetMonth.query.filter_by(
        pot_id=pot.id, year=current[0], month=current[1]).first()
    if current_bm is None:
        remaining = sum(fixed_amount_for(c, *current) for c in constrained_cats)
    else:
        remaining = sum(max(0.0, fixed_amount_for(c, *current) - spent_for_category(c, *current))
                        for c in constrained_cats)
    projection -= remaining
    if current < (year, month):   # M is still ahead: its charges come on top of the current month's
        projection -= constrained

    if common is not None:
        current_common = target_budget_month(today, common.income_start_day or 1)
        if current_common != (year, month):   # the plan being capped is not an earlier debt
            projection -= due_for(pot, *current_common) or 0.0
        # charges paid for the common pot from this account, still to be debited
        projection -= advance_pending(common, user, *current_common)
        if current_common < (year, month):
            projection -= advance_for(common, user, year, month)

    overdraft = sum(a.overdraft_limit or 0.0 for a in
                    BankAccount.query.filter_by(pot_id=pot.id, archived=False))
    margin = user.household.solidarity_margin or 0.0
    return max(0.0, projection + overdraft - margin)


# --- plan lookup -----------------------------------------------------------------------------

def _prev(year, month):
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _next(year, month):
    return (year + 1, 1) if month == 12 else (year, month + 1)


def get_plan(common, year, month):
    return memo_object(('cplan', common.id, year, month), ContributionPlan, lambda: ContributionPlan.query
                       .filter_by(pot_id=common.id, year=year, month=month).first())


def _members(common):
    return memo_objects(('members', common.household_id), User, lambda: User.query
                        .filter_by(household_id=common.household_id).order_by(User.id).all())


def _common_of(personal_pot):
    return Pot.query.filter_by(household_id=personal_pot.household_id, kind='common').first()


def advance_locked(common, today):
    """A validated plan for the current common month or later: payer and amount of a charge paid
    from a personal account are frozen with it (reopen the plan to change them)."""
    cur = target_budget_month(today, common.income_start_day or 1)
    return ContributionPlan.query.filter(
        ContributionPlan.pot_id == common.id, ContributionPlan.status == 'validated',
        db.or_(ContributionPlan.year > cur[0],
               db.and_(ContributionPlan.year == cur[0], ContributionPlan.month >= cur[1])),
    ).first() is not None


def target_month(common, today):
    c = current_budget_month(common, today)
    return _target_after(common, (c.year, c.month))


def peek_target_month(common, today):
    """Same as `target_month` without creating the current budget month."""
    return _target_after(common, target_budget_month(today, common.income_start_day or 1))


def _target_after(common, cur):
    if get_plan(common, *cur) is None:
        return cur
    return _next(*cur)


def missing_salaries(common, year, month):
    return [u for u in _members(common) if not member_base(u, year, month).salary_known]


def recalculate_household(common, year, month):
    recalculate_budget_month(get_or_create_budget_month(common.id, year, month))
    for u in _members(common):
        personal = Pot.query.filter_by(owner_id=u.id, kind='personal').first()
        if personal is not None:
            recalculate_budget_month(get_or_create_budget_month(personal.id, year, month))


def _month_flows_in_balance(common, year, month):
    """Net bank movement (credits − debits) of the common accounts dated from the start of the budget
    month: already in today's balance although they belong to the month being planned."""
    from app.models.bank_account import BankAccount
    from app.models.operation import Operation
    from app.services.budget_service import budget_month_start
    start = budget_month_start(common, year, month)
    query = (db.session.query(Operation.direction, db.func.sum(Operation.amount))
             .join(BankAccount, BankAccount.id == Operation.bank_account_id)
             .filter(BankAccount.pot_id == common.id, Operation.bank_reference.isnot(None),
                     db.func.coalesce(Operation.bank_date, Operation.date) >= start))
    previous = get_plan(common, *_prev(year, month))
    if previous is not None:
        # contributions received for a J6 month M-1 (open-ended window, see
        # pointage_service.contribution_received) already lower its transfer_expected in free_money
        query = query.filter(db.or_(db.func.coalesce(Operation.classification, '') != 'contribution',
                                    Operation.date < previous.created_at.date()))
    rows = query.group_by(Operation.direction).all()
    totals = {direction: float(total or 0.0) for direction, total in rows}
    return totals.get('credit', 0.0) - totals.get('debit', 0.0)


def _current_plan(common, today):
    c = current_budget_month(common, today)
    return get_plan(common, c.year, c.month)


def balance_fresh(common, today):
    from app.services.balance_service import pot_balance
    balance = pot_balance(common)
    return balance.known and balance.as_of is not None and balance.as_of.date() >= today - timedelta(days=1)


def _month_used(common, year, month):
    """True when an operation of the common pot was classified during budget month (year, month)."""
    from app.models.operation import Operation
    from app.services.budget_service import budget_month_bounds
    start, end = budget_month_bounds(common, year, month)
    return db.session.query(Operation.id).filter(
        Operation.pot_id == common.id, Operation.classification.isnot(None),
        Operation.date >= start, Operation.date < end).first() is not None


def _unspent_freed(common, prev_bm, year, month):
    """What the finished month M-1 left unspent and nothing claims any more.

    Per envelope: its M-1 remaining minus the part carried into M (M's carry-in, frozen when M's
    row was created; the carry-over flag when M has no row yet). A direct debit (fixed_auto) not
    passed yet will still come: it stays reserved.
    """
    from app.models.budget import BudgetMonthCategory
    from app.services.balance_service import category_remaining
    bm = BudgetMonth.query.filter_by(pot_id=common.id, year=year, month=month).first()
    freed = 0.0
    for c in Category.query.filter(Category.pot_id == common.id, Category.type != 'fixed_auto'):
        remaining = category_remaining(prev_bm, c)
        bmc = (BudgetMonthCategory.query.filter_by(budget_month_id=bm.id, category_id=c.id).first()
               if bm is not None else None)
        carried = bmc.carry_in if bmc is not None else (remaining if c.carry_over else 0.0)
        freed += max(0.0, remaining - carried)
    return freed


def measure_position(common, year, month, today, count_expected=False):
    """Common free money at the end of M-1 minus the flows of M already in the balance.

    The transfers M-1's plan still expects are left out: once M is prepared, what a member did not
    transfer is no receivable carried over as a debt, the shortfall is the household's. The
    simulation (`count_expected=True`) runs while M-1 is still open and keeps them.
    None when the common balance is unknown or stale, or the budget month M-1 does not exist.
    Never creates anything.
    """
    from app.services.balance_service import free_money
    from app.services.budget_service import budget_month_start
    if not balance_fresh(common, today):
        return None
    prev_year, prev_month = _prev(year, month)
    prev_bm = BudgetMonth.query.filter_by(pot_id=common.id, year=prev_year, month=prev_month).first()
    if prev_bm is None:
        return None
    fm = free_money(common, prev_bm)
    position = fm.value
    if position is None:
        return None
    if not count_expected:
        position -= fm.transfer_expected
    if get_plan(common, prev_year, prev_month) is None and not _month_used(common, prev_year, prev_month):
        # M-1 was never used (no plan, nothing classified: first month of the household, created on
        # the fly when preparing the plan): its envelopes will never be spent, they are no deficit
        position += fm.remaining
    elif today >= budget_month_start(common, year, month):
        position += _unspent_freed(common, prev_bm, year, month)
    # the balance already holds the flows of month M (rent, incomes, contributions) when it has started
    return position - _month_flows_in_balance(common, year, month)


def new_refloat_plan(common, year, month, position):
    """The (unsaved) remise à flot plan prepared for month M: deficit measured on `position`,
    months and split inherited from the previous plan."""
    from app.services.refloat_service import MONTHS_MIN, SPLIT_DEFAULT, get_plan as get_refloat
    prev = get_refloat(common, *_prev(year, month))
    months = max(MONTHS_MIN, prev.months - 1) if prev is not None and prev.deficit > 0 else MONTHS_MIN
    split = prev.split if prev is not None else SPLIT_DEFAULT
    return RefloatPlan(pot_id=common.id, year=year, month=month,
                       deficit=max(0.0, -position), months=months, split=split)


def prepare_if_ready(common, today, force=False):
    """Create the plan of the target month once salaries are in and the balance is fresh."""
    from app.services.refloat_service import get_plan as get_refloat
    year, month = target_month(common, today)
    existing = get_plan(common, year, month)
    if existing is not None:
        return existing
    members = _members(common)
    missing = missing_salaries(common, year, month)
    ready = not missing or (force and len(missing) < len(members))
    if not ready:
        return _current_plan(common, today)
    if balance_fresh(common, today):
        get_or_create_budget_month(common.id, *_prev(year, month))
    position = measure_position(common, year, month, today)
    if position is None:
        return _current_plan(common, today)
    plan = ContributionPlan(pot_id=common.id, year=year, month=month, position=position,
                            forced=bool(missing), status='draft',
                            created_at=datetime.combine(today, datetime.min.time()))
    db.session.add(plan)
    if get_refloat(common, year, month) is None:
        db.session.add(new_refloat_plan(common, year, month, position))
    try:
        db.session.flush()
        measure_caps(plan, today, commit=False)   # one transaction: no plan without its caps
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    recalculate_household(common, year, month)
    return plan


def measure_caps(plan, today, commit=True):
    """Replace the plan's caps by a fresh measure of each member's capacity (None = unknown)."""
    for row in list(plan.caps):
        db.session.delete(row)
    db.session.flush()
    for u in _members(plan.pot):
        db.session.add(ContributionCap(plan_id=plan.id, user_id=u.id,
                                       cap=member_cap(u, plan.year, plan.month, today)))
    if commit:
        db.session.commit()
    else:
        db.session.flush()
    db.session.refresh(plan)


# --- amounts ---------------------------------------------------------------------------------

def bases(plan):
    out = {}
    for u in _members(plan.pot):
        b = member_base(u, plan.year, plan.month)
        out[u.id] = b.value
    return out


def _common_fixed(common, year, month):
    return memo(('common_fixed', common.id, year, month), lambda: _common_fixed_uncached(common, year, month))


def _common_fixed_uncached(common, year, month):
    return sum(fixed_amount_for(c, year, month) for c in Category.query.filter(
        Category.pot_id == common.id, Category.type.in_(('fixed_auto', 'fixed_amount'))))


def common_disponible(common_bm):
    pot = common_bm.pot or db.session.get(Pot, common_bm.pot_id)
    plan = get_plan(pot, common_bm.year, common_bm.month)
    total = sum(bases(plan).values()) if plan is not None else 0.0
    return max(0.0, total - _common_fixed(pot, common_bm.year, common_bm.month))


@dataclass
class Need:
    fixed: float
    dynamic: float
    allocations: float
    refloat_v: float
    surplus: float
    incomes: float

    @property
    def total(self):
        return (self.fixed + self.dynamic + self.allocations + self.refloat_v
                - self.surplus - self.incomes)


def need_for(common, year, month, bases, position, allocations, refloat_v, dynamic=None):
    """Need of the common pot for month M from explicit inputs (shared by the real plan and
    the simulation). bases: {user_id: base}. dynamic=None: Σ dynamic brut (simulation);
    otherwise the envelopes' total (ceilings)."""
    bm = BudgetMonth.query.filter_by(pot_id=common.id, year=year, month=month).first()
    fixed = _common_fixed(common, year, month)
    disponible = max(0.0, sum(bases.values()) - fixed)
    if dynamic is None:
        dynamic = sum(dynamic_brut(c, disponible) for c in
                      Category.query.filter_by(pot_id=common.id, type='dynamic'))
    return Need(fixed=fixed, dynamic=dynamic, allocations=allocations, refloat_v=refloat_v,
                surplus=max(0.0, position), incomes=float(bm.total_income or 0.0) if bm is not None else 0.0)


def need(plan):
    from app.services.refloat_service import get_plan as get_refloat, monthly_share
    rplan = get_refloat(plan.pot, plan.year, plan.month)
    v = monthly_share(rplan) if rplan is not None else 0.0
    from app.services import ceiling_service
    bm = BudgetMonth.query.filter_by(pot_id=plan.pot_id, year=plan.year, month=plan.month).first()
    # no budget month yet (never created by a read): fall back to Σ brut
    dynamic = ceiling_service.dynamic_total(bm) if bm is not None else None
    return need_for(plan.pot, plan.year, plan.month, bases(plan), plan.position,
                    sum(a.amount for a in plan.allocations), v, dynamic=dynamic)


def caps(plan):
    return {c.user_id: c.cap for c in plan.caps}


def advance_for(common, user, year, month):
    """Σ common fixed charges paid from `user`'s personal account (live settings). Memoized per request."""
    return memo(('advance', common.id, user.id, year, month),
                lambda: _advance_for_uncached(common, user, year, month))


def _advance_for_uncached(common, user, year, month):
    return float(sum(fixed_amount_for(c, year, month) for c in Category.query.filter(
        Category.pot_id == common.id, Category.paid_by_user_id == user.id,
        Category.type.in_(('fixed_auto', 'fixed_amount')))))


def advances(plan):
    """{user_id: charges paid directly}: frozen in ContributionShare once validated, else live."""
    if plan.status == 'validated' and plan.shares:
        return {s.user_id: s.advance or 0.0 for s in plan.shares}
    return {u.id: advance_for(plan.pot, u, plan.year, plan.month) for u in _members(plan.pot)}


def advance_pending(common, user, year, month):
    """Part of the charges paid from `user`'s personal account not yet debited in common month M:
    planned amount − debits from the user's personal accounts classified on the category."""
    from app.models.bank_account import BankAccount
    from app.models.operation import Operation
    from app.services.budget_service import budget_month_bounds
    pot = Pot.query.filter_by(owner_id=user.id, kind='personal').first()
    if pot is None:
        return 0.0
    start, end = budget_month_bounds(common, year, month)
    total = 0.0
    for cat in Category.query.filter(Category.pot_id == common.id, Category.paid_by_user_id == user.id,
                                     Category.type.in_(('fixed_auto', 'fixed_amount'))):
        debited = db.session.query(db.func.sum(Operation.amount)).join(
            BankAccount, Operation.bank_account_id == BankAccount.id).filter(
            Operation.category_id == cat.id, Operation.direction == 'debit',
            Operation.classification == 'category', BankAccount.pot_id == pot.id,
            Operation.date >= start, Operation.date < end).scalar() or 0.0
        total += max(0.0, fixed_amount_for(cat, year, month) - float(debited))
    return round(total, 2)


def _caps(plan):
    return effective_caps(caps(plan), advances(plan))


def split_raw(plan):
    """(shares, adjusted, uncovered) of the live plan, caps included, in cents (unrounded)."""
    return split_with_caps(bases(plan), need(plan).total, _caps(plan))


def split(plan):
    """Like `split_raw` with the shares rounded up to the euro."""
    shares_, adjusted_, uncovered = split_raw(plan)
    return round_shares(shares_, _caps(plan)), adjusted_, uncovered


def shares(plan):
    """Each member's share of the need (equal reste à vivre), before charges paid directly."""
    if plan.status == 'validated' and plan.shares:
        return {s.user_id: s.amount for s in plan.shares}
    return split(plan)[0]


def transfers(plan):
    """What each member transfers to the common pot (share − charges paid directly)."""
    return to_transfers(shares(plan), advances(plan))


def adjusted(plan):
    """True when a solidarity cap changed the shares (frozen once validated)."""
    return plan.solidarity_adjusted if plan.status == 'validated' else split_raw(plan)[1]


def expected_contributions(pot, year, month):
    """Σ contributions of a J6 common month (they are the pot's income there), else 0."""
    plan = get_plan(pot, year, month) if pot.kind == 'common' else None
    # shares, not transfers: charges paid directly from a personal account fund their category too
    return float(sum(shares(plan).values())) if plan is not None else 0.0


@dataclass
class CommonIncome:
    received: float   # money really brought to the common pot during the month
    expected: float   # transfers and charges paid from a personal account still to come


def _paid_from_personal(common, year, month):
    """Net spent (debits − refunds) on common categories through personal bank accounts."""
    from app.models.bank_account import BankAccount
    from app.models.operation import Operation
    from app.services.budget_service import budget_month_bounds
    start, end = budget_month_bounds(common, year, month)
    signed = db.case((Operation.direction == 'credit', -Operation.amount), else_=Operation.amount)
    total = db.session.query(db.func.sum(signed)).join(
        BankAccount, Operation.bank_account_id == BankAccount.id).join(
        Pot, BankAccount.pot_id == Pot.id).filter(
        Operation.pot_id == common.id, Pot.kind == 'personal',
        db.or_(db.and_(Operation.direction == 'debit', Operation.classification == 'category'),
               db.and_(Operation.direction == 'credit', Operation.classification == 'refund')),
        Operation.date >= start, Operation.date < end).scalar()
    return float(total or 0.0)


def common_income(common, year, month):
    """Common « Revenus »: everything really received (incomes, contributions — extra ones
    included, never shared out — and common charges paid from a personal account), plus what the
    plan still expects (transfers due and charges paid from a personal account not yet debited)."""
    from app.services.pointage_service import contribution_received
    bm = BudgetMonth.query.filter_by(pot_id=common.id, year=year, month=month).first()
    received = (float(bm.total_income or 0.0) if bm is not None else 0.0) \
        + sum(contribution_received(common, u, year, month) for u in _members(common)) \
        + _paid_from_personal(common, year, month)
    plan = get_plan(common, year, month)
    expected = 0.0
    if plan is not None:
        expected = sum(m.due + advance_pending(common, m.user, year, month)
                       for m in member_status(plan))
    return CommonIncome(round(received, 2), round(expected, 2))


def shortfall(plan):
    shares_, _, uncovered = split_raw(plan)
    return shortfall_from_split(bases(plan), shares_, uncovered)


def shortfall_with_dynamic(plan, dynamic):
    """Like `shortfall` but with an explicit envelopes total (never calls the ceiling service)."""
    from app.services.refloat_service import get_plan as get_refloat, monthly_share
    rplan = get_refloat(plan.pot, plan.year, plan.month)
    v = monthly_share(rplan) if rplan is not None else 0.0
    total = need_for(plan.pot, plan.year, plan.month, bases(plan), plan.position,
                     sum(a.amount for a in plan.allocations), v, dynamic=dynamic).total
    shares_, _, uncovered = split_with_caps(bases(plan), total, _caps(plan))
    return shortfall_from_split(bases(plan), shares_, uncovered)


def set_allocation(plan, category, amount):
    if category.pot_id != plan.pot_id or not category.provision:
        raise ValueError('Seule une catégorie de provision du commun peut recevoir le surplus.')
    others = sum(a.amount for a in plan.allocations if a.category_id != category.id)
    value = min(max(0.0, float(amount)), max(0.0, plan.position - others))
    row = ProvisionAllocation.query.filter_by(plan_id=plan.id, category_id=category.id).first()
    if value <= 0:
        if row is not None:
            db.session.delete(row)
    elif row is None:
        db.session.add(ProvisionAllocation(plan_id=plan.id, category_id=category.id, amount=value))
    else:
        row.amount = value
    db.session.commit()
    db.session.refresh(plan)
    recalculate_household(plan.pot, plan.year, plan.month)


def contribution_for(personal_pot, year, month):
    common = _common_of(personal_pot)
    plan = get_plan(common, year, month) if common is not None else None
    if plan is None:
        return None
    return transfers(plan).get(personal_pot.owner_id, 0.0)


def advance_of(personal_pot, year, month):
    """Common charges the owner pays from this personal account for month M (0 while the month
    has no plan, like `contribution_for`): they leave the account besides the transfer."""
    common = _common_of(personal_pot)
    plan = get_plan(common, year, month) if common is not None else None
    if plan is None:
        return 0.0
    return advances(plan).get(personal_pot.owner_id, 0.0)


@dataclass
class MemberContribution:
    user: User
    amount: float      # transfer (share − advance)
    received: float
    due: float
    validated: bool
    share: float = 0.0
    advance: float = 0.0


def offset_dues(dues, excess):
    """Lower the dues by `excess` (what members transferred beyond their own transfer), prorata of
    each due, never below 0, in cents."""
    total = sum(dues.values())
    if excess <= 0 or total <= 0:
        return dict(dues)
    if excess >= total:
        return {k: 0.0 for k in dues}
    return {k: round(v - excess * v / total, 2) for k, v in dues.items()}


def member_status(plan):
    """Per member (by user id): contribution, received on the common pot this month, still due.

    What a member transferred beyond their own transfer pays the plan's need too: it lowers what the
    others still owe (prorata); only what remains beyond every due is surplus for the next month."""
    from app.services.pointage_service import contribution_received
    shares_, advances_ = shares(plan), advances(plan)
    amounts = to_transfers(shares_, advances_)
    members = _members(plan.pot)
    received = {u.id: contribution_received(plan.pot, u, plan.year, plan.month) for u in members}
    excess = sum(max(0.0, received[u.id] - amounts.get(u.id, 0.0)) for u in members)
    dues = offset_dues({u.id: max(0.0, amounts.get(u.id, 0.0) - received[u.id]) for u in members},
                       excess)
    return [MemberContribution(u, amounts.get(u.id, 0.0), received[u.id], dues[u.id],
                               is_validated_by(plan, u), shares_.get(u.id, 0.0),
                               advances_.get(u.id, 0.0))
            for u in members]


def _in_flight(account_ids, direction, known_ops, amounts):
    """Σ pending bank movements (PDNG) of these accounts that are transfers between the pots:
    same normalized label as a booked transfer of `known_ops`, or exactly one of `amounts`.
    They are already in the real balance (balance_value) but not yet classified."""
    from app.models.bank_connection import PendingBankMovement
    from app.services.pointage_service import normalize_label
    if not account_ids:
        return 0.0
    labels = {normalize_label(o.bank_label or o.label) for o in known_ops} - {''}
    cents = {round(a, 2) for a in amounts if a > 0}
    pending = PendingBankMovement.query.filter(PendingBankMovement.bank_account_id.in_(account_ids),
                                               PendingBankMovement.direction == direction).all()
    return float(sum(p.amount for p in pending
                     if normalize_label(p.label) in labels or round(p.amount, 2) in cents))


def _live_account_ids(pot):
    from app.models.bank_account import BankAccount
    return [a.id for a in BankAccount.query.filter_by(pot_id=pot.id, archived=False)]


def transfer_still_due(personal_pot, year, month):
    """What still has to leave this personal pot for the common pot in J6 month M, else None:
    the due transfer minus the transfers already pending at the bank (floor 0), plus the common
    charges paid from this account not yet debited. Reserved by the « Virement vers le commun »
    envelope (free money, gauge)."""
    due = due_for(personal_pot, year, month)
    if due is None:
        return None
    from app.models.operation import Operation
    ids = _live_account_ids(personal_pot)
    known = (Operation.query.join(Category, Operation.category_id == Category.id)
             .filter(Operation.bank_account_id.in_(ids), Operation.direction == 'debit',
                     Operation.classification == 'category',
                     Category.role == COMMON_TRANSFER_ROLE).all()) if ids else []
    in_flight = _in_flight(ids, 'debit', known, [due])
    owner = db.session.get(User, personal_pot.owner_id)
    return round(max(0.0, due - in_flight)
                 + advance_pending(_common_of(personal_pot), owner, year, month), 2)


def contributions_still_expected(plan):
    """Σ members' dues of the common plan minus the contributions already pending on the common
    accounts (floor 0): those are already in the common real balance."""
    from app.models.operation import Operation
    dues = [m.due for m in member_status(plan)]
    common = plan.pot
    known = Operation.query.filter(Operation.pot_id == common.id,
                                   Operation.classification == 'contribution').all()
    in_flight = _in_flight(_live_account_ids(common), 'credit', known, dues)
    return max(0.0, sum(dues) - in_flight)


def due_for(personal_pot, year, month):
    """What the owner of this personal pot still owes the common pot for a J6 month, else None."""
    common = _common_of(personal_pot)
    plan = get_plan(common, year, month) if common is not None else None
    if plan is None:
        return None
    return next((m.due for m in member_status(plan) if m.user.id == personal_pot.owner_id), 0.0)


# --- validation ------------------------------------------------------------------------------

def snapshot(share_map):
    """Canonical JSON of the shares in cents, keys sorted."""
    return json.dumps({str(uid): int(round(v * 100)) for uid, v in sorted(share_map.items())},
                      separators=(',', ':'))


def is_validated_by(plan, user):
    if plan.status == 'validated':
        return True
    current = snapshot(transfers(plan))
    return any(v.user_id == user.id and v.snapshot == current for v in plan.validations)


def validate(plan, user, today, seen_snapshot=None):
    """Record `user`'s approval of the current shares. True when this call validated the plan."""
    from app.services.alert_service import send_plan_validated_alerts
    if plan.status == 'validated':
        raise ContributionError('Le plan est déjà validé.')
    current = shares(plan)
    advances_ = advances(plan)
    snap = snapshot(to_transfers(current, advances_))
    if seen_snapshot is not None and seen_snapshot != snap:
        raise ContributionError('stale')
    row = next((v for v in plan.validations if v.user_id == user.id), None)
    if row is None:
        db.session.add(ContributionValidation(plan_id=plan.id, user_id=user.id, snapshot=snap))
    else:
        row.snapshot = snap
    db.session.commit()
    db.session.refresh(plan)
    if not all(is_validated_by(plan, u) for u in _members(plan.pot)):
        return False
    negative = shortfall(plan) > 0
    for uid, amount in current.items():
        db.session.add(ContributionShare(plan_id=plan.id, user_id=uid, amount=amount,
                                         advance=advances_.get(uid, 0.0)))
    plan.solidarity_adjusted = split(plan)[1]
    from app.services import ceiling_service
    ceiling_service.freeze(plan.pot, plan.year, plan.month, commit=False)  # before 'validated': extra cut applies
    plan.status = 'validated'
    plan.validated_at = datetime.now(timezone.utc).replace(tzinfo=None)
    plan.validated_negative = negative
    db.session.commit()
    db.session.refresh(plan)
    recalculate_household(plan.pot, plan.year, plan.month)
    send_plan_validated_alerts(plan)
    return True


def reopen(plan, user, today):
    """Unfreeze a validated plan while the budget month is not over."""
    from app.services.budget_service import budget_month_start
    if plan.status != 'validated':
        raise ContributionError("Le plan n'est pas validé.")
    if today >= budget_month_start(plan.pot, *_next(plan.year, plan.month)):
        raise ContributionError('Le mois est terminé : le plan ne peut plus être rouvert.')
    for row in list(plan.shares) + list(plan.validations):
        db.session.delete(row)
    plan.status = 'draft'
    plan.validated_at = None
    plan.validated_negative = False
    plan.solidarity_adjusted = False
    from app.services import ceiling_service
    ceiling_service.unfreeze(plan.pot, plan.year, plan.month, commit=False)
    for u in _members(plan.pot):
        personal = Pot.query.filter_by(owner_id=u.id, kind='personal').first()
        if personal is not None and ceiling_service.is_frozen(personal, plan.year, plan.month):
            ceiling_service.unfreeze(personal, plan.year, plan.month, commit=False)
    db.session.commit()
    measure_caps(plan, today)
    recalculate_household(plan.pot, plan.year, plan.month)
