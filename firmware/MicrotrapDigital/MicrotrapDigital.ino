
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
// MICROTRAP DIGITAL
// FAST CAMERA PREVIEW FIRMWARE
// ========================================

// SERVER CONFIGURATION

const char* SERVER =
    "https://microtrap-digital.onrender.com";

const char* AP_NAME = "Microtrap-Digital";
const char* AP_PASSWORD = "12345678";

constexpr uint8_t WIFI_SETUP_VERSION = 2;

const int FLASH_LED = 4;

String machineID = "MT-001";

Preferences preferences;

// ========================================
// CAMERA CONFIGURATION
// ========================================

bool cameraReady = false;
bool cloudConnected = false;

framesize_t captureSize = FRAMESIZE_VGA;

String previewToken;
String lastAttemptedCommand;

bool previewConfirmed = false;
bool previewAnnounced = false;

// ========================================
// OPTIMIZED TIMING
// ========================================

constexpr unsigned long PREVIEW_INTERVAL = 100;

constexpr unsigned long PREVIEW_RETRY_INTERVAL = 500;

constexpr unsigned long POLL_INTERVAL = 1000;

constexpr unsigned long CAMERA_RETRY_INTERVAL = 5000;

constexpr unsigned long RECONNECT_INTERVAL = 5000;

unsigned long previewInterval = PREVIEW_INTERVAL;

unsigned long lastPreview = 0;
unsigned long lastHeartbeat = 0;
unsigned long lastReconnect = 0;
unsigned long lastCameraAttempt = 0;

// ========================================
// PERFORMANCE MONITORING
// ========================================

unsigned long fpsStarted = 0;

unsigned long frameCount = 0;

unsigned long lastUploadTime = 0;

unsigned long frameFailures = 0;

// ========================================
// FLASHLIGHT SAFETY
// ========================================

constexpr int64_t FLASH_TIMEOUT_US = 20000000;

portMUX_TYPE flashLock =
    portMUX_INITIALIZER_UNLOCKED;

int64_t flashDeadline = 0;

bool flashTimerReady = false;

esp_timer_handle_t flashTimer;

// ========================================
// HTTP CLIENT
// ========================================

WiFiClientSecure cameraClient;

// ========================================
// CAMERA COMMAND STRUCTURE
// ========================================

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

// ========================================
// MACHINE ID VALIDATION
// ========================================

bool validMachineID(String value) {

    if (value.length() == 0 ||
        value.length() > 32) {

        return false;
    }

    for (unsigned int i = 0;
         i < value.length();
         i++) {

        char c = value[i];

        bool valid =
            (c >= 'A' && c <= 'Z') ||
            (c >= '0' && c <= '9') ||
            c == '-' ||
            c == '_';

        if (!valid) {

            return false;
        }
    }

    return true;
}

// ========================================
// WIFI STATUS
// ========================================

void printWiFiStatus() {

    Serial.println();

    Serial.println("WIFI CONNECTED");

    Serial.print("Network: ");
    Serial.println(WiFi.SSID());

    Serial.print("IP Address: ");
    Serial.println(WiFi.localIP());

    Serial.print("Signal: ");
    Serial.print(WiFi.RSSI());
    Serial.println(" dBm");

    Serial.print("Machine ID: ");
    Serial.println(machineID);

    Serial.print("Server: ");
    Serial.println(SERVER);
}

// ========================================
// CHECK WIFI SETUP COMMAND
// ========================================

bool wifiSetupRequested() {

    while (Serial.available()) {

        char command = Serial.read();

        if (command == 'W' ||
            command == 'w') {

            return true;
        }
    }

    return false;
}

// ========================================
// FAST SAVED WIFI CONNECTION
// ========================================

bool connectSavedWiFi() {

    Serial.println("Connecting saved WiFi...");

    WiFi.begin();

    unsigned long started = millis();

    while (millis() - started < 10000) {

        if (wifiSetupRequested()) {

            return false;
        }

        if (WiFi.status() == WL_CONNECTED) {

            return true;
        }

        delay(50);
    }

    return false;
}

// ========================================
// WIFI MANAGER
// ========================================

void setupWiFi(bool forcePortal) {

    bool needsSetup = true;

    if (preferences.begin("microdigital", false)) {

        lastAttemptedCommand =
            preferences.getString(
                "last-command", ""
            );

        machineID =
            preferences.getString(
                "machine", "MT-001"
            );

        needsSetup =
            preferences.getUChar(
                "wifi-setup-ver", 0
            ) != WIFI_SETUP_VERSION;

        preferences.end();
    }

    if (!validMachineID(machineID)) {

        machineID = "MT-001";
    }

    WiFi.mode(WIFI_STA);

    WiFi.setSleep(false);

    WiFi.setAutoReconnect(false);

    WiFi.setMinSecurity(WIFI_AUTH_OPEN);

    if (!forcePortal &&
        !needsSetup &&
        connectSavedWiFi()) {

        WiFi.setAutoReconnect(true);

        printWiFiStatus();

        return;
    }

    WiFi.disconnect(false, false, 1000);

    bool savedInPortal = false;

    bool connected = false;

    {

        WiFiManagerParameter machineParameter(
            "machine",
            "Machine ID",
            machineID.c_str(),
            32
        );

        WiFiManager wm;

        wm.addParameter(&machineParameter);

        wm.setTitle("Microtrap Digital");

        wm.setConnectTimeout(10);

        wm.setSaveConnectTimeout(15);

        wm.setConfigPortalTimeout(300);

        wm.setAPStaticIPConfig(
            IPAddress(192, 168, 4, 1),
            IPAddress(192, 168, 4, 1),
            IPAddress(255, 255, 255, 0)
        );

        wm.setAPCallback([](WiFiManager*) {

            Serial.println("WIFI SETUP REQUIRED");

            Serial.print("Hotspot: ");
            Serial.println(AP_NAME);

            Serial.print("Password: ");
            Serial.println(AP_PASSWORD);

            Serial.println(
                "Open http://192.168.4.1"
            );
        });

        wm.setSaveConfigCallback(
            [&savedInPortal]() {

                savedInPortal = true;
            }
        );

        connected = wm.startConfigPortal(
            AP_NAME,
            AP_PASSWORD
        );

        if (connected && savedInPortal) {

            String updatedID =
                machineParameter.getValue();

            updatedID.trim();

            updatedID.toUpperCase();

            if (validMachineID(updatedID)) {

                if (preferences.begin(
                    "microdigital", false)) {

                    bool machineSaved =
                        preferences.putString(
                            "machine",
                            updatedID
                        ) == updatedID.length();

                    bool versionSaved =
                        preferences.putUChar(
                            "wifi-setup-ver",
                            WIFI_SETUP_VERSION
                        ) == sizeof(uint8_t);

                    if (machineSaved &&
                        versionSaved) {

                        machineID = updatedID;
                    }

                    preferences.end();
                }

            } else {

                Serial.println(
                    "Invalid Machine ID"
                );
            }
        }
    }

    WiFi.mode(WIFI_STA);

    WiFi.setSleep(false);

    WiFi.setAutoReconnect(true);

    if (!connected ||
        WiFi.status() != WL_CONNECTED) {

        Serial.println(
            "WiFi connection failed. Retrying..."
        );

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

    Serial.println("Initializing camera...");

    camera_config_t config = {};

    config.ledc_channel = LEDC_CHANNEL_0;

    config.ledc_timer = LEDC_TIMER_0;

    // AI THINKER CAMERA PINOUT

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

    // ====================================
    // PSRAM OPTIMIZATION
    // ====================================

    if (psramFound()) {

        Serial.println("PSRAM DETECTED");

        captureSize = FRAMESIZE_UXGA;

        // Allocate buffers for full-size photos

        config.frame_size = FRAMESIZE_UXGA;

        config.jpeg_quality = 12;

        config.fb_count = 2;

        config.fb_location =
            CAMERA_FB_IN_PSRAM;

        config.grab_mode =
            CAMERA_GRAB_LATEST;

    } else {

        Serial.println("NO PSRAM DETECTED");

        captureSize = FRAMESIZE_VGA;

        config.frame_size = FRAMESIZE_VGA;

        config.jpeg_quality = 15;

        config.fb_count = 1;

        config.fb_location =
            CAMERA_FB_IN_DRAM;

        config.grab_mode =
            CAMERA_GRAB_WHEN_EMPTY;
    }

    esp_err_t error =
        esp_camera_init(&config);

    if (error != ESP_OK) {

        Serial.printf(
            "Camera initialization failed: 0x%x\n",
            error
        );

        Serial.println(
            esp_err_to_name(error)
        );

        return false;
    }

    sensor_t* sensor =
        esp_camera_sensor_get();

    if (sensor == nullptr) {

        esp_camera_deinit();

        return false;
    }

    // Start with fast preview resolution

    if (sensor->set_framesize(
        sensor, FRAMESIZE_QVGA) != 0) {

        esp_camera_deinit();

        return false;
    }

    sensor->set_quality(sensor, 20);

    Serial.println("CAMERA READY");

    Serial.println("Preview: 320 x 240");

    if (captureSize == FRAMESIZE_UXGA) {

        Serial.println(
            "Research capture: 1600 x 1200"
        );

    } else {

        Serial.println(
            "Research capture: 640 x 480"
        );
    }

    return true;
}

// ========================================
// FLASHLIGHT TIMEOUT
// ========================================

void checkFlashTimeout(void*) {

    portENTER_CRITICAL(&flashLock);

    if (flashDeadline &&
        esp_timer_get_time() >= flashDeadline) {

        flashDeadline = 0;

        gpio_set_level(GPIO_NUM_4, 0);
    }

    portEXIT_CRITICAL(&flashLock);
}

// ========================================
// FLASHLIGHT CONTROL
// ========================================

bool setFlashlight(bool enabled) {

    if (enabled && !flashTimerReady) {

        return false;
    }

    portENTER_CRITICAL(&flashLock);

    if (!enabled) {

        flashDeadline = 0;

    } else if (!flashDeadline) {

        flashDeadline =
            esp_timer_get_time() +
            FLASH_TIMEOUT_US;
    }

    gpio_set_level(
        GPIO_NUM_4,
        enabled ? 1 : 0
    );

    portEXIT_CRITICAL(&flashLock);

    return true;
}

bool flashlightOn() {

    portENTER_CRITICAL(&flashLock);

    bool enabled = flashDeadline != 0;

    portEXIT_CRITICAL(&flashLock);

    return enabled;
}

// ========================================
// HTTPS POST REQUEST
// ========================================

int post(
    const String& path,
    const char* contentType,
    const uint8_t* payload,
    size_t length,
    String* response,
    bool preview = false
) {

    if (WiFi.status() != WL_CONNECTED) {

        return -1;
    }

    static HTTPClient http;

    http.setReuse(true);

    cameraClient.setHandshakeTimeout(
        preview ? 2 : 7
    );

    http.setConnectTimeout(
        preview ? 1500 : 5000
    );

    http.setTimeout(
        preview ? 1800 : 7000
    );

    if (!http.begin(
        cameraClient,
        String(SERVER) + path
    )) {

        return -1;
    }

    http.addHeader(
        "Content-Type",
        contentType
    );

    unsigned long started = millis();

    int status = http.POST(
        const_cast<uint8_t*>(payload),
        length
    );

    if (status > 0) {

        String body = http.getString();

        if (status == 200 && response) {

            *response = body;
        }
    }

    http.end();

    lastUploadTime = millis() - started;

    if (status < 0) {

        cameraClient.stop();
    }

    if (!preview && status != 200) {

        Serial.printf(
            "POST %s | HTTP %d\n",
            path.c_str(),
            status
        );
    }

    return status;
}

// ========================================
// JSON POST REQUEST
// ========================================

int postJSON(
    const String& path,
    JsonDocument& document,
    String* response = nullptr
) {

    String body;

    serializeJson(document, body);

    return post(
        path,
        "application/json",
        reinterpret_cast<const uint8_t*>(
            body.c_str()
        ),
        body.length(),
        response
    );
}

// ========================================
// CAMERA API PATH
// ========================================

String cameraPath() {

    return "/api/device/cameras/" + machineID;
}

// ========================================
// CAPTURE CAMERA FRAME
// ========================================

camera_fb_t* captureFrame(
    framesize_t size,
    bool discardBuffered = true
) {

    if (!cameraReady) {

        return nullptr;
    }

    sensor_t* sensor =
        esp_camera_sensor_get();

    if (!sensor) {

        return nullptr;
    }

    bool changed =
        sensor->status.framesize != size;

    if (changed) {

        if (sensor->set_framesize(
            sensor, size) != 0) {

            return nullptr;
        }

        if (size == FRAMESIZE_QVGA) {

            sensor->set_quality(sensor, 20);

        } else {

            sensor->set_quality(sensor, 10);
        }
    }

    size_t width = 320;

    size_t height = 240;

    if (size == FRAMESIZE_UXGA) {

        width = 1600;

        height = 1200;

    } else if (size == FRAMESIZE_VGA) {

        width = 640;

        height = 480;
    }

    // Discard buffered images when switching
    // resolution or taking research evidence.

    int framesToDiscard =
        (changed || discardBuffered)
        ? (psramFound() ? 2 : 1)
        : 0;

    for (int attempt = 0;
         attempt < 8;
         attempt++) {

        camera_fb_t* frame =
            esp_camera_fb_get();

        if (!frame) {

            return nullptr;
        }

        if (framesToDiscard > 0) {

            framesToDiscard--;

            esp_camera_fb_return(frame);

            continue;
        }

        if (frame->width == width &&
            frame->height == height &&
            frame->format == PIXFORMAT_JPEG) {

            return frame;
        }

        esp_camera_fb_return(frame);
    }

    return nullptr;
}

// ========================================
// CLEAR PENDING COMMAND
// ========================================

void clearPending() {

    if (pending.photo) {

        esp_camera_fb_return(
            pending.photo
        );
    }

    pending = PendingCommand{};
}

// ========================================
// PROCESS CAMERA COMMAND
// ========================================

void startCommand(
    JsonObjectConst command,
    unsigned long requestStarted
) {

    String id = command["id"] | "";

    String action = command["action"] | "";

    unsigned long ttl =
        command["ttl_ms"] | 0UL;

    if (id.length() != 32 ||
        !ttl ||
        millis() - requestStarted >= ttl ||
        pending.id.length()) {

        return;
    }

    pending.id = id;

    pending.action = action;

    pending.started = requestStarted;

    pending.ttl = ttl;

    // Prevent duplicate execution

    if (id == lastAttemptedCommand) {

        pending.message =
            "Command already attempted.";

        return;
    }

    if (!preferences.begin(
        "microdigital", false)) {

        pending.message =
            "Command journal unavailable.";

        return;
    }

    bool saved =
        preferences.putString(
            "last-command", id
        ) == id.length();

    preferences.end();

    if (!saved) {

        pending.message =
            "Unable to save command journal.";

        return;
    }

    lastAttemptedCommand = id;

    Serial.print("CAMERA COMMAND: ");

    Serial.println(action);

    // ====================================
    // START LIVE PREVIEW
    // ====================================

    if (action == "start_preview") {

        if (cameraReady) {

            previewToken = id;

            previewConfirmed = false;

            previewAnnounced = false;

            pending.succeeded = true;

            frameCount = 0;

            frameFailures = 0;

            fpsStarted = millis();

            lastPreview = 0;

            Serial.println(
                "Starting fast preview..."
            );

        } else {

            pending.message =
                "Camera hardware unavailable.";
        }
    }

    // ====================================
    // STOP PREVIEW
    // ====================================

    else if (action == "stop_preview") {

        previewToken = "";

        previewConfirmed = false;

        previewAnnounced = false;

        pending.succeeded = true;

        Serial.println("PREVIEW STOPPED");
    }

    // ====================================
    // FLASHLIGHT
    // ====================================

    else if (
        action == "flash_on" ||
        action == "flash_off"
    ) {

        pending.succeeded = setFlashlight(
            action == "flash_on"
        );

        if (!pending.succeeded) {

            pending.message =
                "Flashlight timer unavailable.";
        }
    }

    // ====================================
    // HIGH RESOLUTION CAPTURE
    // ====================================

    else if (action == "capture") {

        Serial.println(
            "Capturing research photograph..."
        );

        pending.photo = captureFrame(
            captureSize, true
        );

        pending.succeeded =
            pending.photo != nullptr;

        if (pending.photo) {

            Serial.printf(
                "PHOTO: %u x %u | %u bytes\n",
                static_cast<unsigned int>(
                    pending.photo->width
                ),
                static_cast<unsigned int>(
                    pending.photo->height
                ),
                static_cast<unsigned int>(
                    pending.photo->len
                )
            );

        } else {

            pending.message =
                "Unable to capture research JPEG.";
        }

    } else {

        pending.message =
            "Unsupported camera command.";
    }
}

// ========================================
// SEND COMMAND RESULT
// ========================================

void sendPendingResult() {

    if (!pending.id.length()) {

        return;
    }

    if (millis() - pending.started >=
        pending.ttl) {

        Serial.println("COMMAND EXPIRED");

        if (pending.action == "start_preview" &&
            !previewConfirmed) {

            previewToken = "";
        }

        clearPending();

        return;
    }

    if (pending.lastAttempt &&
        millis() - pending.lastAttempt <
        POLL_INTERVAL) {

        return;
    }

    pending.lastAttempt = millis();

    int status;

    // Upload actual high-resolution image

    if (pending.photo) {

        status = post(
            cameraPath() +
            "/captures/" +
            pending.id,
            "image/jpeg",
            pending.photo->buf,
            pending.photo->len,
            nullptr
        );

        if (status == 400 ||
            status == 413 ||
            status == 415) {

            esp_camera_fb_return(
                pending.photo
            );

            pending.photo = nullptr;

            pending.succeeded = false;

            pending.message =
                "Research JPEG rejected.";

            pending.lastAttempt = 0;

            return;
        }

        if (status == 200) {

            Serial.println(
                "RESEARCH PHOTO UPLOADED"
            );
        }

    } else {

        JsonDocument result;

        result["status"] =
            pending.succeeded
            ? "completed"
            : "failed";

        result["message"] =
            pending.message;

        status = postJSON(
            cameraPath() +
            "/commands/" +
            pending.id +
            "/result",
            result
        );
    }

    if (status == 200 ||
        status == 403 ||
        status == 404 ||
        status == 409 ||
        status == 410) {

        if (pending.action ==
            "start_preview") {

            previewConfirmed =
                status == 200 &&
                pending.succeeded;

            if (previewConfirmed) {

                // Immediately request heartbeat
                // to announce preview readiness.

                lastHeartbeat =
                    millis() - POLL_INTERVAL;

                Serial.println(
                    "PREVIEW CONFIRMED"
                );

            } else {

                previewToken = "";
            }
        }

        Serial.printf(
            "Command result HTTP %d\n",
            status
        );

        clearPending();
    }
}

// ========================================
// SEND HEARTBEAT
// ========================================

void sendHeartbeat() {

    if (WiFi.status() != WL_CONNECTED) {

        cloudConnected = false;

        return;
    }

    JsonDocument heartbeat;

    heartbeat["machine_id"] =
        machineID;

    heartbeat["role"] =
        "camera";

    heartbeat["camera_ready"] =
        cameraReady;

    heartbeat["protocol"] = 1;

    heartbeat["flashlight"] =
        flashlightOn();

    heartbeat["preview_token"] =
        previewConfirmed
        ? previewToken
        : String();

    String response;

    unsigned long started = millis();

    int status = postJSON(
        "/api/heartbeat",
        heartbeat,
        &response
    );

    if (status != 200) {

        cloudConnected = false;

        return;
    }

    JsonDocument reply;

    if (deserializeJson(reply, response)) {

        cloudConnected = false;

        Serial.println(
            "Invalid server response"
        );

        return;
    }

    if (!(reply["ok"] | false) ||
        machineID !=
        (reply["machine_id"] | "")) {

        cloudConnected = false;

        return;
    }

    if (!cloudConnected) {

        cloudConnected = true;

        Serial.println("====================");

        Serial.println("RENDER CONNECTED");

        Serial.print("Machine: ");

        Serial.println(machineID);

        Serial.println(
            cameraReady
            ? "Camera: READY"
            : "Camera: NOT READY"
        );

        Serial.println("====================");
    }

    previewAnnounced =
        previewConfirmed;

    JsonObjectConst command =
        reply["command"].as<JsonObjectConst>();

    if (!command.isNull()) {

        startCommand(
            command,
            started
        );
    }
}

// ========================================
// FAST LIVE PREVIEW
// ========================================

void sendPreview() {

    if (!cameraReady ||
        !previewConfirmed ||
        !previewToken.length()) {

        return;
    }

    camera_fb_t* frame =
        captureFrame(
            FRAMESIZE_QVGA,
            false
        );

    if (!frame) {

        frameFailures++;

        previewInterval =
            PREVIEW_RETRY_INTERVAL;

        return;
    }

    int status = post(
        cameraPath() +
        "/preview/" +
        previewToken,
        "image/jpeg",
        frame->buf,
        frame->len,
        nullptr,
        true
    );

    esp_camera_fb_return(frame);

    if (status == 200) {

        frameCount++;

        previewInterval =
            PREVIEW_INTERVAL;

    } else {

        frameFailures++;

        previewInterval =
            PREVIEW_RETRY_INTERVAL;

        Serial.printf(
            "Preview upload failed: %d\n",
            status
        );
    }

    if (status == 409) {

        previewConfirmed = false;

        previewAnnounced = false;

        previewToken = "";

        Serial.println(
            "Preview session expired"
        );
    }

    // ====================================
    // DISPLAY REAL FRAME RATE
    // ====================================

    unsigned long elapsed =
        millis() - fpsStarted;

    if (elapsed >= 5000) {

        float fps =
            frameCount * 1000.0 /
            elapsed;

        Serial.printf(
            "Preview: %.1f FPS | "
            "Upload: %lu ms | "
            "RSSI: %ld dBm | "
            "Failed: %lu\n",
            fps,
            lastUploadTime,
            static_cast<long>(WiFi.RSSI()),
            frameFailures
        );

        fpsStarted = millis();

        frameCount = 0;

        frameFailures = 0;
    }
}

// ========================================
// RESET PREVIEW SESSION
// ========================================

void resetPreview() {

    previewConfirmed = false;

    previewAnnounced = false;

    previewToken = "";

    clearPending();

    previewInterval =
        PREVIEW_INTERVAL;
}

// ========================================
// SETUP
// ========================================

void setup() {

    Serial.begin(115200);

    Serial.println();

    Serial.println("========================");

    Serial.println("MICROTRAP DIGITAL");

    Serial.println("FAST CAMERA BUILD");

    Serial.println("========================");

    // Prototype TLS configuration.
    // Replace with certificate validation
    // before production deployment.

    cameraClient.setInsecure();

    // FLASHLIGHT

    pinMode(FLASH_LED, OUTPUT);

    digitalWrite(FLASH_LED, LOW);

    esp_timer_create_args_t timerConfig = {};

    timerConfig.callback =
        checkFlashTimeout;

    timerConfig.name =
        "flash-timeout";

    flashTimerReady =
        esp_timer_create(
            &timerConfig,
            &flashTimer
        ) == ESP_OK &&
        esp_timer_start_periodic(
            flashTimer,
            100000
        ) == ESP_OK;

    if (!flashTimerReady) {

        Serial.println(
            "Flashlight safety timer failed"
        );
    }

    // ====================================
    // INITIALIZE CAMERA FIRST
    // ====================================

    cameraReady = setupCamera();

    lastCameraAttempt = millis();

    // ====================================
    // CONNECT WIFI
    // ====================================

    setupWiFi(false);

    WiFi.setSleep(false);

    // ====================================
    // CONNECT SERVER IMMEDIATELY
    // ====================================

    if (WiFi.status() == WL_CONNECTED) {

        Serial.println(
            "Connecting to Render..."
        );

        sendHeartbeat();
    }

    lastHeartbeat = millis();

    Serial.println("SYSTEM STARTED");

    Serial.println("W = WiFi Setup");

    Serial.println("1 = Flashlight ON");

    Serial.println("0 = Flashlight OFF");

    Serial.println("T = Server Test");
}

// ========================================
// MAIN LOOP
// ========================================

void loop() {

    // ====================================
    // SERIAL COMMANDS
    // ====================================

    if (Serial.available()) {

        char command = Serial.read();

        if (command == 'W' ||
            command == 'w') {

            cameraClient.stop();

            setFlashlight(false);

            cloudConnected = false;

            resetPreview();

            setupWiFi(true);

            WiFi.setSleep(false);

            sendHeartbeat();

            lastHeartbeat = millis();

        } else if (command == '1') {

            Serial.println(
                setFlashlight(true)
                ? "Flashlight ON"
                : "Flashlight unavailable"
            );

        } else if (command == '0') {

            setFlashlight(false);

            Serial.println(
                "Flashlight OFF"
            );

        } else if (command == 'T' ||
                   command == 't') {

            sendHeartbeat();
        }
    }

    // ====================================
    // CAMERA RECOVERY
    // ====================================

    if (!cameraReady &&
        millis() - lastCameraAttempt >=
        CAMERA_RETRY_INTERVAL) {

        lastCameraAttempt = millis();

        Serial.println(
            "Retrying camera initialization..."
        );

        cameraReady = setupCamera();

        if (cameraReady) {

            lastHeartbeat =
                millis() - POLL_INTERVAL;
        }
    }

    // ====================================
    // WIFI RECOVERY
    // ====================================

    if (WiFi.status() != WL_CONNECTED) {

        cameraClient.stop();

        cloudConnected = false;

        setFlashlight(false);

        if (previewConfirmed ||
            pending.id.length()) {

            resetPreview();
        }

        if (millis() - lastReconnect >=
            RECONNECT_INTERVAL) {

            lastReconnect = millis();

            Serial.println(
                "Reconnecting WiFi..."
            );

            WiFi.reconnect();
        }

        delay(20);

        return;
    }

    // ====================================
    // HEARTBEAT AND COMMAND POLLING
    // ====================================

    if (millis() - lastHeartbeat >=
        POLL_INTERVAL) {

        lastHeartbeat = millis();

        sendHeartbeat();
    }

    // ====================================
    // PRIORITIZE RESEARCH CAPTURE
    // ====================================

    sendPendingResult();

    // ====================================
    // FAST PREVIEW UPLOAD
    // ====================================

    if (previewAnnounced &&
        previewConfirmed &&
        !pending.id.length() &&
        millis() - lastPreview >=
        previewInterval) {

        lastPreview = millis();

        sendPreview();
    }

    delay(5);
}
