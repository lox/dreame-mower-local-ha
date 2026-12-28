import asyncio
import json
from types import SimpleNamespace

from conftest import client_ssl, http_request

from mower_local import __main__ as main
from mower_local import httpd, relay
from mower_local.broker import RobotOffline, tls_context
from mower_local.cloud_api import CloudAPI
from mower_local.config import Config
from mower_local.guard import Denied


async def running(tls_files, handler, cfg=None, recorder=None, robot=None):
    server_ctx = tls_context(*tls_files)
    upstream = await httpd.serve("127.0.0.1", 0, handler, ssl=server_ctx)
    upstream_port = upstream.sockets[0].getsockname()[1]
    api = CloudAPI(cfg or Config(region="sg", vendor="mova"), resolve=lambda host: ["127.0.0.1"],
                   context=client_ssl(), upstream_port=upstream_port, recorder=recorder, robot=robot)
    downstream = await httpd.serve("127.0.0.1", 0, api.handle, ssl=server_ctx)
    try:
        yield api, downstream.sockets[0].getsockname()[1]
    finally:
        await httpd.stop(downstream)
        await httpd.stop(upstream)


def test_relay_preserves_form_target_and_authorization(tls_files):
    seen = {}

    async def upstream(req):
        seen["target"] = req.target
        seen["headers"] = req.headers
        seen["body"] = await req.body()
        return 200, {"code": 0, "data": {"ok": True}}, {"Content-Language": "en", "Content-Encoding": "gzip"}

    async def go():
        async for _, port in running(tls_files, upstream):
            status, headers, body = await http_request(
                port, "POST", "/dreame-auth/oauth/token?source=app", b"grant_type=password",
                {"Authorization": "Basic app-public", "dreame-auth": "bearer token-placeholder",
                 "Content-Type": "application/x-www-form-urlencoded", "X-Not-Forwarded": "drop"})
            assert status == 200 and headers["content-language"] == "en" and headers["content-encoding"] == "gzip"
            assert headers["content-type"] == "application/json"  # exactly one, not a second octet-stream default
            assert json.loads(body)["code"] == 0
    asyncio.run(go())
    assert seen["target"] == "/dreame-auth/oauth/token?source=app"
    assert seen["body"] == b"grant_type=password"
    assert seen["headers"]["authorization"] == "Basic app-public"
    assert seen["headers"]["dreame-auth"] == "bearer token-placeholder"
    assert seen["headers"]["content-type"] == "application/x-www-form-urlencoded"
    assert "x-not-forwarded" not in seen["headers"]
    assert seen["headers"]["host"].startswith("sg.iot.mova-tech.com:")


def test_recorder_masks_form_and_json_secrets(tls_files, tmp_path):
    recorder = relay.Recorder(tmp_path)

    async def upstream(req):
        return 200, {"code": 0, "access_token": "response-secret"}, {}

    async def go():
        async for _, port in running(tls_files, upstream, recorder=recorder):
            status, _, _ = await http_request(port, "POST", "/dreame-auth/oauth/token",
                                             b"username=uid-placeholder-77&password=form-secret",
                                             {"Content-Type": "application/x-www-form-urlencoded"})
            assert status == 200
    asyncio.run(go())
    text = "\n".join(path.read_text() for path in (tmp_path / "relay").glob("*.jsonl"))
    assert '"dir":"from_app"' in text and '"dir":"to_app"' in text
    assert "form-secret" not in text and "response-secret" not in text and "uid-placeholder-77" not in text
    assert "<masked>" in text
    assert [entry["summary"] for entry in recorder.recent] == [
        "from_app /dreame-auth/oauth/token",
        "to_app /dreame-auth/oauth/token -> 200",
    ]


class FakeRobot:
    def __init__(self, did="-123106682", relay_mode=False):
        self.broker = SimpleNamespace(did=did)
        self.relay = relay_mode
        self.online = True
        self.calls = []

    def battery(self):
        return 95

    async def call(self, method, params):
        self.calls.append((method, params))
        if method == "get_properties":
            return [{"did": self.broker.did, "siid": 3, "piid": 1, "value": 100, "code": 0}]
        if method == "action":
            return {"code": 0, "out": [{"code": 0, "value": {"r": 0}}]}
        if method == "denied":
            raise Denied("plain actions need the commands option")
        if method == "offline":
            raise RobotOffline("mower not connected")
        raise ValueError("unexpected method")


def command(did="-123106682", method="get_properties", params=None, rid=42):
    return {"did": did, "id": rid, "data": {"did": did, "id": rid, "method": method,
            "params": [{"did": did, "siid": 3, "piid": 1}] if params is None else params}}


def test_local_sendcommand_success_and_validation(tls_files):
    robot = FakeRobot()
    upstream_calls = []

    async def upstream(req):
        upstream_calls.append(req.path)
        return 200, {"code": 0, "data": {"result": "vendor"}}, {}

    async def go():
        async for _, port in running(tls_files, upstream, robot=robot):
            status, _, body = await http_request(port, "POST", "/dreame-iot-com-20000/device/sendCommand",
                                                 json.dumps(command()).encode(), {"Content-Type": "application/json"})
            assert status == 200
            reply = json.loads(body)
            assert reply["code"] == 0 and reply["data"]["id"] == 42
            assert reply["data"]["result"][0]["value"] == 100
            status, _, body = await http_request(port, "POST", "/dreame-iot-com-20000/device/sendCommand",
                                                 json.dumps(command(did="wrong")).encode())
            assert status == 400 and json.loads(body)["error"] == "bad sendCommand envelope"
            status, _, body = await http_request(port, "POST", "/dreame-iot-com-20000/device/sendCommand", b"not-json")
            assert status == 400
    asyncio.run(go())
    assert robot.calls and upstream_calls == []


def test_local_sendcommand_denied_offline_and_relay(tls_files):
    robot = FakeRobot()

    async def upstream(req):
        return 200, {"code": 0, "data": {"result": "vendor"}}, {}

    async def go():
        async for _, port in running(tls_files, upstream, robot=robot):
            for method, expected in (("denied", 400), ("offline", 200)):
                status, _, body = await http_request(port, "POST", "/dreame-iot-com-20000/device/sendCommand",
                                                     json.dumps(command(method=method, params={})).encode())
                reply = json.loads(body)
                assert status == expected
                if method == "offline":
                    assert reply["code"] == 80001 and reply["data"]["id"] == 42
        robot.relay = True
        async for _, port in running(tls_files, upstream, robot=robot):
            status, _, body = await http_request(port, "POST", "/dreame-iot-com-20000/device/sendCommand",
                                                 json.dumps(command()).encode())
            assert status == 200 and json.loads(body)["data"]["result"] == "vendor"
    asyncio.run(go())


def test_allowlist_is_narrow_and_shard_specific(tls_files):
    calls = []

    async def upstream(req):
        calls.append(req.path)
        return 200, {"code": 0}, {}

    async def go():
        async for api, port in running(tls_files, upstream):
            for path, expected in (("/dreame-iot-com-20000/device/sendCommand", 200),
                                   ("/dreame-iot-com-10000/device/sendCommand", 404),
                                   ("/dreame-user-iot/iotuserbind/device/listV2", 200),
                                   ("/dreame-user-iot/other", 404), ("/", 404)):
                status, _, _ = await http_request(port, "GET", path)
                assert status == expected
            status, _, _ = await http_request(port, "POST", "/dreame-auth/oauth/token", b"not-json")
            assert status == 200  # forms are opaque to the relay
    asyncio.run(go())
    assert calls == ["/dreame-iot-com-20000/device/sendCommand", "/dreame-user-iot/iotuserbind/device/listV2",
                     "/dreame-auth/oauth/token"]


def test_plugin_and_product_paths_relay(tls_files):
    paths = [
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
        "/dreame-product/app/mova.mower.g2584a/confignet.json",
    ]

    async def upstream(req):
        return 200, {"code": 0}, {}

    async def go():
        async for _, port in running(tls_files, upstream):
            for path in paths:
                status, _, _ = await http_request(port, "GET", path)
                assert status == 200, path
    asyncio.run(go())


def test_listv2_uses_local_presence_only_in_local_mode(tls_files):
    robot = FakeRobot()

    async def upstream(req):
        return 200, {"data": {"page": {"records": [
            {"did": -123106682, "online": robot.relay, "latestStatus": 2},
            {"did": "other", "online": False},
        ], "total": 2}}}, {}

    async def go():
        async for _, port in running(tls_files, upstream, robot=robot):
            status, _, body = await http_request(port, "GET", "/dreame-user-iot/iotuserbind/device/listV2")
            assert status == 200
            records = json.loads(body)["data"]["page"]["records"]
            assert records[0] == {"did": -123106682, "online": True, "latestStatus": 2}
            assert records[1]["online"] is False
            robot.online = False
            robot.relay = True
            status, _, body = await http_request(port, "GET", "/dreame-user-iot/iotuserbind/device/listV2")
            assert status == 200
            records = json.loads(body)["data"]["page"]["records"]
            assert records[0]["online"] is True  # relay mode keeps the vendor's value
    asyncio.run(go())


def test_status_props_use_local_online_and_battery(tls_files):
    robot = FakeRobot()

    async def upstream(req):
        return 200, {"code": 0, "data": [
            {"key": "online"}, {"key": "battery"}, {"key": "other", "value": 7},
        ]}, {}

    async def go():
        async for _, port in running(tls_files, upstream, robot=robot):
            status, _, body = await http_request(port, "POST", "/dreame-user-iot/iotstatus/props")
            assert status == 200
            assert json.loads(body)["data"] == [
                {"key": "online", "value": True},
                {"key": "battery", "value": 95},
                {"key": "other", "value": 7},
            ]
            robot.relay = True
            status, _, body = await http_request(port, "POST", "/dreame-user-iot/iotstatus/props")
            assert status == 200
            assert json.loads(body)["data"][0] == {"key": "online"}
    asyncio.run(go())


def test_chunked_vendor_response(tls_files):
    async def raw_client(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nContent-Type: application/json\r\n\r\n"
                     b"3\r\nabc\r\n2\r\nde\r\n0\r\nX-Trailer: done\r\n\r\n")
        await writer.drain()
        writer.close()

    async def go():
        upstream = await asyncio.start_server(raw_client, "127.0.0.1", 0, ssl=tls_context(*tls_files))
        upstream_port = upstream.sockets[0].getsockname()[1]
        api = CloudAPI(Config(region="sg", vendor="mova"), resolve=lambda host: ["127.0.0.1"],
                       context=client_ssl(), upstream_port=upstream_port)
        downstream = await httpd.serve("127.0.0.1", 0, api.handle, ssl=tls_context(*tls_files))
        try:
            status, _, body = await http_request(downstream.sockets[0].getsockname()[1], "GET",
                                                 "/dreame-user-iot/iotstatus/props")
            assert status == 200 and body == b"abcde"
        finally:
            await httpd.stop(downstream)
            upstream.close()
            await upstream.wait_closed()
    asyncio.run(go())


def test_head_content_length_does_not_require_a_body(tls_files):
    async def raw_client(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nContent-Type: application/json\r\n\r\n")
        await writer.drain()
        writer.close()

    async def go():
        upstream = await asyncio.start_server(raw_client, "127.0.0.1", 0, ssl=tls_context(*tls_files))
        api = CloudAPI(Config(region="sg", vendor="mova"), resolve=lambda host: ["127.0.0.1"],
                       context=client_ssl(), upstream_port=upstream.sockets[0].getsockname()[1])
        downstream = await httpd.serve("127.0.0.1", 0, api.handle, ssl=tls_context(*tls_files))
        try:
            status, _, body = await http_request(downstream.sockets[0].getsockname()[1], "HEAD",
                                                 "/dreame-user-iot/iotstatus/props")
            assert status == 200 and body == b""
        finally:
            await httpd.stop(downstream)
            upstream.close()
            await upstream.wait_closed()
    asyncio.run(go())


def test_upstream_failure_is_sanitised(tls_files):
    async def go():
        api = CloudAPI(Config(region="sg", vendor="mova"), resolve=lambda host: (_ for _ in ()).throw(OSError("down")),
                       context=client_ssl())
        downstream = await httpd.serve("127.0.0.1", 0, api.handle, ssl=tls_context(*tls_files))
        try:
            status, _, body = await http_request(downstream.sockets[0].getsockname()[1], "POST",
                                                 "/dreame-auth/oauth/token", b"password=not-a-secret")
            assert status == 502 and b"vendor API unavailable" in body and b"not-a-secret" not in body
        finally:
            await httpd.stop(downstream)
    asyncio.run(go())


def test_main_starts_and_stops_api_listener(tls_files, tmp_path):
    cfg = Config(tls_cert_file=tls_files[0], tls_key_file=tls_files[1], advertise_host="127.0.0.1",
                 broker_port=0, web_port=0, voice_port=0, cloud_api=True, api_port=0)

    async def go():
        app = await main.start(cfg, str(tmp_path), host="127.0.0.1")
        try:
            assert app.cloud_api_server is not None and app.broker.integration_api is True
            assert (0, "tcp") in app.held
        finally:
            await main.stop(app)
    asyncio.run(go())
