"""Fixed WhatsApp messages in English, Marathi and Hindi.

Claude only understands the message and asks for what is missing. Every message that carries an order's
numbers or stage comes from here, so it reads the same every time: quotes, order requests, counter offers,
confirmations, status updates, help text.

    t("retailer_confirmed", "Marathi", code="KS-1041", ...)

To change wording, edit the text here. Keep the {placeholders} the same in all three languages.
"""

import re
from datetime import date

LANGS = ("English", "Marathi", "Hindi")
DEFAULT = "English"


def norm(lang: str | None) -> str:
    """'marathi', 'mr', 'मराठी' -> 'Marathi'. Unknown -> English."""
    s = (lang or "").strip().lower()
    if s in ("marathi", "mr", "मराठी"):
        return "Marathi"
    if s in ("hindi", "hi", "हिंदी", "हिन्दी"):
        return "Hindi"
    return DEFAULT


MONTHS = {
    "Marathi": ["जानेवारी", "फेब्रुवारी", "मार्च", "एप्रिल", "मे", "जून", "जुलै", "ऑगस्ट", "सप्टेंबर", "ऑक्टोबर", "नोव्हेंबर", "डिसेंबर"],
    "Hindi": ["जनवरी", "फ़रवरी", "मार्च", "अप्रैल", "मई", "जून", "जुलाई", "अगस्त", "सितंबर", "अक्टूबर", "नवंबर", "दिसंबर"],
}


def fmt_date(d: date | None, lang: str = DEFAULT) -> str:
    if not d:
        return "-"
    lang = norm(lang)
    if lang in MONTHS:
        return f"{d.day} {MONTHS[lang][d.month - 1]} {d.year}"
    return d.strftime("%d %b %Y")


SIZE_WORD = {"English": "size", "Marathi": "साइज", "Hindi": "साइज़"}


def sizes(lines: dict[int, int], lang: str = DEFAULT, sep: str = ", ") -> str:
    word = SIZE_WORD[norm(lang)]
    return sep.join(f"{word} {s}: {q}" for s, q in sorted(lines.items()))


# Order stages, the same words everywhere (WhatsApp in 3 languages, dashboard, agents' instructions):
#   🧾 Quote (कोटेशन)  ->  📨 Order request (ऑर्डर विनंती / ऑर्डर अनुरोध)  ->  🔁 Counter offer (काउंटर ऑफर)
#   ->  ✅ Order confirmed (कन्फर्म)  ->  🛠 Being made  ->  📦 Ready to ship  ->  🚚 Delivered.   ❌ Cancelled.
# "Confirmed" is only ever said after the maker approves (or the shop accepts the maker's counter offer).
STATUS = {
    "awaiting_maker": {
        "English": "order request, waiting for the maker's approval",
        "Marathi": "ऑर्डर विनंती, कारागिराच्या मंजुरीची वाट",
        "Hindi": "ऑर्डर अनुरोध, कारीगर की मंज़ूरी का इंतज़ार",
    },
    "counter_offered": {
        "English": "counter offer, waiting for the shop's reply",
        "Marathi": "काउंटर ऑफर, दुकानाच्या उत्तराची वाट",
        "Hindi": "काउंटर ऑफर, दुकान के जवाब का इंतज़ार",
    },
    "approved": {"English": "confirmed", "Marathi": "कन्फर्म", "Hindi": "कन्फ़र्म"},
    "in_production": {"English": "being made", "Marathi": "बनवणे सुरू आहे", "Hindi": "बन रहा है"},
    "ready": {"English": "ready to ship", "Marathi": "पाठवण्यासाठी तयार", "Hindi": "भेजने के लिए तैयार"},
    "delivered": {"English": "delivered", "Marathi": "पोहोचवली", "Hindi": "पहुंचा दिया गया"},
    "rejected": {"English": "cancelled", "Marathi": "रद्द", "Hindi": "रद्द"},
}
ICON = {
    "awaiting_maker": "📨",
    "counter_offered": "🔁",
    "approved": "✅",
    "in_production": "🛠",
    "ready": "📦",
    "delivered": "🚚",
    "rejected": "❌",
}


def rupees(n: int) -> str:
    """Indian grouping, as shops and makers read money: ₹27,500 · ₹1,10,000 · ₹11,00,000."""
    sign, digits = ("-" if n < 0 else ""), str(abs(int(n)))
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        pairs = []
        while len(head) > 2:
            pairs.insert(0, head[-2:])
            head = head[:-2]
        digits = ",".join([head, *pairs, tail])
    return f"₹{sign}{digits}"


def item_lines(items: list[dict], lang: str = DEFAULT, stock: bool = False, asks: str = "") -> str:
    """One line per design of an order or quote:
        • Kolhapuri Classic (साइज 8: 15 · साइज 9: 15): 30 × ₹550 = ₹16,500
        ✗ Paytan: कारागिराने नाकारली (चामडं संपलं)
    items: dicts with product, lines {size: qty}, price, and optionally active, reason, ready, to_make,
    requested_price, was_price. stock=True adds "ready / make" (for the maker). asks="maker" or "shop" adds the
    shop's wished price ("shop asks ₹450" / "you asked ₹450")."""
    out = []
    for it in items:
        if it.get("active", True) is False:
            reason = t("line_reason", lang, reason=it["reason"]) if it.get("reason") else ""
            out.append(t("line_declined", lang, product=it["product"], reason=reason))
            continue
        pairs = sum(it["lines"].values())
        extra = ""
        if it.get("was_price") and it["was_price"] != it["price"]:
            extra += t("line_was", lang, price=rupees(it["was_price"]))
        if asks and it.get("requested_price") and it["requested_price"] != it["price"]:
            key = "line_shop_asks" if asks == "maker" else "line_you_asked"
            extra += t(key, lang, price=rupees(it["requested_price"]))
        if stock:
            extra += t("line_stock", lang, ready=it.get("ready", 0), to_make=it.get("to_make", 0))
        out.append(
            t(
                "line",
                lang,
                product=it["product"],
                sizes=sizes(it["lines"], lang, sep=" · "),
                pairs=pairs,
                price=rupees(it["price"]),
                total=rupees(pairs * it["price"]),
                extra=extra,
            )
        )
    return "\n".join(out)


def total_line(items: list[dict], lang: str = DEFAULT) -> str:
    """Total of the active lines: "एकूण 50 जोड्या · ₹26,100"."""
    live = [it for it in items if it.get("active", True) is not False]
    pairs = sum(sum(it["lines"].values()) for it in live)
    money = sum(sum(it["lines"].values()) * it["price"] for it in live)
    return t("total_line", lang, total=pairs, total_price=rupees(money))


def status(value: str, lang: str = DEFAULT) -> str:
    return STATUS.get(value, {}).get(norm(lang), value)


def icon(value: str) -> str:
    return ICON.get(value, "")


TEXTS = {
    # ---- to the maker ----
    "maker_new_order": {
        "English": "📨 *New order request {code}*\nShop: {retailer}{city}\n{lines}\n*{total_line}* · earliest {date}{request}\n\n{menu}",
        "Marathi": "📨 *नवीन ऑर्डर विनंती {code}*\nदुकान: {retailer}{city}\n{lines}\n*{total_line}* · सर्वात लवकर {date}{request}\n\n{menu}",
        "Hindi": "📨 *नया ऑर्डर अनुरोध {code}*\nदुकान: {retailer}{city}\n{lines}\n*{total_line}* · सबसे जल्दी {date}{request}\n\n{menu}",
    },
    "maker_shop_request": {
        "English": "\nShop's request: {text}",
        "Marathi": "\nदुकानाची विनंती: {text}",
        "Hindi": "\nदुकान का अनुरोध: {text}",
    },
    "maker_shop_date": {
        "English": "\nShop's request: delivery by {date}",
        "Marathi": "\nदुकानाची विनंती: डिलिव्हरी {date} पर्यंत",
        "Hindi": "\nदुकान का अनुरोध: डिलीवरी {date} तक",
    },
    "maker_shop_date_too_early": {
        "English": "\nShop's request: delivery by {date} (earliest possible is {earliest}; for another date, reply *3* counter offer)",
        "Marathi": "\nदुकानाची विनंती: डिलिव्हरी {date} पर्यंत (सर्वात लवकर शक्य {earliest}; दुसऱ्या तारखेसाठी *3* काउंटर ऑफर)",
        "Hindi": "\nदुकान का अनुरोध: डिलीवरी {date} तक (सबसे जल्दी संभव {earliest}; दूसरी तारीख के लिए *3* काउंटर ऑफर)",
    },
    "maker_which_order": {
        "English": "{n} order requests are waiting: {codes}. Add the code, e.g. {example}",
        "Marathi": "{n} ऑर्डर विनंत्या मंजुरीची वाट पाहत आहेत: {codes}. कोडसह पाठवा, उदा. {example}",
        "Hindi": "{n} ऑर्डर अनुरोध मंज़ूरी का इंतज़ार कर रहे हैं: {codes}. कोड के साथ भेजें, जैसे {example}",
    },
    "maker_menu": {
        "English": "Reply: *1* approve · *2* decline · *3* counter offer",
        "Marathi": "उत्तर द्या: *1* मंजूर · *2* नाकारा · *3* काउंटर ऑफर",
        "Hindi": "जवाब दें: *1* मंज़ूर · *2* मना करें · *3* काउंटर ऑफर",
    },
    "maker_menu_request": {
        "English": "Reply: *1* approve with the shop's request ({summary}) · *2* decline · *3* counter offer",
        "Marathi": "उत्तर द्या: *1* दुकानाची विनंती मान्य करून मंजूर ({summary}) · *2* नाकारा · *3* काउंटर ऑफर",
        "Hindi": "जवाब दें: *1* दुकान का अनुरोध मानकर मंज़ूर ({summary}) · *2* मना करें · *3* काउंटर ऑफर",
    },
    "summary_date": {"English": "delivery {date}", "Marathi": "डिलिव्हरी {date}", "Hindi": "डिलीवरी {date}"},
    "per_pair": {"English": "{price}/pair", "Marathi": "{price}/जोडी", "Hindi": "{price}/जोड़ी"},
    "maker_approved": {
        "English": "✅ {code} approved: {total_line}. Delivery by {date}. The shop has been told.{accepted}",
        "Marathi": "✅ {code} मंजूर: {total_line}. डिलिव्हरी {date} पर्यंत. दुकानाला कळवले.{accepted}",
        "Hindi": "✅ {code} मंज़ूर: {total_line}. डिलीवरी {date} तक. दुकान को बता दिया.{accepted}",
    },
    "maker_request_accepted": {
        "English": "\n(Shop's request accepted: {what}.)",
        "Marathi": "\n(दुकानाची विनंती मान्य: {what}.)",
        "Hindi": "\n(दुकान का अनुरोध माना: {what}.)",
    },
    "maker_rejected": {
        "English": "❌ Order request {code} declined. The shop has been told.",
        "Marathi": "❌ ऑर्डर विनंती {code} नाकारली. दुकानाला कळवले.",
        "Hindi": "❌ ऑर्डर अनुरोध {code} नामंज़ूर. दुकान को बता दिया.",
    },
    "maker_counter_sent": {
        "English": "🔁 Counter offer for {code} sent to the shop:\n{lines}\n{total_line}, delivery {date}. We'll tell you when they reply.",
        "Marathi": "🔁 {code} साठी काउंटर ऑफर दुकानाला पाठवली:\n{lines}\n{total_line}, डिलिव्हरी {date}. उत्तर आल्यावर कळवू.",
        "Hindi": "🔁 {code} के लिए काउंटर ऑफर दुकान को भेजा:\n{lines}\n{total_line}, डिलीवरी {date}. जवाब आने पर बताएंगे.",
    },
    "maker_counter_accepted": {
        "English": "✅ {retailer} accepted your counter offer for {code}: {total_line}. Order confirmed, delivery by {date}.",
        "Marathi": "✅ {retailer} यांनी {code} साठी तुमची काउंटर ऑफर स्वीकारली: {total_line}. ऑर्डर कन्फर्म, डिलिव्हरी {date} पर्यंत.",
        "Hindi": "✅ {retailer} ने {code} के लिए आपका काउंटर ऑफर मान लिया: {total_line}. ऑर्डर कन्फ़र्म, डिलीवरी {date} तक.",
    },
    "maker_counter_declined": {
        "English": "❌ {retailer} declined your counter offer for {code}. The order is cancelled.",
        "Marathi": "❌ {retailer} यांनी {code} साठी तुमची काउंटर ऑफर नाकारली. ऑर्डर रद्द.",
        "Hindi": "❌ {retailer} ने {code} के लिए आपका काउंटर ऑफर नहीं माना. ऑर्डर रद्द.",
    },
    "maker_status_done": {
        "English": "{icon} {code}: {status}. The shop has been told.",
        "Marathi": "{icon} {code}: {status}. दुकानाला कळवले.",
        "Hindi": "{icon} {code}: {status}. दुकान को बता दिया.",
    },
    "maker_change_help": {
        "English": (
            "🔁 To send a counter offer for {code}, reply like: 3 {code} 2026-12-01 600 "
            "(new date and/or price per pair), or use your dashboard."
        ),
        "Marathi": (
            "🔁 {code} साठी काउंटर ऑफर पाठवण्यासाठी असे पाठवा: 3 {code} 2026-12-01 600 "
            "(नवीन तारीख आणि/किंवा प्रति जोडी दर), किंवा डॅशबोर्ड वापरा."
        ),
        "Hindi": (
            "🔁 {code} के लिए काउंटर ऑफर भेजने के लिए ऐसे भेजें: 3 {code} 2026-12-01 600 "
            "(नई तारीख और/या प्रति जोड़ी दाम), या डैशबोर्ड इस्तेमाल करें."
        ),
    },
    "maker_nothing_pending": {
        "English": "No order request is waiting for your approval.",
        "Marathi": "मंजुरीसाठी कोणतीही ऑर्डर विनंती बाकी नाही.",
        "Hindi": "मंज़ूरी के लिए कोई ऑर्डर अनुरोध बाकी नहीं है.",
    },
    "maker_help_offline": {
        "English": (
            "Reply: *1* approve · *2* decline · *3* counter offer. "
            "(The assistant for other requests is offline right now. Your dashboard has everything.)"
        ),
        "Marathi": (
            "उत्तर द्या: *1* मंजूर · *2* नाकारा · *3* काउंटर ऑफर. "
            "(इतर कामांसाठीचा सहाय्यक सध्या बंद आहे. सर्व माहिती डॅशबोर्डवर आहे.)"
        ),
        "Hindi": (
            "जवाब दें: *1* मंज़ूर · *2* मना करें · *3* काउंटर ऑफर. (बाकी कामों के लिए सहायक अभी बंद है. सारी जानकारी डैशबोर्ड पर है.)"
        ),
    },
    "maker_agent_gave_up": {
        "English": "Sorry, I couldn't finish that. Please try again or use your dashboard.",
        "Marathi": "माफ करा, हे पूर्ण करता आले नाही. पुन्हा प्रयत्न करा किंवा डॅशबोर्ड वापरा.",
        "Hindi": "माफ़ कीजिए, यह पूरा नहीं हो सका. फिर से कोशिश करें या डैशबोर्ड इस्तेमाल करें.",
    },
    "account_approved": {
        "English": (
            "Namaste {name}! {business} is now approved on KarigarSetu. "
            "You can log in to your dashboard with your email and password."
        ),
        "Marathi": (
            "नमस्कार {name}! {business} ला KarigarSetu वर मंजुरी मिळाली आहे. तुमचा ईमेल आणि पासवर्ड वापरून डॅशबोर्डवर लॉगिन करा."
        ),
        "Hindi": ("नमस्ते {name}! {business} को KarigarSetu पर मंज़ूरी मिल गई है. अपने ईमेल और पासवर्ड से डैशबोर्ड पर लॉगिन करें."),
    },
    # ---- to the shop (retailer) ----
    "quote_block": {
        "English": "🧾 *Quote{n}* (not an order yet)\n{maker}, {place}\n{lines}\n*{total_line}*\nReady now {ready} · To be made {to_make}\nEarliest delivery: {date}{requests}",
        "Marathi": "🧾 *कोटेशन{n}* (ही अजून ऑर्डर नाही)\n{maker}, {place}\n{lines}\n*{total_line}*\nआत्ता तयार {ready} · बनवायच्या {to_make}\nसर्वात लवकर डिलिव्हरी: {date}{requests}",
        "Hindi": "🧾 *कोटेशन{n}* (यह अभी ऑर्डर नहीं है)\n{maker}, {place}\n{lines}\n*{total_line}*\nअभी तैयार {ready} · बनानी हैं {to_make}\nसबसे जल्दी डिलीवरी: {date}{requests}",
    },
    "quote_req_price": {
        "English": "\nYou asked {price}/pair for {product}: the maker will decide. Until then the price is {list_price}.",
        "Marathi": "\n{product} साठी तुम्ही मागितलेला दर {price}/जोडी: कारागीर ठरवतील. तोपर्यंत दर {list_price}.",
        "Hindi": "\n{product} के लिए आपने {price}/जोड़ी माँगा है: कारीगर तय करेंगे. तब तक दाम {list_price}.",
    },
    "quote_req_date": {
        "English": "\nYou asked for delivery by {date}: the maker will confirm.",
        "Marathi": "\nतुम्ही मागितलेली तारीख {date}: कारागीर कन्फर्म करतील.",
        "Hindi": "\nआपकी माँगी तारीख {date}: कारीगर कन्फ़र्म करेंगे.",
    },
    "quote_req_date_too_early": {
        "English": "\nYou asked for {date}: the earliest possible is {earliest}.",
        "Marathi": "\nतुम्ही मागितलेली तारीख {date}: सर्वात लवकर शक्य {earliest}.",
        "Hindi": "\nआपकी माँगी तारीख {date}: सबसे जल्दी संभव {earliest}.",
    },
    "quote_footer": {
        "English": "Reply *YES* to send this to the maker, *NO* to cancel, or tell me what to change.",
        "Marathi": "कारागिराकडे पाठवण्यासाठी *हो*, रद्द करण्यासाठी *नाही* पाठवा, किंवा काय बदलायचे ते सांगा.",
        "Hindi": "कारीगर को भेजने के लिए *हां*, रद्द करने के लिए *नहीं* भेजें, या बताइए क्या बदलना है.",
    },
    "quote_footer_many": {
        "English": "Reply *YES* to send all {n} ({n} separate order requests, one per maker), *NO* to cancel, or tell me what to change.",
        "Marathi": "सगळी {n} पाठवण्यासाठी *हो* पाठवा ({n} वेगळ्या ऑर्डर विनंत्या, प्रत्येक कारागिराला एक), रद्द करण्यासाठी *नाही*, किंवा काय बदलायचे ते सांगा.",
        "Hindi": "सभी {n} भेजने के लिए *हां* भेजें ({n} अलग ऑर्डर अनुरोध, हर कारीगर को एक), रद्द करने के लिए *नहीं*, या बताइए क्या बदलना है.",
    },
    "below_minimum": {
        "English": (
            "{maker} takes orders of at least {minimum} pairs (all designs together); this is {total}. "
            "Add pairs or another design from them and I'll send a new quote."
        ),
        "Marathi": (
            "{maker} कडे किमान {minimum} जोड्यांची ऑर्डर लागते (सगळ्या डिझाइन मिळून); ही {total} जोड्यांची आहे. "
            "जोड्या किंवा त्यांची दुसरी डिझाइन वाढवा, मग नवीन कोटेशन पाठवतो."
        ),
        "Hindi": (
            "{maker} कम से कम {minimum} जोड़ी का ऑर्डर लेते हैं (सारे डिज़ाइन मिलाकर); यह {total} जोड़ी है. "
            "जोड़ी या उनका दूसरा डिज़ाइन जोड़िए, फिर नया कोटेशन भेजूंगा."
        ),
    },
    "order_request_failed": {
        "English": "❌ {product}: could not be sent (stock or capacity changed). Ask me for a new quote.",
        "Marathi": "❌ {product}: पाठवता आली नाही (स्टॉक किंवा क्षमता बदलली). नवीन कोटेशन मागा.",
        "Hindi": "❌ {product}: भेजा नहीं जा सका (स्टॉक या क्षमता बदली). नया कोटेशन माँगिए.",
    },
    "grand_total": {
        "English": "*All {n} together: {total} pairs · {total_price}*",
        "Marathi": "*सगळी {n} मिळून: {total} जोड्या · {total_price}*",
        "Hindi": "*सभी {n} मिलाकर: {total} जोड़ी · {total_price}*",
    },
    "quote_changed": {
        "English": "⚠️ The price or delivery date changed since your quote, so nothing was sent yet. "
        "Here is the new quote: reply *YES* again to send it.",
        "Marathi": "⚠️ तुमच्या कोटेशननंतर दर किंवा डिलिव्हरी तारीख बदलली, म्हणून अजून काहीही पाठवले नाही. "
        "नवीन कोटेशन खाली आहे: पाठवण्यासाठी पुन्हा *हो* पाठवा.",
        "Hindi": "⚠️ आपके कोटेशन के बाद दाम या डिलीवरी की तारीख बदल गई, इसलिए अभी कुछ नहीं भेजा. "
        "नया कोटेशन नीचे है: भेजने के लिए फिर से *हां* भेजें.",
    },
    "quote_cancelled": {
        "English": "🧾 Quote cancelled. Nothing was sent to the maker. Message me any time for a new quote.",
        "Marathi": "🧾 कोटेशन रद्द. कारागिराकडे काहीही पाठवले नाही. नवीन कोटेशनसाठी कधीही मेसेज करा.",
        "Hindi": "🧾 कोटेशन रद्द. कारीगर को कुछ नहीं भेजा गया. नए कोटेशन के लिए कभी भी मैसेज करें.",
    },
    "order_request_block": {
        "English": "📨 *Order request {code}* sent to {maker}.\n{lines}\n{total_line}{requests}",
        "Marathi": "📨 *ऑर्डर विनंती {code}* {maker} कडे पाठवली.\n{lines}\n{total_line}{requests}",
        "Hindi": "📨 *ऑर्डर अनुरोध {code}* {maker} को भेजा गया.\n{lines}\n{total_line}{requests}",
    },
    "order_request_short": {
        "English": "📨 *Order request {codes}* sent to the maker. *Not confirmed yet:* we'll message you here.",
        "Marathi": "📨 *ऑर्डर विनंती {codes}* कारागिराकडे पाठवली. *अजून कन्फर्म नाही:* उत्तर आल्यावर इथे कळवू.",
        "Hindi": "📨 *ऑर्डर अनुरोध {codes}* कारीगर को भेजा गया. *अभी कन्फ़र्म नहीं:* जवाब आते ही यहीं बताएंगे.",
    },
    "order_request_wish": {
        "English": "\nYour request ({what}) has been passed to the maker.",
        "Marathi": "\nतुमची विनंती ({what}) कारागिराला कळवली आहे.",
        "Hindi": "\nआपका अनुरोध ({what}) कारीगर को भेज दिया गया है.",
    },
    "order_request_footer": {
        "English": "*Not confirmed yet:* the maker will approve, change or decline it. We'll message you here.",
        "Marathi": "*अजून कन्फर्म नाही:* कारागीर मंजूर करतील, बदल सुचवतील किंवा नाकारतील. उत्तर आल्यावर इथे कळवू.",
        "Hindi": "*अभी कन्फ़र्म नहीं:* कारीगर मंज़ूर करेंगे, बदलाव सुझाएंगे या मना करेंगे. जवाब आते ही यहीं बताएंगे.",
    },
    "retailer_status": {
        "English": "{icon} *{code}* · {status}\n{lines}\n{total_line}{when}",
        "Marathi": "{icon} *{code}* · {status}\n{lines}\n{total_line}{when}",
        "Hindi": "{icon} *{code}* · {status}\n{lines}\n{total_line}{when}",
    },
    "when_due": {
        "English": "\nDelivery by {date}",
        "Marathi": "\nडिलिव्हरी {date} पर्यंत",
        "Hindi": "\nडिलीवरी {date} तक",
    },
    "when_earliest": {
        "English": "\nEarliest delivery: {date}",
        "Marathi": "\nसर्वात लवकर डिलिव्हरी: {date}",
        "Hindi": "\nसबसे जल्दी डिलीवरी: {date}",
    },
    "retailer_confirmed": {
        "English": "✅ *Order {code} confirmed* by {maker}.\n{lines}\n*{total_line}*. Delivery by {date}.\nWe'll send updates here.",
        "Marathi": "✅ *ऑर्डर {code} कन्फर्म* — {maker} यांनी मंजूर केली.\n{lines}\n*{total_line}*. डिलिव्हरी {date} पर्यंत.\nपुढील अपडेट इथेच पाठवू.",
        "Hindi": "✅ *ऑर्डर {code} कन्फ़र्म* — {maker} ने मंज़ूर किया.\n{lines}\n*{total_line}*. डिलीवरी {date} तक.\nआगे के अपडेट यहीं भेजेंगे.",
    },
    "retailer_declined": {
        "English": (
            "❌ Sorry, {maker} can't take order request {code}.{reason}\nYou can order from another maker on KarigarSetu."
        ),
        "Marathi": (
            "❌ माफ करा, {maker} ऑर्डर विनंती {code} स्वीकारू शकत नाहीत.{reason}\n"
            "तुम्ही KarigarSetu वरील दुसऱ्या कारागिराकडे ऑर्डर देऊ शकता."
        ),
        "Hindi": (
            "❌ माफ़ कीजिए, {maker} ऑर्डर अनुरोध {code} स्वीकार नहीं कर सकते.{reason}\n"
            "आप KarigarSetu पर किसी दूसरे कारीगर से ऑर्डर कर सकते हैं."
        ),
    },
    "reason": {"English": " Reason: {reason}.", "Marathi": " कारण: {reason}.", "Hindi": " कारण: {reason}."},
    "retailer_counter": {
        "English": "🔁 *Counter offer for {code}*\n{maker} can do:\n{lines}\n*{total_line}*, delivery by {date}.{note}\nReply *YES* to confirm the order or *NO* to cancel it.",
        "Marathi": "🔁 *{code} साठी काउंटर ऑफर* (कारागिराचे बदल)\n{maker} हे करू शकतात:\n{lines}\n*{total_line}*, डिलिव्हरी {date} पर्यंत.{note}\nऑर्डर कन्फर्म करण्यासाठी *हो*, रद्द करण्यासाठी *नाही* पाठवा.",
        "Hindi": "🔁 *{code} के लिए काउंटर ऑफर* (कारीगर के बदलाव)\n{maker} यह कर सकते हैं:\n{lines}\n*{total_line}*, डिलीवरी {date} तक.{note}\nऑर्डर कन्फ़र्म करने के लिए *हां*, रद्द करने के लिए *नहीं* भेजें.",
    },
    "note": {"English": "\nNote: {note}", "Marathi": "\nटीप: {note}", "Hindi": "\nनोट: {note}"},
    "retailer_which_counter": {
        "English": "You have {n} counter offers open: {codes}. Reply with the code, e.g. *{example}*.",
        "Marathi": "तुमच्या {n} काउंटर ऑफर उत्तराच्या प्रतीक्षेत आहेत: {codes}. कोडसह उत्तर द्या, उदा. *{example}*.",
        "Hindi": "आपके {n} काउंटर ऑफर जवाब के इंतज़ार में हैं: {codes}. कोड के साथ जवाब दें, जैसे *{example}*.",
    },
    "retailer_cancelled": {
        "English": "❌ *Order {code} cancelled*: you declined the counter offer.",
        "Marathi": "❌ *ऑर्डर {code} रद्द*: तुम्ही काउंटर ऑफर नाकारली.",
        "Hindi": "❌ *ऑर्डर {code} रद्द*: आपने काउंटर ऑफर नहीं माना.",
    },
    "status_update": {
        "English": "{icon} *{code}*: {status}.",
        "Marathi": "{icon} *ऑर्डर {code}*: {status}.",
        "Hindi": "{icon} *ऑर्डर {code}*: {status}.",
    },
    "retailer_offline": {
        "English": "Thanks for your message! Our order assistant is offline right now. The maker will get back to you soon.",
        "Marathi": "तुमच्या संदेशाबद्दल धन्यवाद! आमचा ऑर्डर सहाय्यक सध्या बंद आहे. कारागीर लवकरच तुमच्याशी संपर्क करतील.",
        "Hindi": "आपके संदेश के लिए धन्यवाद! हमारा ऑर्डर सहायक अभी बंद है. कारीगर जल्द ही आपसे संपर्क करेंगे.",
    },
    "retailer_agent_gave_up": {
        "English": "Sorry, I couldn't finish that. The maker will get back to you.",
        "Marathi": "माफ करा, हे पूर्ण करता आले नाही. कारागीर लवकरच संपर्क करतील.",
        "Hindi": "माफ़ कीजिए, यह पूरा नहीं हो सका. कारीगर जल्द ही संपर्क करेंगे.",
    },
    "line": {
        "English": "• {product} ({sizes}): {pairs} × {price} = {total}{extra}",
        "Marathi": "• {product} ({sizes}): {pairs} × {price} = {total}{extra}",
        "Hindi": "• {product} ({sizes}): {pairs} × {price} = {total}{extra}",
    },
    "line_declined": {
        "English": "✗ {product}: declined by the maker{reason}",
        "Marathi": "✗ {product}: कारागिराने नाकारली{reason}",
        "Hindi": "✗ {product}: कारीगर ने मना किया{reason}",
    },
    "line_reason": {
        "English": " ({reason})",
        "Marathi": " ({reason})",
        "Hindi": " ({reason})",
    },
    "line_stock": {
        "English": " · ready {ready} · make {to_make}",
        "Marathi": " · तयार {ready} · बनवायच्या {to_make}",
        "Hindi": " · तैयार {ready} · बनानी हैं {to_make}",
    },
    "line_was": {
        "English": " (was {price})",
        "Marathi": " (आधी {price})",
        "Hindi": " (पहले {price})",
    },
    "line_shop_asks": {
        "English": " · shop asks {price}",
        "Marathi": " · दुकानाची विनंती {price}",
        "Hindi": " · दुकान का अनुरोध {price}",
    },
    "line_you_asked": {
        "English": " · you asked {price}",
        "Marathi": " · तुमची विनंती {price}",
        "Hindi": " · आपका अनुरोध {price}",
    },
    "total_line": {
        "English": "Total {total} pairs · {total_price}",
        "Marathi": "एकूण {total} जोड्या · {total_price}",
        "Hindi": "कुल {total} जोड़ी · {total_price}",
    },
    "maker_menu_lines": {
        "English": "\nTo drop one design, write e.g. *Paytan nako* (the shop is asked to accept the rest).",
        "Marathi": "\nएक डिझाइन वगळायची असेल तर लिहा, उदा. *Paytan nako* (बाकीसाठी दुकानाला विचारले जाईल).",
        "Hindi": "\nएक डिज़ाइन हटाना हो तो लिखें, जैसे *Paytan nahi* (बाकी के लिए दुकान से पूछा जाएगा).",
    },
    "summary_total": {
        "English": "total {total_price}",
        "Marathi": "एकूण {total_price}",
        "Hindi": "कुल {total_price}",
    },
    "maker_counter_which_design": {
        "English": "{code} has {n} designs ({designs}). Say which one gets the new price, e.g. *{example} 450 kar*, or use your dashboard.",
        "Marathi": "{code} मध्ये {n} डिझाइन आहेत ({designs}). नवीन दर कोणत्या डिझाइनला ते सांगा, उदा. *{example} 450 kar*, किंवा डॅशबोर्ड वापरा.",
        "Hindi": "{code} में {n} डिज़ाइन हैं ({designs}). नया दाम किस डिज़ाइन का है बताइए, जैसे *{example} 450 kar do*, या डैशबोर्ड इस्तेमाल करें.",
    },
    "maker_menu_many": {
        "English": "Reply: *1* approve all · *2* decline all · *3* counter offer",
        "Marathi": "उत्तर द्या: *1* सगळी मंजूर · *2* सगळी नाकारा · *3* काउंटर ऑफर",
        "Hindi": "जवाब दें: *1* सब मंज़ूर · *2* सब नामंज़ूर · *3* काउंटर ऑफर",
    },
    "maker_menu_request_many": {
        "English": "Reply: *1* approve all with the shop's request ({summary}) · *2* decline all · *3* counter offer",
        "Marathi": "उत्तर द्या: *1* दुकानाची विनंती मान्य करून सगळी मंजूर ({summary}) · *2* सगळी नाकारा · *3* काउंटर ऑफर",
        "Hindi": "जवाब दें: *1* दुकान का अनुरोध मानकर सब मंज़ूर ({summary}) · *2* सब नामंज़ूर · *3* काउंटर ऑफर",
    },
    "maker_card_welcome": {
        "English": "👋 Welcome! You're ordering from *{maker}*, {place}.\nDesigns:\n{designs}\nMinimum order: {min} pairs (all designs together).\nTell me the design and pairs per size, e.g. *{example}: size 8 – 20, size 9 – 10*.{ask_shop}",
        "Marathi": "👋 नमस्कार! तुम्ही *{maker}*, {place} यांच्याकडे ऑर्डर करत आहात.\nडिझाइन:\n{designs}\nकिमान ऑर्डर: {min} जोड्या (सगळ्या डिझाइन मिळून).\nडिझाइन आणि प्रत्येक साइजच्या जोड्या सांगा, उदा. *{example}: साइज 8 – 20, साइज 9 – 10*.{ask_shop}",
        "Hindi": "👋 नमस्ते! आप *{maker}*, {place} से ऑर्डर कर रहे हैं.\nडिज़ाइन:\n{designs}\nकम से कम ऑर्डर: {min} जोड़ी (सभी डिज़ाइन मिलाकर).\nडिज़ाइन और हर साइज़ की जोड़ी बताइए, जैसे *{example}: साइज़ 8 – 20, साइज़ 9 – 10*.{ask_shop}",
    },
    "maker_card_ask_shop": {
        "English": "\nAlso tell me your shop name and city.",
        "Marathi": "\nतुमच्या दुकानाचे नाव आणि शहरही सांगा.",
        "Hindi": "\nअपनी दुकान का नाम और शहर भी बताइए.",
    },
    "card_design_line": {
        "English": "• {name} · {price}/pair",
        "Marathi": "• {name} · {price}/जोडी",
        "Hindi": "• {name} · {price}/जोड़ी",
    },
    # ---- to anyone ----
    "not_text": {
        "English": "Sorry, I can only read text messages for now. Please type your message.",
        "Marathi": "माफ करा, सध्या फक्त लिहिलेले संदेश वाचता येतात. कृपया तुमचा संदेश टाइप करा.",
        "Hindi": "माफ़ कीजिए, अभी सिर्फ़ लिखे हुए संदेश पढ़े जा सकते हैं. कृपया अपना संदेश टाइप करें.",
    },
}


def t(key: str, lang: str | None = DEFAULT, **values) -> str:
    texts = TEXTS[key]
    return texts.get(norm(lang), texts[DEFAULT]).format(**values)


# ---- guess the language of a message from someone we don't know yet ----

_MARATHI = {
    "आहे",
    "आहेत",
    "मला",
    "हवे",
    "हव्यात",
    "हवेत",
    "पाहिजे",
    "पाहिजेत",
    "जोड्या",
    "जोडी",
    "नाही",
    "किती",
    "तुम्ही",
    "आम्हाला",
    "आणि",
    "करा",
    "द्या",
    "पाठवा",
    "कधी",
    "माझे",
    "माझी",
    "हो",
    "नको",
    "mala",
    "pahije",
    "pahijet",
    "havya",
    "hawya",
    "jodya",
    "jodi",
    "aahe",
    "ahe",
    "kiti",
    "nahi",
    "kara",
    "dya",
    "patha",
    "pathva",
    "amhala",
    "tumhi",
    "kadhi",
}
_HINDI = {
    "है",
    "हैं",
    "मुझे",
    "चाहिए",
    "जोड़ी",
    "जोड़े",
    "नहीं",
    "कितने",
    "कितना",
    "आप",
    "और",
    "करो",
    "करें",
    "दो",
    "भेजो",
    "कब",
    "मेरा",
    "मेरी",
    "हम",
    "हमें",
    "हां",
    "हाँ",
    "भाई",
    "mujhe",
    "chahiye",
    "chaiye",
    "jodi",
    "jode",
    "nahin",
    "kitne",
    "kitna",
    "aap",
    "karo",
    "bhejo",
    "kab",
    "mera",
    "humein",
    "hame",
    "bhai",
    "haan",
    "tak",
    "hai",
    "hain",
}


def detect(text: str) -> str:
    """Best guess: Marathi, Hindi or English, from common words. Ties go to Marathi in Devanagari."""
    words = set(re.findall(r"[\wऀ-ॿ]+", (text or "").lower()))
    mr, hi = len(words & _MARATHI), len(words & _HINDI)
    if mr == hi == 0:
        return "Marathi" if re.search(r"[ऀ-ॿ]", text or "") else DEFAULT
    return "Marathi" if mr >= hi else "Hindi"
