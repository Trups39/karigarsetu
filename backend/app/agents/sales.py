"""Sales Agent (shops): Claude reads the retailer's WhatsApp message and calls backend tools.

Claude only interprets language and fills in tool arguments. Prices, stock, dates and order creation
all come from the deterministic services, and nothing is promised until the maker approves.

The messages that carry an order's numbers or stage are fixed text (whatsapp/replies.py), not Claude's
words: the quote (🧾), the order request (📨), the order status and "quote cancelled". When a tool produces
one of them in a message, the shop gets that fixed text instead of Claude's reply.
"""

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime

from sqlmodel import Session, select

from ..core import config
from ..core.models import Maker, Order, OrderStatus, Product, Retailer, utcnow
from ..services import feasibility, orders
from ..whatsapp import messages as i18n
from ..whatsapp import replies
from .base import remember_sent, remember_without_claude, run_agent_loop

log = logging.getLogger("karigarsetu.agent")

SYSTEM = """You are the KarigarSetu order assistant on WhatsApp. Shop owners (retailers) message you to order
Kolhapuri chappals in bulk directly from artisan makers. Today is {today}: turn dates like "18 November" into
the next such date (YYYY-MM-DD).

Rules:
- Reply in the retailer's language (Marathi, Hindi or English), short and friendly, like a WhatsApp message.
  Write Marathi and Hindi in Devanagari script. In Marathi: जोडी / जोड्या (never the Hindi जोड़ी), and speak as
  "मी … पाठवतो" (always the same voice). Numbers with English digits (size 8, 50 जोड्या), amounts with
  commas: ₹11,000. Dates as people say them (20 नोव्हेंबर 2026), never 2026-11-20. Design names exactly as
  they are (Paytan, Kapshi), never translated.
- WhatsApp formatting only: *single stars* for bold, no **double stars**, no # headings, no tables.
- Talk like a helpful shop assistant. Don't explain your reasoning or how you chose the maker or design;
  just say the result (e.g. "Kolhapuri Classic is made by Kolhapur Chappal Kendra, Kolhapur.").
- Never show technical words like tool names, status codes (awaiting_maker) or product codes; use plain words.
- Work out: which maker, which design, how many pairs of each size, the retailer's shop name and city.
  Ask only for what is missing. If the retailer gives a total without sizes, ask for the size split.
  If the sizes don't add up to the total they gave, ask which is right before quoting.
- Never choose the maker for the retailer. If they name a maker that isn't in the list below, say so and
  list the makers who sell that design. If more than one maker sells the design and they didn't name one,
  list those makers (name, town, price per pair) and ask which one. Only a maker the retailer chose (or
  the only maker selling that design) may get the order.
- Use list_products to see designs, prices and sizes. Never invent a design, price or size.
- Use check_feasibility before telling the retailer anything about stock or dates.
- Never promise a price, quantity or delivery date as final. Say the maker will confirm.

Fixed messages (the system sends these; your text is NOT shown when a tool says sent_by_system):
- Quote first, order second. When you have everything, call check_feasibility with the retailer's language and
  any price or date they asked for. If it has no problems, the system sends the shop the fixed quote with all
  the numbers and the YES/NO question. Then just reply "OK". For two designs, call it once per design in the
  same message. Never call create_order in the same message as the quote.
- Call create_order only after the retailer answers that quote with a yes (yes, ok, हो, होय, हां, ठीक है),
  once per quoted design, with exactly the quoted maker, design and sizes. The designs from one maker become ONE
  order request with a line per design. If they asked for a different price
  or delivery date, put their wish in retailer_request, and also as numbers in requested_price_per_pair and/or
  requested_date (YYYY-MM-DD). The system then sends the fixed order request message. Reply "OK".
  If they change sizes, quantity or design, call check_feasibility again (a new quote). A new quote replaces the
  WHOLE earlier quote: if they change one design of a quote with several ("Paytan 30 kar"), call check_feasibility
  again for every design they still want, the unchanged ones too.
  In this chat, "[System note, ...]" shows a fixed message the system sent the shop after your reply (you
  did not write it). It is real and correct: never take it back, never tell the shop not to trust an order
  number in it. Only a 📨 message means an order request exists; after "⚠️ ... nothing was sent yet"
  with a new quote, NO order request exists: on the shop's next yes, call create_order again.
  If the shop lists the same design twice ("Classic 15 size 8 ... and Classic 15 size 9"), add the sizes up and call
  check_feasibility once for that design.
  If they say yes to only some of the quoted designs ("only the Paytan"), that is a yes: call create_order for
  those designs now, exactly as quoted, without a new quote.
- If they say no to the quote, call cancel_quote (nothing is created). Reply "OK".
- If they ask about an existing order, call get_order_status: the system shows its status. If they also asked
  for something you can't do (change the price, approve it themselves), add one short line saying so and that
  only the maker decides; otherwise reply "OK". Don't repeat the status or numbers.
- If check_feasibility returns problems (size not made, ...), explain them yourself. The maker's minimum order is
  checked by the system across all designs the shop orders from that maker in one message.

Words (use exactly these; in an English reply use only the English words, never Devanagari):
- Before YES it is a quote (Marathi/Hindi: कोटेशन). After the shop's YES it is an order request (Marathi:
  ऑर्डर विनंती, Hindi: ऑर्डर अनुरोध), NOT confirmed yet. Only the maker's approval confirms an order (कन्फर्म).
- A maker's different price or date is a counter offer (काउंटर ऑफर). The maker is "the maker" (English),
  कारागीर (Marathi), कारीगर (Hindi).
- Never say an order is confirmed, placed, booked or ready (तयार) before the maker approves. No 🎉.
- Every new YES is a new order request (one per maker). Only mention an order number the system showed in this
  same message.

Makers on KarigarSetu:
{makers}

This retailer: {retailer}
"""

_lines_schema = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"size": {"type": "integer"}, "qty": {"type": "integer"}},
        "required": ["size", "qty"],
    },
}
_language = {"type": "string", "enum": ["Marathi", "Hindi", "English"], "description": "The retailer's language"}

TOOLS = [
    {
        "name": "list_products",
        "description": "Designs a maker sells, with price per pair and sizes.",
        "input_schema": {"type": "object", "properties": {"maker_id": {"type": "integer"}}, "required": ["maker_id"]},
    },
    {
        "name": "check_feasibility",
        "description": (
            "Quote: how many pairs are ready now, how many must be made, price and the earliest delivery date. "
            "Without problems, the system sends the shop the fixed quote message."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "maker_id": {"type": "integer"},
                "product_code": {"type": "string"},
                "lines": _lines_schema,
                "language": _language,
                "requested_price_per_pair": {
                    "type": "integer",
                    "description": "Optional: the price per pair in rupees the retailer asked for",
                },
                "requested_date": {
                    "type": "string",
                    "description": "Optional: the delivery date the retailer asked for, YYYY-MM-DD",
                },
            },
            "required": ["maker_id", "product_code", "lines", "language"],
        },
    },
    {
        "name": "create_order",
        "description": (
            "Create the order request and send it to the maker for approval. Only after the retailer said yes to "
            "the quote you sent in an earlier message, with exactly the same maker, design and sizes."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "maker_id": {"type": "integer"},
                "product_code": {"type": "string"},
                "lines": _lines_schema,
                "retailer_name": {"type": "string", "description": "Shop name"},
                "city": {"type": "string"},
                "language": _language,
                "source_text": {"type": "string", "description": "The retailer's original order message"},
                "retailer_request": {
                    "type": "string",
                    "description": "Optional: a different price or delivery date the retailer asked for, in plain words",
                },
                "requested_price_per_pair": {
                    "type": "integer",
                    "description": "Optional: the price per pair in rupees the retailer asked for, e.g. 550",
                },
                "requested_date": {
                    "type": "string",
                    "description": "Optional: the delivery date the retailer asked for, YYYY-MM-DD",
                },
            },
            "required": ["maker_id", "product_code", "lines", "retailer_name", "city", "language"],
        },
    },
    {
        "name": "cancel_quote",
        "description": "The retailer said no to the quote: forget it. Nothing is created or sent to the maker.",
        "input_schema": {"type": "object", "properties": {"language": _language}, "required": ["language"]},
    },
    {
        "name": "get_order_status",
        "description": "Status of one of this retailer's orders. The system sends the fixed status message.",
        "input_schema": {
            "type": "object",
            "properties": {"order_code": {"type": "string"}},
            "required": ["order_code"],
        },
    },
]


@dataclass
class Quote:
    key: tuple  # (maker_id, product_code, sizes)
    turn: int  # number of the retailer message it was sent in
    at: datetime  # when it was sent (the router compares it with an open counter offer)
    language: str
    feasibility: dict
    requested_price: int | None = None
    requested_date: date | None = None


@dataclass
class _Outbox:
    """What the tools did in this message, so the shop gets the matching fixed message."""

    quotes: list[tuple] = field(default_factory=list)  # quote keys
    to_create: list[tuple[dict, Quote]] = field(default_factory=list)  # create_order calls, applied after the message
    orders: list[str] = field(default_factory=list)  # order codes created
    notes: list[str] = field(default_factory=list)  # fixed lines (below the minimum, could not send)
    statuses: list[str] = field(default_factory=list)  # order codes asked about
    cancelled: str | None = None  # language, when the shop said no to the quote


# Quotes the retailer has seen: phone -> {quote key: Quote}. Only the quotes from the LATEST message that sent
# quotes are kept, so "make it 60" replaces the quote for 40. create_order is only allowed for a quote sent in an
# EARLIER message (the shop always gets to say YES first), and uses it up.
_quotes: dict[str, dict[tuple, Quote]] = {}
_turns: dict[str, int] = {}
_outbox: dict[str, _Outbox] = {}

NEEDS_YES = (
    "Not created. First send the retailer the quote with check_feasibility and ask them to reply YES. "
    "Create the order only when they answer yes in their next message, with exactly the quoted sizes."
)
SENT = {"sent_by_system": True, "note": "The shop gets the fixed message. Reply just: OK"}


def _quote_key(args: dict) -> tuple:
    return (int(args["maker_id"]), str(args["product_code"]), tuple(sorted(_lines(args["lines"]).items())))


def _lines(raw) -> dict[int, int]:
    out: dict[int, int] = {}
    for item in raw or []:
        out[int(item["size"])] = out.get(int(item["size"]), 0) + int(item["qty"])
    return out


def _int_or_none(v) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _date_or_none(v) -> date | None:
    try:
        return date.fromisoformat(str(v)) if v else None
    except ValueError:
        return None


def remember_quote(phone: str, args: dict, turn: int, f: dict | None = None) -> Quote:
    """Store a quote the shop was sent. A quote from a newer message replaces all older ones."""
    mine = _quotes.setdefault(phone, {})
    if any(q.turn != turn for q in mine.values()):
        mine.clear()
    q = Quote(
        key=_quote_key(args),
        turn=turn,
        at=utcnow(),
        language=i18n.norm(args["language"]) if args.get("language") else "",
        feasibility=f or {},
        requested_price=_int_or_none(args.get("requested_price_per_pair")),
        requested_date=_date_or_none(args.get("requested_date")),
    )
    mine[q.key] = q
    return q


def latest_quote_at(phone: str) -> datetime | None:
    """When this shop was last sent a quote it hasn't answered yet (None if there is none)."""
    return max((q.at for q in _quotes.get(phone, {}).values()), default=None)


def run_tool(session: Session, name: str, args: dict, retailer_phone: str, turn: int = 0) -> dict:
    """Execute one tool call against the real services. Errors go back to Claude as data.
    turn = the number of this retailer message (see _quotes)."""
    box = _outbox.setdefault(retailer_phone, _Outbox())
    try:
        if name == "list_products":
            ps = session.exec(select(Product).where(Product.maker_id == args["maker_id"]).order_by(Product.id)).all()
            return {
                "products": [
                    {"code": p.code, "name": p.name, "price_per_pair": p.price_per_pair, "sizes": p.size_list()}
                    for p in ps
                ]
            }
        if name == "check_feasibility":
            p = session.exec(
                select(Product).where(Product.maker_id == args["maker_id"], Product.code == args["product_code"])
            ).first()
            if not p:
                return {"error": "Unknown product"}
            # the maker's minimum is checked across all designs from that maker in this message (fixed_reply)
            f = feasibility.check(session, p, _lines(args["lines"]), check_min=False).as_dict()
            if f["problems"] or not f["total"]:
                return f  # no quote: Claude explains the problems
            note = {}
            offer = _int_or_none(args.get("requested_price_per_pair"))
            if offer is not None and not orders.real_offer(offer, p.price_per_pair):
                args = {k: v for k, v in args.items() if k != "requested_price_per_pair"}
                if offer < p.price_per_pair:  # equal or higher is simply no request
                    note["requested_price_ignored"] = (
                        f"₹{offer} is less than half the list price; it was NOT passed to the maker. If the shop "
                        "really asked a lower price, ask what they meant."
                    )
            wished = _date_or_none(args.get("requested_date"))
            if wished and wished < config.today():  # a date in the past is a misread, never a wish to show
                args = {k: v for k, v in args.items() if k != "requested_date"}
                note["requested_date_ignored"] = f"{wished} is in the past; ask the shop which date they meant"
            mine = _quotes.get(retailer_phone, {})
            for k in [k for k in box.quotes if k[:2] == _quote_key(args)[:2] and k in mine and mine[k].turn == turn]:
                # One quote per design per message: never two order requests for the same design. If the shop
                # listed it twice, Claude must add the sizes up (see the note it gets back).
                box.quotes.remove(k)
                mine.pop(k, None)
                note["replaced_earlier_quote"] = (
                    "This design was already quoted in this message; that quote is replaced by this one. If the shop "
                    "listed the design twice, call check_feasibility once more with all its sizes added up."
                )
            q = remember_quote(retailer_phone, args, turn, f)
            if q.key not in box.quotes:
                box.quotes.append(q.key)
            return {**f, **SENT, **note}
        if name == "create_order":
            key = _quote_key(args)
            quote = _quotes.get(retailer_phone, {}).get(key)
            if not quote or quote.turn >= turn:
                return {"error": NEEDS_YES}
            if all(q.key != key for _, q in box.to_create):
                box.to_create.append((args, quote))
            # Applied once the whole message is understood, so the maker's minimum counts every design the shop
            # said yes to (all or nothing per maker). The order number is in the fixed message.
            return {"status": "order request will be sent to the maker", **SENT}
        if name == "cancel_quote":
            _quotes.pop(retailer_phone, None)
            box.cancelled = i18n.norm(args["language"]) if args.get("language") else "?"
            return {"done": True, **SENT}
        if name == "get_order_status":
            o = session.exec(
                select(Order).where(Order.code == args["order_code"].upper(), Order.retailer_phone == retailer_phone)
            ).first()
            if not o:
                return {"error": "No such order for this phone number"}
            if o.code not in box.statuses:
                box.statuses.append(o.code)
            return {
                "order_code": o.code,
                "status": orders.STATUS_TEXT[o.status],
                "due_date": o.due_date.isoformat() if o.due_date else None,
                **SENT,
            }
        return {"error": f"Unknown tool {name}"}
    except orders.OrderError as e:
        session.rollback()
        return {"error": str(e)}


def _pairs(q: Quote) -> int:
    return sum(qty for _, qty in q.key[2])


def _by_maker(items: list[tuple]) -> dict[int, list[tuple]]:
    groups: dict[int, list[tuple]] = {}
    for item in items:
        groups.setdefault(item[-1].key[0], []).append(item)
    return groups


def _below_minimum(session: Session, maker_id: int, total: int, lang: str) -> str | None:
    maker = session.get(Maker, maker_id)
    if total >= maker.min_order:
        return None
    return i18n.t("below_minimum", lang, maker=maker.name, minimum=maker.min_order, total=total)


def _requote_if_changed(session: Session, phone: str, items: list[tuple[dict, Quote]], box: _Outbox, lang: str) -> bool:
    """The shop said YES to a quote; if the maker's price went up or down, or the earliest date got later since then
    (stock taken by another order, capacity changed), send a fresh quote instead of creating anything. Per maker,
    all or nothing, like the minimum. Returns True when it re-quoted."""
    fresh = []
    for args, quote in items:
        product = session.exec(
            select(Product).where(Product.maker_id == quote.key[0], Product.code == quote.key[1])
        ).first()
        now = feasibility.check(session, product, dict(quote.key[2]), check_min=False).as_dict() if product else None
        fresh.append((args, quote, now))
    changed = any(
        now is None
        or now["problems"]
        or (
            q.feasibility
            and (
                now["price_per_pair"] != q.feasibility["price_per_pair"]
                or now["earliest_date"] > q.feasibility["earliest_date"]
            )
        )
        for _, q, now in fresh
    )
    if not changed:
        return False
    box.notes.append(i18n.t("quote_changed", lang))
    turn = _turns.get(phone, 0)
    for args, quote, now in fresh:
        _quotes.get(phone, {}).pop(quote.key, None)
        if now and not now["problems"]:
            wish = {
                "requested_price_per_pair": args.get("requested_price_per_pair") or quote.requested_price,
                "requested_date": args.get("requested_date")
                or (quote.requested_date.isoformat() if quote.requested_date else None),
            }
            new = remember_quote(
                phone,
                {
                    "maker_id": quote.key[0],
                    "product_code": quote.key[1],
                    "lines": [{"size": s, "qty": n} for s, n in quote.key[2]],
                    "language": quote.language or args.get("language"),
                    **{k: v for k, v in wish.items() if v},
                },
                turn,
                now,
            )
            box.quotes.append(new.key)
    return True


def send_order_requests(session: Session, phone: str, box: _Outbox, lang: str) -> None:
    """Apply the shop's YES: one order request per maker, with a line per design the shop said yes to. The
    maker's minimum counts all of them; below it, nothing goes to that maker (all or nothing per maker)."""
    for maker_id, items in _by_maker(box.to_create).items():
        note = _below_minimum(session, maker_id, sum(_pairs(q) for _, q in items), lang)
        if note:
            box.notes.append(note)
            continue
        if _requote_if_changed(session, phone, items, box, lang):
            continue  # the shop gets the new quote and says YES again
        first = items[0][0]
        try:
            order, _ = orders.create(
                session,
                maker_id=maker_id,
                items=[
                    orders.ItemIn(
                        product_code=quote.key[1],
                        lines=dict(quote.key[2]),
                        # a wish the shop gave with the quote still counts when they just say "yes"
                        requested_price=_int_or_none(args.get("requested_price_per_pair")) or quote.requested_price,
                    )
                    for args, quote in items
                ],
                retailer_name=first["retailer_name"],
                retailer_phone=phone,
                city=first.get("city", ""),
                language=first.get("language", ""),
                source_text=first.get("source_text", ""),
                retailer_request="; ".join(
                    a.get("retailer_request", "") for a, _ in items if a.get("retailer_request")
                ),
                requested_date=next(
                    (d for a, q in items if (d := _date_or_none(a.get("requested_date")) or q.requested_date)), None
                ),
                check_min=False,  # checked above, across designs
            )
        except orders.OrderError as e:  # e.g. stock or capacity changed since the quote
            session.rollback()
            log.warning("Order request from %s not created: %s", phone, e)
            for _, quote in items:
                box.notes.append(
                    i18n.t("order_request_failed", lang, product=quote.feasibility.get("product_name", quote.key[1]))
                )
            continue
        for _, quote in items:
            _quotes.get(phone, {}).pop(quote.key, None)
        box.orders.append(order.code)
    box.to_create.clear()


def _without_ok(text: str) -> str:
    """Claude's own words without the "OK" lines it was told to send (S26 showed a stray "OK" to the shop)."""
    keep = [ln for ln in text.strip().splitlines() if ln.strip().strip(".!👍 ").lower() not in ("ok", "okay", "")]
    return "\n".join(keep).strip()


def _extra_line(text: str) -> bool:
    """Claude's own words worth keeping under a status card (anything more than an "OK")."""
    return len(_without_ok(text).split()) > 2


def fixed_reply(session: Session, phone: str, box: _Outbox, turn: int, lang: str, claude_reply: str = "") -> str | None:
    """The fixed message for what the tools did in this message, or None to use Claude's own reply.
    Each part is built safely: an order request already exists, so the shop must hear about it whatever happens."""
    parts = []
    if box.orders:
        parts.append(
            replies.safely(
                lambda: replies.order_request(session, box.orders),
                replies.order_request_short(box.orders, lang),
                "order request",
            )
        )
    parts += box.notes
    quotes = [q for k in box.quotes if (q := _quotes.get(phone, {}).get(k)) and q.turn == turn]
    for maker_id, group in _by_maker([(q,) for q in quotes]).items():  # the maker's minimum, across designs
        note = _below_minimum(session, maker_id, sum(_pairs(q) for (q,) in group), quotes[0].language or lang)
        if note:
            parts.append(note)
            for (q,) in group:
                _quotes[phone].pop(q.key, None)
                quotes.remove(q)
    if quotes:
        q_lang = quotes[-1].language or lang
        parts.append(
            replies.safely(
                lambda: replies.quote(session, quotes, q_lang),
                i18n.t("retailer_agent_gave_up", q_lang),
                "quote",
            )
        )
    for code in box.statuses:
        parts.append(
            replies.safely(
                lambda code=code: replies.order_status(session, code),
                i18n.t("retailer_agent_gave_up", lang),
                "order status",
            )
        )
    if box.statuses and not (box.orders or quotes) and _extra_line(claude_reply):
        parts.append(_without_ok(claude_reply))  # e.g. "only the maker can change the price"
    if box.cancelled and not parts:
        parts.append(i18n.t("quote_cancelled", lang if box.cancelled == "?" else box.cancelled))
    return "\n\n".join(parts) if parts else None


# The website's "Order on WhatsApp" button on a maker's card opens WhatsApp with this text (api/public.py).
_CARD = re.compile(r"place a bulk order with (.+?) via KarigarSetu", re.IGNORECASE)
_chosen: dict[str, int] = {}  # phone -> the maker the shop picked on the website


def card_maker(session: Session, text: str) -> Maker | None:
    """The maker named in the website card's message, if it is one that takes orders (has designs)."""
    m = _CARD.search(text or "")
    if not m:
        return None
    name = m.group(1).strip().lower()
    for maker in session.exec(select(Maker)).all():
        if maker.name.lower() == name and session.exec(select(Product).where(Product.maker_id == maker.id)).first():
            return maker
    return None


def handle_retailer_message(session: Session, phone: str, text: str) -> str:
    """Sales Agent: retailers ordering on WhatsApp."""
    _turns[phone] = turn = _turns.get(phone, 0) + 1
    known = session.exec(select(Retailer).where(Retailer.phone == phone)).first()
    lang = i18n.norm(known.language) if known and known.language else i18n.detect(text)
    picked = card_maker(session, text)
    if picked:  # the shop chose this maker on the website: fixed welcome, no AI needed (works with Claude off too)
        _chosen[phone] = picked.id
        welcome = replies.maker_card_welcome(session, picked, lang, new_shop=known is None)
        remember_without_claude(session, phone, text, welcome)
        return welcome
    if not config.ANTHROPIC_API_KEY:
        return i18n.t("retailer_offline", lang)
    makers = session.exec(select(Maker).order_by(Maker.id)).all()
    retailer = (
        f"returning shop {known.name}, {known.city}, prefers {known.language or 'any language'}. "
        "Don't ask for their shop name or city again."
        if known
        else (
            "new. Before any quote, ask for their shop name and city (with anything else missing) and wait for the "
            "answer: the quote is a fixed message, so a question sent with it is never shown."
        )
    )
    chosen = session.get(Maker, _chosen[phone]) if phone in _chosen else None
    if chosen:
        retailer += (
            f"\nThis shop chose {chosen.name} (maker id {chosen.id}) on the website. For any design {chosen.name} "
            f"makes, use {chosen.name} without asking which maker. If they ask for a design {chosen.name} doesn't "
            f"make: say so, list {chosen.name}'s designs first, then say which other maker makes it and its price; "
            "quote another maker only if the shop then asks for that maker. If the shop names another maker, that "
            "choice wins."
        )
    counters = session.exec(
        select(Order).where(Order.retailer_phone == phone, Order.status == OrderStatus.counter_offered)
    ).all()
    if counters:  # the shop answered one with more than a plain yes/no (the router handles plain answers)
        retailer += (
            "\nOpen counter offers from makers, waiting for this shop's answer: "
            + "; ".join(
                f"{o.code} ({orders.rupees(orders.order_total(session, o))}, delivery {o.due_date})" for o in counters
            )
            + ". You can't accept, decline or change them. If the shop answers one with a condition or another "
            "price, say only the maker decides prices, and that they can reply हो or नाही with the order code "
            '(e.g. "हो KS-1041").'
        )

    def designs(m):
        ps = session.exec(select(Product).where(Product.maker_id == m.id).order_by(Product.id)).all()
        return ", ".join(f"{p.name} ₹{p.price_per_pair}" for p in ps) or "no designs yet (can't take orders)"

    system = SYSTEM.format(
        today=config.today().isoformat(),
        makers="\n".join(
            f"- id {m.id}: {m.name}, {m.place}, minimum {m.min_order} pairs. Designs: {designs(m)}" for m in makers
        ),
        retailer=retailer,
    )
    _outbox[phone] = box = _Outbox()
    try:
        reply = run_agent_loop(
            session,
            phone,
            text,
            system,
            TOOLS,
            execute=lambda name, args: run_tool(session, name, args, phone, turn),
            give_up=i18n.t("retailer_agent_gave_up", lang),
        )
        if box.to_create:
            send_order_requests(session, phone, box, lang)
        sent = fixed_reply(session, phone, box, turn, lang, reply)
        if sent and sent != reply:
            remember_sent(session, phone, sent)  # Claude must see what the shop got (S31: a re-quote, not an order)
        return sent or reply
    finally:
        _outbox.pop(phone, None)
