
# Microtrap Digital

An IoT-enabled environmental research platform
for suspected microplastic detection and analysis.

## Phase 1

- ESP32-CAM connectivity
- WiFi Manager
- Automatic cloud connection
- Machine identification
- Real-time online and offline status

## Camera Setup

Hotspot: Microtrap-Digital
Password: 12345678
Portal: http://192.168.4.1
Default Machine ID: MT-001

No device key required during prototype testing.

## Server

Python Flask
Render Cloud Hosting
Gunicorn

## Local Installation

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py

## Future Development

- Remote camera light control
- Camera image capture
- Researcher accounts
- Technician accounts
- Existing AI detection model
- Training image uploads
- AI model training
- Main ESP32 integration
- Pump automation

## Prototype Limitations

Connection status is stored in memory.
Device authentication is disabled.
TLS certificate verification must be enabled
before production use.
