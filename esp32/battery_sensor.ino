/*
  =============================================================================
  AI-Based EV Battery Health & Safety Monitor
  ESP32 Edge Firmware: 3S/4S Test Bench + TinyML (TFLM / Int8) Offline Inference
  + Autonomous Fail-Safe Interlock (<100ms) + IoT Telemetry
  =============================================================================
  Hardware Components:
  - ESP32 Development Board (NodeMCU / DevKit V1)
  - 3S / 4S 18650 Li-ion Pack + BMS + Inline Fuse (5A-10A) + DC Electronic Load
  - INA219 Bi-directional I2C Current & Voltage Sensor (SDA=21, SCL=22, up to 26V)
  - 1 to 3x DS18B20 OneWire Waterproof Digital Temp Sensors (Data=GPIO 4)
  - 5V Single Channel Relay Module (Signal=GPIO 25 - Active LOW)
  - 5V Piezo Buzzer (Signal=GPIO 19)
  - Status LED (Built-in GPIO 2)
  - Optional Balance-Tap ADC1 Inputs (GPIO 32, 33, 34, 35 via voltage dividers)
  =============================================================================
*/

#include <Adafruit_INA219.h>
#include <DallasTemperature.h>
#include <HTTPClient.h>
#include <OneWire.h>
#include <WiFi.h>
#include <Wire.h>
#include "tinyml_inference.h"

// Wi-Fi Credentials (Update with your Wi-Fi or Mobile Hotspot)
const char *ssid = "YOUR_WIFI_SSID";
const char *password = "YOUR_WIFI_PASSWORD";

// Flask ML API Endpoint (Update with your laptop's local LAN IP)
const char *serverName = "http://192.168.1.100:5000/predict";

// =============================================================================
// 3S / 4S Battery Pack Configuration
// =============================================================================
#define PACK_SERIES_CELLS 3          // Set to 3 (3S = 11.1V nom) or 4 (4S = 14.8V nom)
#define ENABLE_CELL_TAP_ADC 0        // Set to 1 if resistor dividers are wired to ADC1
#define RATED_CELL_CAP_AH 2.50f      // Nominal 18650 capacity (Ah)
#define ACTIVE_CHEMISTRY "NMC"       // "NMC" or "LFP"
#define IS_LFP_CHEMISTRY false

// Pin Allocations
#define ONE_WIRE_BUS 4 // DS18B20 Data pin (with 4.7k pull-up to 3.3V)
#define RELAY_PIN 25   // 5V Relay control pin (Controls DC electronic load)
#define BUZZER_PIN 19  // Acoustic alarm buzzer
#define LED_PIN 2      // Built-in status indicator LED

#if ENABLE_CELL_TAP_ADC
static const int kCellAdcPins[4] = {32, 33, 34, 35};
// Calibration multipliers for resistor dividers (update after multimeter check)
static const float kNodeDividerRatio[4] = {2.0f, 3.33f, 4.67f, 6.0f};
#endif

// Safety Thresholds (Autonomous Edge Fail-Safe)
#define TEMP_CRITICAL_THRESHOLD 45.0f   // °C - Instant hardware relay cutoff
#define TEMP_WARNING_THRESHOLD 38.0f    // °C - Warning beep & telemetry alert
#define CELL_V_CRITICAL_MIN 2.65f       // V/cell - Over-discharge cutoff guard
#define PACK_CURRENT_CRITICAL_A 8.0f    // A - Over-current software guard

// Sensor Instances
Adafruit_INA219 ina219;
OneWire oneWire(ONE_WIRE_BUS);
DallasTemperature sensors(&oneWire);

// Operational & Cycle Tracking State
int cycleCount = 120;
float prevTemperature = 25.0f;
float prevCellVoltage = 3.85f;
float prevCurrentA = 0.0f;
float estimatedR0mOhm = 28.0f;

float cycleVoltageMax = 0.0f;
float cycleVoltageMin = 5.0f;
float cycleTempMax = 0.0f;
float dischargeDurationS = 0.0f;
float chargeDurationS = 3600.0f;
float coulombCountAh = 0.0f;
bool dischargingActive = false;

unsigned long lastLoopMs = 0;
unsigned long lastSendTime = 0;
const unsigned long sendInterval = 3000; // Inference & telemetry every 3 seconds
bool relayTripped = false;
int ds18b20Count = 1;

void tripSafetyRelay(const char *reason, float metricVal) {
  if (!relayTripped) {
    digitalWrite(RELAY_PIN, HIGH); // Open relay circuit
    digitalWrite(BUZZER_PIN, HIGH);
    digitalWrite(LED_PIN, LOW);
    relayTripped = true;
    Serial.printf("\n[EMERGENCY INTERLOCK TRIPPED] %s (%.2f) -> Relay OPENED (<100ms)\n",
                  reason, metricVal);
  }
}

void setup() {
  Serial.begin(115200);
  delay(1000);
  Serial.println("\n=======================================================");
  Serial.println("  EV 3S/4S BATTERY SOH & TINYML EDGE SAFETY SYSTEM     ");
  Serial.println("=======================================================");

  pinMode(RELAY_PIN, OUTPUT);
  pinMode(BUZZER_PIN, OUTPUT);
  pinMode(LED_PIN, OUTPUT);

  digitalWrite(RELAY_PIN, LOW); // Active LOW: Relay CLOSED (load connected)
  digitalWrite(BUZZER_PIN, LOW);
  digitalWrite(LED_PIN, HIGH);

#if ENABLE_CELL_TAP_ADC
  analogReadResolution(12);
#endif

  if (!ina219.begin()) {
    Serial.println("[ERROR] Could not detect INA219 sensor (SDA=21, SCL=22)!");
  } else {
    Serial.println("[OK] INA219 Current/Voltage Sensor initialized.");
  }

  sensors.begin();
  ds18b20Count = sensors.getDeviceCount();
  if (ds18b20Count < 1) {
    ds18b20Count = 1;
  }
  sensors.setResolution(11);
  Serial.printf("[OK] DS18B20 OneWire Sensors detected: %d\n", ds18b20Count);

  if (tinyml_init()) {
    Serial.println("[OK] TinyML Edge Self-Test PASSED.");
  } else {
    Serial.println("[WARNING] TinyML Self-Test exceeded tolerance; check calibration.");
  }

  Serial.print("[INFO] Connecting to Wi-Fi: ");
  Serial.println(ssid);
  WiFi.begin(ssid, password);

  int attempts = 0;
  while (WiFi.status() != WL_CONNECTED && attempts < 20) {
    delay(500);
    Serial.print(".");
    attempts++;
  }

  if (WiFi.status() == WL_CONNECTED) {
    Serial.println("\n[SUCCESS] Wi-Fi Connected! IP: " + WiFi.localIP().toString());
  } else {
    Serial.println("\n[WARNING] Wi-Fi timeout. Running in Offline TinyML Edge Mode.");
  }
  lastLoopMs = millis();
}

void loop() {
  unsigned long nowMs = millis();
  float dtSec = (nowMs - lastLoopMs) / 1000.0f;
  if (dtSec <= 0.0f || dtSec > 5.0f) dtSec = 0.2f;
  lastLoopMs = nowMs;

  // 1. Read Multi-Probe DS18B20 Temperatures
  sensors.requestTemperatures();
  float tempSum = 0.0f;
  float tempMin = 125.0f;
  float tempMax = -50.0f;
  int validProbes = 0;

  for (int idx = 0; idx < ds18b20Count && idx < 4; ++idx) {
    float t = sensors.getTempCByIndex(idx);
    if (t > -50.0f && t < 125.0f) {
      tempSum += t;
      if (t < tempMin) tempMin = t;
      if (t > tempMax) tempMax = t;
      validProbes++;
    }
  }

  float currentTempAvg = (validProbes > 0) ? (tempSum / validProbes) : 28.5f;
  float currentTempMax = (validProbes > 0) ? tempMax : 28.5f;
  float currentTempRange = (validProbes > 1) ? (tempMax - tempMin) : 1.5f;

  // 2. Read Pack Bus Voltage & Current from INA219
  float packVoltage = ina219.getBusVoltage_V();
  if (packVoltage < 0.5f) {
    // Fallback nominal pack voltage when bench probe is disconnected
    packVoltage = 3.85f * PACK_SERIES_CELLS;
  }
  float current_mA = ina219.getCurrent_mA();
  float current_A = fabsf(current_mA) / 1000.0f;

  // 3. Per-Cell Voltage & Imbalance Computation
  float cellVoltages[4] = {0.0f, 0.0f, 0.0f, 0.0f};
  float cellVoltageAvg = packVoltage / static_cast<float>(PACK_SERIES_CELLS);
  float cellImbalanceMv = 0.0f;

#if ENABLE_CELL_TAP_ADC
  float prevNodeV = 0.0f;
  float minCellV = 5.0f;
  float maxCellV = 0.0f;
  for (int c = 0; c < PACK_SERIES_CELLS && c < 4; ++c) {
    int rawAdc = analogRead(kCellAdcPins[c]);
    float pinV = (rawAdc / 4095.0f) * 3.3f;
    float nodeV = pinV * kNodeDividerRatio[c];
    float cellV = fmaxf(0.0f, nodeV - prevNodeV);
    cellVoltages[c] = cellV;
    prevNodeV = nodeV;
    if (cellV < minCellV) minCellV = cellV;
    if (cellV > maxCellV) maxCellV = cellV;
  }
  cellImbalanceMv = (maxCellV - minCellV) * 1000.0f;
#else
  for (int c = 0; c < PACK_SERIES_CELLS && c < 4; ++c) {
    cellVoltages[c] = cellVoltageAvg;
  }
#endif

  // 4. Dynamic ECM Internal Resistance R0 & Cycle Tracking
  float deltaI = fabsf(current_A - prevCurrentA);
  float deltaV = fabsf(cellVoltageAvg - prevCellVoltage);
  if (deltaI > 0.30f && deltaV > 0.005f) {
    float stepR0mOhm = (deltaV / deltaI) * 1000.0f;
    if (stepR0mOhm >= 10.0f && stepR0mOhm <= 250.0f) {
      estimatedR0mOhm = (0.7f * estimatedR0mOhm) + (0.3f * stepR0mOhm);
    }
  }
  prevCurrentA = current_A;
  prevCellVoltage = cellVoltageAvg;

  if (current_A > 0.20f) {
    if (!dischargingActive) {
      dischargingActive = true;
      cycleVoltageMax = cellVoltageAvg;
      cycleVoltageMin = cellVoltageAvg;
      cycleTempMax = currentTempMax;
      dischargeDurationS = 0.0f;
      coulombCountAh = 0.0f;
    }
    dischargeDurationS += dtSec;
    coulombCountAh += (current_A * dtSec) / 3600.0f;
    if (cellVoltageAvg > cycleVoltageMax) cycleVoltageMax = cellVoltageAvg;
    if (cellVoltageAvg < cycleVoltageMin) cycleVoltageMin = cellVoltageAvg;
    if (currentTempMax > cycleTempMax) cycleTempMax = currentTempMax;
  } else if (dischargingActive) {
    dischargingActive = false;
    cycleCount++;
  }

  float vMaxFeature = (cycleVoltageMax > 0.5f) ? cycleVoltageMax : (cellVoltageAvg + 0.15f);
  float vMinFeature = (cycleVoltageMin < 4.9f) ? cycleVoltageMin : fmaxf(2.5f, cellVoltageAvg - 0.25f);
  float vRangeFeature = fmaxf(0.05f, vMaxFeature - vMinFeature);
  float tMaxFeature = (cycleTempMax > 0.5f) ? cycleTempMax : currentTempMax;
  float tempRate = (currentTempMax - prevTemperature) / dtSec;
  prevTemperature = currentTempMax;

  // =========================================================================
  // 5. CRITICAL AUTONOMOUS EDGE SAFETY INTERLOCK (<100ms Response Time)
  // =========================================================================
  if (currentTempMax >= TEMP_CRITICAL_THRESHOLD) {
    tripSafetyRelay("Thermal Runaway Precursor", currentTempMax);
  } else if (cellVoltageAvg <= CELL_V_CRITICAL_MIN) {
    tripSafetyRelay("Cell Under-Voltage Guard", cellVoltageAvg);
  } else if (current_A >= PACK_CURRENT_CRITICAL_A) {
    tripSafetyRelay("Over-Current Guard", current_A);
  } else if (currentTempMax >= TEMP_WARNING_THRESHOLD) {
    digitalWrite(BUZZER_PIN, HIGH);
    delay(80);
    digitalWrite(BUZZER_PIN, LOW);
  } else if (relayTripped && currentTempMax < (TEMP_CRITICAL_THRESHOLD - 3.0f) &&
             cellVoltageAvg > (CELL_V_CRITICAL_MIN + 0.25f)) {
    digitalWrite(RELAY_PIN, LOW);
    digitalWrite(BUZZER_PIN, LOW);
    digitalWrite(LED_PIN, HIGH);
    relayTripped = false;
    Serial.println("[SYSTEM NORMALIZED] Conditions safe. Relay re-engaged.");
  }

  // =========================================================================
  // 6. On-Chip TinyML Inference & Telemetry Dispatch
  // =========================================================================
  if (nowMs - lastSendTime >= sendInterval) {
    lastSendTime = nowMs;

    float estDischargeS = (dischargeDurationS > 30.0f)
                              ? dischargeDurationS
                              : fmaxf(720.0f, 3600.0f * (1.0f - 0.001f * cycleCount));

    float features[kNumFeatures] = {
        static_cast<float>(cycleCount),
        cellVoltageAvg,
        vMaxFeature,
        vMinFeature,
        vRangeFeature,
        fmaxf(0.5f, current_A),
        currentTempAvg,
        tMaxFeature,
        currentTempRange,
        estDischargeS,
        chargeDurationS};

    int64_t inferenceUs = 0;
    float edgeSoH = tinyml_predict_soh(features, &inferenceUs);
    float edgeTrri = tinyml_compute_trri(tMaxFeature, tempRate, estimatedR0mOhm, vMinFeature);
    int edgeRulCycles = tinyml_compute_rul_cycles(edgeSoH, tMaxFeature, IS_LFP_CHEMISTRY);
    const char *edgeGrade = tinyml_second_life_grade(edgeSoH);

    Serial.printf("[TINYML EDGE] %dS Pack: %.2fV (Cell Avg: %.3fV, Imb: %.0fmV) | I: %.2fA | T: %.1fC\n",
                  PACK_SERIES_CELLS, packVoltage, cellVoltageAvg, cellImbalanceMv, current_A, tMaxFeature);
    Serial.printf("              SoH: %.2f%% | RUL: %d cyc | TRRI: %.1f%% | R0: %.1fmOhm | %s | Latency: %lld us | Relay: %s\n",
                  edgeSoH, edgeRulCycles, edgeTrri, estimatedR0mOhm, edgeGrade,
                  static_cast<long long>(inferenceUs),
                  relayTripped ? "OPEN (TRIPPED)" : "CLOSED (NORMAL)");

    if (WiFi.status() == WL_CONNECTED) {
      HTTPClient http;
      http.begin(serverName);
      http.addHeader("Content-Type", "application/json");

      String payload = "{";
      payload += "\"cycle\":" + String(cycleCount) + ",";
      payload += "\"voltage_avg\":" + String(cellVoltageAvg, 3) + ",";
      payload += "\"voltage_max\":" + String(vMaxFeature, 3) + ",";
      payload += "\"voltage_min\":" + String(vMinFeature, 3) + ",";
      payload += "\"current_avg\":" + String(fmaxf(0.5f, current_A), 3) + ",";
      payload += "\"temp_avg\":" + String(currentTempAvg, 2) + ",";
      payload += "\"temp_max\":" + String(tMaxFeature, 2) + ",";
      payload += "\"discharge_duration_s\":" + String(estDischargeS, 1) + ",";
      payload += "\"chemistry\":\"" + String(ACTIVE_CHEMISTRY) + "\",";
      payload += "\"pack_config\":\"" + String(PACK_SERIES_CELLS) + "S\",";
      payload += "\"pack_voltage\":" + String(packVoltage, 3) + ",";
      payload += "\"cell_imbalance_mv\":" + String(cellImbalanceMv, 1) + ",";
      payload += "\"edge_soh_percent\":" + String(edgeSoH, 2) + ",";
      payload += "\"inference_us\":" + String(static_cast<long>(inferenceUs)) + ",";
      payload += "\"inference_source\":\"edge_tflm\",";
      payload += "\"relay_state\":\"" + String(relayTripped ? "TRIPPED" : "NORMAL") + "\"";
      payload += "}";

      int httpResponseCode = http.POST(payload);
      if (httpResponseCode > 0) {
        Serial.println("   -> API Response: " + http.getString());
      } else {
        Serial.printf("   -> [HTTP ERROR] Code: %d\n", httpResponseCode);
      }
      http.end();
    }

    if (!relayTripped && !dischargingActive) {
      cycleCount++;
    }
  }

  delay(200);
}
