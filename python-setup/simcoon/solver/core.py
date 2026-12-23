"""solve(): drive the C++ material-point solver in memory."""

from __future__ import annotations

import contextlib
import math
import warnings
from typing import Any, Callable, Optional, Sequence, Union

import numpy as np

import simcoon._core as _core
from simcoon.backends import resolve_solver_backend
from simcoon.pyumat import UMAT_NAME, registered

from .blocks import Block, StepMeca, StepThermomeca
from .maps import INTEGRATORS, NCP_METHODS, TANGENT_MODES, as_code, kinematic_code, tangent_default
from .micromechanics import MeanFieldScheme, _scheme_pair, to_phase_dicts, euler_angles
from .results import SolverResults


def _warn_at_start(umat_name, props, blocks):
    """Raise the start warnings of a built-in law (``umat_start_warnings``) once per solve."""
    thermomechanical = any(isinstance(st, StepThermomeca) for b in blocks for st in b.steps)
    for message in _core.umat_start_warnings(
        umat_name, np.asarray(props, dtype=float).ravel(), thermomechanical
    ):
        warnings.warn(message, RuntimeWarning, stacklevel=3)


def _exact_int(value: Any, name: str) -> int:
    if isinstance(value, (bool, np.bool_)) or not isinstance(value, (int, np.integer)):
        raise TypeError(f"solver backend {name} must be an integer, got {value!r}")
    return int(value)


def _expected_schedule(
    blocks_py: Sequence[dict[str, Any]],
) -> tuple[
    np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray
]:
    blocks_i: list[int] = []
    cycles_i: list[int] = []
    steps_i: list[int] = []
    incs_i: list[int] = []
    times_f: list[float] = []
    accum_to_tab: list[bool] = []
    # Incremental Neumaier compensated sum keeps O(1) work per step while
    # avoiding multi-step floating-point drift (e.g. 0.7 + 0.1 vs 0.8).
    t_sum = 0.0
    t_comp = 0.0
    t_cur = 0.0
    prev_was_accum = False
    for b_idx, block in enumerate(blocks_py):
        ncycle = int(block["ncycle"])
        control_type = int(block.get("control_type", 1))
        for cycle in range(ncycle):
            for s_idx, step in enumerate(block["steps"]):
                if step["mode"] == 3:
                    tab = np.asarray(step["tab_data"], dtype=np.float64)
                    n_inc = int(tab.shape[0])
                    if n_inc > 0 and tab.ndim == 2 and tab.shape[1] >= 1:
                        t_vals = tab[:, 0]
                        times_f.extend(t_vals.tolist())
                        t_cur = float(t_vals[-1])
                        t_sum = t_cur
                        t_comp = 0.0
                    else:
                        times_f.extend([t_cur] * n_inc)
                    if n_inc > 0:
                        accum_to_tab.append(prev_was_accum)
                        if n_inc > 1:
                            accum_to_tab.extend([False] * (n_inc - 1))
                        prev_was_accum = False
                elif step.get("Dn_inc", 0.0) > 0.0:
                    n_inc = math.floor(1.0 / step["Dn_inc"] + 0.5)
                    if n_inc > 0:
                        step_time = float(step["time"])
                        next_sum = t_sum + step_time
                        if abs(t_sum) >= abs(step_time):
                            t_comp += (t_sum - next_sum) + step_time
                        else:
                            t_comp += (step_time - next_sum) + t_sum
                        t_sum = next_sum
                        t_end = t_sum + t_comp
                        if control_type >= 5 and int(step["mode"]) == 2:
                            # Geodesic sinusoidal time weighting (step_meca.cpp).
                            k = np.arange(1, n_inc + 1, dtype=np.float64)
                            w = np.cos(math.pi + k * 2.0 * math.pi / (n_inc + 1)) + 1.0
                            dts = (w / float(w.sum())) * step_time
                            step_t = t_cur + np.cumsum(dts)
                            step_t[-1] = t_end
                            times_f.extend(step_t.tolist())
                        else:
                            dt = step_time / n_inc
                            for k in range(1, n_inc):
                                times_f.append(t_cur + k * dt)
                            times_f.append(t_end)
                        t_cur = t_end
                        accum_to_tab.extend([False] * n_inc)
                        prev_was_accum = True
                else:
                    n_inc = 0
                if n_inc > 0:
                    blocks_i.extend([b_idx] * n_inc)
                    cycles_i.extend([cycle] * n_inc)
                    steps_i.extend([s_idx] * n_inc)
                    incs_i.extend(range(n_inc))
    return (
        np.array(blocks_i, dtype=np.int64),
        np.array(cycles_i, dtype=np.int64),
        np.array(steps_i, dtype=np.int64),
        np.array(incs_i, dtype=np.int64),
        np.array(times_f, dtype=np.float64),
        np.array(accum_to_tab, dtype=bool),
    )


def _check_array(
    raw: dict[str, Any],
    key: str,
    expected: tuple[tuple[int, ...], ...],
    *,
    kind: str,
    allow_empty_2d: tuple[int, ...] | None = None,
) -> np.ndarray:
    if key not in raw:
        raise ValueError(f"solver backend result missing required field {key!r}")
    arr = raw[key]
    if type(arr) is not np.ndarray:
        raise TypeError(
            f"solver backend field {key!r} must be a numpy.ndarray, got {type(arr).__name__}"
        )
    if arr.dtype.kind not in kind:
        raise TypeError(
            f"solver backend field {key!r} has invalid dtype {arr.dtype}"
        )
    if allow_empty_2d is not None and arr.shape == (0, 0):
        return np.empty(allow_empty_2d, dtype=arr.dtype)
    if arr.shape not in expected:
        shapes = " or ".join(str(shape) for shape in expected)
        raise ValueError(
            f"solver backend field {key!r} has shape {arr.shape}, expected {shapes}"
        )
    if kind == "fi" and not np.isfinite(arr).all():
        raise ValueError(f"solver backend field {key!r} contains non-finite values")
    return arr


def _validate_solver_result(
    raw: Any,
    *,
    schedule: tuple[
        np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray
    ],
    nstatev: int,
    record_tangent: bool,
    thermomechanical: bool,
) -> dict[str, Any]:
    if not isinstance(raw, dict) or "status" not in raw:
        raise TypeError("solver backend must return a history dict with a status")
    status = _exact_int(raw["status"], "status")
    if status not in (0, 1):
        raise ValueError(f"solver backend status must be 0 or 1, got {status}")
    expected_sv_type = 2 if thermomechanical else 1
    sv_type = _exact_int(raw.get("sv_type", expected_sv_type), "sv_type")
    if sv_type != expected_sv_type:
        raise ValueError(
            f"solver backend sv_type must be {expected_sv_type}, got {sv_type}"
        )

    validated: dict[str, Any] = dict(raw)
    validated["status"] = status
    validated["sv_type"] = sv_type

    if "time" not in raw:
        raise ValueError("solver backend result missing required field 'time'")
    time = raw["time"]
    if type(time) is not np.ndarray:
        raise TypeError(
            f"solver backend field 'time' must be a numpy.ndarray, got {type(time).__name__}"
        )
    if time.ndim != 1 or time.dtype.kind not in "fi" or not np.isfinite(time).all():
        raise ValueError(
            f"solver backend field 'time' must be a finite real 1D array, got shape {time.shape} dtype {time.dtype}"
        )
    n = time.shape[0]
    exp_block, exp_cycle, exp_step, exp_inc, exp_time, exp_accum_to_tab = schedule
    expected = len(exp_block)
    if status == 0 and n != expected:
        raise ValueError(
            f"solver backend returned {n} records for status=0, expected {expected}"
        )
    if status == 1 and n > expected:
        raise ValueError(
            f"solver backend returned {n} records for status=1, exceeding expected {expected}"
        )
    if n > 0:
        time_f = np.asarray(time, dtype=np.float64)
        exp_t = exp_time[:n]
        tol_t = 1e-5 * np.abs(exp_t)
        if not np.all(np.abs(time_f - exp_t) <= tol_t):
            raise ValueError(
                "solver backend 'time' values do not match the requested schedule"
            )
        if np.any(time < 0) or (exp_t[0] > 0.0 and time[0] <= 0):
            raise ValueError(
                "solver backend 'time' values violate chronological order"
            )
        if n > 1:
            exp_dt = np.diff(exp_t)
            boundary_ulp = 16.0 * np.spacing(
                np.maximum(np.abs(exp_t[:-1]), np.abs(exp_t[1:]))
            )
            strict_eps = np.where(exp_accum_to_tab[1:n], boundary_ulp, 0.0)
            if np.any(time[1:] < time[:-1]) or np.any(
                (exp_dt > strict_eps) & (time[1:] <= time[:-1])
            ):
                raise ValueError(
                    "solver backend 'time' values violate chronological order"
                )
    empty_ok = status == 1 and n == 0

    validated["T"] = _check_array(raw, "T", ((n,),), kind="fi")
    for key, exp_arr in (
        ("block", exp_block),
        ("cycle", exp_cycle),
        ("step", exp_step),
        ("inc", exp_inc),
    ):
        arr = _check_array(raw, key, ((n,),), kind="iu")
        if not np.array_equal(arr.astype(np.int64, copy=False), exp_arr[:n]):
            raise ValueError(
                f"solver backend {key!r} indices do not match the requested schedule"
            )

    for key in ("sigma", "tau", "PKII", "etot", "Etot"):
        validated[key] = _check_array(
            raw, key, ((n, 6),), kind="fi", allow_empty_2d=(0, 6) if empty_ok else None
        )
    validated["Wm"] = _check_array(
        raw, "Wm", ((n, 4),), kind="fi", allow_empty_2d=(0, 4) if empty_ok else None
    )
    validated["statev"] = _check_array(
        raw,
        "statev",
        ((n, nstatev),),
        kind="fi",
        allow_empty_2d=(0, nstatev) if empty_ok else None,
    )
    for key in ("F1", "R", "DR"):
        validated[key] = _check_array(
            raw,
            key,
            ((n, 9), (n, 3, 3)),
            kind="fi",
            allow_empty_2d=(0, 9) if empty_ok else None,
        )
    if status == 0 and n > 0:
        F = np.asarray(validated["F1"], dtype=np.float64).reshape(n, 3, 3)
        tau = np.asarray(validated["tau"], dtype=np.float64)
        with np.errstate(over="ignore", under="ignore", invalid="ignore"):
            det_F = np.linalg.det(F)
            if not np.isfinite(det_F).all() or np.any(det_F <= 0.0):
                raise ValueError(
                    "solver backend field 'F1' must have positive finite determinants for status=0"
                )
            C = np.matmul(np.swapaxes(F, 1, 2), F)
            B = np.matmul(F, np.swapaxes(F, 1, 2))
            if not (np.isfinite(C).all() and np.isfinite(B).all()):
                raise ValueError(
                    "solver backend field 'F1' must define finite stretch tensors for status=0"
                )
            eigs_C = np.linalg.eigvalsh(C)
            eigs_B = np.linalg.eigvalsh(B)
            svals = np.linalg.svd(F, compute_uv=False)
            # Match native objective_rates.cpp (simcoon::iota = 1e-12) in FP64
            # using direct singular values (avoiding condition-number squaring
            # in F^T F) plus a scale-invariant numerical rank check.
            if (
                not np.isfinite(eigs_C).all()
                or not np.isfinite(eigs_B).all()
                or not np.isfinite(svals).all()
                or np.any(eigs_C <= 1e-12)
                or np.any(eigs_B <= 1e-12)
                or np.any(svals[:, 2] <= 1e-6)
                or np.any(svals[:, 2] <= 1e-12 * svals[:, 0])
            ):
                raise ValueError(
                    "solver backend field 'F1' must be full-rank with singular values > 1e-6 for status=0"
                )
            tau_max = np.max(np.abs(tau), axis=1)
            suspect = (
                (svals[:, 2] < 1e-3)
                | (svals[:, 0] > 1e3)
                | (tau_max > 1e290)
                | (eigs_C[:, 0] <= 1e-10)
                | (eigs_B[:, 0] <= 1e-10)
            )
        for k in np.flatnonzero(suspect):
            F_k = np.asfortranarray(F[k], dtype=np.float64)
            FT_k = np.asfortranarray(F[k].T, dtype=np.float64)
            tau_k = np.asfortranarray(tau[k], dtype=np.float64)
            try:
                eps_v = _core.Log_strain(F_k, voigt_form=True)
                eps_u = _core.Log_strain(FT_k, voigt_form=True)
                sig_u = _core.stress_convert(tau_k, F_k, "Kirchoff2LogStressU")
            except Exception as exc:
                raise ValueError(
                    f"solver backend record {k} fails native finite-strain conversion"
                ) from exc
            if not (
                np.isfinite(eps_v).all()
                and np.isfinite(eps_u).all()
                and np.isfinite(sig_u).all()
            ):
                raise ValueError(
                    f"solver backend record {k} produces non-finite derived strain or stress"
                )

    if sv_type == 1:
        if record_tangent or "Lt" in raw:
            validated["Lt"] = _check_array(
                raw,
                "Lt",
                ((n, 36), (n, 6, 6)),
                kind="fi",
                allow_empty_2d=(0, 36) if empty_ok else None,
            )
    else:
        if "Lt" in raw:
            raise ValueError(
                "thermomechanical solver backend result must not contain 'Lt'"
            )
        for key in ("Q", "r"):
            validated[key] = _check_array(raw, key, ((n,),), kind="fi")
        validated["Wt"] = _check_array(
            raw, "Wt", ((n, 3),), kind="fi", allow_empty_2d=(0, 3) if empty_ok else None
        )
        coupled = ("dSdE", "dSdT", "drdE", "drdT")
        if record_tangent or any(key in raw for key in coupled):
            validated["dSdE"] = _check_array(
                raw,
                "dSdE",
                ((n, 36), (n, 6, 6)),
                kind="fi",
                allow_empty_2d=(0, 36) if empty_ok else None,
            )
            validated["dSdT"] = _check_array(
                raw,
                "dSdT",
                ((n, 6),),
                kind="fi",
                allow_empty_2d=(0, 6) if empty_ok else None,
            )
            validated["drdE"] = _check_array(
                raw,
                "drdE",
                ((n, 6),),
                kind="fi",
                allow_empty_2d=(0, 6) if empty_ok else None,
            )
            validated["drdT"] = _check_array(
                raw,
                "drdT",
                ((n,), (n, 1)),
                kind="fi",
                allow_empty_2d=(0, 1) if empty_ok else None,
            )
    return validated


def solve(
    blocks: Union[Block, StepMeca, Sequence[Union[Block, StepMeca]]],
    umat_name: Union[str, Any, Callable],
    props: Optional[Sequence[float]] = None,
    nstatev: Optional[int] = None,
    T_init: float = 293.15,
    corate: Union[str, int, None] = None,
    tangent_mode: Union[str, int] = tangent_default,
    solver_type: int = 0,
    orientation: Sequence[float] = (0.0, 0.0, 0.0),
    phases: Optional[Sequence[Any]] = None,
    record_tangent: bool = True,
    raise_on_abort: bool = True,
    kinematic_form: Union[str, int, None] = None,
    ncp: str = "fischer_burmeister",
    integrator: str = "default",
    *,
    backend: str | Callable | None = None,
    **params,
) -> SolverResults:
    """Solve a homogeneous loading path in memory.

    Parameters
    ----------
    blocks : Block, StepMeca or sequence of them
        The loading path. Bare steps are wrapped in a small-strain Block.
    umat_name : str, PythonUMAT or callable
        Constitutive model: either the name of a built-in model (five letters,
        e.g. 'ELISO', 'EPICP', 'MODUL', or a `_closed` name; a legacy name runs the modular engine,
        its `_closed` form the dedicated kernel when one exists) or a constitutive law written in Python
        (a :class:`simcoon.PythonUMAT` instance, or any callable with its
        ``integrate`` keyword signature). A Python law is registered under the
        ``PYEXT`` name for the duration of the call and integrated by the C++
        solver exactly like a built-in kernel.
    props : array-like, optional
        Material properties. Required for a built-in model; defaults to the
        ``props`` attribute of a Python law.
    nstatev : int, optional
        Number of internal state variables. Required for a built-in model;
        defaults to the ``nstatev`` attribute of a Python law.
    T_init : float
        Initial temperature.
    corate : str, int or None
        Former name of ``kinematic_form``: the same value under either name.
    kinematic_form : str, int or None
        Kinematic form of the finite-strain constitutive update, one value:

        - ``"total"``: the strain-space framework of Miehe, Apel and Lambrecht
          (2002); the law works on the material logarithmic strain ln U, a
          state function of F, and on the stress T dual to it. No rate is
          involved; log-strain box laws and hyperelastic laws built on F; no
          ``"logarithmic"`` nor ``"small_strain"`` control.
        - an objective rate (see CORATE_TYPES, name or code): the rate form
          with that rate; the law works on ln V (logarithmic rates) and the
          Kirchhoff stress tau.
        - ``"rate"``, or None (default): the rate form with 'logarithmic_R' —
          the exact polar rotation, whose frame increment DR = R1 R0^T makes
          the tangent transport exact even with rotated internal-variable
          history (the XBM 'logarithmic' rate keeps a small tangent residual
          there). Under the rate form MODUL requires log_R (the modular Hencky
          composition).
    tangent_mode : str or int
        Tangent operator handed to the global Newton: 'none' (the elastic
        operator), 'continuum' or 'algorithmic' (default), the consistent
        operator of the local integrator that ran (see ``integrator``).
    solver_type : int
        0 = classic Newton-Raphson (default), 1 = RNL (control_type 1 only).
    orientation : simcoon.Rotation, dict or sequence of 3 floats
        Orientation of the material frame: a ``Rotation``, or its Euler angles
        ``(psi, theta, phi)`` in degrees (see
        :func:`~simcoon.solver.micromechanics.as_rotation`); applied actively,
        material frame to global frame.
    phases : sequence, optional
        Sub-phases of a mean-field model (MIMTN, MISCN, MIHEN, MIPLN): the
        Ellipsoid / Layer objects of :mod:`simcoon.solver.micromechanics`, or the
        dicts they convert to. Leave it None for every single-phase model.
    record_tangent : bool
        Capture the tangent operator history ('TangentMatrix' or the coupled
        thermomechanical tangents).
    raise_on_abort : bool
        Raise a RuntimeError when the solver aborts early (status != 0)
        instead of returning the partial history. The solver aborts when the
        Newton loop does not converge at the minimal increment, or when the
        increment falls below ``Dn_mini`` with ``inforce=0``.
    ncp : str
        Complementarity function of the local return mapping:
        'fischer_burmeister' (default); 'min', the classic cutting-plane step
        on a single surface with a Fischer-Burmeister fallback: about half the
        local iterations for isotropic or linear (Prager) kinematic hardening,
        the same return to the local tolerance; 'active_set', the min step on
        every row, coupled surfaces solved together on their active set, the
        same fallback (it pays under the closest point on the
        transformation-dominated paths of the SMA laws). Read by the laws
        whose local solve takes it (the UMAT catalog lists them); the cutting
        plane refuses 'min' and 'active_set' for an Armstrong-Frederick back
        stress and for the SMA laws (its iterates integrate the back stress or
        the transformation strain), the closest point takes every function
        (one backward-Euler system, the same root). Any other law raises
        ValueError for a function other than the default. See the UMAT
        catalog.
    integrator : str, optional
        Local integrator of the laws with a return mapping: 'default', the
        law's own (closest point for the unified SMA laws SMADI, SMADC, SMAAI,
        SMAAC, SMRDI, SMRDC, SMRAI, SMRAC, cutting plane for every other law);
        'cutting_plane'; or 'closest_point', the backward-Euler closest-point
        projection, a different discrete update (EPCHA: 1 to 2 % apart on
        coarse increments) with its exact operator. The C++ solver and the
        dispatch resolve 'default' the same way. 'closest_point' is
        served by the modular engine (MODUL and
        the legacy names it serves, mechanical and thermomechanical), the
        dedicated EPICP_closed, EPCHA_closed, EPKCP_closed, EPJCK and the SMA
        kernels: any other law raises ValueError. Inside MODUL, a Tresca or
        Drucker row keeps the cutting plane.
    backend : callable or str, optional
        Evaluate the whole path with a callable or a named entry point in
        ``simcoon.solver_backends``. The callable takes the keyword arguments
        of ``simcoon._core.solver_run`` and returns the same history dict.
        The default uses the C++ solver without scanning installed packages.
    **params
        Numeric solver controls forwarded to the C++ loop: div_tnew_dt,
        mul_tnew_dt, miniter, maxiter, inforce, precision, precision_rel,
        lambda_solver (penalty stiffness of the strain-driven components).
        ``precision`` is the absolute tolerance on the norm of the global
        residual (default 1e-6). ``precision_rel > 0`` makes it
        ``max(precision, precision_rel * |tau|)``, ``|tau|`` the norm of the
        Kirchhoff stress (Voigt): a stress-scaled criterion, independent of the
        stress unit (1e-7 to 1e-8 is typical); 0, the default, keeps the
        absolute one.

    Returns
    -------
    SolverResults
        History of the converged increments (fedoo-style data layout).
    """
    if isinstance(blocks, (Block, StepMeca)):
        blocks = [blocks]
    blocks = [b if isinstance(b, Block) else Block(steps=[b]) for b in blocks]

    if isinstance(umat_name, MeanFieldScheme):   # a mean-field scheme carries its name and props
        umat_name, props = _scheme_pair(umat_name, props)
    if isinstance(umat_name, str):
        umat_name, props = _scheme_pair(umat_name, props)
        if props is None or nstatev is None:
            raise TypeError(
                "props and nstatev are required when umat_name is a built-in model name"
            )
        law_ctx = contextlib.nullcontext()
        _warn_at_start(umat_name, props, blocks)
    else:
        # Python law: served under PYEXT for the duration of the solve. The thermomechanical
        # dispatch (select_umat_T) has no PYEXT entry, so reject those blocks here with a clear
        # message instead of a C++ "Unknown umat name" from deep inside the solve.
        for b in blocks:
            if any(isinstance(st, StepThermomeca) for st in b.steps):
                raise TypeError(
                    "a constitutive law written in Python (PYEXT) cannot serve a thermomechanical "
                    "block: only the mechanical dispatch supports it. Use a built-in "
                    "thermomechanical UMAT name, or drive the coupling from Python."
                )
        if props is None:
            props = getattr(umat_name, "props", np.zeros(0))
        if nstatev is None:
            nstatev = getattr(umat_name, "nstatev", 0)
        law_ctx = registered(umat_name)
        umat_name = UMAT_NAME

    corate_type = kinematic_code(kinematic_form, corate)
    run_params = dict(params)
    # Migration message of 2.x, removed in 3.0 (CHANGELOG.md, "Planned for 3.0")
    if isinstance(tangent_mode, (str, int)) and tangent_mode in ("closest_point", 3):
        raise ValueError("tangent_mode 'closest_point' (3) is no longer a tangent choice: give "
                         "integrator='closest_point' with tangent_mode='algorithmic'")
    run_params["tangent_mode"] = as_code(tangent_mode, TANGENT_MODES, "tangent mode")
    if not isinstance(ncp, str) or ncp not in NCP_METHODS:
        raise ValueError(f"ncp must be one of {sorted(NCP_METHODS)}; got {ncp!r}")
    run_params["ncp"] = NCP_METHODS[ncp]
    if not isinstance(integrator, str) or integrator not in INTEGRATORS:
        raise ValueError(f"integrator must be one of {sorted(INTEGRATORS)}; got {integrator!r}")
    run_params["integrator"] = INTEGRATORS[integrator]

    blocks_py = []
    T_run = float(T_init)
    for b in blocks:
        blocks_py.append(b.to_dict(T_run))
        T_run = b.T_end(T_run)

    # Sub-phases of a mean-field model (MIMTN, MISCN, MIHEN, MIPLN): dataclasses are accepted
    # as readily as the dicts the binding reads.
    phases_py = None if phases is None else to_phase_dicts(phases)

    # Snapshot the expected schedule and finite-strain block flags before
    # backend execution so a backend cannot mutate blocks_py in place.
    finite_blocks = [bd["control_type"] > 1 for bd in blocks_py]
    schedule = _expected_schedule(blocks_py) if backend is not None else None
    run = resolve_solver_backend(backend)
    with law_ctx:
        raw = run(
            blocks=blocks_py,
            T_init=float(T_init),
            umat_name=umat_name,
            props=np.asarray(props, dtype=float).ravel(),
            nstatev=int(nstatev),
            orientation=euler_angles(orientation),
            solver_type=int(solver_type),
            corate_type=corate_type,
            params=run_params,
            record_tangent=bool(record_tangent),
            phases=phases_py,
        )
    if backend is not None:
        assert schedule is not None
        thermomechanical = any(
            isinstance(st, StepThermomeca) for b in blocks for st in b.steps
        )
        raw = _validate_solver_result(
            raw,
            schedule=schedule,
            nstatev=int(nstatev),
            record_tangent=bool(record_tangent),
            thermomechanical=thermomechanical,
        )
    res = SolverResults(raw, finite_blocks, corate_type)
    if raise_on_abort and res.status != 0:
        raise RuntimeError(
            f"the solver aborted early after {len(res)} recorded increments "
            "(status=1); pass raise_on_abort=False to inspect the partial history"
        )
    return res
