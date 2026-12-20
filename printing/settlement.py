"""Taking the money: capture what was delivered, release the rest.

The card is only authorised when the customer pays (an authorisation hold, as
hotels and petrol stations do). The amount is reserved on the card but not
charged. When the request is finished, Chapify decides how much to take:

- the job printed everything (or a digital copy only):   the full amount;
- the job failed, e.g. a paper jam on page 4 of 10:       the scan fee (if any)
  plus only the 3 printed pages; the rest is released;
- nothing was printed:                                    nothing, the hold is released.

The decision is recorded in the database first (amount_to_capture, set once,
inside the transaction that ends the job); the gateway is called afterwards,
outside the transaction. If the gateway cannot be reached, the payment stays
HELD with its decided amount and settle_pending() tries again (it runs from
the cleanup_documents command).

Payments confirmed without a hold (charged in full at once) are CAPTURED
from the start and need nothing here.
"""

from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from . import pricing
from .models import AuditLog, PaymentTransaction, PrintRequest

CENT = Decimal("0.01")


def confirmed_payment(print_request):
    return print_request.payments.filter(payment_status=PaymentTransaction.STATUS_CONFIRMED).first()


def price_of_pages(print_request, pages):
    """Printing price of ``pages`` printed sides with the request's settings."""
    settings_ = print_request.settings
    page_price = pricing.calculate_page_price(settings_.color_mode, settings_.paper_format, settings_.duplex_mode)
    return (Decimal(max(pages, 0)) * page_price).quantize(CENT, rounding=ROUND_HALF_UP)


def charge_for_pages(print_request, pages_printed, payment_amount=None):
    """Price of a request of which only ``pages_printed`` sides came out of the printer.

    The scan fee is always charged: the scan (and its digital copy) was delivered.
    """
    amount = Decimal(print_request.scan_fee or 0) + price_of_pages(print_request, pages_printed)
    ceiling = payment_amount if payment_amount is not None else print_request.total_price
    return min(amount, Decimal(ceiling)).quantize(CENT)


def decide(payment, amount, why, user=None):
    """Record how much of the hold to take. Must run inside a transaction.

    Returns True if this call made the decision (it can be made only once).
    """
    amount = Decimal(amount).quantize(CENT)
    decided = PaymentTransaction.objects.filter(
        pk=payment.pk,
        settlement=PaymentTransaction.SETTLEMENT_HELD,
        amount_to_capture__isnull=True,
    ).update(amount_to_capture=amount, updated_at=timezone.now())
    if not decided:
        return False

    payment.refresh_from_db()
    released = payment.amount - amount
    AuditLog.objects.create(
        user=user,
        print_request=payment.print_request,
        event_type=AuditLog.EVENT_PAYMENT_SETTLED,
        description=(
            f"Payment {payment.reference}: {why}; {amount} {payment.currency} will be charged"
            + (f" and {released} {payment.currency} released." if released else ".")
        ),
    )
    transaction.on_commit(lambda: settle(payment))
    return True


def settle(payment):
    """Ask the gateway to capture or release the decided amount. Returns True when done."""
    from .payment_gateways import GatewayUnavailable, get_gateway  # avoids an import cycle

    payment.refresh_from_db()
    if payment.settlement != PaymentTransaction.SETTLEMENT_HELD or payment.amount_to_capture is None:
        return payment.settlement in (PaymentTransaction.SETTLEMENT_CAPTURED, PaymentTransaction.SETTLEMENT_RELEASED)

    amount = payment.amount_to_capture
    try:
        gateway = get_gateway(payment.gateway or None)
        if amount > 0:
            captured = Decimal(gateway.capture(payment, amount)).quantize(CENT)
            new_settlement = PaymentTransaction.SETTLEMENT_CAPTURED
        else:
            gateway.release(payment)
            captured = Decimal("0.00")
            new_settlement = PaymentTransaction.SETTLEMENT_RELEASED
    except GatewayUnavailable as error:
        AuditLog.objects.create(
            print_request=payment.print_request,
            event_type=AuditLog.EVENT_PAYMENT_SETTLED,
            description=f"Payment {payment.reference}: settling {amount} {payment.currency} failed ({error}); will retry.",
        )
        return False

    updated = PaymentTransaction.objects.filter(
        pk=payment.pk, settlement=PaymentTransaction.SETTLEMENT_HELD
    ).update(settlement=new_settlement, captured_amount=captured, settled_at=timezone.now(), updated_at=timezone.now())
    if updated:
        if new_settlement == PaymentTransaction.SETTLEMENT_CAPTURED:
            what = f"{captured} {payment.currency} charged"
            if captured < payment.amount:
                what += f", {payment.amount - captured} {payment.currency} released"
        else:
            what = f"nothing charged, the hold of {payment.amount} {payment.currency} was released"
        AuditLog.objects.create(
            print_request=payment.print_request,
            event_type=AuditLog.EVENT_PAYMENT_SETTLED,
            description=f"Payment {payment.reference} settled at the gateway: {what}.",
        )
    payment.refresh_from_db()
    return True


def settle_pending():
    """Retry settlements whose gateway call failed. Returns the number settled."""
    pending = PaymentTransaction.objects.filter(
        settlement=PaymentTransaction.SETTLEMENT_HELD, amount_to_capture__isnull=False
    ).select_related("print_request")
    return sum(1 for payment in pending if settle(payment))


def describe(payment):
    """Short text for the customer: what was reserved, charged and released."""
    if payment is None:
        return ""
    money = f"{{}} {payment.currency}"
    if payment.settlement == PaymentTransaction.SETTLEMENT_HELD:
        if payment.amount_to_capture is None:
            return f"{money.format(payment.amount)} is reserved on your card. You are charged only for what is delivered."
        return f"{money.format(payment.amount_to_capture)} will be charged; the rest of the reserved amount is being released."
    if payment.settlement == PaymentTransaction.SETTLEMENT_RELEASED:
        return f"Nothing was charged: the reserved {money.format(payment.amount)} was released."
    if payment.settlement == PaymentTransaction.SETTLEMENT_CAPTURED and payment.captured_amount is not None:
        if payment.captured_amount < payment.amount:
            return (
                f"You were charged {money.format(payment.captured_amount)}; "
                f"the remaining {money.format(payment.amount - payment.captured_amount)} was released."
            )
        return f"You were charged {money.format(payment.captured_amount)}."
    return ""


def is_partial(print_request):
    """True if a failed request was charged only for part of what was ordered."""
    if print_request.status != PrintRequest.STATUS_FAILED:
        return False
    payment = confirmed_payment(print_request)
    return bool(payment and payment.amount_to_capture is not None and payment.amount_to_capture < payment.amount)
