import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# ─── Categories ────────────────────────────────────────────────────────────


class CategoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    is_income: bool = False
    txn_count: int = 0


class CategoryCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    is_income: bool = False


class CategoryRename(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)


class CategoryPatch(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=64)
    is_income: Optional[bool] = None


# ─── Tags ────────────────────────────────────────────────────────────────────────


class TagOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class TagCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)


# ─── Budget ────────────────────────────────────────────────────────────────────


class BudgetSchedule(BaseModel):
    monthly_amounts: Optional[List[float]] = Field(None, min_length=12, max_length=12)

    @field_validator("monthly_amounts")
    @classmethod
    def validate_schedule(cls, values):
        if values is None:
            return None
        amounts = [Decimal(str(v)) for v in values]
        if any(
            not v.is_finite()
            or v < 0
            or v > Decimal("9999999999.99")
            or v != v.quantize(Decimal("0.01"))
            for v in amounts
        ):
            raise ValueError(
                "Enter non-negative amounts with at most two decimal places"
            )
        if sum(amounts) > Decimal("9999999999.99"):
            raise ValueError("The annual allocation is too large")
        return values

    def annual_total(self):
        return sum((Decimal(str(v)) for v in self.monthly_amounts), Decimal(0))


class BudgetEntryCreate(BudgetSchedule):
    category_id: uuid.UUID
    allocated_amount: Decimal = Field(ge=0, max_digits=12, decimal_places=2)


class BudgetPlanCreate(BaseModel):
    year: int
    entries: List[BudgetEntryCreate]


class BudgetPlanUpdate(BudgetSchedule):
    category_id: Optional[uuid.UUID] = None
    allocated_amount: Optional[Decimal] = Field(
        None, ge=0, max_digits=12, decimal_places=2
    )


class BudgetPlanOut(BaseModel):
    monthly_amounts: Optional[List[float]] = None
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    year: int
    category_id: uuid.UUID
    category: str  # derived from relationship
    allocated_amount: Decimal

    @classmethod
    def from_orm(cls, row: object) -> "BudgetPlanOut":
        return cls(
            id=row.id,
            year=row.year,
            category_id=row.category_id,
            category=row.category.name,
            allocated_amount=Decimal(str(row.allocated_amount)),
            monthly_amounts=row.monthly_amounts,
        )


# ─── Uploads ───────────────────────────────────────────────────────────────────


class RawTransactionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    txn_date: datetime
    description: str
    amount: Decimal
    status: str
    deleted_at: Optional[datetime] = None
    txn_type: Optional[Literal["expense", "income", "refund", "transfer"]] = None
    review: Optional["TransactionReview"] = None
    is_merge_source: bool = False

    @model_validator(mode="before")
    @classmethod
    def expose_review(cls, row):
        state = getattr(row, "recovery_state", None)
        if not state:
            return row
        data = {
            name: getattr(row, name) for name in cls.model_fields if hasattr(row, name)
        }
        data["review"] = state.get("review")
        data["is_merge_source"] = bool(
            state.get("merge") or state.get("is_orphan_merge")
        )
        return data


class UploadStatementResponse(BaseModel):
    inserted: int
    skipped: int
    skipped_rows: List[str] = []
    rows: List[RawTransactionOut]
    warnings: List[str] = []


class PreviewRow(BaseModel):
    txn_date: datetime
    description: str
    amount: Decimal


class PreviewStatementResponse(BaseModel):
    would_insert: int
    skipped: int
    skipped_rows: List[str] = []
    rows: List[PreviewRow]
    warnings: List[str] = []


class ParseTextRequest(BaseModel):
    text: str


class JsonImportRow(BaseModel):
    """One pre-parsed row from a bulk-paste import.

    Same shape as ``PreviewRow`` — the LLM has already done the extraction
    work that the PDF/text parsers do server-side. Sign convention is
    identical to the PDF flow: positive = expense (money out), negative =
    income/refund/transfer (money in). ``classify_txn_type`` derives the
    direction downstream, so no ``txn_type`` field is needed here."""

    txn_date: datetime
    description: str = Field(..., min_length=1, max_length=500)
    amount: Decimal

    @field_validator("amount")
    @classmethod
    def amount_must_be_nonzero(cls, v: Decimal) -> Decimal:
        if v == 0:
            raise ValueError("amount must be non-zero")
        return v


class JsonImportRequest(BaseModel):
    rows: List[JsonImportRow] = Field(..., min_length=1, max_length=500)
    allow_duplicate_indices: List[int] = Field(default_factory=list, max_length=500)
    request_id: Optional[uuid.UUID] = None


class TransactionDateInput(BaseModel):
    @field_validator("txn_date", check_fields=False)
    @classmethod
    def no_future_date(cls, value):
        day = value.date() if isinstance(value, datetime) else value
        today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date()
        if day is not None and day > today:
            raise ValueError("Transaction date cannot be in the future")
        return value


class CreateRawTransactionRequest(TransactionDateInput):
    txn_date: datetime
    description: str = Field(min_length=1, max_length=500)
    amount: Decimal = Field(max_digits=12, decimal_places=2)
    # Optional user-chosen type. When supplied, it's stored on the raw row
    # and honored later during categorize so an "income" pick survives the
    # classify_txn_type heuristic (which has no rule that returns income).
    txn_type: Optional[Literal["expense", "income", "refund", "transfer"]] = None

    @field_validator("amount")
    @classmethod
    def amount_must_be_positive(cls, v: Decimal) -> Decimal:
        if v <= 0:
            raise ValueError("amount must be greater than 0")
        return v


# ─── Transactions ───────────────────────────────────────────────────────────────────


class PersonShareIn(BaseModel):
    person_id: uuid.UUID
    share_type: Literal["percentage", "amount"]
    share_value: Decimal = Field(max_digits=12, decimal_places=2)

    @field_validator("share_value")
    @classmethod
    def share_value_must_be_positive(cls, v: Decimal) -> Decimal:
        if v <= 0:
            raise ValueError("share_value must be greater than 0")
        return v


class PersonShareOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    person_id: uuid.UUID
    person_name: str
    share_type: str
    share_value: Decimal
    share_amount: Decimal
    settled: bool

    @classmethod
    def from_orm_share(cls, share: object) -> "PersonShareOut":
        return cls(
            person_id=share.person_id,
            person_name=share.person.name,
            share_type=share.share_type,
            share_value=Decimal(str(share.share_value)),
            share_amount=Decimal(str(share.share_amount)),
            settled=share.settled,
        )


class PatchShareSettledRequest(BaseModel):
    settled: bool


class ProcessedTransactionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    raw_txn_id: uuid.UUID
    mapping_id: Optional[uuid.UUID] = None
    category_id: uuid.UUID
    category: str  # derived from relationship
    txn_date: date
    description: str
    amount: Decimal
    effective_amount: Decimal
    month: int
    year: int
    notes: Optional[str] = None
    txn_type: str = "expense"  # expense | income | refund | transfer
    shares: List[PersonShareOut] = []
    tags: List[TagOut] = []

    @classmethod
    def from_orm(cls, txn: object) -> "ProcessedTransactionOut":
        return cls(
            id=txn.id,
            raw_txn_id=txn.raw_txn_id,
            mapping_id=txn.mapping_id,
            category_id=txn.category_id,
            category=txn.category.name,
            txn_date=txn.txn_date,
            description=txn.description,
            amount=Decimal(str(txn.amount)),
            effective_amount=Decimal(str(txn.effective_amount)),
            month=txn.month,
            year=txn.year,
            notes=txn.notes,
            txn_type=txn.txn_type or "expense",
            shares=[PersonShareOut.from_orm_share(s) for s in txn.shares],
            tags=[TagOut(id=t.id, name=t.name) for t in txn.tags],
        )


class TransactionReview(ProcessedTransactionOut):
    """A deleted category may leave its former entries awaiting a new choice."""

    category_id: Optional[uuid.UUID] = None


class ProcessingFields(TransactionDateInput):
    reopen_settled: bool = False
    category_id: uuid.UUID
    save_mapping: bool = False
    shares: List[PersonShareIn] = []
    tag_ids: List[uuid.UUID] = []
    notes: Optional[str] = None
    # If set, becomes the processed txn's type. Otherwise falls back to the
    # raw row's txn_type. Untyped credits require an explicit selection.
    txn_type: Optional[Literal["expense", "income", "refund", "transfer"]] = None


class ProcessTransactionRequest(ProcessingFields):
    raw_txn_id: uuid.UUID
    txn_date: Optional[date] = None
    description: Optional[str] = Field(None, min_length=1, max_length=500)
    amount: Optional[Decimal] = Field(None, gt=0, max_digits=12, decimal_places=2)


class CreateProcessedTransactionRequest(ProcessingFields):
    txn_date: date
    description: str = Field(min_length=1, max_length=500)
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class PatchProcessedTransactionRequest(TransactionDateInput):
    reopen_settled: bool = False
    category_id: Optional[uuid.UUID] = None
    txn_date: Optional[date] = None
    amount: Optional[Decimal] = Field(None, max_digits=12, decimal_places=2)
    description: Optional[str] = Field(None, min_length=1, max_length=500)
    notes: Optional[str] = None
    shares: Optional[List[PersonShareIn]] = None
    tag_ids: Optional[List[uuid.UUID]] = None
    save_mapping: Optional[bool] = None
    txn_type: Optional[Literal["expense", "income", "refund", "transfer"]] = None


class AutoCategoriseRequest(BaseModel):
    # If omitted, the endpoint processes every pending row for the user.
    # If provided, only pending rows whose id is in this list (and which
    # belong to the user) are considered — used for the bulk-selection
    # "auto-categorise N" action in the UI.
    raw_txn_ids: Optional[List[uuid.UUID]] = None


class AutoCategoriseResponse(BaseModel):
    auto_categorised: int
    pending_manual: int


class BulkTagRequest(BaseModel):
    transaction_ids: List[uuid.UUID]
    tag_ids: List[uuid.UUID]


class MergeMember(BaseModel):
    """One row taking part in a merge, addressed the way the list shows it."""

    kind: Literal["pending", "processed"]
    id: uuid.UUID


class MergeTransactionsRequest(BaseModel):
    """Club several statement lines into a single row.

    ``base`` keeps its date and description (and, when it is a processed row,
    its category, tags, notes and splits); every row in ``sources`` hands over
    its amount and is then soft-deleted, so a wrong merge stays recoverable
    from the "Show N deleted" bucket.
    """

    base: MergeMember
    sources: List[MergeMember] = Field(..., min_length=1)


class MergeTransactionsResponse(BaseModel):
    kind: Literal["pending", "processed"]
    raw_txn_id: uuid.UUID
    processed_id: Optional[uuid.UUID] = None
    amount: Decimal
    merged_count: int


# ─── Category mappings ────────────────────────────────────────────────────


class MappingShareOut(BaseModel):
    """A mapping's default split. No share_amount: that is per transaction."""

    model_config = ConfigDict(from_attributes=True)

    person_id: uuid.UUID
    person_name: str
    share_type: str
    share_value: Decimal

    @classmethod
    def from_orm_share(cls, share: object) -> "MappingShareOut":
        return cls(
            person_id=share.person_id,
            person_name=share.person.name,
            share_type=share.share_type,
            share_value=Decimal(str(share.share_value)),
        )


class CategoryMappingCreate(BaseModel):
    txn_type: Optional[Literal["expense", "income", "refund", "transfer"]] = None
    description_pattern: str = Field(..., min_length=1, max_length=500)
    category_id: uuid.UUID
    tag_ids: List[uuid.UUID] = []
    shares: List[PersonShareIn] = []


class CategoryMappingPatch(BaseModel):
    txn_type: Optional[Literal["expense", "income", "refund", "transfer"]] = None
    description_pattern: Optional[str] = Field(None, min_length=1, max_length=500)
    category_id: Optional[uuid.UUID] = None
    # None means "leave alone"; [] means "clear". Same convention as
    # PatchProcessedTransactionRequest.tag_ids / .shares.
    tag_ids: Optional[List[uuid.UUID]] = None
    shares: Optional[List[PersonShareIn]] = None


class CategoryMappingOut(BaseModel):
    txn_type: Optional[Literal["expense", "income", "refund", "transfer"]] = None
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    description_pattern: str
    category_id: uuid.UUID
    category: str  # derived from relationship
    match_count: int
    last_used: Optional[datetime]
    tags: List[TagOut] = []
    shares: List[MappingShareOut] = []

    @classmethod
    def from_orm(cls, m: object) -> "CategoryMappingOut":
        return cls(
            id=m.id,
            description_pattern=m.description_pattern,
            txn_type=m.txn_type,
            category_id=m.category_id,
            category=m.category.name,
            match_count=m.match_count,
            last_used=m.last_used,
            tags=[TagOut(id=t.id, name=t.name) for t in m.tags],
            shares=[MappingShareOut.from_orm_share(s) for s in m.shares],
        )


# ─── Persons ───────────────────────────────────────────────────────────────────────


class PersonOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class PersonCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)


# ─── Dashboard ────────────────────────────────────────────────────────────────────


class SummaryRow(BaseModel):
    category: str
    allocated_monthly: Decimal
    actual: Decimal
    variance: Decimal
    pct_used: Optional[float]


class MonthlyTrendRow(BaseModel):
    latest_txn_date: Optional[date] = None
    month: int
    actual_amount: Decimal
    income_amount: Decimal = Decimal("0")
    txn_count: int = 0


class SplitLedgerRow(BaseModel):
    person_name: str
    total_split_amount: Decimal


class YTDRow(BaseModel):
    expense_ytd: Decimal = Decimal("0")
    income_ytd: Decimal = Decimal("0")
    category: str
    allocated_ytd: Decimal
    actual_ytd: Decimal
    variance: Decimal
    pct_used: Optional[float]


class MultiMonthCategoryRow(BaseModel):
    category: str
    actual: Decimal


class MultiMonthSummaryItem(BaseModel):
    year: int
    month: int  # calendar month (1=Jan … 12=Dec)
    expense_total: Decimal
    income_total: Decimal
    category_breakdown: List[MultiMonthCategoryRow]


# ─── Backup / Import / Export ─────────────────────────────────────────────────────────


BackupType = Literal["expense", "income", "refund", "transfer"]


class BackupNamedEntity(BaseModel):
    id: Optional[uuid.UUID] = None
    name: str
    # Only applies to categories. None means the legacy file omitted the kind.
    is_income: Optional[bool] = None


class BackupBudgetPlan(BudgetSchedule):
    year: int
    category: str
    allocated_amount: Decimal = Field(ge=0, max_digits=12, decimal_places=2)


class BackupMappingShare(BaseModel):
    person: str
    share_type: Literal["percentage", "amount"]
    share_value: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class BackupCategoryMapping(BaseModel):
    id: Optional[uuid.UUID] = None
    description_pattern: str
    category: str
    txn_type: Optional[BackupType] = None
    tags: List[str] = []
    shares: List[BackupMappingShare] = []
    match_count: int = 0
    last_used: Optional[datetime] = None


class BackupShare(BackupMappingShare):
    settled: bool = False
    share_amount: Optional[Decimal] = None


def _archive_utc(value):
    # SQLite drops timezone information on read. Compare instants consistently
    # when rehearsing an archive from PostgreSQL on a local SQLite database.
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class BackupUpload(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    content_hash: str
    source_type: str
    filename: Optional[str] = None
    uploaded_at: datetime
    _normalize_upload = field_validator("uploaded_at")(_archive_utc)


class BackupStatement(BaseModel):
    txn_date: datetime
    description: str
    amount: Decimal
    txn_type: Optional[BackupType] = None


class BackupMerge(BaseModel):
    base_was_pending: bool = False
    base_raw_id: uuid.UUID
    source_ids: List[uuid.UUID]
    before: Decimal
    after: Decimal


class BackupRecovery(BaseModel):
    statement: Optional[BackupStatement] = None
    review: Optional[TransactionReview] = None
    restore_processed: bool = False
    merge: Optional[BackupMerge] = None
    is_orphan_merge: bool = False


class BackupRaw(BackupStatement):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: Literal["pending", "processed", "deleted"]
    deleted_at: Optional[datetime] = None
    upload_id: Optional[uuid.UUID] = None
    recovery_state: Optional[BackupRecovery] = None
    _normalize_deletion = field_validator("deleted_at")(_archive_utc)


class BackupTransaction(BaseModel):
    id: Optional[uuid.UUID] = None
    txn_date: date
    description: str
    amount: Decimal = Field(max_digits=12, decimal_places=2)
    category: str
    notes: Optional[str] = None
    txn_type: Optional[BackupType] = None
    tags: List[str] = []
    shares: List[BackupShare] = []
    raw: Optional[BackupRaw] = None
    mapping_pattern: Optional[str] = None
    effective_amount: Optional[Decimal] = None


class BackupInsights(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    period_start: date
    period_end: date
    payload: "InsightsPayload"
    ran_at: datetime
    _normalize_run = field_validator("ran_at")(_archive_utc)


class BackupImport(BaseModel):
    version: Literal["1", "2"] = "1"
    period_mode: Optional[Literal["fy", "calendar"]] = None
    categories: List[BackupNamedEntity] = []
    tags: List[BackupNamedEntity] = []
    persons: List[BackupNamedEntity] = []
    budget_plans: List[BackupBudgetPlan] = []
    # Spreadsheet imports can omit rules to derive them from the imported rows.
    category_mappings: Optional[List[BackupCategoryMapping]] = None
    transactions: List[BackupTransaction] = []
    raw_transactions: List[BackupRaw] = []
    uploads: List[BackupUpload] = []
    insights: Optional[BackupInsights] = None


class BackupExport(BackupImport):
    exported_at: datetime
    category_mappings: List[BackupCategoryMapping]


class BackupImportResponse(BaseModel):
    categories_created: int = 0
    tags_created: int = 0
    persons_created: int = 0
    budget_plans_created: int = 0
    category_mappings_created: int = 0
    transactions_imported: int = 0
    transactions_skipped_duplicates: int = 0
    skipped_rows: List[str] = []
    pending_imported: int = 0
    deleted_imported: int = 0
    uploads_imported: int = 0
    insights_imported: bool = False
    updated: int = 0
    conflicts: List[str] = []
    warnings: List[str] = []
    income_categories: int = 0
    spending_categories: int = 0
    inferred_income_categories: List[str] = []


# ─── Insights (LLM-generated) ──────────────────────────────────────────────────

# Schema version this backend accepts. Bumping it is a breaking change to the
# prompt/response contract — see frontend
# `src/features/insights/lib/insightsResponseSchema.ts`, which must be bumped
# in lockstep.
#
# v2 widened the contract from "what the numbers are" to "what they mean":
# derived ratios (`metrics`), a required consequence on every finding
# (`so_what`), behavioural regularities (`patterns`), a forward look
# (`projection`), a per-chart `takeaway`, and open `questions`.
INSIGHTS_SCHEMA_VERSION = 2


class InsightsFigure(BaseModel):
    """A single supporting number attached to a finding, e.g. '₹12,400/mo'."""

    label: str = Field(..., min_length=1, max_length=120)
    value: float
    unit: Optional[str] = Field(None, max_length=20)


class InsightsMetric(BaseModel):
    """A derived ratio the app never computes for itself — savings rate,
    committed share of income — carrying the LLM's reading of it. `tone` says
    whether `direction` is good or bad news, which the app cannot know."""

    id: str = Field(..., min_length=1, max_length=60)
    label: str = Field(..., min_length=1, max_length=120)
    value: float
    unit: Optional[str] = Field(None, max_length=20)
    direction: Optional[Literal["up", "down", "flat"]] = None
    tone: Optional[Literal["positive", "negative", "neutral"]] = None
    detail: str = Field(..., min_length=1, max_length=600)


class InsightsComparison(BaseModel):
    """The before/after pair a finding is about, as numbers rather than prose.
    The page draws the two bars and works out the percentage itself, so the
    sentence above them does not have to carry either figure."""

    label: str = Field(..., min_length=1, max_length=120)
    from_: float = Field(..., alias="from")
    to: float
    unit: Optional[str] = Field(None, max_length=20)

    model_config = ConfigDict(populate_by_name=True)


class InsightsFinding(BaseModel):
    id: str = Field(..., min_length=1, max_length=60)
    title: str = Field(..., min_length=1, max_length=200)
    severity: Literal["critical", "warning", "info", "good"]
    detail: str = Field(..., min_length=1, max_length=1000)
    # Required since v2: the consequence, in money or in months. A finding
    # without it is the observation the app could already make on its own.
    so_what: str = Field(..., min_length=1, max_length=1000)
    action: Optional[str] = Field(None, max_length=600)
    annual_impact: Optional[float] = None
    confidence: Optional[Literal["high", "medium", "low"]] = None
    figure: Optional[InsightsFigure] = None
    comparison: Optional[InsightsComparison] = None


class InsightsPattern(BaseModel):
    """A behavioural regularity (timing, trigger, sequence). Needs no
    decision — that is what separates it from a finding."""

    id: str = Field(..., min_length=1, max_length=60)
    title: str = Field(..., min_length=1, max_length=200)
    detail: str = Field(..., min_length=1, max_length=1000)
    evidence: Optional[str] = Field(None, max_length=600)


class InsightsProjection(BaseModel):
    label: str = Field(..., min_length=1, max_length=120)
    value: float
    unit: Optional[str] = Field(None, max_length=20)
    basis: str = Field(..., min_length=1, max_length=600)


class InsightsChartPoint(BaseModel):
    label: str = Field(..., min_length=1, max_length=80)
    value: float


class InsightsChartSeries(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    data: List[InsightsChartPoint] = Field(..., min_length=1, max_length=60)


class InsightsChart(BaseModel):
    id: str = Field(..., min_length=1, max_length=60)
    title: str = Field(..., min_length=1, max_length=200)
    # The only chart types the frontend can render (Recharts) — see
    # design-system/kosh-ledger/MASTER.md §6. Never widen without a renderer.
    type: Literal["bar", "line", "pie", "area"]
    unit: Optional[str] = Field(None, max_length=20)
    takeaway: Optional[str] = Field(None, max_length=400)
    series: List[InsightsChartSeries] = Field(..., min_length=1, max_length=8)


class InsightsPayload(BaseModel):
    """The validated shape of an LLM's insights reply. Stored verbatim (as
    JSON) once it passes validation here — this is the only gate between
    freeform pasted text and the database."""

    schema_version: int
    verdict: str = Field(..., min_length=1, max_length=500)
    metrics: List[InsightsMetric] = Field(default_factory=list, max_length=10)
    findings: List[InsightsFinding] = Field(..., min_length=1, max_length=30)
    patterns: List[InsightsPattern] = Field(default_factory=list, max_length=10)
    projection: Optional[InsightsProjection] = None
    charts: List[InsightsChart] = Field(default_factory=list, max_length=10)
    questions: List[str] = Field(default_factory=list, max_length=8)

    @field_validator("schema_version")
    @classmethod
    def _check_schema_version(cls, v: int) -> int:
        if v != INSIGHTS_SCHEMA_VERSION:
            raise ValueError(
                f"schema_version must be {INSIGHTS_SCHEMA_VERSION}, got {v}. "
                "Regenerate the prompt and re-run the LLM."
            )
        return v


class InsightsRunCreate(BaseModel):
    period_start: date
    period_end: date
    payload: InsightsPayload


class InsightsRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    schema_version: int
    payload: InsightsPayload
    period_start: date
    period_end: date
    ran_at: datetime
