from datetime import datetime
from decimal import Decimal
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
    text, Numeric, CheckConstraint, UniqueConstraint, Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship


from core.db_base import Base
from core.models.enums import PlanCode, SubscriptionStatus, PaymentProvider, PaymentStatus, UsageMetric, RefundStatus
from core.models.user import UserBot
from core.models.enums import _enum



class Plan(Base):
    __tablename__ = "plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[PlanCode] = mapped_column(
        _enum(PlanCode, "plan_code"),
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
        _enum(SubscriptionStatus, "subscription_status"),
        default=SubscriptionStatus.ACTIVE, index=True,

    )

    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    plan: Mapped["Plan"] = relationship("Plan", lazy="raise")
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
        ForeignKey("users_bot.id", ondelete="RESTRICT"), index=True
    )
    subscription_id: Mapped[int | None] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="SET NULL"), nullable=True, index=True
    )
    provider: Mapped[PaymentProvider] = mapped_column(
        _enum(PaymentProvider, "payment_provider"),
        nullable=False,
    )
    external_payment_id: Mapped[str] = mapped_column(String(255), nullable=False)

    amount: Mapped[Decimal] = mapped_column(Numeric(precision=12, scale=2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    status: Mapped[PaymentStatus] = mapped_column(
        _enum(PaymentStatus, "payment_status"),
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



class UsageCounter(Base):

    __tablename__ = "usage_counters"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users_bot.id", ondelete="CASCADE"))
    period_key: Mapped[str] = mapped_column(String(32), nullable=False)
    metric: Mapped[UsageMetric] = mapped_column(
        _enum(UsageMetric, "usage_metric"),

        nullable=False,
    )
    used: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    __table_args__ = (
        UniqueConstraint("user_id", "period_key", "metric", name="uq_usage_user_period_metric"),
        CheckConstraint("used >= 0", name="ck_usage_used_nonneg"),
    )


# move models is UserBot, Transactions.

class PaymentEvent(Base):
    __tablename__ = "payment_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    provider: Mapped[PaymentProvider] = mapped_column(_enum(PaymentProvider, "payment_provider"))
    external_id: Mapped[str] = mapped_column(String(255))
    payload: Mapped[dict] = mapped_column(JSONB)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text)
    alerted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (UniqueConstraint("provider", "external_id", name="uq_payment_events_ext"),)


class RefundRequest(Base):
    __tablename__ = "refund_requests"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id", ondelete="RESTRICT"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users_bot.id", ondelete="RESTRICT"), index=True)
    status: Mapped[RefundStatus] = mapped_column(
        _enum(RefundStatus, "refund_status"), default=RefundStatus.PENDING, index=True)
    eligibility_ok: Mapped[bool] = mapped_column(Boolean)           # результат refund_eligibility на момент заявки
    eligibility_reason: Mapped[str] = mapped_column(String(32))
    user_comment: Mapped[str | None] = mapped_column(String(500))
    decided_by_tg_id: Mapped[int | None] = mapped_column(BigInteger)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        # не больше одной открытой заявки на платёж
        Index("uq_refund_pending_per_payment", "payment_id", unique=True,
              postgresql_where=text("status = 'pending'")),
    )