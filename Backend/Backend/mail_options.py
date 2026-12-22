"""How to talk to the mail server, read from the environment."""


def mail_options(env):
    """Port, STARTTLS, TLS from the first byte, and the sender people see."""
    port = int(env.get('EMAIL_PORT') or 587)
    wrapped = port == 465  # that port speaks TLS at once, and Django refuses both kinds together
    # Only a plain "no" turns it off: a blank or odd value must not send the login in the clear.
    starttls = not wrapped and env.get('EMAIL_USE_TLS', '').strip().lower() not in ('0', 'false', 'no', 'off')
    login = env.get('EMAIL_HOST_USER', '')
    sender = env.get('DEFAULT_FROM_EMAIL') or (login if '@' in login else 'kazi@localhost')
    return port, starttls, wrapped, sender
