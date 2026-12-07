import asyncio

import pytest
from cryptography.fernet import Fernet

from app.api.resources import _merge_payment_settings, _public_settings
from app.core.config import settings
from app.services.mpesa import (
    MpesaError,
    build_payment_instructions,
    decrypt_business_credential,
    encrypt_business_credential,
    initiate_stk_push,
    mpesa_callback_url,
    normalize_phone,
    parse_stk_callback,
    resolve_business_credentials,
    resolve_platform_credentials,
    seller_payment_destination,
    stk_account_reference,
)


def test_normalize_phone_local_format():
    assert normalize_phone("0712345678") == "254712345678"


def test_normalize_phone_international():
    assert normalize_phone("+254712345678") == "254712345678"


def test_normalize_phone_rejects_invalid():
    with pytest.raises(MpesaError):
        normalize_phone("12345")


def test_seller_paybill_does_not_use_daraja_keys():
    destination = seller_payment_destination({
        "payment": {
            "mpesa_consumer_key": "old-business-key",
            "mpesa_passkey": "business-passkey",
            "mpesa_account_type": "paybill",
            "mpesa_shortcode": "400200",
            "mpesa_account_number": "SHOP",
        }
    })
    instructions = build_payment_instructions(destination, "1500.00", "ORD123")

    assert destination["configured"] is True
    assert "passkey" not in destination
    assert instructions["paybill"] == "400200"
    assert instructions["account_number"] == "SHOP"
    assert any("400200" in step for step in instructions["steps"])


def test_send_money_instructions_wait_for_message():
    destination = seller_payment_destination({
        "payment": {
            "mpesa_account_type": "send_money",
            "mpesa_send_money_phone": "0712345678",
        }
    })
    instructions = build_payment_instructions(destination, "80.00", "ORD9")

    assert destination["send_money_phone"] == "0712345678"
    assert instructions["confirmation"] == "manual"
    assert any("SMS" in step for step in instructions["steps"])


def test_unconfigured_till_cannot_collect():
    destination = seller_payment_destination({
        "payment": {"mpesa_account_type": "till", "mpesa_shortcode": ""}
    })
    assert destination["configured"] is False
    with pytest.raises(MpesaError, match="Daraja account is not required"):
        build_payment_instructions(destination, "10.00", "ORD1")


def test_platform_credentials_stay_in_environment(monkeypatch):
    monkeypatch.setattr(settings, "PLATFORM_MPESA_CONSUMER_KEY", "platform-key")
    monkeypatch.setattr(settings, "PLATFORM_MPESA_CONSUMER_SECRET", "platform-secret")
    monkeypatch.setattr(settings, "PLATFORM_MPESA_PASSKEY", "platform-passkey")
    monkeypatch.setattr(settings, "PLATFORM_MPESA_SHORTCODE", "174379")
    monkeypatch.setattr(settings, "PLATFORM_MPESA_ENVIRONMENT", "sandbox")

    credentials = resolve_platform_credentials()
    assert credentials["consumer_key"] == "platform-key"
    assert credentials["shortcode"] == "174379"
    assert credentials["passkey"] == "platform-passkey"


def test_business_daraja_credentials_are_encrypted_and_not_returned(monkeypatch):
    monkeypatch.setattr(
        settings,
        "MPESA_CREDENTIALS_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )
    incoming = {
        "mpesa_account_type": "paybill",
        "mpesa_shortcode": "400200",
        "mpesa_environment": "production",
        "mpesa_consumer_key": "business-key",
        "mpesa_consumer_secret": "business-secret",
        "mpesa_passkey": "business-passkey",
    }

    saved = _merge_payment_settings({}, incoming)
    public = _public_settings("payment", saved)
    credentials = resolve_business_credentials({"payment": saved})

    assert saved["mpesa_consumer_key"] != incoming["mpesa_consumer_key"]
    assert public["mpesa_consumer_key_set"] is True
    assert "mpesa_consumer_key" not in public
    assert credentials == {
        "consumer_key": "business-key",
        "consumer_secret": "business-secret",
        "passkey": "business-passkey",
        "shortcode": "400200",
        "store_number": "400200",
        "account_type": "paybill",
        "environment": "production",
    }


def test_production_till_requires_mpesa_store_number(monkeypatch):
    monkeypatch.setattr(
        settings,
        "MPESA_CREDENTIALS_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )
    monkeypatch.setattr(settings, "MPESA_STORE_NUMBER", "")
    saved = _merge_payment_settings(
        {},
        {
            "mpesa_account_type": "till",
            "mpesa_shortcode": "1959551",
            "mpesa_environment": "production",
            "mpesa_consumer_key": "business-key",
            "mpesa_consumer_secret": "business-secret",
            "mpesa_passkey": "business-passkey",
        },
    )

    with pytest.raises(MpesaError, match="MPESA_STORE_NUMBER"):
        resolve_business_credentials({"payment": saved})


def test_business_credentials_are_unreadable_with_wrong_encryption_key(monkeypatch):
    monkeypatch.setattr(
        settings,
        "MPESA_CREDENTIALS_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )
    encrypted = encrypt_business_credential("business-secret")
    monkeypatch.setattr(
        settings,
        "MPESA_CREDENTIALS_ENCRYPTION_KEY",
        Fernet.generate_key().decode("ascii"),
    )

    with pytest.raises(MpesaError, match="Could not decrypt"):
        decrypt_business_credential(encrypted)


def test_business_stk_uses_its_own_paybill_and_till(monkeypatch):
    sent = []

    class Response:
        status_code = 200
        content = b"{}"

        @staticmethod
        def json():
            return {
                "ResponseCode": "0",
                "CheckoutRequestID": "checkout-1",
                "MerchantRequestID": "merchant-1",
            }

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, url, json, headers):
            sent.append((url, json, headers))
            return Response()

    async def access_token(*_args):
        return "access-token"

    monkeypatch.setattr("app.services.mpesa.httpx.AsyncClient", Client)
    monkeypatch.setattr("app.services.mpesa.get_access_token", access_token)

    paybill_credentials = {
        "consumer_key": "business-key",
        "consumer_secret": "business-secret",
        "passkey": "business-passkey",
        "shortcode": "400200",
        "store_number": "400200",
        "account_type": "paybill",
        "environment": "production",
    }
    result = asyncio.run(
        initiate_stk_push(
            credentials=paybill_credentials,
            phone_number="0712345678",
            amount=100,
            account_reference="ORDER123",
            transaction_desc="Checkout",
            callback_url="https://api.example.com/api/v1/payments/stk/callback",
        )
    )
    assert result["checkout_request_id"] == "checkout-1"
    paybill_request = sent[-1][1]
    assert paybill_request["BusinessShortCode"] == "400200"
    assert paybill_request["PartyB"] == "400200"
    assert paybill_request["TransactionType"] == "CustomerPayBillOnline"

    till_credentials = {
        "consumer_key": "business-key",
        "consumer_secret": "business-secret",
        "passkey": "business-passkey",
        "shortcode": "1959551",
        "store_number": "1476243",
        "account_type": "till",
        "environment": "production",
    }
    result = asyncio.run(
        initiate_stk_push(
            credentials=till_credentials,
            phone_number="0712345678",
            amount=100,
            account_reference="ORDER123",
            transaction_desc="Checkout",
            callback_url="https://api.example.com/api/v1/payments/stk/callback",
        )
    )
    assert result["checkout_request_id"] == "checkout-1"
    till_request = sent[-1][1]
    assert till_request["BusinessShortCode"] == "1476243"
    assert till_request["PartyB"] == "1959551"
    assert till_request["TransactionType"] == "CustomerBuyGoodsOnline"


def test_stk_account_reference_uses_paybill_account_number():
    credentials = {"account_type": "paybill"}
    ref = stk_account_reference(credentials, {"mpesa_account_number": "SHOP-001"}, "fallback")
    assert ref == "SHOP-001"

    till_ref = stk_account_reference({"account_type": "till"}, {"mpesa_account_number": "SHOP"}, "ORDER9")
    assert till_ref == "ORDER9"


def test_mpesa_callback_requires_public_https_url(monkeypatch):
    monkeypatch.setattr(settings, "MPESA_CALLBACK_BASE_URL", "")
    monkeypatch.setattr(settings, "API_BASE_URL", "http://localhost:8001")

    with pytest.raises(MpesaError, match="public HTTPS URL"):
        mpesa_callback_url()

    monkeypatch.setattr(settings, "MPESA_CALLBACK_BASE_URL", "https://api.example.com")
    assert mpesa_callback_url() == "https://api.example.com/api/v1/payments/stk/callback"


def test_parse_stk_callback_success():
    body = {
        "Body": {
            "stkCallback": {
                "MerchantRequestID": "m1",
                "CheckoutRequestID": "c1",
                "ResultCode": 0,
                "ResultDesc": "The service request is processed successfully.",
                "CallbackMetadata": {
                    "Item": [
                        {"Name": "Amount", "Value": 10.0},
                        {"Name": "MpesaReceiptNumber", "Value": "ABC123"},
                        {"Name": "PhoneNumber", "Value": 254712345678},
                    ]
                },
            }
        }
    }
    parsed = parse_stk_callback(body)
    assert parsed["success"] is True
    assert parsed["mpesa_receipt_number"] == "ABC123"
    assert parsed["checkout_request_id"] == "c1"
