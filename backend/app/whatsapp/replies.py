"""Fixed WhatsApp replies, filled in with an order's real numbers.

    messages.py   the wording, in English, Marathi and Hindi (no logic)
    replies.py    this file: picks the wording and fills in prices, totals, dates and stages from the database
    agents/       Claude understands the message and calls tools; it never writes these texts itself
    services/     the business rules (orders.py decides what may happen; it sends the stage-change messages)

Every builder here is pure presentation: it reads the database and returns text, and never changes anything.
Callers that have already changed something (an order request created, an approval) wrap the builder in
safely(), so a failure to build the text can never leave a shop or maker without any reply.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import date
from typing import Protocol

from sqlmodel import Session, select

from ..core.models import Maker, Order, Product
from ..services import orders
from . import messages as i18n

log = logging.getLogger("karigarsetu.replies")


class QuoteLike(Protocol):
    """What a quote message needs (agents.sales.Quote)."""

    key: tuple  # (maker_id, product_code, ((size, qty), ...))
    feasibility: dict  # services.feasibility result, as a dict
    requested_price: int | None
    requested_date: date | None


def safely(build: Callable[[], str], fallback: str, what: str) -> str:
    """Build a reply; if that fails, log it and return the simple fallback instead of nothing."""
    try:
        return build()
    except Exception:  # noqa: BLE001  (the action already happened: the person must still get a reply)
        log.exception("Could not build the %s message; sent the short version", what)
        return fallback


# ---------- to the shop ----------


def _quote_requests(qs: Sequence[QuoteLike], session: Session, lang: str) -> str:
    out = ""
    for q in qs:
        f = q.feasibility
        if q.requested_price is not None and q.requested_price != f["price_per_pair"]:
            out += i18n.t(
                "quote_req_price",
                lang,
                product=f["product_name"],
                price=orders.rupees(q.requested_price),
                list_price=orders.rupees(f["price_per_pair"]),
            )
    wished = next((q.requested_date for q in qs if q.requested_date), None)
    if wished:
        earliest = max(date.fromisoformat(q.feasibility["earliest_date"]) for q in qs)
        key = "quote_req_date_too_early" if wished < earliest else "quote_req_date"
        out += i18n.t(key, lang, date=i18n.fmt_date(wished, lang), earliest=i18n.fmt_date(earliest, lang))
    return out


def _quote_items(qs: Sequence[QuoteLike]) -> list[dict]:
    return [
        {
            "product": q.feasibility["product_name"],
            "code": q.key[1],
            "lines": dict(q.key[2]),
            "price": q.feasibility["price_per_pair"],
        }
        for q in qs
    ]


def quote(session: Session, quotes: Sequence[QuoteLike], lang: str) -> str:
    """🧾 One quote per maker (each becomes one order request with a line per design), then one YES / NO line."""
    groups: dict[int, list[QuoteLike]] = {}
    for q in quotes:
        groups.setdefault(q.key[0], []).append(q)
    blocks, all_items = [], []
    for n, (maker_id, qs) in enumerate(groups.items(), 1):
        maker, items = session.get(Maker, maker_id), _quote_items(qs)
        all_items += items
        blocks.append(
            i18n.t(
                "quote_block",
                lang,
                n=f" {n}/{len(groups)}" if len(groups) > 1 else "",
                maker=maker.name,
                place=maker.place.split(",")[0],
                lines=i18n.item_lines(items, lang),
                total_line=i18n.total_line(items, lang),
                ready=sum(q.feasibility["ready"] for q in qs),
                to_make=sum(q.feasibility["to_make"] for q in qs),
                date=i18n.fmt_date(max(date.fromisoformat(q.feasibility["earliest_date"]) for q in qs), lang),
                requests=_quote_requests(qs, session, lang),
            )
        )
    if len(groups) > 1:
        pairs = sum(sum(it["lines"].values()) for it in all_items)
        money = sum(sum(it["lines"].values()) * it["price"] for it in all_items)
        blocks.append(i18n.t("grand_total", lang, n=len(groups), total=pairs, total_price=orders.rupees(money)))
        footer = i18n.t("quote_footer_many", lang, n=len(groups))
    else:
        footer = i18n.t("quote_footer", lang)
    return "\n\n".join(blocks + [footer])


def order_request(session: Session, codes: Sequence[str]) -> str:
    """📨 The order requests just created from the shop's YES (one per maker), then one "not confirmed yet" line."""
    blocks, lang, pairs_all, money_all = [], i18n.DEFAULT, 0, 0
    for code in codes:
        o = orders.get_by_code(session, code)
        lang = orders.retailer_language(session, o)
        items = orders.texts(session, o)
        wish = (
            i18n.t(
                "order_request_wish",
                lang,
                what=i18n.t("summary_date", lang, date=i18n.fmt_date(o.requested_date, lang)),
            )
            if o.requested_date
            else ""
        )
        blocks.append(
            i18n.t(
                "order_request_block",
                lang,
                code=o.code,
                maker=session.get(Maker, o.maker_id).name,
                lines=i18n.item_lines(items, lang, asks="shop"),
                total_line=i18n.total_line(items, lang),
                requests=wish,
            )
        )
        pairs_all, money_all = pairs_all + orders.order_pairs(session, o), money_all + orders.order_total(session, o)
    if len(codes) > 1:
        blocks.append(i18n.t("grand_total", lang, n=len(codes), total=pairs_all, total_price=orders.rupees(money_all)))
    return "\n\n".join(blocks + [i18n.t("order_request_footer", lang)])


def order_request_short(codes: Sequence[str], lang: str) -> str:
    """The order request in one line, without reading the database (fallback for order_request)."""
    return i18n.t("order_request_short", lang, codes=", ".join(codes))


def order_status(session: Session, code: str) -> str:
    """The shop asked about one of its orders."""
    o = orders.get_by_code(session, code)
    lang = orders.retailer_language(session, o)
    v = o.status.value
    if o.due_date and v not in ("delivered", "rejected"):
        when = i18n.t("when_due", lang, date=i18n.fmt_date(o.due_date, lang))
    elif o.proposed_date and v == "awaiting_maker":
        when = i18n.t("when_earliest", lang, date=i18n.fmt_date(o.proposed_date, lang))
    else:
        when = ""
    items = orders.texts(session, o)
    return i18n.t(
        "retailer_status",
        lang,
        icon=i18n.icon(v),
        code=o.code,
        status=i18n.status(v, lang),
        lines=i18n.item_lines(items, lang),
        total_line=i18n.total_line(items, lang),
        when=when,
    )


# ---------- to the maker (quick replies 1 / 2 / 3 and the Operations Agent) ----------


def maker_approved(session: Session, order: Order, lang: str) -> str:
    accepted = []  # what approving took over from the shop's own request
    for ln in orders.lines_of(session, order, active_only=True):
        if ln.item.requested_price is not None and ln.item.requested_price == ln.item.price_per_pair:
            accepted.append(
                f"{ln.product.name} " + i18n.t("per_pair", lang, price=orders.rupees(ln.item.price_per_pair))
            )
    if order.requested_date is not None and order.requested_date == order.due_date:
        accepted.append(i18n.t("summary_date", lang, date=i18n.fmt_date(order.due_date, lang)))
    items = orders.texts(session, order)
    return i18n.t(
        "maker_approved",
        lang,
        code=order.code,
        total_line=i18n.total_line(items, lang),
        date=i18n.fmt_date(order.due_date, lang),
        accepted=i18n.t("maker_request_accepted", lang, what=", ".join(accepted)) if accepted else "",
    )


def maker_counter_sent(session: Session, order: Order, lang: str) -> str:
    items = orders.texts(session, order)
    return i18n.t(
        "maker_counter_sent",
        lang,
        code=order.code,
        lines=i18n.item_lines(items, lang),
        total_line=i18n.total_line(items, lang),
        date=i18n.fmt_date(order.due_date, lang),
    )


def maker_declined(order: Order, lang: str) -> str:
    return i18n.t("maker_rejected", lang, code=order.code)


def maker_stage(order: Order, lang: str) -> str:
    """The order's stage in one line ("✅ KS-1041: confirmed. The shop has been told."). Needs no database,
    so it is also the fallback when a longer maker message can't be built."""
    v = order.status.value
    return i18n.t("maker_status_done", lang, icon=i18n.icon(v), code=order.code, status=i18n.status(v, lang))


def maker_which_design(session: Session, order: Order, lang: str) -> str:
    """A one-price counter offer ("3 KS-1041 2026-12-05 520") on an order with several designs."""
    live = orders.lines_of(session, order, active_only=True)
    return i18n.t(
        "maker_counter_which_design",
        lang,
        code=order.code,
        n=len(live),
        designs=", ".join(ln.product.name for ln in live),
        example=live[-1].product.name.split()[0],
    )


def maker_card_welcome(session: Session, maker: Maker, lang: str, new_shop: bool) -> str:
    """The shop tapped "Order on WhatsApp" on this maker's card: that maker's designs, prices and minimum."""
    ps = session.exec(select(Product).where(Product.maker_id == maker.id).order_by(Product.id)).all()
    designs = "\n".join(
        i18n.t("card_design_line", lang, name=p.name, price=orders.rupees(p.price_per_pair)) for p in ps
    )
    return i18n.t(
        "maker_card_welcome",
        lang,
        maker=maker.name,
        place=maker.place,
        designs=designs,
        min=maker.min_order,
        example=ps[0].name if ps else "",  # the maker's own design, never one they don't make
        ask_shop=i18n.t("maker_card_ask_shop", lang) if new_shop else "",
    )
