"""Pieces shared by the order endpoints: request bodies used in several places, and the order view."""

from pydantic import BaseModel, Field
from sqlmodel import Session, select

from ..core.models import AuditLog, Message, Order, OrderStatus
from ..services import orders


class Line(BaseModel):
    size: int
    qty: int = Field(gt=0)


class RetailerReplyIn(BaseModel):
    accept: bool


def order_view(session: Session, o: Order, detail: bool = False) -> dict:
    """An order with its lines (one per design). product_*, lines and price_per_pair describe the first active
    line, for older clients; totals cover all active lines."""
    lines = orders.lines_of(session, o)
    live = [ln for ln in lines if ln.active] or lines
    first = live[0] if live else None
    d = {
        "code": o.code,
        "status": o.status,
        "retailer_name": o.retailer_name,
        "retailer_phone": o.retailer_phone,
        "city": o.city,
        "language": o.language,
        "items": [
            {
                "product_code": ln.product.code,
                "product_name": ln.product.name,
                "lines": [{"size": s, "qty": q} for s, q in sorted(ln.lines.items())],
                "pairs": ln.pairs,
                "price_per_pair": ln.item.price_per_pair,
                "total_price": ln.total,
                "requested_price": ln.item.requested_price,
                "status": ln.item.status,
                "decline_reason": ln.item.decline_reason,
                "reserved_ready": ln.item.reserved_ready,
                "to_make": ln.item.to_make,
                "proposed_date": ln.item.proposed_date,
            }
            for ln in lines
        ],
        "designs": len([ln for ln in lines if ln.active]),
        "product_code": first.product.code if first else None,
        "product_name": " + ".join(ln.product.name for ln in live),
        "lines": [{"size": s, "qty": q} for s, q in sorted(first.lines.items())] if first else [],
        "total_pairs": orders.order_pairs(session, o),
        "price_per_pair": first.item.price_per_pair if first else None,
        "total_price": orders.order_total(session, o),
        "requested_price": first.item.requested_price if first else None,
        "requested_date": o.requested_date,
        "proposed_date": o.proposed_date,
        "due_date": o.due_date,
        "reserved_ready": o.reserved_ready,
        "to_make": o.to_make,
        "created_at": o.created_at,
    }
    if detail:
        if o.status in (OrderStatus.awaiting_maker, OrderStatus.counter_offered):
            d["feasibility"] = orders.feasibility_of(session, o)
        d["audit"] = session.exec(select(AuditLog).where(AuditLog.order_code == o.code).order_by(AuditLog.ts)).all()
        d["messages"] = session.exec(select(Message).where(Message.order_code == o.code).order_by(Message.ts)).all()
    return d
