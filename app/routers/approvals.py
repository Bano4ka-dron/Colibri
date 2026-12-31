"""Согласование скидок руководителем/администратором."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query

from ..auth import AuthUser, require_auth, require_manager
from ..db import approvals_table
from ..errors import ProblemException
from ..schemas import DiscountDecisionRequest
from ..serialization import CustomJSONResponse, normalize
from ..services.sales_service import approve_discount, reject_discount

router = APIRouter(prefix="/api/v1/discount-approvals", tags=["discount-approvals"])


def _scan_approvals() -> list[dict[str, Any]]:
    table = approvals_table()
    items: list[dict[str, Any]] = []
    kwargs: dict[str, Any] = {}
    while True:
        response = table.scan(**kwargs)
        items.extend(response.get("Items", []))
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            break
        kwargs["ExclusiveStartKey"] = last_key
    items.sort(key=lambda a: int(a.get("created_at", 0) or 0), reverse=True)
    return items


def _get_approval(approval_id: str) -> dict[str, Any]:
    item = approvals_table().get_item(Key={"approval_id": approval_id}).get("Item")
    if not item:
        raise ProblemException(404, "Approval not found", f"Approval {approval_id} not found")
    return item


@router.get("", summary="Список заявок на согласование скидок")
def list_approvals(
    status: str | None = Query(default=None, description="PENDING_APPROVAL | APPROVED | REJECTED"),
    _actor: AuthUser = Depends(require_manager),
) -> CustomJSONResponse:
    items = _scan_approvals()
    if status:
        wanted = status.upper()
        if wanted == "PENDING":
            wanted = "PENDING_APPROVAL"
        items = [a for a in items if str(a.get("status")) == wanted]
    return CustomJSONResponse(content={"items": normalize(items), "total": len(items)})


@router.get("/{approval_id}", summary="Карточка заявки")
def get_approval(
    approval_id: str,
    _actor: AuthUser = Depends(require_auth),
) -> CustomJSONResponse:
    return CustomJSONResponse(content=normalize(_get_approval(approval_id)))


@router.post(
    "/{approval_id}/approve",
    summary="Подтвердить скидку (можно установить свой %)",
    description=(
        "Только MANAGER/ADMIN. Продавец не может подтвердить собственную заявку. "
        "После подтверждения продажа финализируется атомарно; approved_discount "
        "может отличаться от requested_discount."
    ),
)
def approve(
    approval_id: str,
    payload: DiscountDecisionRequest | None = Body(default=None),
    actor: AuthUser = Depends(require_manager),
) -> CustomJSONResponse:
    approval = _get_approval(approval_id)
    requested_new = None
    if payload is not None:
        requested_new = payload.approved_discount
        if requested_new is None:
            requested_new = payload.discount_pct
        if requested_new is None:
            requested_new = payload.discount
    sale = approve_discount(approval, approver=actor, approved_discount=requested_new)
    return CustomJSONResponse(content={"status": "COMPLETED", **normalize(sale)})


@router.post("/{approval_id}/set-discount", summary="Установить свою скидку и подтвердить")
def set_discount(
    approval_id: str,
    payload: DiscountDecisionRequest = Body(...),
    actor: AuthUser = Depends(require_manager),
) -> CustomJSONResponse:
    approval = _get_approval(approval_id)
    new_discount = payload.approved_discount
    if new_discount is None:
        new_discount = payload.discount_pct
    if new_discount is None:
        new_discount = payload.discount
    if new_discount is None:
        raise ProblemException(422, "Validation Error", "approved_discount is required")
    sale = approve_discount(approval, approver=actor, approved_discount=new_discount)
    return CustomJSONResponse(content={"status": "COMPLETED", **normalize(sale)})


@router.post("/{approval_id}/reject", summary="Отклонить заявку на скидку")
def reject(
    approval_id: str,
    payload: DiscountDecisionRequest | None = Body(default=None),
    actor: AuthUser = Depends(require_manager),
) -> CustomJSONResponse:
    approval = _get_approval(approval_id)
    reason = None
    if payload is not None:
        reason = payload.reason or payload.comment
    result = reject_discount(approval, approver=actor, reason=reason)
    return CustomJSONResponse(content=normalize(result))
