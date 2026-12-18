import time

from sqlalchemy import select

from anymob.db import Session
from anymob.models import AuthSession, User
from anymob.security import totp, verify_password

PASSWORD = "Secure-pass-123"


async def sign_in(client, identifier, password=PASSWORD):
    response = await client.post("/api/v1/auth/login", json={"identifier": identifier, "password": password})
    assert response.status_code == 200, response.text
    return response


async def test_me_reports_the_second_factor_actually_required(client, market):
    buyer = await client.get("/api/v1/auth/me", headers=market["buyer"]["headers"])
    assert buyer.status_code == 200
    assert buyer.json()["mfaMethod"] is None and buyer.json()["mfaEnabled"] is False
    # Admin sign-in always stops for an emailed code, so the account reports that method.
    admin = await client.get("/api/v1/auth/me", headers=market["admin"]["headers"])
    assert admin.json()["mfaMethod"] == "email"
    assert "permissions" in admin.json()


async def test_profile_edit_changes_name_city_and_phone_with_password(client, market):
    headers = market["buyer"]["headers"]
    base = {"fullName": "Ali Raza", "city": "Karachi", "avatar": ""}
    saved = await client.patch("/api/v1/me", headers=headers, json=base)
    assert saved.status_code == 200, saved.text
    assert saved.json()["fullName"] == "Ali Raza" and saved.json()["city"] == "Karachi"
    assert saved.json()["mfaMethod"] is None
    assert "passwordHash" not in saved.json()

    # Sending the current number unchanged needs no password.
    same = await client.patch("/api/v1/me", headers=headers, json={**base, "phone": "+923001234560"})
    assert same.status_code == 200, same.text

    without_password = await client.patch(
        "/api/v1/me", headers=headers, json={**base, "phone": "0301 2345678"}
    )
    assert without_password.status_code == 422
    wrong_password = await client.patch(
        "/api/v1/me",
        headers=headers,
        json={**base, "phone": "0301 2345678", "currentPassword": "wrong-password"},
    )
    assert wrong_password.status_code == 422

    taken = await client.patch(
        "/api/v1/me", headers=headers, json={**base, "phone": "03001234561", "currentPassword": PASSWORD}
    )
    assert taken.status_code == 409

    invalid = await client.patch(
        "/api/v1/me", headers=headers, json={**base, "phone": "12345", "currentPassword": PASSWORD}
    )
    assert invalid.status_code == 422

    changed = await client.patch(
        "/api/v1/me", headers=headers, json={**base, "phone": "0301 2345678", "currentPassword": PASSWORD}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["phone"] == "+923012345678"
    # The new number signs in.
    await sign_in(client, "03012345678")


async def test_profile_rejects_someone_elses_photo(client, market):
    response = await client.patch(
        "/api/v1/me",
        headers=market["buyer"]["headers"],
        json={"fullName": "buyer", "city": "Lahore", "avatar": "https://example.com/photo.jpg"},
    )
    assert response.status_code == 422


async def test_password_change_keeps_this_session_and_signs_out_others(client, market):
    headers = market["buyer"]["headers"]
    # A second device signed in with a cookie session.
    await sign_in(client, "buyer@example.com")
    async with Session() as db:
        other_sessions = (
            await db.scalars(select(AuthSession.id).where(AuthSession.user_id == market["buyer"]["id"]))
        ).all()
    assert len(other_sessions) == 2

    wrong = await client.post(
        "/api/v1/me/password",
        headers=headers,
        json={"currentPassword": "not-my-password", "newPassword": "A-new-password-456"},
    )
    assert wrong.status_code == 422
    short = await client.post(
        "/api/v1/me/password", headers=headers, json={"currentPassword": PASSWORD, "newPassword": "short"}
    )
    assert short.status_code == 422
    same = await client.post(
        "/api/v1/me/password", headers=headers, json={"currentPassword": PASSWORD, "newPassword": PASSWORD}
    )
    assert same.status_code == 422

    changed = await client.post(
        "/api/v1/me/password",
        headers=headers,
        json={"currentPassword": PASSWORD, "newPassword": "A-new-password-456"},
    )
    assert changed.status_code == 200, changed.text
    # This device still works; the other device's session was revoked.
    assert (await client.get("/api/v1/auth/me", headers=headers)).status_code == 200
    client.cookies.clear()
    async with Session() as db:
        user = await db.get(User, market["buyer"]["id"])
        assert verify_password(user.password_hash, "A-new-password-456")
        live = (
            await db.scalars(
                select(AuthSession).where(AuthSession.user_id == user.id, AuthSession.revoked_at.is_(None))
            )
        ).all()
    assert len(live) == 1
    old = await client.post(
        "/api/v1/auth/login", json={"identifier": "buyer@example.com", "password": PASSWORD}
    )
    assert old.status_code == 401
    await sign_in(client, "buyer@example.com", "A-new-password-456")


async def test_authenticator_can_be_turned_off_with_password_and_code(client, market):
    headers = market["buyer"]["headers"]
    secret = (await client.post("/api/v1/auth/mfa/setup", headers=headers)).json()["secret"]
    wrong_enable = await client.post("/api/v1/auth/mfa/enable", headers=headers, json={"code": "000000"})
    # A wrong code is a form error, not an expired session.
    assert wrong_enable.status_code == 422
    step = int(time.time()) // 30
    enabled = await client.post("/api/v1/auth/mfa/enable", headers=headers, json={"code": totp(secret, step)})
    assert enabled.status_code == 200, enabled.text
    assert (await client.get("/api/v1/auth/me", headers=headers)).json()["mfaMethod"] == "totp"

    bad_password = await client.post(
        "/api/v1/auth/mfa/disable",
        headers=headers,
        json={"code": totp(secret, step + 1), "password": "wrong-password"},
    )
    assert bad_password.status_code == 422
    reused = await client.post(
        "/api/v1/auth/mfa/disable", headers=headers, json={"code": totp(secret, step), "password": PASSWORD}
    )
    assert reused.status_code == 422

    disabled = await client.post(
        "/api/v1/auth/mfa/disable",
        headers=headers,
        json={"code": totp(secret, step + 1), "password": PASSWORD},
    )
    assert disabled.status_code == 200, disabled.text
    me = (await client.get("/api/v1/auth/me", headers=headers)).json()
    assert me["mfaEnabled"] is False and me["mfaMethod"] is None
    login = await sign_in(client, "buyer@example.com")
    assert "token" in login.json()


async def test_turning_off_needs_an_authenticator_and_admins_keep_the_emailed_code(client, market):
    not_enabled = await client.post(
        "/api/v1/auth/mfa/disable",
        headers=market["vendor"]["headers"],
        json={"code": "123456", "password": PASSWORD},
    )
    assert not_enabled.status_code == 409
    headers = market["admin"]["headers"]
    assert (await client.post("/api/v1/auth/mfa/setup", headers=headers)).status_code == 409
    assert (
        await client.post(
            "/api/v1/auth/mfa/disable", headers=headers, json={"code": "123456", "password": PASSWORD}
        )
    ).status_code == 409
