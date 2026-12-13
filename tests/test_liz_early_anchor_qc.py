"""Strong complete LIZ cores must not fail only on early-anchor heuristics."""
from types import SimpleNamespace

import numpy as np
import pytest
from scipy.interpolate import PchipInterpolator

from core.analysis import _legacy as analysis
from core.rust_bridge import _legacy as bridge
from fraggler.ladders import LADDERS


def make_liz(*, first_height=4500.0, second_height=4500.0, first_shift=0, weak_core=False, shifted_core=False):
    sizes = LADDERS["LIZ500_250"]["sizes"].astype(float)
    scans = np.rint(1400.0 + (sizes - 35.0) * 5.5).astype(int)
    scans[0] += first_shift
    if shifted_core:
        scans[9] += 85
    x = np.arange(4600)
    trace = np.zeros(x.size)
    for i, scan in enumerate(scans):
        height = first_height if i == 0 else 4500.0
        if i == 1:
            height = second_height
        if weak_core and i == 9:
            height = 100.0
        trace += height * np.exp(-0.5 * ((x - scan) / 2.0) ** 2)
    fsa = SimpleNamespace(
        file_name="synthetic-liz.fsa", ladder="LIZ500_250", analysis_id="clonality",
        ladder_fit_profile="clonality_liz500", size_standard=trace, sample_data=trace,
        ladder_steps=sizes.copy(), expected_ladder_steps=sizes.copy(),
        min_size_standard_height=300.0,
        rust_ladder_review_assessment={"suggested_review": False, "reason_codes": []},
    )
    return fsa, scans.tolist(), sizes.tolist()


@pytest.mark.parametrize("kwargs", [{"first_height": 1100.0}, {"first_shift": -23}])
def test_strong_complete_liz_core_waives_relative_early_height_and_fixed_scan_gap(kwargs):
    fsa, scans, sizes = make_liz(**kwargs)
    ok, reason = bridge._validate_rust_anchor_selection(fsa, scans, sizes)
    assert ok, reason


@pytest.mark.parametrize("kwargs", [
    {"first_height": 1100.0, "weak_core": True},
    {"first_height": 1100.0, "shifted_core": True},
    {"first_height": 20.0},
    {"first_shift": -100},
    {"first_shift": -23, "second_height": 20.0},
])
def test_waiver_does_not_accept_missing_signal_or_bad_core(kwargs):
    fsa, scans, sizes = make_liz(**kwargs)
    assert not bridge._validate_rust_anchor_selection(fsa, scans, sizes)[0]


def test_waiver_requires_every_expected_core_anchor():
    fsa, scans, sizes = make_liz(first_height=1100.0)
    del scans[8]
    del sizes[8]
    assert not bridge._validate_rust_anchor_selection(fsa, scans, sizes)[0]


@pytest.mark.parametrize("weak_edge", [False, True])
def test_accepted_early_waiver_preserves_native_mapping_and_sample_window(weak_edge):
    fsa, scans, sizes = make_liz(first_height=800.0, first_shift=0 if weak_edge else -23)
    if weak_edge:
        weaken_peak(fsa, scans, sizes, 75, 150)
        weaken_peak(fsa, scans, sizes, 490, 150)
    tangents = PchipInterpolator(scans, sizes).derivative()(scans).tolist()
    result = {
        "ladder": "LIZ500_250",
        "ladder_review_assessment": {"suggested_review": False, "reason_codes": [], "selected_strong_baseline_anchor_count": 0},
        "ladder_fit_preview": {
            "best_scan_indices": scans,
            "sizing_model": {"strategy": "willros_monotone_spline", "coefficients": tangents,
                             "predicted_ladder_basepairs": sizes},
        },
    }
    hydrated = bridge._apply_rust_result_to_fsa(fsa, result)
    assert hydrated is not None
    qc = analysis.compute_ladder_qc_metrics(hydrated)
    analysis._finalize_auto_fit_metadata(hydrated)
    analysis._annotate_fit_qc_review(hydrated, qc)
    assert hydrated.ladder_qc_status == "ok"
    assert not hydrated.ladder_review_required
    assert ("100-400" in hydrated.ladder_fit_note) == weak_edge
    if weak_edge:
        data = hydrated.sample_data_with_basepairs
        window = data[data.basepairs.between(100, 400)]
        assert len(window) > 1500
        np.testing.assert_allclose(window.basepairs, 35 + (window.time - 1400) / 5.5, atol=0.2)
    np.testing.assert_array_equal(hydrated.best_size_standard, scans)
    np.testing.assert_array_equal(hydrated.ladder_steps, sizes)
    # TCRgB starts at 60 bp, so removing all sizing below 75 is not acceptable.
    assert (hydrated.sample_data_with_basepairs.basepairs < 60).any()


def weaken_peak(fsa, scans, sizes, bp, height):
    center = scans[sizes.index(bp)]
    fsa.size_standard[center - 20:center + 21] *= height / 4500.0


@pytest.mark.parametrize("bp", [75, 450, 490, 500])
def test_clonality_liz_can_use_weak_edge_with_supported_main_range(bp):
    fsa, scans, sizes = make_liz(first_height=800)
    weaken_peak(fsa, scans, sizes, bp, 150)
    ok, reason = bridge._validate_rust_anchor_selection(fsa, scans, sizes)
    assert ok, reason
    assert "100-400" in reason


@pytest.mark.parametrize("bp", [100, 139, 150, 160, 200, 250, 300, 340, 350, 400])
def test_weak_main_range_never_qualifies_for_new_waiver(bp):
    fsa, scans, sizes = make_liz(first_height=800)
    weaken_peak(fsa, scans, sizes, 75, 150)
    weaken_peak(fsa, scans, sizes, bp, 200)
    assert not bridge._validate_rust_anchor_selection(fsa, scans, sizes)[0]


@pytest.mark.parametrize("bp", [35, 50, 75, 100, 250, 400, 500])
def test_real_but_misplaced_peak_blocks_new_waiver(bp):
    fsa, scans, sizes = make_liz(first_height=800)
    weaken_peak(fsa, scans, sizes, 75, 150)
    i = sizes.index(bp)
    center = scans[i]
    signal = fsa.size_standard[center - 15:center + 16].copy()
    fsa.size_standard[center - 15:center + 16] = 0
    scans[i] += 24
    fsa.size_standard[scans[i] - 15:scans[i] + 16] = signal
    assert not bridge._validate_rust_anchor_selection(fsa, scans, sizes)[0]


@pytest.mark.parametrize("change", [
    {"analysis_id": "flt3"}, {"ladder_fit_profile": "general"},
    {"rust_ladder_review_assessment": None},
    {"rust_ladder_review_assessment": {"suggested_review": True, "reason_codes": []}},
    {"rust_ladder_review_assessment": {"suggested_review": False, "reason_codes": ["poor_fit"]}},
    {"rust_selected_strong_baseline_anchor_count": 1},
])
def test_new_waiver_is_limited_to_clean_clonality_liz_results(change):
    fsa, scans, sizes = make_liz(first_height=800)
    weaken_peak(fsa, scans, sizes, 75, 150)
    vars(fsa).update(change)
    assert not bridge._validate_rust_anchor_selection(fsa, scans, sizes)[0]


def test_curved_liz_with_noise_and_long_first_gap():
    fsa, _, sizes = make_liz()
    # Invert a quadratic sizing curve so the first gap exceeds 95 scans.
    offsets = np.asarray(sizes) - 35
    scans = 1400 + np.rint(2 * offsets / (0.15 + np.sqrt(0.15**2 + 4e-5 * offsets))).astype(int)
    assert scans[1] - scans[0] > 95
    x = np.arange(5000)
    trace = np.random.default_rng(22).normal(40, 3, x.size) + 0.01 * x
    for scan, size in zip(scans, sizes):
        height = 150 if size == 75 else 1400
        trace += height * np.exp(-0.5 * ((x - scan) / 2.0) ** 2)
    fsa.size_standard = trace
    ok, reason = bridge._validate_rust_anchor_selection(fsa, scans.tolist(), sizes)
    assert ok, reason
    assert "100-400" in reason


@pytest.mark.parametrize("bp", [35, 50, 75, 450, 490, 500])
def test_new_waiver_requires_real_edge_peaks(bp):
    fsa, scans, sizes = make_liz(first_height=800)
    weaken_peak(fsa, scans, sizes, 75, 150)
    weaken_peak(fsa, scans, sizes, bp, 0)
    assert not bridge._validate_rust_anchor_selection(fsa, scans, sizes)[0]


@pytest.mark.parametrize("bp", [50, 75, 100, 250, 400])
def test_flat_baseline_cannot_pass_even_when_start_looks_normal(bp):
    fsa, scans, sizes = make_liz()
    weaken_peak(fsa, scans, sizes, bp, 0)
    ok, reason = bridge._validate_rust_anchor_selection(fsa, scans, sizes)
    assert not ok
    assert f"{bp} bp" in reason


def make_curved_tail(*, shift_bp=None, height_bp=None):
    """Synthetic LIZ spacing with a compressed tail and a weaker first peak."""
    fsa, _, sizes = make_liz()
    gaps = [87, 147, 138, 222, 56, 55, 232, 280, 313, 230, 60, 304, 279, 228, 47]
    scans = 1490 + np.cumsum([0, *gaps])
    trace = np.zeros(4700)
    x = np.arange(trace.size)
    for i, bp in enumerate(sizes):
        if bp == shift_bp:
            scans[i] += 22
        height = 500 if bp == 35 else 1200
        if bp == height_bp:
            height = 180
        trace += height * np.exp(-0.5 * ((x - scans[i]) / 2.0) ** 2)
    trace += 950 * np.exp(-0.5 * ((x - scans[0] - 16) / 2.0) ** 2)
    fsa.size_standard = trace
    return fsa, scans.tolist(), sizes


def test_curved_tail_can_confirm_native_start_without_moving_any_peaks():
    fsa, scans, sizes = make_curved_tail()
    ok, reason = bridge._validate_rust_anchor_selection(fsa, scans, sizes)
    assert ok, reason
    assert "100-400" in reason


@pytest.mark.parametrize("bp", [35, 50, 75, 100, 160, 250, 400, 450, 490, 500])
@pytest.mark.parametrize("change", ["shift_bp", "height_bp"])
def test_curved_tail_requires_strong_consistent_anchors(bp, change):
    fsa, scans, sizes = make_curved_tail(**{change: bp})
    assert not bridge._clonality_liz_range_supported(
        fsa, np.array(scans), np.array(sizes), fsa.size_standard,
    )


@pytest.mark.parametrize("flag", [
    {"suggested_review": True},
    {"selected_baseline_like_anchor_count": 1},
    {"selected_strong_baseline_anchor_count": 1},
    {"reason_codes": ["poor_linear_liz_fit"]},
])
def test_curved_tail_never_overrides_native_warnings(flag):
    fsa, scans, sizes = make_curved_tail()
    fsa.rust_ladder_review_assessment.update(flag)
    assert not bridge._validate_rust_anchor_selection(fsa, scans, sizes)[0]


def test_gap_template_rejects_accumulated_drift_with_plausible_individual_gaps():
    _, scans, sizes = make_curved_tail()
    # Intervals of 289, 236 and 49 scans are individually plausible.
    scans = np.array(scans)
    scans[-3:] += [10, 18, 20]
    assert not bridge._liz_compressed_tail_matches(scans, np.array(sizes), 3.0)


@pytest.mark.parametrize("bp", LADDERS["LIZ500_250"]["sizes"][3:])
def test_strong_extra_peak_only_blocks_a_conflicting_assignment(bp):
    fsa, scans, sizes = make_curved_tail()
    # A strong start avoids relying on any early-anchor waiver.
    x = np.arange(fsa.size_standard.size)
    fsa.size_standard += 700 * np.exp(-0.5 * ((x - scans[0]) / 2.0) ** 2)
    i = sizes.index(bp)
    extra = scans[i] + 26
    fsa.size_standard += 12000 * np.exp(-0.5 * ((x - extra) / 2.0) ** 2)
    assert bridge._validate_rust_anchor_selection(fsa, scans, sizes)[0]
    scans[i] = extra
    ok, reason = bridge._validate_rust_anchor_selection(fsa, scans, sizes)
    assert not ok
    assert f"{bp:g} bp" in reason


def test_high_correctly_placed_peak_alone_is_not_an_error():
    fsa, scans, sizes = make_curved_tail()
    x = np.arange(fsa.size_standard.size)
    fsa.size_standard += 12000 * np.exp(-0.5 * ((x - scans[8]) / 2.0) ** 2)
    assert bridge._validate_rust_anchor_selection(fsa, scans, sizes)[0]
