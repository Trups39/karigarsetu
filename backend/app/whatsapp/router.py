"""Routes an incoming WhatsApp message.

- From a maker: quick replies "1" approve, "2" reject, "3" change (optionally with an order code;
  "3 KS-1042 2026-12-01 600" proposes a date and/or price). Anything else goes to the Operations Agent.
- From a retailer with an open counter offer: a plain answer (हो, "हो, पाठवा", नाही, "No, cancel it"), optionally
  with the order code ("हो KS-1041"). If the shop was sent a quote after the counter offer, a plain YES is for
  the quote. A yes with a condition or a number ("हो पण 500 ला") goes to the Sales Agent.
- Messages from the same phone are handled one at a time.
- Anything else from a retailer goes to the Sales Agent.
"""

import re
import threading
from datetime import date, datetime, timezone

from sqlmodel import Session, select

from ..agents import operations, sales
from ..core.models import Maker, Message, Order, OrderStatus, Retailer
from ..core.security import clean_phone, find_maker
from ..services import audit, notify, orders
from . import messages as i18n
from . import replies

YES = {"yes", "y", "ok", "okay", "haan", "ha", "ho", "hoy", "chalel", "हो", "होय", "हां", "हाँ", "हा", "चालेल", "ठीक"}
NO = {"no", "n", "nahi", "nako", "नाही", "नहीं", "नको"}
# words that turn a yes into a condition ("हो पण 500 ला" = yes, but at 500): that goes to the Sales Agent
BUT = {"but", "pan", "pn", "lekin", "par", "magar", "पण", "पन", "लेकिन", "पर", "मगर"}
CODE = re.compile(r"\bKS-\d+\b", re.I)
WORD = re.compile(r"[\wऀ-ॿ]+")
MAX_ANSWER_WORDS = 8

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(phone: str) -> threading.Lock:
    """One lock per phone: two messages from the same person are handled one after the other, never mixed."""
    with _locks_guard:
        return _locks.setdefault(phone, threading.Lock())


def yes_or_no(text: str) -> bool | None:
    """True / False for a shop's plain answer ("हो", "हो, पाठवा", "No, cancel it", "हो KS-1041"),
    None when it is more than an answer (a condition, a number, a new request)."""
    words = WORD.findall(CODE.sub(" ", text.lower()))
    if not words or words[0] not in YES | NO or len(words) > MAX_ANSWER_WORDS:
        return None
    first = words[0] in YES
    for w in words[1:]:
        if w in BUT or any(ch.isdigit() for ch in w) or (w in YES | NO and (w in YES) != first):
            return None
    return first


def _pending_for_maker(session: Session, maker: Maker, code: str | None) -> Order | None:
    q = select(Order).where(Order.maker_id == maker.id, Order.status == OrderStatus.awaiting_maker)
    if code:
        q = q.where(Order.code == code.upper())
    return session.exec(q.order_by(Order.created_at)).first()


def _maker_reply(session: Session, maker: Maker, text: str) -> str:
    parts = text.strip().split()
    cmd = parts[0] if parts else ""
    m = CODE.search(text)
    order = _pending_for_maker(session, maker, m.group(0) if m else None)
    if cmd not in {"1", "2", "3"}:  # anything else: the Operations Agent understands normal sentences
        return operations.handle_maker_message(session, maker, text)
    lang = maker.language
    if not order:
        return i18n.t("maker_nothing_pending", lang)
    if not m:  # no order code: only safe when exactly one order is waiting
        pending = session.exec(
            select(Order.code)
            .where(Order.maker_id == maker.id, Order.status == OrderStatus.awaiting_maker)
            .order_by(Order.created_at)
        ).all()
        if len(pending) > 1:
            return i18n.t(
                "maker_which_order", lang, n=len(pending), codes=", ".join(pending), example=f"{cmd} {pending[-1]}"
            )
    try:
        if cmd == "1":
            orders.approve(session, order)
            return replies.safely(
                lambda: replies.maker_approved(session, order, lang), replies.maker_stage(order, lang), "approval"
            )
        if cmd == "2":
            orders.reject(session, order)
            return replies.maker_declined(order, lang)
        new_date = next((date.fromisoformat(p) for p in parts if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p)), None)
        new_price = next((int(p) for p in parts[1:] if p.isdigit()), None)
        if not (new_date or new_price):
            return i18n.t("maker_change_help", lang, code=order.code)
        if new_price and len(orders.lines_of(session, order, active_only=True)) > 1:
            return replies.maker_which_design(session, order, lang)  # one price, several designs: which one?
        orders.counter(session, order, due_date=new_date, price_per_pair=new_price)
        return replies.safely(
            lambda: replies.maker_counter_sent(session, order, lang), replies.maker_stage(order, lang), "counter offer"
        )
    except orders.OrderError as e:
        session.rollback()
        return str(e)


def language_for(session: Session, phone: str, text: str = "") -> str:
    """Language for fixed messages to this phone: the maker's or shop's saved one, else a guess from the text."""
    maker = find_maker(session, phone)
    if maker:
        return i18n.norm(maker.language)
    shop = session.exec(select(Retailer).where(Retailer.phone == clean_phone(phone))).first()
    if shop and shop.language:
        return i18n.norm(shop.language)
    return i18n.detect(text)


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)  # SQLite gives datetimes back without a zone


def _counter_being_answered(session: Session, phone: str, text: str) -> tuple[Order | None, list[str]]:
    """A shop's plain YES / NO ("हो", "नाही", "हो KS-1041") answers an open counter offer, unless the newest
    thing the shop was sent is a quote: then the YES is for that quote and goes to the Sales Agent.
    Returns (the counter offer being answered, []) or (None, codes) when several are open and the plain answer
    doesn't say which one; (None, []) when the message is not an answer to a counter offer."""
    if yes_or_no(text) is None:
        return None, []
    open_counters = select(Order).where(Order.retailer_phone == phone, Order.status == OrderStatus.counter_offered)
    m = CODE.search(text)
    if m:
        return session.exec(open_counters.where(Order.code == m.group(0).upper())).first(), []
    counters = session.exec(open_counters.order_by(Order.created_at.desc())).all()
    if not counters:
        return None, []
    quoted = sales.latest_quote_at(phone)
    if quoted:
        sent = session.exec(
            select(Message.ts)
            .where(
                Message.phone == phone, Message.direction == "out", Message.order_code.in_([c.code for c in counters])
            )
            .order_by(Message.ts.desc())
        ).first()
        if sent is None or quoted > _aware(sent):
            return None, []  # the shop is answering the newer quote
    if len(counters) > 1:
        return None, sorted(c.code for c in counters)  # never guess which counter offer a plain हो is for
    return counters[0], []


def handle_incoming(session: Session, raw_phone: str, text: str) -> str:
    """Returns the reply text (also stored and sent via notify)."""
    phone = clean_phone(raw_phone)
    with _lock_for(phone):
        return _handle(session, phone, text)


def _handle(session: Session, phone: str, text: str) -> str:
    notify.record_incoming(session, phone, text)

    maker = find_maker(session, phone)
    if maker:
        audit.log(session, "Maker", "whatsapp.in", text[:200], maker.id)
        reply = _maker_reply(session, maker, text)
    else:
        counter, which = _counter_being_answered(session, phone, text)
        if which:
            lang = language_for(session, phone, text)
            yes = {"Marathi": "हो", "Hindi": "हां"}.get(lang, "YES")
            reply = i18n.t(
                "retailer_which_counter", lang, n=len(which), codes=", ".join(which), example=f"{yes} {which[0]}"
            )
            notify.send(session, phone, reply)
            session.commit()
            return reply
        if counter:
            orders.retailer_reply(session, counter, accept=bool(yes_or_no(text)))
            session.commit()
            return ""  # retailer_reply already sent the confirmation or cancellation
        reply = sales.handle_retailer_message(session, phone, text)

    notify.send(session, phone, reply)
    session.commit()
    return reply
