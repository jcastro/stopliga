"""Compare parsing and ordering with independent standard-library oracles."""

import ipaddress
import random

import pytest

from stopliga.errors import InvalidFeedError
from stopliga.feed import parse_ip_list
from stopliga.utils import (
    canonicalize_ip_token,
    canonicalize_ip_token_with_key,
    ip_token_sort_key,
    sort_canonical_ip_tokens,
    sort_ip_tokens,
)


def reference(token):
    token = token.strip()
    if "/" in token:
        net = ipaddress.ip_network(token, strict=False)
        return str(net), (net.version, int(net.network_address), net.prefixlen, 1)
    addr = ipaddress.ip_address(token)
    return str(addr), (addr.version, int(addr), addr.max_prefixlen, 0)


def test_address_keys_and_order_match_ipaddress():
    rng = random.Random(37)
    values = [
        " 0.0.0.0 ",
        "255.255.255.255",
        "10.1.1.1/255.255.255.0",
        "10.0.0.1/32",
        "10.0.0.1",
        "10.0.0.2/0",
        "FE80::1%em0",
        "::ffff:192.0.2.2",
        "::",
        " ::1/128 ",
        "2001:DB8::ABC/52",
    ]
    for kind in (ipaddress.IPv4Address, ipaddress.IPv6Address):
        for _ in range(600):
            addr = kind(rng.getrandbits(32 if kind is ipaddress.IPv4Address else 128))
            values.extend((str(addr), f"{addr}/{rng.randrange(addr.max_prefixlen + 1)}"))
    keys = dict(map(reference, values))
    for value in values:
        token, key = reference(value)
        assert canonicalize_ip_token(value) == token
        assert canonicalize_ip_token_with_key(value) == (token, key)
        assert ip_token_sort_key(token) == key
    ordered = sorted(keys, key=keys.__getitem__)
    assert sort_ip_tokens(values * 2) == ordered
    assert sort_canonical_ip_tokens(list(keys) * 2) == ordered


@pytest.mark.parametrize(
    "value",
    [
        "1.2.3.4\0",
        "01.2.3.4",
        "0x7f000001",
        "127.1",
        "256.0.0.0",
        "1.2.3.-1",
        "１２.0.0.1",
        "1.2.3.4/33",
        "123",
        "::1/129",
        "\ud800",
        "1.2.3.4\n5.6.7.8",
        "",
    ],
)
def test_fast_path_does_not_accept_alternate_spellings(value):
    for parser in (reference, canonicalize_ip_token, canonicalize_ip_token_with_key, ip_token_sort_key):
        with pytest.raises(ValueError):
            parser(value)


@pytest.mark.parametrize(
    "separator", ["\n", "\r", "\r\n", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"]
)
def test_txt_lines_comments_and_duplicates_follow_splitlines(separator):
    lines = ["", "# ignored", "10.0.0.2", " 10.0.0.1 # OK", "10.0.0.2", "bad", "bad", "10.0.0.3/24"]
    for end in ("", separator, separator * 2):
        text = separator.join(lines) + end
        assert parse_ip_list(text, policy="ignore", max_destinations=3) == (
            ["10.0.0.0/24", "10.0.0.1", "10.0.0.2"],
            len(text.splitlines()),
            ["bad", "bad"],
        )
        with pytest.raises(InvalidFeedError):
            parse_ip_list(text, policy="ignore", max_destinations=2)
        with pytest.raises(InvalidFeedError):
            parse_ip_list(text, policy="fail")
    assert parse_ip_list("", policy="fail") == ([], 0, [])
