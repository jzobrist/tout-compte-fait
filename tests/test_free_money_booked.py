"""Free money starts from the BOOKED balance: a debit pending at the bank (card payment, transfer
to the common pot) is not yet in any envelope's spent, so counting it in the balance too would
lower free money twice until it is booked and classified. The real balance shown is unchanged."""
from app.models import BankAccount, Category
from app.services.balance_service import free_money, pot_balance
from app.services.budget_service import get_or_create_budget_month, recalculate_budget_month


def test_free_money_ignores_pending_movements(household_clean, db):
    h = household_clean
    db.session.add(BankAccount(pot_id=h.personal_a.id, name='Perso', bank_name='B',
                               balance_booked=1000.0, balance_value=970.0))   # 30 € CB pending
    db.session.add(Category(name='Restos', type='fixed_amount', amount=100.0, pot_id=h.personal_a.id))
    db.session.commit()
    bm = get_or_create_budget_month(h.personal_a.id, 2026, 11)
    bm.total_income = 2000.0
    recalculate_budget_month(bm)
    fm = free_money(h.personal_a, bm)
    assert pot_balance(h.personal_a).value == 970.0          # « Solde réel » unchanged
    assert fm.value == 1000.0 - 100.0                         # the 30 € stay in the Restos envelope


def test_free_money_falls_back_on_value_without_booked(household_clean, db):
    h = household_clean
    db.session.add(BankAccount(pot_id=h.personal_a.id, name='Perso', bank_name='B',
                               balance_booked=None, balance_value=500.0))
    db.session.commit()
    bm = get_or_create_budget_month(h.personal_a.id, 2026, 11)
    assert free_money(h.personal_a, bm).value == 500.0
