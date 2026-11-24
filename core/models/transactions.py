from datetime import datetime, timezone
from decimal import Decimal
from typing import List, Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    Text,
    func,

)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from core.db_base import Base



class Transactions(Base):

    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users_bot.id", ondelete="CASCADE"), index=True, nullable=False
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    type: Mapped[str] = mapped_column(String(10))
    category: Mapped[str] = mapped_column(String(50), index=True)
    description: Mapped[str | None] = mapped_column(String(255))
    text_check: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
        index=True,
    )

    items: Mapped[List["TransactionItems"]] = relationship(
        back_populates="transaction", cascade="all, delete-orphan"
    )
    batch_id: Mapped[str] = mapped_column(String(36), index=True, nullable=True)

    user = relationship("UserBot", back_populates="transactions")

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_transactions_amount_positive"),
    )


class TransactionItems(Base):

    __tablename__ = "transaction_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    transaction_id: Mapped[int] = mapped_column(
        ForeignKey("transactions.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(150))
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2))
    category: Mapped[Optional[str]] = mapped_column(String(50))

    transaction: Mapped["Transactions"] = relationship(back_populates="items")

    __table_args__ = (
        CheckConstraint("price >= 0", name="ck_transaction_items_price_positive"),
    )
