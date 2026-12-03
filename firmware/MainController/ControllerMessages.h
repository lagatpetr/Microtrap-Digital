#pragma once

#include <Arduino.h>

constexpr uint8_t MAX_SCREENING_CATEGORIES = 24;

// Plain data copied between the control loop and the HTTPS task.
struct BoardState {
    uint32_t revision;
    bool enabled;
    uint8_t selected;
    uint8_t running;
    char ackId[33];
    bool accepted;
};

struct CloudState {
    unsigned long requestStarted;
    unsigned long arrived;
    uint32_t revision;
    uint32_t ttl;
    char cameraRequest;
    bool cameraAccepted;
    char action[13];
    char id[33];
    char photo[33];
    char result[20];
    char category[MAX_SCREENING_CATEGORIES][17];
    uint16_t count[MAX_SCREENING_CATEGORIES];
    uint8_t categories;
};
