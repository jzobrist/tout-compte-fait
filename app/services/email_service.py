from flask_mail import Message
from app.extensions import mail

def send_alert_email(to_addresses, subject, body):
    """Send plain-text alert email to a list of addresses."""
    if not to_addresses:
        return
    msg = Message(subject=subject, recipients=to_addresses, body=body)
    mail.send(msg)


RESET_SUBJECT = 'Réinitialisation de votre mot de passe — Tout Compte Fait'


def send_password_reset_email(to, reset_url):
    body = (
        "Bonjour,\n\n"
        "Pour choisir un nouveau mot de passe Tout Compte Fait, ouvrez ce lien (valable 1 heure) :\n\n"
        f"{reset_url}\n\n"
        "Si vous n'êtes pas à l'origine de cette demande, ignorez ce message : "
        "votre mot de passe reste inchangé.\n"
    )
    mail.send(Message(subject=RESET_SUBJECT, recipients=[to], body=body))
