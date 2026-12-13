
import re
from datetime import date, datetime
from typing import Optional

from sqlalchemy import Integer, cast, func
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.validation import (
    GSTR1_DOCUMENT_NUMBER_MAX_LENGTH,
    GSTR1_DOCUMENT_NUMBER_RULE,
    is_gstr1_document_number,
)
from src.models.financial_year import FinancialYear
from src.models.invoice_series import InvoiceSeries
from src.services.company_access import company_scope
from src.services.financial_year import get_active_fy, require_financial_year_for_date
from src.services.gst_tax_service import india_today


def _number_head(
    series: InvoiceSeries,
    fy: Optional[FinancialYear],
    invoice_date: Optional[date] = None,
) -> str:
    """Everything a number prints before its counter, e.g. INV-2026-."""
    sep = series.separator

    if series.include_year:
        if series.year_format == "FY":
            year_part = fy.label if fy else "FY"
        elif series.year_format == "MM-YYYY":
            ref = invoice_date if invoice_date is not None else india_today()
            year_part = ref.strftime("%m") + sep + str(ref.year)
        else:
            ref = invoice_date if invoice_date is not None else india_today()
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

    format_series is the row whose format the numbers take when it isn't this
    one. A backdated document borrows the active year's format.
    """
    sample = _format_number(
        format_series or series,
        max(series.next_sequence or 1, 9999),
        fy,
    )

    if is_gstr1_document_number(sample):
        return None

    return (
        f"This format gives numbers like {sample}. "
        f"GSTR-1 needs {GSTR1_DOCUMENT_NUMBER_RULE}."
    )


_SHARED_NUMBER_TYPES = {"sales": "purchase", "purchase": "sales"}

_EXAMPLE_PURCHASE_PREFIXES = ("PUR", "PINV", "PB", "BILL")


def _month_starts(fy: Optional[FinancialYear]) -> list[date]:
    """The first day of every month in fy, or the current FY without one."""
    if fy is not None:
        first, last = fy.start_date.replace(day=1), fy.end_date
    else:
        today = india_today()
        start_year = today.year if today.month >= 4 else today.year - 1
        first, last = date(start_year, 4, 1), date(start_year + 1, 3, 31)

    months = []

    while first <= last:
        months.append(first)
        first = date(
            first.year + first.month // 12,
            first.month % 12 + 1,
            1,
        )

    return months


def _number_templates(
    series: InvoiceSeries,
    fy: Optional[FinancialYear],
) -> set[str]:
    """Every shape this series' numbers take in fy, with the counter omitted."""
    probe = InvoiceSeries(
        prefix=series.prefix,
        suffix=series.suffix or "",
        include_year=series.include_year,
        year_format=series.year_format,
        separator=series.separator,
        pad_digits=1,
    )

    return {
        _format_number(probe, 0, fy, month)
        for month in _month_starts(fy)
    }


def shared_number_conflict(
    db: Session,
    series: InvoiceSeries,
    fy: Optional[FinancialYear],
) -> Optional[str]:
    """Why this sales/purchase series would print the other type's numbers."""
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
        query = query.filter(
            InvoiceSeries.financial_year_id == series.financial_year_id
        )

    others = query.all()
    mine = _number_templates(series, fy)

    if not any(mine & _number_templates(other, fy) for other in others):
        return None

    in_use = {series.prefix, *(other.prefix for other in others)}
    example = next(
        (p for p in _EXAMPLE_PURCHASE_PREFIXES if p not in in_use),
        None,
    )

    if series.voucher_type == "purchase":
        return (
            "The purchase series can't print the same numbers as sales bills. "
            "Sales bill numbers must run without gaps. "
            + (
                f"Pick a different prefix, for example {example}."
                if example
                else "Pick a different prefix."
            )
        )

    return (
        "The sales series can't print the same numbers as purchase bills. "
        "Sales bill numbers must run without gaps. "
        + (
            f"Change the purchase prefix first, for example to {example}, "
            if example
            else "Change the purchase prefix first, "
        )
        + "or pick a different sales prefix."
    )


GSTR1_SERIES_WARN_WITHIN = 100


def gstr1_series_warning(
    series: InvoiceSeries,
    fy: Optional[FinancialYear],
    format_series: Optional[InvoiceSeries] = None,
    next_sequence: Optional[int] = None,
) -> Optional[str]:
    """Warn when the next number is close to the GSTR-1 character limit."""
    formatted_by = format_series or series
    seq = next_sequence or series.next_sequence or 1
    number = _format_number(formatted_by, seq, fy)

    if not is_gstr1_document_number(number):
        return (
            f"The next number is {number}, which GSTR-1 will refuse. "
            f"It needs {GSTR1_DOCUMENT_NUMBER_RULE}. "
            "Change the format before issuing more."
        )

    digits = max(len(str(seq)), formatted_by.pad_digits)
    first_too_long = 10 ** (
        digits + GSTR1_DOCUMENT_NUMBER_MAX_LENGTH - len(number)
    )
    left = first_too_long - seq

    if left > GSTR1_SERIES_WARN_WITHIN:
        return None

    last_legal = _format_number(
        formatted_by,
        first_too_long - 1,
        fy,
    )

    return (
        f"{left} number{'' if left == 1 else 's'} left before GSTR-1 refuses "
        f"this series: {last_legal} is the last that fits "
        f"{GSTR1_DOCUMENT_NUMBER_MAX_LENGTH} characters. "
        "Shorten the format before then."
    )


FALLBACK_PREFIXES = {
    "quotation": "QT",
    "proforma": "PI",
    "delivery_challan": "DC",
}


def _number_column(voucher_type: str):
    """The model and number column a voucher type's numbers are stored in."""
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


MAX_SEQUENCE = 999_999_999


def _highest_used_sequence(
    db: Session,
    voucher_type: str,
    series: InvoiceSeries,
    fy: Optional[FinancialYear],
    invoice_date: Optional[date],
    company_id: Optional[int],
) -> int:
    """Find the highest counter already printed in this exact format."""
    model, column = _number_column(voucher_type)
    head = _number_head(series, fy, invoice_date)
    suffix = series.suffix or ""
    digits = len(str(MAX_SEQUENCE))

    counter = func.substr(
        column,
        len(head) + 1,
        func.length(column) - len(head) - len(suffix),
    )

    query = db.query(func.max(cast(counter, Integer))).filter(
        column.startswith(head, autoescape=True),
        column.regexp_match(
            rf"^{re.escape(head)}[0-9]{{1,{digits}}}{re.escape(suffix)}$"
        ),
    )

    if company_id is not None:
        query = query.filter(company_scope(model.company_id, company_id))

    return query.scalar() or 0


def _number_taken(
    db: Session,
    voucher_type: str,
    number: str,
    company_id: Optional[int],
) -> bool:
    """Whether number is already used by a document of this voucher type."""
    model, column = _number_column(voucher_type)
    query = db.query(model.id).filter(column == number)

    if company_id is not None:
        query = query.filter(company_scope(model.company_id, company_id))

    return query.first() is not None


def _next_free_sequence(
    db: Session,
    voucher_type: str,
    series: InvoiceSeries,
    format_series: InvoiceSeries,
    fy: Optional[FinancialYear],
    invoice_date: Optional[date],
    company_id: Optional[int],
) -> tuple[int, str]:
    """Find the first available counter and its formatted number."""
    seq = series.next_sequence or 1
    number = _format_number(format_series, seq, fy, invoice_date)

    if not _number_taken(db, voucher_type, number, company_id):
        return seq, number

    seq = max(
        seq + 1,
        _highest_used_sequence(
            db,
            voucher_type,
            format_series,
            fy,
            invoice_date,
            company_id,
        ) + 1,
    )

    while True:
        number = _format_number(format_series, seq, fy, invoice_date)

        if not _number_taken(db, voucher_type, number, company_id):
            return seq, number

        seq += 1


def _label_fy(
    db: Session,
    series: InvoiceSeries,
    format_series: InvoiceSeries,
    financial_year_id: Optional[int],
) -> Optional[FinancialYear]:
    """The number's year label always comes from the target financial year."""
    if (
        format_series.include_year
        and format_series.year_format in ("FY", "YYYY", "MM-YYYY")
    ):
        fy_id = (
            financial_year_id
            if financial_year_id is not None
            else series.financial_year_id
        )

        if fy_id is not None:
            return (
                db.query(FinancialYear)
                .filter(FinancialYear.id == fy_id)
                .first()
            )

    return None


def generate_next_number(
    db: Session,
    voucher_type: str,
    financial_year_id: Optional[int] = None,
    invoice_date: Optional[date] = None,
    active_financial_year_id: Optional[int] = None,
    company_id: Optional[int] = None,
) -> str:
    """Generate the next available invoice number.

    Backdated documents borrow the active FY's format only when the active
    financial year starts after the target financial year.

    Same-year and forward-dated documents use the target FY's own format.
    The target FY always supplies the sequence counter and year label.
    """
    if company_id is None and settings.is_shared_hosting:
        raise ValueError(
            "generate_next_number requires a company_id in shared hosting"
        )

    if invoice_date is not None:
        require_financial_year_for_date(
            db,
            invoice_date,
            company_id=company_id,
        )

    series = None

    if financial_year_id is not None:
        series_query = db.query(InvoiceSeries).filter(
            InvoiceSeries.voucher_type == voucher_type,
            InvoiceSeries.financial_year_id == financial_year_id,
        )

        if company_id is not None:
            series_query = series_query.filter(
                InvoiceSeries.company_id == company_id
            )

        series = series_query.with_for_update().first()

    if series is None:
        fallback_query = (
            db.query(InvoiceSeries)
            .filter(
                InvoiceSeries.voucher_type == voucher_type,
                InvoiceSeries.financial_year_id.is_(None),
            )
        )

        if company_id is not None:
            fallback_query = fallback_query.filter(
                InvoiceSeries.company_id == company_id
            )

        series = fallback_query.with_for_update().first()

    if not series:
        prefix = FALLBACK_PREFIXES.get(voucher_type, "INV")

        for seq in range(1, 1_000_000):
            number = f"{prefix}-{seq:06d}"

            if not _number_taken(
                db,
                voucher_type,
                number,
                company_id,
            ):
                return number

        return f"{prefix}-{int(datetime.utcnow().timestamp())}"

    # The target series controls the counter. The format may come from
    # the active FY only when this is a backdated document.
    format_series = series

    if (
        active_financial_year_id is not None
        and financial_year_id is not None
        and active_financial_year_id != financial_year_id
    ):
        active_fy = (
            db.query(FinancialYear)
            .filter(FinancialYear.id == active_financial_year_id)
            .first()
        )

        target_fy = (
            db.query(FinancialYear)
            .filter(FinancialYear.id == financial_year_id)
            .first()
        )

        if (
            active_fy is not None
            and target_fy is not None
            and active_fy.start_date > target_fy.start_date
        ):
            active_series_query = db.query(InvoiceSeries).filter(
                InvoiceSeries.voucher_type == voucher_type,
                InvoiceSeries.financial_year_id == active_financial_year_id,
            )

            if company_id is not None:
                active_series_query = active_series_query.filter(
                    InvoiceSeries.company_id == company_id
                )

            active_series = active_series_query.first()

            if active_series is not None:
                format_series = active_series

    linked_fy = _label_fy(
        db,
        series,
        format_series,
        financial_year_id,
    )

    seq, number = _next_free_sequence(
        db,
        voucher_type,
        series,
        format_series,
        linked_fy,
        invoice_date,
        company_id,
    )

    series.next_sequence = seq + 1

    return number


def peek_next_sequence(
    db: Session,
    series: InvoiceSeries,
) -> int:
    """Return the next available counter without changing the series."""
    format_series = series

    active_fy = get_active_fy(
        db,
        company_id=series.company_id,
    )

    target_fy = None

    if series.financial_year_id is not None:
        target_fy = (
            db.query(FinancialYear)
            .filter(FinancialYear.id == series.financial_year_id)
            .first()
        )

    # Use the active format only when the target FY is earlier.
    if (
        active_fy is not None
        and target_fy is not None
        and active_fy.start_date > target_fy.start_date
    ):
        active_series = (
            db.query(InvoiceSeries)
            .filter(
                InvoiceSeries.company_id == series.company_id,
                InvoiceSeries.voucher_type == series.voucher_type,
                InvoiceSeries.financial_year_id == active_fy.id,
            )
            .first()
        )

        if active_series is not None:
            format_series = active_series

    fy = _label_fy(
        db,
        series,
        format_series,
        series.financial_year_id,
    )

    seq, _ = _next_free_sequence(
        db,
        series.voucher_type,
        series,
        format_series,
        fy,
        None,
        series.company_id,
    )

    return seq
