"""MOVA/Dreame app HTTPS API relay, on the vendor's public API endpoint.

The first local-cloud API slice is a transparent relay, not a reimplementation. Known app paths go to the vendor
unchanged, including form bodies and both authorization headers. Public DNS-over-HTTPS avoids looping back through the
LAN override. The upstream certificate and hostname are checked against the system trust store. Credentials are never
logged. Unknown paths and upstream failures disclose no request values.
"""
import asyncio
import json
import logging
import ssl
from urllib.parse import parse_qsl

from . import relay
from .broker import RobotOffline
from .guard import Denied
from .robot import RobotError

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 10.0
FETCH_TIMEOUT = 30.0
BODY_MAX = 16 * 1024 * 1024
FORWARD_HEADERS = ("user-agent", "dreame-meta", "dreame-rlc", "tenant-id", "authorization", "dreame-auth",
                   "content-type")
PATHS = {
    "/dreame-auth/oauth/token",
    "/dreame-user-iot/iotuserbind/device/listV2",
    "/dreame-user-iot/iotuserbind/device/info",
    "/dreame-user-iot/iotstatus/props",
    "/dreame-user-iot/iotmqttdomain/v2/list",
    "/dreame-user-iot/iotuserdata/getDeviceData",
    "/dreame-user-iot/iotfile/getDownloadUrl",
    "/dreame-product/public/common-plugin",
    "/dreame-product/public/product-resource-config",
    "/dreame-product/public/products/by-models",
    "/dreame-product/public/products/by-pids",
    "/dreame-product/public/v1/productCategory",
    "/dreame-product/public/v1/productCategory/by-models",
    "/dreame-product/public/v1/productCategory/by-pids",
    "/dreame-product/upgrades/appplugin",
    "/dreame-product/upgrades/sdk",
    "/dreame-system/appCommonUrl/queryUrlByCountryBatch",
    "/dreame-third-video/tx/user/accesstoken",
    "/dreame-third-video/tx/mgr/dev/getIdentity",
    "/dreame-third-video/tx/dev/getP2PInfo",
}
ERRORS = (OSError, ValueError, IndexError, EOFError, asyncio.LimitOverrunError)


class CloudAPI:
    def __init__(self, cfg, resolve=relay.resolve_public, context=None, upstream_port=None, recorder=None, robot=None):
        self.host = f"{cfg.region}.{cfg.api_domain}"
        self.port = upstream_port or cfg.api_port
        self.command_path = f"/dreame-iot-com-{cfg.robot_shard}/device/sendCommand"
        self.resolve, self.context, self.recorder, self.robot = resolve, context, recorder, robot

    def allowed(self, path):
        return path in PATHS or path == self.command_path or (
            path.startswith("/dreame-product/app/") and path.endswith("/confignet.json")
        )

    async def local_command(self, body):
        try:
            envelope = body if isinstance(body, dict) else {}
            data = envelope.get("data")
            did = self.robot.broker.did
            if not isinstance(data, dict) or envelope.get("did") != did or data.get("did") != did \
                    or type(data.get("id")) is not int or not isinstance(data.get("method"), str) \
                    or not isinstance(data.get("params"), (list, dict)):
                return 400, {"error": "bad sendCommand envelope"}, {}
            rid, result = data["id"], await self.robot.call(data["method"], data["params"])
            return 200, {"code": 0, "data": {"id": rid, "result": result}}, {"Content-Type": "application/json"}
        except Denied as e:
            return 400, {"code": 400, "data": {"id": data.get("id"), "result": {"message": str(e)}}}, \
                {"Content-Type": "application/json"}
        except (RobotOffline, RobotError, TimeoutError) as e:
            return 200, {"code": 80001, "data": {"id": data.get("id"),
                                                "result": {"message": str(e) or "device may be offline"}}}, \
                {"Content-Type": "application/json"}

    def local_presence(self, data):
        """Replace only the mower's stale vendor presence with its local session state."""
        try:
            document = json.loads(data)
            page = document["data"].get("page") or document["data"]["data"]["page"]
            records = page["records"]
        except (ValueError, KeyError, AttributeError, TypeError):
            return data
        if not isinstance(records, list):
            return data
        did = str(self.robot.broker.did)
        online = bool(self.robot.online)
        changed = False
        for record in records:
            if isinstance(record, dict) and str(record.get("did")) == did \
                    and record.get("online") is not online:
                record["online"] = online
                changed = True
        return json.dumps(document, separators=(",", ":")).encode() if changed else data

    def local_status(self, data):
        """Fill online and battery values the vendor omits while its broker is unused."""
        try:
            document = json.loads(data)
            rows = document["data"]
        except (ValueError, KeyError, TypeError):
            return data
        if not isinstance(rows, list):
            return data
        battery = self.robot.battery()
        changed = False
        for row in rows:
            if not isinstance(row, dict):
                continue
            key = row.get("key")
            if key == "online" and row.get("value") is not self.robot.online:
                row["value"] = bool(self.robot.online)
                changed = True
            elif key == "battery" and battery is not None and row.get("value") != battery:
                row["value"] = battery
                changed = True
        return json.dumps(document, separators=(",", ":")).encode() if changed else data

    async def handle(self, req):
        if req.method not in ("GET", "HEAD", "POST"):
            return 405, {"error": "method not allowed"}, {"Allow": "GET, HEAD, POST"}
        if not self.allowed(req.path):
            log.info("cloud API path not allowed: %s", req.path)
            return 404, {"error": "not found"}, {}
        body = await req.body(BODY_MAX)
        headers = {name: req.headers[name] for name in FORWARD_HEADERS if name in req.headers}
        if self.recorder is not None:
            payload = body
            if req.headers.get("content-type", "").split(";", 1)[0] == "application/x-www-form-urlencoded":
                payload = json.dumps(dict(parse_qsl(body.decode("utf-8", "replace")))).encode()
            self.recorder.record("from_app", req.path, payload)
        if req.path == self.command_path and self.robot is not None and not self.robot.relay:
            try:
                body = json.loads(body)
            except (ValueError, RecursionError):
                body = {}
            status, payload, headers = await self.local_command(body)
            if self.recorder is not None:
                self.recorder.record("to_app", req.path, json.dumps(payload).encode())
            return status, payload, headers
        try:
            addresses = await asyncio.to_thread(self.resolve, self.host)
            if not addresses:
                return 503, {"error": "vendor API address unavailable"}, {}
            status, response_headers, data = await asyncio.wait_for(
                self.fetch(addresses[0], req.method, req.target, body, headers), FETCH_TIMEOUT)
            log.info("cloud API %s -> %d", req.path, status)
            if self.robot is not None and not self.robot.relay:
                if req.path == "/dreame-user-iot/iotuserbind/device/listV2":
                    data = self.local_presence(data)
                elif req.path == "/dreame-user-iot/iotstatus/props":
                    data = self.local_status(data)
            names = {"content-type": "Content-Type", "content-language": "Content-Language",
                     "content-encoding": "Content-Encoding"}
            headers = {names[name]: value for name, value in response_headers.items() if name in names}
            if self.recorder is not None:
                self.recorder.record("to_app", req.path, data, status=status)
            return status, data, headers
        except ERRORS as e:
            log.info("cloud API relay failed: %s", type(e).__name__)
            return 502, {"error": "vendor API unavailable"}, {}

    async def fetch(self, address, method, target, body, headers):
        context = self.context or ssl.create_default_context()
        reader, writer = await asyncio.wait_for(asyncio.open_connection(
            address, self.port, ssl=context, server_hostname=self.host), CONNECT_TIMEOUT)
        try:
            head = [f"{method} {target} HTTP/1.1", f"Host: {self.host}:{self.port}", "Connection: close",
                    f"Content-Length: {len(body)}"] + [f"{k}: {v}" for k, v in headers.items()]
            writer.write(("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body)
            await writer.drain()
            lines = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            status = int(lines[0].split(" ", 2)[1])
            response_headers = {k.strip().lower(): v.strip() for k, _, v in
                                (line.partition(":") for line in lines[1:] if line)}
            out = bytearray()
            if method == "HEAD":
                pass  # Content-Length describes the corresponding GET; a HEAD response has no body
            elif "chunked" in response_headers.get("transfer-encoding", "").lower():
                while size := int((await reader.readuntil(b"\r\n")).split(b";", 1)[0].strip(), 16):
                    if len(out) + size > BODY_MAX:
                        raise ValueError("response too large")
                    out += await reader.readexactly(size)
                    await reader.readexactly(2)
                while (await reader.readuntil(b"\r\n")) != b"\r\n":
                    pass
            elif "content-length" in response_headers:
                length = int(response_headers["content-length"])
                if not 0 <= length <= BODY_MAX:
                    raise ValueError("response too large")
                out += await reader.readexactly(length)
            else:
                while piece := await reader.read(65536):
                    out += piece
                    if len(out) > BODY_MAX:
                        raise ValueError("response too large")
            return status, response_headers, bytes(out)
        finally:
            writer.close()
