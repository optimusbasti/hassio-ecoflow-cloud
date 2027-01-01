"""Guards for the protobuf requirement (CVE-2026-0994 / GHSA-7gcm-g887-7qv7).

The advisory covers 6.30.0rc1 up to and including 6.33.4. The manifest range
must never admit one of those versions again, and the generated modules must
work with the protobuf version that is installed.
"""
from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest
from google.protobuf.descriptor import FieldDescriptor
from google.protobuf.message import DecodeError, Message
from google.protobuf.message_factory import GetMessageClass
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parent.parent
COMPONENT = ROOT / "custom_components" / "ecoflow_cloud"
PROTO_DIR = COMPONENT / "devices" / "internal" / "proto"
MODULES = sorted(path.stem for path in PROTO_DIR.glob("*_pb2.py"))


def _protobuf_requirement(lines: list[str]) -> Requirement:
    parsed = [Requirement(line) for line in lines if line.strip() and not line.lstrip().startswith("#")]
    found = [req for req in parsed if req.name == "protobuf"]
    assert len(found) == 1
    return found[0]


def _manifest_requirement() -> Requirement:
    manifest = json.loads((COMPONENT / "manifest.json").read_text(encoding="utf-8"))
    return _protobuf_requirement(manifest["requirements"])


@pytest.mark.parametrize("version", ["6.30.0rc1", "6.30.0", "6.32.0", "6.33.0", "6.33.4", "8.0.0"])
def test_manifest_rejects_affected_or_untested_versions(version: str) -> None:
    assert not _manifest_requirement().specifier.contains(version, prereleases=True)


@pytest.mark.parametrize("version", ["6.33.5", "7.36.0"])
def test_manifest_accepts_fixed_versions(version: str) -> None:
    assert _manifest_requirement().specifier.contains(version)


def test_requirements_pin_is_inside_manifest_range() -> None:
    pin = _protobuf_requirement((ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines())
    versions = [spec.version for spec in pin.specifier if spec.operator == "=="]
    assert len(versions) == 1
    assert _manifest_requirement().specifier.contains(versions[0], prereleases=True)


def _is_repeated(field: FieldDescriptor) -> bool:
    # is_repeated is the current API, label was removed in newer runtimes.
    repeated = getattr(field, "is_repeated", None)
    return field.label == FieldDescriptor.LABEL_REPEATED if repeated is None else repeated


def _sample(field: FieldDescriptor) -> object:
    if field.cpp_type == FieldDescriptor.CPPTYPE_STRING:
        return b"\x01\xff" if field.type == FieldDescriptor.TYPE_BYTES else "wert"
    if field.cpp_type == FieldDescriptor.CPPTYPE_ENUM:
        return field.enum_type.values[-1].number
    if field.cpp_type == FieldDescriptor.CPPTYPE_BOOL:
        return True
    if field.cpp_type in (FieldDescriptor.CPPTYPE_FLOAT, FieldDescriptor.CPPTYPE_DOUBLE):
        return 1.5
    return 7


def _fill(message: Message, depth: int = 0) -> None:
    for field in message.DESCRIPTOR.fields:
        if field.message_type is not None:
            if field.message_type.GetOptions().map_entry or depth >= 3:
                continue
            target = getattr(message, field.name)
            child = target.add() if _is_repeated(field) else target
            child.SetInParent()
            _fill(child, depth + 1)
        elif _is_repeated(field):
            getattr(message, field.name).append(_sample(field))
        else:
            setattr(message, field.name, _sample(field))


def test_generated_modules_are_found() -> None:
    assert MODULES


@pytest.mark.parametrize("name", MODULES)
def test_generated_messages_survive_round_trip(name: str) -> None:
    module = importlib.import_module(f"custom_components.ecoflow_cloud.devices.internal.proto.{name}")
    descriptors = list(module.DESCRIPTOR.message_types_by_name.values())
    assert descriptors
    for descriptor in descriptors:
        cls = GetMessageClass(descriptor)
        original = cls()
        _fill(original)
        data = original.SerializeToString()
        assert bool(data) == bool(descriptor.fields)
        restored = cls()
        restored.ParseFromString(data)
        assert restored == original
        if data:
            assert restored != cls()
            with pytest.raises(DecodeError):
                cls().ParseFromString(data[:-1])
