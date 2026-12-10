"""Local protocol fixtures for signed HTTP requests and webhook delivery."""

import asyncio

import pytest

from semblance.security_controls import ControlDenied
from semblance.security_signing import (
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
