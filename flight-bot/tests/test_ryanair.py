"""Fonte Ryanair: parsing calendario mensile, cache, filtri orari, fallback."""
import os
from datetime import datetime

for _name, _value in {
    "TELEGRAM_BOT_TOKEN": "test-token-not-real",
    "TELEGRAM_CHAT_ID": "1",
    "TOPIC_PSA_CAG": "11",
    "TOPIC_CAG_PSA": "12",
    "TOPIC_MANUAL": "13",
    "DATABASE_URL": "sqlite://",
}.items():
    os.environ.setdefault(_name, _value)
from unittest.mock import Mock, patch

import pytest

import scrapers.ryanair as ryanair
from scrapers.google_flights import ScraperError

MONTH = {"outbound": {"fares": [
    {"day": "2027-02-06", "departureDate": "2027-02-06T15:40:00",
     "arrivalDate": "2027-02-06T16:50:00", "price": {"value": 32.99}},
    {"day": "2027-02-07", "departureDate": "2027-02-07T06:05:00",
     "arrivalDate": "2027-02-07T07:15:00", "price": {"value": 14.99}},
    {"day": "2027-02-08", "departureDate": None, "arrivalDate": None,
     "price": None, "unavailable": True},
]}}


@pytest.fixture(autouse=True)
def clear_cache():
    ryanair._cache.clear()
    yield
    ryanair._cache.clear()


def _mock_month(payload=MONTH):
    response = Mock()
    response.json.return_value = payload
    client = Mock()
    client.get.return_value = response
    return patch.object(ryanair, "_client", client)


def test_round_trip_price_and_times():
    with _mock_month() as client:
        get = client.get
        result = ryanair.scrape_price(
            "PSA", "CAG", datetime(2027, 2, 6), datetime(2027, 2, 7))
    assert result.price_eur == 47.98
    assert result.source == "ryanair"
    assert result.departure_time == "15:40"
    assert result.return_time == "06:05"
    assert get.call_count == 2  # un mese per direzione


def test_month_is_cached():
    with _mock_month() as client:
        get = client.get
        ryanair.scrape_price("PSA", "CAG", datetime(2027, 2, 6))
        ryanair.scrape_price("PSA", "CAG", datetime(2027, 2, 7))
    assert get.call_count == 1


def test_unavailable_day_is_none_not_error():
    with _mock_month():
        assert ryanair.scrape_price("PSA", "CAG", datetime(2027, 2, 8)) is None


def test_hour_filter_excludes_cheapest_flight():
    with _mock_month():
        assert ryanair.scrape_price(
            "PSA", "CAG", datetime(2027, 2, 6),
            latest_departure_hour=12) is None


def test_network_error_is_scraper_error():
    import primp
    client = Mock()
    client.get.side_effect = primp.ConnectError("refused")
    with patch.object(ryanair, "_client", client):
        with pytest.raises(ScraperError):
            ryanair.scrape_price("PSA", "CAG", datetime(2027, 2, 6))


@pytest.mark.parametrize("error", [
    __import__("primp").TimeoutError("operation timed out"),
    __import__("primp").DNSTimeoutError("dns timed out"),
])
def test_timeout_is_classified_as_timeout(error):
    client = Mock()
    client.get.side_effect = error
    with patch.object(ryanair, "_client", client):
        with pytest.raises(ScraperError) as excinfo:
            ryanair.scrape_price("PSA", "CAG", datetime(2027, 2, 6))
    assert excinfo.value.kind == "timeout"
    assert excinfo.value.timed_out is True


def test_scheduler_falls_back_to_google():
    import scheduler
    google_result = Mock(source="google_flights")
    with patch.object(scheduler, "scrape_ryanair", return_value=None), \
            patch.object(scheduler, "scrape_google",
                         return_value=google_result) as google:
        result = scheduler._scrape_with_fallback(
            "PSA", "CAG", datetime(2027, 2, 6), None)
    assert result is google_result
    google.assert_called_once()


def test_scheduler_ryanair_error_falls_back_with_log():
    import scheduler
    google_result = Mock(source="google_flights")
    with patch.object(scheduler, "scrape_ryanair",
                      side_effect=ScraperError("boom")), \
            patch.object(scheduler, "scrape_google",
                         return_value=google_result):
        result = scheduler._scrape_with_fallback(
            "PSA", "CAG", datetime(2027, 2, 6), None)
    assert result is google_result


def test_no_fare_plus_google_consent_is_not_a_technical_failure():
    """Fix B (2026-12-20): Ryanair valido senza tariffe nelle fasce e
    Google bloccato da consenso -> None ("nessun volo"), nessun errore."""
    import scheduler
    with patch.object(scheduler, "scrape_ryanair", return_value=None), \
            patch.object(scheduler, "scrape_google",
                         side_effect=ScraperError(
                             "consenso", consent_required=True)), \
            patch.object(scheduler, "emit") as emit:
        result = scheduler._scrape_with_fallback(
            "PSA", "CAG", datetime(2027, 2, 6), datetime(2027, 2, 7))
    assert result is None
    emit.assert_called_once_with("no_fare_source_blocked", stage="scrape")


@pytest.mark.parametrize("google_error", [
    ScraperError("timeout", timed_out=True),
    ScraperError("http", status_code=503),
    ScraperError("parse", kind="parse"),
    ScraperError("transport", kind="transport"),
], ids=["timeout", "http", "parse", "transport"])
def test_no_fare_plus_real_google_error_stays_a_failure(google_error):
    import scheduler
    with patch.object(scheduler, "scrape_ryanair", return_value=None), \
            patch.object(scheduler, "scrape_google",
                         side_effect=google_error):
        with pytest.raises(ScraperError) as excinfo:
            scheduler._scrape_with_fallback(
                "PSA", "CAG", datetime(2027, 2, 6), None)
    assert excinfo.value is google_error


def test_ryanair_technical_error_plus_google_consent_stays_a_failure():
    """Entrambe le fonti in errore tecnico: il consenso non maschera
    il fallimento Ryanair."""
    import scheduler
    consent = ScraperError("consenso", consent_required=True)
    with patch.object(scheduler, "scrape_ryanair",
                      side_effect=ScraperError("boom", kind="transport")), \
            patch.object(scheduler, "scrape_google", side_effect=consent):
        with pytest.raises(ScraperError) as excinfo:
            scheduler._scrape_with_fallback(
                "PSA", "CAG", datetime(2027, 2, 6), None)
    assert excinfo.value is consent
