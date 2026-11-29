from fastapi import APIRouter, Depends, HTTPException, Query

from src.dossier import service
from src.dossier.constants import Side
from src.dossier.schemas import BatchOpenRequest, VolumeSubmitRequest
from src.security.access import Actor, actor, can_write

router = APIRouter(prefix="/api/dossier/batches", tags=["dossier"])


@router.post("", status_code=201)
def open_batch(body: BatchOpenRequest, _: Actor = Depends(can_write)):
    declared = {
        side.value: spec.model_dump() for side, spec in body.declared.items()
    }
    try:
        return service.open_batch(body.label, declared)
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("", dependencies=[Depends(actor)])
def list_batches(limit: int = Query(20, ge=1, le=100),
                 offset: int = Query(0, ge=0)):
    from src.dossier import repository as repo
    with repo.open_connection() as connection:
        return {"items": repo.list_batches(connection, limit, offset),
                "limit": limit, "offset": offset}


@router.get("/{batch_id}", dependencies=[Depends(actor)])
def get_batch(batch_id: str):
    try:
        return service.get_batch(batch_id)
    except service.BatchNotFound as exc:
        raise HTTPException(404, "Dossier batch not found") from exc


@router.post("/{batch_id}/volumes", status_code=201)
def submit_volume(batch_id: str, body: VolumeSubmitRequest,
                  _: Actor = Depends(can_write)):
    try:
        return service.submit_volume(
            batch_id, Side(body.side), body.volume_no,
            [record.model_dump() for record in body.records])
    except service.BatchNotFound as exc:
        raise HTTPException(404, "Dossier batch not found") from exc
    except service.BatchClosed as exc:
        raise HTTPException(409, str(exc)) from exc
    except service.VolumeConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(400, str(exc)) from exc


@router.get("/{batch_id}/receipts", dependencies=[Depends(actor)])
def receipts(batch_id: str):
    try:
        return {"items": service.get_receipts(batch_id)}
    except service.BatchNotFound as exc:
        raise HTTPException(404, "Dossier batch not found") from exc


@router.post("/{batch_id}/recover", dependencies=[Depends(can_write)])
def recover(batch_id: str):
    try:
        return service.recover(batch_id)
    except service.BatchNotFound as exc:
        raise HTTPException(404, "Dossier batch not found") from exc


@router.get("/{batch_id}/report", dependencies=[Depends(actor)])
def report(batch_id: str):
    try:
        return service.get_report(batch_id)
    except service.BatchNotFound as exc:
        raise HTTPException(404, str(exc)) from exc
