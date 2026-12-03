"""Notification e-mails are opt-in: a user receives alert, plan and bank-expiry mails only
after ticking « Recevoir les e-mails » in the settings. Password reset mails are not affected."""
import re

from app.extensions import db as _db
from app.models import User, BankConnection
from app.services import alert_service, bank_sync_service, email_service
from tests.test_bank_sync import make_conn


def _checkbox(client):
    html = client.get('/settings').get_data(as_text=True)
    return re.search(r'<input[^>]*name="email_notifications"[^>]*>', html).group(0)


def _opt(*users, on):
    for u in users:
        u.email_notifications = on
    _db.session.commit()


def test_new_account_is_opted_out(client, db):
    client.post('/register', data={'email': 'n@test.com', 'display_name': 'N',
                                   'password': 'Password1!', 'household_name': 'F'})
    assert User.query.filter_by(email='n@test.com').one().email_notifications is False


def test_recipients_only_opted_in(household_ab):
    h = household_ab
    _opt(h.user_a, h.user_b, on=False)
    assert alert_service.alert_recipients(h.common) == []
    assert alert_service.alert_recipients(h.personal_a) == []
    _opt(h.user_b, on=True)
    assert alert_service.alert_recipients(h.common) == ['b@test.com']
    assert alert_service.alert_recipients(h.personal_a) == []
    assert alert_service.alert_recipients(h.personal_b) == ['b@test.com']


def test_expiry_mail_skipped_when_opted_out_then_sent_after_opt_in(household_ab, monkeypatch, app):
    h = household_ab
    _opt(h.user_a, on=False)
    sent = []
    monkeypatch.setattr(email_service, 'send_alert_email', lambda to, s, b: sent.append(to))
    conn = make_conn(h.user_a, 'app-a', valid_days=10)
    assert bank_sync_service.check_expiries(app) == 0 and sent == []
    assert _db.session.get(BankConnection, conn.id).expiry_notified_at is None
    _opt(h.user_a, on=True)
    assert bank_sync_service.check_expiries(app) == 1 and sent == [['a@test.com']]


def test_settings_checkbox_toggles_own_flag(household_ab, db):
    h = household_ab
    _opt(h.user_a, h.user_b, on=False)
    assert 'checked' not in _checkbox(h.client_a)
    r = h.client_a.post('/settings/notifications', data={'email_notifications': 'y'})
    assert r.status_code == 302
    db.session.expire_all()
    assert db.session.get(User, h.user_a.id).email_notifications is True
    assert db.session.get(User, h.user_b.id).email_notifications is False
    assert 'checked' in _checkbox(h.client_a)
    h.client_a.post('/settings/notifications', data={})
    db.session.expire_all()
    assert db.session.get(User, h.user_a.id).email_notifications is False
