"""Startup warnings when ENVIRONMENT=production."""

from __future__ import annotations

from app.core.config import settings
from app.services.mpesa import mpesa_callback_url, MpesaError

_INSECURE_JWT_PLACEHOLDERS = {
    "your-secret-key-change-in-production",
    "replace-with-a-long-random-value",
}


def log_production_readiness() -> None:
    """Print actionable warnings; never block startup (host may still be configuring env)."""
    if (settings.ENVIRONMENT or "").strip().lower() != "production":
        return

    issues: list[str] = []

    if settings.DEBUG:
        issues.append("DEBUG=true exposes /docs and widens middleware defaults — set DEBUG=false")

    jwt = (settings.JWT_SECRET_KEY or "").strip()
    if not jwt or jwt in _INSECURE_JWT_PLACEHOLDERS:
        issues.append("JWT_SECRET_KEY is missing or still a placeholder")

    if not (settings.MPESA_CREDENTIALS_ENCRYPTION_KEY or "").strip():
        issues.append(
            "MPESA_CREDENTIALS_ENCRYPTION_KEY is empty — businesses cannot save Daraja credentials"
        )

    from app.services.mpesa import platform_mpesa_configured

    if platform_mpesa_configured():
        try:
            mpesa_callback_url()
        except MpesaError as exc:
            issues.append(f"M-Pesa callbacks: {exc}")

        if (settings.PLATFORM_MPESA_ENVIRONMENT or "").strip().lower() != "production":
            issues.append(
                "PLATFORM_MPESA_ENVIRONMENT is not production while platform billing keys are set"
            )

    cors = settings.CORS_ORIGINS or []
    if "*" in cors:
        issues.append("CORS_ORIGINS includes '*' — set explicit frontend origins in production")

    if not (settings.SUPER_ADMIN_PASSWORD or "").strip():
        issues.append("SUPER_ADMIN_PASSWORD is empty — platform admin bootstrap is disabled")

    for line in issues:
        print(f"⚠️ Production config: {line}")

    if not issues:
        print("✅ Production environment checks passed (review env vars before go-live)")