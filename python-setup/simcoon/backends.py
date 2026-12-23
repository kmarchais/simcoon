"""Discovery and capability metadata for optional Simcoon backends."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from simcoon import _core

UMAT_BACKEND_GROUP = "simcoon.umat_backends"
SOLVER_BACKEND_GROUP = "simcoon.solver_backends"

_BACKEND_INFO_FIELDS = frozenset(
    {"name", "standard_umats", "devices", "device_batch", "point_kernel"}
)


def _load_entry_point(group: str, name: str, *, label: str) -> Callable:
    """Resolve one lowercase entry point without importing unrelated plugins."""
    from importlib.metadata import entry_points

    key = name.lower()
    matches = entry_points(group=group, name=key)
    if not matches:
        raise NameError(f"No {label} named {key!r}. Is its plugin installed?")
    if len(matches) > 1:
        providers = ", ".join(sorted(ep.value for ep in matches))
        raise ValueError(f"Multiple providers for {label} {key!r}: {providers}")
    (entry,) = matches
    backend = entry.load()
    if not callable(backend):
        raise TypeError(f"{label} {entry.value!r} must be callable")
    return backend


def get_umat(name: str = "umat") -> Callable:
    """Return a batch evaluator to reuse across increments.

    The default is the native :func:`simcoon.umat`. Other names select a
    callable from the ``simcoon.umat_backends`` entry point group. The
    material name remains the first argument of the returned callable.
    Lookup leaves the active ``PYEXT`` point law unchanged.
    """
    if not isinstance(name, str):
        raise TypeError(f"UMAT backend name must be a string, got {type(name).__name__}")
    if name.lower() == "umat":
        return _core.umat
    return _load_entry_point(UMAT_BACKEND_GROUP, name, label="UMAT backend")


def resolve_solver_backend(backend: str | Callable | None) -> Callable:
    """Resolve an optional path-solver backend without scanning for the default."""
    if backend is None:
        return _core.solver_run
    if isinstance(backend, str):
        return _load_entry_point(SOLVER_BACKEND_GROUP, backend, label="solver backend")
    if not callable(backend):
        raise TypeError("solver backend must be callable")
    return backend


@dataclass(frozen=True)
class UmatBackendInfo:
    """Optional capability metadata exposed via ``provider.__simcoon_backend__``.

    Finite-element couplers (such as Fedoo GPU plugins) read this descriptor to
    distinguish standard accelerated Simcoon evaluators from custom user laws
    and to negotiate device-resident batch or fused point-kernel execution
    without importing backend-specific packages.

    Attributes
    ----------
    name : str
        Backend identifier (typically its ``simcoon.umat_backends`` entry-point name).
    standard_umats : frozenset[str]
        Built-in Simcoon UMAT names for which this provider implements standard
        Simcoon constitutive semantics.
    devices : tuple[str, ...]
        Supported device families (for example ``("cpu", "cuda")``).
    device_batch : callable, optional
        Zero-copy device-resident batch evaluator (for example accepting DLPack
        or backend device buffers and pre-allocated outputs).
    point_kernel : callable, optional
        Lookup ``point_kernel(target, umat_name) -> callable | None`` returning
        a compiler-specific device point function (for ``target`` such as
        ``"warp"``, ``"taichi"``, ``"numba"`` or ``"cuda"``).
    """

    name: str
    standard_umats: frozenset[str] = frozenset()
    devices: tuple[str, ...] = ("cpu",)
    device_batch: Callable | None = None
    point_kernel: Callable[[str, str], Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("UmatBackendInfo.name must be a non-empty string")
        if isinstance(self.standard_umats, (str, bytes)):
            raise TypeError(
                "UmatBackendInfo.standard_umats must be an iterable of UMAT names, not a string"
            )
        umats = frozenset(self.standard_umats)
        if not all(isinstance(item, str) and item for item in umats):
            raise TypeError("UmatBackendInfo.standard_umats entries must be non-empty strings")
        object.__setattr__(self, "standard_umats", umats)

        if isinstance(self.devices, (str, bytes)):
            raise TypeError(
                "UmatBackendInfo.devices must be an iterable of device names, not a string"
            )
        devices = tuple(self.devices)
        if not devices or not all(isinstance(item, str) and item for item in devices):
            raise TypeError("UmatBackendInfo.devices entries must be non-empty strings")
        object.__setattr__(self, "devices", devices)

        if self.device_batch is not None and not callable(self.device_batch):
            raise TypeError("UmatBackendInfo.device_batch must be callable or None")
        if self.point_kernel is not None and not callable(self.point_kernel):
            raise TypeError("UmatBackendInfo.point_kernel must be callable or None")


def umat_backend_info(provider: object) -> UmatBackendInfo | None:
    """Return normalized :class:`UmatBackendInfo` from ``provider.__simcoon_backend__``.

    Accepts either a :class:`UmatBackendInfo` instance or a mapping with the
    same field names so plugins can declare metadata without requiring a newer
    Simcoon at import time. Returns ``None`` when no metadata is declared.
    """
    meta = getattr(provider, "__simcoon_backend__", None)
    if meta is None:
        return None
    if isinstance(meta, UmatBackendInfo):
        return meta
    if isinstance(meta, Mapping):
        unknown = set(meta) - _BACKEND_INFO_FIELDS
        if unknown:
            names = ", ".join(sorted(map(str, unknown)))
            raise TypeError(f"Unknown __simcoon_backend__ keys: {names}")
        return UmatBackendInfo(**meta)
    raise TypeError(
        "__simcoon_backend__ must be a UmatBackendInfo or mapping, "
        f"got {type(meta).__name__}"
    )


def is_standard_umat_provider(provider: object, umat_name: str) -> bool:
    """Return whether ``provider`` implements standard Simcoon semantics for ``umat_name``.

    ``None`` and the native :func:`simcoon.umat` always qualify. Other callables
    qualify only when they explicitly declare ``umat_name`` in
    ``__simcoon_backend__.standard_umats`` so couplers never silently replace a
    custom user material.
    """
    if not isinstance(umat_name, str) or not umat_name:
        raise ValueError("umat_name must be a non-empty string")
    if provider is None or provider is _core.umat:
        return True
    info = umat_backend_info(provider)
    return info is not None and umat_name in info.standard_umats


__all__ = [
    "SOLVER_BACKEND_GROUP",
    "UMAT_BACKEND_GROUP",
    "UmatBackendInfo",
    "get_umat",
    "is_standard_umat_provider",
    "resolve_solver_backend",
    "umat_backend_info",
]
