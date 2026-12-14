"""Portable workspace archives. Names resolve references, IDs distinguish charges."""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from app.models import (
    BudgetPlan,
    Category,
    CategoryMapping,
    CategoryMappingShare,
    InsightsRun,
    Person,
    ProcessedTransaction,
    RawTransaction,
    Tag,
    TransactionPersonShare,
    UploadedFile,
    User,
)
from app.routers.transactions import classify_txn_type
from app.schemas import (
    INSIGHTS_SCHEMA_VERSION,
    BackupBudgetPlan,
    BackupCategoryMapping,
    BackupExport,
    BackupImport,
    BackupImportResponse,
    BackupInsights,
    BackupMappingShare,
    BackupNamedEntity,
    BackupRaw,
    BackupShare,
    BackupTransaction,
    BackupUpload,
)
from app.services.splits import allocate, validate_shares
from app.services.ledger import sign_for

BACKUP_FORMAT_VERSION = "2"


def _rules(user_id):
    return (
        select(CategoryMapping)
        .where(CategoryMapping.user_id == user_id)
        .options(
            selectinload(CategoryMapping.category),
            selectinload(CategoryMapping.tags),
            selectinload(CategoryMapping.shares).selectinload(
                CategoryMappingShare.person
            ),
        )
        .order_by(CategoryMapping.description_pattern)
    )


def _history(user_id):
    return (
        select(ProcessedTransaction)
        .where(ProcessedTransaction.user_id == user_id)
        .options(
            selectinload(ProcessedTransaction.category),
            selectinload(ProcessedTransaction.tags),
            selectinload(ProcessedTransaction.raw_transaction),
            selectinload(ProcessedTransaction.mapping),
            selectinload(ProcessedTransaction.shares).selectinload(
                TransactionPersonShare.person
            ),
        )
        .order_by(
            ProcessedTransaction.txn_date,
            ProcessedTransaction.description,
            ProcessedTransaction.id,
        )
    )


def _export_mapping(m):
    return BackupCategoryMapping(
        id=m.id,
        description_pattern=m.description_pattern,
        category=m.category.name,
        txn_type=m.txn_type,
        match_count=m.match_count,
        last_used=m.last_used,
        tags=sorted(t.name for t in m.tags),
        shares=[
            BackupMappingShare(
                person=s.person.name,
                share_type=s.share_type,
                share_value=s.share_value,
            )
            for s in sorted(m.shares, key=lambda s: s.person.name)
        ],
    )


def _export_transaction(t):
    return BackupTransaction(
        id=t.id,
        txn_date=t.txn_date,
        description=t.description,
        amount=t.amount,
        effective_amount=t.effective_amount,
        category=t.category.name,
        notes=t.notes,
        txn_type=t.txn_type,
        mapping_pattern=t.mapping.description_pattern if t.mapping else None,
        raw=BackupRaw.model_validate(t.raw_transaction),
        tags=sorted(tag.name for tag in t.tags),
        shares=[
            BackupShare(
                person=s.person.name,
                share_type=s.share_type,
                share_value=s.share_value,
                share_amount=s.share_amount,
                settled=s.settled,
            )
            for s in sorted(t.shares, key=lambda s: s.person.name)
        ],
    )


def export_user_data(user_id: uuid.UUID, db: Session) -> BackupExport:
    def entities(model):
        return [
            BackupNamedEntity(
                id=row.id,
                name=row.name,
                is_income=getattr(row, "is_income", None),
            )
            for row in db.scalars(
                select(model).where(model.user_id == user_id).order_by(model.name)
            )
        ]

    plans = db.scalars(
        select(BudgetPlan)
        .where(BudgetPlan.user_id == user_id)
        .options(selectinload(BudgetPlan.category))
        .order_by(BudgetPlan.year, BudgetPlan.created_at, BudgetPlan.id)
    )
    raw = db.scalars(
        select(RawTransaction)
        .where(
            RawTransaction.user_id == user_id,
            RawTransaction.status.in_(("pending", "deleted")),
        )
        .order_by(RawTransaction.txn_date, RawTransaction.id)
    )
    uploads = db.scalars(
        select(UploadedFile)
        .where(UploadedFile.user_id == user_id)
        .order_by(UploadedFile.uploaded_at)
    )
    insights = db.scalar(
        select(InsightsRun).where(
            InsightsRun.user_id == user_id,
            InsightsRun.schema_version == INSIGHTS_SCHEMA_VERSION,
        )
    )
    return BackupExport(
        version=BACKUP_FORMAT_VERSION,
        exported_at=datetime.now(timezone.utc),
        period_mode=db.scalar(select(User.period_mode).where(User.id == user_id)),
        categories=entities(Category),
        tags=entities(Tag),
        persons=entities(Person),
        budget_plans=[
            BackupBudgetPlan(
                year=p.year,
                category=p.category.name,
                allocated_amount=p.allocated_amount,
                monthly_amounts=p.monthly_amounts,
            )
            for p in plans
        ],
        category_mappings=[_export_mapping(m) for m in db.scalars(_rules(user_id))],
        transactions=[_export_transaction(t) for t in db.scalars(_history(user_id))],
        raw_transactions=[BackupRaw.model_validate(r) for r in raw],
        uploads=[BackupUpload.model_validate(u) for u in uploads],
        insights=BackupInsights.model_validate(insights) if insights else None,
    )


def _norm(name):
    name = name.strip().casefold()
    if not name:
        raise HTTPException(422, "Category, tag and person names cannot be empty.")
    return name


def _unique(items, label):
    if len(items) != len(set(items)):
        raise HTTPException(422, f"Duplicate {label} in the archive.")


def _identity(user_id, source_id, existing):
    # Source IDs are never accepted as insert keys. Scope replay IDs to this
    # destination, even if both accounts are on the same database server.
    if source_id is None:
        return uuid.uuid4()
    if source_id in existing:
        return source_id
    return uuid.uuid5(user_id, str(source_id))


def _charge(t, tags=None):
    """V1 has no IDs. Consume matching occurrences from pre-import history only."""
    return (
        t.txn_date,
        t.description,
        Decimal(str(t.amount)),
        t.txn_type,
        t.category_id,
        t.notes,
        tuple(sorted(tag.id for tag in (t.tags if tags is None else tags))),
        tuple(
            sorted(
                (s.person_id, s.share_type, s.share_value, s.settled) for s in t.shares
            )
        ),
    )


def import_user_data(
    payload: BackupImport,
    user_id: uuid.UUID,
    db: Session,
    *,
    mode="merge",
    dry_run=False,
) -> BackupImportResponse:
    """Run the same validation and writes in previews, then roll them back."""
    try:
        result = _Import(payload, user_id, db, mode, dry_run).apply()
        db.flush()
        if dry_run:
            db.rollback()
        elif mode == "restore" and result.conflicts:
            raise HTTPException(
                409,
                f"Restore has {len(result.conflicts)} conflicts. Preview again or choose merge. Nothing was saved.",
            )
        else:
            db.commit()
        return result
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            409, "Conflicting records. Preview again before importing."
        ) from exc
    except Exception:
        db.rollback()
        raise


class _Import:
    def __init__(self, payload, user_id, db, mode, dry_run):
        self.data = payload
        self.user_id = user_id
        self.db = db
        self.restore = mode == "restore"
        self.dry_run = dry_run
        self.result = BackupImportResponse()

    def rows(self, model):
        return self.db.scalars(select(model).where(model.user_id == self.user_id))

    def entities(self, model, entries, names):
        by_name = {_norm(e.name): e for e in self.rows(model)}
        new = {_norm(e.name) for e in entries} | {_norm(name) for name in names}
        new -= by_name.keys()
        for name in sorted(new):
            item = model(user_id=self.user_id, name=name, id=uuid.uuid4())
            self.db.add(item)
            by_name[name] = item
        return by_name, new

    def references(self):
        data, result = self.data, self.result
        rows = [*data.transactions, *(data.category_mappings or [])]
        names = [row.category for row in rows + data.budget_plans]
        self.categories, new_cats = self.entities(Category, data.categories, names)
        self.tags, new_tags = self.entities(
            Tag, data.tags, (tag for r in rows for tag in r.tags)
        )
        self.persons, new_persons = self.entities(
            Person, data.persons, (s.person for r in rows for s in r.shares)
        )
        result.categories_created = len(new_cats)
        result.tags_created = len(new_tags)
        result.persons_created = len(new_persons)

        # Only explicit income is evidence for a legacy income category. A
        # negative amount alone could just as easily be a refund or transfer.
        kinds = {_norm(c.name): c.is_income for c in data.categories}
        if data.version == "2" and any(
            kinds.get(_norm(n)) is None for n in names + list(kinds)
        ):
            raise HTTPException(422, "Version 2 requires a kind for every category.")
        missing = {n for n in new_cats if kinds.get(n) is None}
        income = {
            _norm(t.category) for t in data.transactions if t.txn_type == "income"
        }
        result.inferred_income_categories = sorted(missing & income)
        if missing and self.restore and not self.dry_run:
            raise HTTPException(
                422,
                "Confirm income or spending for every new category before restoring this older archive. Send categories[].is_income.",
            )
        if missing:
            result.warnings.append(
                "Category kinds were missing. Review inferred income categories and confirm the remaining categories are spending."
            )
        for name in new_cats:
            self.categories[name].is_income = (
                kinds.get(name) if name not in missing else name in income
            )
        for name, kind in kinds.items():
            if kind is not None and self.categories[name].is_income != kind:
                result.conflicts.append(
                    f"Existing category '{name}' has a different kind."
                )
        result.income_categories = sum(c.is_income for c in self.categories.values())
        result.spending_categories = len(self.categories) - result.income_categories
        self.db.flush()

    def plans(self):
        existing = {(p.year, p.category_id): p for p in self.rows(BudgetPlan)}
        _unique(
            [(p.year, _norm(p.category)) for p in self.data.budget_plans], "budget plan"
        )
        for plan in self.data.budget_plans:
            if plan.monthly_amounts and plan.annual_total() != plan.allocated_amount:
                raise HTTPException(
                    422, "Monthly allocations must add up to the annual plan."
                )
            cat = self.categories[_norm(plan.category)]
            row = existing.get((plan.year, cat.id))
            if row is None:
                row = BudgetPlan(
                    user_id=self.user_id, year=plan.year, category_id=cat.id
                )
                self.db.add(row)
                self.result.budget_plans_created += 1
            elif (
                row.allocated_amount == plan.allocated_amount
                and row.monthly_amounts == plan.monthly_amounts
            ):
                continue
            elif self.restore:
                self.result.conflicts.append(
                    f"Different budget for {cat.name} in {plan.year}."
                )
                continue
            else:
                self.result.updated += 1
            row.allocated_amount = plan.allocated_amount
            row.monthly_amounts = plan.monthly_amounts

    def rules(self):
        self.mappings = {
            r.description_pattern: r for r in self.db.scalars(_rules(self.user_id))
        }
        self.mapping_ids = {}
        supplied = self.data.category_mappings
        _unique([m.description_pattern.strip() for m in supplied or []], "rule")
        for rule in supplied or []:
            pattern = rule.description_pattern.strip()
            if not pattern:
                raise HTTPException(422, "Empty rule pattern.")
            cat = self.categories[_norm(rule.category)]
            tags = self._tags(rule.tags)
            shares = [
                CategoryMappingShare(
                    person_id=self.persons[_norm(s.person)].id,
                    share_type=s.share_type,
                    share_value=s.share_value,
                )
                for s in rule.shares
            ]
            validate_shares(shares)
            row = self.mappings.get(pattern)
            if row is None:
                row = CategoryMapping(
                    id=uuid.uuid4(),
                    user_id=self.user_id,
                    description_pattern=pattern,
                    match_count=rule.match_count,
                    last_used=rule.last_used,
                )
                self.mappings[pattern] = row
                self.db.add(row)
                self.result.category_mappings_created += 1
            else:
                if rule.id:
                    self.mapping_ids[rule.id] = row.id
                same = (
                    row.category_id == cat.id
                    and row.txn_type == rule.txn_type
                    and {t.id for t in row.tags} == {t.id for t in tags}
                    and self._split_keys(row.shares) == self._split_keys(shares)
                )
                if same:
                    continue
                if self.restore:
                    self.result.conflicts.append(f"Different rule for '{pattern}'.")
                    continue
                self.result.updated += 1
            row.category_id = cat.id
            row.txn_type = rule.txn_type
            row.tags = tags
            row.shares = shares
            if rule.id:
                self.mapping_ids[rule.id] = row.id
        self.db.flush()

    def _tags(self, names):
        return [self.tags[key] for key in dict.fromkeys(_norm(n) for n in names)]

    @staticmethod
    def _split_keys(shares):
        return {(s.person_id, s.share_type, s.share_value) for s in shares}

    def account(self, user):
        data, result = self.data, self.result
        if "period_mode" not in data.model_fields_set:
            result.warnings.append(
                "Year preference missing. The account preference will stay unchanged."
            )
        elif user and user.period_mode != data.period_mode:
            if user.period_mode is None:
                user.period_mode = data.period_mode
            else:
                result.conflicts.append(
                    "The existing year preference differs from this archive."
                )

        if data.insights:
            incoming = data.insights
            if incoming.period_end < incoming.period_start:
                raise HTTPException(422, "Invalid Insights date range.")
            run = self.rows(InsightsRun).first()
            if run is None:
                self.db.add(
                    InsightsRun(
                        user_id=self.user_id,
                        schema_version=INSIGHTS_SCHEMA_VERSION,
                        payload=incoming.payload.model_dump(mode="json", by_alias=True),
                        period_start=incoming.period_start,
                        period_end=incoming.period_end,
                        ran_at=incoming.ran_at,
                    )
                )
                result.insights_imported = True
            elif (
                run.schema_version != INSIGHTS_SCHEMA_VERSION
                or BackupInsights.model_validate(run) != incoming
            ):
                result.conflicts.append("Existing Insights differ from this archive.")

        uploads = {u.content_hash: u for u in self.rows(UploadedFile)}
        self.upload_ids = {}
        _unique([u.id for u in data.uploads], "upload ID")
        _unique([u.content_hash for u in data.uploads], "upload hash")
        for item in data.uploads:
            upload = uploads.get(item.content_hash)
            if upload is None:
                upload = UploadedFile(
                    id=uuid.uuid4(),
                    user_id=self.user_id,
                    **item.model_dump(exclude={"id"}),
                )
                self.db.add(upload)
                result.uploads_imported += 1
            self.upload_ids[item.id] = upload.id
        self.db.flush()

    def _recovery(self, source):
        state = source.recovery_state
        if not state:
            return None
        state = state.model_copy(deep=True)
        review = state.review
        if state.restore_processed and (not review or source.status != "deleted"):
            raise HTTPException(
                422, "Incomplete recovery information for a deleted transaction."
            )
        if review:
            if review.txn_type not in ("expense", "transfer", "income", "refund"):
                raise HTTPException(422, "Invalid transaction type in a saved review.")
            if review.raw_txn_id != source.id:
                raise HTTPException(
                    422, "The saved review belongs to a different statement row."
                )
            review.raw_txn_id = self.raw_ids[source.id]
            if source.id != review.raw_txn_id:
                review.id = uuid.uuid5(self.user_id, str(review.id))
            review.mapping_id = self.mapping_ids.get(review.mapping_id)

            def resolve(model, key, name):
                id_map, by_name = self.references_by_model[model]
                row = id_map.get(key) or by_name.get(_norm(name))
                if not row:
                    raise HTTPException(
                        422,
                        "A saved review refers to a missing category, person or tag.",
                    )
                return row.id

            if review.category_id is not None:
                review.category_id = resolve(
                    Category, review.category_id, review.category
                )
            elif state.restore_processed:
                raise HTTPException(
                    422,
                    "A deleted processed transaction requires its original category.",
                )
            for tag in review.tags:
                tag.id = resolve(Tag, tag.id, tag.name)
            for share in review.shares:
                share.person_id = resolve(Person, share.person_id, share.person_name)
            allocate(review.amount, review.shares)
        if state.merge:
            merge = state.merge
            if source.id not in merge.source_ids or source.status != "deleted":
                raise HTTPException(422, "Invalid merge history.")
            if not all(
                key in self.raw_ids for key in [merge.base_raw_id, *merge.source_ids]
            ):
                state.merge = None
                state.is_orphan_merge = True
                self.result.warnings.append(
                    "Incomplete merge history. Individual restoration is blocked."
                )
            else:
                merge.base_raw_id = self.raw_ids[merge.base_raw_id]
                merge.source_ids = [self.raw_ids[key] for key in merge.source_ids]
        return {
            key: value
            for key, value in state.model_dump(mode="json").items()
            if value is not None
        }

    def _raw(self, source):
        if source.upload_id and source.upload_id not in self.upload_ids:
            raise HTTPException(422, "A transaction refers to a missing upload.")
        return RawTransaction(
            id=self.raw_ids[source.id],
            user_id=self.user_id,
            txn_date=source.txn_date,
            description=source.description,
            amount=source.amount,
            status=source.status,
            deleted_at=source.deleted_at,
            txn_type=source.txn_type,
            upload_id=self.upload_ids.get(source.upload_id),
            recovery_state=self._recovery(source),
        )

    def _processed(self, row, existing):
        txn_type = row.txn_type or classify_txn_type(row.description, row.amount)
        sign = sign_for(txn_type)
        shares = [
            TransactionPersonShare(
                person_id=self.persons[_norm(s.person)].id,
                share_type=s.share_type,
                share_value=s.share_value,
                settled=s.settled,
            )
            for s in row.shares
        ]
        amounts = allocate(row.amount, shares)
        for share, amount, original in zip(shares, amounts, row.shares):
            share.share_amount = sign * amount
            if (
                original.share_amount is not None
                and abs(original.share_amount) != amount
            ):
                raise HTTPException(
                    422, "An archived share does not match its calculated amount."
                )
        effective = sign * (abs(row.amount) - sum(amounts))
        if row.effective_amount is not None and abs(effective) != abs(
            row.effective_amount
        ):
            raise HTTPException(
                422, "An archived personal amount does not reconcile with the split."
            )

        pattern = row.mapping_pattern
        if (
            "mapping_pattern" not in row.model_fields_set
            or self.data.category_mappings is None
        ):
            pattern = row.description.strip()
        mapping = self.mappings.get(pattern)
        if row.mapping_pattern and not mapping:
            raise HTTPException(422, "A transaction refers to a missing rule.")
        return ProcessedTransaction(
            id=_identity(self.user_id, row.id, existing),
            user_id=self.user_id,
            category_id=self.categories[_norm(row.category)].id,
            txn_date=row.txn_date,
            year=row.txn_date.year,
            month=row.txn_date.month,
            description=row.description,
            notes=row.notes,
            txn_type=txn_type,
            amount=sign * abs(row.amount),
            effective_amount=effective,
            shares=shares,
            mapping_id=mapping.id if mapping else None,
        )

    def transactions(self):
        data, result = self.data, self.result
        existing = {t.id: t for t in self.db.scalars(_history(self.user_id))}
        existing_raw = {t.id: t for t in self.rows(RawTransaction)}
        raw_ids = [t.raw.id for t in data.transactions if t.raw] + [
            t.id for t in data.raw_transactions
        ]
        _unique(raw_ids, "statement row ID")
        _unique([t.id for t in data.transactions if t.id], "transaction ID")
        self.raw_ids = {
            key: _identity(self.user_id, key, existing_raw) for key in raw_ids
        }
        self.references_by_model = {}
        for model, by_name, entries in (
            (Category, self.categories, data.categories),
            (Person, self.persons, data.persons),
            (Tag, self.tags, data.tags),
        ):
            _unique([e.id for e in entries if e.id], f"{model.__name__} ID")
            id_map = {e.id: by_name[_norm(e.name)] for e in entries if e.id}
            self.references_by_model[model] = (id_map, by_name)

        occurrences = Counter(_charge(t) for t in existing.values())
        faces = {(t.txn_date, t.description, t.amount) for t in existing.values()}
        derived = defaultdict(list)
        for i, row in enumerate(data.transactions, start=1):
            if data.version == "2" and (not row.id or not row.raw or not row.txn_type):
                raise HTTPException(
                    422, f"Transaction {i} is missing archive information."
                )
            if row.raw and row.raw.status != "processed":
                raise HTTPException(
                    422, f"Transaction {i} has an unprocessed original."
                )
            txn = self._processed(row, existing)
            tags = self._tags(row.tags)
            # Avoid attaching a transient object to persistent tags before we
            # know whether this occurrence will be kept.
            key = _charge(txn, tags)
            current = existing.get(txn.id)
            raw = (
                self._raw(row.raw)
                if row.raw
                else RawTransaction(
                    user_id=self.user_id,
                    status="processed",
                    txn_date=datetime.combine(row.txn_date, datetime.min.time()),
                    description=row.description,
                    amount=row.amount,
                    txn_type=row.txn_type,
                )
            )
            if current:
                if _charge(current) != key or (
                    row.raw
                    and (
                        current.mapping_id != txn.mapping_id
                        or BackupRaw.model_validate(current.raw_transaction)
                        != BackupRaw.model_validate(raw)
                    )
                ):
                    result.conflicts.append(
                        f"Transaction {i} has changed since the archive."
                    )
                else:
                    result.transactions_skipped_duplicates += 1
                continue
            if not row.id and occurrences[key]:
                occurrences[key] -= 1
                result.transactions_skipped_duplicates += 1
                continue
            if (
                raw.id in existing_raw
                or (txn.txn_date, txn.description, txn.amount) in faces
            ):
                result.conflicts.append(f"Transaction {i} overlaps an existing entry.")
                continue
            txn.raw_transaction = raw
            txn.tags = tags
            self.db.add(txn)
            result.transactions_imported += 1
            if (
                data.category_mappings is None
                and txn.description.strip()
                and not txn.mapping_id
            ):
                derived[txn.description.strip()].append(txn)

        for pattern, txns in derived.items():
            if len({(t.category_id, t.txn_type) for t in txns}) != 1:
                result.warnings.append(
                    "No rule created for a description with multiple classifications."
                )
                continue
            rule = CategoryMapping(
                id=uuid.uuid4(),
                user_id=self.user_id,
                description_pattern=pattern,
                category_id=txns[0].category_id,
                txn_type=txns[0].txn_type,
            )
            self.db.add(rule)
            for txn in txns:
                txn.mapping_id = rule.id
            result.category_mappings_created += 1

        for i, source in enumerate(data.raw_transactions, start=1):
            if source.status == "processed":
                raise HTTPException(
                    422, "Processed originals must be attached to their transactions."
                )
            raw = self._raw(source)
            current = existing_raw.get(raw.id)
            if current:
                if BackupRaw.model_validate(current) != BackupRaw.model_validate(raw):
                    result.conflicts.append(
                        f"Statement row {i} has changed since the archive."
                    )
                continue
            self.db.add(raw)
            if source.status == "pending":
                result.pending_imported += 1
            else:
                result.deleted_imported += 1

        if (
            self.restore
            and existing_raw
            and (
                result.transactions_imported
                or result.pending_imported
                or result.deleted_imported
                or len(existing_raw)
                != len(data.transactions) + len(data.raw_transactions)
            )
        ):
            result.conflicts.append(
                "This account already contains different transactions. Choose merge to keep them."
            )

    def apply(self):
        user = self.db.scalar(
            select(User).where(User.id == self.user_id).with_for_update()
        )
        if self.data.version == "1":
            self.result.warnings.append(
                "Legacy files may omit pending and deleted entries, original statements, upload history and Insights."
            )
        self.account(user)
        self.references()
        self.plans()
        self.rules()
        self.transactions()
        return self.result
