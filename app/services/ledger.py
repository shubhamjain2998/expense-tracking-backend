"""Ledger invariants shared by processing, editing and recovery."""

from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select

from app.models import (
    Category,
    CategoryMapping,
    Person,
    ProcessedTransaction,
    RawTransaction,
    TransactionPersonShare,
)
from app.schemas import ProcessedTransactionOut, TransactionReview
from app.services.mapping_rules import resolve_tags
from app.services.splits import allocate


def require_category_kind(category, txn_type):
    if txn_type is not None and category.is_income != (txn_type == "income"):
        kind = "an income" if txn_type == "income" else "a spending"
        raise HTTPException(422, f"Choose {kind} category for this transaction")


def sign_for(txn_type):
    return -1 if txn_type in ("income", "refund", "transfer") else 1


def set_amount_and_shares(
    db, txn, amount, shares, *, reopen_settled=False, previous=None
):
    """Validate the complete edit before changing any existing allocations."""
    gross = abs(Decimal(str(amount)))
    sign = sign_for(txn.txn_type)
    amounts = allocate(gross, shares)
    signed = {s.person_id: sign * a for s, a in zip(shares, amounts)}
    old = {s.person_id: s for s in txn.shares}
    paid = {
        s.person_id: Decimal(str(s.share_amount))
        for s in (previous.shares if previous else txn.shares)
        if s.settled
    }
    if not reopen_settled and any(signed.get(k) != v for k, v in paid.items()):
        raise HTTPException(
            409,
            "A settled share changed. Confirm reopening or removing it before saving.",
        )
    if signed:
        owned = set(
            db.scalars(
                select(Person.id).where(
                    Person.user_id == txn.user_id, Person.id.in_(signed.keys())
                )
            )
        )
        if set(signed) != owned:
            raise HTTPException(404, "A person in this split no longer exists")
    updated = []
    for share in shares:
        key = share.person_id
        record = old.get(key) or TransactionPersonShare(person_id=key)
        record.share_type = share.share_type
        record.share_value = share.share_value
        record.share_amount = signed[key]
        record.settled = paid.get(key) == signed[key]
        updated.append(record)
    txn.shares = updated
    txn.amount = sign * gross
    txn.effective_amount = sign * (gross - sum(amounts))


def get_raw(db, user_id, raw_id):
    row = db.scalar(
        select(RawTransaction)
        .where(RawTransaction.user_id == user_id, RawTransaction.id == raw_id)
        .with_for_update()
    )
    if row is None:
        raise HTTPException(404, "Raw transaction not found")
    return row


def review_of(raw):
    review = (raw.recovery_state or {}).get("review")
    return TransactionReview.model_validate(review) if review else None


def protect_review_references(db, user_id, entity, entity_id):
    """JSON snapshots cannot enforce foreign keys, so protect referenced rows here."""
    snapshots = db.scalars(
        select(RawTransaction.recovery_state).where(
            RawTransaction.user_id == user_id,
            RawTransaction.status.in_(["pending", "deleted"]),
            RawTransaction.recovery_state.is_not(None),
        )
    )
    for state in snapshots:
        review = (state or {}).get("review")
        if not review:
            continue
        key = str(entity_id)
        if entity == "category":
            linked = review.get("category_id") == key
        elif entity == "person":
            linked = any(row["person_id"] == key for row in review.get("shares", []))
        elif entity == "tag":
            linked = any(row["id"] == key for row in review.get("tags", []))
        else:
            raise ValueError("Unsupported review reference")
        if linked:
            raise HTTPException(
                409,
                f"This {entity} is used by a pending or deleted transaction. Review or restore that transaction first.",
            )


def detach_review_rules(db, user_id, mapping_ids):
    """Snapshots retain the category but no link to a deleted rule."""
    ids = {str(key) for key in mapping_ids}
    for raw in db.scalars(
        select(RawTransaction)
        .where(
            RawTransaction.user_id == user_id,
            RawTransaction.recovery_state.is_not(None),
        )
        .with_for_update()
    ):
        review = (raw.recovery_state or {}).get("review")
        if review and review.get("mapping_id") in ids:
            raw.recovery_state = {
                **raw.recovery_state,
                "review": {**review, "mapping_id": None},
            }


def stage_review(db, txn, *, deleted=False, remove_category=False, raw=None):
    """Make edits visible in the correct month while retaining the bank line."""
    if raw is None:
        raw = get_raw(db, txn.user_id, txn.raw_txn_id)
    review = ProcessedTransactionOut.from_orm(txn).model_dump(mode="json")
    if remove_category:
        review.update(category_id=None, category="", mapping_id=None)
    raw.recovery_state = {
        "statement": {
            "txn_date": raw.txn_date.isoformat(),
            "amount": str(raw.amount),
            "description": raw.description,
            "txn_type": raw.txn_type,
        },
        "review": review,
        "restore_processed": deleted,
    }
    raw.txn_date = datetime.combine(txn.txn_date, datetime.min.time())
    raw.amount = txn.amount
    raw.description = txn.description
    raw.txn_type = txn.txn_type
    raw.status = "deleted" if deleted else "pending"
    raw.deleted_at = datetime.now(timezone.utc) if deleted else None
    db.delete(txn)
    return raw


def return_to_statement(raw):
    original = (raw.recovery_state or {}).get("statement")
    if original:
        raw.txn_date = datetime.fromisoformat(original["txn_date"])
        raw.description = original["description"]
        raw.amount = Decimal(original["amount"])
        raw.txn_type = original.get("txn_type")
    raw.recovery_state = None


def existing_mapping(db, user_id, review):
    if review and review.mapping_id:
        return db.scalar(
            select(CategoryMapping.id).where(
                CategoryMapping.id == review.mapping_id,
                CategoryMapping.user_id == user_id,
            )
        )
    return None


def restore_row(db, raw):
    """Restore deleted pending rows or reconstitute an exact reviewed entry."""
    state = raw.recovery_state or {}
    if raw.status == "deleted" and not state.get("restore_processed"):
        raw.status = "pending"
        raw.deleted_at = None
        raw.recovery_state = {k: v for k, v in state.items() if k != "merge"} or None
        return
    review = review_of(raw)
    if not review or review.raw_txn_id != raw.id or raw.status == "processed":
        raise HTTPException(409, "This transaction is no longer available to restore")
    if db.get(ProcessedTransaction, review.id) is not None:
        raise HTTPException(409, "This transaction has already been restored")
    category = db.get(Category, review.category_id) if review.category_id else None
    if not category or category.user_id != raw.user_id:
        raise HTTPException(409, "The original category is no longer available")
    txn = ProcessedTransaction(
        id=review.id,
        user_id=raw.user_id,
        raw_txn_id=raw.id,
        mapping_id=existing_mapping(db, raw.user_id, review),
        category_id=review.category_id,
        txn_date=review.txn_date,
        year=review.txn_date.year,
        month=review.txn_date.month,
        description=review.description,
        notes=review.notes,
        txn_type=review.txn_type,
        tags=resolve_tags([t.id for t in review.tags], raw.user_id, db),
    )
    set_amount_and_shares(db, txn, review.amount, review.shares, previous=review)
    db.add(txn)
    raw.status = "processed"
    raw.deleted_at = None
    return_to_statement(raw)
