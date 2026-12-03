"""A transfer to the common pot still pending at the bank (PDNG) is already out of the personal
real balance and already in the common one: it must not stay reserved as « still due » too.
Recognised by the label of a past booked transfer (any amount), or by the exact due amount."""
from datetime import date

from app.models import BankAccount, Category
from app.models.bank_connection import PendingBankMovement
from app.models.operation import Operation
from app.services import contribution_service as cs
from app.services.balance_service import category_remaining, free_money
from app.services.budget_service import get_or_create_budget_month
from tests.test_contribution_service import M, _j6  # noqa: F401


def _perso_setup(db, h):
    acc = BankAccount(pot_id=h.personal_a.id, name='Perso', bank_name='B',
                      balance_booked=1000.0, balance_value=1000.0)
    cat = Category(name='Virement vers le commun', type='fixed_amount', amount=0,
                   pot_id=h.personal_a.id, role='common_transfer')
    db.session.add_all([acc, cat])
    db.session.commit()
    return acc, cat


def _booked(db, acc, user, label, amount, day, classification, category=None, pot=None):
    op = Operation(pot_id=(pot or acc.pot).id, bank_account_id=acc.id, user_id=user.id, amount=amount,
                   date=day, bank_date=day, bank_label=label, label=label,
                   direction='debit' if classification == 'category' else 'credit',
                   classification=classification, category_id=category.id if category else None,
                   bank_reference=f'{label}-{amount}')
    db.session.add(op)
    db.session.commit()
    return op


def _pending(db, acc, amount, label, direction='debit'):
    db.session.add(PendingBankMovement(bank_account_id=acc.id, date=date(2026, 11, 16), amount=amount,
                                       direction=direction, label=label))
    db.session.commit()


def _remaining(h, cat):
    return category_remaining(get_or_create_budget_month(h.personal_a.id, *M), cat)


def test_pending_transfer_with_known_label_lowers_due(db, household_clean):
    h = household_clean
    _j6(db, h)                                    # A transfers 1700
    acc, cat = _perso_setup(db, h)
    _booked(db, acc, h.user_a, 'M A OU MME | Vir. vers COMMUN', 300.0, date(2026, 10, 30), 'category', cat)
    assert _remaining(h, cat) == 1700.0
    _pending(db, acc, 500.0, 'M A OU MME Vir. vers COMMUN')   # partial transfer, any amount
    assert _remaining(h, cat) == 1200.0


def test_pending_transfer_of_exact_due_amount(db, household_clean):
    h = household_clean
    _j6(db, h)
    acc, cat = _perso_setup(db, h)
    _pending(db, acc, 1700.0, 'LIBELLE INCONNU')
    assert _remaining(h, cat) == 0.0


def test_unrelated_pending_debit_ignored(db, household_clean):
    h = household_clean
    _j6(db, h)
    acc, cat = _perso_setup(db, h)
    _pending(db, acc, 58.51, 'CB RESTO')
    assert _remaining(h, cat) == 1700.0


def test_in_flight_never_below_zero(db, household_clean):
    h = household_clean
    _j6(db, h)
    acc, cat = _perso_setup(db, h)
    _booked(db, acc, h.user_a, 'VIR COMMUN', 100.0, date(2026, 10, 30), 'category', cat)
    _pending(db, acc, 2500.0, 'VIR COMMUN')
    assert _remaining(h, cat) == 0.0


def test_common_free_money_drops_pending_contribution_from_expected(db, household_clean):
    h = household_clean
    plan = _j6(db, h)                             # dues 1700 + 700
    common_acc = BankAccount.query.filter_by(pot_id=h.common.id).first()
    old = _booked(db, common_acc, h.user_a, 'VIR M B | Vir. vers COMMUN', 650.0, date(2026, 10, 30),
                  'contribution')
    old.contributor_id = h.user_b.id
    db.session.commit()
    bm = get_or_create_budget_month(h.common.id, *M)
    assert free_money(h.common, bm).transfer_expected == 2400.0
    _pending(db, common_acc, 200.0, 'VIR M B Vir. vers COMMUN', direction='credit')   # label
    assert free_money(h.common, bm).transfer_expected == 2200.0
    _pending(db, common_acc, 1700.0, 'AUTRE', direction='credit')                    # exact due
    assert free_money(h.common, bm).transfer_expected == 500.0
    assert plan is not None
