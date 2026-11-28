#include <Arduino.h>
#include <Wire.h>
#include <WiFi.h>
#include <time.h>
#include <esp_task_wdt.h>
#include <ArduinoOTA.h>
#include <Preferences.h>
#include <WebSocketsServer.h>
#include <ArduinoJson.h>
#include <Adafruit_ADS1X15.h>
#include <RTClib.h>
#include <QuickPID.h>

// 1. KONFIGURASI JARINGAN, PIN & WDT
const char* WIFI_SSID = "NAMA_WIFI_ANDA";
const char* WIFI_PASS = "PASSWORD_WIFI_ANDA";

#define USE_STATIC_IP false
IPAddress LOCAL_IP(192, 168, 1, 50);
IPAddress GATEWAY(192, 168, 1, 1);
IPAddress SUBNET(255, 255, 255, 0);
IPAddress PRIMARY_DNS(8, 8, 8, 8);

const int PIN_I2C_SDA = 8;
const int PIN_I2C_SCL = 9;
const int PIN_FLOW    = 4;   // YF-S201 via voltage divider 1k/2k
const int PIN_PWM     = 5;   // Gate Driver MOSFET

const int PWM_CHANNEL = 0;
const int PWM_FREQ    = 20000;
const int PWM_RES     = 10;
const int PWM_MAX     = 1023;
const int PWM_MIN_RUN = 350;

const uint32_t WDT_TIMEOUT_S         = 10;
const float    FLOW_PULSES_PER_L     = 450.0f;
const float    TARGET_VOLUME_L       = 14.5f;
const uint32_t MAX_CYCLE_DURATION_MS = 300000UL;
const float    DIVIDER_RATIO         = 2.0f;
const long     GMT_OFFSET_SEC        = 7 * 3600;

// 2. OBJEK PERIFERAL & SHARED STATE
Adafruit_ADS1115 ads;
RTC_DS3231 rtc;
WebSocketsServer webSocket(81);
Preferences prefs;

SemaphoreHandle_t stateMutex;
portMUX_TYPE pulseMux = portMUX_INITIALIZER_UNLOCKED;
volatile uint32_t pulseCount = 0;

struct NtpSyncData {
  bool pending = false;
  uint16_t year = 2026;
  uint8_t month = 1, day = 1, hour = 0, minute = 0, second = 0;
};

struct SystemState {
  float setpointBar = 3.0f;
  float kp = 180.0f, ki = 60.0f, kd = 2.0f;
  bool    autoSchedule = true;
  uint8_t sched1Hour = 7,  sched1Min = 0;
  uint8_t sched2Hour = 17, sched2Min = 0;
  float  pressureBar = 0.0f, flowLpm = 0.0f, totalVolL = 0.0f, pwmOutput = 0.0f;
  bool   pumpActive  = false, resetCycle = false, pidDirty = false;
  String rtcTimeStr  = "00:00:00";
  String statusMsg   = "STANDBY";
  NtpSyncData ntp;
} sys;

float pidInput = 0.0f, pidOutput = 0.0f, pidSetpoint = 3.0f;
QuickPID myPID(&pidInput, &pidOutput, &pidSetpoint);

// 3. FUNGSI HELPER (ISR, PWM, NVS, WDT)
void IRAM_ATTR flowPulseISR() {
  portENTER_CRITICAL_ISR(&pulseMux);
  pulseCount++;
  portEXIT_CRITICAL_ISR(&pulseMux);
}

void writePumpPWM(uint32_t duty) {
  duty = constrain(duty, 0, (uint32_t)PWM_MAX);
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcWrite(PIN_PWM, duty);
#else
  ledcWrite(PWM_CHANNEL, duty);
#endif
}

void initHardwareWDT() {
#if ESP_ARDUINO_VERSION_MAJOR >= 3
  esp_task_wdt_config_t wdt_config = {
    .timeout_ms = WDT_TIMEOUT_S * 1000,
    .idle_core_mask = 0,
    .trigger_panic = true
  };
  esp_task_wdt_reconfigure(&wdt_config);
#else
  esp_task_wdt_init(WDT_TIMEOUT_S, true);
#endif
}

void loadParamsNVS() {
  prefs.begin("irrig_cfg", true);
  sys.setpointBar  = prefs.getFloat("sp", 3.0f);
  sys.kp           = prefs.getFloat("kp", 180.0f);
  sys.ki           = prefs.getFloat("ki", 60.0f);
  sys.kd           = prefs.getFloat("kd", 2.0f);
  sys.autoSchedule = prefs.getBool("auto", true);
  sys.sched1Hour   = prefs.getUChar("s1h", 7);
  sys.sched1Min    = prefs.getUChar("s1m", 0);
  sys.sched2Hour   = prefs.getUChar("s2h", 17);
  sys.sched2Min    = prefs.getUChar("s2m", 0);
  prefs.end();
}

void saveParamsNVS() {
  prefs.begin("irrig_cfg", false);
  prefs.putFloat("sp", sys.setpointBar);
  prefs.putFloat("kp", sys.kp);
  prefs.putFloat("ki", sys.ki);
  prefs.putFloat("kd", sys.kd);
  prefs.putBool("auto", sys.autoSchedule);
  prefs.putUChar("s1h", sys.sched1Hour);
  prefs.putUChar("s1m", sys.sched1Min);
  prefs.putUChar("s2h", sys.sched2Hour);
  prefs.putUChar("s2m", sys.sched2Min);
  prefs.end();
}

// 4. CORE 1 TASK: SENSOR, RTC, PID & WDT (10 Hz)
void TaskControl(void* pvParameters) {
  esp_task_wdt_add(NULL);
  Wire.begin(PIN_I2C_SDA, PIN_I2C_SCL);
  Wire.setTimeOut(100);

  bool adsOk = ads.begin(0x48);
  if (adsOk) ads.setGain(GAIN_ONE);
  bool rtcOk = rtc.begin();
  if (rtcOk && rtc.lostPower()) rtc.adjust(DateTime(F(__DATE__), F(__TIME__)));

  pinMode(PIN_FLOW, INPUT);
  attachInterrupt(digitalPinToInterrupt(PIN_FLOW), flowPulseISR, FALLING);

#if ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcAttach(PIN_PWM, PWM_FREQ, PWM_RES);
#else
  ledcSetup(PWM_CHANNEL, PWM_FREQ, PWM_RES);
  ledcAttachPin(PIN_PWM, PWM_CHANNEL);
#endif
  writePumpPWM(0);

  myPID.SetOutputLimits(PWM_MIN_RUN, PWM_MAX);
  myPID.SetSampleTimeUs(100000);
  myPID.SetTunings(sys.kp, sys.ki, sys.kd);
  myPID.SetMode(QuickPID::Control::automatic);

  unsigned long lastFlowMs = millis(), lastRtcMs = 0, pumpStartMs = 0, faultStartMs = 0;
  int32_t lastTriggeredSlot = -1;
  float filteredP = 0.0f;
  bool prevPumpActive = false;

  TickType_t xLastWakeTime = xTaskGetTickCount();
  const TickType_t xFrequency = pdMS_TO_TICKS(100);

  for (;;) {
    esp_task_wdt_reset();
    unsigned long nowMs = millis();

    if (rtcOk && (nowMs - lastRtcMs >= 1000)) {
      lastRtcMs = nowMs;
      NtpSyncData syncCopy;
      if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(5)) == pdTRUE) {
        if (sys.ntp.pending) { syncCopy = sys.ntp; sys.ntp.pending = false; }
        xSemaphoreGive(stateMutex);
      }
      if (syncCopy.pending) {
        rtc.adjust(DateTime(syncCopy.year, syncCopy.month, syncCopy.day,
                            syncCopy.hour, syncCopy.minute, syncCopy.second));
      }
      DateTime nowRtc = rtc.now();
      char timeBuf[12];
      snprintf(timeBuf, sizeof(timeBuf), "%02d:%02d:%02d",
               nowRtc.hour(), nowRtc.minute(), nowRtc.second());
      int32_t currentMinKey = (int32_t)nowRtc.day() * 1440 + nowRtc.hour() * 60 + nowRtc.minute();

      if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(10)) == pdTRUE) {
        sys.rtcTimeStr = String(timeBuf);
        if (sys.autoSchedule && !sys.pumpActive && currentMinKey != lastTriggeredSlot) {
          bool hit1 = (nowRtc.hour() == sys.sched1Hour && nowRtc.minute() == sys.sched1Min);
          bool hit2 = (nowRtc.hour() == sys.sched2Hour && nowRtc.minute() == sys.sched2Min);
          if (hit1 || hit2) {
            lastTriggeredSlot = currentMinKey;
            sys.pumpActive = true;
            sys.resetCycle = true;
          }
        }
        xSemaphoreGive(stateMutex);
      }
    }

    float rawP = 0.0f;
    if (adsOk) {
      int16_t adc0 = ads.readADC_SingleEnded(0);
      float vSensor = ads.computeVolts(adc0) * DIVIDER_RATIO;
      rawP = max(0.0f, (vSensor - 0.5f) * (10.0f / 4.0f));
    }
    filteredP = (0.25f * rawP) + (0.75f * filteredP);

    float currentQ = sys.flowLpm, deltaVol = 0.0f;
    if (nowMs - lastFlowMs >= 500) {
      uint32_t pulses = 0;
      portENTER_CRITICAL(&pulseMux);
      pulses = pulseCount; pulseCount = 0;
      portEXIT_CRITICAL(&pulseMux);
      float dtMin = (nowMs - lastFlowMs) / 60000.0f;
      deltaVol = pulses / FLOW_PULSES_PER_L;
      currentQ = (dtMin > 0.0f) ? (deltaVol / dtMin) : 0.0f;
      lastFlowMs = nowMs;
    }

    bool active = false;
    String status = "STANDBY";
    if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(10)) == pdTRUE) {
      if (sys.pidDirty) { myPID.SetTunings(sys.kp, sys.ki, sys.kd); sys.pidDirty = false; }
      if (sys.resetCycle) { sys.totalVolL = 0.0f; pumpStartMs = nowMs; sys.resetCycle = false; }
      pidSetpoint = sys.setpointBar;
      active = sys.pumpActive;
      if (active && !prevPumpActive) pumpStartMs = nowMs;
      if (active) {
        sys.totalVolL += deltaVol;
        bool volReached  = (sys.totalVolL >= TARGET_VOLUME_L);
        bool timeReached = (nowMs - pumpStartMs >= MAX_CYCLE_DURATION_MS);
        if (volReached || timeReached) {
          sys.pumpActive = false; active = false;
          status = volReached ? "CYCLE_DONE_VOL" : "CYCLE_DONE_TIME";
        }
      }
      xSemaphoreGive(stateMutex);
    }
    prevPumpActive = active;

    if (active) {
      pidInput = filteredP;
      myPID.Compute();
      bool isClogged = (filteredP > 4.5f && currentQ < 0.3f);
      bool isDryRun  = (pidOutput >= (PWM_MAX - 10) && filteredP < 1.2f);
      if (isClogged || isDryRun) {
        if (faultStartMs == 0) faultStartMs = nowMs;
        if (nowMs - faultStartMs >= 5000) {
          writePumpPWM(0); active = false;
          status = isClogged ? "FAULT_CLOGGED" : "FAULT_DRY_OR_LEAK";
          if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(10)) == pdTRUE) {
            sys.pumpActive = false; xSemaphoreGive(stateMutex);
          }
        } else {
          writePumpPWM((uint32_t)pidOutput);
          status = isClogged ? "WARN_CLOGGED" : "WARN_LOW_PRESSURE";
        }
      } else {
        faultStartMs = 0; writePumpPWM((uint32_t)pidOutput); status = "OPTIMAL";
      }
    } else {
      faultStartMs = 0; pidOutput = 0.0f; writePumpPWM(0);
    }

    if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(10)) == pdTRUE) {
      sys.pressureBar = filteredP; sys.flowLpm = currentQ;
      sys.pwmOutput = pidOutput; sys.statusMsg = status;
      xSemaphoreGive(stateMutex);
    }
    vTaskDelayUntil(&xLastWakeTime, xFrequency);
  }
}

// 5. CORE 0 TASK: WIFI AUTO-RECONNECT, NTP, WEBSOCKET & OTA
void onWebSocketEvent(uint8_t num, WStype_t type, uint8_t* payload, size_t length) {
  if (type != WStype_TEXT) return;
  JsonDocument doc;
  if (deserializeJson(doc, payload, length) != DeserializationError::Ok) return;
  String cmd = doc["cmd"] | "";
  bool needSave = false;

  if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(20)) == pdTRUE) {
    if (cmd == "start") { sys.pumpActive = true; sys.resetCycle = true; }
    else if (cmd == "stop") { sys.pumpActive = false; }
    else if (cmd == "set_pid") {
      if (doc["sp"].is<float>()) sys.setpointBar = doc["sp"];
      if (doc["kp"].is<float>()) sys.kp = doc["kp"];
      if (doc["ki"].is<float>()) sys.ki = doc["ki"];
      if (doc["kd"].is<float>()) sys.kd = doc["kd"];
      sys.pidDirty = true; needSave = true;
    } else if (cmd == "set_schedule") {
      if (doc["auto"].is<bool>()) sys.autoSchedule = doc["auto"];
      if (doc["s1h"].is<int>())   sys.sched1Hour = constrain((int)doc["s1h"], 0, 23);
      if (doc["s1m"].is<int>())   sys.sched1Min  = constrain((int)doc["s1m"], 0, 59);
      if (doc["s2h"].is<int>())   sys.sched2Hour = constrain((int)doc["s2h"], 0, 23);
      if (doc["s2m"].is<int>())   sys.sched2Min  = constrain((int)doc["s2m"], 0, 59);
      needSave = true;
    }
    xSemaphoreGive(stateMutex);
  }
  if (needSave) saveParamsNVS();
}

void TaskNetwork(void* pvParameters) {
  WiFi.mode(WIFI_STA);
#if USE_STATIC_IP
  WiFi.config(LOCAL_IP, GATEWAY, SUBNET, PRIMARY_DNS);
#endif
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  bool servicesStarted = false, ntpSyncedOnce = false;
  unsigned long lastWifiCheckMs = 0, lastSendMs = 0;

  for (;;) {
    unsigned long nowMs = millis();
    if (WiFi.status() == WL_CONNECTED) {
      if (!servicesStarted) {
        ArduinoOTA.setHostname("esp32s3-irrigation");
        ArduinoOTA.begin();
        webSocket.begin();
        webSocket.onEvent(onWebSocketEvent);
        configTime(GMT_OFFSET_SEC, 0, "pool.ntp.org", "time.nist.gov");
        servicesStarted = true;
      }
      if (!ntpSyncedOnce) {
        struct tm ti;
        if (getLocalTime(&ti, 50)) {
          if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(20)) == pdTRUE) {
            sys.ntp.year = ti.tm_year + 1900; sys.ntp.month = ti.tm_mon + 1;
            sys.ntp.day = ti.tm_mday; sys.ntp.hour = ti.tm_hour;
            sys.ntp.minute = ti.tm_min; sys.ntp.second = ti.tm_sec;
            sys.ntp.pending = true; xSemaphoreGive(stateMutex);
          }
          ntpSyncedOnce = true;
        }
      }
      ArduinoOTA.handle();
      webSocket.loop();
      if (nowMs - lastSendMs >= 500) {
        lastSendMs = nowMs;
        JsonDocument doc;
        if (xSemaphoreTake(stateMutex, pdMS_TO_TICKS(10)) == pdTRUE) {
          doc["sp"] = round(sys.setpointBar * 100.0f) / 100.0f;
          doc["p"]  = round(sys.pressureBar * 100.0f) / 100.0f;
          doc["q"]  = round(sys.flowLpm * 100.0f) / 100.0f;
          doc["vol"] = round(sys.totalVolL * 100.0f) / 100.0f;
          doc["pwm"] = round((sys.pwmOutput / PWM_MAX) * 100.0f);
          doc["active"] = sys.pumpActive;
          doc["status"] = sys.statusMsg;
          doc["rtc"] = sys.rtcTimeStr;
          doc["auto"] = sys.autoSchedule;
          xSemaphoreGive(stateMutex);
        }
        String jsonStr; serializeJson(doc, jsonStr);
        webSocket.broadcastTXT(jsonStr);
      }
    } else if (nowMs - lastWifiCheckMs >= 10000) {
      lastWifiCheckMs = nowMs;
      WiFi.disconnect(); WiFi.begin(WIFI_SSID, WIFI_PASS);
    }
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

void setup() {
  Serial.begin(115200);
  initHardwareWDT();
  stateMutex = xSemaphoreCreateMutex();
  loadParamsNVS();
  xTaskCreatePinnedToCore(TaskControl, "TaskControl", 8192, NULL, 2, NULL, 1);
  xTaskCreatePinnedToCore(TaskNetwork, "TaskNetwork", 8192, NULL, 1, NULL, 0);
}

void loop() { vTaskDelay(pdMS_TO_TICKS(1000)); }
