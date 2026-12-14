"""JSON recovery archives and spreadsheet merges."""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.database import get_db
from app.schemas import BackupExport, BackupImport, BackupImportResponse
from app.services.backup import export_user_data, import_user_data

router = APIRouter(prefix="/backup", tags=["backup"])


@router.get("/export", response_model=BackupExport)
def export_backup(
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
) -> BackupExport:
    """Export the workspace without credentials, device settings or file contents."""
    return export_user_data(user_id, db)


@router.post("/import", response_model=BackupImportResponse, status_code=201)
def import_backup(
    payload: BackupImport,
    mode: Literal["restore", "merge"] = "merge",
    dry_run: bool = False,
    db: Session = Depends(get_db),
    user_id: uuid.UUID = Depends(get_current_user),
) -> BackupImportResponse:
    """Preview or apply an archive. Restore rejects conflicts atomically.

    Merge keeps existing transaction history and applies supplied plans and rules.
    """
    return import_user_data(payload, user_id, db, mode=mode, dry_run=dry_run)
