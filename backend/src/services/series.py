import re
from datetime import date, datetime
from typing import Optional

from sqlalchemy import Integer, cast, func
from sqlalchemy.orm import Session

from src.core.config import settings
from src.models.financial_year import FinancialYear
from src.core.validation import (
    GSTR1_DOCUMENT_NUMBER_MAX_LENGTH,
    GSTR1_DOCUMENT_NUMBER_RULE,
    is_gstr1_document_number,
)
from src.models.invoice_series import InvoiceSeries
from src.services.company_access import company_scope
from src.services.financial_year import get_active_fy, require_financial_year_for_date
from src.services.gst_tax_service import india_today


def _number_head(
    series: InvoiceSeries,
    fy: Optional[FinancialYear],
    invoice_date: Optional[date] = None,
) -> str:
    """Everything a number prints before its counter, e.g. ``INV-2026-``."""
    sep = series.separator

    if series.include_year:
        if series.year_format == "FY":
            year_part = fy.label if fy else "FY"
        elif series.year_format == "MM-YYYY":
            ref = invoice_date if invoice_date is not None else india_today()
            # Month plus calendar year is already unique across financial years,
            # so this format keeps the calendar year (01-2027 for January 2027).
            year_part = ref.strftime("%m") + sep + str(ref.year)
        else:
            ref = invoice_date if invoice_date is not None else india_today()
            # Counters are per financial year, so a whole FY shares one label:
            # the year it starts in. Without a known FY, fall back to the calendar year.
            year_part = str(fy.start_date.year if fy else ref.year)
        return f"{series.prefix}{sep}{year_part}{sep}"
    return f"{series.prefix}{sep}"


def _format_number(
    series: InvoiceSeries,
    seq: int,
    fy: Optional[FinancialYear],
    invoice_date: Optional[date] = None,
) -> str:
    seq_str = str(seq).zfill(series.pad_digits)
    return f"{_number_head(series, fy, invoice_date)}{seq_str}{series.suffix or ''}"


def gstr1_number_problem(
    series: InvoiceSeries,
    fy: Optional[FinancialYear],
    format_series: Optional[InvoiceSeries] = None,
) -> Optional[str]:
    """Why this series would issue numbers GSTR-1 refuses, or None if it would not.

    ``format_series`` is the row whose format the numbers take, when it isn't this
    one: a document in a non-active year borrows the active year's format.
    """
    # Numbers cannot be edited once issued, so leave room for the counter to
    # grow: a format that only just fits today breaks at the next digit.
    sample = _format_number(format_series or series, max(series.next_sequence or 1, 9999), fy)
    if is_gstr1_document_number(sample):
        return None
    return f"This format gives numbers like {sample}. GSTR-1 needs {GSTR1_DOCUMENT_NUMBER_RULE}."


# Sales and purchase bills live in one table with one per-company unique number,
# so a purchase that renders a sales number makes the sales counter skip it.
_SHARED_NUMBER_TYPES = {"sales": "purchase", "purchase": "sales"}


# Example purchase prefixes for the refusal message, first one not in use wins.
_EXAMPLE_PURCHASE_PREFIXES = ("PUR", "PINV", "PB", "BILL")


def _month_starts(fy: Optional[FinancialYear]) -> list[date]:
    """The first day of every month in ``fy``, or in the current financial year without one."""
    if fy is not None:
        first, last = fy.start_date.replace(day=1), fy.end_date
    else:
        today = india_today()
        start_year = today.year if today.month >= 4 else today.year - 1
        first, last = date(start_year, 4, 1), date(start_year + 1, 3, 31)
    months = []
    while first <= last:
        months.append(first)
        first = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    return months


def _number_templates(series: InvoiceSeries, fy: Optional[FinancialYear]) -> set[str]:
    """Every shape this series' numbers take in ``fy``, with the counter left out.

    Renders a sample number on the first day of each month of the series' own
    financial year with a one-digit counter, so two formats that print the same
    way (e.g. prefix INV plus year, or prefix INV-2027 without one in FY 2027-28,
    or INV-05-2026 against MM-YYYY in May) compare equal. Padding is ignored on
    purpose: a 3-digit and a 4-digit series still meet once the counter passes 999.
    """
    probe = InvoiceSeries(
        prefix=series.prefix, suffix=series.suffix or "", include_year=series.include_year,
        year_format=series.year_format, separator=series.separator, pad_digits=1,
    )
    return {_format_number(probe, 0, fy, month) for month in _month_starts(fy)}


def shared_number_conflict(
    db: Session, series: InvoiceSeries, fy: Optional[FinancialYear]
) -> Optional[str]:
    """Why this sales/purchase series would print the other type's numbers, or None.

    Compares with the other type's series row of the same company and financial
    year, across every month of ``fy`` (the year the series' numbers are labelled
    with). Any number both could print is a clash, whatever the two bills' dates,
    because invoice numbers are unique per company. Existing collisions are not
    judged here; callers only ask when the format is being changed.
    """
    other_type = _SHARED_NUMBER_TYPES.get(series.voucher_type)
    if other_type is None:
        return None
    query = db.query(InvoiceSeries).filter(
        InvoiceSeries.company_id == series.company_id,
        InvoiceSeries.voucher_type == other_type,
        InvoiceSeries.id != series.id,
    )
    if series.financial_year_id is None:
        query = query.filter(InvoiceSeries.financial_year_id.is_(None))
    else:
        query = query.filter(InvoiceSeries.financial_year_id == series.financial_year_id)
    others = query.all()
    mine = _number_templates(series, fy)
    if not any(mine & _number_templates(other, fy) for other in others):
        return None
    in_use = {series.prefix, *(other.prefix for other in others)}
    example = next((p for p in _EXAMPLE_PURCHASE_PREFIXES if p not in in_use), None)
    if series.voucher_type == "purchase":
        return (
            "The purchase series can't print the same numbers as sales bills. "
            "Sales bill numbers must run without gaps. "
            + (f"Pick a different prefix, for example {example}." if example else "Pick a different prefix.")
        )
    return (
        "The sales series can't print the same numbers as purchase bills. "
        "Sales bill numbers must run without gaps. "
        + (f"Change the purchase prefix first, for example to {example}, " if example
           else "Change the purchase prefix first, ")
        + "or pick a different sales prefix."
    )


# How close the counter gets to a number GSTR-1 refuses before settings says so.
GSTR1_SERIES_WARN_WITHIN = 100


def gstr1_series_warning(
    series: InvoiceSeries,
    fy: Optional[FinancialYear],
    format_series: Optional[InvoiceSeries] = None,
    next_sequence: Optional[int] = None,
) -> Optional[str]:
    """What to tell the user about a series running out of room, or None.

    Unlike gstr1_number_problem this judges the numbers the series will actually
    issue next, so a format that is fine for years stays quiet until it isn't.
    ``next_sequence`` is the counter the next bill really gets, when the caller
    knows it (the stored one can sit behind numbers already used).
    """
    formatted_by = format_series or series
    seq = next_sequence or series.next_sequence or 1
    number = _format_number(formatted_by, seq, fy)
    if not is_gstr1_document_number(number):
        return (
            f"The next number is {number}, which GSTR-1 will refuse. It needs {GSTR1_DOCUMENT_NUMBER_RULE}. "
            "Change the format before issuing more."
        )
    digits = max(len(str(seq)), formatted_by.pad_digits)
    first_too_long = 10 ** (digits + GSTR1_DOCUMENT_NUMBER_MAX_LENGTH - len(number))
    left = first_too_long - seq
    if left > GSTR1_SERIES_WARN_WITHIN:
        return None
    last_legal = _format_number(formatted_by, first_too_long - 1, fy)
    return (
        f"{left} number{'' if left == 1 else 's'} left before GSTR-1 refuses this series: "
        f"{last_legal} is the last that fits {GSTR1_DOCUMENT_NUMBER_MAX_LENGTH} characters. "
        "Shorten the format before then."
    )


# What a document is numbered with when its company has no series row at all.
# Everything else keeps the historical INV- fallback; a quotation must not, or it
# would print an invoice-style number.
FALLBACK_PREFIXES = {"quotation": "QT", "proforma": "PI", "delivery_challan": "DC"}


def _number_column(voucher_type: str):
    """The model and number column a voucher type's numbers are stored in."""
    # Import here to avoid circular imports
    from src.models.credit_note import CreditNote  # noqa: PLC0415
    from src.models.delivery_challan import DeliveryChallan  # noqa: PLC0415
    from src.models.invoice import Invoice  # noqa: PLC0415
    from src.models.payment import Payment  # noqa: PLC0415
    from src.models.quotation import DOCUMENT_TYPES, Quotation  # noqa: PLC0415

    if voucher_type in DOCUMENT_TYPES:
        model, column = Quotation, Quotation.quotation_number
    elif voucher_type == "delivery_challan":
        model, column = DeliveryChallan, DeliveryChallan.challan_number
    elif voucher_type == "payment":
        model, column = Payment, Payment.payment_number
    elif voucher_type in ("credit_note", "debit_note"):
        model, column = CreditNote, CreditNote.credit_note_number
    else:
        model, column = Invoice, Invoice.invoice_number
    return model, column


# The most a series counter may hold; the settings API refuses more (#1694).
MAX_SEQUENCE = 999_999_999


def _highest_used_sequence(
    db: Session,
    voucher_type: str,
    series: InvoiceSeries,
    fy: Optional[FinancialYear],
    invoice_date: Optional[date],
    company_id: Optional[int],
) -> int:
    """The highest counter this company has already printed in this exact format.

    One aggregate query. Matches numbers that start with the format's head, end
    with its suffix and read a whole number of at most nine digits in between,
    so INV-010 and INV-10 both count as 10 while INV-2026-004 or BILL-009 do not
    count for prefix INV. Longer numbers (the timestamps an old fallback issued,
    e.g. INV-1796904638) are past what the counter can hold, so they are ignored.
    Returns 0 when nothing matches.
    """
    model, column = _number_column(voucher_type)
    head = _number_head(series, fy, invoice_date)
    suffix = series.suffix or ""
    digits = len(str(MAX_SEQUENCE))
    counter = func.substr(column, len(head) + 1, func.length(column) - len(head) - len(suffix))
    query = db.query(func.max(cast(counter, Integer))).filter(
        column.startswith(head, autoescape=True),
        column.regexp_match(rf"^{re.escape(head)}[0-9]{{1,{digits}}}{re.escape(suffix)}$"),
    )
    if company_id is not None:
        query = query.filter(company_scope(model.company_id, company_id))
    return query.scalar() or 0


def _next_free_sequence(
    db: Session,
    voucher_type: str,
    series: InvoiceSeries,
    format_series: InvoiceSeries,
    fy: Optional[FinancialYear],
    invoice_date: Optional[date],
    company_id: Optional[int],
) -> tuple[int, str]:
    """The first counter at or after the stored one whose number is free, and that number.

    The stored counter's number is normally free, which costs one indexed lookup.
    Only when it is taken (rollback leftovers, a new year that restarts at 1 with
    "Include year" off) does it jump past the highest number already used in
    this format, so it never steps through a whole year's numbers. Never
    invents a number outside the format.
    """
    seq = series.next_sequence or 1
    number = _format_number(format_series, seq, fy, invoice_date)
    if not _number_taken(db, voucher_type, number, company_id):
        return seq, number
    seq = max(
        seq + 1,
        _highest_used_sequence(db, voucher_type, format_series, fy, invoice_date, company_id) + 1,
    )
    # The jump leaves nothing taken above it; this only guards odd leftovers.
    while True:
        number = _format_number(format_series, seq, fy, invoice_date)
        if not _number_taken(db, voucher_type, number, company_id):
            return seq, number
        seq += 1


def _number_taken(db: Session, voucher_type: str, number: str, company_id: Optional[int]) -> bool:
    """Whether ``number`` is already used by a document of this voucher type.

    Looks in the table the number will actually be stored in -- credit and debit
    notes live in credit_notes, not invoices -- and only inside the company,
    because that is what the (company_id, number) unique constraints enforce.
    With no company (single-tenant callers only) the check stays global.
    """
    model, column = _number_column(voucher_type)
    query = db.query(model.id).filter(column == number)
    if company_id is not None:
        query = query.filter(company_scope(model.company_id, company_id))
    return query.first() is not None


def generate_next_number(
    db: Session,
    voucher_type: str,
    financial_year_id: Optional[int] = None,
    invoice_date: Optional[date] = None,
    active_financial_year_id: Optional[int] = None,
    company_id: Optional[int] = None,
) -> str:
    """Atomically increment the series counter and return the formatted number.

    Lookup order:
    1. Exact match on (voucher_type, financial_year_id) if provided.
    2. Fall back to a row with NULL financial_year_id for backward compatibility.

    When the invoice belongs to a non-active FY (backdated/forward-dated),
    format settings (prefix, year_format, separator, etc.) are taken from the
    active FY's series so the user only needs to configure one place.  The
    sequence counter and FY label always come from the target FY.

    If the generated number is already used by this company's documents of the
    same kind (e.g. due to a previous rolled-back transaction or cross-FY series
    overlap), the counter is advanced until a free number is found. Numbers are
    unique per company, so another company's documents never cause a skip.

    A dated document is refused (400) when the company has financial years but
    none covers the date, so it can never take a number in a year that does not
    contain it (#1132).
    """
    if company_id is None and settings.is_shared_hosting:
        # Without a company every lookup below would pick any tenant's series
        # and advance its counter.
        raise ValueError("generate_next_number requires a company_id in shared hosting")

    if invoice_date is not None:
        require_financial_year_for_date(db, invoice_date, company_id=company_id)

    series = None

    if financial_year_id is not None:
        series_query = db.query(InvoiceSeries).filter(
            InvoiceSeries.voucher_type == voucher_type,
            InvoiceSeries.financial_year_id == financial_year_id,
        )
        if company_id is not None:
            series_query = series_query.filter(InvoiceSeries.company_id == company_id)
        series = series_query.with_for_update().first()

    if series is None:
        # Fallback: NULL financial_year_id row (legacy / backward compat)
        fallback_query = (
            db.query(InvoiceSeries)
            .filter(
                InvoiceSeries.voucher_type == voucher_type,
                InvoiceSeries.financial_year_id.is_(None),
            )
        )
        if company_id is not None:
            fallback_query = fallback_query.filter(InvoiceSeries.company_id == company_id)
        series = fallback_query.with_for_update().first()

    if not series:
        # No series configured — fall back to a simple INV-NNNNNN sequence,
        # skipping any numbers this company already used so repeats (e.g.
        # duplicating an invoice) don't collide on the unique number constraint.
        prefix = FALLBACK_PREFIXES.get(voucher_type, "INV")
        for seq in range(1, 1_000_000):
            number = f"{prefix}-{seq:06d}"
            if not _number_taken(db, voucher_type, number, company_id):
                return number
        return f"{prefix}-{int(datetime.utcnow().timestamp())}"

    # When the invoice is for a different FY than the active one, borrow the
    # active FY's series for format settings (prefix, year_format, separator,
    # include_year, pad_digits).  This ensures the user-configured numbering
    # style is applied consistently even for backdated/forward-dated invoices.
    format_series = series


    linked_fy = _label_fy(db, series, format_series, financial_year_id)

    # Jump the counter past every number this company already used in this
    # format (rollback leftovers, a new year restarting at 1) and store it.
    seq, number = _next_free_sequence(
        db, voucher_type, series, format_series, linked_fy, invoice_date, company_id
    )
    series.next_sequence = seq + 1
    return number


def _label_fy(
    db: Session,
    series: InvoiceSeries,
    format_series: InvoiceSeries,
    financial_year_id: Optional[int],
) -> Optional[FinancialYear]:
    """The FY a number's year label comes from: always the target FY, not the active one.

    So a December 2025 invoice gets "2025-26", not "2026-27", and a March 2027
    invoice in 2026-27 gets 2026, not 2027.
    """
    if format_series.include_year and format_series.year_format in ("FY", "YYYY", "MM-YYYY"):
        fy_id = financial_year_id if financial_year_id is not None else series.financial_year_id
        if fy_id is not None:
            return db.query(FinancialYear).filter(FinancialYear.id == fy_id).first()
    return None


def peek_next_sequence(db: Session, series: InvoiceSeries) -> int:
    """The counter the next bill of this series will really get; changes nothing.

    Same rules as generate_next_number, so settings can show the number the
    bill will be issued with rather than the stored counter.
    """
    format_series = series
    active_fy = get_active_fy(db, company_id=series.company_id)
    if active_fy is not None and active_fy.id != series.financial_year_id:
        active_series = db.query(InvoiceSeries).filter(
            InvoiceSeries.company_id == series.company_id,
            InvoiceSeries.voucher_type == series.voucher_type,
            InvoiceSeries.financial_year_id == active_fy.id,
        ).first()
        if active_series is not None:
            format_series = active_series
    fy = _label_fy(db, series, format_series, series.financial_year_id)
    seq, _ = _next_free_sequence(
        db, series.voucher_type, series, format_series, fy, None, series.company_id
    )
    return seq
