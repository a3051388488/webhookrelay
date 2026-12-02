"""压测：灌 N 条 webhook，验证「零丢失、零重复」。

为什么脚本要自带一个接收器？
    只看数据库的状态不够——数据库说"我发了 3 次"，不代表下游真的收到 3 次。
    真正能证明重复的，是下游按 X-Delivery-Id 记下的次数。
    所以这个脚本在本地起一个计数接收器，跑完核对：收到次数、不同 id 数、重复 id。

前置条件
    API 必须以 ALLOW_PRIVATE_DESTINATIONS=1 启动（转发目标要指向本机）
    worker 必须已经在跑（否则队列不会排空）

用法
    python scripts/load_test.py                    # 默认 1000 条、并发 20
    python scripts/load_test.py --events 200       # 先小规模验证链路
    python scripts/load_test.py --events 5000 --concurrency 50
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from app import security  # noqa: E402

BAR = "=" * 66


# --------------------------------------------------------------------------
# 计数接收器：它就是"下游"，记录每个 X-Delivery-Id 出现了几次
# --------------------------------------------------------------------------


class CountingReceiver:
    def __init__(self, port: int = 0) -> None:
        self._lock = threading.Lock()
        self._hits: collections.Counter[str] = collections.Counter()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                receiver._record(self.headers.get("X-Delivery-Id", "<missing>"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> "CountingReceiver":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _record(self, delivery_id: str) -> None:
        with self._lock:
            self._hits[delivery_id] += 1

    @property
    def received(self) -> int:
        with self._lock:
            return sum(self._hits.values())

    @property
    def unique_ids(self) -> int:
        with self._lock:
            return len(self._hits)

    @property
    def duplicates(self) -> dict[str, int]:
        with self._lock:
            return {key: value for key, value in self._hits.items() if value > 1}


# --------------------------------------------------------------------------
# HTTP 小工具
# --------------------------------------------------------------------------


def _request(method: str, url: str, payload: dict | None = None, timeout: float = 10) -> dict:
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"

    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")
        raise RuntimeError(f"{method} {url} -> HTTP {exc.code}: {detail}") from exc


def _fail(message: str) -> None:
    print(f"\n[X] {message}", file=sys.stderr)
    raise SystemExit(2)


# --------------------------------------------------------------------------
# 灌入阶段
# --------------------------------------------------------------------------


async def _blast(
    base_url: str,
    slug: str,
    secret: str,
    events: int,
    concurrency: int,
    timeout: float,
) -> tuple[list[float], collections.Counter, list[str], float]:
    semaphore = asyncio.Semaphore(concurrency)
    latencies: list[float] = []
    statuses: collections.Counter = collections.Counter()
    failures: list[str] = []
    run_id = uuid.uuid4().hex[:8]

    limits = httpx.Limits(max_connections=concurrency + 5, max_keepalive_connections=concurrency + 5)

    async with httpx.AsyncClient(timeout=timeout, limits=limits) as client:

        async def send(sequence: int) -> None:
            body = json.dumps({"event": "load", "seq": sequence, "run": run_id}).encode()
            timestamp = str(int(time.time()))
            headers = {
                security.TIMESTAMP_HEADER: timestamp,
                security.SIGNATURE_HEADER: security.sign(secret, timestamp, body),
                # 每条必须唯一，否则幂等会把它们合并成一个事件
                security.IDEMPOTENCY_HEADER: f"load-{run_id}-{sequence}",
                "Content-Type": "application/json",
            }
            async with semaphore:
                started = time.perf_counter()
                try:
                    response = await client.post(f"{base_url}/in/{slug}", content=body, headers=headers)
                    latencies.append(time.perf_counter() - started)
                    statuses[response.status_code] += 1
                except Exception as exc:  # noqa: BLE001
                    statuses["error"] += 1
                    failures.append(f"{type(exc).__name__}: {exc}")

        started_at = time.perf_counter()
        await asyncio.gather(*(send(index) for index in range(events)))
        elapsed = time.perf_counter() - started_at

    return latencies, statuses, failures, elapsed


def _percentile(values: list[float], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = (len(ordered) - 1) * ratio
    low, high = math.floor(position), math.ceil(position)
    if low == high:
        return ordered[int(position)]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


# --------------------------------------------------------------------------
# 排空阶段
# --------------------------------------------------------------------------


def _wait_until_drained(base_url: str, timeout: float, interval: float = 0.2) -> tuple[dict, bool]:
    deadline = time.monotonic() + timeout
    stats: dict = {}
    while time.monotonic() < deadline:
        stats = _request("GET", f"{base_url}/api/stats")
        if stats["deliveries"]["in_flight"] == 0:
            return stats, True
        time.sleep(interval)
    return stats, False


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description="Webhook Relay 压测：零丢失、零重复")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--events", type=int, default=1000, help="灌多少条 webhook")
    parser.add_argument("--concurrency", type=int, default=20, help="并发请求数")
    parser.add_argument("--receiver-port", type=int, default=0, help="计数接收器端口，0=随机")
    parser.add_argument("--drain-timeout", type=float, default=180.0, help="等队列排空的超时（秒）")
    parser.add_argument("--timeout", type=float, default=30.0, help="单条请求超时（秒）")
    args = parser.parse_args()

    if args.events <= 0:
        _fail("--events 必须大于 0")

    base_url = args.base_url.rstrip("/")

    # 0. 先确认 API 是活的，并且带 /api/stats（老版本没有）
    try:
        _request("GET", f"{base_url}/healthz")
        _request("GET", f"{base_url}/api/stats")
    except RuntimeError as exc:
        if "404" in str(exc):
            _fail("API 上没有 /api/stats —— 服务跑的是旧代码，重启 API 后再试")
        _fail(f"连不上 API: {exc}")

    receiver = CountingReceiver(port=args.receiver_port).start()

    # 先记一份基线：库里可能已经有别的数据，所以后面一律比增量，不比绝对值
    baseline = _request("GET", f"{base_url}/api/stats")

    print(BAR)
    print("Webhook Relay 压测")
    print(BAR)
    print(f"API          : {base_url}")
    print(f"计数接收器   : http://127.0.0.1:{receiver.port}")
    print(f"事件数       : {args.events}")
    print(f"并发         : {args.concurrency}")
    print()

    slug = f"load-{uuid.uuid4().hex[:6]}"

    try:
        # 1. 建接收端
        source = _request("POST", f"{base_url}/api/sources", {"slug": slug, "description": "压测"})
        secret = source["secret"]
        print(f"[1/4] 建接收端 {slug}")

        # 2. 配转发目标 —— 指向脚本自己的接收器
        try:
            _request(
                "POST",
                f"{base_url}/api/sources/{slug}/destinations",
                {"url": f"http://127.0.0.1:{receiver.port}/hook", "description": "压测接收器"},
            )
        except RuntimeError as exc:
            if "400" in str(exc):
                _fail(
                    "转发目标被拒（SSRF 防护）。压测要指向本机，API 必须这样启动：\n"
                    "    $env:ALLOW_PRIVATE_DESTINATIONS=1\n"
                    "    .\\.venv\\Scripts\\python.exe -m uvicorn app.main:app --port 8000"
                )
            raise
        print(f"[2/4] 配转发目标 -> 127.0.0.1:{receiver.port}/hook")

        # 3. 灌数据
        print(f"[3/4] 灌入 {args.events} 条（并发 {args.concurrency}）...")
        latencies, statuses, failures, ingest_elapsed = asyncio.run(
            _blast(base_url, slug, secret, args.events, args.concurrency, args.timeout)
        )
        accepted = statuses.get(202, 0)
        print(f"      收到 202: {accepted}/{args.events}，耗时 {ingest_elapsed:.2f}s")

        # 4. 等 worker 把队列排空
        print(f"[4/4] 等 worker 投递（超时 {args.drain_timeout:.0f}s）...")
        stats, drained = _wait_until_drained(base_url, args.drain_timeout)
        if not drained:
            print("      队列没排空 —— worker 起来了没？", file=sys.stderr)

        # ---------------- 报告 ----------------
        deliveries = stats.get("deliveries", {})
        by_status = deliveries.get("by_status", {})
        succeeded = by_status.get("succeeded", 0)
        dead = by_status.get("dead", 0)

        # 全部换算成「本次新增」，这样重复跑、库里有旧数据都不影响结论
        base_deliveries = baseline.get("deliveries", {})
        base_status = base_deliveries.get("by_status", {})
        new_events = stats.get("events", 0) - baseline.get("events", 0)
        new_deliveries = deliveries.get("total", 0) - base_deliveries.get("total", 0)
        new_succeeded = succeeded - base_status.get("succeeded", 0)
        new_dead = dead - base_status.get("dead", 0)
        new_attempts = stats.get("attempts", 0) - baseline.get("attempts", 0)
        new_retried = stats.get("retried_deliveries", 0) - baseline.get("retried_deliveries", 0)

        print()
        print(BAR)
        print("灌入阶段")
        print(BAR)
        print(f"  成功 202        : {accepted}")
        print(f"  其他状态        : { {k: v for k, v in statuses.items() if k != 202} or '无'}")
        if failures:
            print(f"  连接失败        : {len(failures)}  例: {failures[0]}")
        print(f"  耗时            : {ingest_elapsed:.2f} s")
        if ingest_elapsed > 0:
            print(f"  吞吐            : {accepted / ingest_elapsed:.1f} req/s")
        if latencies:
            print(f"  延迟 p50 / p95  : {_percentile(latencies, 0.5) * 1000:.1f} ms / {_percentile(latencies, 0.95) * 1000:.1f} ms")
            print(f"  延迟 p99 / max  : {_percentile(latencies, 0.99) * 1000:.1f} ms / {max(latencies) * 1000:.1f} ms")

        print()
        print(BAR)
        print("投递阶段（以下均为本次新增）")
        print(BAR)
        print(f"  投递任务        : {new_deliveries}")
        print(f"  成功 / 死信     : {new_succeeded} / {new_dead}")
        print(f"  尝试总次数      : {new_attempts}")
        print(f"  被重试的任务    : {new_retried}")
        print(f"  下游收到        : {receiver.received} 次 / {receiver.unique_ids} 个不同 X-Delivery-Id")

        # ---------------- 验收 ----------------
        checks: list[tuple[str, bool, str]] = [
            ("事件全部入库", new_events == args.events, f"{new_events} / {args.events}"),
            ("投递任务数 = 事件数", new_deliveries == args.events, f"{new_deliveries} / {args.events}"),
            ("全部投递成功", new_succeeded == args.events, f"succeeded={new_succeeded}"),
            ("无死信", new_dead == 0, f"dead={new_dead}"),
            ("下游收到条数一致", receiver.received == args.events, f"{receiver.received} / {args.events}"),
            ("无重复投递", not receiver.duplicates, f"重复 {len(receiver.duplicates)} 个"),
            ("无重试", new_retried == 0, f"重试 {new_retried} 个"),
        ]

        print()
        print(BAR)
        print("验收")
        print(BAR)
        for name, passed, detail in checks:
            print(f"  [{'PASS' if passed else 'FAIL'}] {name:<18} {detail}")

        all_passed = all(passed for _, passed, _ in checks) and drained

        print()
        if all_passed:
            print("结论: 通过 —— 零丢失、零重复")
            print()
            print("下一步可以试试：再开一个 worker 重跑，重复数应该仍然是 0。")
            print("（多 worker 抢同一条任务时，靠条件 UPDATE 保证只有一个能认领成功）")
        else:
            if not drained:
                print("结论: 未通过 —— 队列没有排空，说明 worker 没在消费")
            else:
                print("结论: 未通过 —— 看上面 FAIL 的那几行")

        return 0 if all_passed else 1
    finally:
        receiver.stop()


if __name__ == "__main__":
    raise SystemExit(main())
