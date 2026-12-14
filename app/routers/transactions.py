"""Raw-transaction review, auto-categorisation, and manual processing.

Raw rows are soft-deletable holding-area entries; processed rows are the
analytics-ready table read by ``dashboard``. Auto-categorise promotes raw rows
to processed when a learned category mapping matches their description at
``RapidFuzz.token_sort_ratio`` ≥ 80.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from rapidfuzz import fuzz
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.services.splits import allocate
from app.services.ledger import (
    existing_mapping,
    get_raw,
    require_category_kind,
    restore_row,
    return_to_statement,
    review_of,
    set_amount_and_shares,
    sign_for,
    stage_review,
)
from app.services.mapping_rules import (
    resolve_tags,
    set_mapping_context,
)
from app.services.normalizer import normalize_description
from app.services.period import (
    PeriodMode,
    period_year_range,
    resolve_period_month,
)

from app.auth import get_current_user
from app.database import get_db
from app.models import (
    Category,
    CategoryMapping,
    ProcessedTransaction,
    RawTransaction,
    Tag,
    TransactionPersonShare,
    transaction_tags,
)
from app.schemas import (
    AutoCategoriseRequest,
    AutoCategoriseResponse,
    BulkTagRequest,
    CreateRawTransactionRequest,
    CreateProcessedTransactionRequest,
    MergeMember,
    MergeTransactionsRequest,
    MergeTransactionsResponse,
    PatchProcessedTransactionRequest,
    PatchShareSettledRequest,
    PersonShareIn,
    ProcessedTransactionOut,
    ProcessTransactionRequest,
    RawTransactionOut,
)

router = APIRouter(prefix="/transactions", tags=["transactions"])

# Soft-deleted raw transactions are permanently purged after this many days.
# Mirrors the trash-retention conventions in Gmail / iCloud — long enough to
# undo accidents, short enough to bound storage.
SOFT_DELETE_RETENTION_DAYS = 30


def _purge_expired_soft_deletes(db: Session, user_id: uuid.UUID) -> int:
    """Hard-delete raw transactions that have been soft-deleted past the
    retention window. Returns the count purged. Caller is responsible for
    committing.

    Safe because ``delete_processed_transaction`` always hard-deletes the
    processed row before soft-deleting its raw, so an expired soft-deleted
    raw has no live processed reference. The defensive subquery filter on
    ``raw_txn_id`` keeps that invariant explicit instead of implicit.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=SOFT_DELETE_RETENTION_DAYS)
    live_raw_ids = select(ProcessedTransaction.raw_txn_id).where(
        ProcessedTransaction.user_id == user_id
    )
    result = db.execute(
        delete(RawTransaction).where(
            RawTransaction.user_id == user_id,
            RawTransaction.status == "deleted",
            RawTransaction.deleted_at.is_not(None),
            RawTransaction.deleted_at < cutoff,
            RawTransaction.id.not_in(live_raw_ids),
        )
    )
    return result.rowcount or 0


_TRANSFER_PATTERNS = (
    "CREDIT CARD PAYMENT",
    "PAYMENT THANK",
    "NEFT",
    "IMPS TFR",
    "RTGS",
)


def classify_txn_type(description: str, amount: Decimal) -> str:
    """Classify into expense/income/refund/transfer from amount and description."""
    if amount > 0:
        return "expense"
    desc_upper = description.upper()
    if any(p in desc_upper for p in _TRANSFER_PATTERNS):
        return "transfer"
    return "refund"


def _upsert_category_mapping(
    db: Session,
    user_id: uuid.UUID,
    pattern: str,
    category_id: uuid.UUID,
    tag_ids: Optional[List[uuid.UUID]] = None,
    shares: Optional[List[PersonShareIn]] = None,
    txn_type: Optional[str] = None,
) -> uuid.UUID:
    """Point ``pattern`` at ``category_id``, creating the rule if needed.

    Read-then-insert is not enough here. Categorising a multi-row selection
    fires one /process per row in parallel, and rows that share a description
    (two "Urbanclap Technologi" lines, say) then race: both see no mapping,
    both insert, and the loser hits uq_category_mappings_user_pattern — the
    user saw one row categorised and the other fail with a 500. The savepoint
    turns that loss into a re-read of the row the winner just wrote.
    """
    existing = db.execute(
        select(CategoryMapping).where(
            CategoryMapping.description_pattern == pattern,
            CategoryMapping.user_id == user_id,
        )
    ).scalar_one_or_none()
    if existing is None:
        new_mapping = CategoryMapping(
            user_id=user_id,
            description_pattern=pattern,
            txn_type=txn_type,
            category_id=category_id,
            match_count=0,
            last_used=datetime.now(timezone.utc),
        )
        try:
            with db.begin_nested():
                db.add(new_mapping)
                db.flush()
                set_mapping_context(
                    db, new_mapping, user_id, tag_ids=tag_ids, shares=shares
                )
                db.flush()
            return new_mapping.id
        except IntegrityError:
            existing = db.execute(
                select(CategoryMapping).where(
                    CategoryMapping.description_pattern == pattern,
                    CategoryMapping.user_id == user_id,
                )
            ).scalar_one_or_none()
            if existing is None:
                raise

    existing.category_id = category_id
    existing.txn_type = txn_type
    existing.last_used = datetime.now(timezone.utc)
    set_mapping_context(db, existing, user_id, tag_ids=tag_ids, shares=shares)
    return existing.id


def _save_rule(db, txn):
    txn.mapping_id = _upsert_category_mapping(
        db,
        txn.user_id,
        txn.description.strip(),
        txn.category_id,
        tag_ids=[t.id for t in txn.tags],
        shares=[
            PersonShareIn(
                person_id=s.person_id,
                share_type=s.share_type,
                share_value=s.share_value,
            )
            for s in txn.shares
        ],
        txn_type=txn.txn_type,
    )


def _resolve_tags(
    tag_ids: List[uuid.UUID], user_id: uuid.UUID, db: Session
) -> List[Tag]:
    return resolve_tags(tag_ids, user_id, db)


# ─── Raw transactions ─────────────────────────────────────────────────────────────────


@router.get("/processed", response_model=List[ProcessedTransactionOut])
def get_processed_transactions(
    year: Optional[int] = None,
    month: Optional[int] = None,
    category_id: Optional[uuid.UUID] = None,
    tag_id: Optional[uuid.UUID] = None,
    period_mode: PeriodMode = Query("calendar"),
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    query = (
        select(ProcessedTransaction)
        .where(ProcessedTransaction.user_id == user_id)
        .options(
            selectinload(ProcessedTransaction.category),
            selectinload(ProcessedTransaction.tags),
            selectinload(ProcessedTransaction.shares).selectinload(
                TransactionPersonShare.person
            ),
        )
    )

    if year is not None and month is not None:
        cal_year, cal_month = resolve_period_month(year, month, period_mode)
        query = query.where(
            ProcessedTransaction.year == cal_year,
            ProcessedTransaction.month == cal_month,
        )
    elif year is not None:
        start, end = period_year_range(year, period_mode)
        query = query.where(
            ProcessedTransaction.txn_date >= start,
            ProcessedTransaction.txn_date <= end,
        )
    elif month is not None:
        # Month without year is ambiguous in fy mode; treat as calendar month.
        query = query.where(ProcessedTransaction.month == month)

    if category_id is not None:
        query = query.where(ProcessedTransaction.category_id == category_id)
    if tag_id is not None:
        query = query.where(
            ProcessedTransaction.id.in_(
                select(transaction_tags.c.processed_txn_id).where(
                    transaction_tags.c.tag_id == tag_id
                )
            )
        )
    query = query.order_by(ProcessedTransaction.txn_date, ProcessedTransaction.id)
    txns = db.execute(query).scalars().all()
    return [ProcessedTransactionOut.from_orm(t) for t in txns]


@router.get("/raw", response_model=List[RawTransactionOut])
def get_raw_transactions(
    month: Optional[int] = None,
    year: Optional[int] = None,
    period_mode: PeriodMode = Query("calendar"),
    include_deleted: bool = Query(False),
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    import calendar

    if include_deleted:
        query = select(RawTransaction).where(
            RawTransaction.user_id == user_id,
            RawTransaction.status.in_(["pending", "deleted"]),
        )
    else:
        query = select(RawTransaction).where(
            RawTransaction.status == "pending",
            RawTransaction.user_id == user_id,
        )
    if year is not None and month is not None:
        cal_year, cal_month = resolve_period_month(year, month, period_mode)
        last_day = calendar.monthrange(cal_year, cal_month)[1]
        query = query.where(
            RawTransaction.txn_date.between(
                f"{cal_year}-{cal_month:02d}-01",
                f"{cal_year}-{cal_month:02d}-{last_day} 23:59:59",
            )
        )
    elif year is not None:
        start, end = period_year_range(year, period_mode)
        query = query.where(
            RawTransaction.txn_date.between(
                f"{start.isoformat()} 00:00:00",
                f"{end.isoformat()} 23:59:59",
            )
        )
    rows = db.execute(query).scalars().all()
    return rows


@router.post("/raw", response_model=RawTransactionOut, status_code=201)
def create_raw_transaction(
    body: CreateRawTransactionRequest,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
) -> RawTransactionOut:
    txn = RawTransaction(
        user_id=user_id,
        txn_date=body.txn_date,
        description=body.description,
        amount=body.amount,
        status="pending",
        txn_type=body.txn_type,
    )
    db.add(txn)
    db.commit()
    db.refresh(txn)
    return RawTransactionOut.model_validate(txn)


@router.delete("/raw/{id}", status_code=204)
def delete_raw_transaction(
    id: uuid.UUID,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    txn = get_raw(db, user_id, id)
    if txn.status != "pending":
        raise HTTPException(409, "Only pending transactions can be deleted here")
    txn.status = "deleted"
    txn.deleted_at = datetime.now(timezone.utc)
    _purge_expired_soft_deletes(db, user_id)
    db.commit()


@router.post("/raw/purge-expired", status_code=200)
def purge_expired_raw_transactions(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
) -> dict:
    """Manually trigger the retention purge for the current user. Returns the
    count of rows hard-deleted. Useful for ad-hoc cleanup; the routine purge
    runs automatically on every soft-delete."""
    count = _purge_expired_soft_deletes(db, user_id)
    db.commit()
    return {"purged": count, "retention_days": SOFT_DELETE_RETENTION_DAYS}


@router.patch("/raw/{id}/restore", response_model=RawTransactionOut)
def restore_raw_transaction(
    id: uuid.UUID,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    txn = get_raw(db, user_id, id)
    state = txn.recovery_state or {}
    if state.get("is_orphan_merge"):
        raise HTTPException(
            409, "The merged transaction is missing. Cannot undo this merge."
        )
    if state.get("merge"):
        _undo_merge(db, user_id, txn, state["merge"])
    else:
        restore_row(db, txn)
    db.commit()
    db.refresh(txn)
    return txn


# ─── Auto-categorise ─────────────────────────────────────────────────────────────────


@router.post("/auto-categorise", response_model=AutoCategoriseResponse)
def auto_categorise(
    body: Optional[AutoCategoriseRequest] = None,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    # Selective auto-categorise: if the caller passed a list of raw_txn_ids,
    # only those IDs are considered. The user-scope filter still applies, so a
    # caller can't process another user's rows by guessing an id. An empty list
    # is treated as "process nothing" rather than "process everything" so an
    # accidental empty selection in the UI does not run a full sweep.
    pending_q = select(RawTransaction).where(
        RawTransaction.status == "pending",
        RawTransaction.user_id == user_id,
    )
    if body is not None and body.raw_txn_ids is not None:
        if not body.raw_txn_ids:
            return AutoCategoriseResponse(auto_categorised=0, pending_manual=0)
        pending_q = pending_q.where(RawTransaction.id.in_(body.raw_txn_ids))
    pending = db.execute(pending_q.with_for_update()).scalars().all()

    mappings = (
        db.execute(
            select(CategoryMapping)
            .where(CategoryMapping.user_id == user_id)
            .options(
                selectinload(CategoryMapping.category),
                selectinload(CategoryMapping.shares),
                selectinload(CategoryMapping.tags),
            )
        )
        .scalars()
        .all()
    )
    auto_categorised = 0

    # Normalise each pattern once, not once per pending row: this loop is
    # O(pending x mappings) and a full statement import hits both counts hard.
    normalised_patterns = [
        (m, normalize_description(m.description_pattern)) for m in mappings
    ]

    for txn in pending:
        if not mappings:
            break

        normalised_desc = normalize_description(txn.description)
        best_score = 0
        best_mapping = None
        ambiguous = False
        for mapping, normalised_pattern in normalised_patterns:
            score = fuzz.token_sort_ratio(normalised_desc, normalised_pattern)
            if score > best_score:
                best_score = score
                best_mapping = mapping
                ambiguous = False
            elif score == best_score:
                ambiguous = True

        if best_score >= 80 and best_mapping is not None and not ambiguous:
            # A deliberate return to review must survive automatic sweeps.
            if review_of(txn):
                continue
            rule_type = best_mapping.txn_type
            if txn.txn_type and rule_type and txn.txn_type != rule_type:
                continue
            if not txn.txn_type:
                # A bare credit might be income, a refund or a transfer.
                # Only a typed rule with matching direction can resolve it.
                if txn.amount < 0 and not rule_type:
                    continue
                if rule_type and (txn.amount < 0) != (sign_for(rule_type) < 0):
                    continue
            txn_type = txn.txn_type or rule_type or "expense"
            if best_mapping.category.is_income != (txn_type == "income"):
                continue
            txn_date = (
                txn.txn_date.date()
                if isinstance(txn.txn_date, datetime)
                else txn.txn_date
            )
            processed = ProcessedTransaction(
                user_id=user_id,
                raw_txn_id=txn.id,
                mapping_id=best_mapping.id,
                category_id=best_mapping.category_id,
                txn_date=txn_date,
                description=txn.description,
                month=txn_date.month,
                year=txn_date.year,
                txn_type=txn_type,
            )
            try:
                set_amount_and_shares(db, processed, txn.amount, best_mapping.shares)
            except HTTPException as exc:
                if exc.status_code != 422:
                    raise
                # A fixed rule may fit some purchases but exceed this one.
                continue
            processed.tags = list(best_mapping.tags)
            db.add(processed)
            txn.status = "processed"
            best_mapping.match_count += 1
            best_mapping.last_used = datetime.now(timezone.utc)
            auto_categorised += 1

    db.commit()

    pending_manual = db.scalar(
        select(func.count())
        .select_from(RawTransaction)
        .where(
            RawTransaction.status == "pending",
            RawTransaction.user_id == user_id,
        )
    )

    return AutoCategoriseResponse(
        auto_categorised=auto_categorised,
        pending_manual=pending_manual,
    )


# ─── Manual processing ───────────────────────────────────────────────────────


@router.get("/pending-manual", response_model=List[RawTransactionOut])
def get_pending_manual(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    rows = (
        db.execute(
            select(RawTransaction).where(
                RawTransaction.status == "pending",
                RawTransaction.user_id == user_id,
            )
        )
        .scalars()
        .all()
    )
    return rows


@router.post("/process", response_model=ProcessedTransactionOut)
def process_transaction(
    body: ProcessTransactionRequest,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    raw = get_raw(db, user_id, body.raw_txn_id)
    if raw.status != "pending":
        raise HTTPException(409, "Only pending transactions can be processed")
    return _process(db, raw, body)


@router.post(
    "/create-processed", response_model=ProcessedTransactionOut, status_code=201
)
def create_processed_transaction(
    body: CreateProcessedTransactionRequest,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    """Create and categorise the row in one commit, including any rule."""
    raw = RawTransaction(
        id=uuid.uuid4(),
        user_id=user_id,
        txn_date=datetime.combine(body.txn_date, datetime.min.time()),
        description=body.description,
        amount=body.amount,
        txn_type=body.txn_type,
    )
    return _process(db, raw, body)


def _process(db, raw, body):
    user_id = raw.user_id
    cat = db.get(Category, body.category_id)
    if not cat or cat.user_id != user_id:
        raise HTTPException(404, "Category not found")
    previous = review_of(raw)
    date = body.txn_date or raw.txn_date.date()
    description = body.description or raw.description
    if raw.amount < 0 and not (raw.txn_type or body.txn_type):
        raise HTTPException(
            422, "Choose income, refund or transfer before filing this credit"
        )
    txn_type = body.txn_type or raw.txn_type or "expense"
    require_category_kind(cat, txn_type)
    shares, tag_ids, notes = body.shares, body.tag_ids, body.notes
    if previous:
        if previous.raw_txn_id != raw.id or db.get(ProcessedTransaction, previous.id):
            raise HTTPException(409, "This review is no longer available")
        if "shares" not in body.model_fields_set:
            shares = previous.shares
        if "tag_ids" not in body.model_fields_set:
            tag_ids = [tag.id for tag in previous.tags]
        if "notes" not in body.model_fields_set:
            notes = previous.notes
    processed = ProcessedTransaction(
        id=previous.id if previous else uuid.uuid4(),
        user_id=user_id,
        raw_txn_id=raw.id,
        mapping_id=existing_mapping(db, user_id, previous),
        category_id=cat.id,
        txn_date=date,
        description=description,
        month=date.month,
        year=date.year,
        txn_type=txn_type,
        notes=notes,
    )
    set_amount_and_shares(
        db,
        processed,
        body.amount or raw.amount,
        shares,
        previous=previous,
        reopen_settled=body.reopen_settled,
    )
    processed.tags = _resolve_tags(tag_ids, user_id, db)
    return_to_statement(raw)
    raw.status = "processed"
    db.add_all([raw, processed])
    if body.save_mapping:
        _save_rule(db, processed)
    db.commit()
    db.refresh(processed)
    return ProcessedTransactionOut.from_orm(processed)


@router.patch(
    "/processed/{id}/shares/{person_id}", response_model=ProcessedTransactionOut
)
def patch_share_settled(
    id: uuid.UUID,
    person_id: uuid.UUID,
    body: PatchShareSettledRequest,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    # Verify the processed transaction belongs to this user
    processed = db.execute(
        select(ProcessedTransaction)
        .where(
            ProcessedTransaction.id == id,
            ProcessedTransaction.user_id == user_id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if processed is None:
        raise HTTPException(status_code=404, detail="Transaction not found")

    share = db.get(TransactionPersonShare, (id, person_id))
    if share is None:
        raise HTTPException(status_code=404, detail="Share not found")
    share.settled = body.settled
    db.commit()
    db.refresh(processed)
    return ProcessedTransactionOut.from_orm(processed)


@router.delete("/processed/{id}", status_code=204)
def delete_processed_transaction(
    id: uuid.UUID,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    processed = db.execute(
        select(ProcessedTransaction)
        .where(
            ProcessedTransaction.id == id,
            ProcessedTransaction.user_id == user_id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if processed is None:
        raise HTTPException(status_code=404, detail="Processed transaction not found")
    stage_review(db, processed, deleted=True)
    db.flush()
    _purge_expired_soft_deletes(db, user_id)
    db.commit()


@router.post("/processed/{id}/unprocess", response_model=RawTransactionOut)
def unprocess_transaction(
    id: uuid.UUID,
    revert_to_statement: bool = False,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    """Keep corrections for review unless the user explicitly discards them."""
    processed = db.execute(
        select(ProcessedTransaction)
        .where(
            ProcessedTransaction.id == id,
            ProcessedTransaction.user_id == user_id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if processed is None:
        raise HTTPException(status_code=404, detail="Processed transaction not found")

    if revert_to_statement:
        snapshots = db.scalars(
            select(RawTransaction.recovery_state).where(
                RawTransaction.user_id == user_id,
                RawTransaction.status == "deleted",
                RawTransaction.recovery_state.is_not(None),
            )
        )
        if any(
            ((snapshot or {}).get("merge") or {}).get("base_raw_id")
            == str(processed.raw_txn_id)
            for snapshot in snapshots
        ):
            raise HTTPException(409, "Undo the merge before reverting to the statement")
    raw = stage_review(db, processed)
    if revert_to_statement:
        return_to_statement(raw)
    db.commit()
    db.refresh(raw)
    return RawTransactionOut.model_validate(raw)


def _merge_amount(kind: str, row) -> Decimal:
    """Magnitude of a row's amount, sign stripped.

    Raw rows carry the parser's sign (positive = debit) and processed rows
    carry the storage convention (expense > 0, income < 0), so the two cannot
    be added directly. Merge sums magnitudes and re-applies the base row's
    sign at the end.
    """
    return abs(Decimal(str(row.amount)))


def _merge_direction(kind: str, row) -> str:
    """ "debit" or "credit" — money out or money in.

    Merging across the two would silently cancel amounts out, so it is
    rejected instead.
    """
    if kind == "processed":
        return "credit" if sign_for(row.txn_type) < 0 else "debit"
    if row.txn_type is not None:
        return "credit" if sign_for(row.txn_type) < 0 else "debit"
    return "credit" if Decimal(str(row.amount)) < 0 else "debit"


def _resolve_merge_member(
    member: MergeMember, db: Session, user_id: uuid.UUID
) -> object:
    if member.kind == "pending":
        raw = db.execute(
            select(RawTransaction)
            .where(
                RawTransaction.id == member.id,
                RawTransaction.user_id == user_id,
            )
            .with_for_update()
        ).scalar_one_or_none()
        if raw is None:
            raise HTTPException(
                status_code=404, detail=f"Transaction {member.id} not found"
            )
        if raw.status != "pending":
            raise HTTPException(
                status_code=409,
                detail=f"Transaction {member.id} is {raw.status}, not pending",
            )
        return raw

    processed = db.execute(
        select(ProcessedTransaction)
        .where(
            ProcessedTransaction.id == member.id,
            ProcessedTransaction.user_id == user_id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if processed is None:
        raise HTTPException(
            status_code=404, detail=f"Transaction {member.id} not found"
        )
    return processed


@router.post("/merge", response_model=MergeTransactionsResponse)
def merge_transactions(
    body: MergeTransactionsRequest,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    """Club several rows for one real-world payment into a single row.

    The base row keeps its date and description; the sources hand over their
    amounts and are soft-deleted, so the merge can be undone from the deleted
    bucket. A processed base keeps its category, tags, notes and splits, with
    percentage splits recomputed against the new total.
    """
    members = [body.base, *body.sources]
    seen: set[tuple[str, uuid.UUID]] = set()
    for member in members:
        key = (member.kind, member.id)
        if key in seen:
            raise HTTPException(
                status_code=400, detail="A transaction cannot be merged into itself"
            )
        seen.add(key)

    base_row = _resolve_merge_member(body.base, db, user_id)
    source_rows = [_resolve_merge_member(m, db, user_id) for m in body.sources]

    directions = {_merge_direction(body.base.kind, base_row)} | {
        _merge_direction(m.kind, row) for m, row in zip(body.sources, source_rows)
    }
    if len(directions) > 1:
        raise HTTPException(
            status_code=400,
            detail="Cannot merge money-in and money-out transactions together",
        )

    total = _merge_amount(body.base.kind, base_row) + sum(
        (_merge_amount(m.kind, row) for m, row in zip(body.sources, source_rows)),
        Decimal("0"),
    )

    if body.base.kind == "pending" and review_of(base_row):
        raise HTTPException(409, "Finish reviewing the base transaction before merging")
    base_raw_id = base_row.id if body.base.kind == "pending" else base_row.raw_txn_id
    before = Decimal(str(base_row.amount))
    if body.base.kind == "pending":
        allocate(total, [])
        base_row.amount = -total if before < 0 else total
    else:
        set_amount_and_shares(db, base_row, total, base_row.shares)

    merge = {
        "base_raw_id": str(base_raw_id),
        "base_was_pending": body.base.kind == "pending",
        "source_ids": [
            str(row.id if member.kind == "pending" else row.raw_txn_id)
            for member, row in zip(body.sources, source_rows)
        ],
        "before": str(before),
        "after": str(base_row.amount),
    }
    deleted_at = datetime.now(timezone.utc)
    for member, row in zip(body.sources, source_rows):
        raw = stage_review(db, row, deleted=True) if member.kind == "processed" else row
        raw.status = "deleted"
        raw.deleted_at = deleted_at
        raw.recovery_state = {**(raw.recovery_state or {}), "merge": merge}
    db.commit()
    return MergeTransactionsResponse(
        kind=body.base.kind,
        raw_txn_id=base_raw_id,
        processed_id=base_row.id if body.base.kind == "processed" else None,
        amount=Decimal(str(base_row.amount)),
        merged_count=len(members),
    )


def _undo_merge(db, user_id, requested, merge):
    """Restore the whole group together, without overwriting subsequent changes."""
    base = get_raw(db, user_id, uuid.UUID(merge["base_raw_id"]))
    ids = {uuid.UUID(value) for value in merge["source_ids"]}
    sources = db.scalars(
        select(RawTransaction)
        .where(
            RawTransaction.user_id == user_id,
            RawTransaction.id.in_(ids),
        )
        .with_for_update()
    ).all()
    if (
        requested.id not in ids
        or len(sources) != len(ids)
        or any(
            row.status != "deleted" or (row.recovery_state or {}).get("merge") != merge
            for row in sources
        )
    ):
        raise HTTPException(409, "The merge group is incomplete and cannot be restored")
    before = Decimal(merge["before"])
    after = Decimal(merge["after"])
    allocate(before, [])
    if abs(before) + sum(abs(Decimal(str(r.amount))) for r in sources) != abs(after):
        raise HTTPException(409, "The original amounts no longer reconcile")
    if base.status == "processed":
        survivor = db.scalar(
            select(ProcessedTransaction)
            .where(
                ProcessedTransaction.user_id == user_id,
                ProcessedTransaction.raw_txn_id == base.id,
            )
            .with_for_update()
        )
    elif base.status == "pending" and not review_of(base):
        survivor = base
    else:
        survivor = None
    if survivor is None or abs(Decimal(str(survivor.amount))) != abs(after):
        raise HTTPException(
            409,
            "The merged transaction changed. Restore its merged amount and status first.",
        )
    if base.status == "processed":
        set_amount_and_shares(db, survivor, before, survivor.shares)
        # Processing a pending merge retained its combined raw amount. Undo
        # that change too, or Revert to statement could re-add the sources.
        if merge.get("base_was_pending"):
            base.amount = before
    else:
        base.amount = before
    for source in sources:
        restore_row(db, source)


@router.patch("/processed/{id}", response_model=ProcessedTransactionOut)
def patch_processed_transaction(
    id: uuid.UUID,
    body: PatchProcessedTransactionRequest,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    processed = db.execute(
        select(ProcessedTransaction)
        .where(
            ProcessedTransaction.id == id,
            ProcessedTransaction.user_id == user_id,
        )
        .with_for_update()
    ).scalar_one_or_none()
    if processed is None:
        raise HTTPException(status_code=404, detail="Processed transaction not found")

    category = db.get(Category, body.category_id or processed.category_id)
    if not category or category.user_id != user_id:
        raise HTTPException(404, "Category not found")
    txn_type = body.txn_type or processed.txn_type
    if body.category_id is not None or body.txn_type is not None or body.save_mapping:
        require_category_kind(category, txn_type)
    if (
        body.shares is not None
        or body.amount is not None
        or txn_type != processed.txn_type
    ):
        processed.txn_type = txn_type
        set_amount_and_shares(
            db,
            processed,
            body.amount if body.amount is not None else processed.amount,
            processed.shares if body.shares is None else body.shares,
            reopen_settled=body.reopen_settled,
        )
    processed.category_id = category.id
    if body.description is not None:
        processed.description = body.description
    if "notes" in body.model_fields_set:
        processed.notes = body.notes
    if body.txn_date is not None:
        processed.txn_date = body.txn_date
        processed.month = body.txn_date.month
        processed.year = body.txn_date.year
    if body.tag_ids is not None:
        processed.tags = _resolve_tags(body.tag_ids, user_id, db)
    if body.save_mapping:
        _save_rule(db, processed)

    db.commit()
    db.refresh(processed)
    return ProcessedTransactionOut.from_orm(processed)


@router.post("/processed/bulk-tag", status_code=204)
def bulk_tag_transactions(
    body: BulkTagRequest,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    """Add tags to multiple processed transactions at once.

    Tags are *added* (not replaced) — existing tags on each transaction are preserved.
    Transactions or tags not belonging to this user are silently skipped.
    """
    tags = _resolve_tags(body.tag_ids, user_id, db)

    for txn_id in body.transaction_ids:
        processed = db.execute(
            select(ProcessedTransaction).where(
                ProcessedTransaction.id == txn_id,
                ProcessedTransaction.user_id == user_id,
            )
        ).scalar_one_or_none()
        if processed is None:
            continue
        existing_ids = {t.id for t in processed.tags}
        for tag in tags:
            if tag.id not in existing_ids:
                processed.tags.append(tag)

    db.commit()
