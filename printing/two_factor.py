"""Two-factor authentication with a one-time code sent by email.

Every login needs two factors: the password (something the user knows) and a
6-digit code sent to the account's email address (access to the mailbox).
This applies to the website and to API tokens, so neither can bypass it.

- The code is random (secrets), valid for LOGIN_CODE_TTL_MINUTES, and can be
  used once. Only an HMAC of it (keyed with SECRET_KEY) is stored.
- LOGIN_CODE_MAX_ATTEMPTS wrong codes end the challenge; wrong codes also
  count towards the username + IP lockout (printing/login_protection.py).
- At most LOGIN_CODES_PER_HOUR codes are sent per account, so the feature
  cannot be used to flood a mailbox.
- Entering a code proves that the email address belongs to the user, so it
  also marks the address as verified (digital copies are emailed only to a
  verified address).
- Demonstration only: the seed_demo accounts have made-up addresses. With
  CHAPIFY_DEMO_LOGIN_CODE set (DEBUG on only), those accounts get no email and
  log in with that fixed code instead; their address is not marked verified.
"""

import hashlib
import hmac
import secrets
from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from .login_protection import register_failure, reset_failures
from .models import AuditLog, LoginChallenge, Profile


class TwoFactorError(Exception):
    """The code could not be sent or was not accepted. The message is user-facing."""


def _code_hash(public_id, code):
    message = f"{public_id}:{code}".encode("utf-8")
    return hmac.new(settings.SECRET_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()


def mask_email(email):
    """j***@stud.vu.lt: shown on the code page without revealing the address."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return "your email address"
    return f"{local[:1]}***@{domain}"


def _audit(event_type, description, user):
    AuditLog.objects.create(user=user, event_type=event_type, description=description)


def uses_demo_code(user):
    """True for a demo account while the local demo login code is switched on."""
    return bool(
        settings.DEMO_LOGIN_CODE
        and settings.DEBUG
        and user is not None
        and user.username in settings.DEMO_ACCOUNTS
    )


def send_code(user, purpose, ip="unknown", token_name=""):
    """Create a challenge for ``user`` and email its code. Returns the challenge."""
    email = (user.email or "").strip()
    demo = uses_demo_code(user)
    if not email and not demo:
        raise TwoFactorError(
            "This account has no email address, so the login code cannot be sent. "
            "Please ask an administrator to add one."
        )

    now = timezone.now()
    recent = LoginChallenge.objects.filter(user=user, created_at__gte=now - timedelta(hours=1)).count()
    if recent >= settings.LOGIN_CODES_PER_HOUR:
        raise TwoFactorError("Too many login codes were requested. Please try again in an hour.")

    code = f"{secrets.randbelow(10 ** 6):06d}"
    public_id = secrets.token_urlsafe(24)

    with transaction.atomic():
        # Only the newest code of each kind works.
        LoginChallenge.objects.filter(
            user=user, purpose=purpose, used_at__isnull=True, cancelled_at__isnull=True
        ).update(cancelled_at=now)
        challenge = LoginChallenge.objects.create(
            public_id=public_id,
            user=user,
            purpose=purpose,
            code_hash=_code_hash(public_id, code),
            email=email or "demo@invalid.example",
            ip_address=str(ip)[:64],
            token_name=token_name[:100],
            expires_at=now + timedelta(minutes=settings.LOGIN_CODE_TTL_MINUTES),
        )

    if demo:
        _audit(
            AuditLog.EVENT_LOGIN_CODE_SENT,
            f"Demo account {user.username}: no email sent, the demo login code is accepted "
            f"(local demonstration, from {challenge.ip_address}).",
            user,
        )
        return challenge

    try:
        _send_code_email(user, email, code, purpose, token_name)
    except Exception as error:  # SMTP problems: tell the user instead of failing with an error page
        LoginChallenge.objects.filter(pk=challenge.pk).update(cancelled_at=timezone.now())
        _audit(AuditLog.EVENT_LOGIN_FAILED, f"Login code for {user.username} could not be emailed ({type(error).__name__}).", user)
        raise TwoFactorError("The login code could not be emailed right now. Please try again in a minute.") from error

    _audit(
        AuditLog.EVENT_LOGIN_CODE_SENT,
        f"Login code ({challenge.get_purpose_display().lower()}) sent to {mask_email(email)} "
        f"for {user.username} from {challenge.ip_address}.",
        user,
    )
    return challenge


def _send_code_email(user, email, code, purpose, token_name):
    minutes = settings.LOGIN_CODE_TTL_MINUTES
    where = "the Chapify website" if purpose == LoginChallenge.PURPOSE_WEB else f"the API client '{token_name}'"
    send_mail(
        subject=f"Your Chapify login code: {code}",
        message=(
            f"Hello {user.username},\n\n"
            f"Your login code for {where} is:\n\n    {code}\n\n"
            f"It is valid for {minutes} minutes and can be used once.\n"
            f"If you did not try to log in, someone knows your password: please change it.\n\n"
            "Chapify"
        ),
        from_email=None,
        recipient_list=[email],
    )


def open_challenge(public_id, purpose):
    """The challenge with this id, or None. Does not check whether it is still usable."""
    if not public_id or not isinstance(public_id, str):
        return None
    return LoginChallenge.objects.select_related("user").filter(public_id=public_id, purpose=purpose).first()


def check_code(challenge, code, ip="unknown"):
    """Accept ``code`` for ``challenge`` (once) or raise TwoFactorError.

    On success the challenge is used up and the address is marked verified.
    """
    user = challenge.user
    now = timezone.now()

    if challenge.used_at or challenge.cancelled_at:
        raise TwoFactorError("This login code is no longer valid. Please log in again.")
    if challenge.expires_at <= now:
        raise TwoFactorError("This login code has expired. Please log in again.")
    if challenge.failed_attempts >= settings.LOGIN_CODE_MAX_ATTEMPTS:
        raise TwoFactorError("Too many wrong codes. Please log in again.")
    if not user.is_active:
        raise TwoFactorError("This account is not active.")

    code = "".join(str(code or "").split())  # allow "123 456"
    demo = uses_demo_code(user) and hmac.compare_digest(code, settings.DEMO_LOGIN_CODE)
    if not demo and not hmac.compare_digest(_code_hash(challenge.public_id, code), challenge.code_hash):
        LoginChallenge.objects.filter(pk=challenge.pk).update(failed_attempts=F("failed_attempts") + 1)
        challenge.refresh_from_db()
        register_failure(user.username, ip)
        left = settings.LOGIN_CODE_MAX_ATTEMPTS - challenge.failed_attempts
        _audit(
            AuditLog.EVENT_LOGIN_FAILED,
            f"Wrong login code for {user.username} from {ip} ({max(left, 0)} attempts left).",
            user,
        )
        if left <= 0:
            raise TwoFactorError("Too many wrong codes. Please log in again.")
        raise TwoFactorError(f"That code is not correct. {left} attempt{'s' if left != 1 else ''} left.")

    claimed = LoginChallenge.objects.filter(
        pk=challenge.pk, used_at__isnull=True, cancelled_at__isnull=True
    ).update(used_at=now)
    if not claimed:
        raise TwoFactorError("This login code is no longer valid. Please log in again.")

    reset_failures(user.username, ip)
    if demo:
        # A fixed code proves nothing about the mailbox: the address stays unverified.
        _audit(AuditLog.EVENT_LOGIN_CODE_SENT, f"Demo account {user.username} logged in with the demo login code.", user)
    else:
        mark_email_verified(user, challenge.email, now)
    return user


def mark_email_verified(user, email, when=None):
    if (user.email or "").strip().lower() != (email or "").strip().lower():
        return  # the address changed after the code was sent
    Profile.objects.filter(user=user).update(
        email_verified_at=when or timezone.now(), email_verified_address=email
    )
