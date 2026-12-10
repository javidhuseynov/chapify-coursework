"""Price calculation for print requests (thesis section 4.5).

    pagePrice  = basePagePrice x colorCoefficient x paperCoefficient x duplexCoefficient
    totalPrice = documentPages x copies x pagePrice

Scanning a paper document (scan to digital copy, or copying it) adds a fee
for every scanned page:

    scanFee    = scannedPages x SCAN_PAGE_PRICE
    printFee   = selectedPages x copies x pagePrice      (only if copies are printed)
    totalPrice = scanFee + printFee

All arithmetic uses Decimal so that money values are exact. The total is
rounded once, at the end, to whole cents using ROUND_HALF_UP.

This module has no Django dependency so that it can be unit tested on its own.
"""

from decimal import ROUND_HALF_UP, Decimal

BASE_PAGE_PRICE = Decimal("0.10")  # EUR, black-and-white A4 one-sided

COLOR_COEFFICIENTS = {
    "BW": Decimal("1.00"),
    "COLOR": Decimal("2.00"),
}

PAPER_COEFFICIENTS = {
    "A4": Decimal("1.00"),
    "A3": Decimal("1.80"),
}

DUPLEX_COEFFICIENTS = {
    "ONE_SIDED": Decimal("1.00"),
    "DOUBLE_SIDED": Decimal("0.90"),
}

# EUR per scanned page. Example tariff like BASE_PAGE_PRICE; set the real one here.
SCAN_PAGE_PRICE = Decimal("0.05")

CENT = Decimal("0.01")


def calculate_page_price(color_mode: str, paper_format: str, duplex_mode: str) -> Decimal:
    try:
        return (
            BASE_PAGE_PRICE
            * COLOR_COEFFICIENTS[color_mode]
            * PAPER_COEFFICIENTS[paper_format]
            * DUPLEX_COEFFICIENTS[duplex_mode]
        )
    except KeyError as exc:
        raise ValueError(f"Unknown print setting: {exc.args[0]}") from exc


def calculate_total_price(
    document_pages: int,
    copies: int,
    color_mode: str,
    paper_format: str,
    duplex_mode: str,
) -> Decimal:
    if document_pages < 1 or copies < 1:
        raise ValueError("Pages and copies must be positive.")

    page_price = calculate_page_price(color_mode, paper_format, duplex_mode)
    total = Decimal(document_pages) * Decimal(copies) * page_price
    return total.quantize(CENT, rounding=ROUND_HALF_UP)


def calculate_scan_fee(scanned_pages: int) -> Decimal:
    if scanned_pages < 0:
        raise ValueError("Scanned pages cannot be negative.")
    return (Decimal(scanned_pages) * SCAN_PAGE_PRICE).quantize(CENT, rounding=ROUND_HALF_UP)


def calculate_request_price(
    selected_pages: int,
    copies: int,
    color_mode: str,
    paper_format: str,
    duplex_mode: str,
    scanned_pages: int = 0,
    print_copies: bool = True,
):
    """Price of a whole request as (scan_fee, print_fee, total).

    ``print_copies`` is False for a scan that is only delivered as a digital copy.
    """
    scan_fee = calculate_scan_fee(scanned_pages)
    print_fee = (
        calculate_total_price(selected_pages, copies, color_mode, paper_format, duplex_mode)
        if print_copies
        else Decimal("0.00")
    )
    total = scan_fee + print_fee

    if total <= 0:
        raise ValueError("A request must cost something: print copies or scan at least one page.")

    return scan_fee, print_fee, total
