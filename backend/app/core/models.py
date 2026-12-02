"""Database tables."""

from datetime import date, datetime, timezone
from enum import Enum
from typing import Optional

from sqlalchemy import CheckConstraint
from sqlmodel import Field, SQLModel, UniqueConstraint


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class OrderStatus(str, Enum):
    awaiting_maker = "awaiting_maker"  # AI drafted it; maker must decide
    counter_offered = "counter_offered"  # maker proposed a change; retailer must reply
    approved = "approved"  # stock reserved, production booked
    in_production = "in_production"
    ready = "ready"
    delivered = "delivered"
    rejected = "rejected"


# Orders whose "to make" pairs still occupy production capacity
ACTIVE_PRODUCTION = (OrderStatus.approved, OrderStatus.in_production)


class Maker(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    phone: str = Field(index=True, unique=True)  # digits only, with country code, e.g. 919800000001
    place: str = ""
    buffer_days: int = 3
    min_order: int = 20
    language: str = "Marathi"  # for fixed WhatsApp messages: Marathi, Hindi or English


class Retailer(SQLModel, table=True):
    """A shop that orders from makers (the customer)."""

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    phone: str = Field(index=True, unique=True)  # digits only, with country code
    city: str = ""
    language: str = ""  # preferred: Marathi, Hindi or English
    created_at: datetime = Field(default_factory=utcnow)


class Product(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    maker_id: int = Field(foreign_key="maker.id", index=True)
    code: str  # short id the AI uses, e.g. "classic"
    name: str
    price_per_pair: int  # rupees
    pairs_per_day: int = 5  # production capacity for this design
    sizes: str = "6,7,8,9,10"

    def size_list(self) -> list[int]:
        return [int(s) for s in self.sizes.split(",") if s.strip()]


class Stock(SQLModel, table=True):
    # ready can never go below zero, whatever the code does (last line of defence against double booking)
    __table_args__ = (
        UniqueConstraint("product_id", "size"),
        CheckConstraint("ready >= 0", name="stock_ready_not_negative"),
    )
    id: Optional[int] = Field(default=None, primary_key=True)
    product_id: int = Field(foreign_key="product.id", index=True)
    size: int
    ready: int = 0


class Order(SQLModel, table=True):
    """One order per maker, with one OrderItem per design (a purchase order with lines).

    product_id, price_per_pair, requested_price, reserved_ready and to_make are from before orders had lines.
    They are kept so old databases (NOT NULL columns) keep working: product_id and price_per_pair mirror the
    first line, and nothing reads them for totals. Use OrderItem."""

    id: Optional[int] = Field(default=None, primary_key=True)
    code: str = Field(index=True, unique=True)  # "KS-1042"
    maker_id: int = Field(foreign_key="maker.id", index=True)
    product_id: int = Field(foreign_key="product.id")  # legacy: the first line's design
    retailer_id: Optional[int] = Field(default=None, foreign_key="retailer.id", index=True)
    retailer_name: str
    retailer_phone: str
    city: str = ""
    language: str = ""
    price_per_pair: int  # legacy: the first line's price
    status: OrderStatus = OrderStatus.awaiting_maker
    proposed_date: Optional[date] = None  # earliest date for all active lines (from the feasibility check)
    due_date: Optional[date] = None  # agreed date (after approval or counter offer)
    requested_price: Optional[int] = None  # legacy (now per line: OrderItem.requested_price)
    requested_date: Optional[date] = None  # shop's wished delivery date; the maker's "1" accepts it
    reserved_ready: int = 0  # all lines: pairs taken from stock on approval
    to_make: int = 0  # all lines: pairs booked into production on approval
    created_at: datetime = Field(default_factory=utcnow)


class ItemStatus(str, Enum):
    active = "active"
    declined = "declined"  # the maker can't make this design for this order (the rest goes ahead)


class OrderItem(SQLModel, table=True):
    """One design in an order: its price, the shop's wished price, and what approval reserved."""

    id: Optional[int] = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="order.id", index=True)
    product_id: int = Field(foreign_key="product.id", index=True)
    price_per_pair: int  # the list price when ordered, or the maker's counter offer price
    requested_price: Optional[int] = None  # shop's wished price per pair; the maker's "1" accepts it
    status: ItemStatus = ItemStatus.active
    decline_reason: str = ""
    proposed_date: Optional[date] = None  # earliest date for this design
    reserved_ready: int = 0  # pairs taken from stock on approval
    to_make: int = 0  # pairs booked into production on approval


class OrderLine(SQLModel, table=True):
    """Pairs of one size of one design in an order."""

    id: Optional[int] = Field(default=None, primary_key=True)
    order_id: int = Field(foreign_key="order.id", index=True)
    item_id: Optional[int] = Field(default=None, foreign_key="orderitem.id", index=True)  # None only before migration
    size: int
    qty: int


class AuditLog(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    ts: datetime = Field(default_factory=utcnow, index=True)
    maker_id: Optional[int] = Field(default=None, index=True)
    order_code: Optional[str] = Field(default=None, index=True)
    actor: str  # "AI agent", "System", "Maker", "Retailer"
    action: str  # short machine-readable verb, e.g. "order.approved"
    detail: str = ""


class Message(SQLModel, table=True):
    """Outbox and inbox of WhatsApp messages (stored even when WhatsApp sending is off)."""

    id: Optional[int] = Field(default=None, primary_key=True)
    ts: datetime = Field(default_factory=utcnow)
    direction: str  # "in" or "out"
    phone: str = Field(index=True)
    body: str
    order_code: Optional[str] = None
    delivered: bool = False


class Conversation(SQLModel, table=True):
    """Agent chat memory, one row per agent and phone: "sales:<phone>" or "ops:<phone>" (JSON messages)."""

    phone: str = Field(primary_key=True)
    maker_id: Optional[int] = None
    history: str = "[]"
    updated_at: datetime = Field(default_factory=utcnow)


class MakerSession(SQLModel, table=True):
    """A logged-in supplier. token = SHA-256 of the token the browser holds (never the token itself)."""

    token: str = Field(primary_key=True)
    maker_id: int = Field(foreign_key="maker.id")
    created_at: datetime = Field(default_factory=utcnow)


class AccountStatus(str, Enum):
    pending = "pending"  # signed up, waiting for the KarigarSetu team
    approved = "approved"  # can log in; linked to a Maker
    rejected = "rejected"


class SupplierAccount(SQLModel, table=True):
    """Website login for a maker (supplier): email + password, approved by an admin."""

    __tablename__ = "supplier_account"
    id: Optional[int] = Field(default=None, primary_key=True)
    maker_id: Optional[int] = Field(default=None, foreign_key="maker.id", index=True)  # set on approval
    name: str  # the person's name
    business_name: str  # becomes Maker.name on approval
    craft: str = ""
    town: str = ""  # becomes Maker.place
    phone: str = Field(index=True, unique=True)  # WhatsApp number, digits with country code
    email: str = Field(index=True, unique=True)  # lowercase
    password_hash: str  # bcrypt
    status: AccountStatus = AccountStatus.pending
    failed_logins: int = 0
    locked_until: Optional[datetime] = None
    created_at: datetime = Field(default_factory=utcnow)
    reviewed_at: Optional[datetime] = None


class ContactMessage(SQLModel, table=True):
    """Messages from the website contact form (also emailed to CONTACT_TO)."""

    __tablename__ = "contact_message"
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    email: str
    phone: str = ""
    message: str
    emailed: bool = False
    created_at: datetime = Field(default_factory=utcnow)


class AdminSession(SQLModel, table=True):
    __tablename__ = "admin_session"
    token: str = Field(primary_key=True)  # SHA-256 of the cookie value
    created_at: datetime = Field(default_factory=utcnow)
