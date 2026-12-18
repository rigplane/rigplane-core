import importlib.util
import json
from dataclasses import replace
from pathlib import Path

import pytest

from rigplane.scope.models import (
    Coverage,
    FollowView,
    GrantedSubscription,
    ScopeAudioAxis,
    ScopeLevels,
    ScopeTarget,
    ScopeWireFrame,
    Subscription,
    View,
)
from rigplane.web.protocol import (
    SCOPE_V2_HEADER_SIZE,
    decode_scope_frame_v2,
    encode_scope_frame_v2,
    decode_scope_subscription,
    decode_scope_target,
    decode_scope_unsubscribe,
    encode_scope_subscription,
    encode_scope_granted,
    decode_scope_granted,
)
from rigplane_testkit.scope_golden import scope_golden_document

FIXTURES = Path(__file__).parents[1] / "fixtures" / "scope-wire"
NON_FRAME_DOCUMENTS = {
    "levels-contract.json",
    "enable-control.json",
    "scope-off-state.json",
    "output-off-state.json",
}


def frame(**changes):
    base = ScopeWireFrame(
        "radio",
        "radio:main",
        0,
        100,
        200,
        110,
        190,
        4,
        b"\x00\x7f\x80\xff",
        False,
        1,
        2,
        123,
    )
    return replace(base, **changes)


def test_roundtrip_and_source_identity():
    original = frame()
    encoded = encode_scope_frame_v2(original)
    assert encoded[0] == 2
    assert decode_scope_frame_v2(encoded) == original
    assert (
        decode_scope_frame_v2(
            encode_scope_frame_v2(frame(source_id="radio:sub"))
        ).source_id
        == "radio:sub"
    )


def test_golden_document_preserves_present_optional_wire_fields():
    plain = scope_golden_document(frame())
    assert "device_id" not in plain and "levels" not in plain
    enriched = frame(
        source="iq_fft", device_id="acquisition-b", levels=ScopeLevels(255, -120, 0.5)
    )
    spec = importlib.util.spec_from_file_location(
        "scope_reference_decoder", FIXTURES / "reference_decoder.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert scope_golden_document(enriched) == module.decode(
        encode_scope_frame_v2(enriched)
    )


@pytest.mark.parametrize("pixels", [b"\x00\x7f\x80\xff", None])
def test_iq_device_identity_travels_with_pixels(pixels):
    original = frame(source="iq_fft", device_id="acquisition-b", pixels=pixels)
    encoded = encode_scope_frame_v2(original)
    assert encoded[2] & 4
    offset = 56 + len(original.source_id)
    assert encoded[offset : offset + 14] == b"\x0dacquisition-b"
    assert decode_scope_frame_v2(encoded) == original
    spec = importlib.util.spec_from_file_location(
        "scope_reference_decoder", FIXTURES / "reference_decoder.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    decoded = module.decode(encoded)
    assert decoded["device_id"] == original.device_id
    assert decoded["pixels"] == (list(pixels) if pixels is not None else None)


@pytest.mark.parametrize(
    "changes",
    [
        dict(source="unknown"),
        dict(source_id="é"),
        dict(device_id=""),
        dict(device_id="not an id"),
        dict(receiver=65535),
        dict(width=3),
        dict(pixels=bytearray(4)),
        dict(out_of_range=1),
        dict(epoch=-1),
        dict(seq=2**32),
        dict(sent_at_ms=True),
        dict(coverage_start_hz=99),
    ],
)
def test_reject_invalid_frames(changes):
    with pytest.raises(ValueError):
        frame(**changes)


def test_reject_malformed_wire():
    encoded = encode_scope_frame_v2(frame())
    for bad in (
        b"",
        encoded[:10],
        encoded[:-1],
        encoded + b"\0",
        b"\x01" + encoded[1:],
    ):
        with pytest.raises(ValueError):
            decode_scope_frame_v2(bad)


def test_control_roundtrip():
    for view in (View(100, 200), FollowView("vfo", 100)):
        request = Subscription("audio:rx", None, view, 1024, 0)
        assert decode_scope_subscription(encode_scope_subscription(request)) == request
    granted = GrantedSubscription(
        "radio:main", 0, View(100, 200), Coverage(110, 190), 1024, 10
    )
    assert decode_scope_granted(encode_scope_granted(granted)) == granted
    with pytest.raises(ValueError):
        decode_scope_subscription(
            '{"type":"subscribe","sourceId":"radio","receiver":0,"view":{"startHz":0,"endHz":100},"width":true,"maxFps":10}'
        )


CONTROL = Path(__file__).parents[1] / "fixtures" / "scope-control" / "control.json"


def test_request_seq_control_documents_match_the_golden_fixture():
    """MOR-4532: requestSeq/requestState are optional and additive; the
    same documents are parsed by the frontend (scope-wire-v2.test.ts)."""
    documents = json.loads(CONTROL.read_text())
    for name, request_seq in (("subscribe", None), ("subscribe_with_requestSeq", 6)):
        request = decode_scope_subscription(json.dumps(documents[name]))
        assert request.request_seq == request_seq
        assert json.loads(encode_scope_subscription(request)) == documents[name]
    for name, request_seq, state in (
        ("granted", None, None),
        ("granted_pending", 6, "pending"),
        ("granted_settled", 6, "settled"),
    ):
        granted = decode_scope_granted(json.dumps(documents[name]))
        assert (granted.request_seq, granted.request_state) == (request_seq, state)
        assert json.loads(encode_scope_granted(granted)) == documents[name]


@pytest.mark.parametrize(
    "changes",
    [
        {"requestState": "pending"},
        {"requestSeq": 6},
        {"requestSeq": 6, "requestState": "answered"},
        {"requestSeq": -1, "requestState": "pending"},
        {"requestSeq": True, "requestState": "settled"},
        {"requestSeq": 6, "requestState": None},
    ],
)
def test_granted_request_fields_travel_together_and_typed(changes):
    documents = json.loads(CONTROL.read_text())
    with pytest.raises(ValueError):
        decode_scope_granted(json.dumps({**documents["granted"], **changes}))


@pytest.mark.parametrize("request_seq", [-1, 1.5, True, None, "6"])
def test_subscription_request_seq_must_be_a_non_negative_integer(request_seq):
    documents = json.loads(CONTROL.read_text())
    document = {**documents["subscribe"], "requestSeq": request_seq}
    with pytest.raises(ValueError):
        decode_scope_subscription(json.dumps(document))


def test_golden_fixtures_and_standalone_decoder():
    spec = importlib.util.spec_from_file_location(
        "scope_reference_decoder", FIXTURES / "reference_decoder.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    names = sorted(path.with_suffix(".json") for path in FIXTURES.glob("*.bin"))
    assert {
        path.stem
        for path in FIXTURES.glob("*.json")
        if path.name not in NON_FRAME_DOCUMENTS
    } == {
        path.stem
        for pattern in ("*.bin", "*.frames")
        for path in FIXTURES.glob(pattern)
    }
    assert len(names) == 9
    for path in names:
        expected = parse_fixture_json(path.read_text())
        wire = path.with_suffix(".bin").read_bytes()
        actual = decode_scope_frame_v2(wire)
        assert actual == expected
        decoded = module.decode(wire)
        reference = ScopeWireFrame(
            decoded["source"],
            decoded["source_id"],
            decoded["receiver"],
            decoded["view_start_hz"],
            decoded["view_end_hz"],
            decoded["coverage_start_hz"],
            decoded["coverage_end_hz"],
            decoded["width"],
            None if decoded["pixels"] is None else bytes(decoded["pixels"]),
            decoded["out_of_range"],
            decoded["epoch"],
            decoded["seq"],
            decoded["sent_at_ms"],
            decoded.get("device_id"),
            ScopeLevels(**decoded["levels"]) if "levels" in decoded else None,
        )
        assert reference == expected
        assert encode_scope_frame_v2(actual) == wire


def test_follow_view_control_matches_r1_contract():
    request = Subscription("radio:main", 0, FollowView("vfo", 5000), 1024, 10)
    assert json.loads(encode_scope_subscription(request))["view"] == {
        "follow": "vfo",
        "spanHz": 5000,
    }
    assert (
        decode_scope_subscription(
            json.dumps(
                {
                    "type": "subscribe",
                    "sourceId": "radio:main",
                    "receiver": 0,
                    "view": {"follow": "vfo", "spanHz": 5000},
                    "width": 1024,
                    "maxFps": 10,
                }
            )
        )
        == request
    )


@pytest.mark.parametrize("offset,value", [(1, 3), (2, 4), (3, 0)])
def test_decoder_rejects_invalid_header_fields(offset, value):
    wire = bytearray(encode_scope_frame_v2(frame()))
    wire[offset] = value
    with pytest.raises(ValueError):
        decode_scope_frame_v2(bytes(wire))


def test_fixture_generator_is_reproducible(tmp_path):
    spec = importlib.util.spec_from_file_location(
        "scope_fixture_generator", FIXTURES / "generate.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.generate(tmp_path)
    generated_names = {path.name for path in tmp_path.iterdir()}
    assert generated_names - NON_FRAME_DOCUMENTS == {
        path.name
        for wire in FIXTURES.glob("*.bin")
        for path in (wire, wire.with_suffix(".json"))
    }
    assert {"enable-control.json", "levels-contract.json"} <= generated_names
    for generated in tmp_path.iterdir():
        assert generated.read_bytes() == (FIXTURES / generated.name).read_bytes()


def test_reference_decoder_rejects_malformed_messages():
    spec = importlib.util.spec_from_file_location(
        "scope_reference_decoder", FIXTURES / "reference_decoder.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    encoded = encode_scope_frame_v2(frame())
    invalid = [b"", encoded[:10], encoded[:-1], encoded + b"\0"]
    for offset, value in ((0, 1), (1, 3), (2, 4), (3, 0), (56, 255)):
        wire = bytearray(encoded)
        wire[offset] = value
        invalid.append(bytes(wire))
    for wire in invalid:
        with pytest.raises(ValueError):
            module.decode(wire)
        with pytest.raises(ValueError):
            decode_scope_frame_v2(wire)


def parse_fixture_json(text: str) -> ScopeWireFrame:
    fields = json.loads(text)
    pixels = fields["pixels"]
    return ScopeWireFrame(
        fields["source"],
        fields["source_id"],
        fields["receiver"],
        fields["view_start_hz"],
        fields["view_end_hz"],
        fields["coverage_start_hz"],
        fields["coverage_end_hz"],
        fields["width"],
        None if pixels is None else bytes(pixels),
        fields["out_of_range"],
        fields["epoch"],
        fields["seq"],
        fields["sent_at_ms"],
        fields.get("device_id"),
        ScopeLevels(**fields["levels"]) if "levels" in fields else None,
    )


def test_extension_unknown_tlv_and_invalid_lengths():
    import struct

    original = frame(levels=ScopeLevels(255, -120, 0.5))
    wire = encode_scope_frame_v2(original)
    offset = 56 + len(original.source_id)
    unknown = b"\x7f\x03abc"
    ext_len = struct.unpack_from("<H", wire, offset)[0]
    amended = (
        wire[:offset]
        + struct.pack("<H", ext_len + len(unknown))
        + unknown
        + wire[offset + 2 :]
    )
    assert decode_scope_frame_v2(amended) == original
    spec = importlib.util.spec_from_file_location(
        "reference", FIXTURES / "reference_decoder.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.decode(amended)["levels"]["level_max"] == 255
    for bad in (wire[: offset + 3], wire[:offset] + b"\xff\xff" + wire[offset + 2 :]):
        with pytest.raises(ValueError):
            decode_scope_frame_v2(bad)
        with pytest.raises(ValueError):
            module.decode(bad)


def test_subscribe_accepts_unknown_keys_and_features():
    document = json.loads(
        encode_scope_subscription(
            Subscription("radio", 0, View(100, 200), 4, 10, features=("ext", "future"))
        )
    )
    document["futureKey"] = 1
    document["view"]["futureKey"] = True
    assert decode_scope_subscription(json.dumps(document)).features == ("ext", "future")


def test_targeted_scope_unsubscribe_contract():
    target = ScopeTarget("radio", 1)
    text = '{"type":"unsubscribe","sourceId":"radio","receiver":1}'
    assert decode_scope_unsubscribe(text) == target
    assert decode_scope_target(text) == target
    assert decode_scope_unsubscribe('{"type":"unsubscribe"}') is None
    assert decode_scope_unsubscribe(
        '{"type":"unsubscribe","sourceId":"audio_fft","receiver":null}'
    ) == ScopeTarget("audio_fft", None)


@pytest.mark.parametrize(
    "text",
    [
        '{"type":"unsubscribe","sourceId":"radio"}',
        '{"type":"unsubscribe","receiver":0}',
        '{"type":"unsubscribe","sourceId":"radio","receiver":true}',
        '{"type":"unsubscribe","sourceId":"radio","receiver":0,"extra":1}',
        '{"type":"unsubscribe","sourceId":"","receiver":0}',
    ],
)
def test_invalid_targeted_unsubscribe_is_rejected(text):
    with pytest.raises(ValueError):
        decode_scope_unsubscribe(text)


def test_audio_axis_tlv_roundtrip_and_malformed():
    """MOR-5865: TLV 0x02 carries the frame's own audio axis."""
    axis = ScopeAudioAxis(14_100_000.0, False)
    decoded = decode_scope_frame_v2(encode_scope_frame_v2(frame(audio_axis=axis)))
    assert decoded.audio_axis == axis
    assert decode_scope_frame_v2(encode_scope_frame_v2(frame())).audio_axis is None
    # Both TLVs in one extension area, and a wrong length is a malformed frame.
    both = frame(
        levels=ScopeLevels(160, -40.0, 0.5),
        audio_axis=ScopeAudioAxis(14_099_400.0, True),
    )
    decoded = decode_scope_frame_v2(encode_scope_frame_v2(both))
    assert decoded.levels == both.levels
    assert decoded.audio_axis == both.audio_axis
    wire = bytearray(encode_scope_frame_v2(frame(audio_axis=axis)))
    wire[SCOPE_V2_HEADER_SIZE + len("radio:main") + 3] = 8
    with pytest.raises(ValueError, match="invalid audio axis TLV"):
        decode_scope_frame_v2(bytes(wire))
