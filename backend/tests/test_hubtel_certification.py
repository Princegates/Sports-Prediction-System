"""The probe Hubtel's certification tool calls to confirm an order was fulfilled exactly once."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import app_settings
from app.main import app
from app.payments import hubtel  # noqa: F401  (the fixtures below patch it)

from tests.test_payments import _callback, _checkout, configured, fake_hubtel  # noqa: F401

client = TestClient(app)


def _probe(reference):
    return client.get(f"/hubtel/certification/orders/{reference}")


@pytest.fixture()
def on(db_session):
    app_settings.set_values(db_session, {"hubtel_certification_probe": True})


def test_the_probe_does_not_exist_until_it_is_switched_on(db_session, auth_headers, configured, fake_hubtel):
    reference = _checkout(auth_headers)["reference"]
    assert _probe(reference).status_code == 404


def test_an_unknown_reference_is_a_404(on):
    assert _probe("NOPE").status_code == 404


def test_an_order_is_fulfilled_exactly_once_however_often_hubtel_repeats_itself(
    db_session, auth_headers, configured, fake_hubtel, on
):
    reference = _checkout(auth_headers)["reference"]
    assert _probe(reference).json() == {"fulfilments": 0, "status": "pending"}

    fake_hubtel.update(status="paid", amount=20.0)
    assert _callback(reference).status_code == 200
    assert _probe(reference).json() == {"fulfilments": 1, "status": "completed"}

    # The same callback again, then a stale "pending" notice after the final result.
    assert _callback(reference).status_code == 200
    fake_hubtel.update(status="pending")
    assert _callback(reference).status_code == 200
    assert _probe(reference).json() == {"fulfilments": 1, "status": "completed"}


def test_a_failed_payment_is_never_counted_as_fulfilled(db_session, auth_headers, configured, fake_hubtel, on):
    reference = _checkout(auth_headers)["reference"]
    fake_hubtel.update(status="failed")
    _callback(reference)
    body = _probe(reference).json()
    assert body["fulfilments"] == 0 and body["status"] != "completed"


def test_the_probe_shows_nothing_but_a_count_and_a_status(db_session, auth_headers, configured, fake_hubtel, on):
    reference = _checkout(auth_headers)["reference"]
    assert set(_probe(reference).json()) == {"fulfilments", "status"}


def test_the_setting_is_off_by_default_and_listed_for_admins():
    spec = app_settings.BY_KEY["hubtel_certification_probe"]
    assert spec.default is False and spec.group == "payments"
