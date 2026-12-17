import os
import json
import sqlite3
import threading
import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
import paho.mqtt.client as mqtt
from dotenv import load_dotenv
from datetime import datetime, timezone


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

PRIMARY_HOST = os.getenv("PRIMARY_HOST", "192.168.122.1")
PRIMARY_PORT = int(os.getenv("PRIMARY_PORT", 1883))
PRIMARY_USER = os.getenv("PRIMARY_USER", "").strip()
PRIMARY_PASS = os.getenv("PRIMARY_PASS", "")

BACKUP_HOST = os.getenv("BACKUP_HOST")
BACKUP_PORT = int(os.getenv("BACKUP_PORT", 8883))
BACKUP_USER = os.getenv("BACKUP_USER", "").strip()
BACKUP_PASS = os.getenv("BACKUP_PASS", "")

NODE_ID = os.getenv("NODE_ID", "node01")

TOPIC_TELEMETRY = f"shms/{NODE_ID}/telemetry"
TOPIC_STATUS = f"shms/{NODE_ID}/status"

DB_PATH = os.path.join(BASE_DIR, "shms_telemetry.db")
INDEX_PATH = os.path.join(BASE_DIR, "static", "index.html")

db_lock = threading.Lock()
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.row_factory = sqlite3.Row
conn.execute("""
    CREATE TABLE IF NOT EXISTS telemetry (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        node TEXT,
        event_id INTEGER,
        axis TEXT,
        peak_rank INTEGER,
        freq_dom_hz REAL,
        fft_mag REAL,
        snr_ratio REAL,
        ts_utc TEXT,
        buffered INTEGER,
        route TEXT
    )
""")
conn.commit()

system_state = {
    "node": NODE_ID,
    "gateway_status": "unknown",
    "active_route": "WAITING",
    "primary_connected": False,
    "backup_connected": False,
}

connected_clients: set[WebSocket] = set()
main_loop: asyncio.AbstractEventLoop | None = None


async def broadcast(message: dict):
    dead = []
    payload = json.dumps(message)
    for ws in list(connected_clients):
        try:
            await ws.send_text(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        connected_clients.discard(ws)


def push_ws(message: dict):
    if main_loop and main_loop.is_running():
        asyncio.run_coroutine_threadsafe(broadcast(message), main_loop)


def handle_mqtt_message(source: str, topic: str, payload_bytes: bytes):
    try:
        data = json.loads(payload_bytes.decode("utf-8"))
    except Exception:
        return

    if topic == TOPIC_STATUS:
        system_state["gateway_status"] = data.get("status", "unknown")
        if "broker" in data:
            system_state["active_route"] = data["broker"].upper()
        push_ws({"type": "state", "state": dict(system_state)})

    elif topic == TOPIC_TELEMETRY:
        route = data.get("route", source)
        system_state["active_route"] = route
        system_state["gateway_status"] = "online"

        with db_lock:
            cur = conn.execute(
                """
                INSERT INTO telemetry (node, event_id, axis, peak_rank, freq_dom_hz, fft_mag, snr_ratio, ts_utc, buffered, route)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    data.get("node", NODE_ID),
                    int(data.get("event_id", 0)),
                    data.get("axis", "?"),
                    int(data.get("peak_rank", 0)),
                    float(data.get("freq_dom_hz", 0.0)),
                    float(data.get("fft_mag", 0.0)),
                    float(data.get("snr_ratio", 0.0)),
                    data.get("ts_utc", ""),
                    1 if data.get("buffered") else 0,
                    route,
                ),
            )
            conn.commit()
            data["id"] = cur.lastrowid

        push_ws({"type": "telemetry", "data": data, "state": dict(system_state)})
        ts_raw = data.get("ts_utc", "")
        if ts_raw:
            try:
                ts_tx = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                if ts_tx.tzinfo is None:
                    ts_tx = ts_tx.replace(tzinfo=timezone.utc)
                lat_ms = (datetime.now(timezone.utc) - ts_tx).total_seconds() * 1000
                print(
                    f"[LATENCY] ev={data.get('event_id')} axis={data.get('axis')} "
                    f"p={data.get('peak_rank')} route={route} "
                    f"buf={1 if data.get('buffered') else 0} -> {lat_ms:.2f} ms",
                    flush=True,
                )
            except ValueError as e:
                print(f"[LATENCY_ERR] ts_utc={ts_raw!r} ({e})", flush=True)


def make_client(label: str, client_id: str):
    cli = mqtt.Client(
        callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
        client_id=client_id,
    )

    def on_connect(client, userdata, flags, reason_code, properties):
        if reason_code == 0:
            if label == "PRIMARY":
                system_state["primary_connected"] = True
            else:
                system_state["backup_connected"] = True
            client.subscribe([(TOPIC_TELEMETRY, 1), (TOPIC_STATUS, 1)])
            print(f"[WEB-MQTT] Tersambung ke {label}")
            push_ws({"type": "state", "state": dict(system_state)})

    def on_disconnect(client, userdata, flags, reason_code, properties):
        if label == "PRIMARY":
            system_state["primary_connected"] = False
        else:
            system_state["backup_connected"] = False
        print(f"[WEB-MQTT] Terputus dari {label} ({reason_code})")
        push_ws({"type": "state", "state": dict(system_state)})

    def on_message(client, userdata, msg):
        handle_mqtt_message(label, msg.topic, msg.payload)

    cli.on_connect = on_connect
    cli.on_disconnect = on_disconnect
    cli.on_message = on_message
    cli.reconnect_delay_set(min_delay=1, max_delay=5)
    return cli


client_primary = make_client("PRIMARY", f"web-dash-{NODE_ID}-primary")
if PRIMARY_USER:
    client_primary.username_pw_set(PRIMARY_USER, PRIMARY_PASS)

client_backup = make_client("BACKUP", f"web-dash-{NODE_ID}-backup")


@asynccontextmanager
async def lifespan(app: FastAPI):
    global main_loop
    main_loop = asyncio.get_running_loop()

    client_primary.connect_async(PRIMARY_HOST, PRIMARY_PORT, keepalive=15)
    client_primary.loop_start()

    if BACKUP_HOST:
        if BACKUP_USER:
            client_backup.username_pw_set(BACKUP_USER, BACKUP_PASS)
        client_backup.tls_set()
        client_backup.connect_async(BACKUP_HOST, BACKUP_PORT, keepalive=15)
        client_backup.loop_start()

    yield

    client_primary.loop_stop()
    client_primary.disconnect()
    if BACKUP_HOST:
        client_backup.loop_stop()
        client_backup.disconnect()


app = FastAPI(lifespan=lifespan)


@app.get("/")
async def index():
    return FileResponse(INDEX_PATH)


@app.get("/api/init")
async def get_init():
    with db_lock:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM telemetry ORDER BY id DESC LIMIT 36"
            ).fetchall()
        ]
    latest_event_rows = []
    if rows:
        latest_ev = rows[0]["event_id"]
        for r in reversed(rows):
            if r["event_id"] == latest_ev and len(latest_event_rows) < 9:
                latest_event_rows.append(r)
    return {
        "state": dict(system_state),
        "latest_event": latest_event_rows,
        "history": rows,
    }


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    connected_clients.add(ws)
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        connected_clients.discard(ws)
