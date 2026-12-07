"""Authentication routes for Duka Yetu."""

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPBearer
from sqlalchemy.orm import Session
from datetime import datetime, timedelta
from sqlalchemy import func
from typing import Optional
from pydantic import BaseModel, EmailStr, Field, field_validator
import logging

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.security import (
    create_access_token,
    verify_password,
    get_password_hash,
    decode_token,
)
from app.models.business import Business
from app.models.user import User
from app.schemas.auth import (
    BusinessRegistrationRequest,
    LoginRequest,
    AuthResponse,
    UserResponse,
    BusinessResponse,
    TokenResponse,
    ChangePasswordRequest,
)

router = APIRouter()
security = HTTPBearer()
logger = logging.getLogger("duka_yetu.auth")

@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(
    request: BusinessRegistrationRequest,
    db: Session = Depends(get_db)
):
    """
    Register a new business and owner account.
    
    Creates:
    - Business profile (PENDING approval)
    - Owner user account
    - JWT token (limited until approved)
    """
    # Check if business email already exists
    existing_business = db.query(Business).filter(
        Business.email == request.email
    ).first()
    if existing_business:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Business with this email already exists"
        )
    
    # Check if username is taken
    existing_user = db.query(User).filter(
        User.username == request.username
    ).first()
    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Username already taken"
        )
    
    # Create business — must be approved by super admin before POS use
    business = Business(
        name=request.business_name,
        owner_name=request.owner_name,
        phone=request.phone,
        email=request.email,
        password_hash=get_password_hash(request.password),
        package="BASIC",
        subscription_status="TRIALING",
        trial_ends_at=datetime.utcnow() + timedelta(days=14),
        is_active=True,
        approval_status="PENDING",
    )
    db.add(business)
    db.flush()  # Get business ID without committing
    
    # Create owner user
    owner = User(
        business_id=business.id,
        name=request.owner_name,
        email=request.email,
        phone=request.phone,
        username=request.username,
        password_hash=get_password_hash(request.password),
        role="OWNER",
        is_active=True,
        login_time=datetime.utcnow(),
    )
    db.add(owner)
    db.commit()
    db.refresh(business)
    db.refresh(owner)
    
    # Create JWT token
    token_data = {
        "sub": str(owner.id),
        "business_id": str(business.id),
        "role": owner.role,
        "username": owner.username,
    }
    access_token = create_access_token(token_data)
    
    return AuthResponse(
        user=UserResponse(
            id=str(owner.id),
            name=owner.name,
            email=owner.email,
            phone=owner.phone,
            username=owner.username,
            role=owner.role,
            business_id=str(business.id),
        ),
        business=BusinessResponse(
            id=str(business.id),
            name=business.name,
            owner_name=business.owner_name,
            phone=business.phone,
            email=business.email,
            package=business.package,
            is_active=business.is_active,
            approval_status=business.approval_status,
            created_at=business.created_at,
        ),
        token=TokenResponse(
            access_token=access_token,
            token_type="bearer",
            expires_in=1440,  # 24 hours in minutes
        ),
        message="Registration received. A platform admin must approve your business before you can use POS features.",
    )

@router.post("/login", response_model=AuthResponse)
async def login(
    request: LoginRequest,
    db: Session = Depends(get_db)
):
    """
    Login with username and password.
    """
    logger.info("Login attempt username=%s", request.username)
    user = db.query(User).filter(User.username == request.username).first()
    if not user:
        logger.warning("Login rejected username=%s reason=unknown_user", request.username)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
        )

    # Account lockout from business security settings (or defaults)
    now = datetime.utcnow()
    if user.locked_until and user.locked_until > now:
        remaining = int((user.locked_until - now).total_seconds() // 60) + 1
        logger.warning(
            "Login rejected username=%s user_id=%s reason=account_locked remaining_minutes=%s",
            request.username,
            user.id,
            remaining,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Account locked. Try again in {remaining} min",
        )

    security = {}
    if user.business_id:
        biz = db.query(Business).filter(Business.id == user.business_id).first()
        if biz:
            security = (biz.settings or {}).get("security") or {}
    max_attempts = int(security.get("max_login_attempts") or 5)
    lockout_mins = int(security.get("lockout_duration_minutes") or 30)

    if not verify_password(request.password, user.password_hash):
        attempts = int(user.failed_login_attempts or 0) + 1
        user.failed_login_attempts = attempts
        if attempts >= max_attempts:
            user.locked_until = now + timedelta(minutes=lockout_mins)
            user.failed_login_attempts = 0
            db.commit()
            logger.warning(
                "Login rejected username=%s user_id=%s reason=lockout threshold=%s duration_minutes=%s",
                request.username,
                user.id,
                max_attempts,
                lockout_mins,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Too many attempts. Locked {lockout_mins} min",
            )
        db.commit()
        left = max_attempts - attempts
        logger.warning(
            "Login rejected username=%s user_id=%s reason=invalid_password attempts_remaining=%s",
            request.username,
            user.id,
            left,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid credentials ({left} left)",
        )

    if not user.is_active:
        logger.warning("Login rejected username=%s user_id=%s reason=user_disabled", request.username, user.id)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account disabled",
        )

    user.login_time = now
    user.failed_login_attempts = 0
    user.locked_until = None
    db.commit()
    db.refresh(user)

    # Super admin / shopper has no store business
    if user.role == "SUPER_ADMIN":
        logger.info("Login successful username=%s user_id=%s role=SUPER_ADMIN", request.username, user.id)
        token_data = {
            "sub": str(user.id),
            "business_id": None,
            "role": user.role,
            "username": user.username,
        }
        access_token = create_access_token(token_data)
        return AuthResponse(
            user=UserResponse(
                id=str(user.id),
                name=user.name,
                email=user.email,
                phone=user.phone,
                username=user.username,
                role=user.role,
                business_id=None,
            ),
            business=None,
            token=TokenResponse(
                access_token=access_token,
                token_type="bearer",
                expires_in=1440,
            ),
            message="Welcome, platform admin",
        )

    if user.role == "SHOPPER":
        logger.info("Login successful username=%s user_id=%s role=SHOPPER", request.username, user.id)
        token_data = {
            "sub": str(user.id),
            "business_id": None,
            "role": user.role,
            "username": user.username,
        }
        access_token = create_access_token(token_data)
        return AuthResponse(
            user=UserResponse(
                id=str(user.id),
                name=user.name,
                email=user.email,
                phone=user.phone,
                username=user.username,
                role=user.role,
                business_id=None,
            ),
            business=None,
            token=TokenResponse(
                access_token=access_token,
                token_type="bearer",
                expires_in=1440,
            ),
            message="Welcome to DukaMall",
        )

    # Get business
    business = db.query(Business).filter(Business.id == user.business_id).first()
    if not business:
        logger.error(
            "Login failed username=%s user_id=%s reason=business_not_found business_id=%s",
            request.username,
            user.id,
            user.business_id,
        )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Business not found",
        )
    if not business.is_active:
        logger.warning(
            "Login rejected username=%s user_id=%s reason=business_disabled business_id=%s",
            request.username,
            user.id,
            business.id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Business disabled",
        )

    approval = business.approval_status or "PENDING"
    if approval == "REJECTED":
        logger.warning(
            "Login rejected username=%s user_id=%s reason=business_rejected business_id=%s",
            request.username,
            user.id,
            business.id,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=business.rejection_reason
            or "Registration rejected. Contact support.",
        )

    token_data = {
        "sub": str(user.id),
        "business_id": str(business.id),
        "role": user.role,
        "username": user.username,
    }
    access_token = create_access_token(token_data)

    message = None
    if approval == "PENDING":
        message = "Awaiting approval. POS locked until approved."

    logger.info(
        "Login successful username=%s user_id=%s business_id=%s role=%s approval_status=%s",
        request.username,
        user.id,
        business.id,
        user.role,
        approval,
    )

    return AuthResponse(
        user=UserResponse(
            id=str(user.id),
            name=user.name,
            email=user.email,
            phone=user.phone,
            username=user.username,
            role=user.role,
            business_id=str(business.id),
        ),
        business=BusinessResponse(
            id=str(business.id),
            name=business.name,
            owner_name=business.owner_name,
            phone=business.phone,
            email=business.email,
            package=business.package,
            is_active=business.is_active,
            approval_status=approval,
            created_at=business.created_at,
        ),
        token=TokenResponse(
            access_token=access_token,
            token_type="bearer",
            expires_in=1440,
        ),
        message=message,
    )


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    request: ChangePasswordRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if not verify_password(request.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password incorrect",
        )

    security = {}
    if current_user.business_id:
        biz = db.query(Business).filter(Business.id == current_user.business_id).first()
        if biz:
            security = (biz.settings or {}).get("security") or {}

    pw = request.new_password
    min_len = int(security.get("min_password_length") or 8)
    if len(pw) < min_len:
        raise HTTPException(status_code=422, detail=f"Min {min_len} characters")
    if security.get("require_uppercase", True) and not any(c.isupper() for c in pw):
        raise HTTPException(status_code=422, detail="Need an uppercase letter")
    if security.get("require_lowercase", True) and not any(c.islower() for c in pw):
        raise HTTPException(status_code=422, detail="Need a lowercase letter")
    if security.get("require_numbers", True) and not any(c.isdigit() for c in pw):
        raise HTTPException(status_code=422, detail="Need a number")
    if security.get("require_special_characters") and not any(
        not c.isalnum() for c in pw
    ):
        raise HTTPException(status_code=422, detail="Need a special character")

    current_user.password_hash = get_password_hash(request.new_password)
    db.commit()
    return None


class ShopperRegisterRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=255)
    email: EmailStr
    phone: str = Field(..., min_length=9, max_length=30)
    password: str = Field(..., min_length=8)
    username: Optional[str] = Field(None, min_length=3, max_length=100)

    @field_validator("username", mode="before")
    @classmethod
    def normalize_optional_username(cls, value):
        if value is None:
            return None
        stripped = str(value).strip()
        return stripped or None


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token: str = Field(..., min_length=10)
    new_password: str = Field(..., min_length=8)


class VerifyPasswordRequest(BaseModel):
    password: str = Field(..., min_length=1)


@router.post("/shop/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def shopper_register(request: ShopperRegisterRequest, db: Session = Depends(get_db)):
    """DukaMall shopper account (different from business seller registration)."""
    username = (request.username or request.email.split("@")[0]).strip().lower()
    username = "".join(c for c in username if c.isalnum() or c in "._-")[:100] or "shopper"
    # ensure unique username
    base = username
    n = 0
    while db.query(User).filter(User.username == username).first():
        n += 1
        username = f"{base}{n}"

    if db.query(User).filter(User.email == request.email).first():
        raise HTTPException(status_code=400, detail="Email already registered")

    user = User(
        business_id=None,
        name=request.name.strip(),
        email=str(request.email).lower(),
        phone=request.phone.strip(),
        username=username,
        password_hash=get_password_hash(request.password),
        role="SHOPPER",
        is_active=True,
        login_time=datetime.utcnow(),
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    token_data = {
        "sub": str(user.id),
        "business_id": None,
        "role": user.role,
        "username": user.username,
    }
    access_token = create_access_token(token_data)
    return AuthResponse(
        user=UserResponse(
            id=str(user.id),
            name=user.name,
            email=user.email,
            phone=user.phone,
            username=user.username,
            role=user.role,
            business_id=None,
        ),
        business=None,
        token=TokenResponse(access_token=access_token, token_type="bearer", expires_in=1440),
        message="Shopper account created",
    )


@router.post("/forgot-password")
async def forgot_password(request: ForgotPasswordRequest, db: Session = Depends(get_db)):
    """Always returns success message. Emails reset link when user exists."""
    import secrets
    from app.core.config import settings
    from app.services.email import send_email

    user = db.query(User).filter(func.lower(User.email) == str(request.email).strip().lower()).first()
    msg = "If that email exists, a reset link was sent."
    if not user:
        return {"message": msg}

    token = secrets.token_urlsafe(32)
    user.password_reset_token = token
    user.password_reset_expires = datetime.utcnow() + timedelta(hours=2)
    db.commit()

    reset_url = f"{settings.FRONTEND_URL.rstrip('/')}/reset-password?token={token}"
    try:
        await send_email(
            user.email,
            "Reset your Duka Yetu password",
            f"<p>Hi {user.name},</p><p>Reset your password:</p>"
            f"<p><a href='{reset_url}'>{reset_url}</a></p>"
            f"<p>Link expires in 2 hours.</p>",
        )
    except Exception:  # noqa: BLE001
        pass
    # Dev fallback: include token when DEBUG for local testing without Resend
    payload = {"message": msg}
    if settings.DEBUG:
        payload["debug_token"] = token
        payload["reset_url"] = reset_url
    return payload


@router.post("/reset-password")
async def reset_password(request: ResetPasswordRequest, db: Session = Depends(get_db)):
    user = (
        db.query(User)
        .filter(User.password_reset_token == request.token)
        .first()
    )
    if not user or not user.password_reset_expires or user.password_reset_expires < datetime.utcnow():
        raise HTTPException(status_code=400, detail="Invalid or expired reset link")
    if len(request.new_password) < 8:
        raise HTTPException(status_code=422, detail="Min 8 characters")
    user.password_hash = get_password_hash(request.new_password)
    user.password_reset_token = None
    user.password_reset_expires = None
    db.commit()
    return {"message": "Password updated. You can login."}


@router.post("/verify-password")
async def verify_current_password(
    request: VerifyPasswordRequest,
    current_user: User = Depends(get_current_user),
):
    """Re-auth for sensitive screens (payment settings)."""
    if not verify_password(request.password, current_user.password_hash):
        raise HTTPException(status_code=400, detail="Incorrect password")
    return {"verified": True}

