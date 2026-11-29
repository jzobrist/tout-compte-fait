import smtplib

from app.extensions import mail
from app.models import User
from app.services import password_reset_service
from app.services.password_reset_service import make_token, verify_token


# --- token service ---

def test_token_roundtrip(db, household_ab):
    tok = make_token(household_ab.user_a)
    assert verify_token(tok).id == household_ab.user_a.id


def test_token_expired(db, household_ab):
    tok = make_token(household_ab.user_a)
    assert verify_token(tok, max_age=-1) is None


def test_token_invalid_after_password_change(db, household_ab):
    tok = make_token(household_ab.user_a)
    household_ab.user_a.set_password('autre-mdp-123')
    db.session.commit()
    assert verify_token(tok) is None


def test_verify_tampered(db, household_ab):
    tok = make_token(household_ab.user_a)
    assert verify_token(tok[:-3] + 'xyz') is None
    assert verify_token('n-importe-quoi') is None
    assert verify_token('') is None


def test_verify_unknown_user(db, household_ab):
    lone = User(email='seul@test.com', display_name='Seul',
                household_id=household_ab.user_a.household_id)
    lone.set_password('Password1!')
    db.session.add(lone)
    db.session.commit()
    tok = make_token(lone)
    db.session.delete(lone)
    db.session.commit()
    assert verify_token(tok) is None
