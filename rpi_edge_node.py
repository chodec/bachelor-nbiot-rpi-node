import json
import socket
import time

from authorization import authorize

HOST = "0.0.0.0"
PORT = 6000
MAX_MESSAGE_BYTES = 2048
READ_TIMEOUT = 5


def read_request(client):
    data = bytearray()
    deadline = time.monotonic() + READ_TIMEOUT
    while b"\n" not in data:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Incomplete TCP request")
        client.settimeout(remaining)
        chunk = client.recv(1024)
        if not chunk:
            raise ValueError("Connection closed before newline")
        data.extend(chunk)
        if len(data) > MAX_MESSAGE_BYTES:
            raise ValueError("Request too large")
    line, _, extra = data.partition(b"\n")
    if extra.strip():
        raise ValueError("Only one request per connection is supported")
    request = json.loads(line.decode("utf-8"))
    if not isinstance(request, dict):
        raise ValueError("Expected a JSON object")
    code = request.get("code")
    direction = request.get("direction")
    if request.get("gate") != "TUNNEL_1":
        raise ValueError("Unknown gate")
    if not isinstance(code, str) or not code.strip() or len(code.encode("utf-8")) > 255:
        raise ValueError("Invalid QR code")
    if direction not in ("IN", "OUT"):
        raise ValueError("Invalid direction")
    return code, direction


def handle_client(client):
    status = "ERROR"
    try:
        code, direction = read_request(client)
        status = authorize(code, direction)
        if status not in ("GRANTED", "DENIED", "ERROR"):
            status = "ERROR"
    except Exception as exc:
        print(f"Request failed: {exc}", flush=True)
    try:
        client.settimeout(5)
        response = json.dumps({"status": status}, separators=(",", ":")) + "\n"
        client.sendall(response.encode("utf-8"))
        print(f"TCP authorization result: {status}", flush=True)
    except OSError as exc:
        print(f"Could not return result to ESP32: {exc}", flush=True)


def main():
    # Process one request at a time: the modem is a shared serial resource.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind((HOST, PORT))
        server.listen(1)
        print(f"Edge node listening on TCP port {PORT}", flush=True)
        while True:
            client, addr = server.accept()
            with client:
                print(f"ESP32 connection: {addr}", flush=True)
                handle_client(client)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Edge node stopped.")
