"""Бизнес-логика продаж, согласования скидок, возвратов (Stage 03)."""

from __future__ import annotations

import logging
from decimal import Decimal, ROUND_HALF_UP
from typing import Any
from uuid import uuid4

from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from ..auth import AuthUser
from ..config import get_settings
from ..converters import now_iso, now_ms, sanitize_for_dynamo
from ..db import (
    approvals_table,
    category_rules_table,
    get_dynamodb_client,
    products_table,
    sale_drafts_table,
    sales_table,
    shifts_table,
    users_table,
)
from ..errors import ProblemException
from ..schemas import SaleCreateRequest
from ..serialization import normalize
from .shifts_service import (
    CLOSED_STATUS,
    OPEN_STATUS,
    get_shift,
    scan_sales,
    scan_shifts,
    shift_opener_id,
    shift_partner_id,
    shift_store_id,
    touch_shift,
)

logger = logging.getLogger(__name__)

_TS = TypeSerializer()

ALLOWED_PAYMENT_TYPES = {
    "CASH",
    "CARD",
    "MIXED",
    "BARTER",
    "PARTIAL",
    "HONEST_WORD",
    "DEBT",
}


def _ser(value: Any) -> dict[str, Any]:
    if value is None:
        return {"NULL": True}
    return _TS.serialize(value)


def _serialize_item(item: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(k): _ser(v) for k, v in item.items()}


def _money(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _is_conditional_failed(exc: ClientError) -> bool:
    code = exc.response.get("Error", {}).get("Code")
    return code in ("ConditionalCheckFailedException", "TransactionCanceledException")


def apply_shift_activity_middleware_safe(shift_id: str | None) -> None:
    try:
        touch_shift(shift_id)
    except Exception:  # pragma: no cover
        pass


def get_sale(sale_id: str) -> dict[str, Any] | None:
    response = sales_table().query(
        KeyConditionExpression="sale_id = :sid",
        ExpressionAttributeValues={":sid": sale_id},
    )
    items = response.get("Items", [])
    return items[0] if items else None


def find_sales(query: str) -> list[dict[str, Any]]:
    """Поиск по номеру чека (sale_id) или артикулу SKU."""

    query = query.strip()
    if not query:
        return []
    if "-" in query and len(query) >= 32:
        found = get_sale(query)
        if found:
            return [found]
    matches = []
    for sale in scan_sales():
        if query == str(sale.get("sale_id")) or query.casefold() == str(sale.get("sku", "")).casefold():
            matches.append(sale)
    matches.sort(key=lambda s: int(s.get("timestamp", 0) or 0), reverse=True)
    return matches


def _category_limits(product: dict[str, Any]) -> tuple[Decimal, Decimal]:
    """Наиболее строгие ограничения по категориям (min допустимая скидка, max min_margin)."""

    settings = get_settings()
    allowed = Decimal(str(product.get("max_discount_pct", settings.default_max_discount_pct)))
    min_margin = Decimal(str(settings.default_min_margin_pct))
    if product.get("min_margin_pct") is not None:
        min_margin = max(min_margin, Decimal(str(product["min_margin_pct"])))
    categories = product.get("categories") or []
    if categories:
        table = category_rules_table()
        for category in categories:
            try:
                rule = table.get_item(Key={"category": str(category)}).get("Item")
            except Exception:
                rule = None
            if not rule:
                continue
            if rule.get("max_discount_pct") is not None:
                allowed = min(allowed, Decimal(str(rule["max_discount_pct"])))
            elif rule.get("max_discount") is not None:
                allowed = min(allowed, Decimal(str(rule["max_discount"])))
            margin_rule = rule.get("min_margin_pct", rule.get("min_margin"))
            if margin_rule is not None:
                min_margin = max(min_margin, Decimal(str(margin_rule)))
    return allowed, min_margin


def _parse_payments(raw: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if raw is None:
        return result
    if not isinstance(raw, list):
        raise ProblemException(422, "Validation Error", "payments must be an array of {type, amount}")
    for entry in raw:
        if hasattr(entry, "model_dump"):
            entry = entry.model_dump()
        if isinstance(entry, dict):
            if "amount" not in entry and len(entry) == 1:
                key, value = next(iter(entry.items()))
                ptype, amount = key, value
            else:
                ptype = entry.get("type") or entry.get("method") or entry.get("payment_type")
                amount = entry.get("amount") if "amount" in entry else entry.get("sum")
        else:
            raise ProblemException(422, "Validation Error", "Invalid payment entry; expected object")
        if ptype is None or amount is None:
            raise ProblemException(422, "Validation Error", "Payment entry requires type and amount")
        try:
            amount_dec = _money(amount)
        except Exception as exc:
            raise ProblemException(422, "Validation Error", "Invalid payment amount") from exc
        if amount_dec < 0:
            raise ProblemException(422, "Validation Error", "Payment amount cannot be negative")
        result.append({"type": str(ptype).strip().lower(), "amount": amount_dec})
    return result


def _normalize_payment_data(
    payload: SaleCreateRequest, total_amount: Decimal
) -> tuple[str, list[dict[str, Any]], Decimal, str | None]:
    """Возвращает (payment_type, payments, actual_received_amount, comment)."""

    comment = (payload.comment or payload.reason or "").strip() or None
    raw_type = (payload.payment_type or payload.payment_method or "").strip().upper().replace(" ", "_")
    if raw_type in ("ЧЕСТНОЕ_СЛОВО", "ЧЕСТНОЕСЛОВО"):
        raw_type = "HONEST_WORD"
    if raw_type == "DEBT":
        raw_type = "HONEST_WORD"
    if raw_type in ("НАЛИЧНЫЕ", "НАЛ"):
        raw_type = "CASH"
    if raw_type in ("БЕЗНАЛ", "КАРТА"):
        raw_type = "CARD"
    if raw_type == "СМЕШАННАЯ":
        raw_type = "MIXED"
    if raw_type == "БАРТЕР":
        raw_type = "BARTER"
    if raw_type and raw_type not in ALLOWED_PAYMENT_TYPES:
        raise ProblemException(422, "Validation Error", f"Unknown payment_type: {payload.payment_type}")
    if raw_type == "DEBT":
        raw_type = "HONEST_WORD"

    parsed = _parse_payments(payload.payments)

    if not raw_type:
        if parsed:
            types = {p["type"] for p in parsed}
            if len(parsed) > 1 or len(types) > 1:
                raw_type = "MIXED"
            else:
                only = next(iter(types))
                if only in ("cash",):
                    raw_type = "CASH"
                elif only in ("card",):
                    raw_type = "CARD"
                elif only == "barter":
                    raw_type = "BARTER"
                elif only in ("debt", "honest_word"):
                    raw_type = "HONEST_WORD"
                elif only == "partial":
                    raw_type = "PARTIAL"
                else:
                    raise ProblemException(422, "Validation Error", f"Unknown payment type: {only}")
        else:
            raw_type = "CASH"

    if raw_type in ("BARTER", "HONEST_WORD"):
        if not comment:
            raise ProblemException(
                422,
                "Validation Error",
                "comment is required for BARTER and HONEST_WORD payments",
            )
        entry_type = "barter" if raw_type == "BARTER" else "debt"
        if not parsed:
            parsed = [{"type": entry_type, "amount": _money(total_amount)}]
        else:
            for p in parsed:
                if p["type"] in ("honest_word",):
                    p["type"] = "debt"
        pay_sum = sum((p["amount"] for p in parsed), Decimal("0"))
        if pay_sum != _money(total_amount):
            raise ProblemException(
                422,
                "Validation Error",
                f"Sum of payments ({pay_sum}) must equal total_amount ({_money(total_amount)})",
            )
        actual_raw = (
            payload.actual_received_amount
            if payload.actual_received_amount is not None
            else payload.actual_received
        )
        actual = _money(actual_raw) if actual_raw is not None else Decimal("0.00")
        if actual > _money(total_amount):
            raise ProblemException(422, "Validation Error", "actual_received_amount cannot exceed total_amount")
        return raw_type, parsed, actual, comment

    if raw_type == "PARTIAL":
        if not parsed:
            if payload.actual_received_amount is None:
                raise ProblemException(
                    422, "Validation Error", "Partial payment requires payments array or actual_received_amount"
                )
            parsed = [{"type": "cash", "amount": _money(payload.actual_received_amount)}]
        pay_sum = sum((p["amount"] for p in parsed), Decimal("0"))
        if payload.actual_received_amount is not None:
            actual = _money(payload.actual_received_amount)
            if pay_sum != actual:
                # Если массив не совпал с фактической суммой — считаем фактическую по массиву.
                actual = pay_sum
        else:
            actual = pay_sum
        if actual > _money(total_amount):
            raise ProblemException(422, "Validation Error", "Partial payment exceeds total_amount")
        return "PARTIAL", parsed, actual, comment

    # CASH / CARD / MIXED
    if not parsed:
        if raw_type == "MIXED":
            raise ProblemException(422, "Validation Error", "MIXED payment requires payments array")
        parsed = [{"type": raw_type.lower(), "amount": _money(total_amount)}]
    pay_sum = sum((p["amount"] for p in parsed), Decimal("0"))
    if pay_sum != _money(total_amount):
        raise ProblemException(
            422,
            "Validation Error",
            f"Sum of payments ({pay_sum}) must equal total_amount ({_money(total_amount)})",
        )
    return raw_type, parsed, _money(total_amount), comment


def _lookup_users(ids: list[str | None]) -> dict[str, dict[str, Any]]:
    table = users_table()
    result: dict[str, dict[str, Any]] = {}
    for uid in ids:
        if not uid or uid in result:
            continue
        try:
            item = table.get_item(Key={"user_id": uid}).get("Item")
        except Exception:
            item = None
        if item:
            result[uid] = item
    return result


def _resolve_shift_for_sale(
    payload: SaleCreateRequest, actor: AuthUser | None
) -> dict[str, Any]:
    shift: dict[str, Any] | None = None
    if payload.shift_id:
        shift = get_shift(payload.shift_id)
        if not shift:
            raise ProblemException(404, "Shift not found", f"Shift {payload.shift_id} not found")
        if shift.get("status") != OPEN_STATUS:
            raise ProblemException(409, "Shift is closed", f"Shift {payload.shift_id} is closed")
        touch_shift(payload.shift_id)
    else:
        actor_id = actor.user_id if actor else payload.seller_id
        branch = payload.branch_id or payload.store_id
        candidates = []
        for item in scan_shifts():
            if item.get("status") != OPEN_STATUS:
                continue
            sellers = {shift_opener_id(item), shift_partner_id(item)}
            if actor_id and actor_id in sellers:
                if branch and shift_store_id(item) != branch:
                    continue
                candidates.append(item)
            elif not actor_id and (
                (branch and shift_store_id(item) == branch) or not branch
            ):
                candidates.append(item)
        if not candidates:
            raise ProblemException(
                409,
                "No active shift",
                "Seller has no active shift. Open a shift before making a sale.",
            )
        candidates.sort(key=lambda s: int(s.get("opened_at") if isinstance(s.get("opened_at"), (int, float)) else 0), reverse=True)
        shift = candidates[0]

    if actor and not actor.legacy:
        sellers = {shift_opener_id(shift), shift_partner_id(shift)}
        if actor.user_id not in sellers and not actor.can_manage:
            raise ProblemException(403, "Forbidden", "Seller is not a member of this shift")
    return shift


def finalize_sale_transaction(
    *,
    draft: dict[str, Any],
    approval: dict[str, Any] | None = None,
    approved_discount: Decimal | None = None,
    approver_id: str | None = None,
) -> dict[str, Any]:
    """Атомарно: списание остатка (status AVAILABLE→SOLD) + создание продажи.

    При наличии approval — в той же транзакции обновляются approval и draft.
    """

    sku = str(draft["sku"])
    product = products_table().get_item(Key={"sku": sku}).get("Item")
    if not product:
        raise ProblemException(404, "Product not found", f"Product with SKU {sku} not found")
    if product.get("status") != "AVAILABLE":
        raise ProblemException(409, "Product is not available", f"Product {sku} is not AVAILABLE")

    sale_id = str(uuid4())
    timestamp = now_ms()
    now_iso_str = now_iso()
    item: dict[str, Any] = {
        "sale_id": sale_id,
        "timestamp": timestamp,
        "seller_1_id": draft.get("seller_1_id"),
        "seller_1_name": draft.get("seller_1_name"),
        "seller_2_id": draft.get("seller_2_id"),
        "seller_2_name": draft.get("seller_2_name"),
        "split_ratio": draft.get("split_ratio", "100/0"),
        "total_amount": _money(draft["total_amount"]),
        "payments": draft["payments"],
        "sku": sku,
        "is_return": False,
        "return_comment": None,
        "discount_approved_by": approver_id,
        "discount_pct": _money(draft.get("discount_pct", 0)),
        "base_price": _money(draft.get("base_price", draft.get("price", 0))),
        "price": _money(draft.get("price", 0)),
        "quantity": int(draft.get("quantity", 1)),
        "payment_type": draft.get("payment_type", "CASH"),
        "actual_received_amount": _money(draft.get("actual_received_amount", draft["total_amount"])),
        "actual_received": _money(draft.get("actual_received_amount", draft["total_amount"])),
        "shift_id": draft.get("shift_id"),
        "branch_id": draft.get("branch_id"),
        "store_id": draft.get("branch_id"),
        "client_id": draft.get("client_id"),
        "comment": draft.get("comment"),
        "defect": False,
        "returned": False,
        "created_by": draft.get("requested_by"),
    }

    transact_items: list[dict[str, Any]] = [
        {
            "Update": {
                "TableName": get_settings().products_table,
                "Key": {"sku": {"S": sku}},
                "UpdateExpression": (
                    "SET #status = :sold, sold_at = :ts, sale_id = :sale_id, updated_at = :now_iso"
                ),
                "ConditionExpression": "attribute_exists(sku) AND #status = :available",
                "ExpressionAttributeNames": {"#status": "status"},
                "ExpressionAttributeValues": {
                    ":sold": {"S": "SOLD"},
                    ":available": {"S": "AVAILABLE"},
                    ":ts": _ser(timestamp),
                    ":sale_id": {"S": sale_id},
                    ":now_iso": {"S": now_iso_str},
                },
            }
        },
        {
            "Put": {
                "TableName": get_settings().sales_table,
                "Item": _serialize_item(item),
                "ConditionExpression": "attribute_not_exists(sale_id)",
            }
        },
    ]

    if approval is not None:
        approval_id = str(approval["approval_id"])
        transact_items.append(
            {
                "Update": {
                    "TableName": get_settings().approvals_table,
                    "Key": {"approval_id": {"S": approval_id}},
                    "UpdateExpression": (
                        "SET #status = :approved, approved_discount = :disc, "
                        "approver_id = :approver, decided_at = :ts"
                    ),
                    "ConditionExpression": "#status = :pending",
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": {
                        ":approved": {"S": "APPROVED"},
                        ":pending": {"S": "PENDING_APPROVAL"},
                        ":disc": _ser(_money(approved_discount or 0)),
                        ":approver": {"S": str(approver_id)},
                        ":ts": _ser(timestamp),
                    },
                }
            }
        )
        transact_items.append(
            {
                "Update": {
                    "TableName": get_settings().sale_drafts_table,
                    "Key": {"sale_draft_id": {"S": str(draft["sale_draft_id"])}},
                    "UpdateExpression": "SET #status = :approved, sale_id = :sale_id, decided_at = :ts",
                    "ConditionExpression": "#status = :pending",
                    "ExpressionAttributeNames": {"#status": "status"},
                    "ExpressionAttributeValues": {
                        ":approved": {"S": "APPROVED"},
                        ":pending": {"S": "PENDING_APPROVAL"},
                        ":sale_id": {"S": sale_id},
                        ":ts": _ser(timestamp),
                    },
                }
            }
        )

    client = get_dynamodb_client()
    try:
        client.transact_write_items(TransactItems=transact_items)
    except ClientError as exc:
        if _is_conditional_failed(exc):
            raise ProblemException(
                409,
                "Sale could not be completed",
                "Product is no longer available or the sale was already processed",
            ) from exc
        raise

    touch_shift(draft.get("shift_id"), timestamp)
    return item


def prepare_sale(
    payload: SaleCreateRequest, actor: AuthUser | None
) -> dict[str, Any]:
    """Создаёт продажу либо PENDING_APPROVAL-черновик при превышении скидки/маржи."""

    shift = _resolve_shift_for_sale(payload, actor)
    sku = payload.sku.strip()
    product = products_table().get_item(Key={"sku": sku}).get("Item")
    if not product:
        raise ProblemException(404, "Product not found", f"Product with SKU {sku} not found")
    if product.get("status") != "AVAILABLE":
        raise ProblemException(
            409,
            "Product is not available",
            f"Product {sku} has status {product.get('status')}",
        )

    quantity = int(payload.quantity or 1)
    base_price = _money(product.get("price_out", 0))
    if base_price <= 0:
        raise ProblemException(409, "Invalid product price", f"Product {sku} has no positive price")

    requested_discount = payload.discount_pct if payload.discount_pct is not None else payload.discount
    discount_pct: Decimal
    price: Decimal
    if requested_discount is not None and payload.price is not None:
        from_price_disc = ((base_price - _money(payload.price)) / base_price * Decimal("100")).quantize(
            Decimal("0.01")
        )
        if abs(from_price_disc - _money(requested_discount)) > Decimal("0.5"):
            raise ProblemException(
                422,
                "Validation Error",
                "price and discount_pct are inconsistent",
            )
        discount_pct = _money(requested_discount)
        price = _money(payload.price)
    elif payload.price is not None:
        price = _money(payload.price)
        if price > base_price:
            raise ProblemException(422, "Validation Error", "price cannot exceed product price_out")
        discount_pct = ((base_price - price) / base_price * Decimal("100")).quantize(Decimal("0.01"))
    elif requested_discount is not None:
        discount_pct = _money(requested_discount)
        price = (base_price * (Decimal("1") - discount_pct / Decimal("100"))).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    else:
        discount_pct = Decimal("0.00")
        price = base_price

    if discount_pct < 0 or discount_pct > 100:
        raise ProblemException(422, "Validation Error", "discount_pct must be between 0 and 100")
    total_amount = _money(price * quantity)

    payment_type, payments, actual_received, comment = _normalize_payment_data(payload, total_amount)

    opener_id = shift_opener_id(shift)
    partner_id = shift_partner_id(shift)
    split_ratio = "50/50" if partner_id else "100/0"
    users_lookup = _lookup_users([opener_id, partner_id])
    seller_1_name = (
        users_lookup.get(str(opener_id), {}).get("full_name")
        or (actor.full_name if actor and actor.user_id == opener_id else None)
        or opener_id
    )
    seller_2_name = None
    if partner_id:
        seller_2_name = users_lookup.get(str(partner_id), {}).get("full_name") or partner_id
    branch_id = shift_store_id(shift)

    # Проверяем необходимость согласования скидки (>10% / лимит категории / min_margin).
    allowed_pct, min_margin_pct = _category_limits(product)
    effective_allowed = min(Decimal("10"), allowed_pct)
    price_in = _money(product.get("price_in", 0))
    margin_ok = True
    margin_pct = Decimal("100")
    if price_in > 0:
        if price > 0:
            margin_pct = ((price - price_in) / price * Decimal("100")).quantize(Decimal("0.01"))
        else:
            margin_pct = Decimal("-100")
        margin_ok = margin_pct >= min_margin_pct

    approval_reasons: list[str] = []
    if discount_pct > Decimal("10"):
        approval_reasons.append("discount_over_10_percent")
    if discount_pct > effective_allowed:
        approval_reasons.append("discount_over_category_limit")
    if not margin_ok:
        approval_reasons.append("min_margin_violation")
    needs_approval = bool(approval_reasons)

    requested_by = actor.user_id if actor else (payload.seller_id or opener_id)
    draft_data: dict[str, Any] = {
        "shift_id": shift.get("shift_id"),
        "branch_id": branch_id,
        "sku": sku,
        "quantity": quantity,
        "base_price": base_price,
        "price": price,
        "discount_pct": discount_pct,
        "total_amount": total_amount,
        "payment_type": payment_type,
        "payments": payments,
        "actual_received_amount": actual_received,
        "comment": comment,
        "client_id": payload.client_id,
        "seller_1_id": opener_id,
        "seller_1_name": seller_1_name,
        "seller_2_id": partner_id,
        "seller_2_name": seller_2_name,
        "split_ratio": split_ratio,
        "requested_by": requested_by,
    }

    if needs_approval:
        draft_id = str(uuid4())
        approval_id = str(uuid4())
        now = now_ms()
        draft_item = {
            **draft_data,
            "sale_draft_id": draft_id,
            "status": "PENDING_APPROVAL",
            "created_at": now,
            "approval_reasons": approval_reasons,
        }
        approval_item = {
            "approval_id": approval_id,
            "sale_draft_id": draft_id,
            "requested_discount": discount_pct,
            "status": "PENDING_APPROVAL",
            "created_at": now,
            "requested_by": requested_by,
            "sku": sku,
            "branch_id": branch_id,
            "total_amount": total_amount,
            "reasons": approval_reasons,
        }
        sale_drafts_table().put_item(
            Item=sanitize_for_dynamo(draft_item),
            ConditionExpression="attribute_not_exists(sale_draft_id)",
        )
        approvals_table().put_item(
            Item=sanitize_for_dynamo(approval_item),
            ConditionExpression="attribute_not_exists(approval_id)",
        )
        touch_shift(shift.get("shift_id"), now)
        return {
            "status": "PENDING_APPROVAL",
            "approval_id": approval_id,
            "sale_draft_id": draft_id,
            "requested_discount": discount_pct,
            "total_amount": total_amount,
            "message": "Sale is blocked pending manager/admin discount approval",
        }

    sale = finalize_sale_transaction(draft=draft_data)
    return {"status": "COMPLETED", **sale}


def approve_discount(
    approval: dict[str, Any],
    *,
    approver: AuthUser,
    approved_discount: Decimal | None,
) -> dict[str, Any]:
    if approver.role not in ("MANAGER", "ADMIN"):
        raise ProblemException(403, "Forbidden", "Only MANAGER or ADMIN can approve discounts")
    if approval.get("status") != "PENDING_APPROVAL":
        raise ProblemException(
            409,
            "Approval already decided",
            f"Approval {approval.get('approval_id')} has status {approval.get('status')}",
        )
    draft = sale_drafts_table().get_item(
        Key={"sale_draft_id": approval["sale_draft_id"]}
    ).get("Item")
    if not draft:
        raise ProblemException(404, "Sale draft not found", "Draft for approval not found")
    if str(draft.get("requested_by")) == approver.user_id:
        raise ProblemException(403, "Forbidden", "Seller cannot approve own discount")

    new_discount = (
        _money(approved_discount)
        if approved_discount is not None
        else _money(approval.get("requested_discount", 0))
    )
    if new_discount < 0 or new_discount > 100:
        raise ProblemException(422, "Validation Error", "approved_discount must be 0..100")

    base_price = _money(draft.get("base_price", 0))
    quantity = int(draft.get("quantity", 1))
    price = (base_price * (Decimal("1") - new_discount / Decimal("100"))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    total = _money(price * quantity)
    payment_type = str(draft.get("payment_type", "CASH"))
    payments = list(draft.get("payments") or [])
    old_total = _money(draft.get("total_amount", total))

    # Пересчитываем платежи под новую итоговую сумму.
    if payment_type in ("CASH", "CARD"):
        payments = [{"type": payment_type.lower(), "amount": total}]
        actual_received = total
    elif payment_type == "MIXED":
        if old_total > 0:
            scaled_total = Decimal("0")
            new_payments = []
            for idx, p in enumerate(payments):
                if idx == len(payments) - 1:
                    amt = total - scaled_total
                else:
                    amt = _money(_money(p["amount"]) * total / old_total)
                    scaled_total += amt
                new_payments.append({"type": p["type"], "amount": amt})
            payments = new_payments
        actual_received = total
    elif payment_type == "BARTER":
        payments = [{"type": "barter", "amount": total}]
        actual_received = _money(draft.get("actual_received_amount", 0))
    elif payment_type == "HONEST_WORD":
        payments = [{"type": "debt", "amount": total}]
        actual_received = _money(draft.get("actual_received_amount", 0))
    else:  # PARTIAL
        pay_sum = sum((_money(p["amount"]) for p in payments), Decimal("0"))
        actual_received = min(pay_sum, total)
        payments = [
            {"type": p["type"], "amount": min(_money(p["amount"]), total)} for p in payments
        ]

    updated_draft = {
        **draft,
        "discount_pct": new_discount,
        "price": price,
        "total_amount": total,
        "payments": payments,
        "actual_received_amount": actual_received,
    }
    sale = finalize_sale_transaction(
        draft=updated_draft,
        approval=approval,
        approved_discount=new_discount,
        approver_id=approver.user_id,
    )
    sale["approved_discount"] = new_discount
    sale["discount_approved_by"] = approver.user_id
    return sale


def reject_discount(approval: dict[str, Any], *, approver: AuthUser, reason: str | None) -> dict[str, Any]:
    if approver.role not in ("MANAGER", "ADMIN"):
        raise ProblemException(403, "Forbidden", "Only MANAGER or ADMIN can reject discounts")
    if approval.get("status") != "PENDING_APPROVAL":
        raise ProblemException(409, "Approval already decided", "Approval is already decided")
    now = now_ms()
    try:
        approvals_table().update_item(
            Key={"approval_id": approval["approval_id"]},
            UpdateExpression=(
                "SET #status = :rejected, approver_id = :approver, decided_at = :ts, decision_reason = :reason"
            ),
            ConditionExpression = "#status = :pending",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={
                ":rejected": "REJECTED",
                ":pending": "PENDING_APPROVAL",
                ":approver": approver.user_id,
                ":ts": now,
                ":reason": reason or "",
            },
            ReturnValues="ALL_NEW",
        )
        sale_drafts_table().update_item(
            Key={"sale_draft_id": approval["sale_draft_id"]},
            UpdateExpression="SET #status = :rejected, decided_at = :ts",
            ExpressionAttributeNames={"#status": "status"},
            ExpressionAttributeValues={":rejected": "REJECTED", ":ts": now},
        )
    except ClientError as exc:
        if _is_conditional_failed(exc):
            raise ProblemException(409, "Approval already decided", "Approval is already decided") from exc
        raise
    updated = approvals_table().get_item(Key={"approval_id": approval["approval_id"]})["Item"]
    return normalize(updated)


def process_return(
    original: dict[str, Any],
    *,
    reason: str | None,
    defect: bool,
    refund_method: str | None,
    amount: Decimal | None,
    actor: AuthUser | None = None,
    shift_id: str | None = None,
) -> dict[str, Any]:
    """Возврат: старый SKU помечается, создаётся продажа с отрицательной суммой."""

    if original.get("is_return"):
        raise ProblemException(422, "Validation Error", "Cannot return a return record")
    if original.get("returned"):
        raise ProblemException(409, "Already returned", "This sale has already been returned")

    reason_text = (reason or "").strip()
    if not reason_text:
        raise ProblemException(422, "Validation Error", "Return reason/comment is required")
    sku = str(original.get("sku"))
    original_total = abs(_money(original.get("total_amount", 0)))
    refund_amount = _money(amount) if amount is not None else original_total
    if refund_amount <= 0 or refund_amount > original_total:
        raise ProblemException(422, "Validation Error", "Invalid refund amount")

    method = (refund_method or "cash").strip().lower()
    if method in ("нал", "наличные"):
        method = "cash"
    if method in ("безнал", "карта", "card"):
        method = "card"
    if method not in ("cash", "card"):
        raise ProblemException(422, "Validation Error", "refund_method must be cash or card")

    now = now_ms()
    sale_id = str(uuid4())
    user_lookup = _lookup_users([original.get("seller_1_id"), original.get("seller_2_id")])
    # Для возврата сохраняем продавцов исходной продажи (историческая денормализация).
    seller_1_id = original.get("seller_1_id")
    seller_1_name = original.get("seller_1_name")
    seller_2_id = original.get("seller_2_id")
    seller_2_name = original.get("seller_2_name")
    split_ratio = original.get("split_ratio") or ("50/50" if seller_2_id else "100/0")

    return_item: dict[str, Any] = {
        "sale_id": sale_id,
        "timestamp": now,
        "seller_1_id": seller_1_id,
        "seller_1_name": seller_1_name,
        "seller_2_id": seller_2_id,
        "seller_2_name": seller_2_name,
        "split_ratio": split_ratio,
        "total_amount": -refund_amount,
        "payments": [{"type": method, "amount": -refund_amount}],
        "sku": sku,
        "is_return": True,
        "return_comment": reason_text,
        "discount_approved_by": None,
        "original_sale_id": original.get("sale_id"),
        "refund_method": method,
        "refund_payment_method": method,
        "actual_received_amount": -refund_amount,
        "actual_received": -refund_amount,
        "payment_type": "REFUND",
        "defect": bool(defect),
        "shift_id": shift_id or original.get("shift_id"),
        "branch_id": original.get("branch_id"),
        "store_id": original.get("store_id") or original.get("branch_id"),
        "returned": False,
        "created_by": actor.user_id if actor else None,
    }

    new_status = "REQUIRES_REPRICING" if defect else "RETURNED"
    update_expr = (
        "SET #status = :status, was_returned = :was_returned, return_label = :label, "
        "return_comment = :reason, returned_at = :ts, requires_review = :review, "
        "defect = :defect, return_sale_id = :ret_sale, updated_at = :now_iso"
    )
    if defect:
        update_expr += ", price_requires_review = :true"

    transact_items: list[dict[str, Any]] = [
        {
            "Update": {
                "TableName": get_settings().products_table,
                "Key": {"sku": {"S": sku}},
                "UpdateExpression": update_expr,
                "ConditionExpression": "attribute_exists(sku) AND #status = :sold",
                "ExpressionAttributeNames": {"#status": "status"},
                "ExpressionAttributeValues": {
                    ":status": {"S": new_status},
                    ":sold": {"S": "SOLD"},
                    ":was_returned": {"BOOL": True},
                    ":label": {"S": "БЫЛ В ВОЗВРАТЕ"},
                    ":reason": {"S": reason_text},
                    ":ts": _ser(now),
                    ":review": {"BOOL": bool(defect)},
                    ":defect": {"BOOL": bool(defect)},
                    ":ret_sale": {"S": sale_id},
                    ":now_iso": {"S": now_iso()},
                    ":true": {"BOOL": True},
                },
            }
        },
        {
            "Put": {
                "TableName": get_settings().sales_table,
                "Item": _serialize_item(return_item),
                "ConditionExpression": "attribute_not_exists(sale_id)",
            }
        },
        {
            "Update": {
                "TableName": get_settings().sales_table,
                "Key": {
                    "sale_id": {"S": str(original["sale_id"])},
                    "timestamp": _ser(original["timestamp"]),
                },
                "UpdateExpression": "SET returned = :true, returned_at = :ts, returned_sale_id = :ret_sale",
                "ConditionExpression": "attribute_exists(sale_id) AND (attribute_not_exists(returned) OR returned = :false)",
                "ExpressionAttributeValues": {
                    ":true": {"BOOL": True},
                    ":false": {"BOOL": False},
                    ":ts": _ser(now),
                    ":ret_sale": {"S": sale_id},
                },
            }
        },
    ]

    try:
        get_dynamodb_client().transact_write_items(TransactItems=transact_items)
    except ClientError as exc:
        if _is_conditional_failed(exc):
            raise ProblemException(
                409,
                "Return could not be completed",
                "Product is not SOLD or the sale was already returned",
            ) from exc
        raise

    if shift_id:
        touch_shift(shift_id, now)
    return return_item
