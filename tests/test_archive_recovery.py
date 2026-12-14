"""Regression tests for archive replay, safe resets, and scoped references."""

import os
import uuid
from datetime import datetime, date
from decimal import Decimal

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SUPABASE_JWT_SECRET", "pytest-placeholder-secret")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.auth import get_current_user
from app.database import Base, get_db
from app.models import (
    RawTransaction,
    ProcessedTransaction,
    UploadedFile,
    User,
    InsightsRun,
)
from app.routers import backup, admin, transactions
from app.services.ledger import stage_review, restore_row

A, B = uuid.uuid4(), uuid.uuid4()
BILL = dict(
    txn_date="2026-05-01", description="coffee", amount="100.00", category="food"
)
SPLIT = dict(person="sam", share_type="amount", share_value="40.00", settled=True)


@pytest.fixture
def workspace():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )

    @event.listens_for(engine, "connect")
    def enable_fks(conn, _):
        conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    app = FastAPI()
    app.include_router(backup.router)
    app.include_router(admin.router)
    app.include_router(transactions.router)
    with Session(engine, autoflush=False) as db, TestClient(app) as client:
        db.add_all(
            [User(id=A, email="a@example.test"), User(id=B, email="b@example.test")]
        )
        db.commit()
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: A
        yield client, db


def test_legacy_repeated_charges_preview_restore_and_conflict(workspace):
    c, db = workspace
    pay = dict(BILL, category="pay", txn_type="income", amount="-50")
    payload = {"transactions": [BILL, BILL, pay, dict(pay, category="other")]}
    url = "/backup/import?mode=restore"
    preview = c.post(url + "&dry_run=true", json=payload).json()
    assert preview["transactions_imported"] == 4
    assert preview["inferred_income_categories"] == ["other", "pay"]
    assert preview["warnings"]
    assert c.get("/backup/export").json()["categories"] == []
    assert c.post(url, json=payload).status_code == 422
    assert not c.get("/backup/export").json()["categories"]
    payload["categories"] = [
        {"name": name, "is_income": name != "food"} for name in ("food", "pay", "other")
    ]
    assert c.post(url, json=payload).json()["transactions_imported"] == 4
    assert c.post(url, json=payload).json()["transactions_skipped_duplicates"] == 4
    archive = c.get("/backup/export").json()
    assert len(set(t["id"] for t in archive["transactions"])) == 4
    assert sum(Decimal(t["amount"]) for t in archive["transactions"]) == 100
    assert sum(cat["is_income"] for cat in archive["categories"]) == 2
    archive["transactions"][0]["notes"] = "changed"
    archive["persons"].append({"name": "new"})
    assert c.post(url + "&dry_run=true", json=archive).json()["conflicts"]
    assert c.post(url, json=archive).status_code == 409
    assert not c.get("/backup/export").json()["persons"]


def seed(c, db):
    body = {
        "period_mode": "fy",
        "categories": [{"name": "unused", "is_income": True}],
        "transactions": [dict(BILL, tags=["tea"], shares=[SPLIT]), BILL],
        "budget_plans": [
            dict(
                year=2026,
                category="food",
                allocated_amount="60",
                monthly_amounts=[5] * 12,
            )
        ],
        "category_mappings": [
            dict(
                description_pattern="coffee",
                category="food",
                txn_type="expense",
                tags=["tea"],
                shares=[SPLIT],
            )
        ],
    }
    assert c.post("/backup/import", json=body).status_code == 201
    upload = UploadedFile(user_id=A, source_type="text", content_hash="synthetic")
    reviewed = db.scalar(
        select(ProcessedTransaction).where(ProcessedTransaction.effective_amount == 60)
    )
    reviewed.raw_transaction.description = "statement"
    reviewed.raw_transaction.uploaded_file = upload
    db.add_all(
        [
            RawTransaction(
                user_id=A,
                txn_date=datetime.now(),
                description="a",
                amount=30,
                status=status,
                uploaded_file=upload,
            )
            for status in ("pending", "deleted")
        ]
    )
    db.add(
        InsightsRun(
            user_id=A,
            period_start=date(2026, 5, 1),
            period_end=date(2026, 5, 31),
            schema_version=2,
            payload={
                "schema_version": 2,
                "verdict": "ok",
                "findings": [
                    dict(
                        id="one",
                        title="check",
                        detail="view",
                        severity="info",
                        so_what="test",
                    )
                ],
            },
        )
    )
    db.commit()


def test_v2_replay_cross_account_preserves_original_split_and_scope(workspace):
    c, db = workspace
    seed(c, db)
    archive = c.get("/backup/export").json()
    assert archive["version"] == "2"
    assert "email" not in archive
    assert c.post("/backup/import?mode=restore", json=archive).status_code == 201
    c.app.dependency_overrides[get_current_user] = lambda: B
    url = "/backup/import?mode=restore"
    response = c.post(url, json=archive)
    assert response.status_code == 201, response.text
    assert response.json()["insights_imported"] is True
    repeated = c.post(url, json=archive)
    assert repeated.status_code == 201, repeated.text
    assert repeated.json()["transactions_skipped_duplicates"] == 2
    copy = c.get("/backup/export").json()
    assert copy["period_mode"] == "fy"
    assert copy["insights"] == archive["insights"]
    assert copy["budget_plans"] == archive["budget_plans"]
    assert len(copy["raw_transactions"]) == 2
    assert copy["category_mappings"][0]["txn_type"] == "expense"
    split = next(t for t in copy["transactions"] if t["shares"])
    assert split["raw"]["description"] == "statement"
    assert (
        split["raw"]["upload_id"]
        == copy["uploads"][0]["id"]
        != archive["uploads"][0]["id"]
    )
    assert split["shares"][0]["settled"] and Decimal(split["effective_amount"]) == 60
    assert c.delete("/admin/all").status_code == 204
    assert not any(c.get("/admin/preview").json().values())
    assert c.get("/backup/export").json()["period_mode"] is None
    c.app.dependency_overrides[get_current_user] = lambda: A
    assert c.get("/admin/preview").json()["processed"] == 2


def test_recovery_review_rebinds_references(workspace):
    c, db = workspace
    seed(c, db)
    txn = db.scalar(
        select(ProcessedTransaction).where(ProcessedTransaction.effective_amount == 60)
    )
    stage_review(db, txn, deleted=True)
    db.commit()
    archive = c.get("/backup/export").json()
    c.app.dependency_overrides[get_current_user] = lambda: B
    url = "/backup/import?mode=restore"
    assert c.post(url, json=archive).status_code == 201
    assert c.post(url, json=archive).status_code == 201
    row = db.scalar(
        select(RawTransaction).where(
            RawTransaction.user_id == B, RawTransaction.recovery_state.is_not(None)
        )
    )
    restore_row(db, row)
    db.commit()
    restored = db.scalar(
        select(ProcessedTransaction).where(
            ProcessedTransaction.user_id == B,
            ProcessedTransaction.effective_amount == 60,
        )
    )
    assert (
        restored.mapping.user_id
        == restored.category.user_id
        == restored.tags[0].user_id
        == B
    )
    assert restored.shares[0].person.user_id == B and restored.shares[0].settled


def test_scoped_resets_with_linked_rows(workspace):
    c, db = workspace
    seed(c, db)
    assert c.get("/admin/preview").json()["linked_persons"] == 1
    assert c.delete("/admin/persons").status_code == 409
    assert c.delete("/admin/categories").status_code == 204
    txns = c.get("/backup/export").json()["transactions"]
    assert len(txns) == 2 and all(t["mapping_pattern"] is None for t in txns)
    assert c.delete("/admin/persons").status_code == 409
    assert c.delete("/admin/transactions/processed").status_code == 204
    counts = c.get("/admin/preview").json()
    assert counts["pending"] == counts["deleted"] == 1
    assert counts["processed"] == 0
    assert c.delete("/admin/persons").status_code == 204
    assert db.query(RawTransaction).count() == 2


def test_pending_reset_preserves_processed_and_trash(workspace):
    c, db = workspace
    seed(c, db)
    assert c.delete("/admin/transactions/raw").status_code == 204
    counts = c.get("/admin/preview").json()
    assert (counts["pending"], counts["processed"], counts["deleted"]) == (0, 2, 1)


def test_overallocated_import_rolls_back(workspace):
    c, db = workspace
    bad = dict(BILL, shares=[SPLIT, dict(SPLIT, person="lee", share_value=65)])
    r = c.post("/backup/import", json={"transactions": [BILL, bad]})
    assert r.status_code == 422
    assert c.get("/backup/export").json()["categories"] == []


def test_legacy_category_choices_override_evidence(workspace):
    c, db = workspace
    payload = {
        "version": "1",
        "categories": [
            {"name": "food", "is_income": False},
            {"name": "unused", "is_income": True},
        ],
        "transactions": [dict(BILL, txn_type="income", amount=-100)],
    }
    db.get(User, A).period_mode = "calendar"
    db.commit()
    result = c.post("/backup/import?mode=restore", json=payload).json()
    assert result["inferred_income_categories"] == []
    archive = c.get("/backup/export").json()
    assert archive["period_mode"] == "calendar"
    assert {cat["name"]: cat["is_income"] for cat in archive["categories"]} == {
        "food": False,
        "unused": True,
    }


def test_admin_respects_saved_review_after_detaching_rules(workspace):
    c, db = workspace
    seed(c, db)
    txn = db.scalar(
        select(ProcessedTransaction).where(ProcessedTransaction.effective_amount == 60)
    )
    stage_review(db, txn)
    db.commit()
    assert c.delete("/admin/categories").status_code == 204
    assert c.delete("/admin/transactions/processed").status_code == 204
    assert c.delete("/admin/persons").status_code == 409
    archived = c.get("/backup/export").json()
    reviewed = next(r for r in archived["raw_transactions"] if r.get("recovery_state"))
    assert reviewed["recovery_state"]["review"]["mapping_id"] is None
    assert reviewed["recovery_state"]["review"]["shares"][0]["settled"]


@pytest.mark.parametrize(
    "kind, endpoint", [("pending", "raw"), ("processed", "processed")]
)
def test_merge_survives_export_and_protects_undo(workspace, kind, endpoint):
    c, db = workspace
    seed(c, db)
    base = (
        db.scalar(select(RawTransaction).where(RawTransaction.status == "pending"))
        if kind == "pending"
        else db.scalar(
            select(ProcessedTransaction).where(
                ProcessedTransaction.effective_amount == 100
            )
        )
    )
    source = db.scalar(
        select(ProcessedTransaction).where(ProcessedTransaction.effective_amount == 60)
    )
    assert (
        c.post(
            "/transactions/merge",
            json={
                "base": {"kind": kind, "id": str(base.id)},
                "sources": [{"kind": "processed", "id": str(source.id)}],
            },
        ).status_code
        == 200
    )
    archive = c.get("/backup/export").json()
    c.app.dependency_overrides[get_current_user] = lambda: B
    response = c.post("/backup/import?mode=restore", json=archive)
    assert response.status_code == 201, response.text
    assert c.delete("/admin/transactions/" + endpoint).status_code == 409
    restored = c.get("/backup/export").json()
    source = next(r for r in restored["raw_transactions"] if r["recovery_state"])
    assert source["recovery_state"]["merge"]["base_was_pending"] == (kind == "pending")
    assert c.patch(f"/transactions/raw/{source['id']}/restore").status_code == 200
    bills = c.get("/backup/export").json()["transactions"]
    assert len(bills) == 2
    assert sorted(Decimal(b["effective_amount"]) for b in bills) == [60, 100]
    assert c.delete("/admin/transactions/" + endpoint).status_code == 204


def test_unqualified_legacy_import_preserves_identical_occurrences(workspace):
    c, db = workspace
    payload = {"transactions": [BILL, BILL, dict(BILL, category="travel")]}
    applied = c.post("/backup/import", json=payload).json()
    assert applied["transactions_imported"] == 3
    assert applied["warnings"]
    assert (
        c.post("/backup/import", json=payload).json()["transactions_skipped_duplicates"]
        == 3
    )


def test_merge_preview_updates_only_approved_entities(workspace):
    c, db = workspace
    seed(c, db)
    archive = c.get("/backup/export").json()
    archive["category_mappings"][0]["shares"][0]["share_value"] = "10"
    archive["budget_plans"][0].update(allocated_amount="120", monthly_amounts=[10] * 12)
    archive["transactions"][0]["description"] = "changed"
    url = "/backup/import?mode=merge"
    result = c.post(url + "&dry_run=true", json=archive).json()
    assert result["updated"] == 2 and len(result["conflicts"]) == 1
    assert (
        c.get("/backup/export").json()["budget_plans"][0]["monthly_amounts"] == [5] * 12
    )
    assert c.post(url, json=archive).json() == result
    again = c.get("/backup/export").json()
    assert Decimal(again["category_mappings"][0]["shares"][0]["share_value"]) == 10
    assert again["budget_plans"][0]["monthly_amounts"] == [10] * 12
    assert all(t["description"] == "coffee" for t in again["transactions"])
