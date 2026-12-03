#include <ArduinoJson.h>
#include <HTTPClient.h>
#include <Keypad.h>
#include <LiquidCrystal_I2C.h>
#include <Preferences.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <WiFiManager.h>
#include <Wire.h>
#include <driver/gpio.h>
#include <esp_system.h>
#include <esp_timer.h>
#include <time.h>
#include "ControllerMessages.h"
#include "RenderCA.h"

constexpr char SERVER[] = "https://microtrap-digital.onrender.com";
constexpr char SETUP_SSID[] = "Microtrap-Setup";
constexpr char SETUP_PASSWORD[] = "12345678";
constexpr gpio_num_t RELAYS[] = {GPIO_NUM_32, GPIO_NUM_33};
const byte ROWS = 4;
const byte COLS = 4;
char keys[ROWS][COLS] = {
    {'D', 'C', 'B', 'A'},
    {'#', '9', '6', '3'},
    {'0', '8', '5', '2'},
    {'*', '7', '4', '1'}
};
byte rowPins[ROWS] = {13, 14, 26, 4};
byte colPins[COLS] = {18, 19, 23, 25};
Keypad keypad = Keypad(makeKeymap(keys), rowPins, colPins, ROWS, COLS);
constexpr uint8_t LCD_PRIMARY_ADDRESS = 0x27;
constexpr uint8_t LCD_ALTERNATE_ADDRESS = 0x3F;
constexpr uint8_t LCD_COLUMNS = 16;
constexpr uint8_t LCD_ROWS = 2;
constexpr unsigned long LCD_REFRESH_MS = 3000;
constexpr uint32_t RELAY_ON = HIGH;
constexpr uint32_t RELAY_OFF = LOW;
constexpr unsigned long MAX_RUN_TIME = 10000;
constexpr unsigned long REMOTE_LINK_LIMIT_MS = 8000;
constexpr unsigned long POLL_MS = 1600;
constexpr unsigned long PRESENCE_MS = 10000;

LiquidCrystal_I2C lcd27(LCD_PRIMARY_ADDRESS, LCD_COLUMNS, LCD_ROWS);
LiquidCrystal_I2C lcd3F(LCD_ALTERNATE_ADDRESS, LCD_COLUMNS, LCD_ROWS);
LiquidCrystal_I2C* lcd = nullptr;
uint8_t lcdAddress = 0;
unsigned long lastLCDProbe = 0;
unsigned long lastLCDRefresh = 0;
QueueHandle_t boardQueue, cloudQueue, requests;
esp_timer_handle_t pumpTimer;
bool pumpTimerReady = false;
portMUX_TYPE pumpLock = portMUX_INITIALIZER_UNLOCKED;
uint8_t activePump = 0;
unsigned long pumpStart = 0;
unsigned long lastCloudContact = 0;
bool remotePump = false;
bool timedOut = false;
bool connectionChanged = false;
BoardState state = {};
CloudState cloud = {};
bool captureRequested = false;
bool controllerCloudReady = false;
unsigned long captureRequestedAt = 0;
char captureBaseline[33] = {};
char shownPhoto[33] = {};
char notice[17] = {};
unsigned long noticeAt = 0;
String lastTop, lastBottom;

void relaysOff() {
    for (gpio_num_t pin : RELAYS) gpio_set_level(pin, RELAY_OFF);
    activePump = 0;
    remotePump = false;
}

void stopForConnectionChange() {
    portENTER_CRITICAL(&pumpLock);
    relaysOff();
    connectionChanged = true;
    lastCloudContact = 0;
    portEXIT_CRITICAL(&pumpLock);
}

void pumpCutoff(void*) {
    portENTER_CRITICAL(&pumpLock);
    const unsigned long now = millis();
    if (activePump && (now - pumpStart >= MAX_RUN_TIME ||
                      (remotePump && now - lastCloudContact >= REMOTE_LINK_LIMIT_MS))) {
        relaysOff();
        timedOut = true;
    }
    portEXIT_CRITICAL(&pumpLock);
}

void showNotice(const char* message) {
    strlcpy(notice, message, sizeof(notice));
    noticeAt = millis();
}

bool pumpAction(const char* action, bool remote) {
    bool accepted = true;
    portENTER_CRITICAL(&pumpLock);
    if (strcmp(action, "stop") == 0 || strcmp(action, "standby") == 0) {
        relaysOff();
    } else if (strcmp(action, "enable") == 0) {
        state.enabled = true;
    } else if (activePump) {
        accepted = false;
    } else if (strcmp(action, "select_1") == 0 || strcmp(action, "select_2") == 0) {
        state.selected = action[7] - '0';
    } else {
        uint8_t pump = 0;
        if (strcmp(action, "start") == 0) pump = state.selected;
        else if (strcmp(action, "start_1") == 0) pump = 1;
        else if (strcmp(action, "start_2") == 0) pump = 2;
        accepted = pump && pumpTimerReady && !timedOut && !connectionChanged;
        if (accepted) {
            relaysOff();
            state.selected = pump;
            activePump = pump;
            pumpStart = millis();
            remotePump = remote;
            gpio_set_level(RELAYS[activePump - 1], RELAY_ON);
        }
    }
    if (accepted) ++state.revision;
    portEXIT_CRITICAL(&pumpLock);
    return accepted;
}

char pressedKey() {
    if (!keypad.getKeys()) return NO_KEY;
    char found = 0;
    uint8_t held = 0;
    for (const Key& key : keypad.key) {
        if (key.kstate == PRESSED || key.kstate == HOLD) ++held;
        if (key.stateChanged && key.kstate == PRESSED) {
            if (key.kchar == '#' || key.kchar == '0') return key.kchar;
            found = key.kchar;
        }
    }
    return held == 1 ? found : NO_KEY;
}

void handleKey(char key) {
    switch (key) {
        case '1':
        case '2':
            if (!pumpAction(key == '1' ? "select_1" : "select_2", false)) {
                showNotice("Stop pump first");
            }
            break;
        case '*':
            if (!pumpAction("start", false)) {
                showNotice(!state.selected ? "Select pump 1/2" : "Pump unavailable");
            }
            break;
        case '0':
        case '#': pumpAction("stop", false); showNotice("Pumps stopped"); break;
        case '5':
        case '6':
        case 'C':
            if (!controllerCloudReady || millis() - cloud.arrived >= REMOTE_LINK_LIMIT_MS) {
                showNotice("Server offline");
            } else if ((key == 'C' && captureRequested) || xQueueSend(requests, &key, 0) != pdPASS) {
                showNotice("Camera busy");
            } else if (key == 'C') {
                captureRequested = true;
                captureRequestedAt = millis();
                strlcpy(captureBaseline, cloud.photo, sizeof(captureBaseline));
            }
            break;
    }
}

void acceptCloudState() {
    CloudState update;
    if (xQueueReceive(cloudQueue, &update, 0) != pdTRUE) return;
    if (update.cameraRequest == 'C' && !update.cameraAccepted && captureRequested) {
        captureRequested = false;
        showNotice("Capture failed");
    } else if (update.cameraRequest == '5' || update.cameraRequest == '6') {
        showNotice(update.cameraAccepted ? "Light cmd queued" : "Light cmd failed");
    }
    portENTER_CRITICAL(&pumpLock);
    lastCloudContact = update.arrived;
    portEXIT_CRITICAL(&pumpLock);
    if (!controllerCloudReady) {
        controllerCloudReady = true;
        strlcpy(shownPhoto, update.photo, sizeof(shownPhoto));
    } else if (strcmp(update.photo, cloud.photo) != 0 && update.photo[0]) {
        shownPhoto[0] = '\0';
    }
    if (update.id[0] && strcmp(update.id, state.ackId) != 0) {
        const bool stopping = strcmp(update.action, "stop") == 0 || strcmp(update.action, "standby") == 0;
        const bool timely = millis() - update.requestStarted < update.ttl;
        state.accepted = (stopping || (timely && update.revision == state.revision)) &&
                         pumpAction(update.action, true);
        strlcpy(state.ackId, update.id, sizeof(state.ackId));
    }
    if (captureRequested && (strcmp(update.photo, captureBaseline) != 0 || millis() - captureRequestedAt > 15000)) {
        captureRequested = false;
    }
    cloud = update;
}

void serviceLCD(bool firstProbe = false) {
    if (state.running || (!firstProbe && millis() - lastLCDProbe < LCD_REFRESH_MS)) return;
    lastLCDProbe = millis();
    if (lcd) {
        Wire.beginTransmission(lcdAddress);
        if (Wire.endTransmission() == 0) return;
        lcd = nullptr;
        Serial.println("LCD lost I2C connection.");
    }
    for (uint8_t address : {LCD_PRIMARY_ADDRESS, LCD_ALTERNATE_ADDRESS}) {
        Wire.beginTransmission(address);
        const uint8_t error = Wire.endTransmission();
        if (firstProbe) Serial.printf("LCD probe 0x%02X: error %u\n", address, error);
        if (error) continue;

        lcdAddress = address;
        lcd = address == LCD_PRIMARY_ADDRESS ? &lcd27 : &lcd3F;
        lcd->init();
        lcd->backlight();
        lastTop = "";
        lastBottom = "";
        Serial.printf("LCD ready at 0x%02X.\n", address);
        return;
    }
    if (firstProbe) Serial.println("LCD not found. Check power, ground, SDA and SCL.");
}

void renderLCD() {
    if (!lcd) return;
    String top = "Microtrap is on";
    String bottom = "Select pump 1/2";
    if (state.selected) bottom = "Pump " + String(state.selected) + " selected";
    if (captureRequested) {
        top = "Capturing";
        bottom = "Waiting for CAM";
    } else if (cloud.photo[0] && strcmp(cloud.photo, shownPhoto) != 0) {
        const bool pending = strcmp(cloud.result, "pending") == 0;
        const bool analysing = strcmp(cloud.result, "analysing") == 0;
        if ((pending || analysing) && millis() - cloud.arrived >= REMOTE_LINK_LIMIT_MS) {
            top = "Server offline";
            bottom = "Awaiting result";
        } else if (pending) {
            top = "Capturing";
            bottom = "Waiting for CAM";
        } else if (analysing) {
            top = "Analysing";
            bottom = "Awaiting result";
        } else if (strcmp(cloud.result, "detected") == 0 && cloud.categories) {
            top = "Suspect plastic";
            const uint8_t index = (millis() / 2400) % (cloud.categories + 1);
            bottom = index == cloud.categories ? "Screening done"
                : String(cloud.category[index]).substring(0, 10) + ": " + cloud.count[index];
        } else if (strcmp(cloud.result, "none_detected") == 0) {
            top = "None detected";
            bottom = "Screening done";
        } else {
            top = "No result";
            bottom = "Check website";
        }
    }
    if (state.running) {
        top = "Pumping";
        bottom = "Pump " + String(state.running) + "   # Stop";
    } else if (notice[0] && millis() - noticeAt < 2200) {
        bottom = notice;
    }
    top = top.substring(0, LCD_COLUMNS);
    bottom = bottom.substring(0, LCD_COLUMNS);
    while (top.length() < LCD_COLUMNS) top += ' ';
    while (bottom.length() < LCD_COLUMNS) bottom += ' ';
    if (top == lastTop && bottom == lastBottom && millis() - lastLCDRefresh < LCD_REFRESH_MS) return;
    Wire.beginTransmission(lcdAddress);
    if (Wire.endTransmission() != 0) {
        lcd = nullptr;
        lastLCDProbe = millis();
        Serial.println("LCD lost I2C connection.");
        return;
    }
    lcd->setCursor(0, 0);
    lcd->print(top);
    lcd->setCursor(0, 1);
    lcd->print(bottom);
    lastTop = top;
    lastBottom = bottom;
    lastLCDRefresh = millis();
}

bool validMachine(const String& machine) {
    if (!machine.length() || machine.length() > 32) return false;
    for (char character : machine) {
        if (!(character >= 'A' && character <= 'Z') && !(character >= '0' && character <= '9')
                && character != '-' && character != '_') return false;
    }
    return true;
}

void configureWiFi(String& machine, bool force) {
    WiFiManager manager;
    manager.setDebugOutput(false);
    manager.setConnectTimeout(10);
    manager.setSaveConnectTimeout(15);
    manager.setConfigPortalTimeout(180);
    WiFiManagerParameter machineInput("machine", "Machine ID", machine.c_str(), 32);
    manager.addParameter(&machineInput);
    bool saved = false;
    manager.setSaveConfigCallback([&saved]() { saved = true; });
    manager.setAPCallback([](WiFiManager* active) {
        Serial.printf("Join %s and open http://192.168.4.1\n", active->getConfigPortalSSID().c_str());
        Serial.printf("Setup hotspot password: %s\n", SETUP_PASSWORD);
    });
    if (force) manager.startConfigPortal(SETUP_SSID, SETUP_PASSWORD);
    else manager.autoConnect(SETUP_SSID, SETUP_PASSWORD);
    if (!saved) return;
    String updatedMachine = machineInput.getValue();
    updatedMachine.trim();
    updatedMachine.toUpperCase();
    if (!validMachine(updatedMachine)) {
        Serial.println("Invalid machine ID. Send W to retry.");
        return;
    }
    Preferences prefs;
    if (prefs.begin("microtrap-main", false)) {
        if (prefs.putString("machine", updatedMachine) == updatedMachine.length()) {
            machine = updatedMachine;
            prefs.remove("controller");
        }
        prefs.end();
    }
}

int exchange(const String& url, const String& token, const String& payload, JsonDocument* response = nullptr) {
    if (WiFi.status() != WL_CONNECTED || time(nullptr) < 1700000000) return -1;
    WiFiClientSecure client;
    client.setCACert(RENDER_CA);
    client.setHandshakeTimeout(3);
    HTTPClient http;
    http.setConnectTimeout(2500);
    http.setTimeout(3000);
    if (!http.begin(client, url)) return -1;
    http.addHeader("Content-Type", "application/json");
    if (token.length()) http.addHeader("Authorization", "Bearer " + token);
    int status = http.POST(payload);
    if (status == 200 && response) {
        if (deserializeJson(*response, http.getString())) status = -1;
    }
    http.end();
    return status;
}

String loadDeviceKey(String& machine) {
    Preferences prefs;
    if (!prefs.begin("microtrap-main", false)) return "";
    machine = prefs.getString("machine", "");
    if (!validMachine(machine)) {
        JsonDocument legacy;
        deserializeJson(legacy, prefs.getString("controller", ""));
        machine = legacy["machine_id"] | "MT-001";
        if (!validMachine(machine)) machine = "MT-001";
    }
    String token = prefs.getString("device-key", "");
    if (token.length() != 64) {
        uint8_t bytes[32];
        esp_fill_random(bytes, sizeof(bytes));
        char hex[65];
        for (size_t i = 0; i < sizeof(bytes); ++i) {
            snprintf(hex + i * 2, 3, "%02x", static_cast<unsigned int>(bytes[i]));
        }
        if (prefs.putString("device-key", hex) == 64) token = hex;
    }
    prefs.end();
    return token;
}

void networkTask(void*) {
    WiFi.onEvent([](WiFiEvent_t) { stopForConnectionChange(); }, ARDUINO_EVENT_WIFI_STA_DISCONNECTED);
    WiFi.onEvent([](WiFiEvent_t) { stopForConnectionChange(); }, ARDUINO_EVENT_WIFI_STA_GOT_IP);
    WiFi.mode(WIFI_STA);
    WiFi.setMinSecurity(WIFI_AUTH_OPEN);
    String machine = "MT-001";
    const String token = loadDeviceKey(machine);
    char bootId[33];
    snprintf(bootId, sizeof(bootId), "%08lx%08lx%08lx%08lx",
             static_cast<unsigned long>(esp_random()), static_cast<unsigned long>(esp_random()),
             static_cast<unsigned long>(esp_random()), static_cast<unsigned long>(esp_random()));
    configureWiFi(machine, false);
    WiFi.setAutoReconnect(true);
    configTime(0, 0, "pool.ntp.org", "time.google.com");
    unsigned long lastPoll = millis() - POLL_MS;
    unsigned long controlInterval = POLL_MS;
    unsigned long lastPresence = millis() - PRESENCE_MS;
    bool presenceAccepted = false;
    char submittedKey = 0;
    bool cameraAccepted = false;
    String base = String(SERVER) + "/api/device/controllers/" + machine;

    for (;;) {
        if (Serial.available()) {
            const char key = Serial.read();
            if (key == 'w' || key == 'W') {
                stopForConnectionChange();
                configureWiFi(machine, true);
                base = String(SERVER) + "/api/device/controllers/" + machine;
                WiFi.setAutoReconnect(true);
                lastPresence = millis() - PRESENCE_MS;
                presenceAccepted = false;
            } else if ((key == 'p' || key == 'P') && token.length()) {
                JsonDocument pairing;
                if (exchange(base + "/pairing-link", token, "{}", &pairing) == 200) {
                    const char* path = pairing["path"] | "";
                    if (path[0] == '/') Serial.printf("Pair controller: %s%s\n", SERVER, path);
                } else {
                    Serial.println("Pairing link unavailable. Check the Render backend and Wi-Fi.");
                }
            }
        }
        if (WiFi.status() == WL_CONNECTED && time(nullptr) >= 1700000000 &&
            millis() - lastPresence >= PRESENCE_MS) {
            lastPresence = millis();
            const String presence = String("{\"role\":\"controller\",\"machine_id\":\"") + machine + "\"}";
            const int status = exchange(String(SERVER) + "/api/heartbeat", "", presence);
            if (status == 200 && !presenceAccepted) {
                Serial.printf("Render heartbeat accepted for %s (controller, HTTP 200).\n", machine.c_str());
            }
            presenceAccepted = status == 200;
        }
        if (token.length() && millis() - lastPoll >= controlInterval) {
            lastPoll = millis();
            char requestedKey;
            if (!submittedKey && xQueueReceive(requests, &requestedKey, 0) == pdTRUE) {
                const char* action = requestedKey == 'C' ? "capture" : requestedKey == '5' ? "flash_on" : "flash_off";
                const String command = String("{\"action\":\"") + action + "\"}";
                const int status = exchange(base + "/camera-commands", token, command);
                submittedKey = requestedKey;
                cameraAccepted = status == 202;
                if (!cameraAccepted) Serial.printf("Camera %s request failed (HTTP %d).\n", action, status);
            }
            BoardState board = {};
            xQueuePeek(boardQueue, &board, 0);
            JsonDocument body, response;
            body["boot_id"] = bootId;
            body["revision"] = board.revision;
            body["enabled"] = board.enabled;
            body["selected_pump"] = board.selected;
            body["running_pump"] = board.running;
            body["ack_id"] = board.ackId;
            body["ack_status"] = board.accepted ? "completed" : "rejected";
            String payload;
            serializeJson(body, payload);
            CloudState update = {};
            update.requestStarted = millis();
            const int heartbeatStatus = exchange(base + "/heartbeat", token, payload, &response);
            controlInterval = heartbeatStatus == 200 ? POLL_MS : PRESENCE_MS;
            if (heartbeatStatus == 200) {
                update.arrived = millis();
                update.cameraRequest = submittedKey;
                update.cameraAccepted = cameraAccepted;
                submittedKey = 0;
                update.ttl = response["command"]["ttl_ms"] | 0;
                update.revision = response["command"]["revision"] | 0;
                strlcpy(update.id, response["command"]["id"] | "", sizeof(update.id));
                strlcpy(update.action, response["command"]["action"] | "", sizeof(update.action));
                strlcpy(update.photo, response["capture"]["id"] | "", sizeof(update.photo));
                strlcpy(update.result, response["capture"]["status"] | "", sizeof(update.result));
                for (JsonObject category : response["capture"]["categories"].as<JsonArray>()) {
                    if (update.categories >= MAX_SCREENING_CATEGORIES) break;
                    strlcpy(update.category[update.categories], category["name"] | "", 17);
                    update.count[update.categories++] = category["count"] | 0;
                }
                xQueueOverwrite(cloudQueue, &update);
            }
        }
        delay(20);
    }
}

void setup() {
    for (gpio_num_t pin : RELAYS) {
        gpio_set_level(pin, RELAY_OFF);
        gpio_set_direction(pin, GPIO_MODE_OUTPUT);
    }
    state.enabled = true;
    Serial.begin(115200);
    keypad.setDebounceTime(50);
    delay(1000);
    Wire.begin(21, 22);
    Wire.setClock(100000);
    Wire.setTimeOut(50);
    serviceLCD(true);
    renderLCD();
    esp_timer_create_args_t timer = {};
    timer.callback = pumpCutoff;
    timer.name = "pump-cutoff";
    pumpTimerReady = esp_timer_create(&timer, &pumpTimer) == ESP_OK &&
                     esp_timer_start_periodic(pumpTimer, 50000) == ESP_OK;
    if (!pumpTimerReady) Serial.println("Pumping disabled: cutoff timer unavailable.");
    boardQueue = xQueueCreate(1, sizeof(BoardState));
    cloudQueue = xQueueCreate(1, sizeof(CloudState));
    requests = xQueueCreate(1, sizeof(char));
    if (boardQueue && cloudQueue && requests) {
        xQueueOverwrite(boardQueue, &state);
        xTaskCreate(networkTask, "controller-network", 12288, nullptr, 1, nullptr);
    }
}

void loop() {
    char key = pressedKey();
    if (key) handleKey(key);
    if (cloudQueue) acceptCloudState();
    if (captureRequested && millis() - captureRequestedAt > 15000) {
        captureRequested = false;
        showNotice("Capture timeout");
    }
    portENTER_CRITICAL(&pumpLock);
    state.running = activePump;
    const bool cutoff = timedOut;
    if (cutoff || connectionChanged) {
        ++state.revision;
        timedOut = false;
        connectionChanged = false;
    }
    portEXIT_CRITICAL(&pumpLock);
    if (cutoff) showNotice("Pump time limit");
    if (boardQueue) xQueueOverwrite(boardQueue, &state);
    serviceLCD();
    renderLCD();
    delay(10);
}
