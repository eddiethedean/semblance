"""Local protocol fixtures for signed HTTP requests and webhook delivery."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Event

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from semblance.security_controls import ControlDenied
from semblance.security_signing import (
    DeliveryAttempt,
    HTTPMessageSignatures,
    SignatureKeys,
    SigningKey,
    SigV4,
    WebhookDelivery,
    WebhookQueue,
    WebhookSignatures,
)


@pytest.mark.parametrize("profile", ["stripe", "github", "hmac"])
def test_webhook_integrity_rotation_and_replay(profile) -> None:
    now = 1_800_000_000.0
    published = SigningKey("old", b"local-fixture-old", expires_at=now + 15)
    replacement = SigningKey("new", b"local-fixture-new", not_before=now + 10)
    keys = SignatureKeys((published, replacement))
    signer = WebhookSignatures(keys, profile=profile, tolerance=60, clock=lambda: now)
    raw = b'{"event": 1}\n'
    headers = signer.headers(raw, "old", delivery_id="fixture-event")
    with pytest.raises(ControlDenied, match="invalid_signature"):
        signer.verify(raw.strip(), headers)
    assert signer.verify(raw, headers).key_id == "old"
    with pytest.raises(ControlDenied, match="duplicate_signature"):
        signer.verify(raw, headers)
    now += 20
    keys.replace((replacement,))
    with pytest.raises(ControlDenied, match="invalid_signature"):
        signer.verify(raw, headers)
    assert (
        signer.verify(
            b'{"event": 2}',
            signer.headers(b'{"event": 2}', "new", delivery_id="second"),
        ).key_id
        == "new"
    )
    if profile != "github":
        stale = signer.headers(raw, "new")
        now += 61
        with pytest.raises(ControlDenied, match="signature_timestamp_outside_window"):
            signer.verify(raw, stale)


def test_webhook_queue_orders_attempts_and_resigns_retries() -> None:
    now = 1_800_000_000.0
    keys = SignatureKeys((SigningKey("fixture", b"local-fixture-key"),))
    signatures = WebhookSignatures(keys, profile="stripe", clock=lambda: now)
    queue = WebhookQueue(signatures, "fixture", clock=lambda: now)
    assert queue.schedule(b"later", delay=2, delivery_id="late") == "late"
    assert queue.schedule(b"first", delivery_id="first") == "first"
    observed: list[tuple[str, str]] = []

    async def receive(delivery: WebhookDelivery, headers) -> int:
        observed.append((delivery.id, headers["stripe-signature"]))
        return 503 if delivery.id == "first" and delivery.attempt == 1 else 200

    assert (first := asyncio.run(queue.deliver_next(receive))) is not None
    assert first.status == 503 and first.retry_at == now + 1
    assert asyncio.run(queue.deliver_next(receive)) is None
    now += 1
    assert (second := asyncio.run(queue.deliver_next(receive))) is not None
    assert second.id == first.id and second.status == 200 and second.attempt == 2
    now += 1
    assert (third := asyncio.run(queue.deliver_next(receive))) is not None
    assert third.id == "late"
    assert observed[0][1] != observed[1][1]
    assert queue.history == (first, second, third)


@pytest.mark.parametrize("profile", ["stripe", "github", "hmac"])
def test_verified_webhook_retries_after_receiver_acknowledges_failure(profile) -> None:
    now = 1_800_000_000.0
    start = now
    keys = SignatureKeys((SigningKey("fixture", b"local-fixture-key"),))
    sender = WebhookSignatures(keys, profile=profile, clock=lambda: now)
    receiver = WebhookSignatures(keys, profile=profile, clock=lambda: now)
    queue = WebhookQueue(sender, "fixture", retry_delays=(1,), clock=lambda: now)
    body = b'{"event":"fixture"}'
    delivery_id = queue.schedule(body, delivery_id="fixture-event")
    handled: list[int] = []
    app = FastAPI()

    @app.post("/receive")
    async def receive(request: Request) -> Response:
        try:
            async with receiver.delivery_request(request) as receipt:
                assert receipt.proof.key_id == "fixture"
                assert await request.body() == body
                status = 200 if handled else 503
                handled.append(status)
                if status == 503:
                    receipt.allow_retry()
                return Response(status_code=status)
        except ControlDenied as exc:
            return Response(status_code=exc.status)

    with TestClient(app) as client:

        def send(delivery: WebhookDelivery, headers) -> int:
            assert (delivery.id, delivery.body) == (delivery_id, body)
            return client.post(
                "/receive", content=delivery.body, headers=headers
            ).status_code

        first = asyncio.run(queue.deliver_next(send))
        assert first == DeliveryAttempt(delivery_id, 1, start, 503, start + 1)
        assert asyncio.run(queue.deliver_next(send)) is None
        now += 1
        second = asyncio.run(queue.deliver_next(send))
        assert second == DeliveryAttempt(delivery_id, 2, now, 200, None)
        assert asyncio.run(queue.deliver_next(send)) is None

        duplicate = sender.headers(body, "fixture", delivery_id=delivery_id)
        assert (
            client.post("/receive", content=body, headers=duplicate).status_code == 409
        )
        assert handled == [503, 200]
        assert queue.history == (first, second)


def test_delivery_holds_duplicate_reservation_until_handler_exits() -> None:
    now = 1_800_000_000.0
    keys = SignatureKeys((SigningKey("fixture", b"local-fixture-key"),))
    signatures = WebhookSignatures(keys, tolerance=10, clock=lambda: now)
    body = b"fixture event"
    headers = signatures.headers(body, "fixture", delivery_id="fixture-event")
    with signatures.delivery(body, headers) as receipt:
        receipt.allow_retry()
        now += 11
        headers = signatures.headers(body, "fixture", delivery_id="fixture-event")
        with pytest.raises(ControlDenied, match="duplicate_signature"):
            with signatures.delivery(body, headers):
                pytest.fail("A concurrent delivery reached its handler")

    assert signatures.verify(body, headers).key_id == "fixture"


def test_webhook_exception_retains_duplicate_protection() -> None:
    now = 1_800_000_000.0
    keys = SignatureKeys((SigningKey("fixture", b"local-fixture-key"),))
    signatures = WebhookSignatures(keys, tolerance=10, clock=lambda: now)
    body = b"fixture event"
    headers = signatures.headers(body, "fixture", delivery_id="fixture-event")

    with pytest.raises(RuntimeError, match="unknown handler outcome"):
        with signatures.delivery(body, headers) as receipt:
            receipt.allow_retry()
            now += 11
            raise RuntimeError("unknown handler outcome")

    headers = signatures.headers(body, "fixture", delivery_id="fixture-event")
    with pytest.raises(ControlDenied, match="duplicate_signature"):
        signatures.verify(body, headers)


def test_webhook_retry_release_does_not_read_clock() -> None:
    now = 1_800_000_000.0
    clock_available = True

    def clock() -> float:
        if not clock_available:
            raise RuntimeError("clock unavailable")
        return now

    keys = SignatureKeys((SigningKey("fixture", b"local-fixture-key"),))
    signatures = WebhookSignatures(keys, clock=clock)
    body = b"fixture event"
    headers = signatures.headers(body, "fixture", delivery_id="fixture-event")

    with signatures.delivery(body, headers) as receipt:
        receipt.allow_retry()
        clock_available = False

    clock_available = True
    assert signatures.verify(body, headers).key_id == "fixture"


@pytest.mark.parametrize("handler_error", [None, ValueError, asyncio.CancelledError])
def test_webhook_clock_failure_retains_replay_window(
    handler_error: type[BaseException] | None,
) -> None:
    now = 1_800_000_000.0
    clock_available = True

    def clock() -> float:
        if not clock_available:
            raise RuntimeError("clock unavailable")
        return now

    keys = SignatureKeys((SigningKey("fixture", b"local-fixture-key"),))
    signatures = WebhookSignatures(keys, tolerance=10, replay_capacity=1, clock=clock)
    body = b"fixture event"
    headers = signatures.headers(body, "fixture", delivery_id="fixture-event")

    expected = (
        pytest.raises(handler_error, match="handler interrupted")
        if handler_error is not None
        else nullcontext()
    )
    with expected:
        with signatures.delivery(body, headers) as receipt:
            clock_available = False
            if handler_error is not None:
                receipt.allow_retry()
                raise handler_error("handler interrupted")

    clock_available = True
    now += 20
    headers = signatures.headers(body, "fixture", delivery_id="fixture-event")
    with pytest.raises(ControlDenied, match="duplicate_signature"):
        signatures.verify(body, headers)

    now += 9
    headers = signatures.headers(body, "fixture", delivery_id="fixture-event")
    with pytest.raises(ControlDenied, match="duplicate_signature"):
        signatures.verify(body, headers)

    now += 1
    other_body = b"another fixture event"
    other_headers = signatures.headers(other_body, "fixture", delivery_id="next-event")
    assert signatures.verify(other_body, other_headers).key_id == "fixture"


def test_webhook_clock_recovery_uses_fresh_time_during_concurrent_verification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_800_000_000.0
    clock_available = True
    verification_started = Event()
    resume_verification = Event()

    def clock() -> float:
        if not clock_available:
            raise RuntimeError("clock unavailable")
        return now

    keys = SignatureKeys((SigningKey("fixture", b"local-fixture-key"),))
    signatures = WebhookSignatures(keys, tolerance=10, replay_capacity=1, clock=clock)
    body = b"fixture event"
    headers = signatures.headers(body, "fixture", delivery_id="first-event")
    next_body = b"next fixture event"
    next_headers = signatures.headers(next_body, "fixture", delivery_id="next-event")
    active_keys = keys.active

    def pause_after_clock_read(instant: float) -> dict[str, SigningKey]:
        verification_started.set()
        assert resume_verification.wait(timeout=5)
        return active_keys(instant)

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            with signatures.delivery(body, headers):
                monkeypatch.setattr(keys, "active", pause_after_clock_read)
                verification = worker.submit(signatures.verify, next_body, next_headers)
                assert verification_started.wait(timeout=5)
                now += 20
                clock_available = False
            clock_available = True
        finally:
            resume_verification.set()
        with pytest.raises(ControlDenied, match="signature_replay_capacity"):
            verification.result(timeout=5)

    monkeypatch.setattr(keys, "active", active_keys)
    now += 9
    next_headers = signatures.headers(next_body, "fixture", delivery_id="next-event")
    with pytest.raises(ControlDenied, match="signature_replay_capacity"):
        signatures.verify(next_body, next_headers)

    now += 1
    assert signatures.verify(next_body, next_headers).key_id == "fixture"


def test_http_message_signatures_verify_payload_target_and_time() -> None:
    pytest.importorskip("http_message_signatures")
    now = 1_800_000_000.0
    keys = SignatureKeys((SigningKey("fixture", b"local-fixture-key"),))
    authorization = HTTPMessageSignatures(keys, tolerance=30, clock=lambda: now)
    target = "https://mock.test/webhook?event=a"
    raw = b'{"a": 4}'
    signed = authorization.sign("POST", target, {}, raw, "fixture")
    with pytest.raises(ControlDenied, match="invalid_signature"):
        authorization.verify("POST", target, signed, b"{}")
    with pytest.raises(ControlDenied, match="invalid_signature"):
        authorization.verify("POST", target + "b", signed, raw)
    assert authorization.verify("POST", target, signed, raw).key_id == "fixture"
    with pytest.raises(ControlDenied, match="duplicate_signature"):
        authorization.verify("POST", target, signed, raw)
    now += 31
    with pytest.raises(ControlDenied, match="invalid_signature"):
        authorization.verify("POST", target, signed, raw)


def test_sigv4_validates_canonical_request_and_scope() -> None:
    keys = SignatureKeys(
        (SigningKey("fixture", b"local-fixture-key", session_token="local-session"),)
    )
    now = 1_800_000_000.0
    sigv4 = SigV4(keys, region="us-east-1", service="execute-api", clock=lambda: now)
    body = b"example fixture payload"
    headers = sigv4.sign(
        "POST", "/%24", "z=1&a=%20&a=", {"host": "mock.test"}, body, "fixture"
    )
    assert (
        sigv4.verify("POST", "/%24", "a=&a=%20&z=1", headers, body).key_id == "fixture"
    )
    with pytest.raises(ControlDenied, match="invalid_signature"):
        sigv4.verify("POST", "/%24", "a=&a=%20&z=2", headers, body)
    with pytest.raises(ControlDenied, match="invalid_signature"):
        sigv4.verify("POST", "/%24", "a=&a=%20&z=1", headers, b"incorrect payload")
    now += 301
    with pytest.raises(ControlDenied, match="signature_timestamp_outside_window"):
        sigv4.verify("POST", "/%24", "a=&a=%20&z=1", headers, body)


def test_sigv4_verifies_aws_public_documentation_vector() -> None:
    # AWS IAM ListUsers example. These published fixtures are not credentials.
    key = SigningKey("AKIDEXAMPLE", b"wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY")
    signer = SigV4(
        SignatureKeys((key,)),
        region="us-east-1",
        service="iam",
        clock=lambda: 1_440_938_160.0,
    )
    expected = (
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request, "
        "SignedHeaders=content-type;host;x-amz-date, "
        "Signature=5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7"
    )
    headers = {
        "host": "iam.amazonaws.com",
        "content-type": "application/x-www-form-urlencoded; charset=utf-8",
    }
    query = "Action=ListUsers&Version=2010-05-08"
    signed = signer.sign("GET", "/", query, headers, b"", key.key_id)
    assert signed["authorization"] == expected
    assert signer.verify("GET", "/", query, signed, b"").key_id == key.key_id
