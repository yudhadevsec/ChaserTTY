"""Manual socket test against a running bridge (needs Packet Tracer open).

Connects to 127.0.0.1:2323, runs show commands, and prints the output.
"""
import socket
import sys
import time


def drain(sock, seconds=3):
    sock.settimeout(seconds)
    chunks = []
    try:
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    except socket.timeout:
        pass
    return b"".join(chunks).decode("utf-8", errors="replace")


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 2323
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        print("--- greeting ---")
        print(drain(sock))
        for command in ("show ip interface brief", "show version"):
            print(f"--- {command} ---")
            sock.sendall((command + "\r\n").encode())
            output = drain(sock, 4)
            print(output)
            while "--More--" in output:
                sock.sendall(b" ")
                time.sleep(0.5)
                output = drain(sock, 4)
                print(output)
    print("CLIENT-TEST-DONE")


if __name__ == "__main__":
    main()
