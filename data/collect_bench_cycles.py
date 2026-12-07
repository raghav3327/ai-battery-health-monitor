"""
Phase-2 3S/4S Test Bench Cycle Logger & Schema Normalizer.

Converts raw 3S/4S discharge samples (from ESP32 Serial/HTTP or DC electronic
load CSV exports) into cycle-level records matching the 11-feature ML schema
used by `models/train_models.py` and `models/export_tinyml.py`.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT_CSV = BASE_DIR / "data" / "raw" / "bench_3s4s_cycles.csv"

REQUIRED_SAMPLE_COLS = {
    "cycle",
    "pack_voltage",
    "current_a",
    "temp_c",
    "dt_s",
}


def summarize_bench_cycles(
    samples_df: pd.DataFrame,
    series_cells: int = 3,
    rated_capacity_ah: float = 2.50,
    battery_id: str = "BENCH_3S_01",
    default_charge_s: float = 3600.0,
) -> pd.DataFrame:
    """Aggregate time-series 3S/4S discharge samples into per-cycle ML-ready rows."""
    if series_cells < 1:
        raise ValueError("series_cells must be >= 1")
    if rated_capacity_ah <= 0:
        raise ValueError("rated_capacity_ah must be > 0")

    missing = REQUIRED_SAMPLE_COLS - set(samples_df.columns)
    if missing:
        raise ValueError(f"Missing required bench sample columns: {sorted(missing)}")

    df = samples_df.copy()
    df["cell_voltage"] = df["pack_voltage"].astype(float) / float(series_cells)
    df["ah_step"] = (df["current_a"].astype(float).abs() * df["dt_s"].astype(float)) / 3600.0

    rows = []
    for cycle_id, grp in df.groupby("cycle", sort=True):
        discharge_duration_s = float(grp["dt_s"].sum())
        capacity_ah = float(grp["ah_step"].sum())
        soh_percent = round(min(100.0, max(10.0, (capacity_ah / rated_capacity_ah) * 100.0)), 2)

        v_avg = float(grp["cell_voltage"].mean())
        v_max = float(grp["cell_voltage"].max())
        v_min = float(grp["cell_voltage"].min())
        t_avg = float(grp["temp_c"].mean())
        t_max = float(grp["temp_c"].max())
        i_avg = float(grp["current_a"].abs().mean())
        i_max = float(grp["current_a"].abs().max())

        rows.append(
            {
                "battery_id": battery_id,
                "pack_config": f"{series_cells}S",
                "cycle": int(cycle_id),
                "voltage_avg": round(v_avg, 4),
                "voltage_max": round(v_max, 4),
                "voltage_min": round(v_min, 4),
                "voltage_range": round(max(0.001, v_max - v_min), 4),
                "current_avg": round(i_avg, 4),
                "current_max": round(i_max, 4),
                "temp_avg": round(t_avg, 2),
                "temp_max": round(t_max, 2),
                "temp_range": round(max(0.0, t_max - t_avg), 2),
                "discharge_duration_s": round(discharge_duration_s, 1),
                "charge_duration_s": round(default_charge_s, 1),
                "capacity_ah": round(capacity_ah, 4),
                "soh_percent": soh_percent,
            }
        )

    return pd.DataFrame(rows)


def process_bench_csv(
    input_csv: Path,
    output_csv: Path = DEFAULT_OUTPUT_CSV,
    series_cells: int = 3,
    rated_capacity_ah: float = 2.50,
    battery_id: str = "BENCH_3S_01",
) -> Path:
    """Read raw time-series samples CSV, aggregate per-cycle metrics, and write output CSV."""
    samples_df = pd.read_csv(input_csv)
    summary_df = summarize_bench_cycles(
        samples_df,
        series_cells=series_cells,
        rated_capacity_ah=rated_capacity_ah,
        battery_id=battery_id,
    )
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    summary_df.to_csv(output_csv, index=False)
    return output_csv


def main():
    parser = argparse.ArgumentParser(description="Aggregate 3S/4S bench discharge logs into ML cycle CSV.")
    parser.add_argument("--input", type=Path, required=True, help="Raw time-series samples CSV path.")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT_CSV, help="Output cycle summary CSV path.")
    parser.add_argument("--series-cells", type=int, default=3, choices=[1, 3, 4], help="Number of series cells.")
    parser.add_argument("--rated-ah", type=float, default=2.50, help="Rated cell capacity in Ah.")
    parser.add_argument("--battery-id", type=str, default="BENCH_3S_01", help="Identifier for the pack under test.")
    args = parser.parse_args()

    out = process_bench_csv(
        input_csv=args.input,
        output_csv=args.output,
        series_cells=args.series_cells,
        rated_capacity_ah=args.rated_ah,
        battery_id=args.battery_id,
    )
    print(f"[SUCCESS] Saved aggregated bench cycles to {out}")


if __name__ == "__main__":
    main()
