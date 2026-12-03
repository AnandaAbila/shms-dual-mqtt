import os
import json
import time
from datetime import datetime, timezone
from collections import deque
import serial
import paho.mqtt.client as mqtt
from dotenv import load_dotenv

load_dotenv()

PRIMARY_HOST = os.getenv("PRIMARY_HOST", "192.168.122.1")
PRIMARY_PORT = int(os.getenv("PRIMARY_PORT", 1883))
PRIMARY_USER = os.getenv("PRIMARY_USER", "").strip()
PRIMARY_PASS = os.getenv("PRIMARY_PASS", "")

BACKUP_HOST = os.getenv("BACKUP_HOST")
BACKUP_PORT = int(os.getenv("BACKUP_PORT", 8883))
BACKUP_USER = os.getenv("BACKUP_USER")
BACKUP_PASS = os.getenv("BACKUP_PASS")

FAILBACK_DELAY = int(os.getenv("FAILBACK_DELAY_SEC", 10))
NODE_ID = os.getenv("NODE_ID", "node01")
SERIAL_PORT = os.getenv("SERIAL_PORT", "/dev/ttyUSB0")
SERIAL_BAUD = int(os.getenv("SERIAL_BAUD", 115200))

TOPIC_TELEMETRY = f"shms/{NODE_ID}/telemetry"
TOPIC_STATUS = f"shms/{NODE_ID}/status"

primary_online = False
backup_online = False
primary_recovered_at = None
offline_buffer = deque(maxlen=500)


def on_primary_connect(client, userdata, flags, reason_code, properties):
    global primary_online, primary_recovered_at
    if reason_code == 0:
        primary_online = True
        primary_recovered_at = time.monotonic()
        client.publish(
            TOPIC_STATUS,
            json.dumps({"status": "online", "node": NODE_ID, "broker": "primary"}),
            qos=1,
            retain=True,
        )
        print(f"[PRIMARY] Tersambung! Menahan failback {FAILBACK_DELAY}s...")


def on_primary_disconnect(client, userdata, flags, reason_code, properties):
    global primary_online, primary_recovered_at
    primary_online = False
    primary_recovered_at = None
    print(f"[PRIMARY] TERPUTUS ({reason_code}) -> Failover ke Backup!")


def on_backup_connect(client, userdata, flags, reason_code, properties):
    global backup_online
    if reason_code == 0:
        backup_online = True
        client.publish(
            TOPIC_STATUS,
            json.dumps({"status": "online", "node": NODE_ID, "broker": "backup"}),
            qos=1,
            retain=True,
        )
        print("[BACKUP]  Tersambung ke EMQX Cloud (TLS 8883)!")


def on_backup_disconnect(client, userdata, flags, reason_code, properties):
    global backup_online
    backup_online = False
    print(f"[BACKUP]  TERPUTUS dari Cloud ({reason_code})")


lwt_payload = json.dumps({"status": "offline", "node": NODE_ID})

client_primary = mqtt.Client(
    callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
    client_id=f"raspi-gw-{NODE_ID}-primary",
)
if PRIMARY_USER:
    client_primary.username_pw_set(PRIMARY_USER, PRIMARY_PASS)
client_primary.will_set(TOPIC_STATUS, payload=lwt_payload, qos=1, retain=True)
client_primary.on_connect = on_primary_connect
client_primary.on_disconnect = on_primary_disconnect

client_backup = mqtt.Client(
    callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
    client_id=f"raspi-gw-{NODE_ID}-backup",
)
if BACKUP_USER:
    client_backup.username_pw_set(BACKUP_USER, BACKUP_PASS)
client_backup.tls_set()
client_backup.will_set(TOPIC_STATUS, payload=lwt_payload, qos=1, retain=True)
client_backup.on_connect = on_backup_connect
client_backup.on_disconnect = on_backup_disconnect

client_primary.reconnect_delay_set(min_delay=1, max_delay=5)
client_primary.connect_async(PRIMARY_HOST, PRIMARY_PORT, keepalive=15)
client_primary.loop_start()

if BACKUP_HOST:
    client_backup.connect_async(BACKUP_HOST, BACKUP_PORT, keepalive=10)
    client_backup.loop_start()


def pilih_jalur():
    if primary_online and primary_recovered_at is not None:
        if (time.monotonic() - primary_recovered_at) >= FAILBACK_DELAY:
            return "PRIMARY"
    if backup_online:
        return "BACKUP"
    return "OFFLINE"


def kirim_paket(rute, data_dict):
    data_dict["route"] = rute
    payload_str = json.dumps(data_dict)
    if rute == "PRIMARY":
        client_primary.publish(TOPIC_TELEMETRY, payload_str, qos=1)
    elif rute == "BACKUP":
        client_backup.publish(TOPIC_TELEMETRY, payload_str, qos=1)


def buka_serial():
    while True:
        try:
            ser = serial.Serial()
            ser.port = SERIAL_PORT
            ser.baudrate = SERIAL_BAUD
            ser.timeout = 1.0
            ser.dtr = False
            ser.rts = False
            ser.open()
            ser.reset_input_buffer()
            print(
                f"[SERIAL]  Terhubung ke {SERIAL_PORT} @ {SERIAL_BAUD} bps "
                "(Ketuk sensor >0.10g untuk trigger...)"
            )
            return ser
        except serial.SerialException as e:
            print(f"[SERIAL]  Menunggu port {SERIAL_PORT} ({e})... coba lagi 3s")
            time.sleep(3)


ser = buka_serial()
event_id = 0
in_event = False

try:
    while True:
        try:
            raw_bytes = ser.readline()
        except serial.SerialException:
            print("[SERIAL]  Koneksi UART terputus! Menyambung ulang...")
            ser.close()
            ser = buka_serial()
            continue

        rute = pilih_jalur()

        if rute in ("PRIMARY", "BACKUP"):
            drained = 0
            while offline_buffer and drained < 15:
                paket_lama = offline_buffer.popleft()
                kirim_paket(rute, paket_lama)
                print(
                    f"[DRAIN -> {rute:<7}] ev={paket_lama['event_id']} "
                    f"{paket_lama['axis']}-P{paket_lama['peak_rank']} (sisa: {len(offline_buffer)})"
                )
                drained += 1

        if not raw_bytes:
            continue

        line_str = raw_bytes.decode("utf-8", errors="ignore").strip()
        if not line_str:
            continue

        if "Trigger!" in line_str:
            print("[ESP32]   Trigger terdeteksi (>0.10g)! Merekam 4.1 detik sampel FFT...")
            continue

        if "Sistem siap" in line_str:
            print("[ESP32]   Siap menerima ketukan berikutnya.")
            continue

        if "========================================" in line_str:
            if not in_event:
                event_id += 1
                in_event = True
            else:
                in_event = False
            continue

        if not line_str.startswith("CSV,"):
            continue

        parts = line_str.split(",")
        if len(parts) != 6:
            continue

        try:
            sensor_data = {
                "node": NODE_ID,
                "event_id": event_id,
                "axis": parts[1],
                "peak_rank": int(parts[2]),
                "freq_dom_hz": float(parts[3]),
                "fft_mag": float(parts[4]),
                "snr_ratio": float(parts[5]),
                "ts_utc": datetime.now(timezone.utc).isoformat(),
                "buffered": False,
            }
        except ValueError:
            continue

        if rute in ("PRIMARY", "BACKUP"):
            kirim_paket(rute, sensor_data)
            print(
                f"[TX    -> {rute:<7}] ev={event_id} | Sumbu {sensor_data['axis']} "
                f"P{sensor_data['peak_rank']}: {sensor_data['freq_dom_hz']} Hz "
                f"(SNR={sensor_data['snr_ratio']})"
            )
        else:
            sensor_data["buffered"] = True
            offline_buffer.append(sensor_data)
            print(
                f"[BUFFER]  OFFLINE -> ev={event_id} {sensor_data['axis']}-P{sensor_data['peak_rank']} "
                f"({len(offline_buffer)}/500)"
            )

except KeyboardInterrupt:
    print("\nMematikan gateway SHMS...")
    ser.close()
    for cli, flag in [(client_primary, primary_online), (client_backup, backup_online)]:
        if flag:
            cli.publish(TOPIC_STATUS, lwt_payload, qos=1, retain=True)
    time.sleep(0.5)
    client_primary.loop_stop()
    client_backup.loop_stop()
    client_primary.disconnect()
    client_backup.disconnect()
