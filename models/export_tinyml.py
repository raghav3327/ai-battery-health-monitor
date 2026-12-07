"""
TinyML Quantization & C Header Export Pipeline for ESP32 / TFLM.

Supports two backends:
1. TensorFlow / TFLite (`--backend tflite`): Trains a compact Keras MLP/Linear
   regressor, applies full integer (int8) post-training quantization via
   TFLiteConverter, validates accuracy with tf.lite.Interpreter, saves
   `models/soh_model_int8.tflite`, and emits `g_soh_model_data[]` in
   `esp32/soh_model_data.h` for TensorFlow Lite for Microcontrollers (TFLM).
2. Pure-NumPy Int8 Quantizer (`--backend numpy`, auto-fallback when TensorFlow
   is unavailable): Quantizes the trained regression weights from
   `train_models.py` to int8 weights + int32 bias + input/output scales,
   validates int8 integer-MAC accuracy on the 80/20 test split, updates
   `models/model_metrics.json`, and emits `esp32/soh_model_data.h`.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from models.train_models import mae, r2_score, rmse

FEATURE_COLS = [
    "cycle",
    "voltage_avg",
    "voltage_max",
    "voltage_min",
    "voltage_range",
    "current_avg",
    "temp_avg",
    "temp_max",
    "temp_range",
    "discharge_duration_s",
    "charge_duration_s",
]
TARGET_COL = "soh_percent"


def load_train_test_split(data_path: Path, models_dir: Path):
    """Load processed dataset and reproduce the 80/20 split and MinMax scaler."""
    df = pd.read_csv(data_path)
    X = df[FEATURE_COLS].values.astype(np.float32)
    y = df[TARGET_COL].values.astype(np.float32)

    np.random.seed(42)
    shuffled_indices = np.random.permutation(len(X))
    test_size = int(len(X) * 0.2)
    test_idx = shuffled_indices[:test_size]
    train_idx = shuffled_indices[test_size:]

    X_train, y_train = X[train_idx], y[train_idx]
    X_test, y_test = X[test_idx], y[test_idx]

    scaler_path = models_dir / "scaler.pkl"
    if scaler_path.exists():
        scaler_data = joblib.load(scaler_path)
        x_min = np.array(scaler_data["min"], dtype=np.float32)
        x_range = np.array(scaler_data["range"], dtype=np.float32)
    else:
        x_min = X_train.min(axis=0)
        x_max = X_train.max(axis=0)
        x_range = np.where(x_max - x_min == 0, 1.0, x_max - x_min).astype(np.float32)

    X_train_scaled = (X_train - x_min) / x_range
    X_test_scaled = (X_test - x_min) / x_range
    return X_train, y_train, X_test, y_test, X_train_scaled, X_test_scaled, x_min, x_range


def fit_ridge_regression(X: np.ndarray, y: np.ndarray, alpha: float = 0.05) -> tuple[np.ndarray, float]:
    """Fit L2-regularized linear regression (unpenalized intercept) to bound weights for int8 quantization."""
    X_b = np.c_[np.ones((X.shape[0], 1), dtype=np.float64), X.astype(np.float64)]
    reg = np.diag([0.0] + [alpha] * X.shape[1])
    theta = np.linalg.solve(X_b.T @ X_b + reg, X_b.T @ y.astype(np.float64))
    return theta[1:].astype(np.float32), float(theta[0])


def quantize_linear_int8(
    weights: np.ndarray,
    intercept: float,
    X_train_scaled: np.ndarray,
    y_train: np.ndarray,
) -> dict:
    """Quantize linear regression weights and activations to int8 + int32 bias."""
    # Allow headroom beyond [0, 1] for mild extrapolation on unseen cycles/temps
    in_min = float(min(-0.25, X_train_scaled.min()))
    in_max = float(max(1.50, X_train_scaled.max()))
    in_scale = (in_max - in_min) / 255.0
    in_zp = round(-128 - in_min / in_scale)
    in_zp = max(-128, min(127, in_zp))

    w_abs_max = float(np.max(np.abs(weights)))
    w_scale = max(w_abs_max / 127.0, 1e-8)
    w_int8 = np.clip(np.round(weights / w_scale), -127, 127).astype(np.int8)

    y_min = float(min(10.0, y_train.min() - 5.0))
    y_max = float(max(105.0, y_train.max() + 5.0))
    out_scale = (y_max - y_min) / 255.0
    out_zp = round(-128 - y_min / out_scale)
    out_zp = max(-128, min(127, out_zp))

    # Effective bias in int32 accumulator units (in_scale * w_scale)
    acc_scale = in_scale * w_scale
    b_int32 = round(float(intercept) / acc_scale)

    return {
        "in_scale": float(in_scale),
        "in_zero_point": int(in_zp),
        "w_scale": float(w_scale),
        "w_int8": w_int8,
        "b_int32": int(b_int32),
        "acc_scale": float(acc_scale),
        "out_scale": float(out_scale),
        "out_zero_point": int(out_zp),
        "float_weights": weights.astype(np.float32),
        "float_intercept": float(intercept),
    }


def predict_linear_int8(X_scaled: np.ndarray, qparams: dict) -> np.ndarray:
    """Simulate exact integer-MAC int8 inference matching ESP32 C++ implementation."""
    in_scale = qparams["in_scale"]
    in_zp = qparams["in_zero_point"]
    w_int8 = qparams["w_int8"].astype(np.int32)
    b_int32 = qparams["b_int32"]
    acc_scale = qparams["acc_scale"]
    out_scale = qparams["out_scale"]
    out_zp = qparams["out_zero_point"]

    preds = np.empty(X_scaled.shape[0], dtype=np.float32)
    for i, row in enumerate(X_scaled):
        q_x = np.clip(np.round(row / in_scale) + in_zp, -128, 127).astype(np.int32)
        acc = int(np.dot(q_x - in_zp, w_int8)) + b_int32
        dequant_float = float(acc) * acc_scale
        q_out = int(np.clip(round(dequant_float / out_scale) + out_zp, -128, 127))
        preds[i] = float(q_out - out_zp) * out_scale
    return preds


def _format_c_byte_array(data: bytes, var_name: str, per_line: int = 12) -> str:
    """Format raw binary bytes into an aligned C++ byte array."""
    lines = [f"alignas(8) const unsigned char {var_name}[] = {{"]
    for idx in range(0, len(data), per_line):
        chunk = data[idx : idx + per_line]
        hex_str = ", ".join(f"0x{b:02x}" for b in chunk)
        trailing = "," if idx + per_line < len(data) else ""
        lines.append(f"  {hex_str}{trailing}")
    lines.append("};")
    lines.append(f"const unsigned int {var_name}_len = {len(data)};")
    return "\n".join(lines)


def write_c_header(
    header_path: Path,
    x_min: np.ndarray,
    x_range: np.ndarray,
    qparams: dict,
    golden_raw: np.ndarray,
    golden_expected_soh: float,
    tflite_bytes: bytes | None = None,
) -> None:
    """Write `esp32/soh_model_data.h` with scaler constants, int8 weights, and optional TFLM flatbuffer."""
    min_str = ", ".join(f"{float(v):.6f}f" for v in x_min)
    rng_str = ", ".join(f"{float(v):.6f}f" for v in x_range)
    w_str = ", ".join(str(int(v)) for v in qparams["w_int8"])
    golden_str = ", ".join(f"{float(v):.4f}f" for v in golden_raw)

    tflm_block = ""
    if tflite_bytes is not None:
        tflm_block = (
            "#define USE_TFLM_FLATBUFFER 1\n\n"
            + _format_c_byte_array(tflite_bytes, "g_soh_model_data")
            + "\n"
        )
    else:
        tflm_block = (
            "// TFLite FlatBuffer array is enabled automatically when exported with `--backend tflite`.\n"
            "// Until then, firmware uses the exact int8 quantized integer-MAC weights below.\n"
            "// #define USE_TFLM_FLATBUFFER 1\n"
        )

    content = f"""#ifndef SOH_MODEL_DATA_H
#define SOH_MODEL_DATA_H

#include <stdint.h>

// Auto-generated by models/export_tinyml.py
// Feature order: {", ".join(FEATURE_COLS)}

constexpr int kNumFeatures = {len(FEATURE_COLS)};

// MinMaxScaler parameters matching models/scaler.pkl
static const float kFeatureMin[kNumFeatures] = {{{min_str}}};
static const float kFeatureRange[kNumFeatures] = {{{rng_str}}};

// Int8 quantized regression parameters (symmetric int8 weights, asymmetric int8 I/O)
constexpr float kInputScale = {qparams["in_scale"]:.8f}f;
constexpr int8_t kInputZeroPoint = {qparams["in_zero_point"]};
constexpr float kWeightScale = {qparams["w_scale"]:.8f}f;
constexpr float kAccScale = {qparams["acc_scale"]:.10f}f;
constexpr float kOutputScale = {qparams["out_scale"]:.8f}f;
constexpr int8_t kOutputZeroPoint = {qparams["out_zero_point"]};
constexpr int32_t kBiasInt32 = {qparams["b_int32"]};

static const int8_t kWeightsInt8[kNumFeatures] = {{{w_str}}};

// Golden verification sample from test split (for ESP32 boot self-test)
static const float kGoldenTestFeatures[kNumFeatures] = {{{golden_str}}};
constexpr float kGoldenExpectedSoH = {golden_expected_soh:.4f}f;

{tflm_block}
#endif // SOH_MODEL_DATA_H
"""
    header_path.parent.mkdir(parents=True, exist_ok=True)
    header_path.write_text(content, encoding="utf-8")


def _export_with_tensorflow(
    X_train_scaled: np.ndarray,
    y_train: np.ndarray,
    X_test_scaled: np.ndarray,
    y_test: np.ndarray,
    tflite_path: Path,
) -> tuple[bytes, dict]:
    """Train a compact Keras MLP, apply full int8 PTQ, and validate with TFLite Interpreter."""
    import tensorflow as tf

    tf.random.set_seed(42)
    model = tf.keras.Sequential(
        [
            tf.keras.layers.Input(shape=(len(FEATURE_COLS),)),
            tf.keras.layers.Dense(16, activation="relu"),
            tf.keras.layers.Dense(8, activation="relu"),
            tf.keras.layers.Dense(1, activation="linear"),
        ]
    )
    model.compile(optimizer=tf.keras.optimizers.Adam(learning_rate=0.01), loss="mse")
    model.fit(X_train_scaled, y_train, epochs=120, batch_size=32, verbose=0)

    def representative_dataset():
        for i in range(min(200, len(X_train_scaled))):
            yield [X_train_scaled[i : i + 1].astype(np.float32)]

    converter = tf.lite.TFLiteConverter.from_keras_model(model)
    converter.optimizations = [tf.lite.Optimize.DEFAULT]
    converter.representative_dataset = representative_dataset
    converter.target_spec.supported_ops = [tf.lite.OpsSet.TFLITE_BUILTINS_INT8]
    converter.inference_input_type = tf.int8
    converter.inference_output_type = tf.int8

    tflite_bytes = converter.convert()
    tflite_path.write_bytes(tflite_bytes)

    interpreter = tf.lite.Interpreter(model_content=tflite_bytes)
    interpreter.allocate_tensors()
    in_det = interpreter.get_input_details()[0]
    out_det = interpreter.get_output_details()[0]
    in_scale, in_zp = in_det["quantization"]
    out_scale, out_zp = out_det["quantization"]

    preds = np.empty(len(X_test_scaled), dtype=np.float32)
    for i, row in enumerate(X_test_scaled):
        q_in = np.clip(np.round(row / in_scale) + in_zp, -128, 127).astype(np.int8).reshape(1, -1)
        interpreter.set_tensor(in_det["index"], q_in)
        interpreter.invoke()
        q_out = interpreter.get_tensor(out_det["index"])[0][0]
        preds[i] = float(q_out - out_zp) * out_scale

    metrics = {
        "MAE": round(mae(y_test, preds), 4),
        "RMSE": round(rmse(y_test, preds), 4),
        "R2": round(r2_score(y_test, preds), 4),
        "quantization": "int8_tflm",
        "size_bytes": len(tflite_bytes),
    }
    return tflite_bytes, metrics


def run_export(
    backend: str = "auto",
    data_path: Path | None = None,
    models_dir: Path | None = None,
    header_path: Path | None = None,
) -> dict:
    """Run TinyML training/quantization, update metrics JSON, and emit ESP32 C header."""
    data_path = data_path or (BASE_DIR / "data" / "processed" / "battery_soh_processed.csv")
    models_dir = models_dir or (BASE_DIR / "models")
    header_path = header_path or (BASE_DIR / "esp32" / "soh_model_data.h")

    if not data_path.exists():
        raise FileNotFoundError(f"Processed dataset not found: {data_path}")

    _, y_train, X_test, y_test, X_train_scaled, X_test_scaled, x_min, x_range = load_train_test_split(
        data_path, models_dir
    )

    # Always compute quantized L2-regularized regression parameters for fallback/parity verification
    weights, intercept = fit_ridge_regression(X_train_scaled, y_train, alpha=0.05)
    qparams = quantize_linear_int8(weights, intercept, X_train_scaled, y_train)
    numpy_int8_preds = predict_linear_int8(X_test_scaled, qparams)

    has_tf = importlib.util.find_spec("tensorflow") is not None
    use_tflite = backend == "tflite" or (backend == "auto" and has_tf)

    tflite_bytes = None
    if use_tflite:
        if not has_tf:
            raise RuntimeError("TensorFlow is required for `--backend tflite` but is not installed.")
        tflite_path = models_dir / "soh_model_int8.tflite"
        tflite_bytes, tinyml_metrics = _export_with_tensorflow(
            X_train_scaled, y_train, X_test_scaled, y_test, tflite_path
        )
        golden_expected = float(y_test[0])
    else:
        tinyml_metrics = {
            "MAE": round(mae(y_test, numpy_int8_preds), 4),
            "RMSE": round(rmse(y_test, numpy_int8_preds), 4),
            "R2": round(r2_score(y_test, numpy_int8_preds), 4),
            "quantization": "int8_linear_mac",
            "size_bytes": len(FEATURE_COLS) + 4,
        }
        golden_expected = float(numpy_int8_preds[0])

    write_c_header(
        header_path=header_path,
        x_min=x_min,
        x_range=x_range,
        qparams=qparams,
        golden_raw=X_test[0],
        golden_expected_soh=golden_expected,
        tflite_bytes=tflite_bytes,
    )

    metrics_path = models_dir / "model_metrics.json"
    metrics = {}
    if metrics_path.exists():
        metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    metrics["TinyML_Int8"] = tinyml_metrics
    metrics_path.write_text(json.dumps(metrics, indent=4), encoding="utf-8")

    return {
        "backend": "tflite" if use_tflite else "numpy",
        "header_path": str(header_path),
        "metrics": tinyml_metrics,
    }


def main():
    parser = argparse.ArgumentParser(description="Export quantized TinyML model for ESP32.")
    parser.add_argument(
        "--backend",
        choices=["auto", "tflite", "numpy"],
        default="auto",
        help="Quantization backend (auto detects TensorFlow, else uses pure-NumPy int8).",
    )
    args = parser.parse_args()
    result = run_export(backend=args.backend)
    print(f"[SUCCESS] TinyML export complete ({result['backend']} backend)")
    print(f"          Header: {result['header_path']}")
    print(f"          Metrics: {result['metrics']}")


if __name__ == "__main__":
    main()
