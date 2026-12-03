"""Pointage of a credit on the common account: « Contribution » is the main action and the
contributor is preselected from the matching personal debit (or the last same-label contribution)."""
import datetime
import re

from app.extensions import db as _db
from app.services.pointage_service import guess_contributor
from tests.test_pointage_screen import _account, _get, _movement

D = datetime.date(2026, 11, 30)


def _common_credit(h, amount=2000.0, day=D, label='VIR M X | Vir. vers COMMUN', ref='C1'):
    return _movement(_account(h.common, 'Joint'), h.user_a, ref, label, amount=amount, day=day,
                     direction='credit')


def test_guess_from_matching_personal_debit(household_ab):
    h = household_ab
    credit = _common_credit(h)
    _movement(_account(h.personal_b, 'Perso B'), h.user_b, 'P1', 'VIR VERS COMMUN', amount=2000.0,
              day=D - datetime.timedelta(days=1))
    assert guess_contributor(credit) == h.user_b


def test_no_guess_when_amount_or_date_differs(household_ab):
    h = household_ab
    credit = _common_credit(h)
    acc_b = _account(h.personal_b, 'Perso B')
    _movement(acc_b, h.user_b, 'P1', 'X', amount=1999.0, day=D)
    _movement(acc_b, h.user_b, 'P2', 'Y', amount=2000.0, day=D - datetime.timedelta(days=5))
    assert guess_contributor(credit) is None


def test_closest_debit_wins(household_ab):
    h = household_ab
    credit = _common_credit(h)
    _movement(_account(h.personal_a, 'Perso A'), h.user_a, 'P1', 'X', amount=2000.0,
              day=D - datetime.timedelta(days=2))
    _movement(_account(h.personal_b, 'Perso B'), h.user_b, 'P2', 'Y', amount=2000.0, day=D)
    assert guess_contributor(credit) == h.user_b


def test_guess_falls_back_on_last_same_label_contribution(household_ab):
    h = household_ab
    acc = _account(h.common, 'Joint')
    old = _movement(acc, h.user_a, 'C0', 'VIR MLLE B | Vir. vers COMMUN 10/2026', amount=500.0,
                    day=D - datetime.timedelta(days=30), direction='credit', classification='contribution')
    old.contributor_id = h.user_b.id
    _db.session.commit()
    credit = _movement(acc, h.user_a, 'C1', 'VIR MLLE B | Vir. vers COMMUN 11/2026', amount=650.0,
                       day=D, direction='credit')
    assert guess_contributor(credit) == h.user_b


def test_common_credit_row_puts_contribution_first_with_guess(household_ab):
    h = household_ab
    with h.client_a.session_transaction() as sess:
        sess['current_pot_id'] = h.common.id
    _common_credit(h)
    _movement(_account(h.personal_b, 'Perso B'), h.user_b, 'P1', 'X', amount=2000.0, day=D)
    html = _get(h.client_a).get_data(as_text=True)
    contrib = re.search(r'<button[^>]*value="contribution"[^>]*>', html).group(0)
    income = re.search(r'<button[^>]*value="income"[^>]*>', html).group(0)
    assert 'btn-primary' in contrib and 'btn-primary' not in income
    assert html.index('value="contribution"') < html.index('value="income"')
    assert re.search(rf'<option[^>]*value="{h.user_b.id}"[^>]*selected', html)


def test_personal_credit_row_keeps_income_first(household_ab):
    h = household_ab
    with h.client_a.session_transaction() as sess:
        sess['current_pot_id'] = h.personal_a.id
    _movement(_account(h.personal_a, 'Perso A'), h.user_a, 'S1', 'SALAIRE', amount=3000.0, day=D,
              direction='credit')
    html = _get(h.client_a).get_data(as_text=True)
    income = re.search(r'<button[^>]*value="income"[^>]*>', html).group(0)
    assert 'btn-primary' in income and 'value="contribution"' not in html
