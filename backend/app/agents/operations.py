"""Operations Agent: makers manage orders, stock and capacity on WhatsApp in their own words.

Examples: "आज किती ऑर्डर बाकी आहेत?", "Size 8 Classic 10 jodi add kar",
"KS-1042 approve kar, pan delivery 5 December".

Every tool is limited to this maker's own data and calls the same services as the dashboard,
so the order rules, stock checks and audit log apply exactly as they do there.
"""

import json
from datetime import date

from sqlmodel import Session, select

from ..core import config
from ..core.models import Maker, Order, OrderStatus, Product, Stock
from ..services import audit, feasibility, inventory, orders
from ..whatsapp import messages as i18n
from ..whatsapp import replies
from .base import remember_sent, run_agent_loop

SYSTEM = """You are the operations assistant for {maker} ({place}) on KarigarSetu, on WhatsApp.
The maker uses you to manage bulk orders from retailers, ready stock and production capacity.
Today is {today}.

Rules:
- Reply in the maker's language, short, like a WhatsApp message. This maker's language is {language}.
  Marathi written in English letters ("add kar", "aahe", "jodi", "tayar", "kar") is Marathi, not Hindi.
  Reply in {language} unless the maker clearly writes in another language.
- WhatsApp formatting only: *single stars* for bold, no **double stars**, no # headings, no tables.
- Never show technical words like tool names or status codes (awaiting_maker, in_production); say them plainly
  (e.g. "मंजुरीची वाट", "बनवणे सुरू आहे"). Order codes like KS-1041 are fine.
- Words (use exactly these): a new order from a shop is an order request (ऑर्डर विनंती / ऑर्डर अनुरोध) until the
  maker approves it; then it is confirmed (कन्फर्म). A different price or date, or a design taken out, sent to the
  shop is a counter offer (काउंटर ऑफर, tool propose_change).
- An order can have several designs (lines). Approving approves all of them. To drop one design ("Paytan nako,
  chamda sampla") use propose_change with decline=[{{design, reason}}]; to change one design's price use
  prices=[{{design, price_per_pair}}]. The shop is then asked to accept the rest. Declining every design means
  declining the whole order: use reject_order. A price said about a pending order ("KS-1041 Paytan 520 la padel")
  is for that order (propose_change prices), not the design's list price (set_price is only when the maker says
  it's their new price for all orders). Stages after that: being made (बनवणे सुरू आहे), ready to ship
  (पाठवण्यासाठी तयार), delivered (पोहोचवली). Say "shop" (दुकान), not retailer.
- Don't explain your reasoning and never show calculations ("6+8+9 = 23"); just say the result.
- Write numbers with English digits and amounts with commas as ₹11,000 (like the fixed messages), also in
  Marathi and Hindi.
- "[System note, ...]" shows a fixed message the system sent the maker after your reply (you did not write
  it). It is real and correct: never take it back or say it was a mistake.
- Write Marathi and Hindi in Devanagari script, even when the maker types in English letters.
- A decline reason is shown to the shop: write it in a few words in the shop's language (shop_language).
- Keep design names exactly as they are (Paytan, Kapshi, Kachkadi): never translate them (Paytan is NOT पैठणी).
- Write dates like people say them (24 नोव्हेंबर 2026 / 24 November 2026), never 2026-11-24.
- In Marathi say "जोड्या" for pairs (one pair = "जोडी").
- Always check with the tools first (list_orders / get_order). Never rely on what was said earlier in the chat:
  orders, stock and statuses may have changed since.
- Only do what the maker clearly asked. If it's unclear which order, design, size or date they mean, ask first.
- When the maker states an order's new stage ("KS-1041 production madhe ahe", "ready ahe", "delivered zali") and
  that move is allowed now, do it straight away with update_order_status; don't ask them to confirm. If it isn't
  allowed yet (e.g. still waiting for approval), say so and offer the right next step.
- earliest_possible_date is the system's estimate from stock and capacity. It is not a date the retailer asked
  for; never say the retailer suggested it. due_date is the agreed delivery date (after approval or a change).
- Use the tools for every fact and every change. Never guess stock, dates or prices.
- If the maker asks for automatic messages in another language, use set_message_language.
- New design: use add_design. You need the design name and the price per pair; ask for whichever is missing.
  Pairs per day is 5 and sizes are 6-10 unless the maker says otherwise. Stock starts at 0, so after adding,
  say so and offer to set the ready pairs (use the design code that add_design returns).
- Dates: turn "5 December" or "पुढच्या सोमवारी" into YYYY-MM-DD, using today's date. Assume the next upcoming date.
- Approving with a different delivery date is fine. A different price is a counter offer the shop must accept:
  use propose_change, not approve_order.
- If a design in the order has shop_requested_price, approving gives the shop that price. Only set accept_shop_price=true when
  the maker clearly accepted the shop's price ("dukandarachi 500 chi offer manya"). If the maker just says
  "approve" without mentioning the price, ask first: approve at the shop's price, or send a counter offer at the
  list price? The code refuses approve_order on such an order without accept_shop_price=true.
- A shop_requested_date is accepted by approving, unless the maker gives their own date.
- When approve_order, reject_order, propose_change or update_order_status succeeds, the system sends the maker
  a fixed confirmation (it says sent_by_system); your text is not shown, so just reply "OK".
- After any other change, confirm in one line what was done.
- If a tool returns an error, explain it simply and suggest what to do.

This maker's designs (code: name):
{designs}
"""

_order_code = {"type": "string", "description": "Order code like KS-1042"}
_product = {"type": "string", "description": "Design code, e.g. classic"}

TOOLS = [
    {
        "name": "list_orders",
        "description": "This maker's orders, newest first. Filter by status if useful.",
        "input_schema": {
            "type": "object",
            "properties": {"status": {"type": "string", "enum": [s.value for s in OrderStatus]}},
        },
    },
    {
        "name": "get_order",
        "description": "Full details of one order, with ready vs to-make if it's still pending.",
        "input_schema": {"type": "object", "properties": {"order_code": _order_code}, "required": ["order_code"]},
    },
    {
        "name": "approve_order",
        "description": (
            "Approve a pending order request. Optionally set the delivery date (YYYY-MM-DD). If the shop asked for "
            "a different price, set accept_shop_price=true only when the maker accepted that price."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_code": _order_code,
                "due_date": {"type": "string", "format": "date"},
                "accept_shop_price": {
                    "type": "boolean",
                    "description": "The maker accepted the shop's requested price (needed when there is one)",
                },
            },
            "required": ["order_code"],
        },
    },
    {
        "name": "reject_order",
        "description": "Reject a pending order. The retailer is told politely.",
        "input_schema": {
            "type": "object",
            "properties": {"order_code": _order_code, "reason": {"type": "string"}},
            "required": ["order_code"],
        },
    },
    {
        "name": "propose_change",
        "description": (
            "Send the shop a counter offer on a pending order request: a new delivery date, a new price for one or "
            "more designs, and/or some designs taken out (the rest goes ahead). The shop must accept it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_code": _order_code,
                "due_date": {"type": "string", "format": "date"},
                "price_per_pair": {"type": "integer", "description": "Only for an order with one design"},
                "prices": {
                    "type": "array",
                    "description": "New price per pair for some designs",
                    "items": {
                        "type": "object",
                        "properties": {"design": _product, "price_per_pair": {"type": "integer"}},
                        "required": ["design", "price_per_pair"],
                    },
                },
                "decline": {
                    "type": "array",
                    "description": "Designs the maker can't make for this order, with a short reason",
                    "items": {
                        "type": "object",
                        "properties": {"design": _product, "reason": {"type": "string"}},
                        "required": ["design"],
                    },
                },
                "note": {"type": "string"},
            },
            "required": ["order_code"],
        },
    },
    {
        "name": "update_order_status",
        "description": "Move an approved order forward: in_production, ready, delivered.",
        "input_schema": {
            "type": "object",
            "properties": {
                "order_code": _order_code,
                "to": {"type": "string", "enum": ["in_production", "ready", "delivered"]},
            },
            "required": ["order_code", "to"],
        },
    },
    {
        "name": "get_stock",
        "description": "Ready pairs by size, for one design or all.",
        "input_schema": {"type": "object", "properties": {"product_code": _product}},
    },
    {
        "name": "adjust_stock",
        "description": "Add (positive) or remove (negative) ready pairs of one design and size.",
        "input_schema": {
            "type": "object",
            "properties": {"product_code": _product, "size": {"type": "integer"}, "change": {"type": "integer"}},
            "required": ["product_code", "size", "change"],
        },
    },
    {
        "name": "set_stock",
        "description": "Set ready pairs of one design and size to an exact number.",
        "input_schema": {
            "type": "object",
            "properties": {"product_code": _product, "size": {"type": "integer"}, "ready": {"type": "integer"}},
            "required": ["product_code", "size", "ready"],
        },
    },
    {
        "name": "set_capacity",
        "description": "How many pairs of a design the workshop can make per day.",
        "input_schema": {
            "type": "object",
            "properties": {"product_code": _product, "pairs_per_day": {"type": "integer"}},
            "required": ["product_code", "pairs_per_day"],
        },
    },
    {
        "name": "set_price",
        "description": "Price per pair for a design (applies to new orders).",
        "input_schema": {
            "type": "object",
            "properties": {"product_code": _product, "price_per_pair": {"type": "integer"}},
            "required": ["product_code", "price_per_pair"],
        },
    },
    {
        "name": "set_message_language",
        "description": "Language of the automatic WhatsApp messages this maker gets (order alerts, confirmations).",
        "input_schema": {
            "type": "object",
            "properties": {"language": {"type": "string", "enum": list(i18n.LANGS)}},
            "required": ["language"],
        },
    },
    {
        "name": "add_design",
        "description": "Add a new design this maker sells. Stock starts at 0 for every size.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Design name, e.g. Kolhapuri Kapshi"},
                "price_per_pair": {"type": "integer"},
                "pairs_per_day": {"type": "integer", "description": "Production capacity; 5 if not given"},
                "sizes": {"type": "string", "description": "Comma-separated sizes; 6,7,8,9,10 if not given"},
            },
            "required": ["name", "price_per_pair"],
        },
    },
    {
        "name": "set_buffer_days",
        "description": "Extra days added to every delivery estimate (leather, drying, holidays).",
        "input_schema": {"type": "object", "properties": {"days": {"type": "integer"}}, "required": ["days"]},
    },
]

WRITE_TOOLS = {
    "add_design",
    "approve_order",
    "reject_order",
    "propose_change",
    "update_order_status",
    "adjust_stock",
    "set_stock",
    "set_capacity",
    "set_price",
    "set_buffer_days",
    "set_message_language",
}


# Fixed confirmations for order decisions made in this message (maker id -> texts). They replace Claude's own
# reply, so "approved", "counter offer sent" and stage changes read the same as the 1/2/3 quick replies.
_done_now: dict[int, list[str]] = {}
SENT = {"sent_by_system": True, "note": "The maker gets the fixed confirmation. Reply just: OK"}


def _done(maker: Maker, text: str) -> None:
    _done_now.setdefault(maker.id, []).append(text)


def _date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _order_summary(session: Session, o: Order) -> dict:
    lines = orders.lines_of(session, o)
    return {
        "code": o.code,
        "status": o.status.value,
        "retailer": o.retailer_name,
        "shop_language": o.language or "",
        "city": o.city,
        "designs": [
            {
                "design": ln.product.code,
                "name": ln.product.name,
                "sizes": ln.lines,
                "pairs": ln.pairs,
                "price_per_pair": ln.item.price_per_pair,
                "shop_requested_price": ln.item.requested_price,
                "status": ln.item.status.value,
                "decline_reason": ln.item.decline_reason or None,
            }
            for ln in lines
        ],
        "total_pairs": orders.order_pairs(session, o),
        "total_price": orders.order_total(session, o),
        "shop_requested_date": o.requested_date,
        "earliest_possible_date": o.proposed_date,
        "due_date": o.due_date,
    }


def run_tool(session: Session, maker: Maker, name: str, args: dict, message: str) -> dict:
    lang = maker.language
    try:
        if name in WRITE_TOOLS:  # record what the agent did and why, before doing it
            audit.log(
                session,
                "Ops agent",
                "agent.action",
                f"{name} {json.dumps(args, ensure_ascii=False)} for message: {message[:100]}",
                maker.id,
                args.get("order_code", "").upper() or None,
            )

        if name == "list_orders":
            q = select(Order).where(Order.maker_id == maker.id)
            if args.get("status"):
                q = q.where(Order.status == OrderStatus(args["status"]))
            return {
                "orders": [
                    _order_summary(session, o)
                    for o in session.exec(q.order_by(Order.created_at.desc(), Order.id.desc()).limit(20))
                ]
            }
        if name == "get_order":
            o = orders.get_by_code(session, args["order_code"], maker.id)
            out = _order_summary(session, o)
            if o.status in (OrderStatus.awaiting_maker, OrderStatus.counter_offered):
                out["feasibility"] = orders.feasibility_of(session, o)
            return out
        if name == "approve_order":
            o = orders.get_by_code(session, args["order_code"], maker.id)
            asked = [
                ln
                for ln in orders.lines_of(session, o, active_only=True)
                if ln.item.requested_price is not None and ln.item.requested_price != ln.item.price_per_pair
            ]
            if asked and o.status == OrderStatus.awaiting_maker and args.get("accept_shop_price") is not True:
                # the KS-1041 lesson: never hand the shop a lower price the maker didn't clearly accept
                return {
                    "error": "Not approved. The shop asked for a different price.",
                    "ask_the_maker": "; ".join(
                        f"{ln.product.name}: shop's ₹{ln.item.requested_price}/pair or list ₹{ln.item.price_per_pair}"
                        for ln in asked
                    )
                    + ". Approve at the shop's price (approve_order with accept_shop_price=true), or send a counter "
                    "offer at the list price (propose_change)?",
                    **_order_summary(session, o),
                }
            o = orders.approve(session, o, due_date=_date(args.get("due_date")))
            _done(
                maker,
                replies.safely(
                    lambda: replies.maker_approved(session, o, lang), replies.maker_stage(o, lang), "approval"
                ),
            )
            return {"done": True, "retailer_notified": True, **SENT, **_order_summary(session, o)}
        if name == "reject_order":
            o = orders.reject(
                session, orders.get_by_code(session, args["order_code"], maker.id), args.get("reason", "")
            )
            _done(maker, replies.maker_declined(o, lang))
            return {"done": True, "retailer_notified": True, **SENT, **_order_summary(session, o)}
        if name == "propose_change":
            o = orders.counter(
                session,
                orders.get_by_code(session, args["order_code"], maker.id),
                _date(args.get("due_date")),
                args.get("price_per_pair"),
                args.get("note", ""),
                prices={p["design"]: p["price_per_pair"] for p in args.get("prices") or []},
                decline={d["design"]: d.get("reason", "") for d in args.get("decline") or []},
            )
            _done(
                maker,
                replies.safely(
                    lambda: replies.maker_counter_sent(session, o, lang), replies.maker_stage(o, lang), "counter offer"
                ),
            )
            return {
                "done": True,
                "retailer_notified": True,
                "waiting_for_shop": True,
                **SENT,
                **_order_summary(session, o),
            }
        if name == "update_order_status":
            o = orders.advance(
                session, orders.get_by_code(session, args["order_code"], maker.id), OrderStatus(args["to"])
            )
            _done(maker, replies.maker_stage(o, lang))
            return {"done": True, "retailer_notified": True, **SENT, **_order_summary(session, o)}
        if name == "get_stock":
            q = select(Product).where(Product.maker_id == maker.id)
            if args.get("product_code"):
                q = q.where(Product.code == args["product_code"])
            out = {}
            for p in session.exec(q.order_by(Product.id)):
                rows = {s.size: s.ready for s in session.exec(select(Stock).where(Stock.product_id == p.id))}
                out[p.code] = {
                    "name": p.name,
                    "sizes": {sz: rows.get(sz, 0) for sz in p.size_list()},
                    "pairs_per_day": p.pairs_per_day,
                    "committed_to_production": feasibility.committed_pairs(session, p.id),
                }
            return out or {"error": "No such design"}
        if name == "adjust_stock":
            row = inventory.adjust_stock(
                session, maker, args["product_code"], int(args["size"]), int(args["change"]), actor="Maker"
            )
            return {"done": True, "product_code": args["product_code"], "size": row.size, "ready_now": row.ready}
        if name == "set_stock":
            row = inventory.set_stock(
                session, maker, args["product_code"], int(args["size"]), int(args["ready"]), actor="Maker"
            )
            return {"done": True, "product_code": args["product_code"], "size": row.size, "ready_now": row.ready}
        if name == "set_capacity":
            p = inventory.set_capacity(session, maker, args["product_code"], int(args["pairs_per_day"]), actor="Maker")
            return {"done": True, "design": p.name, "pairs_per_day": p.pairs_per_day}
        if name == "add_design":
            sizes = args.get("sizes") or "6,7,8,9,10"
            if isinstance(sizes, list):
                sizes = ",".join(str(s) for s in sizes)
            p = inventory.add_product(
                session,
                maker,
                args.get("name", ""),
                args.get("price_per_pair"),
                args.get("pairs_per_day") or 5,
                str(sizes),
                actor="Maker",
            )
            return {
                "done": True,
                "design": p.name,
                "design_code": p.code,
                "price_per_pair": p.price_per_pair,
                "pairs_per_day": p.pairs_per_day,
                "sizes": p.size_list(),
                "stock": "0 pairs ready in every size",
            }
        if name == "set_price":
            p = inventory.set_price(session, maker, args["product_code"], int(args["price_per_pair"]), actor="Maker")
            return {"done": True, "design": p.name, "price_per_pair": p.price_per_pair}
        if name == "set_message_language":
            m = inventory.set_maker_settings(session, maker, actor="Maker", language=args["language"])
            return {"done": True, "message_language": m.language}
        if name == "set_buffer_days":
            m = inventory.set_maker_settings(session, maker, actor="Maker", buffer_days=int(args["days"]))
            return {"done": True, "buffer_days": m.buffer_days}
        return {"error": f"Unknown tool {name}"}
    except (orders.OrderError, ValueError, KeyError) as e:
        session.rollback()
        if name in WRITE_TOOLS:
            audit.log(
                session,
                "Ops agent",
                "agent.failed",
                f"{name}: {e}",
                maker.id,
                args.get("order_code", "").upper() or None,
            )
            session.commit()
        return {"error": str(e)}


def handle_maker_message(session: Session, maker: Maker, text: str) -> str:
    if not config.ANTHROPIC_API_KEY:
        return i18n.t("maker_help_offline", maker.language)
    designs = "\n".join(
        f"- {p.code}: {p.name}, sizes {p.sizes}"
        for p in session.exec(select(Product).where(Product.maker_id == maker.id).order_by(Product.id))
    )
    system = SYSTEM.format(
        maker=maker.name,
        place=maker.place,
        today=config.today().isoformat(),
        designs=designs,
        language=maker.language or "Marathi",
    )
    maker_id = maker.id
    _done_now[maker_id] = []
    try:
        reply = run_agent_loop(
            session,
            maker.phone,
            text,
            system,
            TOOLS,
            execute=lambda name, args: run_tool(session, session.get(Maker, maker_id), name, args, text),
            give_up=i18n.t("maker_agent_gave_up", maker.language),
            memory="ops",
        )
        sent = "\n\n".join(_done_now.get(maker_id) or [])
        if sent and sent != reply:
            remember_sent(session, maker.phone, sent, memory="ops")
        return sent or reply
    finally:
        _done_now.pop(maker_id, None)
