"""Account-scoped previews and destructive resets."""

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.models import (
    BudgetPlan,
    Category,
    CategoryMapping,
    InsightsRun,
    Person,
    ProcessedTransaction,
    RawTransaction,
    Tag,
    UploadedFile,
    User,
)

router = APIRouter(prefix="/admin", tags=["admin"])


def _pending(user_id):
    return (
        RawTransaction.user_id == user_id,
        RawTransaction.status == "pending",
        ~RawTransaction.processed.has(),
    )


def _guard_merged_rows(db, user_id, status):
    """Never leave a recoverable merge group without its surviving row."""
    states = db.scalars(
        select(RawTransaction.recovery_state).where(
            RawTransaction.user_id == user_id,
            RawTransaction.status == "deleted",
            RawTransaction.recovery_state.is_not(None),
        )
    )
    bases = {
        uuid.UUID(state["merge"]["base_raw_id"])
        for state in states
        if state and state.get("merge")
    }
    if not bases:
        return
    count = db.scalar(
        select(func.count())
        .select_from(RawTransaction)
        .where(
            RawTransaction.user_id == user_id,
            RawTransaction.id.in_(bases),
            RawTransaction.status == status,
        )
    )
    if count:
        raise HTTPException(
            409,
            f"{count} merged transactions still have sources in Recently deleted. Undo those merges before resetting. Nothing was removed.",
        )


def _linked_people(db, user_id):
    # Include splits in recoverable reviews as well as live bills and rules.
    reviews = db.scalars(
        select(RawTransaction.recovery_state).where(
            RawTransaction.user_id == user_id,
            RawTransaction.recovery_state.is_not(None),
        )
    )
    linked = {
        uuid.UUID(share["person_id"])
        for state in reviews
        for share in ((state or {}).get("review") or {}).get("shares", [])
    }
    return db.scalar(
        select(func.count())
        .select_from(Person)
        .where(
            Person.user_id == user_id,
            Person.shares.any() | Person.mapping_shares.any() | Person.id.in_(linked),
        )
    )


@router.get("/preview")
def preview_resets(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    def count(model, *filters):
        return db.scalar(
            select(func.count())
            .select_from(model)
            .where(model.user_id == user_id, *filters)
        )

    return {
        "pending": count(RawTransaction, *_pending(user_id)),
        "processed": count(ProcessedTransaction),
        "deleted": count(RawTransaction, RawTransaction.status == "deleted"),
        "persons": count(Person),
        "linked_persons": _linked_people(db, user_id),
        "mappings": count(CategoryMapping),
        "budget_plans": count(BudgetPlan),
        "uploads": count(UploadedFile),
        "insights": count(InsightsRun),
    }


@router.delete("/transactions/raw", status_code=204)
def delete_all_raw_transactions(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    _guard_merged_rows(db, user_id, "pending")
    db.execute(delete(RawTransaction).where(*_pending(user_id)))
    db.commit()


@router.delete("/transactions/processed", status_code=204)
def delete_all_processed_transactions(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    _guard_merged_rows(db, user_id, "processed")
    # Shares and tag links cascade. Only remove the originals of deleted bills.
    raw_ids = db.scalars(
        delete(ProcessedTransaction)
        .where(ProcessedTransaction.user_id == user_id)
        .returning(ProcessedTransaction.raw_txn_id)
    ).all()
    if raw_ids:
        db.execute(
            delete(RawTransaction).where(
                RawTransaction.user_id == user_id,
                RawTransaction.id.in_(raw_ids),
                RawTransaction.status == "processed",
                ~RawTransaction.processed.has(),
            )
        )
    db.commit()


@router.delete("/categories", status_code=204)
def delete_all_category_mappings(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    db.execute(
        update(ProcessedTransaction)
        .where(
            ProcessedTransaction.user_id == user_id,
            ProcessedTransaction.mapping_id.is_not(None),
        )
        .values(mapping_id=None)
    )
    # A saved review can still point to the now-deleted rule.
    for raw in db.scalars(
        select(RawTransaction)
        .where(
            RawTransaction.user_id == user_id,
            RawTransaction.recovery_state.is_not(None),
        )
        .with_for_update()
    ):
        review = (raw.recovery_state or {}).get("review")
        if review and review.get("mapping_id"):
            raw.recovery_state = {
                **raw.recovery_state,
                "review": {**review, "mapping_id": None},
            }
    db.execute(delete(CategoryMapping).where(CategoryMapping.user_id == user_id))
    db.commit()


@router.delete("/budget", status_code=204)
def delete_all_budget_plans(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    db.execute(delete(BudgetPlan).where(BudgetPlan.user_id == user_id))
    db.commit()


@router.delete("/persons", status_code=204)
def delete_all_persons(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    # Lock before checking so a concurrent split cannot race the cascade.
    ids = db.scalars(
        select(Person.id).where(Person.user_id == user_id).with_for_update()
    ).all()
    linked = _linked_people(db, user_id)
    if linked:
        raise HTTPException(
            409,
            f"{linked} linked people have splits on bills, saved reviews or rules. No people were removed.",
        )
    db.execute(delete(Person).where(Person.user_id == user_id, Person.id.in_(ids)))
    db.commit()


def _delete_all_user_data(db: Session, user_id: uuid.UUID) -> None:
    """Delete the workspace in FK order. Account credentials are separate."""
    for model in (
        ProcessedTransaction,
        RawTransaction,
        UploadedFile,
        InsightsRun,
        CategoryMapping,
        BudgetPlan,
        Person,
        Tag,
        Category,
    ):
        db.execute(delete(model).where(model.user_id == user_id))
    db.execute(update(User).where(User.id == user_id).values(period_mode=None))


@router.delete("/all", status_code=204)
def delete_everything(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    _delete_all_user_data(db, user_id)
    db.commit()


@router.delete("/account", status_code=204)
def delete_account(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
):
    _delete_all_user_data(db, user_id)
    db.execute(delete(User).where(User.id == user_id))
    db.commit()
