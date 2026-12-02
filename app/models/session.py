from datetime import datetime

from sqlalchemy import DateTime, Index, String, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.models._mixins import CreatedAtMixin, UUIDPrimaryKeyMixin


class LoginState(CreatedAtMixin, Base):
    """One login in flight, across the redirect to Kanidm: its PKCE verifier and nonce, keyed by its state. Used once,
    and only within minutes of being made (app/services/sessions.py)."""

    __tablename__ = "login_states"

    state: Mapped[str] = mapped_column(String, primary_key=True)
    code_verifier: Mapped[str] = mapped_column(String, nullable=False)
    nonce: Mapped[str] = mapped_column(String, nullable=False)
    # sha256 of the random value in the browser's login cookie: the callback must come from the browser that started.
    browser_hash: Mapped[str] = mapped_column(String, nullable=False)
    # Where to go after login: a path on sharpwire, never another site.
    next_path: Mapped[str] = mapped_column(String, nullable=False, default="/", server_default=text("'/'"))


class UserSession(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    """A person logged in through Kanidm. The cookie holds a random token; only its sha256 is stored, so a leaked
    table logs nobody in. `csrf_token` must come with every change the session asks for."""

    __tablename__ = "user_sessions"
    __table_args__ = (
        Index("uq_user_sessions_token_hash", "token_hash", unique=True),
        Index("ix_user_sessions_expires_at", "expires_at"),
    )

    token_hash: Mapped[str] = mapped_column(String, nullable=False)
    csrf_token: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String)
    user_agent: Mapped[str | None] = mapped_column(String)
    # Never shown: the person's id at the issuer, for matching a person whose name changed.
    subject: Mapped[str] = mapped_column(String, nullable=False)
