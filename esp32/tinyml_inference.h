#ifndef TINYML_INFERENCE_H
#define TINYML_INFERENCE_H

#include <Arduino.h>
#include <math.h>
#include <stdint.h>
#include "esp_timer.h"
#include "soh_model_data.h"

#ifdef USE_TFLM_FLATBUFFER
#include <TensorFlowLite_ESP32.h>
#include "tensorflow/lite/micro/all_ops_resolver.h"
#include "tensorflow/lite/micro/micro_error_reporter.h"
#include "tensorflow/lite/micro/micro_interpreter.h"
#include "tensorflow/lite/micro/micro_mutable_op_resolver.h"
#include "tensorflow/lite/schema/schema_generated.h"

namespace {
tflite::ErrorReporter *g_error_reporter = nullptr;
const tflite::Model *g_tflm_model = nullptr;
tflite::MicroInterpreter *g_interpreter = nullptr;
TfLiteTensor *g_input_tensor = nullptr;
TfLiteTensor *g_output_tensor = nullptr;

constexpr int kTensorArenaSize = 8 * 1024;
alignas(16) uint8_t g_tensor_arena[kTensorArenaSize];
} // namespace
#endif

static inline int8_t quantize_clamp_int8(float val, float scale, int8_t zero_point) {
  long q = lroundf(val / scale) + static_cast<long>(zero_point);
  if (q < -128) return -128;
  if (q > 127) return 127;
  return static_cast<int8_t>(q);
}

static inline float clamp_soh(float soh) {
  if (soh < 10.0f) return 10.0f;
  if (soh > 100.0f) return 100.0f;
  return soh;
}

static inline float predict_int8_mac_fallback(const float raw_features[kNumFeatures]) {
  int32_t acc = kBiasInt32;
  for (int i = 0; i < kNumFeatures; ++i) {
    float scaled = (raw_features[i] - kFeatureMin[i]) / kFeatureRange[i];
    int8_t q_x = quantize_clamp_int8(scaled, kInputScale, kInputZeroPoint);
    acc += static_cast<int32_t>(q_x - kInputZeroPoint) *
           static_cast<int32_t>(kWeightsInt8[i]);
  }
  float dequant_float = static_cast<float>(acc) * kAccScale;
  int8_t q_out = quantize_clamp_int8(dequant_float, kOutputScale, kOutputZeroPoint);
  float soh = static_cast<float>(q_out - kOutputZeroPoint) * kOutputScale;
  return clamp_soh(soh);
}

inline float tinyml_predict_soh(const float raw_features[kNumFeatures],
                                int64_t *latency_us_out = nullptr) {
  int64_t t_start = esp_timer_get_time();
  float soh = 90.0f;

#ifdef USE_TFLM_FLATBUFFER
  if (g_interpreter != nullptr && g_input_tensor != nullptr && g_output_tensor != nullptr) {
    float in_scale = g_input_tensor->params.scale;
    int in_zp = g_input_tensor->params.zero_point;
    for (int i = 0; i < kNumFeatures; ++i) {
      float scaled = (raw_features[i] - kFeatureMin[i]) / kFeatureRange[i];
      g_input_tensor->data.int8[i] =
          quantize_clamp_int8(scaled, in_scale, static_cast<int8_t>(in_zp));
    }
    if (g_interpreter->Invoke() == kTfLiteOk) {
      int8_t q_out = g_output_tensor->data.int8[0];
      float out_scale = g_output_tensor->params.scale;
      int out_zp = g_output_tensor->params.zero_point;
      soh = clamp_soh(static_cast<float>(q_out - out_zp) * out_scale);
    } else {
      soh = predict_int8_mac_fallback(raw_features);
    }
  } else {
    soh = predict_int8_mac_fallback(raw_features);
  }
#else
  soh = predict_int8_mac_fallback(raw_features);
#endif

  int64_t t_end = esp_timer_get_time();
  if (latency_us_out != nullptr) {
    *latency_us_out = (t_end - t_start);
  }
  return soh;
}

inline bool tinyml_self_test() {
  int64_t latency_us = 0;
  float pred = tinyml_predict_soh(kGoldenTestFeatures, &latency_us);
  float err = fabsf(pred - kGoldenExpectedSoH);
  Serial.printf("[TINYML SELF-TEST] Pred SoH: %.2f%% | Expected: %.2f%% | Err: %.3f%% | Latency: %lld us\n",
                pred, kGoldenExpectedSoH, err, static_cast<long long>(latency_us));
  return err <= 1.0f;
}

inline bool tinyml_init() {
#ifdef USE_TFLM_FLATBUFFER
  static tflite::MicroErrorReporter micro_error_reporter;
  g_error_reporter = &micro_error_reporter;
  g_tflm_model = tflite::GetModel(g_soh_model_data);
  if (g_tflm_model->version() != TFLITE_SCHEMA_VERSION) {
    Serial.println("[TINYML ERROR] Model schema version mismatch. Falling back to int8 MAC.");
    return tinyml_self_test();
  }

  static tflite::MicroMutableOpResolver<4> resolver;
  resolver.AddFullyConnected();
  resolver.AddRelu();
  resolver.AddQuantize();
  resolver.AddDequantize();

  static tflite::MicroInterpreter static_interpreter(
      g_tflm_model, resolver, g_tensor_arena, kTensorArenaSize, g_error_reporter);
  g_interpreter = &static_interpreter;

  if (g_interpreter->AllocateTensors() != kTfLiteOk) {
    Serial.println("[TINYML ERROR] AllocateTensors() failed. Falling back to int8 MAC.");
    g_interpreter = nullptr;
    return tinyml_self_test();
  }

  g_input_tensor = g_interpreter->input(0);
  g_output_tensor = g_interpreter->output(0);
  Serial.printf("[TINYML OK] TFLM Int8 Interpreter ready. Arena used: %u / %d bytes\n",
                static_cast<unsigned int>(g_interpreter->arena_used_bytes()),
                kTensorArenaSize);
#else
  Serial.println("[TINYML OK] Int8 Quantized Edge Engine initialized (integer-MAC mode).");
#endif
  return tinyml_self_test();
}

inline float tinyml_compute_trri(float temp_max, float temp_rate, float r0_mohm, float cell_v_min) {
  float t_score = fminf(100.0f, fmaxf(0.0f, (temp_max - 25.0f) / 30.0f * 100.0f));
  float dt_score = fminf(100.0f, fmaxf(0.0f, (temp_rate - 0.3f) / 1.5f * 100.0f));
  float r_score = fminf(100.0f, fmaxf(0.0f, (r0_mohm - 25.0f) / 45.0f * 100.0f));
  float v_score = (cell_v_min < 3.2f) ? fminf(100.0f, fmaxf(0.0f, (3.9f - cell_v_min) * 50.0f)) : 0.0f;
  float trri = (0.45f * t_score) + (0.15f * dt_score) + (0.20f * r_score) + (0.20f * v_score);
  return fminf(100.0f, fmaxf(0.0f, trri));
}

inline int tinyml_compute_rul_cycles(float soh, float temp_max, bool is_lfp) {
  if (soh <= 80.0f) return 0;
  float base_rate = is_lfp ? 0.045f : 0.095f;
  float thermal_mult = 1.0f + fmaxf(0.0f, (temp_max - 28.0f) * 0.035f);
  return static_cast<int>((soh - 80.0f) / (base_rate * thermal_mult));
}

inline const char *tinyml_second_life_grade(float soh) {
  if (soh >= 80.0f) return "GRADE A";
  if (soh >= 65.0f) return "GRADE B";
  return "GRADE C";
}

#endif // TINYML_INFERENCE_H
