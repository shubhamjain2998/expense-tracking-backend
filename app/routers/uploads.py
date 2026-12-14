"""Statement ingestion — parse PDF / pasted text and persist raw transactions.

Files are SHA-256 hashed and recorded in ``uploaded_files``; subsequent uploads
of the same body return 409 Conflict.
"""

import hashlib
import json
import uuid
from datetime import datetime, time
from decimal import ROUND_HALF_UP, Decimal
from typing import Iterable, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import ProcessedTransaction, RawTransaction, UploadedFile, User
from app.schemas import (
    JsonImportRequest,
    ParseTextRequest,
    PreviewRow,
    PreviewStatementResponse,
    RawTransactionOut,
    UploadStatementResponse,
)
from app.services.normalizer import clean_description
from app.services.pdf_parser import (
    PdfPasswordIncorrect,
    PdfPasswordRequired,
    parse_bank_statement,
)
from app.services.text_parser import parse_bank_statement_text

router = APIRouter(prefix="/uploads", tags=["uploads"])

_ALLOWED_CONTENT_TYPES = {
    "application/pdf",
    "application/octet-stream",  # some HTTP clients send this for PDFs
    "application/x-pdf",
}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_duplicate(content_hash: str, user_id: uuid.UUID, db: Session) -> None:
    """Raise 409 if this hash was already imported and still has active transactions.

    If the prior upload exists but all its raw transactions have been deleted,
    the UploadedFile record is removed so the same file can be re-imported.
    """
    from app.models import RawTransaction

    existing = db.execute(
        select(UploadedFile).where(
            UploadedFile.user_id == user_id,
            UploadedFile.content_hash == content_hash,
        )
    ).scalar_one_or_none()
    if existing is None:
        return

    # Check if any non-deleted raw transactions still reference this upload
    active = (
        db.execute(
            select(RawTransaction).where(
                RawTransaction.upload_id == existing.id,
                RawTransaction.status != "deleted",
            )
        )
        .scalars()
        .first()
    )

    if active is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                "This statement has already been imported. "
                "Review matching rows and explicitly select any intentional repeats."
            ),
        )

    # All transactions from this upload have been deleted — clean up and allow re-import
    db.delete(existing)
    db.flush()


def _record_upload(
    content_hash: str,
    user_id: uuid.UUID,
    source_type: str,
    filename: Optional[str],
    db: Session,
) -> UploadedFile:
    record = UploadedFile(
        user_id=user_id,
        content_hash=content_hash,
        source_type=source_type,
        filename=filename,
    )
    db.add(record)
    db.flush()  # populate record.id before linking raw transactions
    return record


def _save_rows(
    rows: Iterable,
    user_id: uuid.UUID,
    db: Session,
    content_hash: str,
    source_type: str,
    *,
    filename: Optional[str] = None,
    excluded: frozenset[int] = frozenset(),
    allowed: frozenset[int] = frozenset(),
    request_id: Optional[uuid.UUID] = None,
    parser_skipped: int = 0,
    parser_skipped_rows: Optional[list[str]] = None,
    warnings: Optional[list[str]] = None,
) -> UploadStatementResponse:
    """Check active ledger rows before inserting, serialising uploads per account."""
    candidates = [
        (
            index,
            (
                row.txn_date
                if isinstance(row.txn_date, datetime)
                else datetime.combine(row.txn_date, time.min)
            ),
            clean_description(row.description),
            Decimal(str(row.amount)),
        )
        for index, row in enumerate(rows)
        if index not in excluded
    ]
    if not candidates:
        return UploadStatementResponse(
            inserted=0,
            skipped=parser_skipped,
            skipped_rows=parser_skipped_rows or [],
            rows=[],
            warnings=warnings or [],
        )

    db.execute(select(User.id).where(User.id == user_id).with_for_update()).first()
    if allowed:
        if request_id is None:
            raise HTTPException(
                status_code=422,
                detail="A request ID is required to include repeated rows.",
            )
        content_hash = _sha256(f"{content_hash}:{request_id}".encode())
        _check_duplicate(content_hash, user_id, db)

    dates = [date.date() for _, date, _, _ in candidates]
    lower = datetime.combine(min(dates), time.min)
    upper = datetime.combine(max(dates), time.max)
    requested = {
        (
            date.date(),
            desc.casefold(),
            amount.quantize(Decimal(".01"), rounding=ROUND_HALF_UP),
        )
        for _, date, desc, amount in candidates
    }
    known = set()
    for model in (RawTransaction, ProcessedTransaction):
        stmt = select(model.txn_date, model.description, model.amount).where(
            model.user_id == user_id, model.txn_date >= lower, model.txn_date <= upper
        )
        if model is RawTransaction:
            stmt = stmt.where(RawTransaction.status != "deleted")
        for date, desc, amount in db.execute(stmt):
            signature = (date.date(), desc.casefold(), amount)
            if signature in requested:
                known.add(signature)

    existing = db.scalar(
        select(UploadedFile).where(
            UploadedFile.user_id == user_id, UploadedFile.content_hash == content_hash
        )
    )
    skipped = []
    insert = []
    for index, date, desc, amount in candidates:
        signature = (
            date.date(),
            desc.casefold(),
            amount.quantize(Decimal(".01"), rounding=ROUND_HALF_UP),
        )
        if signature in known and index not in allowed:
            skipped.append(f"Row {index + 1} matched another transaction.")
            continue
        known.add(signature)
        insert.append((date, desc, amount))

    if not insert and existing is not None:
        _check_duplicate(content_hash, user_id, db)
    saved = []
    if insert:
        upload = (
            existing
            if existing is not None
            else _record_upload(content_hash, user_id, source_type, filename, db)
        )
        saved = [
            RawTransaction(
                user_id=user_id,
                txn_date=date,
                description=desc,
                amount=amount,
                status="pending",
                upload_id=upload.id,
            )
            for date, desc, amount in insert
        ]
        db.add_all(saved)
        db.flush()
        response_rows = [RawTransactionOut.model_validate(row) for row in saved]
        db.commit()
    else:
        response_rows = []

    return UploadStatementResponse(
        inserted=len(saved),
        skipped=parser_skipped + len(skipped),
        skipped_rows=[*(parser_skipped_rows or []), *skipped],
        rows=response_rows,
        warnings=[
            *(warnings or []),
            *([f"{len(skipped)} matching rows skipped at save."] if skipped else []),
        ],
    )


def _require_pdf(file: UploadFile) -> None:
    """Raise 422 if the uploaded file does not look like a PDF."""
    filename = file.filename or ""
    if not filename.lower().endswith(".pdf"):
        raise HTTPException(
            status_code=422,
            detail="Only PDF files are accepted. Please upload a .pdf file.",
        )


def _parse_pdf_or_422(pdf_bytes: bytes, password: Optional[str]):
    """Parse bytes through the PDF parser, mapping encryption errors to typed
    422 responses so the client can show a password prompt instead of a
    generic "failed to parse" toast. Password is never logged or persisted."""
    try:
        return parse_bank_statement(pdf_bytes, password=password)
    except PdfPasswordRequired as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "pdf_password_required",
                "message": (
                    "This PDF is password-protected. Enter the password to unlock it."
                ),
            },
        ) from exc
    except PdfPasswordIncorrect as exc:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "pdf_password_incorrect",
                "message": "The password didn't unlock the PDF. Please try again.",
            },
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Failed to parse PDF: {exc}",
        ) from exc


# ── POST /uploads/statement ───────────────────────────────────────────────────


@router.post("/statement", response_model=UploadStatementResponse, status_code=201)
async def upload_statement(
    file: UploadFile = File(..., description="Bank statement PDF"),
    password: Optional[str] = Form(
        default=None,
        description="Password for an encrypted PDF. Held in memory only.",
    ),
    exclude_indices: Optional[str] = Form(
        default=None,
        description=(
            "Comma-separated zero-based indices of parsed rows to exclude from "
            "insertion. Omit (or send empty string) to insert all rows. "
            "Example: '0,3,7' skips the 1st, 4th, and 8th rows."
        ),
    ),
    allow_duplicate_indices: Optional[str] = Form(default=None),
    request_id: Optional[uuid.UUID] = Form(default=None),
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
) -> UploadStatementResponse:
    """
    Parse a bank-statement PDF and persist extracted transactions as
    raw_transactions with status='pending'.

    ``exclude_indices`` allows the client to atomically exclude specific preview
    rows from insertion, replacing the prior pattern of import-all then
    delete-excluded in a separate step.
    """
    _require_pdf(file)

    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise HTTPException(status_code=422, detail="Uploaded file is empty.")

    # Parse the optional exclude list — integers only, duplicates collapsed.
    excluded: set[int] = set()
    if exclude_indices:
        try:
            excluded = {int(x.strip()) for x in exclude_indices.split(",") if x.strip()}
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail="exclude_indices must be a comma-separated list of integers.",
            )

    try:
        allowed = (
            frozenset(int(value) for value in allow_duplicate_indices.split(","))
            if allow_duplicate_indices
            else frozenset()
        )
    except ValueError:
        raise HTTPException(
            status_code=422, detail="Duplicate row indices must be integers."
        )

    result = _parse_pdf_or_422(pdf_bytes, password)

    if not result.rows:
        raise HTTPException(
            status_code=422,
            detail=(
                "No transactions could be extracted from this PDF. "
                f"Rows skipped: {result.skipped}. "
                "Ensure it is a supported bank statement format."
            ),
        )

    return _save_rows(
        result.rows,
        user_id,
        db,
        _sha256(pdf_bytes),
        "pdf",
        filename=file.filename,
        excluded=frozenset(excluded),
        allowed=allowed,
        request_id=request_id,
        parser_skipped=result.skipped,
        parser_skipped_rows=result.skipped_rows,
        warnings=result.warnings,
    )


# ── POST /uploads/json-import ─────────────────────────────────────────────────


@router.post("/json-import", response_model=UploadStatementResponse, status_code=201)
def json_import(
    body: JsonImportRequest,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
) -> UploadStatementResponse:
    """Persist already-parsed rows from a bulk-paste import.

    Same insertion semantics as ``/uploads/statement`` and ``/uploads/text-import``:
    signed amounts, ``clean_description``, ``status='pending'``, linked to an
    ``UploadedFile`` row for the same content-hash 409 dedupe the other paths
    have. Hash is computed over a canonical sort so re-pastes of the same rows
    in a different order collide. No ``txn_type`` is stored — direction is
    derived downstream by ``classify_txn_type`` exactly as it is for PDF rows.
    """
    canonical = json.dumps(
        sorted(
            [
                {
                    "d": r.txn_date.isoformat(),
                    "x": r.description.strip(),
                    "a": str(r.amount),
                }
                for r in body.rows
            ],
            key=lambda x: (x["d"], x["x"], x["a"]),
        ),
        separators=(",", ":"),
    )
    return _save_rows(
        body.rows,
        user_id,
        db,
        _sha256(canonical.encode()),
        "bulk_paste",
        allowed=frozenset(body.allow_duplicate_indices),
        request_id=body.request_id,
    )


# ── POST /uploads/preview ──────────────────────────────────────────────────────


@router.post("/preview", response_model=PreviewStatementResponse)
async def preview_statement(
    file: UploadFile = File(..., description="Bank statement PDF"),
    password: Optional[str] = Form(
        default=None,
        description="Password for an encrypted PDF. Held in memory only.",
    ),
    user_id: uuid.UUID = Depends(get_current_user),
) -> PreviewStatementResponse:
    """
    Dry-run: parse the PDF and return what *would* be inserted without
    touching the database.
    """
    _require_pdf(file)

    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise HTTPException(status_code=422, detail="Uploaded file is empty.")

    result = _parse_pdf_or_422(pdf_bytes, password)

    return PreviewStatementResponse(
        would_insert=len(result.rows),
        skipped=result.skipped,
        skipped_rows=result.skipped_rows,
        rows=[
            PreviewRow(
                txn_date=r.txn_date,
                description=clean_description(r.description),
                amount=Decimal(str(r.amount)),
            )
            for r in result.rows
        ],
        warnings=result.warnings,
    )


# ── POST /uploads/preview-text ────────────────────────────────────────────────


@router.post("/preview-text", response_model=PreviewStatementResponse)
def preview_text(
    body: ParseTextRequest,
    user_id: uuid.UUID = Depends(get_current_user),
) -> PreviewStatementResponse:
    """
    Dry-run: parse pasted bank statement text and return what *would* be
    inserted without touching the database.
    """
    result = parse_bank_statement_text(body.text)
    return PreviewStatementResponse(
        would_insert=len(result.rows),
        skipped=result.skipped,
        skipped_rows=result.skipped_rows,
        rows=[
            PreviewRow(
                txn_date=r.txn_date,
                description=clean_description(r.description),
                amount=Decimal(str(r.amount)),
            )
            for r in result.rows
        ],
        warnings=result.warnings,
    )


# ── POST /uploads/text-import ─────────────────────────────────────────────────


@router.post("/text-import", response_model=UploadStatementResponse, status_code=201)
def text_import(
    body: ParseTextRequest,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
) -> UploadStatementResponse:
    """
    Parse pasted bank statement text and persist all extracted transactions as
    raw_transactions with status='pending'.
    """
    content_hash = _sha256(body.text.encode())
    result = parse_bank_statement_text(body.text)

    if not result.rows:
        raise HTTPException(
            status_code=422,
            detail=(
                "No transactions could be extracted from the provided text. "
                f"Rows skipped: {result.skipped}. "
                "Ensure it is a supported bank statement format."
            ),
        )

    return _save_rows(
        result.rows,
        user_id,
        db,
        content_hash,
        "text",
        parser_skipped=result.skipped,
        parser_skipped_rows=result.skipped_rows,
        warnings=result.warnings,
    )
