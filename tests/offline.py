"""Offline test suite: no WARP, no Tor, no network beyond loopback.

    py -3.14 tests\\offline.py

Every external dependency (SOCKS5 upstream, HTTP origin, OpenCode databases)
is faked on 127.0.0.1 or in a temp directory, so this runs clean on CI and on
any machine. Covers config load/migrate/validate, the SOCKS5 client, the HTTP
client, the bridge (plain HTTP, CONNECT tunnels, fail-closed, tunnel drop),
the probe, lockout clearing and recent-session discovery.
"""
from __future__ import annotations

import copy
import json
import socket
import sqlite3
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from codx import config, httpc, resume, socks  # noqa: E402
from codx.bridge import HttpBridge  # noqa: E402
from codx.engine import Engine, format_hms  # noqa: E402

TESTS: list[tuple[str, callable]] = []


def test(fn):
    TESTS.append((fn.__name__, fn))
    return fn


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def recvn(conn: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("peer closed")
        buf.extend(chunk)
    return bytes(buf)


def read_head(conn: socket.socket) -> bytes:
    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = conn.recv(4096)
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


class FakeSocks:
    """Minimal SOCKS5 upstream on loopback that records requested targets."""

    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.targets: list[tuple[str, int]] = []
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(32)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        remote = None
        try:
            ver, nmethods = recvn(conn, 2)
            recvn(conn, nmethods)
            if self.mode == "badver":
                conn.sendall(b"\x04\x00")
                return
            if self.mode == "auth":
                conn.sendall(b"\x05\x02")
                return
            conn.sendall(b"\x05\x00")
            head = recvn(conn, 4)
            _ver, cmd, _rsv, atyp = head
            if atyp == 1:
                host = socket.inet_ntoa(recvn(conn, 4))
            elif atyp == 3:
                (length,) = recvn(conn, 1)
                host = recvn(conn, length).decode("idna")
            elif atyp == 4:
                host = socket.inet_ntop(socket.AF_INET6, recvn(conn, 16))
            else:
                conn.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            (port,) = struct.unpack("!H", recvn(conn, 2))
            self.targets.append((host, port))
            if self.mode == "refuse":
                conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            try:
                remote = socket.create_connection((host, port), timeout=5)
            except OSError:
                conn.sendall(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                return
            conn.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            if cmd != 1:
                return
            self._relay(conn, remote)
        except (OSError, ConnectionError):
            pass
        finally:
            for s in (remote, conn):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    @staticmethod
    def _relay(a: socket.socket, b: socket.socket) -> None:
        import select

        peers = {a: b, b: a}
        while True:
            try:
                readable, _, _ = select.select(list(peers), [], [], 5.0)
            except OSError:
                return
            if not readable:
                continue
            for src in readable:
                try:
                    data = src.recv(32768)
                except OSError:
                    return
                if not data:
                    return
                try:
                    peers[src].sendall(data)
                except OSError:
                    return

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass


class OriginServer:
    """Tiny HTTP origin on loopback with routes used by the tests."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(32)
        self.port = self._sock.getsockname()[1]
        self._stop = threading.Event()
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except OSError:
                break
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    @staticmethod
    def _serve(conn: socket.socket) -> None:
        try:
            head = read_head(conn).decode("iso-8859-1")
            line = head.split("\r\n", 1)[0]
            parts = line.split(" ")
            path = parts[1] if len(parts) > 1 else "/"
            status, body = OriginServer.route(path)
            reason = {200: "OK", 429: "Too Many Requests"}.get(status, "OK")
            payload = body.encode("utf-8")
            resp = (
                f"HTTP/1.1 {status} {reason}\r\n"
                "Content-Type: text/plain; charset=utf-8\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("latin-1") + payload
            conn.sendall(resp)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    @staticmethod
    def route(path: str) -> tuple[int, str]:
        if path.startswith("/limit"):
            return 200, "You have reached your free usage limit. Upgrade to continue."
        if path.startswith("/429"):
            return 429, "slow down"
        if path.startswith("/ok"):
            return 200, "hello from origin"
        if path.startswith("/ip.json"):
            return 200, json.dumps({"ip": "203.0.113.7"})
        if path.startswith("/ip.txt"):
            return 200, "198.51.100.9\n"
        if path.startswith("/trace"):
            return 200, "fl=1\nip=203.0.113.7\nwarp=on\ncolo=AMS\nloc=NL\n"
        return 404, "not found"

    def close(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except OSError:
            pass


def base_cfg(tmp: Path, **overrides) -> dict:
    cfg = copy.deepcopy(config.DEFAULTS)
    config.save(cfg, tmp / "config.json")
    cfg = config.load(tmp / "config.json")
    for dotted, value in overrides.items():
        parts = dotted.split("__")
        node = cfg
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
    return cfg


def http_proxy_get(proxy_port: int, url: str) -> tuple[int, bytes]:
    s = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
    try:
        s.sendall(f"GET {url} HTTP/1.1\r\nHost: test\r\nConnection: close\r\n\r\n".encode())
        data = bytearray()
        while True:
            chunk = s.recv(4096)
            if not chunk:
                break
            data.extend(chunk)
        head, _, body = bytes(data).partition(b"\r\n\r\n")
        status = int(head.split(b" ", 2)[1])
        return status, body
    finally:
        s.close()


# --------------------------------------------------------------------------
# config
# --------------------------------------------------------------------------
@test
def test_config_defaults_validate() -> None:
    config.validate(copy.deepcopy(config.DEFAULTS))


@test
def test_config_load_creates_and_roundtrips() -> None:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "config.json"
        cfg = config.load(path)
        assert path.is_file()
        assert cfg["warp"]["mode"] == "proxy"
        assert config.get(cfg, "rotation.min_interval_s") == config.DEFAULTS["rotation"]["min_interval_s"]
        cfg["warp"]["proxy_port"] = 41000
        config.save(cfg, path)
        again = config.load(path)
        assert again["warp"]["proxy_port"] == 41000


@test
def test_config_rejects_bad_json_and_bad_values() -> None:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "config.json"
        path.write_text("{not json", encoding="utf-8")
        try:
            config.load(path)
        except config.ConfigError as exc:
            assert "invalid JSON" in str(exc)
        else:
            raise AssertionError("bad JSON accepted")

        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["warp"]["proxy_port"] = 70000
        try:
            config.validate(cfg)
        except config.ConfigError as exc:
            assert "proxy_port" in str(exc)
        else:
            raise AssertionError("bad port accepted")

        cfg = copy.deepcopy(config.DEFAULTS)
        cfg["warp"]["tunnel_protocol"] = "WireGuard"
        try:
            config.validate(cfg)
        except config.ConfigError as exc:
            assert "MASQUE" in str(exc)
        else:
            raise AssertionError("proxy+wireguard accepted")


@test
def test_config_migration_v1_to_v3() -> None:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "config.json"
        old = copy.deepcopy(config.DEFAULTS)
        old["version"] = 1
        old["probe"]["match_strings"] = ["usage limit"]
        old["resume"]["send_timeout_s"] = 180
        path.write_text(json.dumps(old), encoding="utf-8")
        cfg = config.load(path)
        assert cfg["version"] == config.CONFIG_VERSION
        assert cfg["probe"]["match_strings"][0] == "free usage limit"
        assert cfg["resume"]["send_timeout_s"] == 75
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["version"] == config.CONFIG_VERSION

        # a tuned value is left alone
        old["version"] = 1
        old["resume"]["send_timeout_s"] = 90
        path.write_text(json.dumps(old), encoding="utf-8")
        cfg = config.load(path)
        assert cfg["resume"]["send_timeout_s"] == 90


@test
def test_config_dotted_get() -> None:
    cfg = copy.deepcopy(config.DEFAULTS)
    assert config.get(cfg, "warp.mode") == "proxy"
    assert config.get(cfg, "nope.nothing", "fallback") == "fallback"
    assert config.expand("%LOCALAPPDATA%\\x").lower().endswith("\\x")


# --------------------------------------------------------------------------
# socks
# --------------------------------------------------------------------------
@test
def test_socks5_domain_ipv4_ipv6_targets() -> None:
    origin = OriginServer()
    fake = FakeSocks()
    try:
        s = socks.socks5_connect("127.0.0.1", fake.port, "127.0.0.1", origin.port, timeout=5)
        s.sendall(b"GET /ok HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        assert b"hello from origin" in read_head(s) + s.recv(65536)
        s.close()
        assert fake.targets[-1] == ("127.0.0.1", origin.port)

        s = socks.socks5_connect("127.0.0.1", fake.port, "localhost", origin.port, timeout=5)
        s.close()
        assert fake.targets[-1][0] == "localhost"

        try:
            socks.socks5_connect("127.0.0.1", fake.port, "::1", origin.port, timeout=5)
        except (socks.SocksError, OSError):
            pass
        assert fake.targets[-1][0] == "::1"

        try:
            socks.socks5_connect("127.0.0.1", fake.port, "127.0.0.1", 0, timeout=5)
        except socks.SocksError:
            pass
        else:
            raise AssertionError("port 0 accepted")
    finally:
        fake.close()
        origin.close()


@test
def test_socks5_refusals() -> None:
    for mode, fragment in (("refuse", "refused"), ("auth", "authentication"), ("badver", "SOCKS5")):
        fake = FakeSocks(mode)
        try:
            socks.socks5_connect("127.0.0.1", fake.port, "127.0.0.1", 80, timeout=5)
        except socks.SocksError as exc:
            assert fragment in str(exc), (mode, str(exc))
        else:
            raise AssertionError(f"{mode} accepted")
        finally:
            fake.close()


# --------------------------------------------------------------------------
# httpc
# --------------------------------------------------------------------------
@test
def test_httpc_parse_and_text() -> None:
    status, reason, headers = httpc._parse_head(
        b"HTTP/1.1 429 Too Many Requests\r\nContent-Type: text/plain; charset=utf-8\r\nX-A: b"
    )
    assert (status, reason, headers["x-a"]) == (429, "Too Many Requests", "b")
    resp = httpc.Response(200, "OK", {"content-type": "text/plain; charset=utf-8"}, "h\u00e9llo".encode("utf-8"))
    assert resp.text == "h\u00e9llo"
    try:
        httpc._parse_head(b"")
    except httpc.HttpError:
        pass
    else:
        raise AssertionError("empty head accepted")


@test
def test_httpc_fail_closed_without_upstream() -> None:
    try:
        httpc.request(None, "http://example.com/")
    except httpc.HttpError as exc:
        assert "fail-closed" in str(exc)
    else:
        raise AssertionError("direct connection attempted")


@test
def test_httpc_requests_fetch_ip_and_trace() -> None:
    origin = OriginServer()
    fake = FakeSocks()
    upstream = ("127.0.0.1", fake.port)
    base = f"http://127.0.0.1:{origin.port}"
    try:
        resp = httpc.request(upstream, base + "/ok", timeout=5)
        assert resp.status == 200 and "hello from origin" in resp.text
        assert httpc.fetch_ip(upstream, base + "/ip.json", 5) == "203.0.113.7"
        assert httpc.fetch_ip(upstream, base + "/ip.txt", 5) == "198.51.100.9"
        assert httpc.fetch_ip(upstream, base + "/ok", 5) is None
        t = httpc.trace(upstream, base + "/trace", timeout=5)
        assert t == {"ip": "203.0.113.7", "warp": "on", "colo": "AMS", "loc": "NL"}
        try:
            httpc.trace(upstream, base + "/missing", timeout=5)
        except httpc.HttpError as exc:
            assert "404" in str(exc)
        else:
            raise AssertionError("404 trace accepted")
        try:
            httpc.request(upstream, "ftp://example.com/", timeout=5)
        except httpc.HttpError as exc:
            assert "unsupported scheme" in str(exc)
        else:
            raise AssertionError("ftp accepted")
    finally:
        fake.close()
        origin.close()


# --------------------------------------------------------------------------
# bridge
# --------------------------------------------------------------------------
@test
def test_bridge_fail_closed_without_upstream() -> None:
    with tempfile.TemporaryDirectory() as d:
        cfg = base_cfg(Path(d), bridge__listen_port=free_port())
        bridge = HttpBridge(cfg)
        bridge.start()
        try:
            status, body = http_proxy_get(bridge.port, "http://127.0.0.1:9/ok")
            assert status == 502 and b"no transport" in body
            assert bridge.refusals >= 1
            assert bridge.get_upstream() is None
        finally:
            bridge.stop()


@test
def test_bridge_plain_http_through_socks() -> None:
    origin = OriginServer()
    fake = FakeSocks()
    with tempfile.TemporaryDirectory() as d:
        cfg = base_cfg(Path(d), bridge__listen_port=free_port())
        bridge = HttpBridge(cfg)
        bridge.set_upstream(("127.0.0.1", fake.port))
        bridge.start()
        try:
            status, body = http_proxy_get(bridge.port, f"http://127.0.0.1:{origin.port}/ok")
            assert status == 200 and body == b"hello from origin", (status, body)
            assert bridge.stats()["requests"] == 1
            assert fake.targets[-1] == ("127.0.0.1", origin.port)
            # non-absolute target is rejected
            s = socket.create_connection(("127.0.0.1", bridge.port), timeout=5)
            s.sendall(b"GET /ok HTTP/1.1\r\nHost: x\r\n\r\n")
            head = read_head(s)
            s.close()
            assert b"400" in head
        finally:
            bridge.stop()
            fake.close()
            origin.close()


@test
def test_bridge_connect_tunnel_and_drop() -> None:
    echo = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    echo.bind(("127.0.0.1", 0))
    echo.listen(4)
    echo_port = echo.getsockname()[1]
    stop = threading.Event()

    def echo_loop() -> None:
        echo.settimeout(0.5)
        while not stop.is_set():
            try:
                conn, _ = echo.accept()
            except (socket.timeout, OSError):
                continue
            try:
                while True:
                    data = conn.recv(4096)
                    if not data:
                        break
                    conn.sendall(data)
            except OSError:
                pass
            finally:
                conn.close()

    threading.Thread(target=echo_loop, daemon=True).start()
    fake = FakeSocks()
    with tempfile.TemporaryDirectory() as d:
        cfg = base_cfg(Path(d), bridge__listen_port=free_port())
        bridge = HttpBridge(cfg)
        bridge.set_upstream(("127.0.0.1", fake.port))
        bridge.start()
        try:
            client = socket.create_connection(("127.0.0.1", bridge.port), timeout=5)
            client.sendall(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
            head = read_head(client)
            assert b"200 Connection Established" in head, head
            client.sendall(b"ping-1")
            assert recvn(client, 6) == b"ping-1"
            assert len(bridge._tunnels) == 1

            bridge.set_upstream(None)
            assert bridge.tunnels_dropped == 1
            client.settimeout(3)
            try:
                remaining = client.recv(1024)
                assert remaining == b""
            except OSError:
                pass
            client.close()
        finally:
            bridge.stop()
            fake.close()
            stop.set()
            echo.close()


# --------------------------------------------------------------------------
# engine probe + snapshot
# --------------------------------------------------------------------------
@test
def test_engine_probe_detects_limit() -> None:
    origin = OriginServer()
    fake = FakeSocks()
    with tempfile.TemporaryDirectory() as d:
        cfg = base_cfg(
            Path(d),
            bridge__listen_port=free_port(),
            probe__url=f"http://127.0.0.1:{origin.port}/limit",
            state_file=str(Path(d) / "state.json"),
        )
        engine = Engine(cfg)
        try:
            engine.mode = "TOR"
            engine.tor.upstream = ("127.0.0.1", fake.port)
            result = engine.probe()
            assert result["limited"] is True, result
            assert result["status"] == 200

            cfg["probe"]["url"] = f"http://127.0.0.1:{origin.port}/ok"
            result = engine.probe()
            assert result["limited"] is False, result

            cfg["probe"]["url"] = f"http://127.0.0.1:{origin.port}/429"
            assert engine.probe()["limited"] is True

            engine.mode = "UNPROTECTED"
            result = engine.probe()
            assert result["detail"] == "no transport" and result["limited"] is False

            snap = engine.snapshot()
            assert snap["mode"] == "UNPROTECTED" and snap["protected"] is False
        finally:
            engine.bridge.set_upstream(None)
            fake.close()
            origin.close()


@test
def test_format_hms() -> None:
    assert format_hms(0) == "00s"
    assert format_hms(59) == "59s"
    assert format_hms(61) == "01:01"
    assert format_hms(3600) == "01:00"
    assert format_hms(-5) == "00s"


# --------------------------------------------------------------------------
# resume: lockout clearing + session discovery
# --------------------------------------------------------------------------
@test
def test_resume_clear_free_limit() -> None:
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "drafts.sqlite"
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE state (key TEXT, name TEXT)")
        conn.executemany(
            "INSERT INTO state (key, name) VALUES (?, ?)",
            [
                ("free-limit", "x"),
                ("abc", "free-usage-limit"),
                ("other", "keep-me"),
                ("quota-exceeded-1", "y"),
            ],
        )
        conn.commit()
        conn.close()

        cfg = base_cfg(Path(d), resume__drafts_db=[str(db)])
        result = resume.clear_free_limit(cfg)
        assert result.ok and result.deleted == 3, result
        assert "cleared 3" in result.summary()

        conn = sqlite3.connect(db)
        rows = [r[0] for r in conn.execute("SELECT name FROM state")]
        conn.close()
        assert rows == ["keep-me"]

        again = resume.clear_free_limit(cfg)
        assert again.ok and again.deleted == 0
        assert "no client-side lockout" in again.summary()

        cfg["resume"]["enabled"] = False
        assert resume.clear_free_limit(cfg).deleted == 0

        broken = Path(d) / "broken.sqlite"
        sqlite3.connect(broken).close()
        cfg2 = base_cfg(Path(d), resume__drafts_db=[str(broken)])
        res = resume.clear_free_limit(cfg2)
        assert not res.ok and res.errors


@test
def test_resume_recent_sessions() -> None:
    with tempfile.TemporaryDirectory() as d:
        db = Path(d) / "opencode.db"
        now_ms = int(time.time() * 1000)
        conn = sqlite3.connect(db)
        conn.execute(
            "CREATE TABLE session_v2 ("
            "id TEXT, title TEXT, directory TEXT, time_updated INTEGER, "
            "parent_id TEXT, time_archived INTEGER)"
        )
        rows = [
            ("s1", "first", "C:\\p1", now_ms, None, None),
            ("s2", "child", "C:\\p2", now_ms, "parent", None),
            ("s3", "archived", "C:\\p3", now_ms, None, now_ms),
            ("s4", "second", "C:\\p4", now_ms - 1000, "", None),
            ("s5", "old", "C:\\p5", now_ms - 10 * 3600 * 1000, None, None),
            ("s6", "third", "C:\\p6", now_ms - 2000, None, 0),
        ]
        conn.executemany("INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)", rows)
        conn.commit()
        conn.close()

        cfg = base_cfg(Path(d), resume__session_db=[str(db)])
        found = resume.recent_sessions(cfg)
        assert [s.id for s in found] == ["s1", "s4", "s6"], [s.id for s in found]
        assert all(s.title and s.directory for s in found)

        cfg["resume"]["max_sessions"] = 0
        assert resume.recent_sessions(cfg) == []
        cfg["resume"]["max_sessions"] = 2
        assert [s.id for s in resume.recent_sessions(cfg)] == ["s1", "s4"]

        # a missing or malformed database is skipped, not fatal
        bad = Path(d) / "bad.sqlite"
        sqlite3.connect(bad).close()
        cfg["resume"]["session_db"] = [str(bad), str(db)]
        assert len(resume.recent_sessions(cfg)) == 2
        cfg["resume"]["session_db"] = [str(Path(d) / "nope.sqlite")]
        assert resume.recent_sessions(cfg) == []


# --------------------------------------------------------------------------
# runner
# --------------------------------------------------------------------------
def main() -> int:
    failed = 0
    for name, fn in TESTS:
        started = time.time()
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL  {name}: {type(exc).__name__}: {exc}")
            import traceback

            traceback.print_exc()
        else:
            print(f"ok    {name} ({(time.time() - started) * 1000:.0f} ms)")
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
