
#include <WiFi.h>
#include <WiFiManager.h>
#include <Preferences.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include "esp_camera.h"

// ========================================
// MICROTRAP DIGITAL CONFIGURATION
// ========================================

const char* SERVER =
    "https://microtrap-digital.onrender.com";

const char* AP_NAME = "Microtrap-Digital";
const char* AP_PASSWORD = "12345678";

const int FLASH_LED = 4;

String machineID = "MT-001";

Preferences preferences;

bool cameraReady = false;

unsigned long lastHeartbeat = 0;
unsigned long lastReconnect = 0;

const unsigned long HEARTBEAT_INTERVAL = 10000;
const unsigned long RECONNECT_INTERVAL = 10000;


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

void setupWiFi(bool forcePortal = false) {

    digitalWrite(FLASH_LED, LOW);

    preferences.begin("microdigital", false);

    machineID = preferences.getString(
        "machine", "MT-001"
    );

    bool configured = preferences.getBool(
        "configured", false
    );

    WiFiManager wm;

    WiFiManagerParameter machineParameter(
        "machine",
        "Machine ID",
        machineID.c_str(),
        32
    );

    wm.addParameter(&machineParameter);

    wm.setTitle("Microtrap Digital");

    wm.setConnectTimeout(30);

    wm.setConfigPortalTimeout(300);

    Serial.println();
    Serial.println("==============================");
    Serial.println("MICROTRAP DIGITAL WIFI SETUP");
    Serial.println("==============================");
    Serial.println("Hotspot: Microtrap-Digital");
    Serial.println("Password: 12345678");
    Serial.println("Portal: http://192.168.4.1");

    bool connected;

    if (forcePortal || !configured) {

        connected = wm.startConfigPortal(
            AP_NAME,
            AP_PASSWORD
        );

    } else {

        connected = wm.autoConnect(
            AP_NAME,
            AP_PASSWORD
        );
    }

    if (!connected) {

        Serial.println("WiFi connection failed.");

        preferences.end();

        delay(3000);

        ESP.restart();
        return;
    }

    machineID = machineParameter.getValue();

    machineID.trim();
    machineID.toUpperCase();

    if (!validMachineID(machineID)) {

        Serial.println("Invalid Machine ID.");
        Serial.println("Send W to configure again.");

        machineID = "MT-001";
    }

    preferences.putString(
        "machine",
        machineID
    );

    preferences.putBool(
        "configured",
        true
    );

    preferences.end();

    WiFi.setAutoReconnect(true);

    Serial.println();
    Serial.println("==============================");
    Serial.println("WIFI CONNECTED");
    Serial.println("==============================");

    Serial.print("Network: ");
    Serial.println(WiFi.SSID());

    Serial.print("IP Address: ");
    Serial.println(WiFi.localIP());

    Serial.print("Machine ID: ");
    Serial.println(machineID);

    Serial.print("Server: ");
    Serial.println(SERVER);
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

        config.frame_size = FRAMESIZE_UXGA;
        config.jpeg_quality = 12;
        config.fb_location = CAMERA_FB_IN_PSRAM;

        Serial.println("PSRAM detected.");

    } else {

        config.frame_size = FRAMESIZE_VGA;
        config.jpeg_quality = 15;
        config.fb_location = CAMERA_FB_IN_DRAM;

        Serial.println("PSRAM not detected.");
    }

    esp_err_t error = esp_camera_init(&config);

    if (error != ESP_OK) {

        Serial.printf(
            "Camera initialization failed: 0x%x\n",
            error
        );

        return false;
    }

    Serial.println("Camera initialized successfully.");

    return true;
}


// ========================================
// CLOUD HEARTBEAT
// ========================================

void sendHeartbeat() {

    if (WiFi.status() != WL_CONNECTED) {

        Serial.println("WiFi not connected.");

        return;
    }

    WiFiClientSecure client;

    // Temporary prototype testing only.
    // HTTPS certificate verification is disabled.
    client.setInsecure();

    HTTPClient http;

    http.setConnectTimeout(15000);
    http.setTimeout(90000);

    String endpoint =
        String(SERVER) + "/api/heartbeat";

    Serial.println();
    Serial.print("Connecting to: ");
    Serial.println(endpoint);

    if (!http.begin(client, endpoint)) {

        Serial.println("HTTP initialization failed.");

        return;
    }

    http.addHeader(
        "Content-Type",
        "application/json"
    );

    String payload = "{";

    payload += "\"machine_id\":\"";
    payload += machineID;
    payload += "\",";

    payload += "\"role\":\"camera\",";

    payload += "\"camera_ready\":";
    payload += cameraReady ? "true" : "false";

    payload += "}";

    int responseCode = http.POST(payload);

    Serial.print("Heartbeat HTTP: ");
    Serial.println(responseCode);

    if (responseCode == 200) {

        Serial.println("SERVER CONNECTED");

        Serial.println(http.getString());

    } else if (responseCode > 0) {

        Serial.println("Server returned an error.");

        Serial.println(http.getString());

    } else {

        Serial.print("Connection error: ");

        Serial.println(
            HTTPClient::errorToString(responseCode)
        );
    }

    http.end();
}


// ========================================
// SETUP
// ========================================

void setup() {

    Serial.begin(115200);

    delay(1000);

    pinMode(FLASH_LED, OUTPUT);

    digitalWrite(FLASH_LED, LOW);

    Serial.println();
    Serial.println("==============================");
    Serial.println("MICROTRAP DIGITAL V1.0");
    Serial.println("==============================");

    WiFi.mode(WIFI_STA);

    setupWiFi();

    cameraReady = setupCamera();

    sendHeartbeat();

    lastHeartbeat = millis();
}


// ========================================
// MAIN LOOP
// ========================================

void loop() {

    if (Serial.available()) {

        char command = Serial.read();

        if (command == 'W' || command == 'w') {

            setupWiFi(true);

            sendHeartbeat();

            lastHeartbeat = millis();
        }

        if (command == '1') {

            digitalWrite(FLASH_LED, HIGH);

            Serial.println("Local flashlight ON");
        }

        if (command == '0') {

            digitalWrite(FLASH_LED, LOW);

            Serial.println("Local flashlight OFF");
        }
    }


    // AUTOMATIC WIFI RECONNECTION

    if (WiFi.status() != WL_CONNECTED) {

        digitalWrite(FLASH_LED, LOW);

        if (millis() - lastReconnect >=
            RECONNECT_INTERVAL) {

            lastReconnect = millis();

            Serial.println("Reconnecting WiFi...");

            WiFi.reconnect();
        }

        delay(100);
        return;
    }


    // SEND HEARTBEAT EVERY 10 SECONDS

    if (millis() - lastHeartbeat >=
        HEARTBEAT_INTERVAL) {

        sendHeartbeat();

        lastHeartbeat = millis();
    }

    delay(100);
}
