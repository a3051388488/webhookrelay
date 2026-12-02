"""本地调试用的最小 webhook 接收器。

它会把你转发过来的请求原样打印出来——你能直接看到签名头、event id、
attempt 次数和原始 body，用来验证整条转发链路。

用法：
    python scripts/echo_server.py            # 监听 127.0.0.1:9000
    python scripts/echo_server.py --port 9100

配合 ALLOW_PRIVATE_DESTINATIONS=1 使用（否则转发目标不能填 127.0.0.1）。
"""

import argparse
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

INTERESTING_HEADERS = (
    "X-Webhook-Signature",
    "X-Webhook-Timestamp",
    "X-Event-Id",
    "X-Delivery-Id",
    "X-Attempt",
)


class EchoHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 (BaseHTTPRequestHandler 的命名约定)
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)

        print("=" * 64, flush=True)
        print(f"{self.command} {self.path}", flush=True)
        for name in INTERESTING_HEADERS:
            value = self.headers.get(name)
            if value:
                print(f"  {name}: {value}", flush=True)
        print(f"  body: {body.decode('utf-8', 'replace')}", flush=True)

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True}).encode())

    def log_message(self, *args) -> None:
        pass  # 关掉默认的访问日志，只保留上面排过版的输出


def main() -> None:
    parser = argparse.ArgumentParser(description="最小 webhook 接收器")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), EchoHandler)
    print(f"接收器已启动: http://{args.host}:{args.port}/   (Ctrl+C 停止)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
