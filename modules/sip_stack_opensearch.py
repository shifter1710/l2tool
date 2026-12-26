from services.opensearch import build_discover_url, configured_search_period

SEARCH_PERIOD = ("now-1M", "now")


def msisdn_query(msisdn):
    if msisdn.startswith("7"):
        return f"*{msisdn[1:]}"

    return f"*{msisdn}"


def _ten_digit_phone(phone):
    """10-значный номер: ведущая 7 срезается, как mgw_phone в пакетной таблице."""
    phone = str(phone or "")
    if len(phone) == 11 and phone.startswith("7"):
        return phone[1:]
    return phone


def both_phones_query(phone_a, phone_b):
    """Запрос пакетной обработки: оба номера через AND, звёздочки с двух сторон.

    Если один из номеров пуст — деградация до одиночного поиска `*номер*`.
    """
    phone_a = _ten_digit_phone(phone_a)
    phone_b = _ten_digit_phone(phone_b)
    if phone_a and phone_b:
        return f"*{phone_a}* AND *{phone_b}*"

    single_phone = phone_a or phone_b
    if not single_phone:
        return ""
    return f"*{single_phone}*"


def build_one(ctx, time_from, time_to, query=None):
    if not query:
        msisdn = ctx.get("msisdn")

        if not msisdn:
            return None

        query = msisdn_query(msisdn)

    return build_discover_url(
        "sip_stack",
        legacy_index_name="sip_stack",
        columns=("message",),
        query=query,
        time_from=time_from,
        time_to=time_to,
    )


def build(ctx):
    url = build_one(ctx, *configured_search_period("sip_stack", SEARCH_PERIOD, ctx))

    return [url] if url else []
