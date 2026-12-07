"""Safaricom Daraja M-Pesa STK Push helpers (sandbox + production)."""

from __future__ import annotations

import base64
import ipaddress
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings


class MpesaError(Exception):
    """Raised when a Daraja API call fails."""

    def __init__(self, message: str, details: Optional[Any] = None):
        super().__init__(message)
        self.details = details


BUSINESS_DARAJA_SECRET_KEYS = (
    "mpesa_consumer_key",
    "mpesa_consumer_secret",
    "mpesa_passkey",
)


def _business_credential_cipher() -> Fernet:
    key = (settings.MPESA_CREDENTIALS_ENCRYPTION_KEY or "").strip()
    if not key:
        raise MpesaError(
            "Business M-Pesa credential encryption is not configured. Contact support."
        )
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise MpesaError(
            "Business M-Pesa credential encryption key is invalid. Contact support."
        ) from exc


def encrypt_business_credential(value: str) -> str:
    """Encrypt a business Daraja secret before it is stored in settings."""
    encrypted = _business_credential_cipher().encrypt(value.encode("utf-8")).decode("ascii")
    return f"fernet:v1:{encrypted}"


def decrypt_business_credential(value: str) -> str:
    """Decrypt a business Daraja secret stored in settings."""
    prefix = "fernet:v1:"
    if not value.startswith(prefix):
        raise MpesaError(
            "Saved business M-Pesa credentials are not encrypted. Re-enter them in Payment Settings."
        )
    try:
        return _business_credential_cipher().decrypt(value[len(prefix):].encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeEncodeError, UnicodeDecodeError) as exc:
        raise MpesaError(
            "Could not decrypt saved business M-Pesa credentials. Verify the encryption key."
        ) from exc


def resolve_business_credentials(business_settings: dict) -> dict:
    """Resolve and decrypt Daraja credentials for one business."""
    payment = (business_settings or {}).get("payment") or {}
    account_type = str(payment.get("mpesa_account_type") or "").strip().lower()
    shortcode = re.sub(r"\D", "", str(payment.get("mpesa_shortcode") or ""))
    environment = str(payment.get("mpesa_environment") or "sandbox").strip().lower()
    missing = [
        name
        for name, value in (
            ("consumer key", payment.get("mpesa_consumer_key")),
            ("consumer secret", payment.get("mpesa_consumer_secret")),
            ("Lipa Na M-Pesa Online passkey", payment.get("mpesa_passkey")),
            ("Paybill or Till shortcode", shortcode),
        )
        if not value
    ]
    if missing:
        raise MpesaError(
            "Complete the business Daraja setup in Payment Settings: " + ", ".join(missing) + "."
        )
    if account_type not in {"paybill", "till"}:
        raise MpesaError("Daraja STK Push requires a Paybill or Till account.")
    if not re.fullmatch(r"\d{5,8}", shortcode):
        raise MpesaError("Enter a valid 5 to 8 digit Paybill or Till shortcode.")
    if environment not in {"sandbox", "production"}:
        raise MpesaError("Daraja environment must be sandbox or production.")

    store_number = re.sub(r"\D", "", str(settings.MPESA_STORE_NUMBER or ""))
    if account_type == "till" and environment == "production":
        if not store_number:
            raise MpesaError(
                "Till STK Push in production requires MPESA_STORE_NUMBER on the server "
                "(the Store / Head Office shortcode from the Daraja portal)."
            )
        if not re.fullmatch(r"\d{5,8}", store_number):
            raise MpesaError("MPESA_STORE_NUMBER must be a valid 5 to 8 digit Store number.")

    # Paybill and sandbox Till use the merchant shortcode for BusinessShortCode; production Till uses the store number.
    business_shortcode = (
        store_number if account_type == "till" and environment == "production" else shortcode
    )

    return {
        "consumer_key": decrypt_business_credential(payment["mpesa_consumer_key"]),
        "consumer_secret": decrypt_business_credential(payment["mpesa_consumer_secret"]),
        "passkey": decrypt_business_credential(payment["mpesa_passkey"]),
        "shortcode": shortcode,
        "store_number": business_shortcode,
        "account_type": account_type,
        "environment": environment,
    }


def mpesa_callback_url() -> str:
    """Return a public HTTPS callback base URL suitable for Safaricom."""
    base = (settings.MPESA_CALLBACK_BASE_URL or settings.API_BASE_URL or "").strip().rstrip("/")
    parsed = urlparse(base)
    hostname = parsed.hostname or ""
    try:
        address = ipaddress.ip_address(hostname)
        is_public_host = address.is_global
    except ValueError:
        is_public_host = bool(hostname and "." in hostname and not hostname.endswith(".local"))
    if parsed.scheme != "https" or not parsed.netloc or not is_public_host:
        raise MpesaError(
            "Set MPESA_CALLBACK_BASE_URL to the application's public HTTPS URL so Safaricom can reach payment callbacks."
        )
    # Safaricom Go Live rejects callback URLs that contain "mpesa" in the path.
    return f"{base}/api/v1/payments/stk/callback"


def normalize_phone(phone: str) -> str:
    """Normalize Kenyan phone numbers to 2547XXXXXXXX."""
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("0") and len(digits) == 10:
        digits = "254" + digits[1:]
    elif digits.startswith("7") and len(digits) == 9:
        digits = "254" + digits
    elif digits.startswith("254") and len(digits) == 12:
        pass
    else:
        raise MpesaError("Enter a valid Kenyan phone number, e.g. 07XXXXXXXX or 2547XXXXXXXX")
    if not digits.startswith("2547") and not digits.startswith("2541"):
        raise MpesaError("M-Pesa phone number must be a Safaricom number (07... or 01...)")
    return digits


def display_phone(phone: str) -> str:
    """Show a Kenyan number as 07XXXXXXXX when possible."""
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("254") and len(digits) == 12:
        return "0" + digits[3:]
    if digits.startswith("0") and len(digits) == 10:
        return digits
    if digits.startswith("7") and len(digits) == 9:
        return "0" + digits
    return (phone or "").strip()


def seller_payment_destination(business_settings: dict, business_phone: str = "") -> dict:
    """
    Where a shop's customers send money.

    This is also the safe manual-payment fallback when a shop has not enabled
    Daraja STK Push.
    """
    payment = (business_settings or {}).get("payment") or {}
    account_type = str(payment.get("mpesa_account_type") or "paybill").strip().lower()
    if account_type not in {"paybill", "till", "send_money"}:
        account_type = "paybill"

    shortcode = re.sub(r"\D", "", str(payment.get("mpesa_shortcode") or ""))
    account_number = re.sub(r"\s+", "", str(payment.get("mpesa_account_number") or ""))[:20]
    send_phone = display_phone(payment.get("mpesa_send_money_phone") or business_phone or "")

    if account_type == "send_money":
        configured = bool(re.sub(r"\D", "", send_phone))
    else:
        configured = bool(re.fullmatch(r"\d{5,8}", shortcode))

    return {
        "account_type": account_type,
        "shortcode": shortcode,
        "account_number": account_number,
        "send_money_phone": send_phone,
        "configured": configured,
        "stk_available": False,
        "collection_mode": "manual",
        "mpesa_enabled": payment.get("mpesa_enabled", True) is not False,
    }


def build_payment_instructions(destination: dict, amount, reference: str) -> dict:
    """Customer-facing steps for paying a seller directly."""
    if destination.get("mpesa_enabled") is False:
        raise MpesaError("M-Pesa is turned off for this shop")
    if not destination.get("configured"):
        raise MpesaError(
            "This shop has not set up M-Pesa. Add a Paybill, Till, or Send Money "
            "number in Payment Settings. A Daraja account is not required."
        )

    reference = re.sub(r"\s+", "", str(reference or "DUKA"))[:20] or "DUKA"
    amount_label = f"KES {amount}"
    account_type = destination["account_type"]

    if account_type == "paybill":
        account = destination["account_number"] or reference
        steps = [
            "Open the M-Pesa menu",
            "Choose Lipa na M-Pesa, then Pay Bill",
            f"Business number: {destination['shortcode']}",
            f"Account number: {account}",
            f"Amount: {amount_label}",
            "Enter the M-Pesa PIN and send",
            "The shop marks the order paid after the M-Pesa message arrives",
        ]
        title = "Paybill"
        phone = ""
        till = ""
        paybill = destination["shortcode"]
    elif account_type == "till":
        account = ""
        steps = [
            "Open the M-Pesa menu",
            "Choose Lipa na M-Pesa, then Buy Goods and Services",
            f"Till number: {destination['shortcode']}",
            f"Amount: {amount_label}",
            "Enter the M-Pesa PIN and send",
            "The shop marks the order paid after the M-Pesa message arrives",
        ]
        title = "Till number"
        phone = ""
        till = destination["shortcode"]
        paybill = ""
    else:
        account = ""
        phone = destination["send_money_phone"]
        steps = [
            "Open the M-Pesa menu",
            "Choose Send Money",
            f"Phone number: {phone}",
            f"Amount: {amount_label}",
            "Enter the M-Pesa PIN and send",
            "Wait for the M-Pesa SMS. The shop then marks this payment as paid",
        ]
        title = "Send Money"
        till = ""
        paybill = ""

    return {
        "account_type": account_type,
        "title": title,
        "steps": steps,
        "paybill": paybill,
        "till": till,
        "account_number": account,
        "send_money_phone": phone,
        "amount_label": amount_label,
        "reference": reference,
        "customer_message": steps[0] + ". " + " ".join(steps[1:5]),
        "confirmation": "manual",
    }


def stk_account_reference(
    credentials: dict,
    payment_settings: Optional[dict],
    fallback: str,
) -> str:
    """
    AccountReference sent to Daraja (max 12 chars).

    Paybill merchants usually need their account number here; Till can use any short ref.
    """
    payment_settings = payment_settings or {}
    account_type = str(credentials.get("account_type") or "").strip().lower()
    if account_type == "paybill":
        ref = str(payment_settings.get("mpesa_account_number") or fallback or "DUKA")
    else:
        ref = str(fallback or "DUKA")
    ref = re.sub(r"\s+", "", ref)[:12]
    return ref or "DukaYetu"


def platform_mpesa_configured() -> bool:
    """True when platform billing STK (subscriptions / featured fees) can run."""
    return bool(
        (settings.PLATFORM_MPESA_CONSUMER_KEY or "").strip()
        and (settings.PLATFORM_MPESA_CONSUMER_SECRET or "").strip()
        and (settings.PLATFORM_MPESA_PASSKEY or "").strip()
        and (settings.PLATFORM_MPESA_SHORTCODE or "").strip()
    )


def resolve_platform_credentials() -> dict:
    """Duka Yetu platform Daraja credentials (subscription / featured fees only)."""
    consumer_key = (settings.PLATFORM_MPESA_CONSUMER_KEY or "").strip()
    consumer_secret = (settings.PLATFORM_MPESA_CONSUMER_SECRET or "").strip()
    passkey = (settings.PLATFORM_MPESA_PASSKEY or "").strip()
    shortcode = re.sub(r"\D", "", str(settings.PLATFORM_MPESA_SHORTCODE or ""))
    missing = [
        name
        for name, value in [
            ("consumer key", consumer_key),
            ("consumer secret", consumer_secret),
            ("passkey", passkey),
            ("shortcode", shortcode),
        ]
        if not value
    ]
    if missing:
        raise MpesaError(
            "Platform M-Pesa is not configured. Set PLATFORM_MPESA_* "
            "(or legacy MPESA_* env vars) for: "
            + ", ".join(missing)
            + ". Shop sales use Payment Settings, not these variables."
        )
    if not re.fullmatch(r"\d{5,8}", shortcode):
        raise MpesaError("PLATFORM_MPESA_SHORTCODE must be a 5 to 8 digit paybill number.")
    environment = str(settings.PLATFORM_MPESA_ENVIRONMENT or "sandbox").strip().lower()
    if environment not in {"sandbox", "production"}:
        raise MpesaError("PLATFORM_MPESA_ENVIRONMENT must be sandbox or production.")
    return {
        "consumer_key": consumer_key,
        "consumer_secret": consumer_secret,
        "passkey": passkey,
        "shortcode": shortcode,
        "account_type": "paybill",
        "environment": environment,
    }


def _base_url(environment: str) -> str:
    if environment == "production":
        return "https://api.safaricom.co.ke"
    return "https://sandbox.safaricom.co.ke"


async def get_access_token(consumer_key: str, consumer_secret: str, environment: str) -> str:
    url = f"{_base_url(environment)}/oauth/v1/generate?grant_type=client_credentials"
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(url, auth=(consumer_key, consumer_secret))
    except httpx.RequestError as exc:
        raise MpesaError("Could not connect to Safaricom Daraja.") from exc
    if response.status_code != 200:
        raise MpesaError("Failed to authenticate with Safaricom Daraja", response.text)
    token = response.json().get("access_token")
    if not token:
        raise MpesaError("Daraja access token missing from response", response.json())
    return token


def _password(shortcode: str, passkey: str, timestamp: str) -> str:
    raw = f"{shortcode}{passkey}{timestamp}".encode("utf-8")
    return base64.b64encode(raw).decode("utf-8")


async def initiate_stk_push(
    *,
    credentials: dict,
    phone_number: str,
    amount: int,
    account_reference: str,
    transaction_desc: str,
    callback_url: str,
) -> dict:
    """Initiate a Lipa Na M-Pesa Online STK Push."""
    if amount < 1:
        raise MpesaError("Amount must be at least KES 1")

    phone = normalize_phone(phone_number)
    nairobi_time = datetime.now(timezone(timedelta(hours=3)))
    timestamp = nairobi_time.strftime("%Y%m%d%H%M%S")
    business_shortcode = credentials.get("store_number") or credentials["shortcode"]
    password = _password(business_shortcode, credentials["passkey"], timestamp)
    transaction_type = (
        "CustomerBuyGoodsOnline"
        if credentials["account_type"] == "till"
        else "CustomerPayBillOnline"
    )

    token = await get_access_token(
        credentials["consumer_key"],
        credentials["consumer_secret"],
        credentials["environment"],
    )

    payload = {
        "BusinessShortCode": business_shortcode,
        "Password": password,
        "Timestamp": timestamp,
        "TransactionType": transaction_type,
        "Amount": amount,
        "PartyA": phone,
        "PartyB": credentials["shortcode"],
        "PhoneNumber": phone,
        "CallBackURL": callback_url,
        "AccountReference": (account_reference or "DukaYetu")[:12],
        "TransactionDesc": (transaction_desc or "Payment")[:13],
    }

    url = f"{_base_url(credentials['environment'])}/mpesa/stkpush/v1/processrequest"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

    try:
        async with httpx.AsyncClient(timeout=45.0) as client:
            response = await client.post(url, json=payload, headers=headers)
    except httpx.RequestError as exc:
        raise MpesaError(
            "The connection to Safaricom was interrupted while sending the request. "
            "Check the customer's phone and Daraja before retrying.",
            {"payment_status_uncertain": True},
        ) from exc

    try:
        data = response.json() if response.content else {}
    except ValueError as exc:
        raise MpesaError(
            "Safaricom returned an unreadable STK Push response.",
            {"payment_status_uncertain": True, "response": response.text[:400]},
        ) from exc
    if not isinstance(data, dict):
        raise MpesaError(
            "Safaricom returned an unreadable STK Push response.",
            {"payment_status_uncertain": True},
        )
    if response.status_code != 200 or str(data.get("ResponseCode", "")) not in {"0", "00"}:
        message = data.get("errorMessage") or data.get("ResponseDescription") or "STK Push failed"
        raise MpesaError(message, data)
    if not data.get("CheckoutRequestID"):
        raise MpesaError(
            "Safaricom accepted the request without a checkout reference. "
            "Check the customer's phone and Daraja before retrying.",
            {"payment_status_uncertain": True},
        )

    return {
        "merchant_request_id": data.get("MerchantRequestID"),
        "checkout_request_id": data.get("CheckoutRequestID"),
        "response_code": data.get("ResponseCode"),
        "response_description": data.get("ResponseDescription"),
        "customer_message": data.get("CustomerMessage"),
        "phone_number": phone,
        "raw": data,
    }


def parse_stk_callback(body: dict) -> dict:
    """Normalize Safaricom STK callback payload."""
    callback = ((body or {}).get("Body") or {}).get("stkCallback") or {}
    result_code = callback.get("ResultCode")
    metadata_items = ((callback.get("CallbackMetadata") or {}).get("Item") or [])
    metadata = {
        item.get("Name"): item.get("Value")
        for item in metadata_items
        if item.get("Name")
    }
    return {
        "merchant_request_id": callback.get("MerchantRequestID"),
        "checkout_request_id": callback.get("CheckoutRequestID"),
        "result_code": result_code,
        "result_desc": callback.get("ResultDesc"),
        "amount": metadata.get("Amount"),
        "mpesa_receipt_number": metadata.get("MpesaReceiptNumber"),
        "transaction_date": metadata.get("TransactionDate"),
        "phone_number": metadata.get("PhoneNumber"),
        "success": result_code == 0,
        "raw": body,
    }
