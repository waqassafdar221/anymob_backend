import re
from datetime import timedelta

from sqlalchemy import func, select

from anymob.common import digest
from anymob.config import settings
from anymob.db import Session, now, uid
from anymob.models import AuthSession, Challenge, Outbox, Upload, User
from anymob.security import token_for


async def signup(client):
    response = await client.post(
        "/api/v1/auth/register",
        json={
            "fullName": "New Vendor",
            "email": "new-vendor@example.com",
            "phone": "03009998888",
            "password": "Secure-pass-123",
            "role": "vendor",
            "city": "Lahore",
            "shopName": "New vendor store",
            "shopAddress": "Main market",
        },
    )
    assert response.status_code == 201, response.text
    assert response.json() == {"verificationRequired": True, "email": "new-vendor@example.com"}
    assert "set-cookie" not in response.headers
    async with Session() as db:
        user = await db.scalar(select(User).where(User.email == "new-vendor@example.com"))
        message = await db.scalar(select(Outbox).where(Outbox.payload["to"].astext == user.email))
        assert not user.is_verified
        assert (
            await db.scalar(
                select(func.count()).select_from(AuthSession).where(AuthSession.user_id == user.id)
            )
            == 0
        )
        assert message.kind == "email"
        return user.id, re.search(r"\b\d{6}\b", message.payload["body"]).group()


async def test_vendor_email_verification_then_store_approval(client, market):
    user_id, code = await signup(client)
    assert (await client.get("/api/v1/vendor/shop")).status_code == 401
    password = await client.post(
        "/api/v1/auth/login", json={"identifier": "new-vendor@example.com", "password": "Secure-pass-123"}
    )
    assert password.status_code == 403
    body = {"identifier": "new-vendor@example.com", "purpose": "login", "code": code}
    wrong = "000000" if code != "000000" else "999999"
    assert (
        await client.post("/api/v1/auth/challenge/verify", json={**body, "code": wrong})
    ).status_code == 401
    verified = await client.post("/api/v1/auth/challenge/verify", json=body)
    assert verified.status_code == 200, verified.text
    assert verified.json()["user"]["isVerified"] is True
    assert "HttpOnly" in verified.headers["set-cookie"]
    assert (await client.post("/api/v1/auth/challenge/verify", json=body)).status_code == 401
    vendor = await client.get("/api/v1/vendor/shop")
    assert vendor.status_code == 200
    shop = vendor.json()["shop"]
    assert (await client.get("/api/v1/shops/" + shop["slug"])).status_code == 404
    documents = {}
    async with Session.begin() as db:
        for name in ["cnicFront", "cnicBack", "shopPhoto", "businessProof"]:
            upload = Upload(
                id=uid(),
                owner_id=user_id,
                object_key=uid(),
                purpose="verification",
                content_type="image/png",
                size=100,
                status="ready",
            )
            db.add(upload)
            documents[name] = upload.id
    submitted = await client.post("/api/v1/vendor/verification", json=documents)
    assert submitted.status_code == 200, submitted.text
    assert (await client.get("/api/v1/shops/" + shop["slug"])).status_code == 404
    approved = await client.post(
        "/api/v1/admin/vendors/" + shop["id"] + "/action",
        headers=market["admin"]["headers"],
        json={"action": "approve", "note": "Documents reviewed"},
    )
    assert approved.status_code == 200, approved.text
    public = (await client.get("/api/v1/shops/" + shop["slug"])).json()
    assert public["verificationStatus"] == "verified"
    assert not {"ownerId", "planId", "isSuspended", "isDeleted", "verificationDocuments"} & public.keys()
    directory = (await client.get("/api/v1/shops")).json()["items"]
    assert next(row for row in directory if row["id"] == shop["id"])["verificationStatus"] == "verified"
    featured = await client.post(
        "/api/v1/admin/vendors/" + shop["id"] + "/action",
        headers=market["admin"]["headers"],
        json={"action": "feature", "note": "Feature approved store"},
    )
    assert featured.status_code == 200
    assert (await client.get("/api/v1/shops/" + shop["slug"])).json()["verificationStatus"] == "verified"


async def test_existing_unverified_session_cannot_access_or_refresh(client, market):
    user_id, _ = await signup(client)
    refresh = "test-existing-unverified-vendor-refresh"
    async with Session.begin() as db:
        user = await db.get(User, user_id)
        auth = AuthSession(
            id=uid(),
            user_id=user_id,
            token_hash=digest(refresh),
            family_id=uid(),
            expires_at=now() + timedelta(days=1),
        )
        db.add(auth)
        await db.flush()
        token = token_for(user, auth)
    assert (
        await client.get("/api/v1/vendor/shop", headers={"Authorization": "Bearer " + token})
    ).status_code == 403
    assert (
        await client.post("/api/v1/auth/refresh", headers={"Cookie": "anymob_refresh=" + refresh})
    ).status_code == 403


async def test_phone_code_cannot_verify_vendor_email(client, market):
    user_id, _ = await signup(client)
    async with Session.begin() as db:
        user = await db.get(User, user_id)
        phone = user.phone
        db.add(
            Challenge(
                identifier=phone,
                purpose="login",
                token_hash=digest("123456" + settings().secret_key),
                expires_at=now() + timedelta(minutes=10),
            )
        )
    response = await client.post(
        "/api/v1/auth/challenge/verify", json={"identifier": phone, "purpose": "login", "code": "123456"}
    )
    assert response.status_code == 403
    async with Session() as db:
        assert not (await db.get(User, user_id)).is_verified
