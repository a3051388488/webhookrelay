"""手动发一条带签名的 webhook，用来本地联调。

用法：
    # 指向本机某个接收端（用 slug，不用记完整 URL）
    python scripts/send_signed_webhook.py --slug demo --secret <secret>

    # 指向部署好的实例
    python scripts/send_signed_webhook.py --url https://relay.example.com/in/demo --secret <secret>

    # 指定内容与幂等键
    python scripts/send_signed_webhook.py --slug demo --secret <secret> ^
        --payload "{\"event\":\"order.paid\"}" --idempotency-key evt_001
"""

import argparse
import sys
import time
from pathlib import Path

# 让脚本能直接 `python scripts/xxx.py` 跑，不用先装包
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from app import security  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="发送一条签名 webhook")
    parser.add_argument("--slug", default="demo", help="接收端 slug（默认 demo）")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument(
        "--url",
        default=None,
        help="完整地址，给了它就用它（优先级高于 --slug / --base-url）",
    )
    parser.add_argument("--secret", required=True, help="接收端的签名密钥")
    parser.add_argument("--payload", default='{"event":"test","amount":100}')
    parser.add_argument("--idempotency-key", default=None)
    args = parser.parse_args()

    target = args.url or f"{args.base_url.rstrip('/')}/in/{args.slug}"

    body = args.payload.encode()
    timestamp = str(int(time.time()))
    headers = {
        security.TIMESTAMP_HEADER: timestamp,
        security.SIGNATURE_HEADER: security.sign(args.secret, timestamp, body),
        "Content-Type": "application/json",
    }
    if args.idempotency_key:
        headers[security.IDEMPOTENCY_HEADER] = args.idempotency_key

    # 先把目标打出来：401 最常见的坑就是「地址和密钥不是同一个接收端的」
    print(f"POST {target}", flush=True)

    try:
        response = httpx.post(target, content=body, headers=headers, timeout=10)
    except httpx.HTTPError as exc:
        print(f"请求失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        print("检查一下服务起来没有、端口对不对。", file=sys.stderr)
        return 2

    print(f"{response.status_code} {response.text}", flush=True)

    if response.status_code == 401:
        print(
            "提示：401 = 验签失败。最常见的原因是 --slug 和 --secret 不属于同一个接收端。\n"
            "      先 GET /api/sources 看看有哪些 slug，再用对应那一个的 secret。",
            file=sys.stderr,
        )
    elif response.status_code == 404:
        print(
            f"提示：404 = 没有这个接收端。确认 slug「{args.slug}」存在，"
            "或者先在 /api/sources 里建一个。",
            file=sys.stderr,
        )

    return 0 if response.is_success else 1


if __name__ == "__main__":
    raise SystemExit(main())
