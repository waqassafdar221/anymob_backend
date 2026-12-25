import re
from datetime import timedelta

from sqlalchemy import func, select

from anymob.db import Session, now, uid
from anymob.models import (
    AuditLog,
    AuthSession,
    Challenge,
    Marketer,
    Notification,
    Outbox,
    Setting,
    Shop,
    User,
    VendorReferral,
)
from anymob.security import token_for

ADMIN_URL = "/api/v1/admin/marketers"


def person(name, phone, **extra):
    return {
        "fullName": name,
        "email": f"{name.split()[0].lower()}@example.com",
        "phone": phone,
        "city": "Lahore",
        **extra,
    }


async def add_marketer(client, market, name, phone, who="admin", **extra):
    response = await client.post(ADMIN_URL, headers=market[who]["headers"], json=person(name, phone, **extra))
    assert response.status_code == 201, response.text
    return response.json()


async def headers_for(user_id):
    """A signed-in session for a user, as the welcome flow would leave it."""
    async with Session.begin() as db:
        user = await db.get(User, user_id)
        session = AuthSession(
            id=uid(),
            user_id=user.id,
            token_hash=uid(),
            family_id=uid(),
            expires_at=now() + timedelta(days=1),
            mfa_verified=True,
        )
        db.add(session)
        await db.flush()
        return {"Authorization": "Bearer " + token_for(user, session)}


async def register_vendor(client, email, phone, code=None, role="vendor"):
    body = {
        "fullName": "Shop Owner",
        "email": email,
        "phone": phone,
        "password": "Secure-pass-123",
        "role": role,
        "city": "Multan",
        "shopName": "Owner Mobiles",
    }
    if code is not None:
        body["referralCode"] = code
    response = await client.post("/api/v1/auth/register", json=body)
    assert response.status_code == 201, response.text
    async with Session() as db:
        return await db.scalar(select(User.id).where(User.email == email))


async def listing(client, market, who="admin"):
    response = await client.get(ADMIN_URL, headers=market[who]["headers"])
    assert response.status_code == 200, response.text
    return response.json()


async def test_super_admin_adds_a_marketer_who_sets_a_password_from_the_welcome_email(client, market):
    created = await add_marketer(
        client, market, "Sara Khan", "03111111111", code="sara-lhr", monthlyTarget=10
    )
    assert created["code"] == "SARA-LHR"
    assert created["link"].endswith("/r/SARA-LHR")
    assert (created["status"], created["depth"], created["parentId"]) == ("invited", 1, None)
    assert created["stats"]["signups"] == 0 and created["team"]["size"] == 0

    async with Session() as db:
        user = await db.scalar(select(User).where(User.email == "sara@example.com"))
        message = await db.scalar(select(Outbox).where(Outbox.payload["to"].astext == "sara@example.com"))
        challenge = await db.scalar(select(Challenge).where(Challenge.identifier == "sara@example.com"))
    assert user.role == "marketer" and not user.is_verified
    assert challenge.purpose == "reset" and challenge.expires_at > now() + timedelta(hours=71)
    assert "/r/SARA-LHR" in message.payload["body"] and "welcome=1" in message.payload["body"]
    code = re.search(r"code: (\d{6})", message.payload["body"]).group(1)

    # The password they set with the code signs them in; they then reach their own dashboard.
    signed_in = await client.post(
        "/api/v1/auth/challenge/verify",
        json={
            "identifier": "sara@example.com",
            "purpose": "reset",
            "code": code,
            "password": "Marketer-pass-123",
        },
    )
    assert signed_in.status_code == 200, signed_in.text
    assert signed_in.json()["user"]["role"] == "marketer"
    me = await client.get("/api/v1/marketer/me")
    assert me.status_code == 200, me.text
    assert me.json()["code"] == "SARA-LHR" and me.json()["monthlyTarget"] == 10
    assert "email" not in me.json() and "notes" not in me.json()
    [item] = (await listing(client, market))["items"]
    assert item["status"] == "active"


async def test_only_super_admin_changes_the_team(client, market):
    assert (await client.get(ADMIN_URL, headers=market["moderator"]["headers"])).status_code == 403
    response = await client.post(
        ADMIN_URL, headers=market["moderator"]["headers"], json=person("Ali Raza", "03122222222")
    )
    assert response.status_code == 403
    # A role granted the permission can look, but not add marketers.
    async with Session.begin() as db:
        team = await db.get(Setting, "team")
        team.value = {**team.value, "permissions": {**team.value["permissions"]}}
        team.value["permissions"]["moderator"] = {
            **team.value["permissions"]["moderator"],
            "manage_marketers": True,
        }
    assert (await client.get(ADMIN_URL, headers=market["moderator"]["headers"])).status_code == 200
    response = await client.post(
        ADMIN_URL, headers=market["moderator"]["headers"], json=person("Ali Raza", "03122222222")
    )
    assert response.status_code == 403
    assert (await client.get(ADMIN_URL, headers=market["vendor"]["headers"])).status_code == 403


async def test_contact_details_and_codes_must_be_unique(client, market):
    await add_marketer(client, market, "Sara Khan", "03111111111", code="SARA")
    taken = await client.post(
        ADMIN_URL, headers=market["admin"]["headers"], json=person("Sara Two", "03111111111")
    )
    assert taken.status_code == 409
    clash = await client.post(
        ADMIN_URL, headers=market["admin"]["headers"], json=person("Ali Raza", "03122222222", code="sara")
    )
    assert clash.status_code == 409
    bad = await client.post(
        ADMIN_URL, headers=market["admin"]["headers"], json=person("Ali Raza", "03122222222", code="-x")
    )
    assert bad.status_code == 422
    check = await client.get(ADMIN_URL + "/code-check?code=sara", headers=market["admin"]["headers"])
    assert check.json() == {"code": "SARA", "valid": True, "available": False}
    check = await client.get(ADMIN_URL + "/code-check?code=ali-1", headers=market["admin"]["headers"])
    assert check.json() == {"code": "ALI-1", "valid": True, "available": True}


async def test_vendor_signups_through_a_link_are_credited_with_the_upline(client, market):
    sara = await add_marketer(client, market, "Sara Khan", "03111111111")
    ali = await add_marketer(client, market, "Ali Raza", "03122222222", parentId=sara["id"], code="ali-lhr")
    assert (ali["depth"], ali["parentName"]) == (2, "Sara Khan")

    card = await client.get("/api/v1/referrals/ali-lhr")
    assert card.json() == {"valid": True, "code": "ALI-LHR", "marketerName": "Ali R."}
    assert (await client.get("/api/v1/referrals/NOPE99")).json() == {"valid": False}

    vendor = await register_vendor(client, "owner@example.com", "03133333333", code="ali-lhr")
    # A buyer's code and an unknown code are ignored; neither stops the sign-up.
    await register_vendor(client, "buyer2@example.com", "03144444444", code="ALI-LHR", role="user")
    await register_vendor(client, "owner2@example.com", "03155555555", code="NOPE99")
    async with Session() as db:
        [referral] = (await db.scalars(select(VendorReferral))).all()
        notes = (
            await db.scalars(select(Notification.title).where(Notification.user_id == ali["userId"]))
        ).all()
    assert (referral.vendor_id, referral.marketer_id) == (vendor, ali["id"])
    assert (referral.upline, referral.source, referral.code) == ([sara["id"]], "link", "ALI-LHR")
    assert notes == ["New vendor signed up"]

    items = {item["id"]: item for item in (await listing(client, market))["items"]}
    assert items[ali["id"]]["stats"]["signups"] == 1
    assert items[ali["id"]]["stats"]["stages"]["signed_up"] == 1
    assert items[ali["id"]]["stats"]["spark"][-1] == 1
    assert items[sara["id"]]["stats"]["signups"] == 0
    assert items[sara["id"]]["team"] == {
        "size": 1,
        "signups": 1,
        "signups30": 1,
        "signupsThisMonth": 1,
        "approved": 0,
        "approved30": 0,
        "approvedThisMonth": 0,
    }


async def test_a_paused_link_credits_no_one(client, market):
    ali = await add_marketer(client, market, "Ali Raza", "03122222222", code="ALI")
    paused = await client.post(
        f"{ADMIN_URL}/{ali['id']}/link", headers=market["admin"]["headers"], json={"active": False}
    )
    assert paused.status_code == 200 and paused.json()["status"] == "paused"
    assert (await client.get("/api/v1/referrals/ALI")).json() == {"valid": False}
    await register_vendor(client, "owner@example.com", "03133333333", code="ALI")
    async with Session() as db:
        assert await db.scalar(select(func.count()).select_from(VendorReferral)) == 0


async def test_approving_the_store_converts_the_referral(client, market):
    sara = await add_marketer(client, market, "Sara Khan", "03111111111")
    ali = await add_marketer(client, market, "Ali Raza", "03122222222", parentId=sara["id"], code="ALI")
    vendor = await register_vendor(client, "owner@example.com", "03133333333", code="ALI")
    async with Session.begin() as db:
        shop = await db.scalar(select(Shop).where(Shop.owner_id == vendor))
        shop.verification_status = "pending"
        shop_id = shop.id
    approved = await client.post(
        f"/api/v1/admin/vendors/{shop_id}/action",
        headers=market["admin"]["headers"],
        json={"action": "approve", "note": "Documents checked"},
    )
    assert approved.status_code == 200, approved.text
    async with Session() as db:
        referral = await db.scalar(select(VendorReferral))
        notes = (
            await db.scalars(select(Notification.title).where(Notification.user_id == ali["userId"]))
        ).all()
    assert referral.converted_at is not None
    assert sorted(notes) == ["New vendor signed up", "Store approved"]

    items = {item["id"]: item for item in (await listing(client, market))["items"]}
    assert items[ali["id"]]["stats"]["approved"] == items[ali["id"]]["stats"]["approvedThisMonth"] == 1
    assert items[ali["id"]]["stats"]["stages"]["approved"] == 1
    assert items[sara["id"]]["team"]["approved"] == 1
    stats = (
        await client.get(f"{ADMIN_URL}/{ali['id']}/stats?days=7", headers=market["admin"]["headers"])
    ).json()
    assert len(stats["days"]) == 7
    assert (stats["days"][-1]["signups"], stats["days"][-1]["approvals"]) == (1, 1)
    assert stats["totals"] == {"visits": 0, "signups": 1, "approved": 1}
    [row] = (
        await client.get(f"{ADMIN_URL}/{ali['id']}/referrals", headers=market["admin"]["headers"])
    ).json()["items"]
    assert (row["shopName"], row["stage"], row["email"]) == ("Owner Mobiles", "approved", "owner@example.com")


async def test_moves_keep_the_tree_sound(client, market):
    headers = market["admin"]["headers"]
    a = await add_marketer(client, market, "Amna One", "03100000001")
    b = await add_marketer(client, market, "Bilal Two", "03100000002", parentId=a["id"])
    c = await add_marketer(client, market, "Chand Three", "03100000003", parentId=b["id"])

    def edit(marketer, parent_id):
        body = person(marketer["name"], marketer["phone"], parentId=parent_id)
        body["email"] = marketer["email"]
        return client.put(f"{ADMIN_URL}/{marketer['id']}", headers=headers, json=body)

    # No one goes under themselves or their own team.
    assert (await edit(a, c["id"])).status_code == 422
    assert (await edit(a, a["id"])).status_code == 422
    # Moving Bilal to the top brings Chand along.
    moved = await edit(b, None)
    assert moved.status_code == 200, moved.text
    assert (moved.json()["depth"], moved.json()["parentId"]) == (1, None)
    async with Session() as db:
        chand = await db.get(Marketer, c["id"])
        assert (chand.depth, chand.path) == (2, f"/{b['id']}/{c['id']}/")
        assert await db.scalar(select(AuditLog.details).where(AuditLog.action == "marketer.updated")) == (
            "Moved with 1 sub-marketers"
        )

    # Five levels deep at most, when adding and when moving a team.
    d = await add_marketer(client, market, "Dua Four", "03100000004", parentId=c["id"])
    e = await add_marketer(client, market, "Ehsan Five", "03100000005", parentId=d["id"])
    assert e["depth"] == 4
    f = await add_marketer(client, market, "Fiza Six", "03100000006", parentId=e["id"])
    assert f["depth"] == 5
    too_deep = await client.post(
        ADMIN_URL, headers=headers, json=person("Gul Seven", "03100000007", parentId=f["id"])
    )
    assert too_deep.status_code == 422
    # Dua's team is three levels (Dua, Ehsan, Fiza): under Amna, at level 1, it fits...
    assert (await edit(d, a["id"])).status_code == 200
    async with Session() as db:
        assert (await db.get(Marketer, f["id"])).depth == 4
    # ...under someone at level 3 it would reach level 6.
    x = await add_marketer(client, market, "Xara Three", "03100000008", parentId=c["id"])
    assert x["depth"] == 3
    assert (await edit(d, x["id"])).status_code == 422


async def test_marketers_only_see_their_own_vendors_and_team(client, market):
    sara = await add_marketer(client, market, "Sara Khan", "03111111111", code="SARA")
    ali = await add_marketer(client, market, "Ali Raza", "03122222222", parentId=sara["id"], code="ALI")
    await register_vendor(client, "owner@example.com", "03133333333", code="SARA")
    await register_vendor(client, "owner2@example.com", "03155555555", code="ALI")
    sara_headers, ali_headers = await headers_for(sara["userId"]), await headers_for(ali["userId"])

    [mine] = (await client.get("/api/v1/marketer/referrals", headers=ali_headers)).json()["items"]
    assert mine["phone"] == "+923155555555" and "email" not in mine and "vendorId" not in mine
    team = (await client.get("/api/v1/marketer/team", headers=ali_headers)).json()["items"]
    assert [item["id"] for item in team] == [ali["id"]]
    assert team[0]["parentId"] is None and "email" not in team[0]
    team = (await client.get("/api/v1/marketer/team", headers=sara_headers)).json()["items"]
    assert {item["id"] for item in team} == {sara["id"], ali["id"]}
    me = (await client.get("/api/v1/marketer/me", headers=ali_headers)).json()
    assert me["upline"] == [{"name": "Sara Khan", "depth": 1}]
    # Other roles have no marketer dashboard, and marketers have no admin console.
    assert (await client.get("/api/v1/marketer/me", headers=market["vendor"]["headers"])).status_code == 403
    assert (await client.get(ADMIN_URL, headers=ali_headers)).status_code == 403


async def test_link_visits_are_counted_once_a_day_without_crawlers(client, market):
    ali = await add_marketer(client, market, "Ali Raza", "03122222222", code="ALI")
    for _ in range(3):
        assert (await client.post("/api/v1/referrals/ali/visit")).status_code == 202
    await client.post("/api/v1/referrals/ALI/visit", headers={"User-Agent": "Googlebot/2.1"})
    foreign = await client.post("/api/v1/referrals/ALI/visit", headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403
    stats = (
        await client.get(f"{ADMIN_URL}/{ali['id']}/stats?days=7", headers=market["admin"]["headers"])
    ).json()
    assert stats["totals"]["visits"] == 1 and stats["days"][-1]["visits"] == 1
    [item] = (await listing(client, market))["items"]
    assert (item["stats"]["visits"], item["stats"]["visits30"]) == (1, 1)


async def test_existing_vendors_can_be_credited_moved_and_removed(client, market):
    headers = market["admin"]["headers"]
    sara = await add_marketer(client, market, "Sara Khan", "03111111111")
    ali = await add_marketer(client, market, "Ali Raza", "03122222222", parentId=sara["id"])
    unassigned = (
        await client.get("/api/v1/admin/referrals/unassigned?search=vendor2", headers=headers)
    ).json()
    assert [item["shopId"] for item in unassigned["items"]] == [market["vendor2"]["shop"]]
    assert (await listing(client, market))["unassignedVendors"] == 2

    credited = await client.post(
        "/api/v1/admin/referrals",
        headers=headers,
        json={"vendorId": market["vendor2"]["id"], "marketerId": ali["id"]},
    )
    assert credited.status_code == 201, credited.text
    referral = credited.json()
    # The fixture's store is already verified, so the referral counts as converted.
    assert referral["source"] == "admin" and referral["convertedAt"] is not None
    again = await client.post(
        "/api/v1/admin/referrals",
        headers=headers,
        json={"vendorId": market["vendor2"]["id"], "marketerId": sara["id"]},
    )
    assert again.status_code == 409

    moved = await client.put(
        f"/api/v1/admin/referrals/{referral['id']}", headers=headers, json={"marketerId": sara["id"]}
    )
    assert moved.status_code == 200 and (moved.json()["marketerId"], moved.json()["upline"]) == (
        sara["id"],
        [],
    )
    removed = await client.delete(f"/api/v1/admin/referrals/{referral['id']}", headers=headers)
    assert removed.status_code == 204
    moderator = await client.post(
        "/api/v1/admin/referrals",
        headers=market["moderator"]["headers"],
        json={"vendorId": market["vendor2"]["id"], "marketerId": sara["id"]},
    )
    assert moderator.status_code == 403


async def test_deleting_is_only_for_marketers_with_nothing_to_keep(client, market):
    headers = market["admin"]["headers"]
    sara = await add_marketer(client, market, "Sara Khan", "03111111111")
    ali = await add_marketer(client, market, "Ali Raza", "03122222222", parentId=sara["id"], code="ALI")
    assert (await client.delete(f"{ADMIN_URL}/{sara['id']}", headers=headers)).status_code == 409
    await register_vendor(client, "owner@example.com", "03133333333", code="ALI")
    assert (await client.delete(f"{ADMIN_URL}/{ali['id']}", headers=headers)).status_code == 409

    lone = await add_marketer(client, market, "Lone Ranger", "03166666666")
    assert (await client.delete(f"{ADMIN_URL}/{lone['id']}", headers=headers)).status_code == 204
    used = await add_marketer(client, market, "Used Account", "03177777777")
    await headers_for(used["userId"])
    assert (await client.delete(f"{ADMIN_URL}/{used['id']}", headers=headers)).status_code == 204
    async with Session() as db:
        # Never signed in: the account goes. Signed in before: it stays as a member account.
        assert await db.get(User, lone["userId"]) is None
        assert (await db.get(User, used["userId"])).role == "user"


async def test_the_users_screen_leaves_marketers_alone(client, market):
    ali = await add_marketer(client, market, "Ali Raza", "03122222222")
    body = {
        "fullName": "Ali",
        "email": "ali@example.com",
        "phone": "03122222222",
        "city": "Lahore",
        "role": "vendor",
    }
    response = await client.put(
        f"/api/v1/admin/users/{ali['userId']}", headers=market["admin"]["headers"], json=body
    )
    assert response.status_code == 403
    assert "Marketing" in response.json()["error"]["message"]
