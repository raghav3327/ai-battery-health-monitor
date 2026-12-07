"""Unit and parity tests for TinyML int8 quantization and ESP32 C header export."""

import json
import re
from pathlib import Path

import joblib
import numpy as np
import pytest

from models import export_tinyml
from models.train_models import mae, r2_score


def test_committed_tinyml_artifacts_and_metrics():
    root = Path(__file__).resolve().parent.parent
    header_path = root / "esp32" / "soh_model_data.h"
    metrics_path = root / "models" / "model_metrics.json"
    scaler = joblib.load(root / "models" / "scaler.pkl")

    assert header_path.exists()
    header_text = header_path.read_text(encoding="utf-8")
    assert "kNumFeatures = 11" in header_text
    assert "kWeightsInt8[kNumFeatures]" in header_text
    assert "kGoldenTestFeatures[kNumFeatures]" in header_text

    # Verify MinMax scaler constants in header match scaler.pkl
    min_match = re.search(r"kFeatureMin\[kNumFeatures\]\s*=\s*\{([^}]+)\}", header_text)
    rng_match = re.search(r"kFeatureRange\[kNumFeatures\]\s*=\s*\{([^}]+)\}", header_text)
    assert min_match is not None
    assert rng_match is not None

    header_mins = [float(x.strip().rstrip("f")) for x in min_match.group(1).split(",")]
    header_rngs = [float(x.strip().rstrip("f")) for x in rng_match.group(1).split(",")]
    assert np.allclose(header_mins, scaler["min"], atol=1e-4)
    assert np.allclose(header_rngs, scaler["range"], atol=1e-4)

    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    assert "TinyML_Int8" in metrics
    assert metrics["TinyML_Int8"]["MAE"] <= 1.2
    assert metrics["TinyML_Int8"]["R2"] >= 0.97


def test_quantize_and_export_isolated(tmp_path):
    root = Path(__file__).resolve().parent.parent
    data_path = root / "data" / "processed" / "battery_soh_processed.csv"
    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    header_path = tmp_path / "esp32" / "soh_model_data.h"

    # Copy scaler and metrics into isolated tmp directory
    (models_dir / "scaler.pkl").write_bytes((root / "models" / "scaler.pkl").read_bytes())

    result = export_tinyml.run_export(
        backend="numpy",
        data_path=data_path,
        models_dir=models_dir,
        header_path=header_path,
    )
    assert result["backend"] == "numpy"
    assert header_path.exists()
    assert result["metrics"]["MAE"] <= 1.2
    assert result["metrics"]["R2"] >= 0.97

    metrics_saved = json.loads((models_dir / "model_metrics.json").read_text(encoding="utf-8"))
    assert "TinyML_Int8" in metrics_saved


def test_ridge_int8_prediction_matches_float_within_tolerance():
    root = Path(__file__).resolve().parent.parent
    _, y_train, _, y_test, X_train_s, X_test_s, _, _ = export_tinyml.load_train_test_split(
        root / "data" / "processed" / "battery_soh_processed.csv",
        root / "models",
    )
    weights, intercept = export_tinyml.fit_ridge_regression(X_train_s, y_train, alpha=0.05)
    qparams = export_tinyml.quantize_linear_int8(weights, intercept, X_train_s, y_train)

    float_preds = X_test_s @ weights + intercept
    int8_preds = export_tinyml.predict_linear_int8(X_test_s, qparams)

    assert mae(float_preds, int8_preds) <= 0.6
    assert mae(y_test, int8_preds) <= 1.2
    assert r2_score(y_test, int8_preds) >= 0.97
    assert pytest.approx(int8_preds[0], abs=0.5) == float_preds[0]
