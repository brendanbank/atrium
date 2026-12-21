# Copyright (c) 2026 Brendan Bank
# SPDX-License-Identifier: BSD-2-Clause

"""Regression tests for the December 2026 security review.

Each test pins one fix: email templates rendering in the Jinja
sandbox, 2FA that can't be skipped by enrolling a new factor or
editing the account on a password-only session, a cap on wrong 2FA
codes, and the rule that nobody can grant or act on more authority
than they hold.
"""

from __future__ import annotations

import pyotp
import pytest
from jinja2.exceptions import SecurityError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.models.auth_session import AuthSession
from app.models.rbac import Role
from tests.helpers import (
    login,
    login_partial,
    seed_admin,
    seed_super_admin,
    seed_user,
)

ADMIN_PW = "admin-pw-123"


async def _role_id(engine, code: str) -> int:
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        return (await s.execute(select(Role.id).where(Role.code == code))).scalar_one()


async def _enrol_totp(client, engine, email: str, password: str) -> str:
    """Enrol TOTP on a full session, then log out. Returns the secret."""
    await login(client, email, password, engine=engine)
    secret = (await client.post("/auth/totp/setup")).json()["secret"]
    r = await client.post("/auth/totp/confirm", json={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 204, r.text
    await client.post("/auth/jwt/logout")
    client.cookies.clear()
    return secret


# --------------------------------------------------------------------------- #
# Email templates                                                              #
# --------------------------------------------------------------------------- #


def test_email_templates_render_in_the_sandbox():
    from app.email.sender import _env

    payload = "{{ cycler.__init__.__globals__.os.name }}"
    with pytest.raises(SecurityError):
        _env.from_string(payload).render()
    # Ordinary templates still work, with autoescape on.
    out = _env.from_string("Hi {{ name }}").render(name="<b>x</b>")
    assert out == "Hi &lt;b&gt;x&lt;/b&gt;"


def test_user_context_exposes_no_password_hash():
    from app.email.sender import user_context

    class _U:
        id = 7
        email = "a@example.com"
        full_name = "A"
        preferred_language = "en"
        hashed_password = "secret-hash"

    ctx = user_context(_U())
    assert "hashed_password" not in ctx
    assert ctx["email"] == "a@example.com"


# --------------------------------------------------------------------------- #
# 2FA                                                                          #
# --------------------------------------------------------------------------- #


@pytest.mark.real_2fa
@pytest.mark.asyncio
async def test_partial_session_cannot_enrol_a_second_factor(client, engine):
    user = await seed_admin(engine)
    await _enrol_totp(client, engine, user.email, ADMIN_PW)

    # Password only: every enrolment route refuses, so the attacker
    # can't add their own factor and have the session promoted.
    await login_partial(client, user.email, ADMIN_PW)
    for path in (
        "/auth/webauthn/register/begin",
        "/auth/email-otp/setup",
        "/auth/totp/setup",
        "/auth/totp/disable",
    ):
        r = await client.post(path)
        assert r.status_code == 403, (path, r.text)
        assert r.json()["detail"]["code"] == "totp_required"
    r = await client.get("/users/me/context")
    assert r.status_code == 403


@pytest.mark.real_2fa
@pytest.mark.asyncio
async def test_partial_session_can_still_enrol_the_first_factor(client, engine):
    user = await seed_admin(engine)
    await login_partial(client, user.email, ADMIN_PW)
    r = await client.post("/auth/totp/setup")
    assert r.status_code == 200, r.text


@pytest.mark.real_2fa
@pytest.mark.asyncio
async def test_wrong_totp_codes_are_capped(client, engine):
    user = await seed_admin(engine)
    secret = await _enrol_totp(client, engine, user.email, ADMIN_PW)
    await login_partial(client, user.email, ADMIN_PW)

    wrong = "000000" if pyotp.TOTP(secret).now() != "000000" else "111111"
    for _ in range(5):
        r = await client.post("/auth/totp/verify", json={"code": wrong})
        assert r.status_code == 400
    # Budget spent: even the right code is refused for now.
    r = await client.post("/auth/totp/verify", json={"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 429
    assert r.json()["detail"]["code"] == "too_many_attempts"


@pytest.mark.real_2fa
@pytest.mark.asyncio
async def test_partial_session_cannot_patch_me(client, engine):
    user = await seed_admin(engine)
    await _enrol_totp(client, engine, user.email, ADMIN_PW)
    await login_partial(client, user.email, ADMIN_PW)

    r = await client.patch(
        "/users/me",
        json={"email": "attacker@example.com", "current_password": ADMIN_PW},
    )
    assert r.status_code == 403
    # Reading /users/me mid-login still works for the SPA's probe.
    assert (await client.get("/users/me")).status_code == 200


# --------------------------------------------------------------------------- #
# Password and email changes                                                   #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_password_change_needs_current_password(client, engine):
    user = await seed_user(engine)
    await login(client, user.email, "user-pw-123", engine=engine)

    r = await client.patch("/users/me", json={"password": "Brand-New-Pw-123!"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "current_password_invalid"

    r = await client.patch(
        "/users/me",
        json={"password": "Brand-New-Pw-123!", "current_password": "wrong"},
    )
    assert r.status_code == 400

    r = await client.patch(
        "/users/me",
        json={"password": "Brand-New-Pw-123!", "current_password": "user-pw-123"},
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_email_change_needs_current_password(client, engine):
    user = await seed_user(engine)
    await login(client, user.email, "user-pw-123", engine=engine)

    r = await client.patch("/users/me", json={"email": "new@example.com"})
    assert r.status_code == 400
    # Unchanged email (the profile form always sends it) is fine.
    r = await client.patch(
        "/users/me", json={"email": user.email, "full_name": "Renamed"}
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_password_change_ends_other_sessions(client, engine, asgi_app):
    import httpx

    user = await seed_user(engine)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=asgi_app), base_url="http://test"
    ) as other:
        await login(other, user.email, "user-pw-123", engine=engine)
        await login(client, user.email, "user-pw-123", engine=engine)
        assert (await other.get("/users/me/context")).status_code == 200

        r = await client.patch(
            "/users/me",
            json={"password": "Brand-New-Pw-123!", "current_password": "user-pw-123"},
        )
        assert r.status_code == 200, r.text
        assert (await other.get("/users/me/context")).status_code == 401
        assert (await client.get("/users/me/context")).status_code == 200


# --------------------------------------------------------------------------- #
# Admin can't reach super_admin                                                #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_admin_cannot_add_permissions_it_lacks_to_a_role(client, engine):
    await seed_admin(engine)
    await login(client, "admin@example.com", ADMIN_PW, engine=engine)
    admin_role = await _role_id(engine, "admin")
    current = (await client.get("/admin/roles")).json()
    perms = next(r["permissions"] for r in current if r["code"] == "admin")

    r = await client.patch(
        f"/admin/roles/{admin_role}",
        json={"permissions": [*perms, "user.impersonate"]},
    )
    assert r.status_code == 403
    r = await client.post(
        "/admin/roles",
        json={"code": "sneaky", "name": "Sneaky", "permissions": ["user.impersonate"]},
    )
    assert r.status_code == 403
    # Nor empty or delete the super_admin role.
    super_role = await _role_id(engine, "super_admin")
    r = await client.patch(f"/admin/roles/{super_role}", json={"permissions": []})
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_admin_cannot_invite_a_super_admin(client, engine):
    await seed_admin(engine)
    await login(client, "admin@example.com", ADMIN_PW, engine=engine)
    r = await client.post(
        "/invites",
        json={"email": "me2@example.com", "full_name": "Me", "role_codes": ["super_admin"]},
    )
    assert r.status_code == 403
    r = await client.post(
        "/invites",
        json={"email": "me3@example.com", "full_name": "Me", "role_codes": ["nope"]},
    )
    assert r.status_code == 422
    r = await client.post(
        "/invites",
        json={"email": "me4@example.com", "full_name": "Me", "role_codes": ["user"]},
    )
    assert r.status_code == 201, r.text


@pytest.mark.asyncio
async def test_signup_default_role_is_bounded(client, engine):
    await seed_admin(engine)
    await login(client, "admin@example.com", ADMIN_PW, engine=engine)
    for code in ("super_admin", "admin"):
        r = await client.put(
            "/admin/app-config/auth",
            json={"allow_signup": True, "signup_default_role_code": code},
        )
        assert r.status_code == 400, (code, r.text)
    r = await client.put(
        "/admin/app-config/auth",
        json={"allow_signup": True, "signup_default_role_code": "user"},
    )
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_admin_cannot_act_on_a_super_admin(client, engine):
    sa = await seed_super_admin(engine)
    await seed_admin(engine)
    await login(client, "admin@example.com", ADMIN_PW, engine=engine)

    r = await client.patch(f"/admin/users/{sa.id}", json={"email": "attacker@example.com"})
    assert r.status_code == 403
    r = await client.post(f"/admin/users/{sa.id}/totp/reset")
    assert r.status_code == 403
    r = await client.post(f"/admin/users/{sa.id}/password-reset")
    assert r.status_code == 403
    r = await client.delete(f"/admin/users/{sa.id}/permanent")
    assert r.status_code == 403


@pytest.mark.asyncio
async def test_host_bundle_url_must_be_same_origin(client, engine):
    await seed_admin(engine)
    await login(client, "admin@example.com", ADMIN_PW, engine=engine)
    for bad in (
        "https://evil.example/x.js",
        "//evil.example/x.js",
        "data:text/javascript,alert(1)",
        "javascript:alert(1)",
    ):
        r = await client.put("/admin/app-config/system", json={"host_bundle_url": bad})
        assert r.status_code == 400, (bad, r.text)
    r = await client.put(
        "/admin/app-config/system", json={"host_bundle_url": "/host/main.js"}
    )
    assert r.status_code == 200, r.text


# --------------------------------------------------------------------------- #
# Impersonation                                                                #
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_impersonator_cookie_is_useless_in_another_session(client, engine):
    """A super_admin impersonates and then logs out instead of stopping.
    The next person to log in on that browser must not be able to stop
    the impersonation and inherit the super_admin."""
    sa = await seed_super_admin(engine)
    target = await seed_user(engine)
    other = await seed_user(engine, email="other@example.com")
    await login(client, sa.email, "super-pw-123", engine=engine)
    r = await client.post(f"/admin/users/{target.id}/impersonate")
    assert r.status_code == 200, r.text
    impersonator = client.cookies.get("atrium_impersonator")
    assert impersonator

    await client.post("/auth/jwt/logout")
    client.cookies.delete("atrium_auth")
    await login(client, other.email, "user-pw-123", engine=engine)
    client.cookies.set("atrium_impersonator", impersonator)

    r = await client.post("/admin/impersonate/stop")
    assert r.status_code == 400
    ctx = (await client.get("/users/me/context")).json()
    assert ctx["email"] == other.email
    assert ctx["impersonating_from"] is None


@pytest.mark.asyncio
async def test_stop_needs_the_actors_original_session(client, engine):
    sa = await seed_super_admin(engine)
    target = await seed_user(engine)
    await login(client, sa.email, "super-pw-123", engine=engine)
    assert (await client.post(f"/admin/users/{target.id}/impersonate")).status_code == 200

    # The super_admin's own session gets revoked (logout-all elsewhere).
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        from sqlalchemy import update

        await s.execute(
            update(AuthSession)
            .where(AuthSession.user_id == sa.id)
            .values(revoked_at=AuthSession.issued_at)
        )
        await s.commit()

    r = await client.post("/admin/impersonate/stop")
    assert r.status_code == 400


# --------------------------------------------------------------------------- #
# Settings                                                                     #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "jwt_secret",
    ["change-me-to-a-long-random-string", "short-secret"],
)
def test_prod_refuses_placeholder_or_short_secrets(monkeypatch, jwt_secret):
    from app.settings import Settings

    monkeypatch.setenv("ENVIRONMENT", "prod")
    monkeypatch.setenv("APP_SECRET_KEY", "a" * 40)
    monkeypatch.setenv("JWT_SECRET", jwt_secret)
    monkeypatch.setenv("SECRET_ENCRYPTION_KEY", "ab" * 32)
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings()
