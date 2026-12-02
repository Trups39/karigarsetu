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

from sqlmodel import Session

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


def _quote_requests(q: QuoteLike, lang: str) -> str:
    f = q.feasibility
    out = ""
    if q.requested_price is not None and q.requested_price != f["price_per_pair"]:
        out += i18n.t(
            "quote_req_price",
            lang,
            price=orders.rupees(q.requested_price),
            list_price=orders.rupees(f["price_per_pair"]),
        )
    if q.requested_date is not None:
        earliest = date.fromisoformat(f["earliest_date"])
        if q.requested_date < earliest:
            out += i18n.t(
                "quote_req_date_too_early",
                lang,
                date=i18n.fmt_date(q.requested_date, lang),
                earliest=i18n.fmt_date(earliest, lang),
            )
        else:
            out += i18n.t("quote_req_date", lang, date=i18n.fmt_date(q.requested_date, lang))
    return out


def _pairs_line(lines: dict[int, int], total: int, lang: str) -> str:
    """ "साइज 7: 15 · साइज 8: 20 = 35 जोड्या", or for one size just "साइज 8: 30 जोड्या"."""
    if len(lines) == 1:
        ((size, _),) = lines.items()
        return i18n.t("pairs_one", lang, size=f"{i18n.SIZE_WORD[i18n.norm(lang)]} {size}", total=total)
    return i18n.t("pairs_many", lang, lines=i18n.sizes(lines, lang, sep=" · "), total=total)


def quote(session: Session, quotes: Sequence[QuoteLike], lang: str) -> str:
    """🧾 One or more quotes from one message, then a single YES / NO line."""
    blocks = []
    for n, q in enumerate(quotes, 1):
        f, maker = q.feasibility, session.get(Maker, q.key[0])
        blocks.append(
            i18n.t(
                "quote_block",
                lang,
                n=f" {n}/{len(quotes)}" if len(quotes) > 1 else "",
                maker=maker.name,
                place=maker.place.split(",")[0],
                product=f["product_name"],
                pairs=_pairs_line(dict(q.key[2]), f["total"], lang),
                ready=f["ready"],
                to_make=f["to_make"],
                price=orders.rupees(f["price_per_pair"]),
                total_price=orders.rupees(f["total_price"]),
                date=i18n.fmt_date(date.fromisoformat(f["earliest_date"]), lang),
                requests=_quote_requests(q, lang),
            )
        )
    if len(quotes) > 1:
        pairs = sum(q.feasibility["total"] for q in quotes)
        money = sum(q.feasibility["total_price"] for q in quotes)
        blocks.append(i18n.t("grand_total", lang, n=len(quotes), total=pairs, total_price=orders.rupees(money)))
        footer = i18n.t("quote_footer_many", lang, n=len(quotes))
    else:
        footer = i18n.t("quote_footer", lang)
    return "\n\n".join(blocks + [footer])


def order_request(session: Session, codes: Sequence[str]) -> str:
    """📨 The order requests just created from the shop's YES, then one "not confirmed yet" line."""
    blocks, lang, pairs_all, money_all = [], i18n.DEFAULT, 0, 0
    for code in codes:
        o = orders.get_by_code(session, code)
        lang = orders.retailer_language(session, o)
        pairs = sum(orders.lines_of(session, o).values())
        wish = []
        if o.requested_price is not None:
            wish.append(i18n.t("per_pair", lang, price=orders.rupees(o.requested_price)))
        if o.requested_date is not None:
            wish.append(i18n.t("summary_date", lang, date=i18n.fmt_date(o.requested_date, lang)))
        blocks.append(
            i18n.t(
                "order_request_block",
                lang,
                code=o.code,
                maker=session.get(Maker, o.maker_id).name,
                product=session.get(Product, o.product_id).name,
                total=pairs,
                price=orders.rupees(o.price_per_pair),
                total_price=orders.rupees(pairs * o.price_per_pair),
                requests=i18n.t("order_request_wish", lang, what=", ".join(wish)) if wish else "",
            )
        )
        pairs_all, money_all = pairs_all + pairs, money_all + pairs * o.price_per_pair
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
    pairs = sum(orders.lines_of(session, o).values())
    v = o.status.value
    if o.due_date and v not in ("delivered", "rejected"):
        when = i18n.t("when_due", lang, date=i18n.fmt_date(o.due_date, lang))
    elif o.proposed_date and v == "awaiting_maker":
        when = i18n.t("when_earliest", lang, date=i18n.fmt_date(o.proposed_date, lang))
    else:
        when = ""
    return i18n.t(
        "retailer_status",
        lang,
        icon=i18n.icon(v),
        code=o.code,
        status=i18n.status(v, lang),
        product=session.get(Product, o.product_id).name,
        total=pairs,
        price=orders.rupees(o.price_per_pair),
        total_price=orders.rupees(pairs * o.price_per_pair),
        when=when,
    )


# ---------- to the maker (quick replies 1 / 2 / 3 and the Operations Agent) ----------


def maker_approved(session: Session, order: Order, lang: str) -> str:
    pairs = sum(orders.lines_of(session, order).values())
    accepted = []  # what approving took over from the shop's own request
    if order.requested_price is not None and order.requested_price == order.price_per_pair:
        accepted.append(i18n.t("per_pair", lang, price=orders.rupees(order.price_per_pair)))
    if order.requested_date is not None and order.requested_date == order.due_date:
        accepted.append(i18n.t("summary_date", lang, date=i18n.fmt_date(order.due_date, lang)))
    return i18n.t(
        "maker_approved",
        lang,
        code=order.code,
        price=orders.rupees(order.price_per_pair),
        total_price=orders.rupees(pairs * order.price_per_pair),
        date=i18n.fmt_date(order.due_date, lang),
        accepted=i18n.t("maker_request_accepted", lang, what=", ".join(accepted)) if accepted else "",
    )


def maker_counter_sent(session: Session, order: Order, lang: str) -> str:
    pairs = sum(orders.lines_of(session, order).values())
    return i18n.t(
        "maker_counter_sent",
        lang,
        code=order.code,
        price=orders.rupees(order.price_per_pair),
        total_price=orders.rupees(pairs * order.price_per_pair),
        date=i18n.fmt_date(order.due_date, lang),
    )


def maker_declined(order: Order, lang: str) -> str:
    return i18n.t("maker_rejected", lang, code=order.code)


def maker_stage(order: Order, lang: str) -> str:
    """The order's stage in one line ("✅ KS-1041: confirmed. The shop has been told."). Needs no database,
    so it is also the fallback when a longer maker message can't be built."""
    v = order.status.value
    return i18n.t("maker_status_done", lang, icon=i18n.icon(v), code=order.code, status=i18n.status(v, lang))
