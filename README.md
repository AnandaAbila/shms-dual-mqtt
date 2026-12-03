# SHMS Dual-MQTT Telemetry & Failover Pipeline

Full-remote telemetry pipeline for a **Structural Health Monitoring System (SHMS)** designed with zero local servers at the structure site. Vibration spectrum packets computed on the edge node are forwarded through a resilient **Dual-Broker Hot Standby** architecture with RAM buffering and automatic failover/failback.

> **Companion Firmware Repository:** [AnandaAbila/shms-esp32-fft-node](https://github.com/AnandaAbila/shms-esp32-fft-node) (ESP32 + MPU6500 1 kHz / 4096-point Edge FFT Node)

## System Architecture

```text
[FIELD / STRUCTURE SITE]                                    [CENTRAL SERVER / CLOUD]
                                                          +--> Mosquitto (PRIMARY :1883) ---+
+------------------+   UART / XBee   +-----------------+  |                                 v
|  ESP32 + MPU6500 | --------------> |  Edge Gateway   |--+                       +-------------------+
| (1kHz, 4096 FFT) |  /dev/ttyUSB0   | (gateway_hw.py) |  |                       | FastAPI (app.py)  |
+------------------+                 |  + RAM Buffer   |--+--> EMQX Cloud (TLS :8883) +  Dual-Subscriber  |
                                     |  + Hold-Down    |                                    |
                                     +-----------------+                          +---------+---------+
                                                                                  v                   v
                                                                          SQLite Database      Web Dashboard
                                                                       (shms_telemetry.db)    (ISA-101 HMI + WSS)
```

## Key Engineering Features

- **Dual-Broker Hot Standby (Auto-Failover):** Primary telemetry streams over local/VPS Mosquitto (`TCP :1883`). If the primary broker becomes unreachable, the gateway automatically fails over to **EMQX Cloud** (`TLS :8883`).
- **In-Memory RAM Buffer:** Queues incoming serial FFT frames during network or broker transitions to prevent telemetry packet loss.
- **Hold-Down Timer Auto-Failback:** Prevents route flapping when the primary broker recovers by waiting for a stabilization window (`FAILBACK_DELAY_SEC`) before switching traffic back.
- **Unified Dual-Subscriber Backend:** The FastAPI service subscribes to both Primary and Backup brokers concurrently, persisting telemetry into SQLite (`shms_telemetry.db`) and pushing live updates to the browser via WebSocket (`ws://` and `wss://`).
- **ISA-101 High-Performance HMI Dashboard:** Grafana-inspired dark telemetry interface featuring modal peak distribution, natural frequency shift ($\Delta f$) tracking, route diagnostics, and a built-in standalone browser preview simulator.
- **Dual Deployment Profiles:** Switch seamlessly between local laboratory testing (`.env.lab`) and 24/7 cloud deployment (`.env.vps`) with optional primary broker authentication without modifying application code.

## Repository Structure

```text
shms-dual-mqtt/
├── edge-gateway/
│   ├── gateway_hw.py          # Serial reader, RAM buffer & dual-MQTT failover engine
│   ├── requirements.txt       # Python dependencies (paho-mqtt, pyserial, python-dotenv)
│   ├── .env.lab.example       # Profile 1: Local lab / laptop primary broker
│   └── .env.vps.example       # Profile 2: 24/7 cloud VPS primary broker
└── web-dashboard/
    ├── app.py                 # FastAPI Unified Dual-Subscriber + SQLite + WebSocket server
    ├── requirements.txt       # Web backend dependencies (fastapi, uvicorn, paho-mqtt)
    ├── .env.example           # Dashboard broker & database configuration template
    └── static/
        └── index.html         # Grafana / ISA-101 HMI dashboard with standalone preview
```

## Quick Start

### 1. Edge Gateway (Raspberry Pi / Linux Gateway)

```bash
cd edge-gateway
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

# Choose deployment profile (.env.lab.example or .env.vps.example)
cp .env.lab.example .env
nano .env   # Configure broker hosts, optional primary auth, and EMQX Cloud credentials

python3 gateway_hw.py
```

### 2. Central Web Dashboard & Database (Laptop / Cloud VPS)

```bash
cd web-dashboard
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
nano .env   # Configure Mosquitto & EMQX Cloud credentials

uvicorn app:app --host 0.0.0.0 --port 8000
```

> **Tip:** Opening `web-dashboard/static/index.html` directly in a browser automatically activates the standalone UI simulator to inspect layout and failover states offline.
