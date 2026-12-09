#!/usr/bin/env python3
"""把发布签名密钥写入 GitHub Actions Secrets（REQ-022 的可重复配套工具）。

为什么需要它：`release.yml` 从 Secrets 取密钥，但 GitHub 只接受用仓库公钥做
sealed-box 加密后的密文，网页端之外没有原生入口。手工点网页容易漏配或配错
（例如把 alias 写成 key 名），一旦出错会在发版时才暴露。

前置：
    pip install pynacl        # 仅本脚本需要；CI 与运行时都不依赖它

用法：
    python scripts/push-secrets.py --repo MerlinShieh/a11y-driver
    python scripts/push-secrets.py --repo MerlinShieh/a11y-driver --dry-run

    --token-file   含 PAT 的文件（默认 __github.token，已在 .gitignore）
    --properties   签名配置文件（默认 engine/keystore.properties）
    --base         密钥库相对根目录的解析基准（默认 engine/）

注意：令牌需要该仓库的 `Secrets: write` 权限。脚本只打印 Secret 名字与
GitHub 回执时间，**绝不打印密钥内容**。
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request

SECRET_NAMES = {
    "ANDROID_KEYSTORE_BASE64": "密钥库文件的 base64",
    "ANDROID_KEYSTORE_PASSWORD": "密钥库口令",
    "ANDROID_KEY_ALIAS": "密钥别名",
    "ANDROID_KEY_PASSWORD": "密钥口令",
}


def api(method: str, url: str, token: str, payload: dict | None = None,
        attempts: int = 3, timeout: float = 30.0) -> dict:
    """调用 GitHub API；网络抖动自动重试。

    实测国内访问 api.github.com 偶发读超时，一次性失败会让密钥只传了一半，
    反而更难排查，所以这里必须带退避重试。
    """
    data = json.dumps(payload).encode() if payload is not None else None
    last: Exception | None = None
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
            return json.loads(body) if body else {}
        except urllib.error.HTTPError:
            raise                      # 4xx/5xx 重试无意义，交给调用方判定
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last = exc
            if attempt < attempts:
                delay = 2 ** attempt
                print(f"  第 {attempt} 次请求失败（{exc}），{delay}s 后重试", file=sys.stderr)
                time.sleep(delay)
    raise TimeoutError(str(last))


def parse_properties(path: str) -> dict[str, str]:
    props: dict[str, str] = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            props[key.strip()] = value.strip()
    return props


def build_secrets(props: dict[str, str], base: str) -> dict[str, str]:
    missing = [k for k in ("storeFile", "storePassword", "keyAlias", "keyPassword") if not props.get(k)]
    if missing:
        raise ValueError(f"签名配置缺少字段：{', '.join(missing)}")

    store_path = props["storeFile"]
    if not os.path.isabs(store_path):
        store_path = os.path.join(base, store_path)
    if not os.path.isfile(store_path):
        raise FileNotFoundError(f"找不到密钥库：{store_path}")

    with open(store_path, "rb") as handle:
        raw = handle.read()

    return {
        "ANDROID_KEYSTORE_BASE64": base64.b64encode(raw).decode(),
        "ANDROID_KEYSTORE_PASSWORD": props["storePassword"],
        "ANDROID_KEY_ALIAS": props["keyAlias"],
        "ANDROID_KEY_PASSWORD": props["keyPassword"],
    }


def encrypt(secrets, public_key_b64: str) -> dict[str, str]:
    from nacl import encoding, public  # 延迟导入：没装 pynacl 时给出可读提示

    box = public.SealedBox(public.PublicKey(public_key_b64.encode(), encoding.Base64Encoder()))
    return {
        name: base64.b64encode(box.encrypt(value.encode())).decode()
        for name, value in secrets.items()
    }


def main(argv: list[str] | None = None) -> int:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description="上传发布签名密钥到 GitHub Actions Secrets")
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--token-file", default=os.path.join(root, "__github.token"))
    parser.add_argument("--properties", default=os.path.join(root, "engine", "keystore.properties"))
    parser.add_argument("--base", default=os.path.join(root, "engine"))
    parser.add_argument("--dry-run", action="store_true", help="只校验本地材料，不调用 API")
    args = parser.parse_args(argv)

    try:
        with open(args.token_file, encoding="utf-8") as handle:
            token = handle.read().strip()
    except OSError as exc:
        print(f"读取令牌失败：{exc}", file=sys.stderr)
        return 2
    if not token:
        print("令牌为空", file=sys.stderr)
        return 2

    try:
        secrets = build_secrets(parse_properties(args.properties), args.base)
    except (OSError, ValueError) as exc:
        print(f"本地材料有问题：{exc}", file=sys.stderr)
        return 2

    print("将要上传：")
    for name in SECRET_NAMES:
        print(f"  {name:<28} {len(secrets[name]):>6} 字符  （{SECRET_NAMES[name]}）")
    if args.dry_run:
        print("dry-run，未调用 API")
        return 0

    try:
        key = api("GET", f"https://api.github.com/repos/{args.repo}/actions/secrets/public-key", token)
        encrypted = encrypt(secrets, key["key"])
    except ImportError:
        print("缺少 pynacl：pip install pynacl", file=sys.stderr)
        return 2
    except urllib.error.HTTPError as exc:
        print(f"取仓库公钥失败：HTTP {exc.code}（令牌可能缺少 Secrets: write）", file=sys.stderr)
        return 1
    except TimeoutError as exc:
        print(f"取仓库公钥超时：{exc}", file=sys.stderr)
        return 1

    for name, value in encrypted.items():
        try:
            api("PUT", f"https://api.github.com/repos/{args.repo}/actions/secrets/{name}",
                token, {"encrypted_value": value, "key_id": key["key_id"]})
            print(f"  已写入 {name}")
        except urllib.error.HTTPError as exc:
            print(f"  写入 {name} 失败：HTTP {exc.code}", file=sys.stderr)
            return 1
        except TimeoutError as exc:
            print(f"  写入 {name} 超时：{exc}（重跑本脚本即可，写入是幂等的）", file=sys.stderr)
            return 1

    listed = api("GET", f"https://api.github.com/repos/{args.repo}/actions/secrets", token)
    present = {item["name"] for item in listed.get("secrets", [])}
    absent = [name for name in SECRET_NAMES if name not in present]
    if absent:
        print(f"回读校验失败，缺少：{', '.join(absent)}", file=sys.stderr)
        return 1
    print("回读校验通过：四个 Secret 均已就位")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
