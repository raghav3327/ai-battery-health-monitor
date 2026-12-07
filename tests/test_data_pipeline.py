"""Tests for the NASA-based battery dataset generation and preprocessing pipeline."""

import pandas as pd
import pytest

from data import collect_bench_cycles, prepare_dataset


def test_generate_nasa_battery_data_schema_and_bounds():
    df = prepare_dataset.generate_nasa_battery_data()

    expected_columns = {
        "battery_id",
        "cycle",
        "voltage_avg",
        "voltage_max",
        "voltage_min",
        "current_avg",
        "current_max",
        "temp_avg",
        "temp_max",
        "discharge_duration_s",
        "charge_duration_s",
        "capacity_ah",
        "soh_percent",
    }
    assert expected_columns.issubset(df.columns)
    assert set(df["battery_id"].unique()) == {"B0005", "B0006", "B0007", "B0018"}
    assert len(df) > 1000
    assert (df["cycle"] >= 1).all()
    assert (df["capacity_ah"] >= 0.8).all()
    assert (df["soh_percent"] > 0.0).all()
    assert (df["voltage_max"] > df["voltage_min"]).all()


def test_generate_nasa_battery_data_is_deterministic():
    df_first = prepare_dataset.generate_nasa_battery_data()
    df_second = prepare_dataset.generate_nasa_battery_data()
    pd.testing.assert_frame_equal(df_first, df_second)


def test_prepare_dataset_main_writes_expected_csvs(tmp_path, monkeypatch):
    fake_script = tmp_path / "data" / "prepare_dataset.py"
    fake_script.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(prepare_dataset, "__file__", str(fake_script))

    prepare_dataset.main()

    raw_csv = tmp_path / "data" / "raw" / "nasa_battery_raw.csv"
    proc_csv = tmp_path / "data" / "processed" / "battery_soh_processed.csv"
    assert raw_csv.exists()
    assert proc_csv.exists()

    df_proc = pd.read_csv(proc_csv)
    assert {"voltage_range", "temp_range", "energy_wh", "condition"}.issubset(df_proc.columns)
    assert set(df_proc["condition"].unique()).issubset({"GOOD", "WARNING", "CRITICAL"})
    assert (df_proc["energy_wh"] > 0).all()


def test_collect_bench_cycles_normalizes_3s_pack(tmp_path):
    samples = pd.DataFrame(
        {
            "cycle": [1, 1, 2, 2],
            "pack_voltage": [11.7, 11.1, 11.4, 10.8],
            "current_a": [2.0, 2.0, 2.5, 2.5],
            "temp_c": [27.0, 31.0, 28.0, 33.0],
            "dt_s": [1800.0, 1800.0, 1440.0, 1440.0],
        }
    )
    in_csv = tmp_path / "raw_samples.csv"
    out_csv = tmp_path / "bench_cycles.csv"
    samples.to_csv(in_csv, index=False)

    written = collect_bench_cycles.process_bench_csv(
        in_csv, out_csv, series_cells=3, rated_capacity_ah=2.50, battery_id="BENCH_3S_TEST"
    )
    assert written == out_csv
    df_out = pd.read_csv(out_csv)
    assert len(df_out) == 2
    assert list(df_out["pack_config"]) == ["3S", "3S"]
    assert df_out.loc[0, "voltage_avg"] == pytest.approx(3.8, abs=1e-4)
    assert df_out.loc[0, "capacity_ah"] == pytest.approx(2.0, abs=1e-4)
    assert df_out.loc[0, "soh_percent"] == pytest.approx(80.0, abs=1e-2)

