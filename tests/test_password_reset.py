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


# --- routes ---

NEUTRAL = "Si un compte existe pour cette adresse, un lien vient d&#39;être envoyé."


def _reload(db, user):
    db.session.expire_all()
    return db.session.get(User, user.id)


def test_login_page_has_forgot_link(client, db):
    assert b'/mot-de-passe-oublie' in client.get('/login').data


def test_forgot_known_email_sends_link(app, db, household_ab):
    c = app.test_client()
    with mail.record_messages() as outbox:
        r = c.post('/mot-de-passe-oublie', data={'email': 'a@test.com'}, follow_redirects=True)
    assert NEUTRAL in r.get_data(as_text=True)
    assert len(outbox) == 1
    assert outbox[0].subject == 'Réinitialisation de votre mot de passe — Tout Compte Fait'
    assert outbox[0].recipients == ['a@test.com']
    assert '/reinitialiser/' in outbox[0].body


def test_forgot_unknown_email_same_message_no_mail(app, db, household_ab):
    c = app.test_client()
    with mail.record_messages() as outbox:
        r = c.post('/mot-de-passe-oublie', data={'email': 'inconnu@test.com'}, follow_redirects=True)
    assert NEUTRAL in r.get_data(as_text=True)
    assert outbox == []


def test_forgot_smtp_failure_is_neutral(app, db, household_ab, monkeypatch):
    def boom(to, url):
        raise smtplib.SMTPException('down')
    monkeypatch.setattr(password_reset_service, 'send_password_reset_email', boom)
    r = app.test_client().post('/mot-de-passe-oublie', data={'email': 'a@test.com'},
                               follow_redirects=True)
    assert r.status_code == 200
    assert NEUTRAL in r.get_data(as_text=True)


def test_reset_flow_changes_password_and_logs_in(app, db, household_ab):
    tok = make_token(household_ab.user_a)
    c = app.test_client()
    assert c.get(f'/reinitialiser/{tok}').status_code == 200
    r = c.post(f'/reinitialiser/{tok}', data={'password': 'nouveau-mdp-1', 'confirm': 'nouveau-mdp-1'})
    assert r.status_code == 302 and '/login' not in r.headers['Location']
    assert c.get('/').status_code == 200  # logged in
    r2 = app.test_client().post('/login', data={'email': 'a@test.com', 'password': 'nouveau-mdp-1'})
    assert r2.status_code == 302


def test_reset_token_single_use(app, db, household_ab):
    tok = make_token(household_ab.user_a)
    app.test_client().post(f'/reinitialiser/{tok}',
                           data={'password': 'premier-mdp-1', 'confirm': 'premier-mdp-1'})
    r = app.test_client().post(f'/reinitialiser/{tok}',
                               data={'password': 'second-mdp-22', 'confirm': 'second-mdp-22'})
    assert r.status_code == 302 and '/mot-de-passe-oublie' in r.headers['Location']
    assert _reload(db, household_ab.user_a).check_password('premier-mdp-1')


def test_reset_bad_token_redirects(app, db):
    r = app.test_client().get('/reinitialiser/abc', follow_redirects=True)
    assert 'Lien invalide ou expiré.' in r.get_data(as_text=True)


def test_reset_mismatch_and_short(app, db, household_ab):
    tok = make_token(household_ab.user_a)
    c = app.test_client()
    r = c.post(f'/reinitialiser/{tok}', data={'password': 'nouveau-mdp-1', 'confirm': 'autre-mdp-11'})
    assert r.status_code == 200
    assert 'Les mots de passe ne correspondent pas.' in r.get_data(as_text=True)
    r = c.post(f'/reinitialiser/{tok}', data={'password': 'court', 'confirm': 'court'})
    assert r.status_code == 200
    assert _reload(db, household_ab.user_a).check_password('Password1!')


def test_reset_pages_redirect_when_logged_in(app, db, household_ab):
    tok = make_token(household_ab.user_a)
    r = household_ab.client_a.post(f'/reinitialiser/{tok}',
                                   data={'password': 'x' * 10, 'confirm': 'x' * 10})
    assert r.status_code == 302
    assert _reload(db, household_ab.user_a).check_password('Password1!')
    assert household_ab.client_a.get('/mot-de-passe-oublie').status_code == 302


def test_reset_link_uses_app_base_url_not_host_header(app, db, household_ab, monkeypatch):
    monkeypatch.setitem(app.config, 'APP_BASE_URL', 'https://tcf.example.org/')
    with mail.record_messages() as outbox:
        app.test_client().post('/mot-de-passe-oublie', data={'email': 'a@test.com'},
                               headers={'Host': 'evil.example'})
    assert 'https://tcf.example.org/reinitialiser/' in outbox[0].body
    assert 'evil.example' not in outbox[0].body


def test_reset_mail_sent_outside_request_thread(app, db, household_ab, monkeypatch):
    import threading
    seen = []
    monkeypatch.setattr(password_reset_service, 'send_password_reset_email',
                        lambda to, url: seen.append(threading.current_thread()))
    app.test_client().post('/mot-de-passe-oublie', data={'email': 'a@test.com'})
    assert len(seen) == 1 and seen[0] is not threading.current_thread()
