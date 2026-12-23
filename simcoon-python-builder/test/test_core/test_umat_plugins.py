"""Installed UMAT providers and backend capability metadata."""

from importlib import metadata

import pytest
import simcoon as sim


def test_native_umat_does_not_scan_packages(monkeypatch):
    def unexpected(**kwargs):
        pytest.fail("the built-in UMAT should not scan installed packages")

    monkeypatch.setattr(metadata, "entry_points", unexpected)
    assert sim.get_umat() is sim.get_umat("umat") is sim.get_umat("UMAT") is sim.umat


def test_resolve_once_without_replacing_native_or_registered_law(monkeypatch):
    lookups = []

    def discover(*, group, name):
        lookups.append((group, name))
        return [metadata.EntryPoint(name, "simcoon:umat_sizes", group)]

    monkeypatch.setattr(metadata, "entry_points", discover)
    native = sim.umat
    with sim.registered(lambda **kwargs: None) as law:
        provider = sim.get_umat("Example")
        assert provider is sim.umat_sizes
        assert sim.pyumat.current() is law
        assert sim.umat is native
    assert lookups == [("simcoon.umat_backends", "example")]


@pytest.mark.parametrize(
    "targets, error, message",
    [
        ([], NameError, "example"),
        (["numpy:sum", "numpy:max"], ValueError, "Multiple providers"),
        (["numpy:pi"], TypeError, "callable"),
        (["missing_example:umat"], ModuleNotFoundError, "missing_example"),
    ],
)
def test_invalid_backend_never_falls_back(monkeypatch, targets, error, message):
    def discover(*, group, name):
        return [metadata.EntryPoint(name, target, group) for target in targets]

    monkeypatch.setattr(metadata, "entry_points", discover)
    with pytest.raises(error, match=message):
        sim.get_umat("example")


def test_get_umat_rejects_non_string_name():
    with pytest.raises(TypeError, match="string"):
        sim.get_umat(123)  # type: ignore[arg-type]


def test_backend_info_supports_dataclass_and_mapping():
    def batch(*args, **kwargs):
        return args, kwargs

    def kernel(target, name):
        return (target, name)

    def provider_dc(*args, **kwargs):
        return args, kwargs

    provider_dc.__simcoon_backend__ = sim.UmatBackendInfo(
        name="wp_umat",
        standard_umats={"EPICP", "ELISO"},
        devices=("cpu", "cuda"),
        device_batch=batch,
        point_kernel=kernel,
    )
    info = sim.umat_backend_info(provider_dc)
    assert isinstance(info, sim.UmatBackendInfo)
    assert info.name == "wp_umat"
    assert info.standard_umats == frozenset({"EPICP", "ELISO"})
    assert info.devices == ("cpu", "cuda")
    assert info.device_batch is batch
    assert info.point_kernel is kernel

    def provider_map(*args, **kwargs):
        return args, kwargs

    provider_map.__simcoon_backend__ = {
        "name": "ti_umat",
        "standard_umats": ["EPICP"],
        "devices": ["cuda"],
    }
    mapped = sim.umat_backend_info(provider_map)
    assert mapped == sim.UmatBackendInfo(
        name="ti_umat",
        standard_umats=frozenset({"EPICP"}),
        devices=("cuda",),
    )

    def plain(*args, **kwargs):
        return args, kwargs

    assert sim.umat_backend_info(plain) is None


def test_standard_umat_provider_check_protects_custom_laws():
    assert sim.is_standard_umat_provider(None, "EPICP")
    assert sim.is_standard_umat_provider(sim.umat, "EPCHA")

    def custom_law(*args, **kwargs):
        return args, kwargs

    assert not sim.is_standard_umat_provider(custom_law, "EPICP")

    def gpu_epicp(*args, **kwargs):
        return args, kwargs

    gpu_epicp.__simcoon_backend__ = sim.UmatBackendInfo(
        name="gpu_epicp",
        standard_umats=("EPICP",),
        devices=("cuda",),
    )
    assert sim.is_standard_umat_provider(gpu_epicp, "EPICP")
    assert not sim.is_standard_umat_provider(gpu_epicp, "EPICP_closed")
    assert not sim.is_standard_umat_provider(gpu_epicp, "EPCHA")

    with pytest.raises(ValueError, match="non-empty"):
        sim.is_standard_umat_provider(None, "")


@pytest.mark.parametrize(
    "meta, error",
    [
        ({"name": "bad", "unknown_key": 1}, TypeError),
        ({"name": "bad", "standard_umats": "EPICP"}, TypeError),
        ({"name": "bad", "devices": "cuda"}, TypeError),
        ({"name": "bad", "devices": ()}, TypeError),
        ({"name": "bad", "device_batch": 42}, TypeError),
        ({"name": "bad", "point_kernel": 42}, TypeError),
        ({"name": ""}, ValueError),
        ("not-a-mapping", TypeError),
    ],
)
def test_invalid_backend_info_fails_loudly(meta, error):
    def provider(*args, **kwargs):
        return args, kwargs

    provider.__simcoon_backend__ = meta
    with pytest.raises(error):
        sim.umat_backend_info(provider)
