"""Bounded synthetic object store. The controller owns the bytes and both reader checks."""
import hashlib
import hmac
import io
import json
import re
import socket
import struct

BUCKET = "moneyflow-backups"


def bound(key):
    if not re.fullmatch(r"completed/[0-9a-f]{32}/backup\.age(?:\.manifest\.json)?", key):
        raise ValueError("Invalid fixture object")
    return 16384 if key.endswith(".json") else 32 << 20


def read_body(stream, size, key):
    if type(size) is not int or not 0 < size <= bound(key):
        raise ValueError("Invalid fixture object length")
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("Incomplete fixture object")
    return data


def credential(pair):
    return hashlib.sha256("\0".join(pair).encode()).hexdigest()


class Store:
    def __init__(self, writer, reader):
        self.roles = {"put": credential(writer), "get": credential(reader)}
        self.objects = {}
        self.events = []

    def access(self, operation, identity, key, body=None):
        bound(key)
        if not hmac.compare_digest(self.roles[operation], identity):
            raise ValueError("Incorrect synthetic store role")
        if operation == "put":
            if key in self.objects or len(self.objects) >= 2:
                raise ValueError("Unexpected fixture publication")
            self.objects[key] = body
        self.events.append((operation, key))
        return self.objects[key]

    def serve_upload(self, server):
        for _ in range(3):
            conn, _ = server.accept()
            with conn, conn.makefile("rb") as stream:
                conn.settimeout(60)
                _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                if uid != 61031:
                    raise ValueError("Incorrect fixture peer")
                op, pair, key, size = json.loads(stream.readline(512))
                body = read_body(stream, size, key) if op == "put" else None
                data = self.access(op, credential(pair), key, body)
                conn.sendall(b"OK\n" if op == "put" else str(len(data)).encode() + b"\n" + data)

    def reader(self, pair):
        store = self
        class Reader:
            def get_object(self, *, Bucket, Key):
                if Bucket != BUCKET:
                    raise ValueError("Wrong fixture bucket")
                data = store.access("get", credential(pair), Key)
                return dict(Body=io.BytesIO(data), ContentLength=len(data))
        return Reader()


class Client:
    def __init__(self, pair):
        self.pair = pair

    def request(self, key, body=None):
        with socket.socket(socket.AF_UNIX) as conn, conn.makefile("rb") as stream:
            conn.settimeout(60)
            conn.connect("/broker/store.sock")
            header = ["get" if body is None else "put", self.pair, key, len(body or b"")]
            conn.sendall(json.dumps(header).encode() + b"\n")
            if body is not None:
                conn.sendall(body)
                if stream.readline(4) != b"OK\n":
                    raise ValueError("Synthetic PUT failed")
            else:
                return read_body(stream, int(stream.readline(16)), key)

    def put_object(self, *, Bucket, Key, Body, ContentLength, IfNoneMatch):
        if Bucket != BUCKET or IfNoneMatch != "*":
            raise ValueError("Invalid synthetic PUT")
        self.request(Key, read_body(Body, ContentLength, Key))

    def get_object(self, *, Bucket, Key):
        if Bucket != BUCKET:
            raise ValueError("Invalid synthetic GET")
        data = self.request(Key)
        return dict(Body=io.BytesIO(data), ContentLength=len(data))

    def close(self):
        pass
