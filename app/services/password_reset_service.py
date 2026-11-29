"""Forgotten-password flow: stateless signed reset tokens and the reset e-mail.

A token signs the user id plus the tail of the current password hash, so it stops working
as soon as the password changes (single use) and after max_age seconds."""
import threading

from flask import current_app, url_for
from itsdangerous import BadData, URLSafeTimedSerializer

from app.extensions import db
from app.models import User
from app.services.email_service import send_password_reset_email

TOKEN_MAX_AGE = 3600
_SALT = 'password-reset'


def _serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt=_SALT)


def _fragment(user):
    return user.password_hash[-16:]


def make_token(user):
    return _serializer().dumps({'uid': user.id, 'ph': _fragment(user)})


def verify_token(token, max_age=TOKEN_MAX_AGE):
    """The user the token was made for, or None (bad signature, expired, unknown user,
    password changed since). Never raises."""
    try:
        data = _serializer().loads(token, max_age=max_age)
        uid, ph = data['uid'], data['ph']
    except (BadData, KeyError, TypeError):
        return None
    if not isinstance(uid, int):
        return None
    user = db.session.get(User, uid)
    if user is None or _fragment(user) != ph:
        return None
    return user


def _reset_url(token):
    """Built from APP_BASE_URL when set, so a forged Host header cannot redirect the link."""
    path = url_for('auth.reset_password', token=token)
    base = current_app.config.get('APP_BASE_URL')
    if base:
        return base.rstrip('/') + path
    return url_for('auth.reset_password', token=token, _external=True)


def _send(app, to, reset_url):
    with app.app_context():
        try:
            send_password_reset_email(to, reset_url)
        except Exception:
            app.logger.exception('password reset e-mail failed')


def request_reset(email):
    """Mail a reset link if an account matches; silent otherwise. The mail goes out in a
    background thread so known and unknown addresses answer in the same time; send errors
    are logged, never raised. Tests join the thread so the mail is observable."""
    user = User.query.filter_by(email=email).first()
    if user is None:
        return
    app = current_app._get_current_object()
    worker = threading.Thread(target=_send, args=(app, user.email, _reset_url(make_token(user))),
                              daemon=True)
    worker.start()
    if app.testing:
        worker.join()
