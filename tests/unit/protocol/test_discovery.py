"""Tests for mDNS host-name helpers."""

import pytest

from zendure.catalog.devices import lookup_device
from zendure.protocols.local_http.discovery import (
    build_mdns_hostname,
    parse_mdns_hostname,
)


def test_build_strips_spaces() -> None:
    assert build_mdns_hostname("SolarFlow 5000 Max Pro", "DEVSN") == (
        "zendure-SolarFlow5000MaxPro-DEVSN.local"
    )


@pytest.mark.parametrize(
    ("product", "expected"),
    [
        ("solarFlow2400AC+", "zendure-solarFlow2400AC--DEVSN.local"),
        ("SolarFlow 2400 AC+", "zendure-SolarFlow2400AC--DEVSN.local"),
    ],
)
def test_build_escapes_plus_for_dns(product: str, expected: str) -> None:
    assert build_mdns_hostname(product, "DEVSN") == expected


@pytest.mark.parametrize(
    ("hostname", "expected"),
    [
        ("zendure-SolarFlow5000MaxPro-DEVSN.local", ("SolarFlow5000MaxPro", "DEVSN")),
        ("zendure-SolarFlow5000MaxPro-DEVSN.local.", ("SolarFlow5000MaxPro", "DEVSN")),
        ("ZENDURE-SolarFlow5000MaxPro-DEVSN.LOCAL", ("SolarFlow5000MaxPro", "DEVSN")),
        ("Zendure-solarFlow5Max-DEVSN.local", ("solarFlow5Max", "DEVSN")),
        ("Zendure-solarFlow2400AC--DEVSN.local", ("solarFlow2400AC+", "DEVSN")),
        ("Zendure-solarFlow2400AC--DEVSN.local.", ("solarFlow2400AC+", "DEVSN")),
        ("Zendure-solarFlow2400AC+-DEVSN.local", ("solarFlow2400AC+", "DEVSN")),
    ],
)
def test_parse_valid(hostname: str, expected: tuple[str, str]) -> None:
    assert parse_mdns_hostname(hostname) == expected


@pytest.mark.parametrize(
    ("hostname", "expected_model_key"),
    [
        ("Zendure-solarFlow5Max-DEVSN.local", "solarflow_5000_max_pro"),
        ("Zendure-solarFlow5000MaxPro-DEVSN.local", "solarflow_5000_max_pro"),
        ("Zendure-solarFlow2400AC--DEVSN.local", "solarflow_2400ac_plus"),
        ("Zendure-solarFlow2400AC+-DEVSN.local", "solarflow_2400ac_plus"),
    ],
)
def test_parse_and_lookup_real_hostnames(
    hostname: str, expected_model_key: str
) -> None:
    parsed = parse_mdns_hostname(hostname)
    assert parsed is not None
    product, serial_number = parsed
    assert serial_number == "DEVSN"
    assert lookup_device(product).model_key == expected_model_key


@pytest.mark.parametrize(
    "product",
    [
        "SolarFlow5000MaxPro",
        "solarFlow5Max",
        "solarFlow2400AC+",
    ],
)
def test_round_trip(product: str) -> None:
    name = build_mdns_hostname(product, "DEVSN")
    assert parse_mdns_hostname(name) == (product, "DEVSN")


@pytest.mark.parametrize(
    "hostname",
    [
        "shelly-plus-1.local",
        "zendure-SolarFlow5000MaxPro.local",
        "zendure--DEVSN.local",
        "zendure---DEVSN.local",
        "zendure-solarFlow2400AC---DEVSN.local",
        "zendure-solarFlow5Max-.local",
        "zendure-SolarFlow5000MaxPro-DEVSN.lan",
    ],
)
def test_parse_invalid(hostname: str) -> None:
    assert parse_mdns_hostname(hostname) is None
