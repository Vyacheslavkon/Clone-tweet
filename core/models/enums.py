from enum import Enum
from sqlalchemy import Enum as SAEnum

class PlanCode(str, Enum):
    FREE = "free"
    TRIAL = "trial"
    PRO = "pro"


class SubscriptionStatus(str, Enum):
    ACTIVE = "active"
    EXPIRED = "expired"
    CANCELED = "canceled"
    REFUNDED = "refunded"


class UsageMetric(str, Enum):
    VOICE = "voice"
    AI_WEEKLY = "weekly_report"
    AI_MONTHLY = "monthly_report"


class PaymentProvider(str, Enum):
    SYSTEM = "system"
    TELEGRAM_STARS = "telegram_stars"
    YOOKASSA = "yookassa"
    STRIPE = "stripe"


class PaymentStatus(str, Enum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    REFUNDED = "refunded"


class RefundStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    PROCESSING = "processing"


def _enum(e: type[Enum], name: str):

    return SAEnum(e, name=name, native_enum=False, length=32,
                  values_callable=lambda x: [m.value for m in x])