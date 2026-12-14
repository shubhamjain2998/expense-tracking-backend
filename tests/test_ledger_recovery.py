"""Audit regressions for money, rule consent, recovery and settlement."""

import os
import uuid
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("SUPABASE_JWT_SECRET", "pytest-placeholder-secret")

from app.auth import get_current_user
from app.database import Base, get_db
from app.main import app
from app.models import Category, Person, RawTransaction, Tag

ROOT = "/transactions"
USER = uuid.uuid4()


@pytest.fixture
def ledger():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def enforce_foreign_keys(connection, _):
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)

    def session():
        with factory() as db:
            yield db

    with factory() as db:
        objects = {
            "food": Category(user_id=USER, name="Food"),
            "travel": Category(user_id=USER, name="Travel"),
            "salary": Category(user_id=USER, name="Salary", is_income=True),
            "a": Person(user_id=USER, name="A"),
            "b": Person(user_id=USER, name="B"),
            "tag": Tag(user_id=USER, name="Tag"),
        }
        db.add_all(objects.values())
        db.commit()
        ids = {key: str(row.id) for key, row in objects.items()}
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_current_user] = lambda: USER
    try:
        with TestClient(app) as client:
            yield client, ids, factory
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def split(person, amount, kind="amount"):
    return {"person_id": person, "share_value": amount, "share_type": kind}


def create(ledger, **kwargs):
    client, ids, _ = ledger
    data = dict(
        amount=100, txn_date="2025-10-02", description="Bill", category_id=ids["food"]
    )
    return client.post(ROOT + "/create-processed", json={**data, **kwargs})


def raw(ledger, amount=100, description="Bill"):
    _, _, factory = ledger
    with factory() as db:
        row = RawTransaction(
            user_id=USER,
            description=description,
            amount=amount,
            txn_date=datetime(2025, 10, 2),
        )
        db.add(row)
        db.commit()
        return str(row.id)


def test_process_correction_and_all_recovery_paths(ledger):
    client, ids, _ = ledger
    raw_id = raw(ledger)
    payload = dict(
        raw_txn_id=raw_id,
        category_id=ids["food"],
        amount=190,
        txn_date="2025-11-03",
        description="Corrected",
        notes="Memo",
        shares=[split(ids["a"], 30)],
        tag_ids=[ids["tag"]],
        save_mapping=True,
    )
    response = client.post(ROOT + "/process", json=payload)
    assert response.status_code == 200, response.text
    txn = response.json()
    path = ROOT + "/processed/" + txn["id"]
    assert txn["month"] == 11 and Decimal(txn["effective_amount"]) == 160
    settled = client.patch(path + "/shares/" + ids["a"], json={"settled": True}).json()
    review = client.post(path + "/unprocess").json()
    assert review["description"] == "Corrected"
    assert review["txn_date"][:10] == "2025-11-03"
    assert review["review"] == settled
    assert client.post(ROOT + "/auto-categorise").json()["auto_categorised"] == 0
    restore = ROOT + "/raw/" + raw_id + "/restore"
    assert client.patch(restore).json()["status"] == "processed"
    assert client.get(ROOT + "/processed").json() == [settled]
    assert client.delete(path).status_code == 204
    assert client.get(ROOT + "/raw?include_deleted=true").json()[0]["review"] == settled
    assert client.patch(restore).json()["status"] == "processed"
    assert client.get(ROOT + "/processed").json() == [settled]
    assert client.patch(restore).status_code == 409
    client.post(path + "/unprocess")
    again = client.post(
        ROOT + "/process", json={"raw_txn_id": raw_id, "category_id": ids["food"]}
    )
    assert again.json() == settled
    initial = client.post(path + "/unprocess?revert_to_statement=true").json()
    assert initial["description"] == "Bill"
    assert initial["txn_date"][:10] == "2025-10-02"
    assert Decimal(initial["amount"]) == 100 and initial["review"] is None


def test_undo_merge_reverses_whole_group(ledger):
    client, ids, _ = ledger
    first = create(ledger, shares=[split(ids["a"], 50, "percentage")]).json()
    second = create(ledger, amount=50, notes="Second", tag_ids=[ids["tag"]]).json()
    third = raw(ledger, 20)
    r = client.post(
        ROOT + "/merge",
        json={
            "base": {"kind": "processed", "id": first["id"]},
            "sources": [
                {"kind": "processed", "id": second["id"]},
                {"kind": "pending", "id": third},
            ],
        },
    )
    assert Decimal(r.json()["amount"]) == 170
    revert = ROOT + "/processed/" + first["id"] + "/unprocess?revert_to_statement=true"
    assert client.post(revert).status_code == 409
    assert all(
        r["is_merge_source"]
        for r in client.get(ROOT + "/raw?include_deleted=true").json()
    )
    assert client.patch(ROOT + "/raw/" + third + "/restore").status_code == 200
    processed = client.get(ROOT + "/processed").json()
    assert len(processed) == 2 and first in processed and second in processed
    assert [r["id"] for r in client.get(ROOT + "/raw").json()] == [third]
    assert (
        client.patch(ROOT + "/raw/" + second["raw_txn_id"] + "/restore").status_code
        == 409
    )


def test_undo_pending_merge_after_processing_and_guard_changed_amount(ledger):
    client, ids, _ = ledger
    first, second = raw(ledger, 100), raw(ledger, 50)
    r = client.post(
        ROOT + "/merge",
        json={
            "base": {"kind": "pending", "id": first},
            "sources": [{"kind": "pending", "id": second}],
        },
    )
    assert Decimal(r.json()["amount"]) == 150
    txn = client.post(
        ROOT + "/process",
        json={"raw_txn_id": first, "amount": 175, "category_id": ids["food"]},
    ).json()
    undo = ROOT + "/raw/" + second + "/restore"
    assert client.patch(undo).status_code == 409
    assert client.get(ROOT + "/raw").json() == []
    client.patch(ROOT + "/processed/" + txn["id"], json={"amount": 150})
    assert client.patch(undo).status_code == 200
    assert Decimal(client.get(ROOT + "/processed").json()[0]["amount"]) == 100
    assert Decimal(client.get(ROOT + "/raw").json()[0]["amount"]) == 50
    original = client.post(
        ROOT + "/processed/" + txn["id"] + "/unprocess?revert_to_statement=true"
    )
    assert Decimal(original.json()["amount"]) == 100


def test_overallocated_rules_bills_and_rounding(ledger):
    client, ids, _ = ledger
    for shares in (
        [split(ids["a"], 130)],
        [split(ids["a"], 60), split(ids["b"], 60, "percentage")],
        [split(ids["a"], 10), split(ids["a"], 10)],
    ):
        assert create(ledger, shares=shares, save_mapping=True).status_code == 422
    assert client.get(ROOT + "/raw").json() == []
    assert client.get("/category-mappings").json() == []
    valid = create(
        ledger,
        amount="100.01",
        txn_type="refund",
        shares=[split(ids["a"], 50, "percentage"), split(ids["b"], 20)],
    )
    assert valid.status_code == 201
    assert Decimal(valid.json()["effective_amount"]) == -30
    path = ROOT + "/processed/" + valid.json()["id"]
    assert client.patch(path, json={"amount": 30}).status_code == 422
    assert (
        client.patch(path, json={"shares": [split(ids["a"], 130)]}).status_code == 422
    )
    create(ledger, shares=[split(ids["a"], 80)], save_mapping=True)
    raw(ledger, 50)
    assert client.post(ROOT + "/auto-categorise").json()["pending_manual"] == 1


def test_settlement_preserved_and_reopening_requires_consent(ledger):
    client, ids, _ = ledger
    original = split(ids["a"], 30)
    txn = create(ledger, shares=[original]).json()
    path = ROOT + "/processed/" + txn["id"]
    client.patch(path + "/shares/" + ids["a"], json={"settled": True})
    updated = client.patch(
        path, json={"shares": [original, split(ids["b"], 20)]}
    ).json()
    paid = {s["person_id"]: s["settled"] for s in updated["shares"]}
    assert paid == {ids["a"]: True, ids["b"]: False}
    changed = {"shares": [split(ids["a"], 35)]}
    assert client.patch(path, json=changed).status_code == 409
    assert client.patch(path, json={"shares": []}).status_code == 409
    reopened = client.patch(path, json={**changed, "reopen_settled": True}).json()
    assert reopened["shares"][0]["settled"] is False


def test_rules_require_consent_and_notes_clear(ledger):
    client, ids, _ = ledger
    txn = create(ledger, save_mapping=True, notes="Remember").json()
    path = ROOT + "/processed/" + txn["id"]
    patched = client.patch(path, json={"category_id": ids["travel"]}).json()
    assert patched["notes"] == "Remember"
    assert client.get("/category-mappings").json()[0]["category_id"] == ids["food"]
    assert (
        client.patch(path, json={"notes": None, "save_mapping": True}).json()["notes"]
        is None
    )
    assert client.get("/category-mappings").json()[0]["category_id"] == ids["travel"]
    assert client.get(ROOT + "/processed").json()[0]["notes"] is None


def test_credit_type_and_direction_must_agree(ledger):
    client, ids, _ = ledger
    assert create(ledger, txn_type="income").status_code == 422
    salary = create(
        ledger,
        txn_type="income",
        description="NEFT payday",
        category_id=ids["salary"],
        save_mapping=True,
    ).json()
    assert (
        client.patch(
            ROOT + "/processed/" + salary["id"], json={"category_id": ids["food"]}
        ).status_code
        == 422
    )
    assert client.get("/category-mappings").json()[0]["txn_type"] == "income"
    raw(ledger, -1200, "NEFT payday")
    raw(ledger, 100, "NEFT payday")
    raw(ledger, -500, "Ambiguous")
    client.post(
        "/category-mappings",
        json={"description_pattern": "Ambiguous", "category_id": ids["food"]},
    )
    result = client.post(ROOT + "/auto-categorise").json()
    assert result == {"auto_categorised": 1, "pending_manual": 2}
    txns = client.get(ROOT + "/processed").json()
    assert len(txns) == 2 and all(t["txn_type"] == "income" for t in txns)


def test_future_date_rejected_and_credit_copy_accepted(ledger):
    client, _, factory = ledger
    assert create(ledger, txn_date="2999-01-01").status_code == 422
    with factory() as db:
        assert db.scalar(select(RawTransaction)) is None
    credit = create(ledger, txn_type="transfer").json()
    assert Decimal(credit["amount"]) == -100
    assert (
        client.patch(
            ROOT + "/processed/" + credit["id"], json={"txn_date": "2999-01-01"}
        ).status_code
        == 422
    )


@pytest.mark.parametrize("action", ["delete", "unprocess"])
def test_snapshot_owners_protected_until_recovered(ledger, action):
    client, ids, _ = ledger
    txn = create(ledger, tag_ids=[ids["tag"]], shares=[split(ids["a"], 35)]).json()
    path = ROOT + "/processed/" + txn["id"]
    if action == "delete":
        assert client.delete(path).status_code == 204
    else:
        assert client.post(path + "/unprocess").status_code == 200
    for path in (
        "/tags/" + ids["tag"],
        "/persons/" + ids["a"],
        "/categories/" + ids["food"] + "?action=pending",
    ):
        assert client.delete(path).status_code == 409
    assert (
        client.patch(ROOT + "/raw/" + txn["raw_txn_id"] + "/restore").status_code == 200
    )
    assert client.get(ROOT + "/processed").json() == [txn]


def test_explicit_category_removal_preserves_review_data(ledger):
    client, ids, _ = ledger
    txn = create(
        ledger,
        notes="Keep",
        shares=[split(ids["a"], 10)],
        tag_ids=[ids["tag"]],
        save_mapping=True,
    ).json()
    category_path = "/categories/" + ids["food"]
    assert client.patch(category_path, json={"is_income": True}).status_code == 409
    assert (
        client.delete(
            category_path + "?action=move&target_category_id=" + ids["salary"]
        ).status_code
        == 422
    )
    assert client.delete(category_path + "?action=pending").status_code == 204
    draft = client.get(ROOT + "/raw").json()[0]
    assert draft["review"]["category_id"] is None
    assert draft["review"]["mapping_id"] is None
    archive = client.get("/backup/export").json()
    preview = client.post("/backup/import?mode=restore&dry_run=true", json=archive)
    assert preview.status_code == 201 and not preview.json()["conflicts"], preview.text
    response = client.post(
        ROOT + "/process",
        json={"raw_txn_id": draft["id"], "category_id": ids["travel"]},
    )
    assert response.status_code == 200, response.text
    for field in ["id", "tags", "shares", "notes"]:
        assert txn[field] == response.json()[field]


def test_history_does_not_fetch_relationships_per_transaction(ledger):
    client, ids, factory = ledger
    for _ in range(12):
        assert (
            create(
                ledger, tag_ids=[ids["tag"]], shares=[split(ids["a"], 5)]
            ).status_code
            == 201
        )
    queries = []
    engine = factory.kw["bind"]

    def count(_conn, _cursor, statement, *_):
        if statement.lstrip().startswith("SELECT"):
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        result = client.get(ROOT + "/processed")
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(result.json()) == 12
    assert len(queries) <= 5


def test_untyped_credit_requires_a_choice(ledger):
    client, ids, _ = ledger
    raw_id = raw(ledger, -140, "NEFT")
    payload = {"raw_txn_id": raw_id, "category_id": ids["food"]}
    assert client.post(ROOT + "/process", json=payload).status_code == 422
    assert (
        client.post(
            ROOT + "/process", json={**payload, "txn_type": "refund"}
        ).status_code
        == 200
    )


def test_deleted_rule_detaches_from_pending_snapshots(ledger):
    client, _, _ = ledger
    txn = create(ledger, save_mapping=True).json()
    assert (
        client.post(ROOT + "/processed/" + txn["id"] + "/unprocess").status_code == 200
    )
    assert client.delete("/category-mappings/" + txn["mapping_id"]).status_code == 204
    assert client.get(ROOT + "/raw").json()[0]["review"]["mapping_id"] is None
    assert (
        client.patch(ROOT + "/raw/" + txn["raw_txn_id"] + "/restore").status_code == 200
    )
    assert client.get(ROOT + "/processed").json() == [{**txn, "mapping_id": None}]
