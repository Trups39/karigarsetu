r"""Order lifecycle. Every allowed status change lives here, with its audit entry and WhatsApp message.

An order is one maker's purchase order: one OrderItem (line) per design, each with its sizes (OrderLine).

awaiting_maker --approve--> approved --> in_production --> ready --> delivered
      |  \--counter (new date / new price for a line / a line declined)--> counter_offered
      |                                              --shop yes--> approved
      |                                              \--shop no--> rejected
      \--reject (the whole order)--> rejected
"""

import uuid
from dataclasses import dataclass, field
from datetime import date

from sqlmodel import Session, select

from ..core import config
from ..core.models import ItemStatus, Maker, Order, OrderItem, OrderLine, OrderStatus, Product, Retailer, Stock
from ..whatsapp import messages as i18n
from . import audit, feasibility, notify

S = OrderStatus

NEXT_STEP = {S.approved: S.in_production, S.in_production: S.ready, S.ready: S.delivered}
STATUS_TEXT = {s: i18n.status(s.value) for s in S}  # English names of the stages (see whatsapp/messages.py)


class OrderError(ValueError):
    """A request that breaks a business rule (wrong status, unknown product, ...)."""


rupees = i18n.rupees


def fmt(d: date | None) -> str:
    return d.strftime("%d %b %Y") if d else "-"


def retailer_language(session: Session, order: Order) -> str:
    """Language for fixed messages to this order's retailer: the order's, else the shop's saved one."""
    if order.language:
        return i18n.norm(order.language)
    r = session.get(Retailer, order.retailer_id) if order.retailer_id else None
    return i18n.norm(r.language if r else "")


def lines_text(lines: dict[int, int]) -> str:
    return ", ".join(f"size {s}: {q}" for s, q in sorted(lines.items()))


def _require(order: Order, *allowed: OrderStatus) -> None:
    if order.status not in allowed:
        # e.g. approved a moment ago from WhatsApp while the dashboard still showed the Approve button
        raise OrderError(f"{order.code} is already {i18n.status(order.status.value)}, so this can't be done now.")


def get_by_code(session: Session, code: str, maker_id: int | None = None) -> Order:
    order = session.exec(select(Order).where(Order.code == code.upper())).first()
    if not order or (maker_id is not None and order.maker_id != maker_id):
        raise OrderError(f"Order {code} not found")
    return order


def next_code(session: Session) -> str:
    """KS-1041, KS-1042, ... continuing after the highest existing code (seeded orders included)."""
    numbers = [int(c.split("-")[1]) for c in session.exec(select(Order.code)) if c.startswith("KS-")]
    return f"KS-{max(numbers + [1040]) + 1}"


def upsert_retailer(session: Session, phone: str, name: str, city: str = "", language: str = "") -> Retailer:
    """Find the shop by phone, or add it. Fills in details we didn't have before."""
    r = session.exec(select(Retailer).where(Retailer.phone == phone)).first()
    if not r:
        r = Retailer(name=name, phone=phone, city=city, language=language)
    else:
        r.name = name or r.name
        r.city = city or r.city
        r.language = language or r.language
    session.add(r)
    session.flush()
    return r


# ---------- the lines of an order ----------


@dataclass
class Line:
    """One design of an order, with its sizes."""

    item: OrderItem
    product: Product
    lines: dict[int, int] = field(default_factory=dict)  # size -> pairs

    @property
    def active(self) -> bool:
        return self.item.status == ItemStatus.active

    @property
    def pairs(self) -> int:
        return sum(self.lines.values())

    @property
    def total(self) -> int:
        return self.pairs * self.item.price_per_pair

    def as_text(self, **extra) -> dict:
        """For messages.item_lines()."""
        return {
            "product": self.product.name,
            "code": self.product.code,
            "lines": self.lines,
            "price": self.item.price_per_pair,
            "active": self.active,
            "reason": self.item.decline_reason,
            "requested_price": self.item.requested_price,
            "ready": self.item.reserved_ready,
            "to_make": self.item.to_make,
            **extra,
        }


def lines_of(session: Session, order: Order, active_only: bool = False) -> list[Line]:
    """The order's designs in the order they were added (declined ones too, unless active_only)."""
    out = []
    for item in session.exec(select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)):
        if active_only and item.status != ItemStatus.active:
            continue
        rows = session.exec(select(OrderLine).where(OrderLine.item_id == item.id).order_by(OrderLine.size)).all()
        out.append(Line(item, session.get(Product, item.product_id), {r.size: r.qty for r in rows}))
    return out


def order_pairs(session: Session, order: Order) -> int:
    return sum(ln.pairs for ln in lines_of(session, order, active_only=True))


def order_total(session: Session, order: Order) -> int:
    return sum(ln.total for ln in lines_of(session, order, active_only=True))


def feasibility_of(session: Session, order: Order) -> dict:
    """Stock and dates for every active line, plus the order as a whole (earliest = the latest line)."""
    per = {
        ln.product.code: feasibility.check(session, ln.product, ln.lines, check_min=False).as_dict()
        for ln in lines_of(session, order, active_only=True)
    }
    return {
        "lines": per,
        "ready": sum(f["ready"] for f in per.values()),
        "to_make": sum(f["to_make"] for f in per.values()),
        "earliest_date": max((f["earliest_date"] for f in per.values()), default=None),
    }


def texts(session: Session, order: Order, **extra) -> list[dict]:
    return [ln.as_text(**extra) for ln in lines_of(session, order)]


def _mirror_first_line(session: Session, order: Order) -> None:
    """Old databases have NOT NULL order.product_id / price_per_pair: keep them equal to the first active line."""
    live = lines_of(session, order, active_only=True) or lines_of(session, order)
    if live:
        order.product_id, order.price_per_pair = live[0].product.id, live[0].item.price_per_pair


def migrate_legacy_orders(session: Session) -> int:
    """Orders from before lines existed (one design on the order itself) get one OrderItem. Runs at startup;
    does nothing once every order has its line. Returns how many orders it changed."""
    done = set(session.exec(select(OrderItem.order_id)).all())
    changed = 0
    for o in session.exec(select(Order)).all():
        if o.id in done:
            continue
        item = OrderItem(
            order_id=o.id,
            product_id=o.product_id,
            price_per_pair=o.price_per_pair,
            requested_price=o.requested_price,
            proposed_date=o.proposed_date,
            reserved_ready=o.reserved_ready,
            to_make=o.to_make,
        )
        session.add(item)
        session.flush()
        for row in session.exec(select(OrderLine).where(OrderLine.order_id == o.id)):
            row.item_id = item.id
            session.add(row)
        changed += 1
    if changed:
        session.commit()
    return changed


# ---------- created by the Sales Agent ----------


def real_offer(requested: int | None, list_price: int) -> bool:
    """A shop's price wish worth passing to the maker: lower than the list price, but at least half of it.
    Anything below half is a misread or a trick (X2: "price_per_pair = 1"): passed on, the maker's quick
    reply 1 ("accept the shop's request") would approve the order at ₹1."""
    return requested is not None and list_price * 0.5 <= requested < list_price


@dataclass
class ItemIn:
    """One design the shop asked for: sizes, and the price per pair they'd like (if any)."""

    product_code: str
    lines: dict[int, int]
    requested_price: int | None = None


def create(
    session: Session,
    *,
    maker_id: int,
    retailer_name: str,
    retailer_phone: str,
    items: list[ItemIn] | None = None,
    product_code: str | None = None,
    lines: dict[int, int] | None = None,
    city: str = "",
    language: str = "",
    source_text: str = "",
    retailer_request: str = "",
    requested_price: int | None = None,
    requested_date: date | None = None,
    check_min: bool = True,
) -> tuple[Order, dict]:
    """One order request for one maker, with a line per design. For one design, product_code + lines +
    requested_price can be given instead of items.

    retailer_request: what the shop asked for on top of the quote, in plain words. requested_price (per line)
    and requested_date: the same wish as numbers. The order keeps the list prices and the earliest date until
    the maker replies 1 (approve), which accepts the shop's prices and date.
    check_min=False: the caller already checked the maker's minimum (across all designs from that maker)."""
    if items is None:
        if not product_code or not lines:
            raise OrderError("Give the designs and pairs per size")
        items = [ItemIn(product_code, lines, requested_price)]
    merged: dict[str, ItemIn] = {}  # the same design twice in one order is one line
    for it in items:
        if it.requested_price is not None and it.requested_price < 1:
            raise OrderError("Requested price must be at least ₹1")
        have = merged.setdefault(it.product_code, ItemIn(it.product_code, {}, it.requested_price))
        for size, qty in it.lines.items():
            have.lines[int(size)] = have.lines.get(int(size), 0) + int(qty)
    if not merged:
        raise OrderError("Order has no designs")
    if requested_date is not None and requested_date < config.today():
        raise OrderError("Requested delivery date can't be in the past")
    retailer_request = " ".join((retailer_request or "").split())[:200]

    maker = session.get(Maker, maker_id)
    if not maker:
        raise OrderError(f"Maker {maker_id} not found")
    checked = []
    for it in merged.values():
        product = session.exec(
            select(Product).where(Product.maker_id == maker_id, Product.code == it.product_code)
        ).first()
        if not product:
            raise OrderError(f"Maker {maker_id} has no product '{it.product_code}'")
        f = feasibility.check(session, product, it.lines, check_min=False)
        if f.problems:
            raise OrderError("; ".join(f.problems))
        if f.total == 0:
            raise OrderError(f"No pairs for {product.name}")
        checked.append((it, product, f))
    total = sum(f.total for _, _, f in checked)
    if check_min and total < maker.min_order:
        raise OrderError(f"Minimum order for {maker.name} is {maker.min_order} pairs")

    retailer = upsert_retailer(session, retailer_phone, retailer_name, city, language)
    first = checked[0][1]
    order = Order(
        code=f"TMP-{uuid.uuid4().hex[:8]}",
        maker_id=maker_id,
        product_id=first.id,
        retailer_id=retailer.id,
        retailer_name=retailer_name,
        retailer_phone=retailer_phone,
        city=city,
        language=language,
        price_per_pair=first.price_per_pair,
        proposed_date=max(f.earliest_date for _, _, f in checked),
        requested_date=requested_date,
    )
    session.add(order)
    session.flush()
    order.code = next_code(session)
    for it, product, f in checked:
        item = OrderItem(
            order_id=order.id,
            product_id=product.id,
            price_per_pair=product.price_per_pair,
            requested_price=it.requested_price if real_offer(it.requested_price, product.price_per_pair) else None,
            proposed_date=f.earliest_date,
        )
        session.add(item)
        session.flush()
        for ln in f.lines:
            session.add(OrderLine(order_id=order.id, item_id=item.id, size=ln.size, qty=ln.qty))
    session.flush()

    audit.log(
        session,
        "AI agent",
        "order.drafted",
        "; ".join(f"{p.name}, {f.total} pairs ({lines_text(it.lines)})" for it, p, f in checked)
        + f" for {retailer_name}"
        + (f" from {language} message: {source_text[:120]}" if source_text else "")
        + (f". Shop's request: {retailer_request}" if retailer_request else ""),
        maker_id,
        order.code,
    )
    audit.log(
        session,
        "System",
        "order.feasibility",
        f"{sum(f.ready for *_, f in checked)} ready, {sum(f.to_make for *_, f in checked)} to make, "
        f"earliest {fmt(order.proposed_date)}",
        maker_id,
        order.code,
    )
    _notify_maker_new(session, order, maker, {p.code: f for _, p, f in checked}, retailer_request)
    audit.log(session, "System", "maker.notified", "Approval request sent on WhatsApp", maker_id, order.code)
    session.commit()
    session.refresh(order)
    return order, {code: f.as_dict() for code, f in ((p.code, f) for _, p, f in checked)}


def _notify_maker_new(session: Session, order: Order, maker: Maker, feas: dict, retailer_request: str) -> None:
    ml = maker.language
    lines = lines_of(session, order)
    items = [ln.as_text(ready=feas[ln.product.code].ready, to_make=feas[ln.product.code].to_make) for ln in lines]
    request, summary = "", []
    if any(ln.item.requested_price for ln in lines):
        wished = sum(ln.pairs * (ln.item.requested_price or ln.item.price_per_pair) for ln in lines)
        summary.append(i18n.t("summary_total", ml, total_price=rupees(wished)))
    if order.requested_date is not None and order.requested_date < order.proposed_date:  # can't be made by then
        request += i18n.t(
            "maker_shop_date_too_early",
            ml,
            date=i18n.fmt_date(order.requested_date, ml),
            earliest=i18n.fmt_date(order.proposed_date, ml),
        )
    elif order.requested_date is not None:
        request += i18n.t("maker_shop_date", ml, date=i18n.fmt_date(order.requested_date, ml))
        summary.append(i18n.t("summary_date", ml, date=i18n.fmt_date(order.requested_date, ml)))
    if not request and not summary and retailer_request:  # a wish that isn't a price or a date: pass it on
        request = i18n.t("maker_shop_request", ml, text=retailer_request)
    if summary:
        menu = i18n.t(
            "maker_menu_request_many" if len(lines) > 1 else "maker_menu_request", ml, summary=", ".join(summary)
        )
    else:
        menu = i18n.t("maker_menu_many" if len(lines) > 1 else "maker_menu", ml)
    if len(lines) > 1:
        menu += i18n.t("maker_menu_lines", ml)
    notify.send(
        session,
        maker.phone,
        i18n.t(
            "maker_new_order",
            ml,
            code=order.code,
            retailer=order.retailer_name,
            city=f", {order.city}" if order.city else "",
            lines=i18n.item_lines(items, ml, stock=True, asks="maker"),
            total_line=i18n.total_line(items, ml),
            date=i18n.fmt_date(order.proposed_date, ml),
            request=request,
            menu=menu,
        ),
        order.code,
    )


# ---------- maker decisions ----------


def _lock_for_approval(session: Session, order: Order) -> Order:
    """Lock the order and the stock rows of all its designs until commit (SELECT ... FOR UPDATE on PostgreSQL;
    SQLite already runs one write at a time). Two approvals at the same moment (two phones, WhatsApp and the
    dashboard, a double tap) then run one after the other: the second sees the first's reserved pairs and the
    order's new status, so stock is never handed out twice and an order is never approved twice."""
    fresh = {"populate_existing": True}  # re-read after the lock, not the copy loaded before it
    order = session.exec(select(Order).where(Order.id == order.id).with_for_update().execution_options(**fresh)).one()
    product_ids = sorted(set(session.exec(select(OrderItem.product_id).where(OrderItem.order_id == order.id)).all()))
    session.exec(
        select(Stock)
        .where(Stock.product_id.in_(product_ids))
        .order_by(Stock.id)  # same lock order everywhere: no deadlocks
        .with_for_update()
        .execution_options(**fresh)
    ).all()
    session.exec(
        select(OrderItem).where(OrderItem.order_id == order.id).with_for_update().execution_options(**fresh)
    ).all()
    return order


def approve(session: Session, order: Order, actor: str = "Maker", due_date: date | None = None) -> Order:
    """Maker approves the whole order (optionally with their own delivery date), or the shop accepts a counter
    offer. The maker's approval accepts the shop's own prices and date; declined lines stay declined."""
    order = _lock_for_approval(session, order)
    _require(order, S.awaiting_maker, S.counter_offered)
    live = lines_of(session, order, active_only=True)
    if not live:
        raise OrderError(f"{order.code} has no designs left to approve")
    accepted = []
    if actor == "Maker" and order.status == S.awaiting_maker:  # approving accepts the shop's own request
        for ln in live:
            if ln.item.requested_price is not None and ln.item.requested_price != ln.item.price_per_pair:
                ln.item.price_per_pair = ln.item.requested_price
                session.add(ln.item)
                accepted.append(f"{ln.product.name} {rupees(ln.item.requested_price)}/pair")
        earliest = max(config.today(), order.proposed_date or config.today())
        if due_date is None and order.requested_date is not None and order.requested_date >= earliest:
            due_date = order.requested_date
            accepted.append(f"delivery {fmt(due_date)}")
    if due_date is not None:
        if due_date < config.today():
            raise OrderError("Delivery date can't be in the past")
        order.due_date = due_date

    latest = None
    for ln in live:  # re-check each line: stock may have changed since the draft; reserve its ready pairs
        f = feasibility.check(session, ln.product, ln.lines, check_min=False)
        for size_line in f.lines:
            st = session.exec(
                select(Stock).where(Stock.product_id == ln.product.id, Stock.size == size_line.size)
            ).first()
            if st and size_line.ready:
                st.ready -= size_line.ready
                session.add(st)
        ln.item.reserved_ready, ln.item.to_make, ln.item.proposed_date = f.ready, f.to_make, f.earliest_date
        session.add(ln.item)
        latest = max(latest or f.earliest_date, f.earliest_date)
    order.reserved_ready = sum(ln.item.reserved_ready for ln in live)
    order.to_make = sum(ln.item.to_make for ln in live)
    if order.due_date is None:
        order.due_date = latest
    _mirror_first_line(session, order)
    order.status = S.approved
    session.add(order)

    total_pairs, total_money = sum(ln.pairs for ln in live), sum(ln.total for ln in live)
    if actor == "Maker":
        audit.log(
            session,
            "Maker",
            "order.approved",
            f"{total_pairs} pairs, {rupees(total_money)}, delivery {fmt(order.due_date)}"
            + (f". Shop's request accepted: {', '.join(accepted)}" if accepted else ""),
            order.maker_id,
            order.code,
        )
    audit.log(
        session,
        "System",
        "stock.reserved",
        f"Reserved {order.reserved_ready} ready pairs, booked {order.to_make} for production",
        order.maker_id,
        order.code,
    )
    maker = session.get(Maker, order.maker_id)
    rl = retailer_language(session, order)
    items = texts(session, order)
    notify.send(
        session,
        order.retailer_phone,
        i18n.t(
            "retailer_confirmed",
            rl,
            code=order.code,
            maker=maker.name,
            lines=i18n.item_lines(items, rl),
            total_line=i18n.total_line(items, rl),
            date=i18n.fmt_date(order.due_date, rl),
        ),
        order.code,
    )
    audit.log(session, "System", "retailer.notified", "Confirmation sent on WhatsApp", order.maker_id, order.code)
    session.commit()
    session.refresh(order)
    return order


def reject(session: Session, order: Order, reason: str = "", actor: str = "Maker") -> Order:
    """The whole order is declined (by the maker) or cancelled (the shop said no to a counter offer)."""
    _require(order, S.awaiting_maker, S.counter_offered)
    order.status = S.rejected
    session.add(order)
    audit.log(session, actor, "order.rejected", reason, order.maker_id, order.code)
    if actor == "Maker":
        maker = session.get(Maker, order.maker_id)
        rl = retailer_language(session, order)
        notify.send(
            session,
            order.retailer_phone,
            i18n.t(
                "retailer_declined",
                rl,
                maker=maker.name,
                code=order.code,
                reason=i18n.t("reason", rl, reason=reason) if reason else "",
            ),
            order.code,
        )
        audit.log(session, "System", "retailer.notified", "Decline sent on WhatsApp", order.maker_id, order.code)
    session.commit()
    session.refresh(order)
    return order


def _find_line(live: list[Line], code: str) -> Line:
    code = (code or "").strip().lower()
    for ln in live:
        if code in (ln.product.code.lower(), ln.product.name.lower()):
            return ln
    raise OrderError(f"This order has no design '{code}' (it has: {', '.join(ln.product.name for ln in live)})")


def counter(
    session: Session,
    order: Order,
    due_date: date | None = None,
    price_per_pair: int | None = None,
    note: str = "",
    prices: dict[str, int] | None = None,
    decline: dict[str, str] | None = None,
) -> Order:
    """The maker's counter offer: a new delivery date, a new price for one or more designs, and/or some designs
    declined (the rest goes ahead). The shop must accept it (YES) before the order is confirmed.
    price_per_pair (one price) is only for an order with one design: with several, give prices per design."""
    _require(order, S.awaiting_maker)
    live = lines_of(session, order, active_only=True)
    prices, decline = dict(prices or {}), dict(decline or {})
    if price_per_pair is not None:
        if len(live) != 1:
            raise OrderError(
                f"{order.code} has {len(live)} designs ({', '.join(ln.product.name for ln in live)}): "
                "give the new price for each design"
            )
        prices[live[0].product.code] = price_per_pair
    if due_date is None and not prices and not decline:
        raise OrderError("Give a new delivery date, a new price, or a design to decline")
    changes = {}
    for code, price in prices.items():
        if price is None or int(price) < 1:
            raise OrderError("Price must be at least ₹1")
        changes[_find_line(live, code).item.id] = int(price)
    dropped = {_find_line(live, code).item.id: (reason or "").strip()[:120] for code, reason in decline.items()}
    if len(dropped) >= len(live):
        raise OrderError("That declines every design: decline the whole order instead (reply 2)")
    if due_date is not None and due_date < config.today():
        raise OrderError("Delivery date can't be in the past")

    was = {}
    for ln in live:
        if ln.item.id in dropped:
            ln.item.status, ln.item.decline_reason = ItemStatus.declined, dropped[ln.item.id]
        elif ln.item.id in changes:
            was[ln.product.code] = ln.item.price_per_pair
            ln.item.price_per_pair = changes[ln.item.id]
        session.add(ln.item)
    still = [ln for ln in live if ln.item.id not in dropped]
    order.due_date = due_date or max(ln.item.proposed_date or order.proposed_date for ln in still)
    _mirror_first_line(session, order)
    order.status = S.counter_offered
    session.add(order)
    session.flush()

    items = [it | {"was_price": was.get(it["code"])} for it in texts(session, order)]
    audit.log(
        session,
        "Maker",
        "order.counter",
        "; ".join(
            f"{it['product']} declined" if not it["active"] else f"{it['product']} {rupees(it['price'])}/pair"
            for it in items
        )
        + f", delivery {fmt(order.due_date)}"
        + (f". {note}" if note else ""),
        order.maker_id,
        order.code,
    )
    maker = session.get(Maker, order.maker_id)
    rl = retailer_language(session, order)
    notify.send(
        session,
        order.retailer_phone,
        i18n.t(
            "retailer_counter",
            rl,
            maker=maker.name,
            code=order.code,
            lines=i18n.item_lines(items, rl),
            total_line=i18n.total_line(items, rl),
            date=i18n.fmt_date(order.due_date, rl),
            note=i18n.t("note", rl, note=note) if note else "",
        ),
        order.code,
    )
    audit.log(session, "System", "retailer.notified", "Counter offer sent on WhatsApp", order.maker_id, order.code)
    session.commit()
    session.refresh(order)
    return order


def retailer_reply(session: Session, order: Order, accept: bool) -> Order:
    _require(order, S.counter_offered)
    audit.log(
        session,
        "Retailer",
        "counter.accepted" if accept else "counter.declined",
        f"{rupees(order_total(session, order))}, delivery {fmt(order.due_date)}",
        order.maker_id,
        order.code,
    )
    if accept:
        order = approve(session, order, actor="Retailer")
    else:
        order = reject(session, order, "Retailer declined the counter offer", actor="Retailer")
        notify.send(
            session,
            order.retailer_phone,
            i18n.t("retailer_cancelled", retailer_language(session, order), code=order.code),
            order.code,
        )
    maker = session.get(Maker, order.maker_id)  # tell the maker how the shop answered
    ml = maker.language
    items = texts(session, order)
    notify.send(
        session,
        maker.phone,
        i18n.t(
            "maker_counter_accepted",
            ml,
            retailer=order.retailer_name,
            code=order.code,
            total_line=i18n.total_line(items, ml),
            date=i18n.fmt_date(order.due_date, ml),
        )
        if accept
        else i18n.t("maker_counter_declined", ml, retailer=order.retailer_name, code=order.code),
        order.code,
    )
    audit.log(session, "System", "maker.notified", "Retailer's answer sent on WhatsApp", order.maker_id, order.code)
    session.commit()
    return order


def advance(session: Session, order: Order, to: OrderStatus) -> Order:
    if NEXT_STEP.get(order.status) != to:
        raise OrderError(f"Order {order.code} can't go from {order.status.value} to {to.value}")
    order.status = to
    session.add(order)
    audit.log(session, "Maker", f"order.{to.value}", "", order.maker_id, order.code)
    rl = retailer_language(session, order)
    notify.send(
        session,
        order.retailer_phone,
        i18n.t("status_update", rl, icon=i18n.icon(to.value), code=order.code, status=i18n.status(to.value, rl)),
        order.code,
    )
    session.commit()
    session.refresh(order)
    return order
