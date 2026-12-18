from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, String, ForeignKey, text, DateTime, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from core.db_base import Base


class AdminAudit(Base):
    """Только добавление. Не обновлять и не удалять записи."""
    __tablename__ = "admin_audit"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    admin_tg_id: Mapped[int] = mapped_column(BigInteger, index=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    # SET NULL + копия tg_id: журнал переживает удаление пользователя
    target_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users_bot.id", ondelete="SET NULL"), index=True)
    target_tg_id: Mapped[int | None] = mapped_column(BigInteger, index=True)
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())