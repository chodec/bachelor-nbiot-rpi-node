import os
import time
import uuid
from pathlib import Path

import serial
from dotenv import load_dotenv

load_dotenv(Path(__file__).with_name(".env"))

VPS_IP = os.environ["VPS_IP"]
VPS_PORT = int(os.environ["VPS_PORT"])
APN = os.environ["NB_IOT_APN"]
SECRET_TOKEN = int(os.environ["SECRET_TOKEN"])

DEVICE_ID = 1
MAX_ATTEMPTS = 3
RESPONSE_TIMEOUT = 25
RETRY_DELAY = 5


def read_response(modem, timeout=10, required=None):
    response = bytearray()
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        response.extend(modem.read(modem.in_waiting or 1))

        if b"\r\nERROR\r\n" in response:
            raise RuntimeError(f"Modem returned ERROR: {response!r}")

        if b"\r\nOK\r\n" in response:
            if required is None or required in response:
                return bytes(response)

    raise TimeoutError(f"Incomplete modem response: {response!r}")


def command(modem, text, timeout=10, required=None):
    print(f">>> {text}", flush=True)

    modem.write((text + "\r\n").encode())
    modem.flush()

    response = read_response(modem, timeout, required)
    print(repr(response), flush=True)

    return response


def wait_for_prompt(modem, timeout=10):
    response = bytearray()
    deadline = time.monotonic() + timeout

    while time.monotonic() < deadline:
        response.extend(modem.read(modem.in_waiting or 1))

        if b">" in response:
            return bytes(response)

        if b"\r\nERROR\r\n" in response:
            raise RuntimeError(f"Send rejected: {response!r}")

    raise TimeoutError(f"No send prompt: {response!r}")


def build_packet(request_id, qr_id, direction):
    if direction not in ("IN", "OUT"):
        raise ValueError("Direction must be IN or OUT")
    if not isinstance(qr_id, str) or not qr_id.strip():
        raise ValueError("QR ID must be a non-empty string")
    qr_bytes = qr_id.encode("utf-8")
    direction_byte = 0x11 if direction == "IN" else 0x12

    if not 0 <= SECRET_TOKEN <= 65535:
        raise ValueError("SECRET_TOKEN must fit into 2 bytes")

    if not 0 <= DEVICE_ID <= 65535:
        raise ValueError("DEVICE_ID must fit into 2 bytes")

    if len(qr_bytes) > 255:
        raise ValueError("QR ID is too long")

    # The same request ID and packet must be reused for every retry.
    return (
        bytes([direction_byte])
        + DEVICE_ID.to_bytes(2, "big")
        + SECRET_TOKEN.to_bytes(2, "big")
        + request_id.bytes
        + bytes([len(qr_bytes)])
        + qr_bytes
    )


def ensure_network(modem):
    try:
        response = command(modem, "AT+CNACT?", timeout=8)
        if b"+CNACT: 0,1," in response:
            print("Network already active.")
            return
    except (TimeoutError, RuntimeError):
        print("Network status unavailable. Retrying activation.")

    # Configure the application PDP context before activating it.
    command(modem, f'AT+CNCFG=0,1,"{APN}"')
    command(modem, "AT+CNACT=0,1", timeout=20)

    for attempt in range(1, 7):
        time.sleep(4)

        print(f"Network check {attempt}/6")

        try:
            response = command(modem, "AT+CNACT?", timeout=8)

            if b"+CNACT: 0,1," in response:
                print("Network active.")
                return

        except (TimeoutError, RuntimeError) as exc:
            print(f"Network check failed: {exc}")

    raise RuntimeError("Network activation not confirmed")


def parse_carecv_payload(reply):
    marker = b"+CARECV:"
    position = reply.find(marker)
    if position == -1:
        return None

    raw_length, separator, remaining = reply[position + len(marker):].partition(b",")
    if not separator:
        return None

    try:
        length = int(raw_length.strip())
    except ValueError:
        return None

    payload = remaining[:length]
    if len(payload) != length:
        return None

    return payload


def wait_for_udp_response(modem, request_id, initial_data=b""):
    received = bytearray(initial_data)
    deadline = time.monotonic() + RESPONSE_TIMEOUT
    notification = b"+CADATAIND: 0"

    while time.monotonic() < deadline:
        position = received.find(notification)
        if position == -1:
            received.extend(modem.read(modem.in_waiting or 1))
            if len(received) > 4096:
                del received[:-512]
            continue

        # Consume this notification so that it is not processed twice.
        del received[:position + len(notification)]
        print("UDP response notification received.")

        try:
            reply = command(
                modem,
                "AT+CARECV=0,18",
                timeout=10,
                required=b"+CARECV:",
            )
        except (TimeoutError, RuntimeError) as exc:
            print(f"Could not read UDP response: {exc}")
            continue

        payload = parse_carecv_payload(reply)
        if payload is None:
            print("Invalid CARECV payload; waiting for another response.")
            continue

        print(f"Received UDP payload: {payload.hex()}")

        if len(payload) != 18 or payload[0] != 0x03:
            print("Ignoring unexpected UDP response format.")
            continue

        if payload[2:] != request_id.bytes:
            print("Ignoring UDP response with a different request_id.")
            continue

        if payload[1] not in (0x00, 0x01, 0x02):
            print("Ignoring unknown authorization status.")
            continue

        return payload[1]

    print(f"No matching UDP response received within {RESPONSE_TIMEOUT} seconds.")
    return None


def send_packet(modem, packet, request_id):
    command(
        modem,
        f'AT+CAOPEN=0,0,"UDP","{VPS_IP}",{VPS_PORT},0',
        timeout=20,
        required=b"+CAOPEN: 0,0",
    )
    print("UDP socket opened.")

    for attempt in range(1, MAX_ATTEMPTS + 1):
        print(f"\n=== UDP ATTEMPT {attempt}/{MAX_ATTEMPTS} ===")

        try:
            modem.write(f"AT+CASEND=0,{len(packet)}\r\n".encode())
            modem.flush()
            prompt = wait_for_prompt(modem)
            print(f"Send prompt: {prompt!r}")
        except (TimeoutError, RuntimeError) as exc:
            print(f"Could not start UDP send: {exc}")
        else:
            modem.write(packet + b"\x1a")
            modem.flush()

            # The modem may have transmitted the packet even if its send
            # acknowledgement is lost. Retrying the same ID is safe.
            try:
                send_result = read_response(modem, timeout=20)
                print(f"Send result: {send_result!r}")
            except (TimeoutError, RuntimeError) as exc:
                print(f"Modem send result uncertain: {exc}")
                send_result = b""

            status = wait_for_udp_response(modem, request_id, send_result)
            if status == 0x01:
                print("ACCESS GRANTED")
                return "GRANTED"
            if status == 0x00:
                print("ACCESS DENIED")
                return "DENIED"
            if status == 0x02:
                print("Gateway/AWS error; retrying the same request_id.")

        if attempt < MAX_ATTEMPTS:
            print(f"Retrying in {RETRY_DELAY} seconds...")
            time.sleep(RETRY_DELAY)

    print("FAILED: No definitive authorization response received.")
    return "ERROR"


def authorize(qr_id, direction):
    request_id = uuid.uuid4()
    # Ctrl+Z is the modem send terminator; avoid it in the binary UUID.
    while b"\x1a" in request_id.bytes:
        request_id = uuid.uuid4()

    try:
        packet = build_packet(request_id, qr_id, direction)
        # Preserve the existing modem terminator workaround.
        if b"\x1a" in packet:
            raise ValueError("Packet contains the modem send terminator")
    except ValueError as exc:
        print(f"Invalid authorization request: {exc}")
        return "ERROR"

    print(f"QR: {qr_id}")
    print(f"Direction: {direction}")
    print(f"Device ID: {DEVICE_ID}")
    print(f"Request ID: {request_id}")
    print(f"Packet size: {len(packet)} bytes")

    try:
        with serial.Serial(
            "/dev/serial0",
            115200,
            timeout=0.5,
        ) as modem:
            modem.write(b"\r\n")
            time.sleep(0.5)

            command(modem, "ATE1", timeout=5)
            command(modem, "AT", timeout=5)

            command(
                modem,
                f'AT+CGDCONT=1,"IP","{APN}"',
            )

            # Disable modem power-saving modes before data activation.
            for setting in ("AT+CSCLK=0", "AT+CPSMS=0", "AT+CEDRXS=0"):
                try:
                    command(modem, setting, timeout=5)
                except (TimeoutError, RuntimeError) as exc:
                    print(f"Power-saving configuration failed: {exc}")

            ensure_network(modem)

            # Ignore ERROR if no previous socket exists.
            try:
                command(modem, "AT+CACLOSE=0", timeout=5)
            except (TimeoutError, RuntimeError):
                pass

            try:
                return send_packet(modem, packet, request_id)
            finally:
                try:
                    command(modem, "AT+CACLOSE=0", timeout=5)
                except (TimeoutError, RuntimeError, serial.SerialException) as exc:
                    print(f"UDP socket cleanup failed: {exc}")

    except (TimeoutError, RuntimeError, serial.SerialException) as exc:
        print(f"FAILED: {exc}")
        return "ERROR"
