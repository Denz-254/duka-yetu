"""M-Pesa payment routes for POS STK Push."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, Union
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_business, get_pos_user, require_feature
from app.models.business import Business
from app.models.mpesa_transaction import MpesaTransaction
from app.models.online_order import Notification, OnlineOrder
from app.models.product import Product
from app.models.sale import Sale
from app.models.sale_item import SaleItem
from app.models.user import User
from app.schemas.mpesa import StkPushRequest, StkPushResponse, StkStatusResponse
from app.schemas.sale import SaleItemResponse, SaleReceiptResponse
from app.services.kopokopo import (
    KopokopoError,
    fetch_payment,
    interpret_result,
    signature_is_valid,
)
from app.services.mpesa import (
    MpesaError,
    initiate_stk_push,
    mpesa_callback_url,
    normalize_phone,
    parse_stk_callback,
    resolve_business_credentials,
    seller_payment_destination,
    stk_account_reference,
)
from app.utils.receipt_generator import generate_receipt_html
from app.api.sales import generate_receipt_number

router = APIRouter()


def _money(value: Union[Decimal, float, int, str]) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _callback_url() -> str:
    try:
        return mpesa_callback_url()
    except MpesaError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


def _complete_sale_from_payment(
    db: Session,
    payment: MpesaTransaction,
    cashier: Optional[User] = None,
) -> Sale:
    if payment.sale_id:
        existing = db.query(Sale).filter(Sale.id == payment.sale_id).first()
        if existing:
            return existing

    cart = payment.cart_snapshot or {}
    items = cart.get("items") or []
    if not items:
        raise HTTPException(status_code=400, detail="Payment cart snapshot is empty")

    user_id = payment.user_id
    if cashier:
        user_id = cashier.id
    if not user_id:
        raise HTTPException(status_code=400, detail="Missing cashier for this payment")

    sale = Sale(
        business_id=payment.business_id,
        user_id=user_id,
        receipt_number=generate_receipt_number(),
        total_amount=_money(payment.amount),
        payment_method="MPESA",
        payment_status="PAID",
        mpesa_receipt_number=payment.mpesa_receipt_number,
        sale_date=datetime.utcnow(),
    )
    db.add(sale)
    db.flush()

    for item in items:
        product = db.query(Product).filter(
            Product.id == item["product_id"],
            Product.business_id == payment.business_id,
            Product.is_active == True,  # noqa: E712
        ).first()
        if not product:
            raise HTTPException(status_code=404, detail=f"Product {item.get('name')} no longer available")
        qty = int(item["quantity"])
        if product.stock_quantity < qty:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient stock for {product.name} after payment. Contact support.",
            )
        unit_price = _money(item["unit_price"])
        subtotal = _money(item["subtotal"])
        db.add(
            SaleItem(
                sale_id=sale.id,
                product_id=product.id,
                quantity=qty,
                unit_price=unit_price,
                subtotal=subtotal,
            )
        )
        product.stock_quantity -= qty

    payment.sale_id = sale.id
    payment.status = "COMPLETED"
    payment.completed_at = datetime.utcnow()
    db.commit()
    db.refresh(sale)
    return sale


def _sale_receipt_response(db: Session, sale: Sale, cashier: User) -> SaleReceiptResponse:
    sale_items = db.query(SaleItem).filter(SaleItem.sale_id == sale.id).all()
    response_items = [
        SaleItemResponse(
            id=str(item.id),
            product_id=str(item.product_id),
            product_name=item.product.name,
            sku=item.product.sku,
            quantity=item.quantity,
            unit_price=item.unit_price,
            subtotal=item.subtotal,
        )
        for item in sale_items
    ]
    return SaleReceiptResponse(
        id=str(sale.id),
        receipt_number=sale.receipt_number,
        cashier_name=cashier.name if cashier else "Unknown",
        cashier_id=str(sale.user_id),
        items=response_items,
        total_amount=sale.total_amount,
        payment_method=sale.payment_method,
        payment_status=sale.payment_status,
        sale_date=sale.sale_date,
        receipt_html=generate_receipt_html(sale, db),
    )


@router.get("/mpesa/mode")
def mpesa_collection_mode(
    business: Business = Depends(get_current_business),
    current_user: User = Depends(get_pos_user),
    _access: Business = Depends(require_feature("pos")),
):
    """Tell the POS whether this shop can send a direct Daraja STK push."""
    destination = seller_payment_destination(business.settings or {}, business.phone or "")
    payment_settings = (business.settings or {}).get("payment") or {}
    try:
        credentials = resolve_business_credentials(business.settings or {})
        mpesa_callback_url()
        stk = destination["mpesa_enabled"]
        configuration_error = None if stk else "M-Pesa is turned off for this business."
    except MpesaError as exc:
        credentials = None
        stk = False
        configuration_error = str(exc)
    return {
        "account_type": destination["account_type"],
        "send_money_phone": destination["send_money_phone"],
        "shortcode": destination["shortcode"],
        "account_number": destination["account_number"],
        "configured": destination["configured"],
        "stk_available": stk,
        "collection_mode": "daraja" if stk else "manual",
        "sandbox": credentials["environment"] != "production" if credentials else (
            payment_settings.get("mpesa_environment", "sandbox") != "production"
        ),
        "mpesa_enabled": destination["mpesa_enabled"],
        "configuration_error": configuration_error,
    }


@router.post("/mpesa/stk-push", response_model=StkPushResponse, status_code=201)
async def stk_push(
    payload: StkPushRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_pos_user),
    business: Business = Depends(get_current_business),
    _access: Business = Depends(require_feature("pos")),
):
    """Send a Daraja STK request to this business's own Paybill or Till."""
    if not seller_payment_destination(business.settings or {}, business.phone or "")["mpesa_enabled"]:
        raise HTTPException(status_code=400, detail="M-Pesa is turned off for this business.")
    try:
        credentials = resolve_business_credentials(business.settings or {})
    except MpesaError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    callback_url = _callback_url()

    items_snapshot = []
    total = Decimal("0.00")
    for item in payload.items:
        product = db.query(Product).filter(
            Product.id == item.product_id,
            Product.business_id == business.id,
            Product.is_active == True,  # noqa: E712
        ).first()
        if not product:
            raise HTTPException(status_code=404, detail="A product in the cart was not found")
        if product.stock_quantity < item.quantity:
            raise HTTPException(
                status_code=400,
                detail=f"Insufficient stock for {product.name}. Available: {product.stock_quantity}",
            )
        unit_price = _money(product.selling_price)
        subtotal = _money(unit_price * item.quantity)
        total += subtotal
        items_snapshot.append({
            "product_id": str(product.id),
            "name": product.name,
            "quantity": item.quantity,
            "unit_price": str(unit_price),
            "subtotal": str(subtotal),
        })

    if total != total.to_integral_value():
        raise HTTPException(
            status_code=400,
            detail="Daraja STK Push supports whole-KES amounts. Adjust the cart total before charging.",
        )
    if total < 1:
        raise HTTPException(status_code=400, detail="M-Pesa STK amount must be at least KES 1.")

    payment = MpesaTransaction(
        business_id=business.id,
        user_id=current_user.id,
        phone_number=payload.phone_number,
        amount=total,
        account_reference="POS",
        description="POS Payment",
        status="PENDING",
        source="POS",
        cart_snapshot={"items": items_snapshot, "provider": "DARAJA"},
        callback_payload={},
    )
    db.add(payment)
    db.commit()
    db.refresh(payment)

    try:
        payment_settings = (business.settings or {}).get("payment") or {}
        result = await initiate_stk_push(
            credentials=credentials,
            phone_number=payload.phone_number,
            amount=int(total),
            account_reference=stk_account_reference(
                credentials,
                payment_settings,
                str(payment.id).replace("-", ""),
            ),
            transaction_desc="POS Payment",
            callback_url=callback_url,
        )
    except MpesaError as exc:
        payment.result_desc = str(exc)
        uncertain = bool((exc.details or {}).get("payment_status_uncertain"))
        if not uncertain:
            payment.status = "FAILED"
            payment.completed_at = datetime.utcnow()
        db.commit()
        if not uncertain:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return StkPushResponse(
            payment_id=str(payment.id),
            checkout_request_id=None,
            merchant_request_id=None,
            phone_number=payment.phone_number,
            amount=payment.amount,
            status=payment.status,
            customer_message=str(exc),
        )

    payment.checkout_request_id = result.get("checkout_request_id")
    payment.merchant_request_id = result.get("merchant_request_id")
    payment.phone_number = result["phone_number"]
    payment.result_desc = result.get("customer_message")
    db.commit()
    db.refresh(payment)

    message = "M-Pesa prompt sent. Ask the customer to enter their PIN."
    return StkPushResponse(
        payment_id=str(payment.id),
        checkout_request_id=payment.checkout_request_id,
        merchant_request_id=None,
        phone_number=payment.phone_number,
        amount=payment.amount,
        status=payment.status,
        customer_message=message,
    )


@router.get("/mpesa/{payment_id}", response_model=StkStatusResponse)
async def stk_status(
    payment_id: UUID,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_pos_user),
    _access: Business = Depends(require_feature("pos")),
):
    payment = db.query(MpesaTransaction).filter(
        MpesaTransaction.id == payment_id,
        MpesaTransaction.business_id == current_user.business_id,
    ).first()
    if not payment:
        raise HTTPException(status_code=404, detail="Payment not found")

    if payment.status == "PENDING":
        location = (payment.cart_snapshot or {}).get("kopokopo_location")
        if location:
            try:
                result = interpret_result(await fetch_payment(location))
            except KopokopoError as exc:
                result = {"state": "pending", "message": str(exc), "receipt": None, "phone": None}
            if result["state"] == "success":
                if result.get("receipt"):
                    payment.mpesa_receipt_number = str(result["receipt"])[:50]
                if result.get("phone"):
                    payment.phone_number = str(result["phone"])[:20]
                payment.result_desc = result["message"]
                try:
                    _complete_sale_from_payment(db, payment, current_user)
                except Exception as exc:  # noqa: BLE001
                    payment.status = "FAILED"
                    payment.result_desc = f"Paid but the sale could not be saved: {exc}"
                    payment.completed_at = datetime.utcnow()
                    db.commit()
            elif result["state"] == "failed":
                payment.status = "FAILED"
                payment.result_desc = result["message"]
                payment.completed_at = datetime.utcnow()
                db.commit()
            db.refresh(payment)

    sale_response = None
    if payment.status == "COMPLETED" and payment.sale_id:
        sale = db.query(Sale).filter(Sale.id == payment.sale_id).first()
        if sale:
            sale_response = _sale_receipt_response(db, sale, current_user)

    return StkStatusResponse(
        payment_id=str(payment.id),
        status=payment.status,
        phone_number=payment.phone_number,
        amount=payment.amount,
        result_desc=payment.result_desc,
        mpesa_receipt_number=payment.mpesa_receipt_number,
        sale=sale_response,
        created_at=payment.created_at,
        completed_at=payment.completed_at,
    )


@router.post("/kopokopo/callback")
async def kopokopo_callback(request: Request, db: Session = Depends(get_db)):
    """KopoKopo posts the STK result here. Sandbox tests can also poll instead."""
    raw = await request.body()
    signature = request.headers.get("x-kopokopo-signature", "")
    if signature and not signature_is_valid(raw, signature):
        raise HTTPException(status_code=401, detail="Invalid KopoKopo signature")
    try:
        body = json.loads(raw.decode() or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc

    result = interpret_result(body if isinstance(body, dict) else {})
    data = body.get("data") if isinstance(body, dict) else {}
    attributes = (data or {}).get("attributes") or {}
    metadata = attributes.get("metadata") or {}
    reference = str(metadata.get("reference") or "")
    payment = None
    if reference:
        try:
            payment = db.query(MpesaTransaction).filter(MpesaTransaction.id == UUID(reference)).first()
        except ValueError:
            payment = None
    if not payment or payment.status in {"COMPLETED", "FAILED"}:
        return {"status": "accepted"}

    payment.callback_payload = body
    if result["state"] == "success":
        if result.get("receipt"):
            payment.mpesa_receipt_number = str(result["receipt"])[:50]
        try:
            _complete_sale_from_payment(db, payment)
        except Exception as exc:  # noqa: BLE001
            payment.status = "FAILED"
            payment.result_desc = f"Paid but the sale could not be saved: {exc}"
            payment.completed_at = datetime.utcnow()
            db.commit()
    elif result["state"] == "failed":
        payment.status = "FAILED"
        payment.result_desc = result["message"]
        payment.completed_at = datetime.utcnow()
        db.commit()
    return {"status": "accepted"}


@router.post("/stk/callback")
@router.post("/mpesa/callback", include_in_schema=False)
async def daraja_stk_callback(request: Request, db: Session = Depends(get_db)):
    """Public Safaricom Daraja STK callback (no JWT)."""
    body = await request.json()
    parsed = parse_stk_callback(body)

    checkout_id = parsed.get("checkout_request_id")
    if not checkout_id:
        return {"ResultCode": 0, "ResultDesc": "Accepted"}

    payment = db.query(MpesaTransaction).filter(
        MpesaTransaction.checkout_request_id == checkout_id
    ).first()
    if not payment:
        return {"ResultCode": 0, "ResultDesc": "Accepted"}

    # Idempotent: already finalized
    if payment.status in {"COMPLETED", "FAILED"}:
        return {"ResultCode": 0, "ResultDesc": "Accepted"}

    payment.callback_payload = parsed.get("raw") or body
    payment.result_code = parsed.get("result_code")
    payment.result_desc = parsed.get("result_desc")
    payment.merchant_request_id = parsed.get("merchant_request_id") or payment.merchant_request_id

    if parsed.get("success"):
        try:
            callback_amount = _money(parsed.get("amount"))
            callback_phone = normalize_phone(str(parsed.get("phone_number") or ""))
            expected_phone = normalize_phone(payment.phone_number)
        except (MpesaError, ValueError, ArithmeticError):
            callback_amount = None
            callback_phone = None
            expected_phone = None
        if (
            callback_amount != _money(payment.amount)
            or not parsed.get("mpesa_receipt_number")
            or callback_phone != expected_phone
        ):
            payment.status = "FAILED"
            payment.completed_at = datetime.utcnow()
            payment.result_desc = (
                "Payment callback details did not match the requested amount and phone. "
                "Verify the transaction in Daraja before fulfilling it."
            )
            if payment.source == "MARKETPLACE":
                order_id = (payment.cart_snapshot or {}).get("order_id")
                if order_id:
                    order = db.query(OnlineOrder).filter(OnlineOrder.id == order_id).first()
                    if order and order.payment_status == "PENDING":
                        order.payment_status = "FAILED"
            db.commit()
            return {"ResultCode": 0, "ResultDesc": "Accepted"}
        if parsed.get("mpesa_receipt_number"):
            payment.mpesa_receipt_number = str(parsed["mpesa_receipt_number"])
        if parsed.get("phone_number"):
            payment.phone_number = str(parsed["phone_number"])
        try:
            if payment.source == "MARKETPLACE":
                order = _complete_marketplace_order(db, payment)
                try:
                    from app.services.email import send_order_paid_emails
                    business = db.query(Business).filter(Business.id == order.business_id).first()
                    await send_order_paid_emails(order, business)
                except Exception:  # noqa: BLE001
                    pass
            elif payment.source == "SUBSCRIPTION":
                from app.api.subscription import activate_subscription_from_payment
                activate_subscription_from_payment(db, payment)
            elif payment.source == "FEATURE":
                _complete_feature_product(db, payment)
            else:
                _complete_sale_from_payment(db, payment)
        except Exception as exc:  # noqa: BLE001
            payment.status = "FAILED"
            payment.result_desc = f"Paid but fulfillment failed: {exc}"
            payment.completed_at = datetime.utcnow()
            db.commit()
    else:
        payment.status = "FAILED"
        payment.completed_at = datetime.utcnow()
        if payment.source == "MARKETPLACE":
            order_id = (payment.cart_snapshot or {}).get("order_id")
            if order_id:
                order = db.query(OnlineOrder).filter(OnlineOrder.id == order_id).first()
                if order and order.payment_status == "PENDING":
                    order.payment_status = "FAILED"
        db.commit()

    return {"ResultCode": 0, "ResultDesc": "Accepted"}


def _complete_feature_product(db: Session, payment: MpesaTransaction) -> Product:
    """Activate featured placement after M-Pesa feature fee is paid."""
    from datetime import timedelta

    snap = payment.cart_snapshot or {}
    product_id = snap.get("product_id")
    days = int(snap.get("days") or settings.FEATURE_PRODUCT_DAYS)
    badge = (snap.get("badge_text") or "Featured")[:50]
    if not product_id:
        raise HTTPException(status_code=400, detail="Missing product for featured payment")

    product = db.query(Product).filter(Product.id == product_id).first()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found for featured payment")

    product.is_featured = True
    product.featured_until = datetime.utcnow() + timedelta(days=days)
    product.featured_badge = badge
    payment.status = "COMPLETED"
    payment.completed_at = datetime.utcnow()
    db.commit()
    db.refresh(product)
    return product


def _complete_marketplace_order(db: Session, payment: MpesaTransaction) -> OnlineOrder:
    order_id = (payment.cart_snapshot or {}).get("order_id")
    if not order_id:
        raise HTTPException(status_code=400, detail="Missing marketplace order reference")

    order = db.query(OnlineOrder).filter(OnlineOrder.id == order_id).first()
    if not order:
        raise HTTPException(status_code=404, detail="Online order not found")

    if order.payment_status == "PAID":
        payment.status = "COMPLETED"
        payment.completed_at = datetime.utcnow()
        db.commit()
        return order

    for item in order.items or []:
        product = db.query(Product).filter(
            Product.id == item["product_id"],
            Product.business_id == order.business_id,
        ).first()
        if not product:
            raise HTTPException(status_code=404, detail=f"Product {item.get('name')} missing")
        qty = int(item["quantity"])
        if product.stock_quantity < qty:
            raise HTTPException(status_code=400, detail=f"Insufficient stock for {product.name}")
        product.stock_quantity -= qty

    order.payment_status = "PAID"
    order.commission_status = "OWED" if order.commission_amount > 0 else "NOT_DUE"
    order.fulfillment_status = "PROCESSING"
    order.paid_at = datetime.utcnow()
    order.mpesa_receipt_number = payment.mpesa_receipt_number
    order.mpesa_checkout_request_id = payment.checkout_request_id

    payment.status = "COMPLETED"
    payment.completed_at = datetime.utcnow()

    business = db.query(Business).filter(Business.id == order.business_id).first()
    business_name = business.name if business else "Seller"

    db.add(
        Notification(
            audience="BUSINESS",
            business_id=order.business_id,
            title="New online order paid",
            message=f"Order {order.order_number} paid via M-Pesa. Prepare for delivery.",
            type="ORDER",
            data={"order_id": str(order.id), "order_number": order.order_number},
            is_read=0,
        )
    )
    db.add(
        Notification(
            audience="SUPER_ADMIN",
            business_id=order.business_id,
            title="Marketplace commission outstanding",
            message=(
                f"Order {order.order_number} from {business_name}: "
                f"KES {order.total_amount} paid directly to the seller; "
                f"commission owed KES {order.commission_amount}"
            ),
            type="COMMISSION",
            data={
                "order_id": str(order.id),
                "order_number": order.order_number,
                "commission_amount": str(order.commission_amount),
                "commission_status": order.commission_status,
                "total_amount": str(order.total_amount),
            },
            is_read=0,
        )
    )
    db.commit()
    db.refresh(order)
    return order
