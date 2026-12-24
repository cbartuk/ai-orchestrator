"""Runs inside the sandbox: offers the approved services on the sandbox's own loopback, then runs the command.

Executed as a stand-alone script (python -I -S _relay.py OPTIONS_JSON -- argv...), hence no package imports.
The sandbox has no network. Every connection made here ends at a Unix socket of the controller's gateway,
which decides where it goes; this script holds no authority of its own.
"""
import json
import os
import socket
import sys
import threading


def pump(source: socket.socket, target: socket.socket) -> None:
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    try:
        target.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def join(left: socket.socket, right: socket.socket) -> None:
    """Copy both directions until both sides are finished."""
    back = threading.Thread(target=pump, args=(right, left), daemon=True)
    back.start()
    pump(left, right)
    back.join()
    left.close()
    right.close()


def serve(listener: socket.socket, path: str) -> None:
    while True:
        client, _ = listener.accept()
        upstream = socket.socket(socket.AF_UNIX)
        try:
            upstream.connect(path)
        except OSError:
            client.close()
            continue
        threading.Thread(target=join, args=(client, upstream), daemon=True).start()


def main() -> int:
    forwards, argv = json.loads(sys.argv[1]), sys.argv[3:]
    listeners = []
    for port, path in forwards:
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", port))
        listener.listen(64)
        listeners.append((listener, path))
    child = os.fork()  # before any thread exists
    if not child:
        try:
            os.execvp(argv[0], argv)
        except OSError as exc:
            print(f"{argv[0]}: {exc}", file=sys.stderr, flush=True)
        os._exit(127)
    for listener, path in listeners:
        threading.Thread(target=serve, args=(listener, path), daemon=True).start()
    code = os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])
    sys.stdout.flush()
    os._exit(code if code >= 0 else 128 - code)


if __name__ == "__main__":
    main()
