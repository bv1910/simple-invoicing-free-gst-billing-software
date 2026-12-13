
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import Optional

from src.api.deps import require_company_role, get_active_company
from src.db.session import get_db
from src.models.company import CompanyProfile
from src.models.financial_year import FinancialYear
from src.models.invoice_series import InvoiceSeries
from src.models.user import User, UserRole
from src.schemas.invoice_series import InvoiceSeriesOut, InvoiceSeriesUpdate
from src.services.financial_year import get_active_fy
from src.services.series import (
    gstr1_number_problem,
    gstr1_series_warning,
    peek_next_sequence,
    shared_number_conflict,
)

router = APIRouter()


def _reaches_gstr1(series: InvoiceSeries, company: CompanyProfile) -> bool:
    """Check whether this voucher type is subject to GSTR-1 number limits."""
    return (
        series.voucher_type in ("sales", "credit_note", "delivery_challan")
        and bool((company.gst or "").strip())
    )


def _series_fy(
    db: Session,
    series: InvoiceSeries,
    company: CompanyProfile,
) -> Optional[FinancialYear]:
    if series.financial_year_id is not None:
        return (
            db.query(FinancialYear)
            .filter(FinancialYear.id == series.financial_year_id)
            .first()
        )

    return get_active_fy(db, company_id=company.id)


def _format_series_for_fy(
    db: Session,
    series: InvoiceSeries,
    company: CompanyProfile,
    target_fy: Optional[FinancialYear] = None,
) -> InvoiceSeries:
    """Borrow the active FY's format only for invoices dated in an older FY."""
    if target_fy is None:
        target_fy = _series_fy(db, series, company)

    if target_fy is None or target_fy.start_date is None:
        return series

    active_fy = get_active_fy(db, company_id=company.id)

    if (
        active_fy is None
        or active_fy.start_date is None
        or active_fy.start_date <= target_fy.start_date
    ):
        return series

    active_series = (
        db.query(InvoiceSeries)
        .filter(
            InvoiceSeries.company_id == company.id,
            InvoiceSeries.voucher_type == series.voucher_type,
            InvoiceSeries.financial_year_id == active_fy.id,
        )
        .first()
    )

    return active_series if active_series is not None else series


def _series_out(
    db: Session,
    series: InvoiceSeries,
    company: CompanyProfile,
) -> InvoiceSeriesOut:
    out = InvoiceSeriesOut.model_validate(series)

    target_fy = _series_fy(db, series, company)
    format_series = _format_series_for_fy(
        db,
        series,
        company,
        target_fy,
    )

    out.next_free_sequence = peek_next_sequence(db, series)

    if _reaches_gstr1(series, company):
        out.gstr1_warning = gstr1_series_warning(
            series,
            target_fy,
            next_sequence=out.next_free_sequence,
            format_series=format_series,
        )

    return out


@router.get("", response_model=list[InvoiceSeriesOut], include_in_schema=False)
@router.get("/", response_model=list[InvoiceSeriesOut])
def list_invoice_series(
    financial_year_id: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    _: User = Depends(require_company_role(UserRole.admin)),
    active_company: CompanyProfile = Depends(get_active_company),
):
    query = db.query(InvoiceSeries).filter(
        InvoiceSeries.company_id == active_company.id
    )

    if financial_year_id is not None:
        query = query.filter(
            InvoiceSeries.financial_year_id == financial_year_id
        )

    return [
        _series_out(db, series, active_company)
        for series in query.order_by(InvoiceSeries.id.asc()).all()
    ]


@router.put("/{series_id}", response_model=InvoiceSeriesOut)
def update_invoice_series(
    series_id: int,
    payload: InvoiceSeriesUpdate,
    db: Session = Depends(get_db),
    _: User = Depends(require_company_role(UserRole.admin)),
    active_company: CompanyProfile = Depends(get_active_company),
):
    series = (
        db.query(InvoiceSeries)
        .filter(
            InvoiceSeries.id == series_id,
            InvoiceSeries.company_id == active_company.id,
        )
        .first()
    )

    if not series:
        raise HTTPException(
            status_code=404,
            detail=f"Invoice series {series_id} not found",
        )

    def format_of(row) -> tuple:
        return (
            row.prefix,
            row.suffix,
            row.include_year,
            row.year_format,
            row.separator,
            row.pad_digits,
        )

    format_before = format_of(series)

    series.prefix = payload.prefix.strip().upper()
    series.suffix = payload.suffix.strip().upper()
    series.include_year = payload.include_year
    series.year_format = payload.year_format
    series.separator = payload.separator
    series.pad_digits = payload.pad_digits

    if payload.next_sequence is not None:
        series.next_sequence = payload.next_sequence

    format_changed = format_of(series) != format_before
    target_fy = _series_fy(db, series, active_company)

    # Validate GSTR-1 limits whenever the numbering format changes.
    if format_changed and _reaches_gstr1(series, active_company):
        problem = gstr1_number_problem(
            series,
            target_fy,
        )

        # The active FY's format is also used for backdated documents.
        # Validate that format against every earlier financial year.
        active_fy = get_active_fy(
            db,
            company_id=active_company.id,
        )

        if (
            not problem
            and active_fy is not None
            and active_fy.start_date is not None
            and series.financial_year_id == active_fy.id
        ):
            other_years = (
                db.query(InvoiceSeries)
                .filter(
                    InvoiceSeries.company_id == active_company.id,
                    InvoiceSeries.voucher_type == series.voucher_type,
                    InvoiceSeries.id != series.id,
                )
                .all()
            )

            for other in other_years:
                other_fy = _series_fy(db, other, active_company)

                if (
                    other_fy is not None
                    and other_fy.start_date is not None
                    and active_fy.start_date > other_fy.start_date
                ):
                    problem = gstr1_number_problem(
                        other,
                        other_fy,
                        series,
                    )

                    if problem:
                        break

        if problem:
            db.rollback()
            raise HTTPException(
                status_code=400,
                detail=problem,
            )

    # Sales and purchase bills share one number space.
    # Refuse format changes that could cause their numbers to overlap.
    if format_changed:
        conflict = shared_number_conflict(
            db,
            series,
            target_fy,
        )

        if conflict:
            db.rollback()
            raise HTTPException(
                status_code=400,
                detail=conflict,
            )

    db.commit()
    db.refresh(series)

    return _series_out(db, series, active_company)
