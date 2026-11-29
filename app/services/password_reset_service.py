"""Forgotten-password flow: stateless signed reset tokens and the reset e-mail.

A token signs the user id plus the tail of the current password hash, so it stops working
as soon as the password changes (single use) and after max_age seconds."""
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


def request_reset(email):
    """Mail a reset link if an account matches; silent otherwise. Send errors are logged,
    never raised, so the caller always answers the same neutral message."""
    user = User.query.filter_by(email=email).first()
    if user is None:
        return
    reset_url = url_for('auth.reset_password', token=make_token(user), _external=True)
    try:
        send_password_reset_email(user.email, reset_url)
    except Exception:
        current_app.logger.exception('password reset e-mail failed')
