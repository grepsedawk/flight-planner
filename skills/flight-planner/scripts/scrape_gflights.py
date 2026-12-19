from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import socket
import ssl
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Protocol

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from flight_store import (
    DEFAULT_DB,
    DEFAULT_GRAPH,
    export_graph,
    ingest_dom_rt_batch,
    ingest_google_batch,
    ingest_ssr_batch,
    ingest_ssr_rt_batch,
    init_db,
)

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class BrowserTransport(Protocol):
    def list_tabs(self) -> list[tuple[str, str]]: ...
    def open_tab(self, url: str) -> str: ...
    def eval_js(self, url_substr: str, expr: str) -> str: ...


class _SocketStream:
    """Buffered byte stream over a connected socket so HTTP leftovers are preserved."""

    def __init__(self, sock: socket.socket, initial: bytes = b"") -> None:
        self.sock = sock
        self.buf = bytearray(initial)

    def read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise EOFError("Unexpected EOF from WebSocket peer")
            self.buf.extend(chunk)
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def write_all(self, data: bytes) -> None:
        self.sock.sendall(data)

    def close(self) -> None:
        self.sock.close()


def ws_encode_frame(payload: bytes, opcode: int = 0x1, fin: bool = True, mask: bool = True) -> bytes:
    """Encode an RFC6455 WebSocket frame (client frames are always masked)."""
    b0 = (0x80 if fin else 0) | (opcode & 0x0F)
    mask_bit = 0x80 if mask else 0
    length = len(payload)
    if length < 126:
        header = bytes([b0, mask_bit | length])
    elif length < 65536:
        header = struct.pack("!BBH", b0, mask_bit | 126, length)
    else:
        header = struct.pack("!BBQ", b0, mask_bit | 127, length)

    if not mask:
        return header + payload

    mask_key = os.urandom(4)
    masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return header + mask_key + masked


def ws_recv_frame(stream: _SocketStream) -> tuple[bool, int, bytes]:
    """Read and unmask a single RFC6455 frame from _SocketStream."""
    b0, b1 = stream.read_exact(2)
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    masked = bool(b1 & 0x80)
    length = b1 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", stream.read_exact(2))
    elif length == 127:
        (length,) = struct.unpack("!Q", stream.read_exact(8))
    mask_key = stream.read_exact(4) if masked else b""
    payload = stream.read_exact(length) if length else b""
    if masked:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return fin, opcode, payload


def ws_send_frame(stream: _SocketStream, payload: bytes, opcode: int = 0x1) -> None:
    """Send a single masked client-to-server WebSocket frame."""
    stream.write_all(ws_encode_frame(payload, opcode=opcode, fin=True, mask=True))


def ws_recv_message(stream: _SocketStream) -> tuple[int, bytes]:
    """Read a complete WebSocket message, handling fragmentation and control pings."""
    first_opcode = None
    chunks: list[bytes] = []
    while True:
        fin, opcode, payload = ws_recv_frame(stream)
        if opcode == 0x9:  # PING -> respond with masked PONG
            ws_send_frame(stream, payload, opcode=0xA)
            continue
        if opcode == 0xA:  # PONG
            continue
        if opcode == 0x8:  # CLOSE
            raise EOFError("WebSocket peer closed connection")
        if first_opcode is None:
            first_opcode = opcode
        chunks.append(payload)
        if fin:
            return first_opcode, b"".join(chunks)


def ws_connect(ws_url: str, timeout: float = 25.0) -> _SocketStream:
    """Perform an RFC6455 HTTP/1.1 Upgrade handshake and return a _SocketStream."""
    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    use_tls = parsed.scheme == "wss"
    port = parsed.port or (443 if use_tls else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    raw_sock = socket.create_connection((host, port), timeout=timeout)
    if use_tls:
        raw_sock = ssl.create_default_context().wrap_socket(raw_sock, server_hostname=host)
    raw_sock.settimeout(timeout)

    key = base64.b64encode(os.urandom(16)).decode("ascii")
    host_hdr = f"{host}:{port}" if parsed.port else host
    req = (
        f"GET {path} HTTP/1.1\r\n"
        f"Host: {host_hdr}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n"
        f"\r\n"
    ).encode("ascii")
    raw_sock.sendall(req)

    buf = bytearray()
    while b"\r\n\r\n" not in buf:
        chunk = raw_sock.recv(4096)
        if not chunk:
            raw_sock.close()
            raise ConnectionError("EOF during WebSocket handshake")
        buf.extend(chunk)
    hdr_end = buf.index(b"\r\n\r\n")
    hdr_bytes = bytes(buf[:hdr_end])
    leftover = bytes(buf[hdr_end + 4 :])

    lines = hdr_bytes.decode("latin1").split("\r\n")
    if not lines or "101" not in lines[0]:
        raw_sock.close()
        raise ConnectionError(f"WebSocket handshake failed: {lines[0] if lines else 'empty'}")

    expected_accept = base64.b64encode(
        hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
    ).decode("ascii")
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    if headers.get("sec-websocket-accept") != expected_accept:
        raw_sock.close()
        raise ConnectionError("Invalid Sec-WebSocket-Accept from peer")

    return _SocketStream(raw_sock, leftover)


def cdp_eval(ws_url: str, expr: str, timeout: float = 25.0) -> str:
    """Evaluate JavaScript in a Chrome target via CDP Runtime.evaluate."""
    stream = ws_connect(ws_url, timeout=timeout)
    try:
        cmd = json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {
                "expression": expr,
                "awaitPromise": True,
                "returnByValue": True,
            },
        })
        ws_send_frame(stream, cmd.encode("utf-8"), opcode=0x1)
        while True:
            _, data = ws_recv_message(stream)
            msg = json.loads(data.decode("utf-8"))
            if msg.get("id") != 1:
                continue
            if "error" in msg:
                raise RuntimeError(f"CDP error: {msg['error']}")
            result_wrap = msg.get("result") or {}
            if "exceptionDetails" in result_wrap:
                exc = result_wrap["exceptionDetails"]
                raise RuntimeError(f"JS exception: {exc.get('text') or exc}")
            res = result_wrap.get("result") or {}
            if res.get("type") == "undefined":
                return ""
            val = res.get("value")
            if isinstance(val, str):
                return val
            return json.dumps(val)
    finally:
        stream.close()


class DirectCDPTransport:
    """Talks directly to Chrome's DevTools HTTP + WebSocket interface."""

    def __init__(self, host: str = "127.0.0.1", port: int = 9222, timeout: float = 25.0) -> None:
        self.base = f"http://{host}:{port}"
        self.timeout = timeout

    def _targets(self) -> list[dict]:
        with urllib.request.urlopen(f"{self.base}/json/list", timeout=self.timeout) as r:
            items = json.loads(r.read().decode("utf-8"))
        return [t for t in items if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]

    def list_tabs(self) -> list[tuple[str, str]]:
        return [(t.get("url", ""), t.get("title", "")) for t in self._targets()]

    def open_tab(self, url: str) -> str:
        encoded = urllib.parse.quote(url, safe=":/?&=%#")
        endpoint = f"{self.base}/json/new?{encoded}"
        req = urllib.request.Request(endpoint, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code != 405:
                raise
            with urllib.request.urlopen(endpoint, timeout=self.timeout) as r:
                return r.read().decode("utf-8")

    def eval_js(self, url_substr: str, expr: str) -> str:
        for t in self._targets():
            if url_substr in (t.get("url") or ""):
                return cdp_eval(t["webSocketDebuggerUrl"], expr, timeout=self.timeout)
        raise RuntimeError(f"No open CDP page tab matching URL substring: {url_substr!r}")


class HttpBridgeTransport:
    """Talks to an HTTP-to-CDP relay supporting /?cmd=list|open|eval."""

    def __init__(self, bridge_url: str, timeout: float = 25.0) -> None:
        self.bridge = bridge_url.rstrip("/")
        self.timeout = timeout

    def _call(self, cmd: str, a: str = "", b: str = "") -> str:
        params = {"cmd": cmd}
        if a:
            params["a"] = a
        if b:
            params["b"] = b
        url = f"{self.bridge}/?{urllib.parse.urlencode(params)}"
        with urllib.request.urlopen(url, timeout=self.timeout) as r:
            return r.read().decode("utf-8", errors="replace").strip()

    def list_tabs(self) -> list[tuple[str, str]]:
        tabs = []
        for line in self._call("list").splitlines():
            if " | " in line:
                u, title = line.split(" | ", 1)
                tabs.append((u.strip(), title.strip()))
        return tabs

    def open_tab(self, url: str) -> str:
        return self._call("open", url)

    def eval_js(self, url_substr: str, expr: str) -> str:
        return self._call("eval", url_substr, expr)


def encode_varint(n: int) -> bytes:
    """Encode an unsigned integer as a protobuf base-128 varint."""
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | 0x80 if n else b)
        if not n:
            break
    return bytes(out)


def pb_bytes(field: int, data: str | bytes) -> bytes:
    """Encode a protobuf length-delimited field."""
    raw = data.encode() if isinstance(data, str) else data
    return encode_varint((field << 3) | 2) + encode_varint(len(raw)) + raw


def pb_varint(field: int, val: int) -> bytes:
    """Encode a protobuf varint field."""
    return encode_varint((field << 3) | 0) + encode_varint(val)


def _airport_field_bytes(field: int, spec: str) -> bytes:
    out = bytearray()
    for ap in (s.strip().upper() for s in spec.split(",") if s.strip()):
        ap_msg = pb_varint(1, 1) + pb_bytes(2, ap)
        out.extend(pb_bytes(field, bytes(ap_msg)))
    return bytes(out)


def _build_leg(orig: str, dest: str, date: str) -> bytes:
    return pb_bytes(2, date) + _airport_field_bytes(13, orig) + _airport_field_bytes(14, dest)


def build_tfs(
    orig: str,
    dest: str,
    date: str,
    cabin: str = "economy",
    cheapest: bool = True,
    ret_date: str | None = None,
    ret_orig: str | None = None,
    ret_dest: str | None = None,
) -> str:
    """Encode a Google Flights `tfs` protobuf query token."""
    cabin_map = {"economy": 1, "premium": 2, "business": 3, "first": 4}
    c = cabin_map.get(cabin, 1)
    legs = pb_bytes(3, _build_leg(orig, dest, date))
    if ret_date:
        if ret_orig or ret_dest:
            ro = ret_orig or dest
            rd = ret_dest or orig
            trip_type = 3
        else:
            ro = dest
            rd = orig
            trip_type = 1
        legs += pb_bytes(3, _build_leg(ro, rd, ret_date))
    else:
        trip_type = 2
    msg = (
        pb_varint(1, 28)
        + pb_varint(2, 2)
        + legs
        + pb_varint(8, 1)
        + pb_varint(9, c)
        + pb_varint(14, 1)
    )
    if cheapest:
        msg += pb_bytes(16, b"\x08\xff\xff\xff\xff\xff\xff\xff\xff\xff\x01")
    msg += pb_varint(19, trip_type)
    return base64.urlsafe_b64encode(msg).decode().rstrip("=")


def flight_url(
    orig: str,
    dest: str,
    date: str,
    cabin: str = "economy",
    cheapest: bool = True,
    ret_date: str | None = None,
    ret_orig: str | None = None,
    ret_dest: str | None = None,
) -> str:
    """Build a direct Google Flights search URL with encoded tfs parameter."""
    tfs = build_tfs(
        orig,
        dest,
        date,
        cabin,
        cheapest=cheapest,
        ret_date=ret_date,
        ret_orig=ret_orig,
        ret_dest=ret_dest,
    )
    if cheapest:
        return f"https://www.google.com/travel/flights/search?tfs={tfs}&tfu=EgoIABAAGAAgAigB&hl=en&curr=USD"
    return f"https://www.google.com/travel/flights/search?tfs={tfs}&curr=USD&hl=en"


EXTRACT_JS = r"""(() => {
  const txt = document.body ? document.body.innerText : "";
  const title = document.title || "";
  const home = title.includes("Find Cheap Flights Worldwide");
  const loading = txt.includes("Loading results") && !txt.includes("Top flights") && !txt.includes("No options matching") && !txt.includes("No flights found") && !txt.includes("Best departing flights") && !txt.includes("Other flights");
  const cheapestBtn = [...document.querySelectorAll("button, [role=tab]")].find(e => e.innerText && e.innerText.includes("Cheapest"));
  const cheapestLabel = cheapestBtn ? cheapestBtn.innerText.replace(/\n+/g, " ").trim() : null;
  const items = [...document.querySelectorAll("li")]
    .map(li => li.innerText.replace(/\n+/g, " | ").trim())
    .filter(s => s.includes("$") && (s.includes("hr") || s.includes("min")));
  const noResults = txt.includes("No options matching") || txt.includes("No flights found");
  const captcha = txt.toLowerCase().includes("unusual traffic") || txt.toLowerCase().includes("captcha");
  return { home, loading, noResults, captcha, cheapestLabel, count: items.length, items: items.slice(0, 10), url: location.href };
})()"""

CLICK_CHEAPEST_JS = r"""(() => {
  const el = [...document.querySelectorAll("button, [role=tab]")].find(e => e.innerText && e.innerText.includes("Cheapest"));
  if (el) { el.click(); return true; }
  return false;
})()"""


def _unpack_query(q: list[str] | dict) -> dict:
    """Normalize a list or dict query spec into canonical keys."""
    if isinstance(q, dict):
        return {
            "orig": q["orig"],
            "dest": q["dest"],
            "date": q["date"],
            "cabin": q.get("cabin") or "economy",
            "ret_date": q.get("ret_date"),
            "ret_orig": q.get("ret_orig"),
            "ret_dest": q.get("ret_dest"),
        }
    return {
        "orig": q[0],
        "dest": q[1],
        "date": q[2],
        "cabin": q[3] if len(q) > 3 else "economy",
        "ret_date": q[4] if len(q) > 4 else None,
        "ret_orig": q[5] if len(q) > 5 else None,
        "ret_dest": q[6] if len(q) > 6 else None,
    }


def unique_gf_tabs(transport: BrowserTransport, pool_size: int) -> list[str]:
    seen: list[str] = []
    for u, _ in transport.list_tabs():
        if "google.com/travel/flights" in u and u not in seen:
            seen.append(u)
    while len(seen) < pool_size:
        marker = f"https://www.google.com/travel/flights?slot={len(seen)}&t={int(time.time()*1000)}"
        transport.open_tab(marker)
        time.sleep(0.4)
        seen.append(marker)
    return seen[:pool_size]


def run_wave(
    transport: BrowserTransport,
    queries: list[list[str] | dict],
    out_path: Path,
    pool_size: int = 4,
    wait_s: float = 5.0,
    click_cheapest: bool = False,
) -> list[dict]:
    """Run parallel multi-tab DOM scraping (one-way focus)."""
    results: list[dict] = []
    failed: list[dict] = []

    def process_chunk(chunk: list[dict]) -> list[tuple[dict, dict]]:
        slots = unique_gf_tabs(transport, len(chunk))
        nav_keys: list[tuple[dict, str]] = []
        for idx, q in enumerate(chunk):
            target = flight_url(
                q["orig"], q["dest"], q["date"], q["cabin"],
                cheapest=False, ret_date=q["ret_date"], ret_orig=q["ret_orig"], ret_dest=q["ret_dest"],
            )
            transport.eval_js(slots[idx], f"location.href = {json.dumps(target)}; 'nav'")
            tfs = build_tfs(
                q["orig"], q["dest"], q["date"], q["cabin"],
                cheapest=False, ret_date=q["ret_date"], ret_orig=q["ret_orig"], ret_dest=q["ret_dest"],
            )
            nav_keys.append((q, tfs[:48]))
            time.sleep(0.25)

        time.sleep(wait_s)

        if click_cheapest:
            for _, key in nav_keys:
                try:
                    transport.eval_js(key, CLICK_CHEAPEST_JS)
                except Exception:
                    pass
            time.sleep(2.5)

        chunk_out = []
        for q, key in nav_keys:
            try:
                data = json.loads(transport.eval_js(key, EXTRACT_JS))
                if data.get("loading"):
                    time.sleep(2.5)
                    data = json.loads(transport.eval_js(key, EXTRACT_JS))
            except Exception as e:
                data = {"error": str(e), "count": 0, "items": []}
            chunk_out.append((q, data))
        return chunk_out

    norm_queries = [{k: v for k, v in _unpack_query(q).items()} for q in queries]
    for start in range(0, len(norm_queries), pool_size):
        chunk = norm_queries[start : start + pool_size]
        for q, data in process_chunk(chunk):
            orig, dest, date, cabin = q["orig"], q["dest"], q["date"], q["cabin"]
            if data.get("captcha"):
                print(f"CAPTCHA detected on {orig}->{dest} {date} - stopping wave!", flush=True)
                out_path.write_text(json.dumps(results, indent=2))
                return results
            if data.get("home") or (data.get("count", 0) == 0 and not data.get("noResults")):
                failed.append(q)
                print(f"RETRY_QUEUED {orig}->{dest} {date} [{cabin}]", flush=True)
            else:
                results.append({"query": {k: v for k, v in q.items() if v is not None}, "data": data})
                ch = data.get("cheapestLabel") or ""
                top = (data.get("items") or [""])[0][:100]
                print(f"{orig}->{dest} {date} [{cabin}] | {ch} | {top}", flush=True)
        out_path.write_text(json.dumps(results, indent=2))

    if failed:
        print(f"Retrying {len(failed)} blank/throttled queries (pool=2, wait=6s)...", flush=True)
        time.sleep(3.0)
        for start in range(0, len(failed), 2):
            for q, data in process_chunk(failed[start : start + 2]):
                orig, dest, date, cabin = q["orig"], q["dest"], q["date"], q["cabin"]
                results.append({"query": {k: v for k, v in q.items() if v is not None}, "data": data})
                ch = data.get("cheapestLabel") or ""
                top = (data.get("items") or [""])[0][:100]
                print(f"RETRY_DONE {orig}->{dest} {date} [{cabin}] | n={data.get('count',0)} | {ch} | {top}", flush=True)
            out_path.write_text(json.dumps(results, indent=2))

    return results


def ensure_gf_tab(transport: BrowserTransport) -> None:
    tabs = [u for u, _ in transport.list_tabs() if "google.com/travel/flights" in u]
    if not tabs:
        transport.open_tab("https://www.google.com/travel/flights?curr=USD&hl=en")
        time.sleep(2.5)


def ssr_fetch_js(target_url: str) -> str:
    """Return an async JS snippet that fetches Google Flights SSR HTML and parses ds:1 JSON."""
    return f"""(async () => {{
  const r = await fetch({json.dumps(target_url)});
  const t = await r.text();
  if (r.status === 429 || r.status === 403 || r.url.includes('/sorry/') || t.includes('Our systems have detected unusual traffic')) {{
    return {{bot_check: true, status: r.status, url: r.url}};
  }}
  const m = t.match(/AF_initDataCallback\\(\\{{key:\\s*'ds:1'.*?data:(.*?),\\s*sideChannel:/s);
  const home = t.includes('Find Cheap Flights Worldwide');
  if (!m) {{
    return {{ok: true, status: r.status, url: r.url, no_ds1: true, home, payload_len: t.length, count: 0, items: []}};
  }}
  const data = JSON.parse(m[1]);
  const best = (data[2] && data[2][0]) || [];
  const other = (data[3] && data[3][0]) || [];
  const fmtD = (d) => Array.isArray(d) && d.length >= 3
    ? `${{d[0]}}-${{String(d[1]).padStart(2, '0')}}-${{String(d[2]).padStart(2, '0')}}`
    : null;
  const fmtT = (tm) => Array.isArray(tm)
    ? `${{String(tm[0] ?? 0).padStart(2, '0')}}:${{String(tm[1] ?? 0).padStart(2, '0')}}`
    : null;
  const fmtLay = (x) => {{
    const min = x[0];
    const ap = x[1] || '';
    const ap2 = x[2] && x[2] !== x[1] ? '->' + x[2] : '';
    const dur = typeof min === 'number' ? `${{Math.floor(min / 60)}}h${{String(min % 60).padStart(2, '0')}}m ` : '';
    return `${{dur}}${{ap}}${{ap2}}`.trim();
  }};
  const seen = new Set();
  const rows = [];
  for (const it of [...best, ...other]) {{
    const f = it && it[0];
    const price = it && it[1] && it[1][0] && it[1][0][1];
    if (!f || typeof price !== 'number') continue;
    const origin = f[3];
    const destination = f[6];
    const dep_date = fmtD(f[4]);
    const dep_time = fmtT(f[5]);
    const arr_date = fmtD(f[7]);
    const arr_time = fmtT(f[8]);
    const carriers = Array.isArray(f[1]) ? f[1].join(', ') : null;
    const sig = `${{origin}}|${{destination}}|${{dep_date}}|${{dep_time}}|${{arr_time}}|${{price}}|${{carriers}}`;
    if (seen.has(sig)) continue;
    seen.add(sig);
    const layovers = Array.isArray(f[13]) ? f[13] : [];
    const via_airports = layovers.map(x => x && x[1]).filter(Boolean);
    const airport_change = layovers.some(x => x && x[1] && x[2] && x[1] !== x[2]) ? 1 : 0;
    const layover_note = layovers.length ? layovers.map(fmtLay).join(', ') : null;
    const carryon = it[4] && it[4][6] ? it[4][6][1] : null;
    const bags_note = carryon != null ? 'carryon:' + carryon : null;
    const co2_kg = f[22] && typeof f[22][7] === 'number' ? Math.round(f[22][7] / 1000) : null;
    const flights = Array.isArray(f[2])
      ? f[2].map(l => ((l[22] && l[22][0]) || '') + ((l[22] && l[22][1]) || '')).filter(Boolean).join('/')
      : '';
    rows.push({{
      origin,
      destination,
      dep_date,
      dep_time,
      arr_date,
      arr_time,
      duration_min: typeof f[9] === 'number' ? f[9] : null,
      stops: Array.isArray(f[2]) ? Math.max(0, f[2].length - 1) : null,
      via_airports,
      layover_note,
      airport_change,
      carriers,
      price_usd: Math.round(price),
      self_transfer: 0,
      bags_note,
      co2_kg,
      flights,
    }});
  }}
  rows.sort((a, b) => a.price_usd - b.price_usd);
  return {{
    ok: true,
    status: r.status,
    url: r.url,
    home: home && rows.length === 0,
    total: rows.length,
    count: Math.min(rows.length, 12),
    items: rows.slice(0, 12),
  }};
}})()"""


def run_ssr_wave(
    transport: BrowserTransport,
    queries: list[list[str] | dict],
    out_path: Path,
    delay_s: float = 0.4,
    cheapest: bool = True,
) -> list[dict]:
    """Run in-page Google Flights SSR fetches sequentially over an active browser tab."""
    ensure_gf_tab(transport)
    results: list[dict] = []
    consec_throttle = 0
    for idx, raw_q in enumerate(queries, 1):
        qmeta = _unpack_query(raw_q)
        orig, dest, date, cabin = qmeta["orig"], qmeta["dest"], qmeta["date"], qmeta["cabin"]
        ret_date, ret_orig, ret_dest = qmeta["ret_date"], qmeta["ret_orig"], qmeta["ret_dest"]
        query_out = {k: v for k, v in qmeta.items() if v is not None}
        target = flight_url(
            orig, dest, date, cabin,
            cheapest=cheapest, ret_date=ret_date, ret_orig=ret_orig, ret_dest=ret_dest,
        )
        data = None
        for attempt in range(2):
            raw = ""
            try:
                raw = transport.eval_js("google.com/travel/flights", ssr_fetch_js(target))
                data = json.loads(raw)
                if isinstance(data, str):
                    data = json.loads(data)
                if not isinstance(data, dict):
                    data = {"error": f"unexpected type {type(data).__name__}: {raw[:200]}", "count": 0, "items": []}
                break
            except Exception as e:
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                data = {"error": f"{e} | raw={raw[:160]}", "count": 0, "items": []}

        if data.get("bot_check"):
            results.append({"query": query_out, "data": data})
            out_path.write_text(json.dumps(results, indent=2))
            print(f"BOT_CHECK on {orig}->{dest} {date} status={data.get('status')} url={data.get('url')} - stopping!", flush=True)
            return results

        results.append({"query": query_out, "data": data})
        items = data.get("items") or []
        label = f"{orig}->{dest} {date}" + (f" / {ret_orig or dest}->{ret_dest or orig} {ret_date}" if ret_date else "")
        if items:
            consec_throttle = 0
            it0 = items[0]
            print(
                f"[{idx}/{len(queries)}] {label} [{cabin}] | n={len(items)}/{data.get('total', len(items))} | "
                f"${it0['price_usd']} {it0.get('origin')}->{it0.get('destination')} {it0.get('dep_time')}->{it0.get('arr_time')} ({it0.get('stops')}s {it0.get('carriers')})",
                flush=True,
            )
        else:
            print(f"[{idx}/{len(queries)}] {label} [{cabin}] | n=0 err={data.get('error') or data.get('no_ds1')} home={data.get('home')}", flush=True)
            if data.get("no_ds1") or data.get("home"):
                consec_throttle += 1
                if consec_throttle >= 3:
                    out_path.write_text(json.dumps(results, indent=2))
                    print("SOFT_THROTTLE detected (3 consecutive empty/home responses) - stopping!", flush=True)
                    return results
            else:
                consec_throttle = 0

        if idx % 10 == 0:
            out_path.write_text(json.dumps(results, indent=2))
        if idx < len(queries):
            time.sleep(delay_s)

    out_path.write_text(json.dumps(results, indent=2))
    return results


def _dom_extract_js(expected_tfs_prefix: str = "") -> str:
    return f"""(() => {{
  const url = location.href || "";
  if ({json.dumps(expected_tfs_prefix)} && !url.includes({json.dumps(expected_tfs_prefix)})) {{
    return {{ wrong_url: true, loading: true, url, count: 0, items: [] }};
  }}
  const txt = document.body ? document.body.innerText : "";
  const title = document.title || "";
  const home = title.includes("Find Cheap Flights Worldwide") && !txt.includes("departing flights") && !txt.includes("returning flights");
  const loading = txt.includes("Loading results") && !txt.includes("Top flights") && !txt.includes("No options matching") && !txt.includes("No flights found") && !txt.includes("Best departing flights") && !txt.includes("Other flights") && !txt.includes("Departing flights");
  const cheapestBtn = [...document.querySelectorAll("button, [role=tab]")].find(e => e.innerText && e.innerText.includes("Cheapest"));
  const cheapestLabel = cheapestBtn ? cheapestBtn.innerText.replace(/\\s+/g, " ").trim() : null;
  const items = [...document.querySelectorAll("li")]
    .filter(li => li.offsetHeight > 20)
    .map(li => li.innerText.replace(/\\u00a0/g, " ").replace(/\\n+/g, " | ").trim())
    .filter(s => s.includes(" | ") && s.includes("$") && (s.includes("hr") || s.includes("min")));
  const noResults = txt.includes("No options matching") || txt.includes("No flights found");
  const captcha = url.includes("/sorry/") || txt.includes("Our systems have detected unusual traffic");
  return {{ home, loading, noResults, captcha, hasCheapest: Boolean(cheapestBtn), cheapestLabel, count: items.length, items: items.slice(0, 15), url }};
}})()"""


def ensure_dom_tab(transport: BrowserTransport) -> str:
    tabs = [u for u, _ in transport.list_tabs() if "domslot=1" in u]
    if tabs:
        return "domslot=1"
    transport.open_tab("https://www.google.com/travel/flights?domslot=1&curr=USD&hl=en")
    time.sleep(2.5)
    return "domslot=1"


def run_dom_wave(
    transport: BrowserTransport,
    queries: list[list[str] | dict],
    out_path: Path,
    delay_s: float = 0.6,
) -> list[dict]:
    """Run sequential single-tab DOM scraping (captures Best + Cheapest tabs)."""
    active_key = ensure_dom_tab(transport)
    results: list[dict] = []
    consec_throttle = 0

    for idx, raw_q in enumerate(queries, 1):
        qmeta = _unpack_query(raw_q)
        orig, dest, date, cabin = qmeta["orig"], qmeta["dest"], qmeta["date"], qmeta["cabin"]
        ret_date, ret_orig, ret_dest = qmeta["ret_date"], qmeta["ret_orig"], qmeta["ret_dest"]
        query_out = {k: v for k, v in qmeta.items() if v is not None}

        tfs = build_tfs(
            orig, dest, date, cabin,
            cheapest=True, ret_date=ret_date, ret_orig=ret_orig, ret_dest=ret_dest,
        )
        target = f"https://www.google.com/travel/flights/search?tfs={tfs}&hl=en&curr=USD"
        tfs_prefix = tfs[:32]
        label = f"{orig}->{dest} {date}" + (f" / {ret_orig or dest}->{ret_dest or orig} {ret_date}" if ret_date else "")

        try:
            transport.eval_js(active_key, f"location.href = {json.dumps(target)}; 'nav'")
            active_key = tfs_prefix
        except Exception:
            active_key = ensure_dom_tab(transport)
            try:
                transport.eval_js(active_key, f"location.href = {json.dumps(target)}; 'nav'")
                active_key = tfs_prefix
            except Exception as e2:
                results.append({"query": query_out, "data": {"error": str(e2), "count": 0, "items": []}})
                print(f"[{idx}/{len(queries)}] {label} | NAV_ERR {e2}", flush=True)
                continue

        time.sleep(1.5)
        data: dict = {"count": 0, "items": []}
        deadline = time.time() + 8.5
        extract_js = _dom_extract_js(tfs_prefix)
        while time.time() < deadline:
            try:
                raw = transport.eval_js(active_key, extract_js)
                parsed = json.loads(raw)
                if isinstance(parsed, str):
                    parsed = json.loads(parsed)
                if isinstance(parsed, dict):
                    data = parsed
                    if data.get("captcha"):
                        break
                    if not data.get("loading") and not data.get("wrong_url") and (data.get("count", 0) > 0 or data.get("noResults") or data.get("home")):
                        break
            except Exception:
                pass
            time.sleep(0.5)

        if data.get("captcha"):
            results.append({"query": query_out, "data": data})
            out_path.write_text(json.dumps(results, indent=2))
            print(f"CAPTCHA detected on {label} - stopping!", flush=True)
            return results

        if not data.get("noResults") and not data.get("home") and data.get("count", 0) > 0:
            time.sleep(0.8)
            try:
                d2 = json.loads(transport.eval_js(active_key, extract_js))
                if isinstance(d2, dict) and d2.get("count", 0) >= data.get("count", 0):
                    data = d2
            except Exception:
                pass

            best_items = list(data.get("items") or [])
            merged = list(best_items)
            seen_items = set(merged)
            if data.get("hasCheapest"):
                try:
                    clicked = transport.eval_js(active_key, CLICK_CHEAPEST_JS)
                    if "true" in str(clicked).lower():
                        ch_deadline = time.time() + 3.5
                        d_ch = None
                        while time.time() < ch_deadline:
                            time.sleep(0.7)
                            parsed_ch = json.loads(transport.eval_js(active_key, extract_js))
                            if isinstance(parsed_ch, str):
                                parsed_ch = json.loads(parsed_ch)
                            if isinstance(parsed_ch, dict) and not parsed_ch.get("loading") and parsed_ch.get("items"):
                                d_ch = parsed_ch
                                if parsed_ch.get("items") != best_items:
                                    break
                        if isinstance(d_ch, dict):
                            for it in d_ch.get("items") or []:
                                if it not in seen_items:
                                    seen_items.add(it)
                                    merged.append(it)
                except Exception:
                    pass
            data["items"] = merged
            data["count"] = len(merged)

        results.append({"query": query_out, "data": data})
        items = data.get("items") or []
        if items:
            consec_throttle = 0
            ch = data.get("cheapestLabel") or "no-cheapest-tab"
            print(f"[{idx}/{len(queries)}] {label} [{cabin}] | n={len(items)} | {ch} | {items[0][:100]}", flush=True)
        else:
            print(f"[{idx}/{len(queries)}] {label} [{cabin}] | n=0 noResults={data.get('noResults')} home={data.get('home')} err={data.get('error')}", flush=True)
            if data.get("home") or (not data.get("noResults") and not data.get("wrong_url")):
                consec_throttle += 1
                if consec_throttle >= 3:
                    out_path.write_text(json.dumps(results, indent=2))
                    print("SOFT_THROTTLE detected (3 consecutive empty/home DOM responses) - stopping!", flush=True)
                    return results
            else:
                consec_throttle = 0

        if idx % 5 == 0:
            out_path.write_text(json.dumps(results, indent=2))
        if idx < len(queries):
            time.sleep(delay_s)

    out_path.write_text(json.dumps(results, indent=2))
    return results


def build_urls_payload(queries: list[list[str] | dict], cheapest: bool = True) -> list[dict]:
    """Expand query specs into {query, url} records without invoking a browser."""
    out: list[dict] = []
    for raw_q in queries:
        qmeta = _unpack_query(raw_q)
        query_out = {k: v for k, v in qmeta.items() if v is not None}
        url = flight_url(
            qmeta["orig"], qmeta["dest"], qmeta["date"], qmeta["cabin"],
            cheapest=cheapest, ret_date=qmeta["ret_date"],
            ret_orig=qmeta["ret_orig"], ret_dest=qmeta["ret_dest"],
        )
        out.append({"query": query_out, "url": url})
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Portable Google Flights scraper over Chrome CDP")
    parser.add_argument("spec", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--mode", choices=["ssr", "dom", "tabs"], default="ssr")
    parser.add_argument("--url-only", action="store_true", help="Write [{query, url}] JSON without launching/talking to Chrome")
    parser.add_argument("--host", default="127.0.0.1", help="Chrome remote debugging host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=9222, help="Chrome remote debugging port (default: 9222)")
    parser.add_argument("--bridge", default=None, help="Optional HTTP bridge base URL instead of direct CDP WebSocket")
    parser.add_argument("--delay", type=float, default=0.4)
    parser.add_argument("--pool", type=int, default=4)
    parser.add_argument("--wait", type=float, default=5.0)
    parser.add_argument("--cheapest", action="store_true")
    parser.add_argument("--no-cheapest", action="store_true")
    parser.add_argument("--ingest", action="store_true")
    parser.add_argument("--checked-at", default=dt.date.today().isoformat())
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--graph", type=Path, default=DEFAULT_GRAPH)
    args = parser.parse_args()

    queries = json.loads(args.spec.read_text())
    cheapest = not args.no_cheapest

    if args.url_only:
        payload = build_urls_payload(queries, cheapest=cheapest)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(payload, indent=2))
        print(f"Wrote {len(payload)} Google Flights URLs to {args.out}")
        return

    transport: BrowserTransport = (
        HttpBridgeTransport(args.bridge) if args.bridge else DirectCDPTransport(args.host, args.port)
    )

    if args.mode == "ssr":
        run_ssr_wave(transport, queries, args.out, delay_s=args.delay, cheapest=cheapest)
    elif args.mode == "dom":
        run_dom_wave(transport, queries, args.out, delay_s=max(args.delay, 0.5))
    else:
        run_wave(transport, queries, args.out, pool_size=args.pool, wait_s=args.wait, click_cheapest=args.cheapest)

    if args.ingest:
        conn = init_db(args.db)
        if args.mode == "ssr":
            n = ingest_ssr_batch(conn, args.out, args.checked_at) + ingest_ssr_rt_batch(conn, args.out, args.checked_at)
        else:
            n = ingest_google_batch(conn, args.out, args.checked_at) + ingest_dom_rt_batch(conn, args.out, args.checked_at)
        graph = export_graph(conn, args.graph)
        print(
            f"INGESTED {n} rows -> DB ({args.db}) now has {graph['meta']['node_count']} airports, "
            f"{graph['meta']['edge_count']} one-way edges, {graph['meta']['round_trip_count']} round trips",
            flush=True,
        )


if __name__ == "__main__":
    main()
