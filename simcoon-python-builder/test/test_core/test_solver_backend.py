"""An external solver gets one complete path and returns the usual history."""

from importlib import metadata

import numpy as np
import pytest
import simcoon as sim
from simcoon.solver import StepMeca, solve


def run(**kwargs):
    steps = [
        StepMeca("strain", value=[target] + [0.0] * 5, ninc=2)
        for target in (0.001, 0.0)
    ]
    return solve(steps, "ELISO", [70000.0, 0.3, 0.0], 1, **kwargs)


def test_callable_receives_whole_path_once(monkeypatch):
    def unexpected(**kwargs):
        pytest.fail("native and explicit backends should not scan packages")

    monkeypatch.setattr(metadata, "entry_points", unexpected)
    reference = run()
    calls = []

    def external(**problem):
        calls.append(problem)
        return sim._core.solver_run(**problem)

    result = run(backend=external, precision=1e-8, record_tangent=False)
    (request,) = calls
    assert len(request["blocks"]) == 2
    assert request["params"]["precision"] == 1e-8
    assert "TangentMatrix" not in result.field_data
    np.testing.assert_array_equal(result["Stress"], reference["Stress"])
    np.testing.assert_array_equal(result["Time"], reference["Time"])


def test_named_solver_and_abort_policy(monkeypatch):
    def discover(*, group, name):
        assert (group, name) == ("simcoon.solver_backends", "example")
        return [metadata.EntryPoint(name, "simcoon._core:solver_run", group)]

    monkeypatch.setattr(metadata, "entry_points", discover)
    assert len(run(backend="Example")) == 4

    def aborted(**problem):
        problem["blocks"] = problem["blocks"][:1]
        return dict(sim._core.solver_run(**problem), status=1)

    with pytest.raises(RuntimeError, match="aborted early"):
        run(backend=aborted)
    partial = run(backend=aborted, raise_on_abort=False)
    assert partial.status == 1 and len(partial) == 2


def test_backend_errors_never_retry_on_cpu(monkeypatch):
    monkeypatch.setattr(metadata, "entry_points", lambda **kw: [])
    with pytest.raises(NameError, match="missing"):
        run(backend="missing")
    entry = metadata.EntryPoint("duplicate", "numpy:sum", "simcoon.solver_backends")
    monkeypatch.setattr(metadata, "entry_points", lambda **kw: [entry, entry])
    with pytest.raises(ValueError, match="Multiple providers"):
        run(backend="duplicate")
    with pytest.raises(TypeError, match="callable"):
        run(backend=1)
    with pytest.raises(TypeError, match="status"):
        run(backend=lambda **kw: {})


@pytest.mark.parametrize(
    "corrupt, error, match",
    [
        (lambda raw: {**raw, "status": 0.5}, TypeError, "integer"),
        (lambda raw: {**raw, "status": True}, TypeError, "integer"),
        (lambda raw: {**raw, "status": 2}, ValueError, "0 or 1"),
        (lambda raw: {**raw, "sv_type": 2}, ValueError, "sv_type"),
        (lambda raw: {k: v for k, v in raw.items() if k != "sigma"}, ValueError, "sigma"),
        (lambda raw: {**raw, "sigma": raw["sigma"][:-1]}, ValueError, "sigma"),
        (lambda raw: {**raw, "Wm": raw["Wm"][:, :3]}, ValueError, "Wm"),
        (lambda raw: {**raw, "statev": np.zeros((len(raw["time"]), 2))}, ValueError, "statev"),
        (lambda raw: {k: v for k, v in raw.items() if k != "Lt"}, ValueError, "Lt"),
        (
            lambda raw: {
                k: (v[:1] if isinstance(v, np.ndarray) else v) for k, v in raw.items()
            },
            ValueError,
            "expected 4",
        ),
        (
            lambda raw: {**raw, "sigma": np.full_like(raw["sigma"], np.nan)},
            ValueError,
            "non-finite",
        ),
        (
            lambda raw: {**raw, "sigma": raw["sigma"].astype(np.complex128)},
            TypeError,
            "dtype",
        ),
        (lambda raw: {**raw, "sigma": raw["sigma"].tolist()}, TypeError, "ndarray"),
        (
            lambda raw: {**raw, "block": raw["block"].astype(float) + 0.5},
            TypeError,
            "dtype",
        ),
        (
            lambda raw: {**raw, "block": np.full_like(raw["block"], -1)},
            ValueError,
            "block",
        ),
        (
            lambda raw: {**raw, "block": np.full_like(raw["block"], 99)},
            ValueError,
            "block",
        ),
        (
            lambda raw: {**raw, "inc": np.zeros_like(raw["inc"])},
            ValueError,
            "inc",
        ),
        (
            lambda raw: {**raw, "inc": np.full_like(raw["inc"], 999)},
            ValueError,
            "inc",
        ),
    ],
)
def test_malformed_backend_histories_are_rejected(corrupt, error, match):
    def bad(**problem):
        return corrupt(sim._core.solver_run(**problem))

    with pytest.raises(error, match=match):
        run(backend=bad, record_tangent=True)


def test_mutating_blocks_in_place_cannot_shorten_expected_history():
    def truncate_in_place(**problem):
        problem["blocks"].pop()
        return sim._core.solver_run(**problem)

    with pytest.raises(ValueError, match="expected 4"):
        run(backend=truncate_in_place)


def test_zero_increment_abort_from_native_backend_is_preserved():
    class AlwaysCut(sim.PythonUMAT):
        nstatev = 1

        def __init__(self):
            self.L = sim.L_iso([70000.0, 0.3], "Enu")

        def integrate(self, *, DEtot, sigma, statev, Wm, **kw):
            if np.any(DEtot):
                raise sim.StepCut()
            return sigma, self.L, statev, Wm

    step = StepMeca("strain", value=[0.01, 0, 0, 0, 0, 0], ninc=5, Dn_mini=1e-2)
    res = solve(
        step,
        AlwaysCut(),
        inforce=0,
        raise_on_abort=False,
        backend=lambda **kw: sim._core.solver_run(**kw),
    )
    assert res.status == 1
    assert len(res) == 0
    assert res["Stress"].shape == (6, 0)
    assert res["Statev"].shape == (1, 0)
    assert res["TangentMatrix"].shape == (6, 6, 0)

    with pytest.raises(RuntimeError, match="aborted early"):
        solve(
            step,
            AlwaysCut(),
            inforce=0,
            backend=lambda **kw: sim._core.solver_run(**kw),
        )


def test_thermomechanical_backend_propagates_sv_type_and_validates_tangent_group():
    from simcoon.solver import StepThermomeca

    step = StepThermomeca(
        control="strain",
        value=[0.001, 0.0, 0.0, 0.0, 0.0, 0.0],
        thermal_control="temperature",
        T_final=303.15,
        ninc=2,
    )
    props = [7800.0, 500.0, 210000.0, 0.3, 1e-5]

    def drop_sv_type(**problem):
        raw = sim._core.solver_run(**problem)
        raw.pop("sv_type")
        return raw

    res = solve(step, "ELISO", props, 1, backend=drop_sv_type, record_tangent=True)
    assert res.sv_type == 2
    assert "Q" in res.scalar_data
    assert "Wt" in res.field_data
    assert "dSdE" in res.field_data

    def partial_coupled(**problem):
        raw = sim._core.solver_run(**{**problem, "record_tangent": True})
        raw.pop("drdT")
        return raw

    with pytest.raises(ValueError, match="drdT"):
        solve(step, "ELISO", props, 1, backend=partial_coupled, record_tangent=False)

    def missing_dsde(**problem):
        raw = sim._core.solver_run(**{**problem, "record_tangent": True})
        raw.pop("dSdE")
        return raw

    with pytest.raises(ValueError, match="dSdE"):
        solve(step, "ELISO", props, 1, backend=missing_dsde, record_tangent=False)

    def smuggle_lt(**problem):
        raw = sim._core.solver_run(**problem)
        raw["Lt"] = np.full((len(raw["time"]), 36), np.nan)
        return raw

    with pytest.raises(ValueError, match="Lt"):
        solve(step, "ELISO", props, 1, backend=smuggle_lt, record_tangent=False)


def test_aborted_partial_history_with_consistent_rows_is_accepted():
    def partial_abort(**problem):
        raw = sim._core.solver_run(**problem)
        keep = 1
        trimmed = {
            k: (v[:keep] if isinstance(v, np.ndarray) else v)
            for k, v in raw.items()
        }
        trimmed["status"] = 1
        return trimmed

    res = run(backend=partial_abort, raise_on_abort=False, record_tangent=False)
    assert res.status == 1
    assert len(res) == 1
    assert res["Stress"].shape == (6, 1)


def test_python_law_restored_after_backend_error():
    def failed(**problem):
        assert problem["umat_name"] == "PYEXT"
        assert sim.pyumat.current() is law
        raise RuntimeError("device error")

    def law(**kwargs):
        pytest.fail("no point callback expected")

    before = sim.pyumat.current()
    with pytest.raises(RuntimeError, match="device error"):
        solve(StepMeca("strain", value=[0.0] * 6), law, backend=failed)
    assert sim.pyumat.current() is before


def test_masked_arrays_with_hidden_nans_are_rejected_and_archive_stays_finite(tmp_path):
    from simcoon.solver.results import SolverResults

    for field in ("sigma", "time", "Lt", "block"):

        def masked_backend(_field=field, **problem):
            raw = sim._core.solver_run(**problem)
            arr = raw[_field].copy()
            mask = np.zeros(arr.shape, dtype=bool)
            if _field == "block":
                arr[0] = 999
                mask[0] = True
            else:
                arr.reshape(-1)[0] = np.nan
                mask.reshape(-1)[0] = True
            raw[_field] = np.ma.MaskedArray(arr, mask=mask)
            return raw

        with pytest.raises(TypeError, match=field):
            run(backend=masked_backend, record_tangent=True)

    # A valid backend history saves and reloads with strictly finite values.
    res = run(backend=lambda **problem: sim._core.solver_run(**problem), record_tangent=True)
    archive = tmp_path / "valid_history.npz"
    res.save(str(archive))
    loaded = SolverResults.load(str(archive))
    assert np.isfinite(loaded["Time"]).all()
    assert np.isfinite(loaded["Stress"]).all()
    assert np.isfinite(loaded["TangentMatrix"]).all()


def test_finite_strain_singular_or_inverted_F1_rejected_and_valid_archive_finite(tmp_path):
    from simcoon.solver import Block
    from simcoon.solver.results import SolverResults

    props = [210000.0, 0.3, 0.0]
    block = Block(
        [StepMeca("strain", value=[0.1, 0.0, 0.0, 0.0, 0.0, 0.0], ninc=2)],
        control_type="green_lagrange",
    )

    for bad_F, dtype in (
        (np.zeros((3, 3)), np.float64),
        (np.diag([-1.0, 1.0, 1.0]), np.float64),
        (np.diag([1e-7, 1.0, 1.0]), np.float64),
        (np.diag([1e-6, 1.0, 1.0]), np.float64),
        (np.diag([1e-200, 1e-200, 1e200]), np.float64),
        (np.array([[1.0, 0.1, 0.0], [0.0, 1e-7, 0.0], [0.0, 0.0, 1.0]]), np.float32),
        (
            np.array([[1000.0, -2e-6, 0.0], [1000.0, 2e-6, 0.0], [0.0, 0.0, 1.0]]),
            np.float64,
        ),
        (
            np.array([[-78.0, 44.0, 0.0], [0.0, 107.0, -119.0], [-78.0, 151.0, -119.0]]),
            np.float64,
        ),
    ):

        def corrupt_F1(_bad=bad_F, _dtype=dtype, **problem):
            raw = sim._core.solver_run(**problem)
            raw["F1"] = raw["F1"].astype(_dtype, copy=True)
            raw["F1"][0] = _bad.astype(_dtype).ravel()
            return raw

        with pytest.raises(ValueError, match="F1|conversion|non-finite"):
            solve(
                [block],
                "ELISO",
                props,
                1,
                kinematic_form="total",
                backend=corrupt_F1,
            )

    # Identity F with extreme shear stress overflowing Kirchoff2LogStressU must fail.
    def overflow_tau(**problem):
        raw = sim._core.solver_run(**problem)
        raw["F1"] = raw["F1"].copy()
        raw["F1"][0] = np.eye(3).ravel()
        raw["tau"] = raw["tau"].copy()
        raw["tau"][0, 3] = 1e308
        return raw

    with pytest.raises(ValueError, match="non-finite|conversion"):
        solve(
            [block],
            "ELISO",
            props,
            1,
            kinematic_form="total",
            backend=overflow_tau,
        )

    # A valid finite-strain backend history saves and reloads without NaNs in derived fields.
    ref = solve([block], "ELISO", props, 1, kinematic_form="total")
    res = solve(
        [block],
        "ELISO",
        props,
        1,
        kinematic_form="total",
        backend=lambda **problem: sim._core.solver_run(**problem),
    )
    archive = tmp_path / "finite_history.npz"
    res.save(str(archive))
    loaded = SolverResults.load(str(archive))
    for field in ("LogStrain", "LogStrainU", "LogStressU"):
        assert np.isfinite(loaded[field]).all()
        np.testing.assert_allclose(loaded[field], ref[field], rtol=1e-12, atol=1e-12)


def test_reversed_tabular_timestamps_are_rejected():
    for t0, t1 in ((0.25, 1.0), (1.0, 1.000005)):
        tab = np.array(
            [
                [t0, 0.0005, 0.0, 0.0, 0.0, 0.0, 0.0],
                [t1, 0.001, 0.0, 0.0, 0.0, 0.0, 0.0],
            ]
        )
        step = StepMeca("strain", mode="tabular", tabular=tab)

        def reverse_time(**problem):
            raw = sim._core.solver_run(**problem)
            raw["time"] = raw["time"][::-1].copy()
            return raw

        with pytest.raises(ValueError, match="time"):
            solve(step, "ELISO", [70000.0, 0.3, 0.0], 1, backend=reverse_time)


def test_sinusoidal_kinematic_F_and_gradU_schedules_match_native():
    from simcoon.solver import Block, StepThermomeca

    F_target = [1.05, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    gradU_target = [0.05, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    for control_type, target in (("F", F_target), ("gradU", gradU_target)):
        meca_block = Block(
            [StepMeca("F", value=target, time=1.0, ninc=3, mode="sinusoidal")],
            control_type=control_type,
        )
        ref_m = solve([meca_block], "ELISO", [70000.0, 0.3, 0.0], 1)
        got_m = solve(
            [meca_block],
            "ELISO",
            [70000.0, 0.3, 0.0],
            1,
            backend=lambda **problem: sim._core.solver_run(**problem),
        )
        np.testing.assert_allclose(got_m["Time"], [0.25, 0.75, 1.0], atol=1e-14)
        np.testing.assert_allclose(got_m["Time"], ref_m["Time"], atol=1e-14)
        np.testing.assert_allclose(got_m["Stress"], ref_m["Stress"], atol=1e-12)

        thermo_block = Block(
            [
                StepThermomeca(
                    "F",
                    value=target,
                    time=1.0,
                    ninc=3,
                    mode="sinusoidal",
                    thermal_control="temperature",
                    T_final=303.15,
                )
            ],
            control_type=control_type,
        )
        tprops = [7800.0, 500.0, 210000.0, 0.3, 1e-5]
        ref_t = solve([thermo_block], "ELISO", tprops, 1)
        got_t = solve(
            [thermo_block],
            "ELISO",
            tprops,
            1,
            backend=lambda **problem: sim._core.solver_run(**problem),
        )
        np.testing.assert_allclose(got_t["Time"], [0.25, 0.75, 1.0], atol=1e-14)
        np.testing.assert_allclose(got_t["Time"], ref_t["Time"], atol=1e-14)
        np.testing.assert_allclose(got_t["Stress"], ref_t["Stress"], atol=1e-12)


def test_sinusoidal_step_boundary_and_local_time_tolerance():
    from simcoon.solver import Block

    F_target = [1.05, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]
    F_tab = np.array([[1.0, 1.05, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]])

    # 1) Sinusoidal F step (ninc=2, time=1.0) followed by a tabular step at t=1.0
    # must accept the exact native [..., 1.0, 1.0] history without rejecting on
    # cumsum rounding (0.9999999999999999 vs 1.0).
    blk_two = Block(
        [
            StepMeca("F", value=F_target, time=1.0, ninc=2, mode="sinusoidal"),
            StepMeca("F", mode="tabular", tabular=F_tab),
        ],
        control_type="F",
    )
    ref_two = solve([blk_two], "ELISO", [70000.0, 0.3, 0.0], 1)
    got_two = solve(
        [blk_two],
        "ELISO",
        [70000.0, 0.3, 0.0],
        1,
        backend=lambda **problem: sim._core.solver_run(**problem),
    )
    np.testing.assert_allclose(got_two["Time"], [0.5, 1.0, 1.0], atol=1e-14)
    np.testing.assert_allclose(got_two["Stress"], ref_two["Stress"], atol=1e-12)

    # 2) Sinusoidal F step (ninc=12, time=1.0) followed by a tabular step at t=1.0:
    # a corrupted backward step [..., 1.0, 0.999995] must be rejected regardless of
    # cumsum rounding (1.0000000000000002 vs 1.0).
    blk_twelve = Block(
        [
            StepMeca("F", value=F_target, time=1.0, ninc=12, mode="sinusoidal"),
            StepMeca("F", mode="tabular", tabular=F_tab),
        ],
        control_type="F",
    )

    def corrupted_boundary(**problem):
        raw = sim._core.solver_run(
            **{
                **problem,
                "blocks": [
                    {
                        **problem["blocks"][0],
                        "steps": [
                            problem["blocks"][0]["steps"][0],
                            {
                                **problem["blocks"][0]["steps"][1],
                                "tab_data": np.array(
                                    [[1.000001, 1.05, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]]
                                ),
                            },
                        ],
                    }
                ],
            }
        )
        t = raw["time"].copy()
        t[-2] = 1.0
        t[-1] = 0.999995
        raw["time"] = t
        return raw

    with pytest.raises(ValueError, match="chronological"):
        solve([blk_twelve], "ELISO", [70000.0, 0.3, 0.0], 1, backend=corrupted_boundary)

    # 3) Mixed-duration tabular path [1e-6, 1e6]: global max time must not hide a
    # 1000x error in the early 1e-6 increment.
    mixed_tab = np.array([[1e-6, 0.001, 0.0, 0.0, 0.0, 0.0, 0.0], [1e6, 0.002, 0.0, 0.0, 0.0, 0.0, 0.0]])
    mixed_step = StepMeca(["E", "S", "S", "S", "S", "S"], mode="tabular", tabular=mixed_tab)

    ref_mixed = solve(mixed_step, "ELISO", [70000.0, 0.3, 0.0], 1)
    got_mixed = solve(
        mixed_step,
        "ELISO",
        [70000.0, 0.3, 0.0],
        1,
        backend=lambda **problem: sim._core.solver_run(**problem),
    )
    np.testing.assert_allclose(got_mixed["Time"], ref_mixed["Time"], atol=1e-18)

    def bad_early_time(**problem):
        raw = sim._core.solver_run(**problem)
        t = raw["time"].copy()
        t[0] = 1e-9
        raw["time"] = t
        return raw

    with pytest.raises(ValueError, match="schedule"):
        solve(mixed_step, "ELISO", [70000.0, 0.3, 0.0], 1, backend=bad_early_time)

    # 4) Multi-step accumulated rounding (0.7 + 0.1 vs 0.7 + 0.05 + 0.05 = 0.8)
    # followed by a tabular step at t=0.8 must accept exact native histories for
    # both linear and sinusoidal loading under strain and F control.
    strain_tab = np.array([[0.8, 0.002, 0.0, 0.0, 0.0, 0.0, 0.0]])
    f_tab_08 = np.array([[0.8, 1.05, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0]])
    for mode in ("linear", "sinusoidal"):
        blk_strain = Block(
            [
                StepMeca(["E", "S", "S", "S", "S", "S"], value=[0.001, 0, 0, 0, 0, 0], time=0.7, ninc=1, mode=mode),
                StepMeca(["E", "S", "S", "S", "S", "S"], value=[0.002, 0, 0, 0, 0, 0], time=0.1, ninc=2, mode=mode),
                StepMeca(["E", "S", "S", "S", "S", "S"], mode="tabular", tabular=strain_tab),
            ],
            control_type="small_strain",
        )
        got_s = solve(
            [blk_strain],
            "ELISO",
            [70000.0, 0.3, 0.0],
            1,
            backend=lambda **problem: sim._core.solver_run(**problem),
        )
        np.testing.assert_allclose(got_s["Time"], [0.7, 0.75, 0.8, 0.8], atol=1e-14)

        blk_f = Block(
            [
                StepMeca("F", value=F_target, time=0.7, ninc=1, mode=mode),
                StepMeca("F", value=F_target, time=0.1, ninc=2, mode=mode),
                StepMeca("F", mode="tabular", tabular=f_tab_08),
            ],
            control_type="F",
        )
        got_f = solve(
            [blk_f],
            "ELISO",
            [70000.0, 0.3, 0.0],
            1,
            backend=lambda **problem: sim._core.solver_run(**problem),
        )
        np.testing.assert_allclose(got_f["Time"], [0.7, 0.75, 0.8, 0.8], atol=1e-14)

    # 5) Negative initial tabular timestamp is rejected even if echoed by a backend.
    neg_tab = np.array([[-0.2, 0.001, 0.0, 0.0, 0.0, 0.0, 0.0]])
    neg_step = StepMeca(["E", "S", "S", "S", "S", "S"], mode="tabular", tabular=neg_tab)

    def echo_negative(**problem):
        raw = sim._core.solver_run(
            **{
                **problem,
                "blocks": [
                    {
                        **problem["blocks"][0],
                        "steps": [
                            {
                                **problem["blocks"][0]["steps"][0],
                                "tab_data": np.array([[0.2, 0.001, 0.0, 0.0, 0.0, 0.0, 0.0]]),
                            }
                        ],
                    }
                ],
            }
        )
        raw["time"] = np.array([-0.2], dtype=np.float64)
        return raw

    with pytest.raises(ValueError, match="chronological"):
        solve(neg_step, "ELISO", [70000.0, 0.3, 0.0], 1, backend=echo_negative)

    # 6) Reversed int64 timestamps that collapse to equal float64 values are rejected.
    big_t = float(9007199254740992)
    big_tab = np.array(
        [
            [big_t, 0.001, 0.0, 0.0, 0.0, 0.0, 0.0],
            [big_t, 0.002, 0.0, 0.0, 0.0, 0.0, 0.0],
        ]
    )
    big_step = StepMeca(["E", "S", "S", "S", "S", "S"], mode="tabular", tabular=big_tab)

    def reversed_int64_time(**problem):
        raw = sim._core.solver_run(**problem)
        raw["time"] = np.array([9007199254740993, 9007199254740992], dtype=np.int64)
        return raw

    with pytest.raises(ValueError, match="chronological"):
        solve(big_step, "ELISO", [70000.0, 0.3, 0.0], 1, backend=reversed_int64_time)

    # 7) Distinct consecutive tabular timestamps (even closely spaced in ULPs)
    # must never collapse to equal timestamps in the returned history.
    for t0, t1 in ((1e12, 1e12 + 0.5), (1.0, 1.0 + 5e-13)):
        close_tab = np.array(
            [
                [t0, 0.001, 0.0, 0.0, 0.0, 0.0, 0.0],
                [t1, 0.002, 0.0, 0.0, 0.0, 0.0, 0.0],
            ]
        )
        close_step = StepMeca(
            ["E", "S", "S", "S", "S", "S"], mode="tabular", tabular=close_tab
        )
        ref_close = solve(close_step, "ELISO", [70000.0, 0.3, 0.0], 1)
        got_close = solve(
            close_step,
            "ELISO",
            [70000.0, 0.3, 0.0],
            1,
            backend=lambda **problem: sim._core.solver_run(**problem),
        )
        np.testing.assert_array_equal(got_close["Time"], ref_close["Time"])

        def collapse_time(**problem):
            raw = sim._core.solver_run(**problem)
            t = raw["time"].copy()
            t[1] = t[0]
            raw["time"] = t
            return raw

        with pytest.raises(ValueError, match="chronological"):
            solve(close_step, "ELISO", [70000.0, 0.3, 0.0], 1, backend=collapse_time)


def test_native_accumulation_and_distinct_tabular_boundary():
    from simcoon.solver import Block

    def path(duration, count, start):
        controls = ["E", "S", "S", "S", "S", "S"]
        ramp = StepMeca(
            controls, value=[0.001, 0, 0, 0, 0, 0], time=duration, ninc=count
        )
        table = np.array([[start, 0.002, 0.0, 0.0, 0.0, 0.0, 0.0]])
        hold = StepMeca(controls, mode="tabular", tabular=table)
        return [Block([ramp, hold], control_type="small_strain")]

    props = [70000.0, 0.3, 0.0]
    endpoint = np.cumsum(np.full(500, 0.1))[-1]
    blocks = path(50.0, 500, endpoint)
    reference = solve(blocks, "ELISO", props, 1)
    result = solve(blocks, "ELISO", props, 1, backend=sim._core.solver_run)
    np.testing.assert_array_equal(result["Time"], reference["Time"])
    np.testing.assert_array_equal(result["Time"][-2:], [endpoint, endpoint])

    def collapse_boundary(**problem):
        raw = sim._core.solver_run(**problem)
        raw["time"] = np.ones(2)
        return raw

    for offset in (1, 16):
        blocks = path(1.0, 1, 1.0 + offset * np.spacing(1.0))
        with pytest.raises(ValueError, match="chronological"):
            solve(blocks, "ELISO", props, 1, backend=collapse_boundary)


@pytest.mark.parametrize("mode, duration, count", [("linear", 0.1, 5), ("sinusoidal", 1.0, 8)])
def test_geodesic_tabular_boundary_matches_native(mode, duration, count):
    from simcoon.solver import Block

    target = [1.05, 0, 0, 0, 1, 0, 0, 0, 1]
    props = [70000.0, 0.3, 0.0]
    ramp = StepMeca("F", value=target, time=duration, ninc=count, mode=mode)
    ref = solve([Block([ramp], control_type="F")], "ELISO", props, 1)
    end = ref["Time"][-1]
    hold = StepMeca("F", mode="tabular", tabular=np.array([[end, *target]]))
    blocks = [Block([ramp, hold], control_type="F")]
    result = solve(blocks, "ELISO", props, 1, backend=sim._core.solver_run)
    np.testing.assert_array_equal(result["Time"][-2:], [end, end])
