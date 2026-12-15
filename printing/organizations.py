"""Organisations, membership by email domain and printer access.

Customer types:
- regular customer: anyone with an account; uses public printers
  (shopping centres, shops, libraries open to the public);
- organisational customer: a user who confirmed an email address at one of
  an organisation's domains (for example @stud.vu.lt); also uses that
  organisation's printers.
Administrators (Profile.ROLE_ADMIN) manage everything.

Membership needs proof that the user owns the address: a signed link is sent
to it, and only opening that link (while logged in as the same user, with the
same email address) makes the user a member. Typing a university address at
registration is therefore not enough to reach the university's printers.
"""

import re

from django.conf import settings
from django.core import signing
from django.core.mail import send_mail
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import AuditLog, COUNTRY_CHOICES, Organization, OrganizationDomain, Printer, Profile

MEMBERSHIP_SALT = "chapify.organization-membership"
DOMAIN_PATTERN = re.compile(r"^(?=.{3,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


class OrganizationError(Exception):
    """A user-facing reason why an organisation action was refused."""


def _audit(description, user=None):
    AuditLog.objects.create(user=user, event_type=AuditLog.EVENT_ORGANIZATION, description=description)


# ---------------------------------------------------------------------------
# Domains
# ---------------------------------------------------------------------------

def normalise_domain(text):
    """'@Stud.VU.lt ' -> 'stud.vu.lt'; raises OrganizationError if it is not a domain."""
    domain = (text or "").strip().lower().lstrip("@").rstrip(".")

    if not DOMAIN_PATTERN.match(domain):
        raise OrganizationError(f"'{text.strip()}' is not a valid email domain, e.g. stud.vu.lt.")

    return domain


def parse_domains(text):
    """Comma- or space-separated domains -> sorted list without duplicates."""
    domains = {normalise_domain(item) for item in re.split(r"[\s,;]+", text or "") if item.strip()}

    if not domains:
        raise OrganizationError("Enter at least one email domain, e.g. stud.vu.lt.")

    return sorted(domains)


def email_domain(email):
    _, _, domain = (email or "").strip().lower().rpartition("@")
    return domain


def organization_for_email(email):
    """The active organisation whose domain (or a parent domain) matches the address."""
    domain = email_domain(email)

    if not domain:
        return None

    parts = domain.split(".")
    # stud.vu.lt -> stud.vu.lt, vu.lt (the longest, most specific rule wins)
    candidates = [".".join(parts[i:]) for i in range(len(parts) - 1)]
    rules = {
        rule.domain: rule
        for rule in OrganizationDomain.objects.filter(
            domain__in=candidates, organization__is_active=True
        ).select_related("organization")
    }

    for candidate in candidates:
        if candidate in rules:
            return rules[candidate].organization

    return None


# ---------------------------------------------------------------------------
# Membership and access
# ---------------------------------------------------------------------------

def user_organization(user):
    """The organisation the user is a confirmed member of (None for regular customers)."""
    if user is None or not user.is_authenticated:
        return None

    profile = Profile.objects.filter(user=user).select_related("organization").first()

    if profile is None or profile.organization is None or not profile.organization.is_active:
        return None

    return profile.organization


def usable_printers_q(organization):
    """Printers that a member of ``organization`` (None: regular customer) may use."""
    query = Q(organization__isnull=True)

    if organization is not None:
        query |= Q(organization=organization)

    return query


def printers_for(user):
    """All printers the user may use that are switched on, ordered by country, city and name."""
    return (
        Printer.objects.filter(usable_printers_q(user_organization(user)), is_on=True)
        .select_related("organization")
        .order_by("country", "city", "printer_name", "id")
    )


def can_use_printer(user, printer):
    return printer is not None and (printer.organization_id is None or (
        (organization := user_organization(user)) is not None and organization.pk == printer.organization_id
    ))


def grouped_printer_choices(printers):
    """Choices for a <select> grouped by country and city: [(group label, [(pk, label), ...]), ...]."""
    countries = dict(COUNTRY_CHOICES)
    groups = {}

    for printer in printers:
        group = f"{printer.city}, {countries.get(printer.country, printer.country)}" if printer.city else countries.get(printer.country, printer.country)
        owner = printer.organization.name if printer.organization_id else "public"
        status = "" if printer.printer_status == Printer.STATUS_AVAILABLE else f" [{printer.get_printer_status_display().lower()}]"
        groups.setdefault(group, []).append((printer.pk, f"{printer.printer_name}, {printer.location} ({owner}){status}"))

    return list(groups.items())


# ---------------------------------------------------------------------------
# Confirmation link
# ---------------------------------------------------------------------------

def membership_token(user, organization):
    return signing.dumps(
        {"u": user.pk, "o": organization.pk, "e": user.email.strip().lower()},
        salt=MEMBERSHIP_SALT,
        compress=True,
    )


def send_membership_email(user, organization, confirm_url_for):
    """Email a confirmation link to the user's address.

    ``confirm_url_for(token)`` builds the absolute link (the view knows the host).
    """
    token = membership_token(user, organization)
    link = confirm_url_for(token)
    hours = settings.ORGANIZATION_CONFIRMATION_HOURS
    send_mail(
        subject=f"Confirm that you belong to {organization.name}",
        message=(
            f"Hello {user.username},\n\n"
            f"Open this link to confirm your address {user.email} and use the printers of "
            f"{organization.name} in Chapify:\n\n{link}\n\n"
            f"The link works for {hours} hours, only while you are logged in as {user.username}. "
            "If you did not ask for this, ignore this email.\n"
        ),
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[user.email],
    )
    _audit(f"Membership confirmation for {organization.name} sent to {user.email}.", user=user)


def confirm_membership(user, token):
    """Make the user a member if the signed link is valid for them. Returns the organisation."""
    try:
        data = signing.loads(
            token,
            salt=MEMBERSHIP_SALT,
            max_age=settings.ORGANIZATION_CONFIRMATION_HOURS * 3600,
        )
    except signing.SignatureExpired:
        raise OrganizationError("This confirmation link has expired. Ask for a new one on the Account page.") from None
    except signing.BadSignature:
        raise OrganizationError("This confirmation link is not valid.") from None

    if data.get("u") != user.pk or data.get("e") != user.email.strip().lower():
        raise OrganizationError("This confirmation link belongs to another account or email address.")

    organization = organization_for_email(user.email)

    if organization is None or organization.pk != data.get("o"):
        raise OrganizationError("Your email address no longer belongs to this organisation.")

    with transaction.atomic():
        updated = Profile.objects.filter(user=user).exclude(organization=organization).update(
            organization=organization, organization_joined_at=timezone.now()
        )

    if updated:
        _audit(f"{user.username} confirmed {user.email} and joined {organization.name}.", user=user)

    return organization


def leave_organization(target_user, actor):
    """Remove the membership (user's own choice or an administrator's decision)."""
    profile = Profile.objects.select_related("organization").get(user=target_user)

    if profile.organization is None:
        raise OrganizationError(f"{target_user.username} is not a member of an organisation.")

    name = profile.organization.name
    Profile.objects.filter(pk=profile.pk).update(organization=None, organization_joined_at=None)
    who = "left" if actor == target_user else f"was removed by {actor.username} from"
    _audit(f"{target_user.username} {who} {name}.", user=actor)
    return name


# ---------------------------------------------------------------------------
# Administration
# ---------------------------------------------------------------------------

def create_organization(name, kind, country, city, domains_text, actor):
    name = (name or "").strip()[:150]

    if not name:
        raise OrganizationError("Enter the organisation's name.")
    if kind not in dict(Organization.KIND_CHOICES):
        raise OrganizationError("Choose the type of organisation.")
    if country not in dict(COUNTRY_CHOICES):
        raise OrganizationError("Choose a country.")

    domains = parse_domains(domains_text)

    try:
        with transaction.atomic():
            organization = Organization.objects.create(
                name=name, kind=kind, country=country, city=(city or "").strip()[:100]
            )
            _set_domains(organization, domains)
    except IntegrityError:
        raise OrganizationError("An organisation with this name already exists.") from None

    _audit(f"Organisation {name} created by {actor.username} (domains: {', '.join(domains)}).", user=actor)
    return organization


def update_domains(organization, domains_text, actor):
    domains = parse_domains(domains_text)

    with transaction.atomic():
        _set_domains(organization, domains)

    _audit(f"Domains of {organization.name} set by {actor.username}: {', '.join(domains)}.", user=actor)
    return domains


def _set_domains(organization, domains):
    taken = (
        OrganizationDomain.objects.filter(domain__in=domains)
        .exclude(organization=organization)
        .select_related("organization")
        .first()
    )

    if taken is not None:
        raise OrganizationError(f"The domain {taken.domain} already belongs to {taken.organization.name}.")

    organization.domains.exclude(domain__in=domains).delete()
    existing = set(organization.domains.values_list("domain", flat=True))
    OrganizationDomain.objects.bulk_create(
        [OrganizationDomain(organization=organization, domain=domain) for domain in domains if domain not in existing]
    )


def set_active(organization, active, actor):
    """Deactivating keeps members and printers, but nobody can use its printers or join."""
    Organization.objects.filter(pk=organization.pk).update(is_active=active)
    organization.is_active = active
    state = "activated" if active else "deactivated"
    _audit(f"Organisation {organization.name} {state} by {actor.username}.", user=actor)
