"""Metadata properties (props_label, statev_label, is_isotropic) on ModularMaterial."""

import pytest
import simcoon as sim
from simcoon import modular


def _covered_state_indices(statev_label: dict[str, int | slice]) -> list[int]:
    indices: list[int] = []
    for loc in statev_label.values():
        if isinstance(loc, slice):
            indices.extend(range(loc.start, loc.stop))
        else:
            indices.append(loc)
    return indices


@pytest.mark.parametrize(
    "elasticity, expected_isotropic, key_values",
    [
        (
            modular.IsotropicElasticity(210000.0, 0.3, alpha=1e-5),
            True,
            {"elasticity.C1": 210000.0, "elasticity.C2": 0.3, "elasticity.alpha": 1e-5},
        ),
        (
            modular.CubicElasticity(185000.0, 0.28, 39700.0, alpha=2e-5),
            False,
            {"elasticity.C3": 39700.0, "elasticity.alpha": 2e-5},
        ),
        (
            modular.TransverseIsotropicElasticity(
                140000.0, 10000.0, 0.3, 0.4, 5000.0, axis=1
            ),
            False,
            {"elasticity.EL": 140000.0, "elasticity.axis": 1.0},
        ),
        (
            modular.OrthotropicElasticity(
                100.0, 200.0, 300.0, 0.1, 0.2, 0.3, 40.0, 50.0, 60.0, alpha3=3e-5
            ),
            False,
            {"elasticity.C9": 60.0, "elasticity.alpha3": 3e-5},
        ),
        (
            modular.NeoHookeanElasticity(mu=0.5, kappa=1000.0, alpha=1e-4, omega=0.25),
            True,
            {
                "elasticity.mu": 0.5,
                "elasticity.kappa": 1000.0,
                "elasticity.alpha": 1e-4,
                "elasticity.omega": 0.25,
            },
        ),
        (
            modular.MooneyRivlinElasticity(C10=0.2, C01=0.1, kappa=500.0),
            True,
            {"elasticity.C10": 0.2, "elasticity.C01": 0.1, "elasticity.kappa": 500.0},
        ),
        (
            modular.YeohElasticity(C10=0.3, C20=-0.01, C30=0.0005, kappa=1000.0),
            True,
            {"elasticity.C30": 0.0005, "elasticity.kappa": 1000.0},
        ),
        (
            modular.IsiharaElasticity(C10=0.1, C20=0.02, C01=0.03, kappa=400.0),
            True,
            {"elasticity.C01": 0.03, "elasticity.kappa": 400.0},
        ),
        (
            modular.GentThomasElasticity(c1=0.28, c2=0.04, kappa=800.0),
            True,
            {"elasticity.c1": 0.28, "elasticity.c2": 0.04},
        ),
        (
            modular.SwansonElasticity(
                terms=((0.5, 0.1, 0.9, 0.6), (0.2, 0.05, 1.1, 0.8)), kappa=4000.0
            ),
            True,
            {
                "elasticity.n_terms": 2.0,
                "elasticity.kappa": 4000.0,
                "elasticity.A_0": 0.5,
                "elasticity.beta_1": 0.8,
            },
        ),
        (
            modular.HolzapfelElasticity(
                C10=0.0354,
                k1=0.0107,
                k2=7.48,
                kappa_d=0.1,
                fibres=sim.Rotation.from_euler(
                    "zxz", [[0.0, 0.0, 0.0], [0.0, 0.0, 90.0]], degrees=True
                ),
                kappa=1000.0,
            ),
            False,
            {
                "elasticity.C10": 0.0354,
                "elasticity.n_fibres": 2.0,
                "elasticity.a0_0_x": 1.0,
                "elasticity.kappa": 1000.0,
            },
        ),
    ],
)
def test_elasticity_props_labels_and_isotropy(
    elasticity, expected_isotropic, key_values
):
    mat = modular.ModularMaterial(elasticity=elasticity)
    labels = mat.props_label
    assert list(labels.values()) == list(range(mat.nprops))
    assert mat.statev_label == {"T_init": 0}
    assert mat.is_isotropic is expected_isotropic
    for key, expected in key_values.items():
        assert mat.props[labels[key]] == pytest.approx(expected)


def test_combined_mechanisms_including_johnson_cook_labels():
    jc_plasticity = modular.Plasticity(
        sigma_Y=250.0,
        yield_criterion=modular.DruckerYield(b=0.1, n=1.0),
        isotropic_hardening=modular.JohnsonCookHardening(
            B=400.0, n=0.3, C=0.02, pdot0=1.0, m=1.1, T_ref=293.15, T_melt=1500.0
        ),
        kinematic_hardening=modular.ChabocheHardening(
            terms=((1000.0, 10.0), (500.0, 5.0))
        ),
    )
    visco = modular.Viscoelasticity(terms=((30000.0, 0.3, 1e5, 5e4),))
    damage = modular.Damage(
        Y_0=1.0, Y_c=10.0, damage_type=modular.DamageType.WEIBULL, A=2.0, n=3.0
    )
    mat = modular.ModularMaterial(
        elasticity=modular.IsotropicElasticity(210000.0, 0.3),
        mechanisms=[jc_plasticity, visco, damage],
    )

    props_label = mat.props_label
    statev_label = mat.statev_label
    assert list(props_label.values()) == list(range(mat.nprops))
    assert _covered_state_indices(statev_label) == list(range(mat.nstatev))
    assert mat.is_isotropic

    assert mat.props[props_label["mechanism_0.isotropic_hardening.T_melt"]] == 1500.0
    assert statev_label["mechanism_0.p"] == 1
    assert statev_label["mechanism_0.EP"] == slice(2, 8)
    assert statev_label["mechanism_0.a_0"] == slice(8, 14)
    assert statev_label["mechanism_0.a_1"] == slice(14, 20)
    assert statev_label["mechanism_0.pdot"] == 20
    assert statev_label["mechanism_1.v_0"] == 21
    assert statev_label["mechanism_1.EV_0"] == slice(22, 28)
    assert statev_label["mechanism_2.D"] == 28
    assert statev_label["mechanism_2.Y_max"] == 29

    # Returned dicts must be defensive copies.
    props_label["mutated"] = -1
    statev_label["mutated"] = -1
    assert "mutated" not in mat.props_label
    assert "mutated" not in mat.statev_label


@pytest.mark.parametrize(
    "yield_criterion, expected",
    [
        (modular.VonMisesYield(), True),
        (modular.TrescaYield(), True),
        (modular.DruckerYield(b=0.1, n=1.0), True),
        (modular.HillYield(1, 1, 1, 1, 1, 1), False),
        (modular.DFAYield(1, 1, 1, 1, 1, 1, 0.5), False),
        (modular.AnisotropicYield(1, 1, 1, 0, 0, 0, 1, 1, 1), False),
    ],
)
def test_yield_criterion_isotropy_and_labels(yield_criterion, expected):
    mat = modular.ModularMaterial(
        elasticity=modular.IsotropicElasticity(210000.0, 0.3),
        mechanisms=[modular.Plasticity(300.0, yield_criterion=yield_criterion)],
    )
    assert mat.is_isotropic is expected
    assert list(mat.props_label.values()) == list(range(mat.nprops))
    assert _covered_state_indices(mat.statev_label) == list(range(mat.nstatev))


@pytest.mark.parametrize(
    "mechanism",
    [
        modular.Plasticity(
            200.0,
            isotropic_hardening=modular.NoIsotropicHardening(),
            kinematic_hardening=modular.NoKinematicHardening(),
        ),
        modular.Plasticity(
            200.0,
            isotropic_hardening=modular.LinearIsotropicHardening(H=1000.0),
            kinematic_hardening=modular.PragerHardening(C=500.0),
        ),
        modular.Plasticity(
            200.0,
            isotropic_hardening=modular.PowerLawHardening(k=400.0, m=0.5),
            kinematic_hardening=modular.ArmstrongFrederickHardening(C=1000.0, D=20.0),
        ),
        modular.Plasticity(
            200.0,
            isotropic_hardening=modular.CombinedVoceHardening(
                terms=((100.0, 10.0), (50.0, 2.0))
            ),
        ),
        modular.Damage(Y_0=1.0, Y_c=10.0, damage_type=modular.DamageType.LINEAR),
        modular.Damage(
            Y_0=1.0, Y_c=10.0, damage_type=modular.DamageType.EXPONENTIAL, A=2.0
        ),
        modular.Damage(
            Y_0=1.0, Y_c=10.0, damage_type=modular.DamageType.POWER_LAW, n=3.0
        ),
    ],
)
def test_all_hardening_and_damage_variants_match_layout(mechanism):
    mat = modular.ModularMaterial(
        elasticity=modular.IsotropicElasticity(210000.0, 0.3),
        mechanisms=[mechanism],
    )
    assert list(mat.props_label.values()) == list(range(mat.nprops))
    assert _covered_state_indices(mat.statev_label) == list(range(mat.nstatev))

