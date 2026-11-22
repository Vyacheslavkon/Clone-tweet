from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text, Numeric, CheckConstraint, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy import Enum as SAEnum


from core.db_base import Base
from financial_bot.models import UserBot


class PlanCode(str, Enum):
    FREE = "free"
    TRIAL = "trial"
    PRO = "pro"


class SubscriptionStatus(str, Enum):
    ACTIVE = "active"
    EXPIRED = "expired"
    CANCELED = "canceled"


class PaymentProvider(str, Enum):
    SYSTEM = "system"  # Для free и trial
    TELEGRAM_STARS = "telegram_stars"
    YOOKASSA = "yookassa"
    STRIPE = "stripe"


class PaymentStatus(str, Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REFUNDED = "refunded"


def _enum_values(enum_cls: type[Enum]) -> list[str]:
    return [e.value for e in enum_cls]


class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[PlanCode] = mapped_column(
        SAEnum(
            PlanCode,
            native_enum=False,
            length=32,
            values_callable=_enum_values,
        ),
        unique=True,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(100))
    duration_days: Mapped[int] = mapped_column(Integer)
    currency: Mapped[str] = mapped_column(
        String(3), default="XTR", server_default="XTR", nullable=False
    )
    price_amount: Mapped[Decimal] = mapped_column(
        Numeric(precision=12, scale=2), default=Decimal("0.00"), server_default=text("0.00"))

    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))

    # {"voice_limit": 300, "weekly_reports_limit": 5, "monthly_reports_limit": 2, "charts": True}

    features: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        CheckConstraint("duration_days >= 0", name="ck_plans_duration_days_non_negative"),
        CheckConstraint("price_amount >= 0", name="ck_plans_price_amount_non_negative"),
    )


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users_bot.id", ondelete="CASCADE"), index=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id", ondelete="RESTRICT"))

    status: Mapped[SubscriptionStatus] = mapped_column(
        SAEnum(
            SubscriptionStatus,
            native_enum=False,
            length=20,
            values_callable=_enum_values,
        ),
        default=SubscriptionStatus.ACTIVE,
        index=True,
    )

    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    plan: Mapped["Plan"] = relationship("Plan", lazy="joined") # solution needed
    user: Mapped["UserBot"] = relationship("UserBot", back_populates="subscriptions")
    payments: Mapped[list["Payment"]] = relationship("Payment", back_populates="subscription")


    __table_args__ = (
        CheckConstraint("expires_at > starts_at", name="ck_subscriptions_expires_after_starts"),
        Index(
            "uq_user_active_subscription",
            "user_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),

    )


class Payment(Base):
    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users_bot.id", ondelete="CASCADE"), index=True
    )
    subscription_id: Mapped[int | None] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    provider: Mapped[PaymentProvider] = mapped_column(
        SAEnum(
            PaymentProvider,
            native_enum=False,
            length=32,
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    external_payment_id: Mapped[str] = mapped_column(String(255), nullable=False)

    amount: Mapped[Decimal] = mapped_column(Numeric(precision=12, scale=2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[PaymentStatus] = mapped_column(
        SAEnum(
            PaymentStatus,
            native_enum=False,
            length=20,
            values_callable=_enum_values,
        ),
        default=PaymentStatus.SUCCEEDED,
        index=True,
    )
    raw_payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    subscription: Mapped["Subscription | None"] = relationship(
        "Subscription", back_populates="payments"
    )

    __table_args__ = (
        CheckConstraint("amount >= 0", name="ck_payments_amount_non_negative"),
        UniqueConstraint(
            "provider", "external_payment_id", name="uq_payments_provider_external_id"
        ),
    )



class UsageQuota(Base):
    __tablename__ = "usage_quotas"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users_bot.id", ondelete="CASCADE"))

    period_key: Mapped[str] = mapped_column(String(32))

    voice_used: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    weekly_reports_used: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    monthly_reports_used: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    __table_args__ = (
        CheckConstraint("voice_used >= 0", name="ck_usage_quotas_voice_non_negative"),
        CheckConstraint(
            "weekly_reports_used >= 0", name="ck_usage_quotas_weekly_reports_non_negative"
        ),
        CheckConstraint(
            "monthly_reports_used >= 0", name="ck_usage_quotas_monthly_reports_non_negative"
        ),
        Index("uq_user_period_quota", "user_id", "period_key", unique=True),
    )
