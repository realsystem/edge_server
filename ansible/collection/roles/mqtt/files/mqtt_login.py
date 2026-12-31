"""Does the broker accept the account, and refuse a wrong password and no account at all?

Input on standard input, so that the password is in no process list: JSON with host, port, user and
password. Speaks just enough MQTT 3.1.1 for CONNECT and CONNACK. Exit 0: all as it should be.
"""

import json
import secrets
import socket
import struct
import sys


def field(text):
    data = text.encode()
    return struct.pack("!H", len(data)) + data


def connack(host, port, user=None, password=None):
    """The broker's return code: 0 accepted, 4 and 5 refused; None if it hung up."""
    flags, payload = 0x02, field("check-" + secrets.token_hex(4))
    if user is not None:
        flags |= 0xC0
        payload += field(user) + field(password)
    body = field("MQTT") + bytes([4, flags]) + struct.pack("!H", 10) + payload
    length, n = b"", len(body)
    while True:
        n, digit = divmod(n, 128)
        length += bytes([digit | (0x80 if n else 0)])
        if not n:
            break
    with socket.create_connection((host, port), timeout=10) as s:
        s.sendall(b"\x10" + length + body)
        answer = b""
        while len(answer) < 4:
            chunk = s.recv(4 - len(answer))
            if not chunk:
                return None
            answer += chunk
    return answer[3] if answer[0] == 0x20 else None


def main():
    q = json.load(sys.stdin)
    where = (q["host"], q["port"])
    try:
        if connack(*where, q["user"], q["password"]) != 0:
            sys.exit(f"the broker refuses the configured account '{q['user']}'")
        if connack(*where, q["user"], secrets.token_hex(8)) == 0:
            sys.exit("the broker accepts a WRONG password")
        if connack(*where) == 0:
            sys.exit("the broker accepts a client WITHOUT an account")
    except OSError as e:
        sys.exit(f"no answer from the broker on {where[0]}:{where[1]}: {e}")
    print("login accepted, wrong password and no account refused")


main()
