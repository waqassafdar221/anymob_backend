import base64
import secrets
from datetime import timedelta
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import Field
from sqlalchemy import or_, select, update

from anymob.common import DB, client_ip, config, digest, fail, record
from anymob.db import now, uid
from anymob.models import AuthSession, Challenge, Outbox, Shop, User
from anymob.schemas import (
    ChallengeRequest,
    ChallengeVerify,
    Input,
    Login,
    MFAResend,
    MFAVerify,
    Register,
    phone_number,
)
from anymob.security import (
    Actor,
    check_origin,
    create_session,
    decode_token,
    encrypt,
    hash_password,
    throttle,
    token_for,
    verify_password,
    verify_totp,
)

router = APIRouter(prefix="/auth", tags=["Authentication"])
DUMMY_PASSWORD_HASH = hash_password(secrets.token_urlsafe(32))


def identity(value):
    value = value.lower().strip()
    if "@" not in value:
        try:
            value = phone_number(value)
        except ValueError:
            pass
    return value


async def find_user(db, identifier):
    value = identity(identifier)
    return await db.scalar(select(User).where(or_(User.email == value, User.phone == value)))


ADMIN_CODE_MINUTES = 10
EXPIRED_SIGN_IN = "This sign-in has expired. Enter your password again."


def pending_sign_in(token: str) -> dict:
    """Claims of the token issued after the password step, or a clear message once it lapses."""
    try:
        return decode_token(token, "mfa")
    except HTTPException:
        fail(401, EXPIRED_SIGN_IN)


def masked_email(email: str) -> str:
    name, _, domain = email.partition("@")
    return (name[:2] + "•" * max(1, len(name) - 2)) + "@" + domain


async def send_admin_code(db, user, auth):
    """Emails a fresh six-digit sign-in code for a pending admin session; earlier codes stop working."""
    from anymob.config import settings

    code = str(secrets.randbelow(1000000)).zfill(6)
    identifier = "admin:" + auth.id
    await db.execute(
        update(Challenge)
        .where(Challenge.identifier == identifier, Challenge.purpose == "admin_login")
        .values(consumed=True)
    )
    db.add(
        Challenge(
            identifier=identifier,
            purpose="admin_login",
            token_hash=digest(code + settings().secret_key),
            expires_at=now() + timedelta(minutes=ADMIN_CODE_MINUTES),
        )
    )
    db.add(
        Outbox(
            kind="email",
            payload={
                "to": user.email,
                "subject": "Your AnyMob admin sign-in code",
                "body": (
                    f"Your AnyMob Admin Console sign-in code is {code}. "
                    f"It expires in {ADMIN_CODE_MINUTES} minutes.\n\n"
                    "If you did not try to sign in, change your password now."
                ),
            },
            event_key="admin-code:" + uid(),
            available_at=now(),
        )
    )


async def admin_challenge(db, user):
    """Password accepted: hold the sign-in until the admin enters the code sent to their email."""
    auth = AuthSession(
        id=uid(),
        user_id=user.id,
        family_id=uid(),
        token_hash=digest(secrets.token_urlsafe(48)),
        expires_at=now() + timedelta(minutes=ADMIN_CODE_MINUTES),
        mfa_verified=False,
    )
    db.add(auth)
    await db.flush()
    await send_admin_code(db, user, auth)
    return {
        "mfaRequired": True,
        "method": "email",
        "sentTo": masked_email(user.email),
        "challenge": token_for(user, auth, "mfa", ADMIN_CODE_MINUTES),
    }


async def queue_challenge(db, identifier: str, purpose: str):
    """Persist an expiring code and its delivery together with the account change."""
    from anymob.config import settings

    sms = "@" not in identifier
    code = str(secrets.randbelow(1000000)).zfill(6)
    await db.execute(
        update(Challenge)
        .where(Challenge.identifier == identity(identifier), Challenge.purpose == purpose)
        .values(consumed=True)
    )
    challenge = Challenge(
        identifier=identity(identifier),
        purpose=purpose,
        token_hash=digest(code + settings().secret_key),
        expires_at=now() + timedelta(minutes=10),
    )
    db.add(challenge)
    db.add(
        Outbox(
            kind="sms" if sms else "email",
            payload={
                "to": identity(identifier),
                "subject": "Your AnyMob verification code",
                "body": f"Your code is {code}. It expires in 10 minutes.",
            },
            event_key="challenge:" + uid(),
            available_at=now(),
        )
    )


async def sign_in(db, user, response):
    if user.status != "active":
        fail(403, "This account is not active")
    if user.role == "vendor" and not user.is_verified:
        fail(403, "Verify your email before signing in. Use the email code tab to receive a verification code.")
    if user.role == "admin":
        return await admin_challenge(db, user)
    from anymob.maintenance import refuse_non_admin_sign_in

    await refuse_non_admin_sign_in(db, user)
    if user.mfa_enabled:
        auth = AuthSession(
            id=uid(),
            user_id=user.id,
            family_id=uid(),
            token_hash=digest(secrets.token_urlsafe(48)),
            expires_at=now() + timedelta(minutes=5),
            mfa_verified=False,
        )
        db.add(auth)
        await db.flush()
        return {"mfaRequired": True, "challenge": token_for(user, auth, "mfa", 5)}
    return {"token": await create_session(db, user, response), "user": record(user)}


@router.post("/register", status_code=201)
async def register(data: Register, request: Request, response: Response, db: DB):
    await throttle("register:" + client_ip(request), 5, 3600)
    if await db.scalar(
        select(User.id).where(or_(User.email == data.email.lower(), User.phone == data.phone))
    ):
        fail(409, "An account already uses these contact details")
    user = User(
        id=uid(),
        full_name=data.full_name,
        email=data.email.lower(),
        phone=data.phone,
        password_hash=hash_password(data.password),
        role=data.role,
        city=data.city,
    )
    db.add(user)
    await db.flush()
    if data.role == "vendor":
        import re

        name = data.shop_name or f"{data.full_name}'s store"
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "store"
        shop = Shop(
            owner_id=user.id,
            name=name,
            slug=slug + "-" + user.id[:8],
            city=data.city,
            data={
                "address": data.shop_address,
                "phone": data.phone,
                "paymentMethods": ["cod"],
                # The same defaults the store settings form starts from.
                "delivery": {
                    "enabled": False,
                    "fee": 0,
                    "otherCityFee": 0,
                    "freeAboveAmount": None,
                    "cities": [],
                    "allPakistan": False,
                    "estimatedDays": {"ownCity": "1–2 days", "elsewhere": "3–5 days"},
                    "defaultCourier": "TCS",
                },
                "pickup": {"enabled": True, "holdHours": 48, "instructions": ""},
                "policies": {"returnDays": 7, "returnText": "", "warrantyText": ""},
                "storeSections": [],
            },
        )
        db.add(shop)
        await db.flush()
        if data.referral_code:
            from anymob.services.marketing import credit_signup

            await credit_signup(db, user, shop, data.referral_code)
    if user.role == "vendor":
        await throttle("challenge:" + user.email, 3, 300)
        await queue_challenge(db, user.email, "login")
        return {"verificationRequired": True, "email": user.email}
    return {"token": await create_session(db, user, response), "user": record(user)}


@router.post("/login")
async def login(data: Login, request: Request, response: Response, db: DB):
    await throttle("login-ip:" + client_ip(request), 30, 300)
    await throttle("login:" + identity(data.identifier), 8, 300)
    user = await find_user(db, data.identifier)
    # Hashing a dummy password provides similar work for unknown identities.
    valid = verify_password(user.password_hash if user else DUMMY_PASSWORD_HASH, data.password)
    if not user or not valid:
        fail(401, "Those details do not match an account")
    return await sign_in(db, user, response)


ADMIN_EMAIL_CODE = "Admin accounts always confirm sign-in with a code sent to their email."


def mfa_method(user) -> str | None:
    """The second factor this account's sign-in actually requires."""
    if user.role == "admin":
        # Admin sign-in always stops for an emailed code (see sign_in and current_user).
        return "email"
    return "totp" if user.mfa_enabled else None


async def account_view(db, user) -> dict:
    """The signed-in member's own account, as /auth/me and profile edits return it."""
    result = record(user)
    result["mfaMethod"] = mfa_method(user)
    if user.role == "admin":
        result["permissions"] = (await config(db, "team"))["permissions"].get(user.admin_role, {})
    return result


@router.get("/me")
async def me(actor: Actor, db: DB):
    return await account_view(db, actor)


@router.post("/refresh")
async def refresh(request: Request, response: Response, db: DB):
    check_origin(request)
    value = request.cookies.get("anymob_refresh", "")
    auth = await db.scalar(
        select(AuthSession).where(AuthSession.token_hash == digest(value)).with_for_update()
    )
    if not auth or auth.expires_at <= now():
        fail(401, "Session expired")
    if auth.revoked_at:
        await db.execute(
            update(AuthSession).where(AuthSession.family_id == auth.family_id).values(revoked_at=now())
        )
        await db.commit()  # Persist replay revocation even though the response is an error.
        fail(401, "Refresh token was already used; sign in again")
    user = await db.get(User, auth.user_id)
    if user.status != "active":
        fail(403, "Account inactive")
    auth.revoked_at = now()
    return {
        "token": await create_session(db, user, response, family=auth.family_id, mfa=auth.mfa_verified),
        "user": record(user),
    }


@router.post("/logout")
async def logout(request: Request, response: Response, db: DB):
    check_origin(request)
    refresh = request.cookies.get("anymob_refresh", "")
    auth = await db.scalar(select(AuthSession).where(AuthSession.token_hash == digest(refresh)))
    if auth:
        await db.execute(
            update(AuthSession).where(AuthSession.family_id == auth.family_id).values(revoked_at=now())
        )
    response.delete_cookie("anymob_refresh", path="/api/v1/auth")
    response.delete_cookie("anymob_access", path="/")
    return {"ok": True}


@router.post("/challenge")
async def request_challenge(data: ChallengeRequest, request: Request, db: DB):
    await throttle("challenge-ip:" + client_ip(request), 20, 3600)
    await throttle("challenge:" + identity(data.identifier), 3, 300)
    from anymob.config import settings

    sms = "@" not in data.identifier
    if sms and settings().sms_provider == "disabled":
        fail(503, "SMS delivery has not been configured; use email")
    user = await find_user(db, data.identifier)
    # Admins sign in with their password and then an emailed code, never a code alone.
    passwordless_admin = user is not None and user.role == "admin" and data.purpose == "login"
    if user and user.status == "active" and not passwordless_admin:
        await queue_challenge(db, data.identifier, data.purpose)
    return {"message": "If an active account matches, a code will be sent.", "expiresInSeconds": 600}


@router.post("/challenge/verify")
async def verify_challenge(data: ChallengeVerify, request: Request, response: Response, db: DB):
    from anymob.config import settings

    await throttle("verify:" + identity(data.identifier), 5, 600)
    challenge = await db.scalar(
        select(Challenge)
        .where(
            Challenge.identifier == identity(data.identifier),
            Challenge.purpose == data.purpose,
            Challenge.consumed.is_(False),
        )
        .order_by(Challenge.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    if not challenge or challenge.expires_at <= now() or challenge.attempts >= 5:
        fail(401, "Invalid or expired verification code")
    challenge.attempts += 1
    if not secrets.compare_digest(challenge.token_hash, digest(data.code + settings().secret_key)):
        await db.commit()
        fail(401, "Invalid or expired verification code")
    user = await find_user(db, data.identifier)
    if not user or user.status != "active" or (user.role == "admin" and data.purpose == "login"):
        fail(401, "Invalid or expired verification code")
    if data.purpose == "reset":
        if not data.password:
            fail(422, "A new password is required")
        user.password_hash = hash_password(data.password)
        await db.execute(update(AuthSession).where(AuthSession.user_id == user.id).values(revoked_at=now()))
        if user.role == "admin":
            # Admins then sign in at the Admin Console with the new password and an emailed code.
            user.is_verified = True
            challenge.consumed = True
            return {"passwordReset": True, "signInAt": "/admin/login"}
    # A phone code must not satisfy a vendor's email-verification requirement.
    if "@" in data.identifier or user.role != "vendor":
        user.is_verified = True
    challenge.consumed = True
    return await sign_in(db, user, response)


async def authenticator_code(db, user, code: str):
    """Checks a signed-in member's authenticator code.

    A wrong code is a form error (422), not an expired session (401), so the
    browser does not try to refresh the session and retry the same code.
    """
    try:
        await verify_totp(db, user, code)
    except HTTPException as error:
        if error.status_code == 401:
            fail(422, "That code is not correct or was already used. Enter the current code from your app.")
        raise


@router.post("/mfa/setup")
async def setup_mfa(actor: Actor, db: DB):
    if actor.role == "admin":
        fail(409, ADMIN_EMAIL_CODE)
    if actor.mfa_enabled:
        fail(409, "MFA is already configured")
    secret = base64.b32encode(secrets.token_bytes(20)).decode()
    actor.mfa_secret = encrypt(secret)
    return {
        "secret": secret,
        "uri": f"otpauth://totp/AnyMob:{quote(actor.email)}?secret={secret}&issuer=AnyMob",
    }


@router.post("/mfa/enable")
async def enable_mfa(data: MFAVerify, actor: Actor, request: Request, db: DB):
    await throttle("mfa:" + actor.id, 5, 300)
    if actor.role == "admin":
        fail(409, ADMIN_EMAIL_CODE)
    if not actor.mfa_secret or actor.mfa_enabled:
        fail(409, "Start MFA setup first")
    await authenticator_code(db, actor, data.code)
    actor.mfa_enabled = True
    request.state.session.mfa_verified = True
    await db.execute(
        update(AuthSession)
        .where(AuthSession.user_id == actor.id, AuthSession.id != request.state.session.id)
        .values(revoked_at=now())
    )
    return {"enabled": True}


class MFADisable(Input):
    code: str = Field(pattern=r"^\d{6}$")
    password: str = Field(min_length=1, max_length=128)


@router.post("/mfa/disable")
async def disable_mfa(data: MFADisable, actor: Actor, db: DB):
    """Turns off authenticator sign-in; needs both the password and a current code."""
    await throttle("mfa:" + actor.id, 5, 300)
    if actor.role == "admin":
        fail(409, ADMIN_EMAIL_CODE)
    if not actor.mfa_enabled:
        fail(409, "Two-step sign-in is not turned on")
    if not verify_password(actor.password_hash, data.password):
        fail(422, "Your password is not correct")
    await authenticator_code(db, actor, data.code)
    actor.mfa_enabled = False
    actor.mfa_secret = None
    actor.last_totp_step = 0
    return {"enabled": False}


@router.post("/mfa/verify")
async def complete_mfa(data: MFAVerify, response: Response, db: DB):
    claims = pending_sign_in(data.challenge or "")
    await throttle("mfa:" + claims["sub"], 5, 300)
    auth = await db.scalar(select(AuthSession).where(AuthSession.id == claims["sid"]).with_for_update())
    if not auth or auth.revoked_at or auth.expires_at <= now() or auth.user_id != claims["sub"]:
        fail(401, EXPIRED_SIGN_IN)
    user = await db.get(User, auth.user_id)
    if user.status != "active" or (user.role != "admin" and not user.mfa_enabled):
        fail(403, "Account inactive")
    if user.role == "admin":
        await verify_admin_code(db, auth, data.code)
    else:
        await verify_totp(db, user, data.code)
    auth.revoked_at = now()
    return {"token": await create_session(db, user, response, mfa=True), "user": record(user)}


async def verify_admin_code(db, auth, code: str):
    from anymob.config import settings

    challenge = await db.scalar(
        select(Challenge)
        .where(
            Challenge.identifier == "admin:" + auth.id,
            Challenge.purpose == "admin_login",
            Challenge.consumed.is_(False),
        )
        .order_by(Challenge.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    if not challenge or challenge.expires_at <= now() or challenge.attempts >= 5:
        fail(401, "That code has expired. Send a new code to try again.")
    challenge.attempts += 1
    if not secrets.compare_digest(challenge.token_hash, digest(code + settings().secret_key)):
        # Keep the attempt count even though the request fails.
        await db.commit()
        fail(401, "That code is not correct")
    challenge.consumed = True


@router.post("/mfa/resend")
async def resend_admin_code(data: MFAResend, db: DB):
    claims = pending_sign_in(data.challenge)
    await throttle("admin-code:" + claims["sub"], 3, 600)
    auth = await db.scalar(select(AuthSession).where(AuthSession.id == claims["sid"]).with_for_update())
    if not auth or auth.revoked_at or auth.expires_at <= now() or auth.user_id != claims["sub"]:
        fail(401, EXPIRED_SIGN_IN)
    user = await db.get(User, auth.user_id)
    if user.role != "admin" or user.status != "active":
        fail(403, "Account inactive")
    # The new code gets a full ten minutes, so the pending sign-in does too.
    auth.expires_at = now() + timedelta(minutes=ADMIN_CODE_MINUTES)
    await send_admin_code(db, user, auth)
    return {
        "method": "email",
        "sentTo": masked_email(user.email),
        "challenge": token_for(user, auth, "mfa", ADMIN_CODE_MINUTES),
    }
