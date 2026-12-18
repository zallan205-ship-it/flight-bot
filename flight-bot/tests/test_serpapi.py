"""Test fonte SerpApi, quota e selezione fonte. Tutto simulato, nessuna rete."""
import asyncio
import os
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import primp
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

for _name, _value in {
    "TELEGRAM_BOT_TOKEN": "test-token-not-real",
    "TELEGRAM_CHAT_ID": "1",
    "TOPIC_PSA_CAG": "11",
    "TOPIC_CAG_PSA": "12",
    "TOPIC_MANUAL": "13",
    "DATABASE_URL": "sqlite://",
}.items():
    os.environ.setdefault(_name, _value)

import bot  # noqa: E402
import config  # noqa: E402
import quota_manager  # noqa: E402
import scheduler  # noqa: E402
from models import Base, MonitorType  # noqa: E402
from scrapers import FlightOption, ScrapedPrice  # noqa: E402
from scrapers import serpapi  # noqa: E402
from scrapers.google_flights import ScraperError  # noqa: E402

_REAL_CLAIM = scheduler._claim_serpapi_daily_attempt

DEP = datetime(2026, 12, 25)
RET = datetime(2026, 12, 27)


def _item(price, time="2026-12-25 09:30", airline="Aeroitalia", stops=0,
          token="tok-1"):
    segments = [{
        "departure_airport": {"id": "PSA", "time": time},
        "arrival_airport": {"id": "CAG", "time": "2026-12-25 10:40"},
        "airline": airline,
    }]
    for i in range(stops):
        segments.append({
            "departure_airport": {"id": "FCO", "time": "2026-12-25 12:00"},
            "arrival_airport": {"id": "CAG", "time": "2026-12-25 13:00"},
            "airline": airline,
        })
    item = {"flights": segments, "price": price, "type": "Round trip"}
    if token:
        item["departure_token"] = token
    return item


def _payload(*items):
    return {"best_flights": list(items), "other_flights": []}


class _Response:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


@pytest.fixture
def serpapi_env(monkeypatch):
    """Chiave finta e quota sempre disponibile; conta le prenotazioni."""
    monkeypatch.setattr(config, "SERPAPI_KEY", "chiave-finta-di-test")
    reservations = []
    monkeypatch.setattr(quota_manager, "reserve_request",
                        lambda *a, **k: reservations.append(1))
    return reservations


def _mock_client(monkeypatch, side_effect):
    client = MagicMock()
    client.get.side_effect = side_effect
    monkeypatch.setattr(serpapi, "_client", client)
    return client


class TestProvider:
    def test_one_way_direct(self, monkeypatch, serpapi_env):
        client = _mock_client(monkeypatch, [_Response(_payload(
            _item(80), _item(65, time="2026-12-25 18:05", airline="Ryanair")))])
        result = serpapi.scrape_price("PSA", "CAG", DEP)
        assert result.price_eur == 65
        assert result.source == "serpapi"
        assert result.departure_time == "18:05"
        assert result.return_time is None
        params = client.get.call_args.kwargs["params"]
        assert params["engine"] == "google_flights"
        assert params["type"] == "2" and params["currency"] == "EUR"
        assert params["adults"] == "1"
        assert len(serpapi_env) == 1

    def test_direct_only_excludes_stops_and_sets_param(self, monkeypatch, serpapi_env):
        client = _mock_client(monkeypatch, [_Response(_payload(
            _item(40, stops=1), _item(90)))])
        result = serpapi.scrape_price("PSA", "CAG", DEP, direct_only=True)
        assert result.price_eur == 90
        assert client.get.call_args.kwargs["params"]["stops"] == "1"

    def test_hour_filter_local(self, monkeypatch, serpapi_env):
        _mock_client(monkeypatch, [_Response(_payload(
            _item(50, time="2026-12-25 07:00"),
            _item(70, time="2026-12-25 19:00")))])
        result = serpapi.scrape_price(
            "PSA", "CAG", DEP,
            earliest_departure_hour=17, latest_departure_hour=23)
        assert result.price_eur == 70

    def test_round_trip_two_requests_return_details(self, monkeypatch, serpapi_env):
        client = _mock_client(monkeypatch, [
            _Response(_payload(_item(120, token="tok-abc"))),
            _Response(_payload(_item(118, time="2026-12-27 20:10",
                                     token=None))),
        ])
        result = serpapi.scrape_price("PSA", "CAG", DEP, RET)
        assert result.price_eur == 118
        assert result.departure_time == "09:30"
        assert result.return_time == "20:10"
        assert client.get.call_count == 2
        assert len(serpapi_env) == 2
        second = client.get.call_args_list[1].kwargs["params"]
        assert second["departure_token"] == "tok-abc"
        assert second["type"] == "1" and second["return_date"] == "2026-12-27"

    def test_valid_empty_is_none(self, monkeypatch, serpapi_env):
        _mock_client(monkeypatch, [_Response(_payload())])
        assert serpapi.scrape_price("PSA", "CAG", DEP) is None

    def test_no_results_error_message_is_empty(self, monkeypatch, serpapi_env):
        _mock_client(monkeypatch, [_Response(
            {"error": "Google Flights hasn't returned any results for this query."})])
        assert serpapi.scrape_price("PSA", "CAG", DEP) is None

    def test_missing_key_no_http(self, monkeypatch):
        monkeypatch.setattr(config, "SERPAPI_KEY", None)
        client = _mock_client(monkeypatch, AssertionError("HTTP vietata"))
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert exc.value.kind == "config"
        client.get.assert_not_called()

    @pytest.mark.parametrize("payload,status,kind", [
        ({"error": "Invalid API key"}, 401, "auth"),
        ({"error": "Your account has run out of searches"}, 429, "quota"),
        ({"error": "boom"}, 500, "http"),
        ({"unexpected": True}, 200, "unexpected_response"),
        ({"best_flights": [{"price": "x"}]}, 200, "parse"),
    ])
    def test_typed_errors(self, monkeypatch, serpapi_env, payload, status, kind):
        _mock_client(monkeypatch, [_Response(payload, status=status)])
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert exc.value.kind == kind
        assert exc.value.source == "serpapi"
        assert "chiave-finta" not in str(exc.value)

    def test_malformed_json(self, monkeypatch, serpapi_env):
        _mock_client(monkeypatch, [_Response(ValueError("bad json"))])
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert exc.value.kind == "parse"

    def test_timeout(self, monkeypatch, serpapi_env):
        _mock_client(monkeypatch, [primp.TimeoutError("slow")])
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert exc.value.kind == "timeout" and exc.value.timed_out

    def test_quota_exceeded_no_http(self, monkeypatch):
        monkeypatch.setattr(config, "SERPAPI_KEY", "chiave-finta-di-test")

        def deny(*a, **k):
            raise quota_manager.QuotaExceeded("tetto raggiunto")
        monkeypatch.setattr(quota_manager, "reserve_request", deny)
        client = _mock_client(monkeypatch, AssertionError("HTTP vietata"))
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert exc.value.kind == "quota"
        client.get.assert_not_called()

    def test_cache_hit_zero_quota(self, monkeypatch, serpapi_env):
        client = _mock_client(monkeypatch, [_Response(_payload(_item(80)))])
        serpapi.scrape_price("PSA", "CAG", DEP)
        serpapi.scrape_price("PSA", "CAG", DEP)
        assert client.get.call_count == 1
        assert len(serpapi_env) == 1

    def test_search_options_round_trip_two_requests(self, monkeypatch, serpapi_env):
        client = _mock_client(monkeypatch, [
            _Response(_payload(_item(120))),
            _Response(_payload(
                _item(100, time="2026-12-27 12:00", stops=1),
                _item(118, time="2026-12-27 20:10", token=None),
                _item(130, time="2026-12-27 07:40", airline="Ryanair",
                      token=None))),
        ])
        options = serpapi.search_options("PSA", "CAG", DEP, RET)
        assert [(o.departure_time, o.return_time, o.price_eur)
                for o in options] == [("09:30", "20:10", 118),
                                      ("09:30", "07:40", 130)]
        assert client.get.call_count == 2


    def test_http_error_status_before_body(self, monkeypatch, serpapi_env):
        # 429 con body "nessun risultato": errore quota, non vuoto.
        _mock_client(monkeypatch, [_Response(
            {"error": "Google Flights hasn't returned any results"},
            status=429)])
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert exc.value.kind == "quota"
        # 500 con body non JSON: errore http, non parse.
        serpapi._reset_cache()
        _mock_client(monkeypatch, [_Response(ValueError("bad"), status=500)])
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert exc.value.kind == "http"

    def test_malformed_payload_not_cached(self, monkeypatch, serpapi_env):
        client = _mock_client(monkeypatch, [
            _Response({"unexpected": True}),
            _Response(_payload(_item(80))),
        ])
        with pytest.raises(ScraperError):
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert serpapi.scrape_price("PSA", "CAG", DEP).price_eur == 80
        assert client.get.call_count == 2

    @pytest.mark.parametrize("payload", [
        {"best_flights": {}, "other_flights": []},
        {"best_flights": [{"price": 80, "flights": [
            {"departure_airport": "PSA", "airline": "X"}]}],
         "other_flights": []},
        {"best_flights": [{"price": 10 ** 400, "flights": [
            {"departure_airport": {"time": "2026-12-25 09:30"},
             "airline": "X"}]}],
         "other_flights": []},
    ])
    def test_malformed_fields_typed_error(self, monkeypatch, serpapi_env,
                                          payload):
        _mock_client(monkeypatch, [_Response(payload)])
        with pytest.raises(ScraperError):
            serpapi.scrape_price("PSA", "CAG", DEP)

    def test_non_string_token_typed_error(self, monkeypatch, serpapi_env):
        item = _item(120)
        item["departure_token"] = {"unexpected": "object"}
        _mock_client(monkeypatch, [_Response(_payload(item))])
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP, RET)
        assert exc.value.kind == "unexpected_response"
        assert exc.value.requests_sent == 1

    def test_quota_store_failure_typed_no_http(self, monkeypatch):
        monkeypatch.setattr(config, "SERPAPI_KEY", "chiave-finta-di-test")

        def boom(*a, **k):
            raise RuntimeError("db down, dettagli interni")
        monkeypatch.setattr(quota_manager, "reserve_request", boom)
        client = _mock_client(monkeypatch, AssertionError("HTTP vietata"))
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert exc.value.kind == "internal"
        assert exc.value.requests_sent == 0
        assert "dettagli interni" not in str(exc.value)
        client.get.assert_not_called()

    def test_transport_error_chain_has_no_key(self, monkeypatch, serpapi_env):
        _mock_client(monkeypatch, [primp.ConnectError(
            "connect failed https://serpapi.com/search?api_key=chiave-finta")])
        with pytest.raises(ScraperError) as exc:
            serpapi.scrape_price("PSA", "CAG", DEP)
        assert exc.value.__cause__ is None
        assert exc.value.__suppress_context__ is True
        assert "chiave-finta" not in str(exc.value)
        assert exc.value.requests_sent == 1


class TestQuota:
    @pytest.fixture
    def session_factory(self, tmp_path):
        engine = create_engine(f"sqlite:///{tmp_path / 'quota.db'}")
        Base.metadata.create_all(engine)
        return sessionmaker(bind=engine, expire_on_commit=False)

    def test_reserve_counts_and_persists(self, session_factory):
        now = datetime(2026, 12, 18, 15, 30)
        quota_manager.reserve_request(session_factory, now=now,
                                      monthly_limit=200, hourly_limit=40)
        quota_manager.reserve_request(session_factory, now=now,
                                      monthly_limit=200, hourly_limit=40)
        assert quota_manager.usage(session_factory, now=now) == {
            "month": 2, "hour": 2}

    def test_monthly_cap_blocks_without_counting_hour(self, session_factory):
        now = datetime(2026, 12, 18, 15, 30)
        quota_manager.reserve_request(session_factory, now=now,
                                      monthly_limit=1, hourly_limit=40)
        with pytest.raises(quota_manager.QuotaExceeded):
            quota_manager.reserve_request(session_factory, now=now,
                                          monthly_limit=1, hourly_limit=40)
        assert quota_manager.usage(session_factory, now=now) == {
            "month": 1, "hour": 1}

    def test_hourly_cap_rolls_over(self, session_factory):
        now = datetime(2026, 12, 18, 15, 30)
        quota_manager.reserve_request(session_factory, now=now,
                                      monthly_limit=200, hourly_limit=1)
        with pytest.raises(quota_manager.QuotaExceeded):
            quota_manager.reserve_request(session_factory, now=now,
                                          monthly_limit=200, hourly_limit=1)
        later = now + timedelta(hours=1)
        quota_manager.reserve_request(session_factory, now=later,
                                      monthly_limit=200, hourly_limit=1)
        assert quota_manager.usage(session_factory, now=later) == {
            "month": 2, "hour": 1}

    @pytest.mark.parametrize("monthly_limit,hourly_limit", [(0, 40), (200, 0)])
    def test_zero_limit_blocks_first_request(self, session_factory,
                                             monthly_limit, hourly_limit):
        now = datetime(2026, 12, 18, 15, 30)
        with pytest.raises(quota_manager.QuotaExceeded):
            quota_manager.reserve_request(
                session_factory, now=now, monthly_limit=monthly_limit,
                hourly_limit=hourly_limit)
        assert quota_manager.usage(session_factory, now=now) == {
            "month": 0, "hour": 0}


def _search(origin, destination, monitor_type):
    return SimpleNamespace(
        id=1, flight_key="TEST0001", origin=origin, destination=destination,
        departure_date=DEP, return_date=RET, monitor_type=monitor_type,
        telegram_topic_id=7, earliest_departure_hour=None,
        latest_departure_hour=None, earliest_return_hour=None,
        latest_return_hour=None)


class TestSourceSelection:
    @pytest.mark.parametrize("origin,destination,monitor_type,expected", [
        ("PSA", "CAG", MonitorType.AUTO_WEEKEND, False),
        ("CAG", "PSA", MonitorType.AUTO_WEEKEND, False),
        ("PSA", "CAG", MonitorType.MANUAL, False),
        ("CAG", "PSA", MonitorType.MANUAL, False),
        ("PSA", "FCO", MonitorType.MANUAL, True),
        ("MXP", "CAG", MonitorType.MANUAL, True),
    ])
    def test_uses_serpapi(self, origin, destination, monitor_type, expected):
        assert scheduler._uses_serpapi(
            _search(origin, destination, monitor_type)) is expected

    def test_serpapi_errors_never_retryable(self):
        for kind, status in [("quota", 429), ("auth", 401), ("http", 503),
                             ("timeout", None)]:
            error = ScraperError("x", kind=kind, status_code=status,
                                 timed_out=kind == "timeout",
                                 source="serpapi")
            assert scheduler._is_retryable(error) is False
        # Google 429 resta ritentabile come prima.
        assert scheduler._is_retryable(
            ScraperError("x", status_code=429)) is True

    def test_daily_attempt_gate_persistent(self, tmp_path, monkeypatch):
        engine = create_engine(f"sqlite:///{tmp_path / 'gate.db'}")
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        monkeypatch.setattr(scheduler, "SessionLocal", Session)
        monkeypatch.setattr(scheduler, "_claim_serpapi_daily_attempt",
                            _REAL_CLAIM)
        # search_id deve esistere per la FK su SQLite con FK attive? Di
        # default SQLite non le impone; usiamo comunque una riga vera.
        from models import MonitoredSearch
        with Session() as session:
            row = MonitoredSearch(
                origin="PSA", destination="FCO", departure_date=DEP,
                return_date=RET, monitor_type=MonitorType.MANUAL,
                telegram_topic_id=7, active=True)
            session.add(row)
            session.commit()
            search_id = row.id
        now = datetime(2026, 12, 18, 9, 0)
        assert scheduler._claim_serpapi_daily_attempt(search_id, now=now)
        assert not scheduler._claim_serpapi_daily_attempt(
            search_id, now=now + timedelta(hours=3))
        assert scheduler._claim_serpapi_daily_attempt(
            search_id, now=now + timedelta(days=1))

    def test_run_pass_skips_already_checked_today(self, monkeypatch):
        search = _search("PSA", "FCO", MonitorType.MANUAL)
        monkeypatch.setattr(scheduler, "_claim_serpapi_daily_attempt",
                            lambda *a, **k: False)
        scrape = MagicMock(side_effect=AssertionError("scrape vietato"))
        monkeypatch.setattr(scheduler, "scrape_serpapi", scrape)
        session = MagicMock()
        retryable = asyncio.run(scheduler._run_pass(
            session, MagicMock(), [search]))
        assert retryable == []
        scrape.assert_not_called()
        assert scheduler._consecutive_failures == {}

    def test_run_pass_claim_failure_isolated(self, monkeypatch):
        bad = _search("PSA", "FCO", MonitorType.MANUAL)
        good = _search("PSA", "CAG", MonitorType.MANUAL)
        good.id = 2

        def claim(search_id, **kwargs):
            if search_id == bad.id:
                raise RuntimeError("db down")
            return True
        monkeypatch.setattr(scheduler, "_claim_serpapi_daily_attempt", claim)
        retryable = asyncio.run(scheduler._run_pass(
            MagicMock(), MagicMock(), [bad, good]))
        assert retryable == []

    @pytest.mark.parametrize("requests_sent,released", [(0, True), (1, False)])
    def test_run_pass_releases_slot_only_if_no_request_sent(
            self, monkeypatch, requests_sent, released):
        search = _search("PSA", "FCO", MonitorType.MANUAL)
        monkeypatch.setattr(scheduler, "_claim_serpapi_daily_attempt",
                            lambda *a, **k: True)
        releases = []
        monkeypatch.setattr(scheduler, "_release_serpapi_daily_attempt",
                            lambda search_id: releases.append(search_id))
        error = ScraperError("x", kind="quota", source="serpapi")
        error.requests_sent = requests_sent
        monkeypatch.setattr(scheduler, "scrape_serpapi",
                            MagicMock(side_effect=error))
        asyncio.run(scheduler._run_pass(MagicMock(), MagicMock(), [search]))
        assert releases == ([search.id] if released else [])

    def test_claim_release_restores_previous_day(self, tmp_path, monkeypatch):
        engine = create_engine(f"sqlite:///{tmp_path / 'release.db'}")
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, expire_on_commit=False)
        monkeypatch.setattr(scheduler, "SessionLocal", Session)
        from models import MonitoredSearch, SerpApiManualAttempt
        with Session() as session:
            row = MonitoredSearch(
                origin="PSA", destination="FCO", departure_date=DEP,
                return_date=RET, monitor_type=MonitorType.MANUAL,
                telegram_topic_id=7, active=True)
            session.add(row)
            session.commit()
            search_id = row.id
        yesterday = datetime(2026, 12, 17, 9, 0)
        today = datetime(2026, 12, 18, 9, 0)
        assert _REAL_CLAIM(search_id, now=yesterday)
        assert _REAL_CLAIM(search_id, now=today)
        scheduler._release_serpapi_daily_attempt(search_id)
        with Session() as session:
            attempt = session.query(SerpApiManualAttempt).filter_by(
                search_id=search_id).one()
            assert attempt.last_attempt_at == yesterday
        # Dopo il rilascio lo slot di oggi e' di nuovo reclamabile.
        assert _REAL_CLAIM(search_id, now=today)


class TestCercaFallback:
    def test_ryanair_first(self, monkeypatch):
        price = ScrapedPrice(70.0, "PSA", "CAG", DEP, RET, "ryanair",
                             "15:40", "07:40")
        monkeypatch.setattr(bot, "_ryanair_price", lambda *a, **k: price)
        serpapi_mock = MagicMock(side_effect=AssertionError("SerpApi vietata"))
        monkeypatch.setattr(bot, "_serpapi_options", serpapi_mock)
        options = bot.search_options("PSA", "CAG", DEP, RET)
        assert options == [FlightOption(70.0, "15:40", "07:40", ["Ryanair"])]

    def test_fallback_serpapi_when_ryanair_missing(self, monkeypatch):
        monkeypatch.setattr(bot, "_ryanair_price", lambda *a, **k: None)
        expected = [FlightOption(90.0, "09:30", "20:10", ["Aeroitalia"])]
        monkeypatch.setattr(bot, "_serpapi_options",
                            lambda *a, **k: expected)
        assert bot.search_options("PSA", "CAG", DEP, RET) == expected

    def test_fallback_serpapi_when_ryanair_errors(self, monkeypatch):
        def boom(*a, **k):
            raise ScraperError("Ryanair giu'", kind="transport")
        monkeypatch.setattr(bot, "_ryanair_price", boom)
        expected = [FlightOption(90.0, "09:30", None, ["Aeroitalia"])]
        monkeypatch.setattr(bot, "_serpapi_options",
                            lambda *a, **k: expected)
        assert bot.search_options("PSA", "FCO", DEP) == expected
