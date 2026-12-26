from urllib.parse import unquote

from modules import sip_stack_opensearch


def test_sip_stack_query_uses_msisdn_without_leading_7():
    url = sip_stack_opensearch.build({"msisdn": "79180200695"})[0]

    assert "columns:!(message)" in url
    assert "metadata:(indexPattern:sip-stack-example,view:discover)" in url
    assert "query:'*9180200695'" in unquote(url)


def test_sip_stack_query_keeps_short_msisdn_as_quoted_wildcard():
    url = sip_stack_opensearch.build({"msisdn": "9180200695"})[0]

    assert "query:'*9180200695'" in unquote(url)


def test_sip_stack_without_msisdn_returns_no_links():
    assert sip_stack_opensearch.build({}) == []


def test_sip_stack_quotes_absolute_time_for_rison():
    url = sip_stack_opensearch.build_one(
        {"msisdn": "79180200695"},
        "2026-08-28T12:58:00.000",
        "2026-08-28T14:30:00.000",
    )

    assert (
        "time:(from:'2026-08-28T12:58:00.000',"
        "to:'2026-08-28T14:30:00.000')"
    ) in unquote(url)


def test_build_one_without_explicit_query_ignores_batch_phones():
    """Веб-поток без нового параметра ищет только msisdn, как раньше."""
    url = sip_stack_opensearch.build_one(
        {
            "msisdn": "79991234567",
            "phone_a": "79991234567",
            "phone_b": "79211234567",
        },
        "now-1M",
        "now",
    )

    assert "query:'*9991234567'" in unquote(url)
    assert "9211234567" not in unquote(url)


def test_build_one_with_explicit_query_overrides_msisdn_search():
    url = sip_stack_opensearch.build_one(
        {"msisdn": "79991234567", "phone_a": "79991234567", "phone_b": "79211234567"},
        "now-1M",
        "now",
        query=sip_stack_opensearch.both_phones_query(
            "79991234567",
            "79211234567",
        ),
    )

    assert "query:'*9991234567* AND *9211234567*'" in unquote(url)


def test_both_phones_query_joins_ten_digit_numbers():
    assert (
        sip_stack_opensearch.both_phones_query("79991234567", "79211234567")
        == "*9991234567* AND *9211234567*"
    )


def test_both_phones_query_keeps_number_without_leading_seven():
    assert (
        sip_stack_opensearch.both_phones_query("9991234567", "9211234567")
        == "*9991234567* AND *9211234567*"
    )


def test_both_phones_query_degrades_to_single_number():
    assert sip_stack_opensearch.both_phones_query("79991234567", "") == "*9991234567*"
    assert sip_stack_opensearch.both_phones_query(None, "9211234567") == "*9211234567*"


def test_both_phones_query_without_numbers_is_empty():
    assert sip_stack_opensearch.both_phones_query("", None) == ""
