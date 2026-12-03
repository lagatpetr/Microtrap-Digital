#include <WiFi.h>
#include <WiFiManager.h>
#include <Preferences.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include <ArduinoJson.h>
#include "driver/gpio.h"
#include "esp_err.h"
#include "esp_timer.h"
#include "esp_camera.h"

// ========================================
// MICROTRAP DIGITAL CONFIGURATION
// ========================================

const char* SERVER =
    "https://microtrap-digital.onrender.com";

const char* AP_NAME = "Microtrap-Digital";
const char* AP_PASSWORD = "12345678";
// Increment only when an upgrade needs the operator to confirm Wi-Fi again.
constexpr uint8_t WIFI_SETUP_VERSION = 2;

const int FLASH_LED = 4;

String machineID = "MT-001";

Preferences preferences;

bool cameraReady = false;
bool cloudConnected = false;
framesize_t captureSize = FRAMESIZE_VGA;
String previewToken;
String lastAttemptedCommand;
bool previewConfirmed = false;
bool previewAnnounced = false;
unsigned long lastPreview = 0;
constexpr unsigned long PREVIEW_INTERVAL = 400;
constexpr unsigned long PREVIEW_RETRY_INTERVAL = 1500;
unsigned long previewInterval = PREVIEW_INTERVAL;
constexpr unsigned long POLL_INTERVAL = 2500;
constexpr unsigned long CAMERA_START_DELAY = 3000;
constexpr unsigned long CAMERA_RETRY_INTERVAL = 15000;
constexpr int64_t FLASH_TIMEOUT_US = 20000000;
portMUX_TYPE flashLock = portMUX_INITIALIZER_UNLOCKED;
int64_t flashDeadline = 0;
bool flashTimerReady = false;
esp_timer_handle_t flashTimer;

struct PendingCommand {
    String id;
    String action;
    String message;
    bool succeeded = false;
    unsigned long started = 0;
    unsigned long ttl = 0;
    unsigned long lastAttempt = 0;
    camera_fb_t* photo = nullptr;
};

PendingCommand pending;

unsigned long lastHeartbeat = 0;
unsigned long lastReconnect = 0;
unsigned long lastCameraAttempt = 0;
bool cameraAttempted = false;

const unsigned long RECONNECT_INTERVAL = 10000;
WiFiClientSecure cameraClient;


// ========================================
// MACHINE ID VALIDATION
// ========================================

bool validMachineID(String value) {

    if (value.length() == 0 || value.length() > 32) {
        return false;
    }

    for (unsigned int i = 0; i < value.length(); i++) {

        char c = value[i];

        bool valid =
            (c >= 'A' && c <= 'Z') ||
            (c >= '0' && c <= '9') ||
            c == '-' || c == '_';

        if (!valid) {
            return false;
        }
    }

    return true;
}

// ========================================
// WIFI MANAGER
// ========================================

bool wifiSetupRequested() {
    while (Serial.available()) {
        const char command = Serial.read();
        if (command == 'W' || command == 'w') {
            return true;
        }
    }
    return false;
}

bool connectSavedWiFi() {
    Serial.println("Trying saved Wi-Fi. Send W now to open Wi-Fi setup.");
    const unsigned long started = millis();
    WiFi.begin();
    while (millis() - started < 15000) {
        if (wifiSetupRequested()) {
            return false;
        }
        // Also give the operator time to interrupt a fast automatic connection.
        if (WiFi.status() == WL_CONNECTED && millis() - started >= 3000) {
            return true;
        }
        delay(50);
    }
    return false;
}

void printWiFiStatus() {
    Serial.printf("Wi-Fi connected: %s | IP: %s | Signal: %ld dBm\n",
                  WiFi.SSID().c_str(), WiFi.localIP().toString().c_str(), static_cast<long>(WiFi.RSSI()));
    Serial.printf("Machine ID: %s | Render: %s\n", machineID.c_str(), SERVER);
}

void setupWiFi(bool forcePortal) {
    bool needsSetup = true;
    if (preferences.begin("microdigital", false)) {
        lastAttemptedCommand = preferences.getString("last-command", "");
        machineID = preferences.getString("machine", "MT-001");
        needsSetup = preferences.getUChar("wifi-setup-ver", 0) != WIFI_SETUP_VERSION;
        preferences.end();
    }
    if (!validMachineID(machineID)) {
        machineID = "MT-001";
    }

    WiFi.mode(WIFI_STA);
    WiFi.setMinSecurity(WIFI_AUTH_OPEN);
    WiFi.setAutoReconnect(false);
    if (!forcePortal && !needsSetup && connectSavedWiFi()) {
        WiFi.setAutoReconnect(true);
        printWiFiStatus();
        return;
    }
    // Stop association in progress as well as an established connection.
    // Keep the stored credentials for retry if the portal closes without a save.
    WiFi.disconnect(false, false, 1000);

    bool savedInPortal = false;
    bool connected;
    {
        WiFiManagerParameter machineParameter("machine", "Machine ID", machineID.c_str(), 32);
        WiFiManager wm;
        wm.addParameter(&machineParameter);
        wm.setTitle("Microtrap Digital");
        wm.setConnectTimeout(15);
        wm.setSaveConnectTimeout(20);
        wm.setConfigPortalTimeout(300);
        wm.setAPStaticIPConfig(IPAddress(192, 168, 4, 1), IPAddress(192, 168, 4, 1),
                               IPAddress(255, 255, 255, 0));
        wm.setAPCallback([](WiFiManager*) {
            Serial.printf("Setup hotspot: %s | Password: %s\n", AP_NAME, AP_PASSWORD);
            Serial.println("Join the hotspot and open http://192.168.4.1");
        });
        wm.setSaveConfigCallback([&savedInPortal]() { savedInPortal = true; });

        Serial.println("Opening Wi-Fi setup.");
        connected = wm.startConfigPortal(AP_NAME, AP_PASSWORD);

        if (connected && savedInPortal) {
            String updatedID = machineParameter.getValue();
            updatedID.trim();
            updatedID.toUpperCase();
            if (!validMachineID(updatedID)) {
                Serial.printf("Invalid Machine ID. Keeping %s. Send W to try again.\n", machineID.c_str());
            } else if (preferences.begin("microdigital", false)) {
                if (preferences.putString("machine", updatedID) == updatedID.length() &&
                    preferences.putUChar("wifi-setup-ver", WIFI_SETUP_VERSION) == sizeof(uint8_t)) {
                    machineID = updatedID;
                } else {
                    Serial.println("Unable to save the Machine ID and setup status.");
                }
                preferences.end();
            } else {
                Serial.println("Unable to open saved device settings.");
            }
        }
    }

    WiFi.mode(WIFI_STA);
    WiFi.setAutoReconnect(true);
    if (!connected || WiFi.status() != WL_CONNECTED) {
        Serial.println("Wi-Fi setup ended without a connection. Retrying saved Wi-Fi. Send W to reopen setup.");
        WiFi.begin();
        return;
    }

    printWiFiStatus();
}


// ========================================
// CAMERA INITIALIZATION
// AI THINKER ESP32-CAM
// ========================================

bool setupCamera() {

    camera_config_t config = {};

    config.ledc_channel = LEDC_CHANNEL_0;
    config.ledc_timer = LEDC_TIMER_0;

    config.pin_d0 = 5;
    config.pin_d1 = 18;
    config.pin_d2 = 19;
    config.pin_d3 = 21;

    config.pin_d4 = 36;
    config.pin_d5 = 39;
    config.pin_d6 = 34;
    config.pin_d7 = 35;

    config.pin_xclk = 0;
    config.pin_pclk = 22;
    config.pin_vsync = 25;
    config.pin_href = 23;

    config.pin_sccb_sda = 26;
    config.pin_sccb_scl = 27;

    config.pin_pwdn = 32;
    config.pin_reset = -1;

    config.xclk_freq_hz = 20000000;

    config.pixel_format = PIXFORMAT_JPEG;

    config.grab_mode = CAMERA_GRAB_WHEN_EMPTY;

    config.fb_count = 1;

    if (psramFound()) {

        captureSize = FRAMESIZE_UXGA;
        config.frame_size = captureSize;
        config.jpeg_quality = 12;
        config.fb_location = CAMERA_FB_IN_PSRAM;

        Serial.println("PSRAM detected.");

    } else {

        config.frame_size = captureSize;
        config.jpeg_quality = 15;
        config.fb_location = CAMERA_FB_IN_DRAM;

        Serial.println("PSRAM not detected.");
    }

    esp_err_t error = esp_camera_init(&config);

    if (error != ESP_OK) {

        Serial.printf(
            "Camera initialization failed: 0x%x (%s). The board will retry automatically.\n",
            error,
            esp_err_to_name(error)
        );

        return false;
    }

    Serial.println("Camera initialized successfully.");

    return true;
}


// The timer task can turn the light off during a blocking network request.
void checkFlashTimeout(void*) {
    portENTER_CRITICAL(&flashLock);
    if (flashDeadline && esp_timer_get_time() >= flashDeadline) {
        flashDeadline = 0;
        gpio_set_level(GPIO_NUM_4, 0);
    }
    portEXIT_CRITICAL(&flashLock);
}

bool setFlashlight(bool enabled) {
    if (enabled && !flashTimerReady) {
        return false;
    }
    portENTER_CRITICAL(&flashLock);
    if (!enabled) {
        flashDeadline = 0;
    } else if (!flashDeadline) {
        flashDeadline = esp_timer_get_time() + FLASH_TIMEOUT_US;
    }
    gpio_set_level(GPIO_NUM_4, enabled ? 1 : 0);
    portEXIT_CRITICAL(&flashLock);
    return true;
}

bool flashlightOn() {
    portENTER_CRITICAL(&flashLock);
    bool enabled = flashDeadline != 0;
    portEXIT_CRITICAL(&flashLock);
    return enabled;
}

int post(const String& path, const char* contentType, const uint8_t* payload,
         size_t length, String* response, bool preview = false) {
    // Machine-ID-only prototype transport. Provision TLS trust before production.
    cameraClient.setHandshakeTimeout(preview ? 2 : 7);
    static HTTPClient http;
    http.setReuse(true);
    http.setConnectTimeout(preview ? 2000 : 5000);
    http.setTimeout(preview ? 2200 : 7000);
    if (!http.begin(cameraClient, String(SERVER) + path)) {
        if (!preview) Serial.println("HTTP initialization failed.");
        return -1;
    }
    http.addHeader("Content-Type", contentType);
    int status = http.POST(const_cast<uint8_t*>(payload), length);
    if (status > 0) {
        // Consume the small JSON response before reusing the TLS connection.
        String body = http.getString();
        if (status == 200 && response) *response = body;
    }
    http.end();
    if (status < 0) cameraClient.stop();
    if (status < 0 && !preview) {
        Serial.printf("POST %s could not reach Render (%d: %s).\n", path.c_str(), status,
                      HTTPClient::errorToString(status).c_str());
    } else if (status != 200 && !preview) {
        Serial.printf("POST %s returned HTTP %d\n", path.c_str(), status);
    }
    return status;
}

int postJSON(const String& path, JsonDocument& document, String* response = nullptr) {
    String body;
    serializeJson(document, body);
    return post(path, "application/json", reinterpret_cast<const uint8_t*>(body.c_str()),
                body.length(), response);
}

String cameraPath() {
    return "/api/device/cameras/" + machineID;
}

camera_fb_t* captureFrame(framesize_t size, bool discardBuffered = true) {
    if (!cameraReady) {
        return nullptr;
    }
    sensor_t* sensor = esp_camera_sensor_get();
    if (!sensor) {
        return nullptr;
    }
    bool changed = sensor->status.framesize != size;
    if (changed && sensor->set_framesize(sensor, size) != 0) {
        return nullptr;
    }
    const size_t width = size == FRAMESIZE_UXGA ? 1600 : size == FRAMESIZE_VGA ? 640 : 320;
    const size_t height = size == FRAMESIZE_UXGA ? 1200 : size == FRAMESIZE_VGA ? 480 : 240;
    for (int attempt = 0; attempt < 4; attempt++) {
        camera_fb_t* frame = esp_camera_fb_get();
        if (!frame) {
            return nullptr;
        }
        // Evidence and resolution changes need a fresh exposure.
        if ((attempt > 0 || (!changed && !discardBuffered)) &&
            frame->width == width && frame->height == height &&
            frame->format == PIXFORMAT_JPEG) {
            return frame;
        }
        esp_camera_fb_return(frame);
    }
    return nullptr;
}

void clearPending() {
    if (pending.photo) {
        esp_camera_fb_return(pending.photo);
    }
    pending = PendingCommand{};
}

void startCommand(JsonObjectConst command, unsigned long requestStarted) {
    String id = command["id"] | "";
    String action = command["action"] | "";
    unsigned long ttl = command["ttl_ms"] | 0UL;
    if (id.length() != 32 || !ttl || millis() - requestStarted >= ttl || pending.id.length()) {
        return;
    }
    pending.id = id;
    pending.action = action;
    pending.started = requestStarted;
    pending.ttl = ttl;

    if (id == lastAttemptedCommand) {
        pending.message = "Camera restarted before it could confirm the command.";
        return;
    }
    if (!preferences.begin("microdigital", false)) {
        pending.message = "Unable to open command journal.";
        return;
    }
    const bool saved = preferences.putString("last-command", id) == id.length();
    preferences.end();
    if (!saved) {
        pending.message = "Unable to save command journal.";
        return;
    }
    lastAttemptedCommand = id;

    if (action == "start_preview") {
        if (cameraReady) {
            previewToken = id;
            previewConfirmed = false;
            previewAnnounced = false;
            pending.succeeded = true;
        } else {
            pending.message = "Camera hardware unavailable.";
        }
    } else if (action == "stop_preview") {
        previewToken = "";
        previewConfirmed = false;
        previewAnnounced = false;
        pending.succeeded = true;
    } else if (action == "flash_on" || action == "flash_off") {
        pending.succeeded = setFlashlight(action == "flash_on");
        pending.message = pending.succeeded ? "" : "Flashlight safety timer unavailable.";
    } else if (action == "capture") {
        pending.photo = captureFrame(captureSize);
        pending.succeeded = pending.photo != nullptr;
        if (!pending.succeeded) {
            pending.message = "Camera could not acquire a research JPEG.";
        }
    } else {
        pending.message = "Unsupported camera command.";
    }

    Serial.printf("Command %s %s\n", id.c_str(), action.c_str());
}

void sendPendingResult() {
    if (!pending.id.length()) {
        return;
    }
    if (millis() - pending.started >= pending.ttl) {
        Serial.printf("Command %s expired\n", pending.id.c_str());
        if (pending.action == "start_preview" && !previewConfirmed) {
            previewToken = "";
        }
        clearPending();
        return;
    }
    if (pending.lastAttempt && millis() - pending.lastAttempt < POLL_INTERVAL) {
        return;
    }
    pending.lastAttempt = millis();
    int status;
    if (pending.photo) {
        status = post(cameraPath() + "/captures/" + pending.id, "image/jpeg",
                      pending.photo->buf, pending.photo->len, nullptr);
        if (status == 400 || status == 413 || status == 415) {
            esp_camera_fb_return(pending.photo);
            pending.photo = nullptr;
            pending.succeeded = false;
            pending.message = "Research JPEG rejected by server.";
            pending.lastAttempt = 0;
            return;
        }
    } else {
        JsonDocument result;
        result["status"] = pending.succeeded ? "completed" : "failed";
        result["message"] = pending.message;
        status = postJSON(cameraPath() + "/commands/" + pending.id + "/result", result);
    }
    if (status == 200 || status == 403 || status == 404 || status == 409 || status == 410) {
        if (pending.action == "start_preview") {
            previewConfirmed = status == 200 && pending.succeeded;
            if (!previewConfirmed) {
                previewToken = "";
            }
        }
        Serial.printf("Command %s response HTTP %d\n", pending.id.c_str(), status);
        clearPending();
    }
}

void sendHeartbeat() {
    if (WiFi.status() != WL_CONNECTED) {
        cloudConnected = false;
        return;
    }
    JsonDocument heartbeat;
    heartbeat["machine_id"] = machineID;
    heartbeat["role"] = "camera";
    heartbeat["camera_ready"] = cameraReady;
    heartbeat["protocol"] = 1;
    heartbeat["flashlight"] = flashlightOn();
    heartbeat["preview_token"] = previewConfirmed ? previewToken : String();
    String response;
    unsigned long started = millis();
    int status = postJSON("/api/heartbeat", heartbeat, &response);
    if (status != 200) {
        cloudConnected = false;
        return;
    }
    JsonDocument reply;
    if (deserializeJson(reply, response) || !(reply["ok"] | false) ||
        machineID != (reply["machine_id"] | "")) {
        cloudConnected = false;
        Serial.println("Render heartbeat was not confirmed. Check for a Wi-Fi browser sign-in page.");
        return;
    }
    if (!cloudConnected) {
        Serial.printf("Render heartbeat accepted for %s (HTTP 200).\n", machineID.c_str());
        cloudConnected = true;
    }
    previewAnnounced = previewConfirmed;
    JsonObjectConst command = reply["command"].as<JsonObjectConst>();
    if (!command.isNull()) {
        startCommand(command, started);
    }
}

void sendPreview() {
    camera_fb_t* frame = captureFrame(FRAMESIZE_QVGA, false);
    if (!frame) {
        previewInterval = PREVIEW_RETRY_INTERVAL;
        return;
    }
    int status = post(cameraPath() + "/preview/" + previewToken, "image/jpeg",
                      frame->buf, frame->len, nullptr, true);
    esp_camera_fb_return(frame);
    previewInterval = status == 200 ? PREVIEW_INTERVAL : PREVIEW_RETRY_INTERVAL;
    if (status == 409) {
        previewConfirmed = false;
        previewAnnounced = false;
        previewToken = "";
    }
}

void setup() {
    Serial.begin(115200);
    cameraClient.setInsecure();
    pinMode(FLASH_LED, OUTPUT);
    digitalWrite(FLASH_LED, LOW);
    esp_timer_create_args_t timerConfig = {};
    timerConfig.callback = checkFlashTimeout;
    timerConfig.name = "flash-timeout";
    flashTimerReady = esp_timer_create(&timerConfig, &flashTimer) == ESP_OK &&
                      esp_timer_start_periodic(flashTimer, 100000) == ESP_OK;
    if (!flashTimerReady) {
        Serial.println("Flashlight disabled: safety timer failed to start.");
    }

    Serial.println("Microtrap Digital | ESP32-CAM");
    setupWiFi(false);
    lastCameraAttempt = millis();
    lastHeartbeat = millis() - POLL_INTERVAL;
}

void loop() {
    if (Serial.available()) {
        char command = Serial.read();
        if (command == 'W' || command == 'w') {
            cameraClient.stop();
            setFlashlight(false);
            cloudConnected = false;
            clearPending();
            previewConfirmed = false;
            previewAnnounced = false;
            previewToken = "";
            setupWiFi(true);
            sendHeartbeat();
            lastHeartbeat = millis();
        } else if (command == '1' || command == '0') {
            Serial.println(setFlashlight(command == '1') ?
                           (command == '1' ? "Local flashlight ON" : "Local flashlight OFF") :
                           "Flashlight safety timer unavailable.");
        }
    }

    if (WiFi.status() != WL_CONNECTED) {
        if (cameraClient.connected()) cameraClient.stop();
        cloudConnected = false;
        setFlashlight(false);
        if (millis() - lastReconnect >= RECONNECT_INTERVAL) {
            lastReconnect = millis();
            Serial.println("Reconnecting Wi-Fi...");
            WiFi.reconnect();
        }
        delay(100);
        return;
    }

    if (millis() - lastHeartbeat >= POLL_INTERVAL) {
        lastHeartbeat = millis();
        sendHeartbeat();
    }
    const unsigned long retryInterval = cameraAttempted ? CAMERA_RETRY_INTERVAL : CAMERA_START_DELAY;
    if (!cameraReady && millis() - lastCameraAttempt >= retryInterval) {
        cameraReady = setupCamera();
        cameraAttempted = true;
        lastCameraAttempt = millis();
    }
    sendPendingResult();
    if (previewAnnounced && !pending.id.length() && millis() - lastPreview >= previewInterval) {
        lastPreview = millis();
        sendPreview();
    }
    delay(20);
}
