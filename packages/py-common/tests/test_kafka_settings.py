"""Kafka settings for a shared single broker: group prefix, producer idempotence, SASL mechanism, CA file."""

from __future__ import annotations

import asyncio
import os
import ssl
from pathlib import Path
from typing import Any, ClassVar

import pytest

from cimh_common.consume_loop import (
    SASL_MECHANISMS,
    group_ids,
    kafka_security,
    producer_options,
    run_service_consumer,
)
from cimh_common.relay_main import kafka_kwargs


def _password_file(tmp_path: Path) -> str:
    path = tmp_path / "kafka_password"
    path.write_text("from-the-file\n", encoding="utf-8")
    return os.fspath(path)


# ------------------------------------------------------------------ group ids


def test_group_ids_are_unchanged_without_a_prefix() -> None:
    assert group_ids("order") == ("order", "order.retry")
    assert group_ids("order", "") == ("order", "order.retry")


def test_group_ids_take_the_prefix_on_both_loops() -> None:
    assert group_ids("order", "shared-") == ("shared-order", "shared-order.retry")


class _FakeConsumer:
    made: ClassVar[list[_FakeConsumer]] = []

    def __init__(self, *topics: str, **kwargs: Any) -> None:
        self.topics, self.kwargs = topics, kwargs
        _FakeConsumer.made.append(self)

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass


def _run_consumer(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> list[_FakeConsumer]:
    import aiokafka

    _FakeConsumer.made = []
    monkeypatch.setattr(aiokafka, "AIOKafkaConsumer", _FakeConsumer)

    async def scenario() -> None:
        stop = asyncio.Event()
        stop.set()  # the loops end before reading anything
        await run_service_consumer(
            group="order",
            topics=["order.events"],
            handler=None,  # type: ignore[arg-type]
            bootstrap="broker:9092",
            security={},
            stop=stop,
            **kwargs,
        )

    asyncio.run(scenario())
    return _FakeConsumer.made


def test_consumer_groups_default_to_the_service_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KAFKA_GROUP_PREFIX", raising=False)
    main, retry = _run_consumer(monkeypatch)
    assert (main.kwargs["group_id"], retry.kwargs["group_id"]) == ("order", "order.retry")
    assert (main.topics, retry.topics) == (("order.events",), ("order.events.retry",))
    assert main.kwargs["enable_auto_commit"] is False


def test_consumer_groups_take_the_prefix_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KAFKA_GROUP_PREFIX", "shared-")
    main, retry = _run_consumer(monkeypatch)
    assert (main.kwargs["group_id"], retry.kwargs["group_id"]) == ("shared-order", "shared-order.retry")
    assert main.kwargs["client_id"] == "shared-order-consumer"


def test_consumer_group_prefix_argument_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KAFKA_GROUP_PREFIX", "shared-")
    main, retry = _run_consumer(monkeypatch, group_prefix="")
    assert (main.kwargs["group_id"], retry.kwargs["group_id"]) == ("order", "order.retry")


# ------------------------------------------------------------------ producers


def test_producer_options_keep_each_producers_default_when_unset() -> None:
    assert producer_options({}, idempotent=True) == {"acks": "all", "enable_idempotence": True}
    assert producer_options({}, idempotent=False) == {"acks": "all", "enable_idempotence": False}
    assert producer_options({"KAFKA_IDEMPOTENCE": ""}, idempotent=True)["enable_idempotence"] is True


@pytest.mark.parametrize(
    ("raw", "expected"), [("true", True), ("TRUE", True), ("1", True), ("false", False), ("off", False)]
)
def test_producer_options_setting_overrides_the_default(raw: str, expected: bool) -> None:
    for default in (True, False):
        options = producer_options({"KAFKA_IDEMPOTENCE": raw}, idempotent=default)
        assert options == {"acks": "all", "enable_idempotence": expected}


def test_producer_options_refuse_an_unknown_value() -> None:
    with pytest.raises(ValueError, match="KAFKA_IDEMPOTENCE"):
        producer_options({"KAFKA_IDEMPOTENCE": "maybe"}, idempotent=True)


def test_producer_options_are_accepted_by_the_client() -> None:
    """aiokafka refuses idempotence with any `acks` but all; both settings must build a producer."""

    async def scenario() -> None:
        from aiokafka import AIOKafkaProducer

        for value in ("true", "false"):
            AIOKafkaProducer(
                bootstrap_servers="broker:9092", **producer_options({"KAFKA_IDEMPOTENCE": value}, idempotent=True)
            )

    asyncio.run(scenario())


def test_relay_producer_follows_the_idempotence_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KAFKA_BOOTSTRAP", "broker:9092")
    monkeypatch.delenv("KAFKA_IDEMPOTENCE", raising=False)
    monkeypatch.delenv("KAFKA_SASL_USER", raising=False)
    assert kafka_kwargs()["enable_idempotence"] is True
    monkeypatch.setenv("KAFKA_IDEMPOTENCE", "false")
    kw = kafka_kwargs()
    assert (kw["acks"], kw["enable_idempotence"]) == ("all", False)


# ------------------------------------------------------------------ security


def test_security_mechanism_defaults_to_scram_sha_512(tmp_path: Path) -> None:
    sec = kafka_security({"KAFKA_SASL_USER": "svc", "KAFKA_SASL_PASSWORD_FILE": _password_file(tmp_path)})
    assert sec["sasl_mechanism"] == "SCRAM-SHA-512"
    assert sec["security_protocol"] == "SASL_SSL"
    assert (sec["sasl_plain_username"], sec["sasl_plain_password"]) == ("svc", "from-the-file")


@pytest.mark.parametrize("mechanism", SASL_MECHANISMS)
def test_security_mechanism_is_a_setting(tmp_path: Path, mechanism: str) -> None:
    env = {"KAFKA_SASL_USER": "svc", "KAFKA_SASL_PASSWORD_FILE": _password_file(tmp_path)}
    assert kafka_security({**env, "KAFKA_SASL_MECHANISM": mechanism})["sasl_mechanism"] == mechanism


def test_security_refuses_an_unknown_mechanism(tmp_path: Path) -> None:
    env = {"KAFKA_SASL_USER": "svc", "KAFKA_SASL_PASSWORD_FILE": _password_file(tmp_path)}
    with pytest.raises(ValueError, match="KAFKA_SASL_MECHANISM"):
        kafka_security({**env, "KAFKA_SASL_MECHANISM": "GSSAPI"})


def test_security_needs_the_password_file() -> None:
    with pytest.raises(ValueError, match="KAFKA_SASL_PASSWORD_FILE"):
        kafka_security({"KAFKA_SASL_USER": "svc"})


def test_security_always_verifies_the_broker_certificate(tmp_path: Path) -> None:
    sec = kafka_security({"KAFKA_SASL_USER": "svc", "KAFKA_SASL_PASSWORD_FILE": _password_file(tmp_path)})
    ctx = sec["ssl_context"]
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_security_reads_the_ca_file(tmp_path: Path) -> None:
    """The CA file is loaded when the settings are read: a missing or unusable one stops the start."""
    env = {"KAFKA_SASL_USER": "svc", "KAFKA_SASL_PASSWORD_FILE": _password_file(tmp_path)}
    with pytest.raises(FileNotFoundError):
        kafka_security({**env, "KAFKA_CA_FILE": os.fspath(tmp_path / "missing.pem")})
    not_a_ca = tmp_path / "ca.pem"
    not_a_ca.write_text("not a certificate\n", encoding="utf-8")
    with pytest.raises(ssl.SSLError):
        kafka_security({**env, "KAFKA_CA_FILE": os.fspath(not_a_ca)})


def test_relay_producer_takes_the_same_security_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("KAFKA_BOOTSTRAP", "broker:9092")
    monkeypatch.setenv("RELAY_NAME", "order")
    monkeypatch.setenv("KAFKA_SASL_USER", "svc")
    monkeypatch.setenv("KAFKA_SASL_PASSWORD_FILE", _password_file(tmp_path))
    monkeypatch.setenv("KAFKA_SASL_MECHANISM", "SCRAM-SHA-256")
    kw = kafka_kwargs()
    assert kw["sasl_mechanism"] == "SCRAM-SHA-256"
    assert kw["client_id"] == "outbox-relay-order"
    assert kw["ssl_context"].verify_mode == ssl.CERT_REQUIRED
