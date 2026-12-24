"""Unit tests for the deterministic census row-count inflation anomaly guard."""

from __future__ import annotations

import pytest

from apps.census.services import validate_census_row_count_anomaly


class TestValidateCensusRowCountAnomaly:
    """R1 & R5: rolling-median dual-threshold anomaly guard contract."""

    def test_cold_start_fewer_than_three_runs_accepts_with_insufficient_baseline(self):
        for baseline in ([], [810], [800, 820]):
            result = validate_census_row_count_anomaly(
                row_count=2000,
                baseline_row_counts=baseline,
            )
            assert result["accepted"] is True
            assert result["anomaly_status"] == "insufficient_baseline"
            assert result["row_count"] == 2000
            assert result["baseline_median_row_count"] is None
            assert result["inflation_ratio"] is None

    def test_non_positive_baseline_median_accepts_with_insufficient_baseline(self):
        result = validate_census_row_count_anomaly(
            row_count=850,
            baseline_row_counts=[0, 0, 0],
        )
        assert result["accepted"] is True
        assert result["anomaly_status"] == "insufficient_baseline"
        assert result["baseline_median_row_count"] == 0
        assert result["inflation_ratio"] is None

    def test_within_inflation_ratio_threshold_is_accepted(self):
        # Median 810, +90 rows (+11.11% <= 12%, even though excess > 80)
        result = validate_census_row_count_anomaly(
            row_count=900,
            baseline_row_counts=[800, 810, 820],
        )
        assert result["accepted"] is True
        assert result["anomaly_status"] == "accepted"
        assert result["baseline_median_row_count"] == 810
        assert result["inflation_ratio"] == pytest.approx(90 / 810)

    def test_exact_boundary_values_are_accepted(self):
        # Exact 12% ratio (96 / 800 == 0.12) is not > 0.12 -> accepted
        at_ratio = validate_census_row_count_anomaly(
            row_count=896,
            baseline_row_counts=[800, 800, 800],
        )
        assert at_ratio["accepted"] is True
        assert at_ratio["anomaly_status"] == "accepted"

        # Exact 80 excess rows (180 - 100 == 80) is not > 80 -> accepted
        at_excess = validate_census_row_count_anomaly(
            row_count=180,
            baseline_row_counts=[100, 100, 100],
        )
        assert at_excess["accepted"] is True
        assert at_excess["anomaly_status"] == "accepted"

    def test_small_fixture_pass_through_when_excess_at_most_80_rows(self):
        # 5 -> 7 (+40%) and 41 -> 95 (+131%, +54 rows) must pass
        tiny = validate_census_row_count_anomaly(
            row_count=7,
            baseline_row_counts=[5, 5, 5],
        )
        small = validate_census_row_count_anomaly(
            row_count=95,
            baseline_row_counts=[41, 41, 41],
        )
        assert tiny["accepted"] is True
        assert tiny["anomaly_status"] == "accepted"
        assert small["accepted"] is True
        assert small["anomaly_status"] == "accepted"

    def test_dual_threshold_breach_rejects_with_aggregate_only_keys(self):
        # Median 810 -> 1009 (+199 rows > 80, +24.57% > 12%)
        result = validate_census_row_count_anomaly(
            row_count=1009,
            baseline_row_counts=[800, 810, 820],
        )
        assert result["accepted"] is False
        assert result["anomaly_status"] == "rejected_inflated"
        assert result["row_count"] == 1009
        assert result["baseline_median_row_count"] == 810
        assert result["inflation_ratio"] == pytest.approx(199 / 810)
        assert set(result).issubset(
            {
                "accepted",
                "anomaly_status",
                "row_count",
                "baseline_run_count",
                "baseline_median_row_count",
                "excess_rows",
                "inflation_ratio",
            }
        )
