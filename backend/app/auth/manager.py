# Copyright (c) 2026 Brendan Bank
# SPDX-License-Identifier: BSD-2-Clause

from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from fastapi_users import BaseUserManager, IntegerIDMixin

from app.auth.db import SQLAlchemyUserDatabase, get_user_db
from app.logging import log
from app.models.auth import User
from app.settings import get_settings


class UserManager(IntegerIDMixin, BaseUserManager[User, int]):
    """Handles hashing, password reset, email verification tokens.

    Secrets for reset + verify tokens come from settings; they're
    short-lived signed tokens separate from JWT access tokens.
    """

    @property
    def reset_password_token_secret(self) -> str:
        return get_settings().app_secret_key

    @property
    def verification_token_secret(self) -> str:
        return get_settings().app_secret_key

    async def on_after_register(self, user: User, request: Request | None = None) -> None:
        log.info("user.registered", user_id=user.id, email=user.email)

    async def authenticate(
        self, credentials: OAuth2PasswordRequestForm
    ) -> User | None:
        """Wrap stock fastapi-users auth with the verification gate.

        When ``auth.require_email_verification`` is True we refuse
        login for any user whose ``email_verified_at`` is None.
        Returning ``None`` causes fastapi-users to surface a 400, which
        the frontend already handles for bad credentials (CLAUDE.md
        gotcha #4) — collapsing both into one error keeps the
        attacker's view ambiguous.

        Service accounts (``is_service_account=True``) are refused
        unconditionally: they exist to hold PATs, never to log in
        interactively. Same 400 bucket as other refusals so an
        attacker can't use the response to discriminate
        service-account emails from human ones.

        We log a clear ``user.login_refused.*`` line so an
        operator can grep for legitimate users hitting these gates.
        """
        user = await super().authenticate(credentials)
        if user is None:
            return None
        if user.is_service_account:
            log.info(
                "user.login_refused.service_account",
                user_id=user.id,
                email=user.email,
            )
            return None

        # Lazy import keeps the auth namespace cost off the hot path
        # for the (rare) case where credentials don't match. Reuse the
        # request-bound session that backs ``user_db`` rather than
        # opening a new one — the conftest ``client`` fixture overrides
        # ``get_session`` to point at the test engine, and a fresh
        # ``get_session_factory()`` would bypass that.
        from app.services.app_config import AuthConfig, get_namespace

        cfg = await get_namespace(self.user_db.session, "auth")
        if (
            isinstance(cfg, AuthConfig)
            and cfg.require_email_verification
            and user.email_verified_at is None
            # Pre-existing accounts created via invite have
            # ``is_verified=True`` set on accept, so we honour that as
            # the legacy verification signal — otherwise flipping the
            # gate on would lock everyone out.
            and not user.is_verified
        ):
            log.info(
                "user.login_refused.unverified",
                user_id=user.id,
                email=user.email,
            )
            return None
        return user

    async def on_after_login(
        self,
        user: User,
        request: Request | None = None,
        response=None,
    ) -> None:
        """Audit every successful login. Best-effort: we write with a
        fresh session so a failure here doesn't block the login itself."""
        try:
            from app.db import get_session_factory
            from app.services.audit import record

            async with get_session_factory()() as s:
                await record(
                    s,
                    actor_user_id=user.id,
                    entity="user",
                    entity_id=user.id,
                    action="login",
                    diff=None,
                )
                await s.commit()
        except Exception as exc:
            log.warning("audit.login_write_failed", error=str(exc))

    async def on_after_forgot_password(
        self, user: User, token: str, request: Request | None = None
    ) -> None:
        # Only the fact of the request is logged — never the token
        # itself. Anyone with read access to application logs would
        # otherwise be able to hijack the account. If SMTP is
        # misconfigured and a reset is stuck, regenerate via the
        # admin UI rather than plucking the token from logs.
        log.info(
            "user.password_reset_requested",
            user_id=user.id,
            email=user.email,
        )
        # Deliver the reset link. Wrapped so a broken SMTP config can't
        # surface as a 500 on /auth/forgot-password (which is called
        # unauthenticated and would leak the failure).
        from app.db import get_session_factory
        from app.email.sender import send_and_log, user_context
        from app.settings import get_settings

        reset_url = (
            f"{get_settings().app_base_url.rstrip('/')}/reset-password?token={token}"
        )
        try:
            async with get_session_factory()() as s:
                await send_and_log(
                    s,
                    template="password_reset",
                    to=[user.email],
                    context={
                        "user": user_context(user),
                        "reset_url": reset_url,
                        "recipient": {
                            "email": user.email.lower(),
                            "full_name": user.full_name or "",
                        },
                    },
                    locale=user.preferred_language or "en",
                )
                await s.commit()
        except Exception as exc:
            log.warning(
                "password_reset.email_failed",
                user_id=user.id,
                email=user.email,
                error=str(exc),
            )

    async def on_after_request_verify(
        self, user: User, token: str, request: Request | None = None
    ) -> None:
        # Token deliberately omitted from the log — see the note in
        # on_after_forgot_password.
        log.info(
            "user.verify_requested",
            user_id=user.id,
            email=user.email,
        )

    async def update(
        self,
        user_update: Any,
        user: User,
        safe: bool = False,
        request: Request | None = None,
    ) -> User:
        """Require the current password to change the password or email.

        Without it, anyone holding a session cookie (a shared computer,
        a stolen cookie) could take the account over by pointing the
        email at themselves and running a password reset.
        """
        data = user_update.model_dump(exclude_unset=True)
        changing_password = data.get("password") is not None
        new_email = data.get("email")
        changing_email = (
            new_email is not None and new_email.lower() != user.email.lower()
        )
        if changing_password or changing_email:
            current = data.get("current_password") or ""
            verified, _ = self.password_helper.verify_and_update(
                current, user.hashed_password
            )
            if not current or not verified:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={"code": "current_password_invalid"},
                )
        return await super().update(user_update, user, safe, request)

    async def on_after_update(
        self,
        user: User,
        update_dict: dict[str, Any],
        request: Request | None = None,
    ) -> None:
        # A changed password or email ends every other session, so an
        # attacker who already had one is logged out along with them.
        if "password" in update_dict or "email" in update_dict:
            await _revoke_sessions(
                self.user_db.session,
                user.id,
                keep_sid=_sid_from_request(request),
            )

    async def on_after_reset_password(
        self, user: User, request: Request | None = None
    ) -> None:
        # A reset is how a user recovers a compromised account, so it
        # must log out every existing session, the attacker's included.
        await _revoke_sessions(self.user_db.session, user.id, keep_sid=None)
        log.info("user.password_reset", user_id=user.id)

    async def validate_password(self, password: str, user: Any) -> None:
        # The configurable policy supersedes the old hardcoded floor —
        # ``password_min_length`` defaults to 8 so existing behaviour is
        # preserved when no auth namespace row exists yet.
        from app.services.password_policy import (
            validate_password_against_policy,
        )

        await validate_password_against_policy(
            self.user_db.session, password
        )


def _sid_from_request(request: Request | None) -> str | None:
    if request is None:
        return None
    token = request.cookies.get("atrium_auth")
    if not token:
        return None
    import jwt as pyjwt

    try:
        return pyjwt.decode(token, options={"verify_signature": False}).get("sid")
    except Exception:
        return None


async def _revoke_sessions(session: Any, user_id: int, keep_sid: str | None) -> None:
    from datetime import UTC, datetime

    from sqlalchemy import update

    from app.models.auth_session import AuthSession

    stmt = (
        update(AuthSession)
        .where(AuthSession.user_id == user_id, AuthSession.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC).replace(tzinfo=None))
    )
    if keep_sid is not None:
        stmt = stmt.where(AuthSession.session_id != keep_sid)
    await session.execute(stmt)
    await session.commit()


async def get_user_manager(
    user_db: SQLAlchemyUserDatabase = Depends(get_user_db),
):
    yield UserManager(user_db)
