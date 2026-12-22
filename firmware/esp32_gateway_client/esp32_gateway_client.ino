/*
 * ==============================================================================
 * Project: Latency-Aware Fog Node Selection (LFNS) for Remote Health Tracking
 * Firmware: Unified Single-MCU Edge Processor (ESP32-S3 Dual-Core FreeRTOS)
 * ==============================================================================
 *
 * Target Board: ESP32-S3 Dev Module (ESP32-S3-WROOM-1 / N16R8 / N8R2)
 * External Libraries Required: NONE (Uses built-in WiFi, HTTPClient, Wire)
 *
 * ALL SENSORS WIRE EXCLUSIVELY TO THE LEFT PIN ROW OF THE ESP32-S3:
 *   - 3.3V Power Rail:   Pin 1 / Pin 2 (Powers AD8232 & MAX30102)
 *   - GND Common Ground: Pin 22        (Shared ground for AD8232 & MAX30102)
 *   - AD8232 OUTPUT:     GPIO 4        (ADC1_CH3 - Wi-Fi safe 12-bit analog in)
 *   - AD8232 LO+:        GPIO 5        (Leads-Off Right Arm Detached alert)
 *   - AD8232 LO-:        GPIO 6        (Leads-Off Left Arm Detached alert)
 *   - MAX30102 SDA:      GPIO 8        (Hardware I2C Data)
 *   - MAX30102 SCL:      GPIO 9        (Hardware I2C Clock)
 *   - MAX30102 INT:      GPIO 10       (FIFO Data-Ready Active-Low Interrupt)
 *   - Status RGB LED:    GPIO 48       (Onboard WS2812 RGB status LED)
 *
 * BEFORE UPLOADING:
 *   1. Set WIFI_SSID and WIFI_PASSWORD below to your Wi-Fi / phone hotspot.
 *   2. Run `python gateway_server.py` on your laptop and copy the printed URL
 *      into GATEWAY_ENDPOINT below (e.g. "http://192.168.1.105:8080/api/v1/telemetry/request").
 *   3. Optional: open the tracker gateway dashboard, set the Doctor Frontend IP
 *      and port, and click "Save & Push to ESP32". The gateway sends that URL in
 *      every telemetry ACK; the ESP32 saves it in flash (NVS) and mirrors each
 *      packet to BOTH the gateway and the doctor frontend.
 * ==============================================================================
 */

#include <Arduino.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <Wire.h>
#include <Preferences.h>
#include <math.h>
#include <string.h>

// ==============================================================================
// 1. USER NETWORK & GATEWAY CONFIGURATION (EDIT THESE 3 LINES)
// ==============================================================================
const char* WIFI_SSID        = "Redmi Note 12";
const char* WIFI_PASSWORD    = "Galaxy A03";
const char* GATEWAY_ENDPOINT = "http://10.202.36.234:8080/api/v1/telemetry/request";

const char* DEVICE_ID        = "ESP32S3-BED-04";
const char* PATIENT_ID       = "PATIENT-8812";

// The Doctor Frontend URL is not hardcoded here. Set its IP and port from the
// tracker gateway dashboard; the ESP32 learns it from the gateway ACK and
// stores it in flash. Until then it posts to GATEWAY_ENDPOINT only.

// ==============================================================================
// 2. LEFT-SIDE HARDWARE PIN DEFINITIONS (ESP32-S3)
// ==============================================================================
#define PIN_AD8232_OUTPUT    4    // ADC1_CH3 (Works concurrently with Wi-Fi)
#define PIN_AD8232_LO_PLUS   5    // Digital Input (HIGH when RA detached)
#define PIN_AD8232_LO_MINUS  6    // Digital Input (HIGH when LA detached)

#define PIN_I2C_SDA          8    // Hardware I2C SDA (MAX30102)
#define PIN_I2C_SCL          9    // Hardware I2C SCL (MAX30102)
#define PIN_MAX30102_INT     10   // Active-LOW Interrupt (MAX30102 FIFO ready)

#define PIN_STATUS_RGB       48   // Onboard WS2812 Addressable RGB LED

// ==============================================================================
// 3. MAX30102 I2C REGISTER MAP (Native Driver - Zero External Libraries)
// ==============================================================================
#define MAX30102_I2C_ADDR        0x57
#define REG_INTR_STATUS_1        0x00
#define REG_INTR_STATUS_2        0x01
#define REG_INTR_ENABLE_1        0x02
#define REG_INTR_ENABLE_2        0x03
#define REG_FIFO_WR_PTR          0x04
#define REG_OVF_COUNTER          0x05
#define REG_FIFO_RD_PTR          0x06
#define REG_FIFO_DATA            0x07
#define REG_FIFO_CONFIG          0x08
#define REG_MODE_CONFIG          0x09
#define REG_SPO2_CONFIG          0x0A
#define REG_LED1_PA              0x0C  // Red LED (660 nm)
#define REG_LED2_PA              0x0D  // IR LED  (880 nm)
#define REG_PART_ID              0xFF  // Expected: 0x15

// ==============================================================================
// 4. SAMPLING, BUFFER & FREERTOS STRUCTURES
// ==============================================================================
#define ECG_SAMPLE_RATE_HZ       250
#define ECG_WINDOW_LEN           63    // Exact 500 ms window (125 Hz = every 2nd sample -> 62.5 pts per 500 ms packet)
#define ECG_BPM_VALID_WINDOW_MS  2000  // 2.0-second validity window for preserving recent valid heartbeats
#define RING_BUFFER_CAPACITY     24    // Offline packet hold buffer capacity

// Inter-core queue message (Core 0 -> Core 1) matching DATA_SCHEMAS.md
struct ECGBeatEvent {
  uint32_t timestamp_ms;
  uint16_t peak_adc;
  float rr_interval_ms;
  float instant_bpm;
};

// Shared thread-safe telemetry state (guarded by telemetryMux)
struct SharedTelemetryState {
  // AD8232 ECG state
  uint16_t latest_raw_adc;
  float ecg_rr_interval_ms;
  float ecg_instant_bpm;
  bool leads_off;
  bool r_peak_recent;
  uint32_t last_ecg_peak_ms;
  uint16_t ecg_window[ECG_WINDOW_LEN];
  uint8_t ecg_window_head;

  // MAX30102 Optical PPG state
  bool max30102_online;
  bool finger_detected;
  uint32_t latest_ir_raw;
  uint32_t latest_red_raw;
  float pulse_bpm;
  float spo2_percent;
  float perfusion_index;
  uint32_t last_ppg_update_ms;
};

static SharedTelemetryState gState;
static portMUX_TYPE telemetryMux = portMUX_INITIALIZER_UNLOCKED;
static QueueHandle_t xQueueECG = NULL;

static TaskHandle_t TaskECGHandle  = NULL;
static TaskHandle_t TaskPPGHandle  = NULL;
static TaskHandle_t TaskWiFiHandle = NULL;

// Local circular ring buffer for Wi-Fi / receiver outages.
// Each entry tracks which receiver still needs the packet, so a packet is
// never sent twice to a receiver that already accepted it.
struct BufferedPacket {
  bool occupied;
  bool needGateway;
  bool needDoctor;
  String json;
};
static BufferedPacket offlineBuffer[RING_BUFFER_CAPACITY];
static int bufHead = 0;
static int bufTail = 0;
static int bufCount = 0;

// Optional direct link to the Doctor Frontend (set from the tracker gateway dashboard)
static Preferences prefs;
static String doctorEndpoint = "";

// ==============================================================================
// 5. HELPER: ONBOARD RGB STATUS LED (ESP32-S3 Core v2.x & v3.x compatible)
// ==============================================================================
void setStatusLED(uint8_t r, uint8_t g, uint8_t b) {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && (ESP_ARDUINO_VERSION_MAJOR >= 3)
  rgbLedWrite(PIN_STATUS_RGB, r, g, b);
#elif defined(RGB_BUILTIN)
  neopixelWrite(PIN_STATUS_RGB, r, g, b);
#else
  (void)r; (void)g; (void)b;
#endif
}

// ==============================================================================
// 6. NATIVE MAX30102 I2C DRIVER FUNCTIONS
// ==============================================================================
bool max30102WriteReg(uint8_t reg, uint8_t val) {
  Wire.beginTransmission(MAX30102_I2C_ADDR);
  Wire.write(reg);
  Wire.write(val);
  return (Wire.endTransmission() == 0);
}

bool max30102ReadReg(uint8_t reg, uint8_t* outVal) {
  Wire.beginTransmission(MAX30102_I2C_ADDR);
  Wire.write(reg);
  if (Wire.endTransmission(false) != 0) {
    return false;
  }
  if (Wire.requestFrom((uint8_t)MAX30102_I2C_ADDR, (uint8_t)1) != 1) {
    return false;
  }
  *outVal = Wire.read();
  return true;
}

bool max30102Init() {
  uint8_t partId = 0;
  if (!max30102ReadReg(REG_PART_ID, &partId)) {
    return false;
  }

  // Soft-reset MAX30102
  max30102WriteReg(REG_MODE_CONFIG, 0x40);
  delay(50);

  // Clear FIFO pointers
  max30102WriteReg(REG_FIFO_WR_PTR, 0x00);
  max30102WriteReg(REG_OVF_COUNTER, 0x00);
  max30102WriteReg(REG_FIFO_RD_PTR, 0x00);

  // Enable PPG_RDY & A_FULL interrupts (drives INT pin GPIO10 active-LOW)
  max30102WriteReg(REG_INTR_ENABLE_1, 0xC0);
  max30102WriteReg(REG_INTR_ENABLE_2, 0x00);

  // FIFO Config: 4x sample averaging (0b010), rollover enabled (1), A_FULL = 0x0F
  max30102WriteReg(REG_FIFO_CONFIG, 0x5F);

  // SpO2 Config: 8192 nA range (0b10), 400 sps raw -> 100 Hz averaged (0b011), 411 us 18-bit PW (0b11)
  max30102WriteReg(REG_SPO2_CONFIG, 0x4F);

  // LED Pulse Amplitudes (~8.0 mA for clean fingertip signal without clipping)
  max30102WriteReg(REG_LED1_PA, 0x28);  // Red LED
  max30102WriteReg(REG_LED2_PA, 0x28);  // IR LED

  // Enter SpO2 Mode (Red + IR active)
  if (!max30102WriteReg(REG_MODE_CONFIG, 0x03)) {
    return false;
  }

  // Clear pending interrupt latches
  uint8_t dummy = 0;
  max30102ReadReg(REG_INTR_STATUS_1, &dummy);
  max30102ReadReg(REG_INTR_STATUS_2, &dummy);

  Serial.printf("[MAX30102] Initialized on SDA=GPIO%d, SCL=GPIO%d, INT=GPIO%d (PART_ID=0x%02X)\n",
                PIN_I2C_SDA, PIN_I2C_SCL, PIN_MAX30102_INT, partId);
  return true;
}

// ==============================================================================
// 7. CORE 0: REAL-TIME 250 HZ AD8232 ECG SAMPLING & R-PEAK DETECTION
// ==============================================================================
void TaskECGSampling(void* pvParameters) {
  (void)pvParameters;
  TickType_t xLastWakeTime = xTaskGetTickCount();
  const TickType_t xPeriod = pdMS_TO_TICKS(4);  // 250 Hz = 4 ms deterministic period

  float ecgBaseline = 2048.0f;
  float lpPrev1 = 0.0f;
  float lpPrev2 = 0.0f;
  float mwiBuffer[6] = {0};
  uint8_t mwiIdx = 0;
  float mwiSum = 0.0f;

  float adaptiveThresh = 120.0f;
  float prevFeature1 = 0.0f;
  float prevFeature2 = 0.0f;

  uint32_t lastPeakMs = 0;
  uint32_t leadsOffSinceMs = 0;
  const uint32_t refractoryMs = 300;                    // Max 200 BPM
  const uint32_t beatValidWindowMs = ECG_BPM_VALID_WINDOW_MS; // 2000 ms validity window for recent beats

  float rrHistory[4] = {800.0f, 800.0f, 800.0f, 800.0f};
  uint8_t rrHistCount = 0;
  uint8_t rrHistIdx = 0;
  uint8_t decimateCounter = 0;

  for (;;) {
    vTaskDelayUntil(&xLastWakeTime, xPeriod);

    bool loPlus  = (digitalRead(PIN_AD8232_LO_PLUS) == HIGH);
    bool loMinus = (digitalRead(PIN_AD8232_LO_MINUS) == HIGH);
    bool leadsOff = (loPlus || loMinus);

    uint16_t rawADC = (uint16_t)analogRead(PIN_AD8232_OUTPUT);
    uint32_t nowMs = millis();

    // Store decimated waveform (every 2nd sample = 125 Hz -> 63 samples = exact 504 ms window per 500 ms packet)
    decimateCounter++;
    bool pushWaveSample = (decimateCounter >= 2);
    if (pushWaveSample) {
      decimateCounter = 0;
    }

    // Check if previous valid heartbeats are still within the 2.0-second validity window
    bool hasValidRecentBeat = (lastPeakMs > 0) && ((nowMs - lastPeakMs) <= beatValidWindowMs) && (rrHistCount > 0);

    if (leadsOff) {
      if (leadsOffSinceMs == 0) {
        leadsOffSinceMs = nowMs;
      }
      bool sustainedLeadsOff = (nowMs - leadsOffSinceMs) >= beatValidWindowMs;

      portENTER_CRITICAL(&telemetryMux);
      gState.latest_raw_adc = rawADC;
      if (hasValidRecentBeat && !sustainedLeadsOff) {
        // Momentary contact bounce (< 2.0s): preserve BPM from recent valid beats in rrHistory
        gState.leads_off = false;
      } else {
        // No valid beat within the 2.0s window -> drop to 0 BPM & report LEADS OFF
        rrHistCount = 0;
        gState.leads_off = true;
        gState.ecg_instant_bpm = 0.0f;
        gState.ecg_rr_interval_ms = 0.0f;
      }
      if (pushWaveSample) {
        gState.ecg_window[gState.ecg_window_head] = 2048;
        gState.ecg_window_head = (gState.ecg_window_head + 1) % ECG_WINDOW_LEN;
      }
      portEXIT_CRITICAL(&telemetryMux);
      continue;
    }

    leadsOffSinceMs = 0;

    // 1. High-pass DC baseline tracking (~0.5 Hz cutoff)
    ecgBaseline = 0.99f * ecgBaseline + 0.01f * (float)rawADC;
    float hp = (float)rawADC - ecgBaseline;

    // 2. 3-tap low-pass smoothing to reject 50 Hz mains noise
    float lp = (hp + lpPrev1 + lpPrev2) / 3.0f;
    float slope = fabsf(lp - lpPrev1);
    lpPrev2 = lpPrev1;
    lpPrev1 = lp;

    // Clean, baseline-stabilized & 50Hz-filtered 12-bit waveform sample for display
    int32_t cleanSample = (int32_t)(2048.0f + lp * 1.35f);
    if (cleanSample < 0) cleanSample = 0;
    if (cleanSample > 4095) cleanSample = 4095;
    uint16_t cleanWaveADC = (uint16_t)cleanSample;

    // 3. QRS energy feature + 6-sample (24 ms) moving-window integration
    float qrsEnergy = slope * 2.2f + (lp > 0.0f ? lp : 0.0f);
    mwiSum -= mwiBuffer[mwiIdx];
    mwiBuffer[mwiIdx] = qrsEnergy;
    mwiSum += qrsEnergy;
    mwiIdx = (mwiIdx + 1) % 6;
    float feature = mwiSum / 6.0f;

    // Slowly decay threshold so a single motion artifact never locks out future beats
    adaptiveThresh *= 0.9985f;
    if (adaptiveThresh < 55.0f) {
      adaptiveThresh = 55.0f;
    }

    // 4. Local-maximum R-peak detection with 300 ms refractory period
    bool isLocalPeak = (prevFeature2 < prevFeature1) && (prevFeature1 >= feature);
    if (isLocalPeak && prevFeature1 > adaptiveThresh && (nowMs - lastPeakMs >= refractoryMs)) {
      uint32_t rrMs = (lastPeakMs > 0) ? (nowMs - lastPeakMs) : 0;
      lastPeakMs = nowMs;
      hasValidRecentBeat = true;

      // Update adaptive threshold toward 55% of detected R-peak crest
      float targetThresh = 0.55f * prevFeature1;
      adaptiveThresh = 0.65f * adaptiveThresh + 0.35f * targetThresh;

      if (rrMs >= 300 && rrMs <= 2000) {
        // Store new interval alongside previous valid beats (reusing recent history without waiting for 4 new beats)
        rrHistory[rrHistIdx] = (float)rrMs;
        rrHistIdx = (rrHistIdx + 1) % 4;
        if (rrHistCount < 4) rrHistCount++;
      }

      if (rrHistCount > 0) {
        // Average available recent valid RR intervals (1..4 beats)
        float avgRR = 0.0f;
        for (uint8_t i = 0; i < rrHistCount; i++) {
          int slot = (rrHistIdx + 4 - 1 - i) % 4;
          avgRR += rrHistory[slot];
        }
        avgRR /= (float)rrHistCount;
        float bpm = 60000.0f / avgRR;

        portENTER_CRITICAL(&telemetryMux);
        gState.leads_off = false;
        gState.ecg_rr_interval_ms = avgRR;
        gState.ecg_instant_bpm = bpm;
        gState.r_peak_recent = true;
        gState.last_ecg_peak_ms = nowMs;
        portEXIT_CRITICAL(&telemetryMux);

        // Push beat event to Core 1 via FreeRTOS Queue
        if (xQueueECG != NULL) {
          ECGBeatEvent evt = {nowMs, cleanWaveADC, avgRR, bpm};
          xQueueOverwrite(xQueueECG, &evt);
        }
      }
    }

    prevFeature2 = prevFeature1;
    prevFeature1 = feature;

    // Expire BPM to 0 if no valid R-peak arrived within the 2.0-second validity window
    bool windowExpired = (lastPeakMs == 0) || ((nowMs - lastPeakMs) > beatValidWindowMs);

    portENTER_CRITICAL(&telemetryMux);
    gState.leads_off = false;
    gState.latest_raw_adc = rawADC;
    if (windowExpired) {
      rrHistCount = 0;
      gState.ecg_instant_bpm = 0.0f;
      gState.ecg_rr_interval_ms = 0.0f;
    }
    if (pushWaveSample) {
      gState.ecg_window[gState.ecg_window_head] = cleanWaveADC;
      gState.ecg_window_head = (gState.ecg_window_head + 1) % ECG_WINDOW_LEN;
    }
    portEXIT_CRITICAL(&telemetryMux);
  }
}

// ==============================================================================
// 8. CORE 1: MAX30102 I2C FIFO POLLING, PULSE BPM & SPO2 CALCULATION
// ==============================================================================
void TaskMAX30102Polling(void* pvParameters) {
  (void)pvParameters;

  bool sensorReady = max30102Init();
  uint32_t lastReinitAttemptMs = 0;

  bool wasFingerPresent = false;
  float irDC = 0.0f;
  float redDC = 0.0f;
  float irSmooth = 0.0f;
  float prevIr1 = 0.0f;
  float prevIr2 = 0.0f;
  float irCrest = 20.0f;

  uint32_t sampleCounter = 0;  // Each FIFO sample = 10 ms (100 Hz)
  uint32_t lastBeatSample = 0;

  float ibiHistory[4] = {800.0f, 800.0f, 800.0f, 800.0f};
  uint8_t ibiCount = 0;
  uint8_t ibiIdx = 0;

  // 1-second (100-sample) RMS & DC accumulators for SpO2 ratio-of-ratios
  float sumIrSq = 0.0f;
  float sumRedSq = 0.0f;
  float sumIrDC = 0.0f;
  float sumRedDC = 0.0f;
  uint16_t spo2WindowSamples = 0;
  float spo2Filtered = 0.0f;

  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(20));  // Drain FIFO at 50 Hz (2-3 samples per burst)

    if (!sensorReady) {
      portENTER_CRITICAL(&telemetryMux);
      gState.max30102_online = false;
      gState.finger_detected = false;
      portEXIT_CRITICAL(&telemetryMux);

      if (millis() - lastReinitAttemptMs > 3000) {
        lastReinitAttemptMs = millis();
        sensorReady = max30102Init();
      }
      continue;
    }

    // Check active-LOW INT pin (GPIO10) or read FIFO pointers directly
    uint8_t wrPtr = 0, rdPtr = 0, ovf = 0;
    if (!max30102ReadReg(REG_FIFO_WR_PTR, &wrPtr) ||
        !max30102ReadReg(REG_FIFO_RD_PTR, &rdPtr) ||
        !max30102ReadReg(REG_OVF_COUNTER, &ovf)) {
      sensorReady = false;
      continue;
    }

    uint8_t numSamples = (ovf > 0) ? 32 : ((wrPtr - rdPtr) & 0x1F);
    if (numSamples == 0) {
      if (digitalRead(PIN_MAX30102_INT) == LOW) {
        uint8_t intrDummy = 0;
        max30102ReadReg(REG_INTR_STATUS_1, &intrDummy);
      }
      continue;
    }

    // Cap single I2C burst nicely; loop through available FIFO samples
    if (numSamples > 16) numSamples = 16;

    for (uint8_t s = 0; s < numSamples; s++) {
      Wire.beginTransmission(MAX30102_I2C_ADDR);
      Wire.write(REG_FIFO_DATA);
      if (Wire.endTransmission(false) != 0) {
        sensorReady = false;
        break;
      }
      if (Wire.requestFrom((uint8_t)MAX30102_I2C_ADDR, (uint8_t)6) != 6) {
        sensorReady = false;
        break;
      }

      uint32_t redRaw = ((uint32_t)Wire.read() << 16) | ((uint32_t)Wire.read() << 8) | Wire.read();
      uint32_t irRaw  = ((uint32_t)Wire.read() << 16) | ((uint32_t)Wire.read() << 8) | Wire.read();
      redRaw &= 0x03FFFF;  // 18-bit mask
      irRaw  &= 0x03FFFF;

      sampleCounter++;

      // Finger detection threshold (~15,000 counts on 18-bit ADC)
      if (irRaw < 15000) {
        wasFingerPresent = false;
        ibiCount = 0;
        spo2WindowSamples = 0;
        sumIrSq = sumRedSq = sumIrDC = sumRedDC = 0.0f;
        spo2Filtered = 0.0f;

        portENTER_CRITICAL(&telemetryMux);
        gState.max30102_online = true;
        gState.finger_detected = false;
        gState.latest_ir_raw = irRaw;
        gState.latest_red_raw = redRaw;
        gState.pulse_bpm = 0.0f;
        gState.spo2_percent = 0.0f;
        gState.perfusion_index = 0.0f;
        portEXIT_CRITICAL(&telemetryMux);
        continue;
      }

      // Instant DC warmup when finger first touches sensor
      if (!wasFingerPresent) {
        wasFingerPresent = true;
        irDC = (float)irRaw;
        redDC = (float)redRaw;
        irSmooth = prevIr1 = prevIr2 = 0.0f;
        irCrest = 20.0f;
        lastBeatSample = sampleCounter;
      }

      // 1. DC baseline removal (0.95 EMA @ 100 Hz)
      irDC  = 0.95f * irDC  + 0.05f * (float)irRaw;
      redDC = 0.95f * redDC + 0.05f * (float)redRaw;

      // Inverted AC so systolic blood surge produces a positive crest
      float irPulse  = irDC  - (float)irRaw;
      float redPulse = redDC - (float)redRaw;

      // 2. Low-pass filter to reject ambient optical flicker
      irSmooth = 0.72f * irSmooth + 0.28f * irPulse;

      irCrest *= 0.992f;
      if (irSmooth > irCrest) irCrest = irSmooth;
      if (irCrest < 12.0f) irCrest = 12.0f;

      // 3. Systolic peak detection using exact 100 Hz sample timing (10 ms/sample)
      bool isPeak = (prevIr2 < prevIr1) && (prevIr1 >= irSmooth) && (prevIr1 > 0.42f * irCrest);
      uint32_t ibiMs = (sampleCounter - lastBeatSample) * 10;

      if (isPeak && ibiMs >= 300) {
        lastBeatSample = sampleCounter;
        if (ibiMs <= 1850) {
          ibiHistory[ibiIdx] = (float)ibiMs;
          ibiIdx = (ibiIdx + 1) % 4;
          if (ibiCount < 4) ibiCount++;

          float meanIBI = 0.0f;
          for (uint8_t i = 0; i < ibiCount; i++) {
            meanIBI += ibiHistory[i];
          }
          meanIBI /= (float)ibiCount;
          float bpm = 60000.0f / meanIBI;

          portENTER_CRITICAL(&telemetryMux);
          gState.pulse_bpm = bpm;
          portEXIT_CRITICAL(&telemetryMux);
        }
      }

      prevIr2 = prevIr1;
      prevIr1 = irSmooth;

      // 4. Accumulate 100 samples (1.0 s) for SpO2 ratio-of-ratios calculation
      sumIrSq  += irPulse * irPulse;
      sumRedSq += redPulse * redPulse;
      sumIrDC  += irDC;
      sumRedDC += redDC;
      spo2WindowSamples++;

      if (spo2WindowSamples >= 100) {
        float irRMS  = sqrtf(sumIrSq / 100.0f);
        float redRMS = sqrtf(sumRedSq / 100.0f);
        float meanIr = sumIrDC / 100.0f;
        float meanRed = sumRedDC / 100.0f;
        float piPct = (meanIr > 1.0f) ? ((irRMS / meanIr) * 100.0f) : 0.0f;

        if (meanIr > 15000.0f && meanRed > 10000.0f && irRMS > 5.0f) {
          float ratioR = (redRMS / meanRed) / (irRMS / meanIr);
          if (ratioR > 0.25f && ratioR < 2.20f) {
            float spo2Est = 104.0f - 17.0f * ratioR;
            if (spo2Est > 100.0f) spo2Est = 99.8f;
            if (spo2Est < 70.0f)  spo2Est = 70.0f;
            spo2Filtered = (spo2Filtered < 70.0f)
                             ? spo2Est
                             : (0.75f * spo2Filtered + 0.25f * spo2Est);
          }
        }

        portENTER_CRITICAL(&telemetryMux);
        gState.spo2_percent = spo2Filtered;
        gState.perfusion_index = piPct;
        portEXIT_CRITICAL(&telemetryMux);

        spo2WindowSamples = 0;
        sumIrSq = sumRedSq = sumIrDC = sumRedDC = 0.0f;
      }

      portENTER_CRITICAL(&telemetryMux);
      gState.max30102_online = true;
      gState.finger_detected = true;
      gState.latest_ir_raw = irRaw;
      gState.latest_red_raw = redRaw;
      gState.last_ppg_update_ms = millis();
      portEXIT_CRITICAL(&telemetryMux);
    }

    // Clear interrupt status latch after draining FIFO
    uint8_t intrStatus = 0;
    max30102ReadReg(REG_INTR_STATUS_1, &intrStatus);
  }
}

// ==============================================================================
// 9. LOCAL RING BUFFER HELPERS (Packet Preservation During Outages)
// ==============================================================================
void enqueueOfflinePacket(const String& payload, bool needGateway, bool needDoctor) {
  if (bufCount >= RING_BUFFER_CAPACITY) {
    // Overwrite oldest packet when ring buffer is full
    bufTail = (bufTail + 1) % RING_BUFFER_CAPACITY;
    bufCount--;
  }
  offlineBuffer[bufHead].json = payload;
  offlineBuffer[bufHead].needGateway = needGateway;
  offlineBuffer[bufHead].needDoctor = needDoctor;
  offlineBuffer[bufHead].occupied = true;
  bufHead = (bufHead + 1) % RING_BUFFER_CAPACITY;
  bufCount++;
}

bool sendHttpPayload(const String& url, const String& payload, String* responseOut, int* codeOut) {
  HTTPClient http;
  http.setConnectTimeout(1500);
  http.setTimeout(2000);
  if (!http.begin(url)) {
    *codeOut = -1;
    return false;
  }
  http.addHeader("Content-Type", "application/json");
  int code = http.POST(payload);
  *codeOut = code;
  if (code >= 200 && code < 300) {
    *responseOut = http.getString();
    http.end();
    return true;
  }
  http.end();
  return false;
}

// Minimal JSON string-field reader (no external JSON library required).
String extractJsonStringField(const String& json, const char* key) {
  String keyToken = "\"";
  keyToken += key;
  keyToken += "\"";
  int keyPos = json.indexOf(keyToken);
  if (keyPos < 0) return "";
  int colonPos = json.indexOf(':', keyPos + keyToken.length());
  if (colonPos < 0) return "";
  int i = colonPos + 1;
  while (i < (int)json.length()) {
    char c = json.charAt(i);
    if (c != ' ' && c != '\t' && c != '\n' && c != '\r') break;
    i++;
  }
  if (i >= (int)json.length() || json.charAt(i) != '"') return "";
  int start = i + 1;
  int end = json.indexOf('"', start);
  if (end < 0) return "";
  return json.substring(start, end);
}

// The gateway ACK carries "doctor_endpoint". Save it in flash when it changes.
void applyDoctorConfigFromAck(const String& ack) {
  if (ack.indexOf("\"doctor_endpoint\"") < 0) return;  // ACK has no link config
  String endpoint = extractJsonStringField(ack, "doctor_endpoint");
  if (endpoint == doctorEndpoint) return;
  doctorEndpoint = endpoint;
  prefs.putString("doctor_ep", doctorEndpoint);
  if (doctorEndpoint.length() > 0) {
    Serial.printf("  -> [DOCTOR LINK] ESP32 will also post packets to %s\n", doctorEndpoint.c_str());
  } else {
    Serial.println("  -> [DOCTOR LINK] Disabled by gateway. Posting to the gateway only.");
  }
}

// ==============================================================================
// 10. CORE 1: PACKET AGGREGATION, SERIAL DIAGNOSTICS & WI-FI DISPATCH (2 HZ)
// ==============================================================================
void TaskWiFiTransmission(void* pvParameters) {
  (void)pvParameters;
  uint32_t packetSeq = 0;
  uint32_t lastWifiRetryMs = 0;

  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(500));  // 2 Hz independent request stream
    uint32_t buildStartUs = micros();
    packetSeq++;

    // Drain latest inter-core beat event if available
    ECGBeatEvent beatEvt;
    bool gotBeatFromQueue = (xQueueECG != NULL) && (xQueueReceive(xQueueECG, &beatEvt, 0) == pdTRUE);

    // Thread-safe snapshot of shared state (memcpy avoids volatile struct issues)
    SharedTelemetryState snap;
    portENTER_CRITICAL(&telemetryMux);
    memcpy(&snap, &gState, sizeof(SharedTelemetryState));
    gState.r_peak_recent = false;
    portEXIT_CRITICAL(&telemetryMux);

    // Determine active task stream dynamically based on connected sensors
    bool ecgActive = !snap.leads_off;
    bool ppgActive = snap.max30102_online && snap.finger_detected;

    const char* taskType = "ECG_ANALYSIS";
    int reqMemMb = 32;
    float computeUnits = 50.0f;

    if (ecgActive && ppgActive) {
      uint32_t slot = packetSeq % 3;
      if (slot == 0) {
        taskType = "ECG_ANALYSIS";
        computeUnits = 50.0f;
      } else if (slot == 1) {
        taskType = "PULSE_SPO2_PROCESS";
        computeUnits = 30.0f;
      } else {
        taskType = "VITALS_FUSION";
        reqMemMb = 64;
        computeUnits = 60.0f;
      }
    } else if (ppgActive) {
      taskType = "PULSE_SPO2_PROCESS";
      computeUnits = 30.0f;
    } else {
      taskType = "ECG_ANALYSIS";
      computeUnits = 50.0f;
    }

    // Build ECG waveform JSON array in chronological order
    String waveStr = "[";
    for (int i = 0; i < ECG_WINDOW_LEN; i++) {
      int idx = (snap.ecg_window_head + i) % ECG_WINDOW_LEN;
      waveStr += String(snap.ecg_window[idx]);
      if (i < ECG_WINDOW_LEN - 1) waveStr += ",";
    }
    waveStr += "]";

    // Measure edge device preparation time T_device (sampling window + framing)
    float framingMs = (float)(micros() - buildStartUs) / 1000.0f;
    float tDeviceMs = 4.0f + framingMs;  // 4.0 ms ADC cycle + packet framing overhead

    String reqId = "REQ-" + String(packetSeq);

    String jsonPayload = "{";
    jsonPayload += "\"request_id\":\"" + reqId + "\",";
    jsonPayload += "\"device_id\":\"" + String(DEVICE_ID) + "\",";
    jsonPayload += "\"patient_id\":\"" + String(PATIENT_ID) + "\",";
    jsonPayload += "\"timestamp_ms\":" + String(millis()) + ",";
    jsonPayload += "\"task_type\":\"" + String(taskType) + "\",";
    jsonPayload += "\"t_device_ms\":" + String(tDeviceMs, 2) + ",";
    jsonPayload += "\"buffered_count\":" + String(bufCount) + ",";
    jsonPayload += "\"measurements\":{";
    jsonPayload += "\"ecg_raw_adc\":" + String(snap.latest_raw_adc) + ",";
    jsonPayload += "\"ecg_rr_interval_ms\":" + String(snap.ecg_rr_interval_ms, 1) + ",";
    jsonPayload += "\"instant_bpm\":" + String(snap.ecg_instant_bpm, 1) + ",";
    jsonPayload += "\"r_peak_detected\":" + String((gotBeatFromQueue || snap.r_peak_recent) ? "true" : "false") + ",";
    jsonPayload += "\"leads_off_detected\":" + String(snap.leads_off ? "true" : "false") + ",";
    jsonPayload += "\"max30102_online\":" + String(snap.max30102_online ? "true" : "false") + ",";
    jsonPayload += "\"finger_detected\":" + String(snap.finger_detected ? "true" : "false") + ",";
    jsonPayload += "\"ir_raw\":" + String(snap.latest_ir_raw) + ",";
    jsonPayload += "\"pulse_bpm\":" + String(snap.pulse_bpm, 1) + ",";
    jsonPayload += "\"spo2_percent\":" + String(snap.spo2_percent, 1) + ",";
    jsonPayload += "\"perfusion_index\":" + String(snap.perfusion_index, 2) + ",";
    jsonPayload += "\"ecg_sample_window\":" + waveStr;
    jsonPayload += "},";
    jsonPayload += "\"qos_requirements\":{";
    jsonPayload += "\"max_acceptable_delay_ms\":200,";
    jsonPayload += "\"required_memory_mb\":" + String(reqMemMb) + ",";
    jsonPayload += "\"compute_units\":" + String(computeUnits, 1);
    jsonPayload += "}";
    jsonPayload += "}";

    // Always print live sensor values to Serial Monitor for instant verification
    Serial.printf("[%s | %s] ECG: %s (BPM=%.1f, RR=%.0fms, ADC=%u) | MAX30102: %s (SpO2=%.1f%%, Pulse=%.1f, IR=%lu)\n",
                  reqId.c_str(),
                  taskType,
                  snap.leads_off ? "LEADS_OFF" : "OK",
                  snap.ecg_instant_bpm,
                  snap.ecg_rr_interval_ms,
                  snap.latest_raw_adc,
                  !snap.max30102_online ? "I2C_OFFLINE" : (snap.finger_detected ? "FINGER_OK" : "NO_FINGER"),
                  snap.spo2_percent,
                  snap.pulse_bpm,
                  (unsigned long)snap.latest_ir_raw);

    // Non-blocking Wi-Fi reconnect if disconnected
    if (WiFi.status() != WL_CONNECTED) {
      setStatusLED(35, 25, 0);  // Amber: buffering offline
      enqueueOfflinePacket(jsonPayload, true, doctorEndpoint.length() > 0);
      Serial.printf("  -> [OFFLINE] Wi-Fi disconnected. Packet saved to Ring Buffer (%d/%d).\n",
                    bufCount, RING_BUFFER_CAPACITY);

      if (millis() - lastWifiRetryMs > 5000) {
        lastWifiRetryMs = millis();
        WiFi.reconnect();
      }
      continue;
    }

    // 1. Flush up to 2 buffered packets first if a link just recovered
    int flushed = 0;
    while (bufCount > 0 && flushed < 2) {
      BufferedPacket& pending = offlineBuffer[bufTail];
      bool gwOk = !pending.needGateway;
      bool docOk = !pending.needDoctor;

      if (!gwOk) {
        String resp;
        int code = 0;
        if (sendHttpPayload(String(GATEWAY_ENDPOINT), pending.json, &resp, &code)) {
          gwOk = true;
          applyDoctorConfigFromAck(resp);
          Serial.printf("  -> [BUFFER FLUSH] Gateway replay OK (%d queued).\n", bufCount);
        }
      }
      if (!docOk) {
        if (doctorEndpoint.length() == 0) {
          docOk = true;  // Link disabled: do not hold the packet for the doctor frontend
        } else {
          String resp;
          int code = 0;
          if (sendHttpPayload(doctorEndpoint, pending.json, &resp, &code)) {
            docOk = true;
            Serial.printf("  -> [BUFFER FLUSH] Doctor replay OK (%d queued).\n", bufCount);
          }
        }
      }

      if (gwOk && docOk) {
        pending.occupied = false;
        pending.needGateway = false;
        pending.needDoctor = false;
        pending.json = "";
        bufTail = (bufTail + 1) % RING_BUFFER_CAPACITY;
        bufCount--;
        flushed++;
      } else {
        pending.needGateway = !gwOk;
        pending.needDoctor = !docOk;
        break;
      }
    }

    // 2. Dispatch live telemetry packet to Local Gateway and learn the Doctor Frontend URL
    String response;
    int httpCode = 0;
    bool gatewayOk = sendHttpPayload(String(GATEWAY_ENDPOINT), jsonPayload, &response, &httpCode);
    if (gatewayOk) {
      applyDoctorConfigFromAck(response);
      Serial.printf("  -> [GATEWAY %d] %s\n", httpCode, response.c_str());
    } else {
      Serial.printf("  -> [GATEWAY UNREACHABLE (%d)] Check GATEWAY_ENDPOINT=%s\n",
                    httpCode, GATEWAY_ENDPOINT);
    }

    // 3. Mirror the same JSON packet to the Doctor Frontend (if the gateway configured a link)
    bool doctorOk = true;
    if (doctorEndpoint.length() > 0) {
      String docResponse;
      int docCode = 0;
      doctorOk = sendHttpPayload(doctorEndpoint, jsonPayload, &docResponse, &docCode);
      if (doctorOk) {
        Serial.printf("  -> [DOCTOR %d] %s\n", docCode, docResponse.c_str());
      } else {
        Serial.printf("  -> [DOCTOR UNREACHABLE (%d)] %s\n", docCode, doctorEndpoint.c_str());
      }
    }

    if (gatewayOk && doctorOk) {
      if (snap.leads_off && !snap.finger_detected) {
        setStatusLED(25, 0, 25);  // Purple: links OK, waiting for patient contact
      } else {
        setStatusLED(0, 35, 8);   // Green: Live vitals + ACK OK
      }
    } else {
      setStatusLED(35, 15, 0);    // Orange: at least one receiver unreachable, holding packet
      enqueueOfflinePacket(jsonPayload, !gatewayOk, !doctorOk);
      Serial.printf("  -> [LINK DEGRADED] Buffered locally (%d/%d) [gateway:%s doctor:%s]\n",
                    bufCount, RING_BUFFER_CAPACITY,
                    gatewayOk ? "OK" : "PENDING",
                    doctorOk ? "OK" : "PENDING");
    }
  }
}

// ==============================================================================
// 11. ARDUINO SETUP & INITIALIZATION
// ==============================================================================
void setup() {
  Serial.begin(115200);
  delay(400);

  setStatusLED(0, 10, 40);  // Blue during boot

  memset(&gState, 0, sizeof(SharedTelemetryState));
  for (int i = 0; i < ECG_WINDOW_LEN; i++) {
    gState.ecg_window[i] = 2048;
  }

  Serial.println("\n======================================================================");
  Serial.println(" LFNS Remote Health Tracking - ESP32-S3 Unified Dual-Core Edge Node");
  Serial.println(" Sensors: AD8232 ECG (GPIO 4,5,6) + MAX30102 Pulse/SpO2 (GPIO 8,9,10)");
  Serial.println("======================================================================");

  // 1. Configure AD8232 ECG Pins (Left Row: GPIO 4, 5, 6)
  pinMode(PIN_AD8232_LO_PLUS, INPUT);
  pinMode(PIN_AD8232_LO_MINUS, INPUT);
  analogReadResolution(12);                        // 12-bit ADC (0..4095)
  analogSetPinAttenuation(PIN_AD8232_OUTPUT, ADC_11db);  // 0V - ~3.3V full range

  // 2. Configure MAX30102 Hardware I2C Bus (Left Row: GPIO 8 SDA, GPIO 9 SCL, GPIO 10 INT)
  pinMode(PIN_MAX30102_INT, INPUT_PULLUP);
  Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL, 400000);   // 400 kHz Fast-Mode I2C

  // 3. Create single-slot inter-core mailbox queue for latest R-peak event
  xQueueECG = xQueueCreate(1, sizeof(ECGBeatEvent));

  // 3b. Load the saved Doctor Frontend link (pushed earlier by the gateway dashboard)
  prefs.begin("pms-link", false);
  doctorEndpoint = prefs.getString("doctor_ep", "");

  // 4. Connect to Wi-Fi (bounded wait so sensors start even if Wi-Fi is offline)
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASSWORD);
  Serial.printf("[WIFI] Connecting to SSID '%s'", WIFI_SSID);
  int attempts = 0;
  while (WiFi.status() != WL_CONNECTED && attempts < 16) {
    delay(400);
    Serial.print(".");
    attempts++;
  }
  Serial.println();

  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf("[WIFI] Connected! ESP32-S3 IP: %s | Target Gateway: %s\n",
                  WiFi.localIP().toString().c_str(), GATEWAY_ENDPOINT);
    if (doctorEndpoint.length() > 0) {
      Serial.printf("[DOCTOR LINK] Saved endpoint from gateway: %s\n", doctorEndpoint.c_str());
    }
  } else {
    Serial.println("[WIFI] Not connected yet. Sensors will run live on Serial & Ring Buffer while retrying Wi-Fi.");
  }

  // 5. Launch Dual-Core FreeRTOS Pipeline
  // Core 0: High-priority deterministic 250 Hz ECG ADC1 sampling & QRS detection
  xTaskCreatePinnedToCore(
    TaskECGSampling,
    "TaskECG",
    4096,
    NULL,
    3,
    &TaskECGHandle,
    0
  );

  // Core 1 (Priority 2): Continuous MAX30102 FIFO draining & SpO2/Pulse DSP
  xTaskCreatePinnedToCore(
    TaskMAX30102Polling,
    "TaskMAX30102",
    4096,
    NULL,
    2,
    &TaskPPGHandle,
    1
  );

  // Core 1 (Priority 1): JSON aggregation, Ring Buffer & HTTP POST to Gateway
  xTaskCreatePinnedToCore(
    TaskWiFiTransmission,
    "TaskWiFi",
    8192,
    NULL,
    1,
    &TaskWiFiHandle,
    1
  );

  Serial.println("[SYSTEM] All Dual-Core FreeRTOS tasks active.\n");
}

void loop() {
  // All real-time work executes inside pinned FreeRTOS tasks on Core 0 & Core 1
  vTaskDelay(pdMS_TO_TICKS(1000));
}
