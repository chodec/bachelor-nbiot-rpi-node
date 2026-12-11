import os

from authorization import authorize


def main():
    qr_id = os.environ.get("TEST_QR_ID", "TEST-NONEXISTENT-QR-001")
    direction = os.environ.get("TEST_DIRECTION", "IN").upper()
    result = authorize(qr_id, direction)
    print(f"\n=== AUTHORIZATION RESULT: {result} ===")
    return 0 if result in ("GRANTED", "DENIED") else 1


if __name__ == "__main__":
    raise SystemExit(main())
