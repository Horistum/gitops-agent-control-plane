"""One command/v2 turn with a trusted Chat Completions server on 127.0.0.1."""
from __future__ import annotations

import argparse
import http.client
import re
import sys

from control_plane_core import compact_prompt_schema, stable_prompt_json
from .diagnostics import provider_error
from .io import Closed, canonical, loads
from .openai_adapter import decode_completion

PROVIDER = "local-chat-completions"
MAX_BYTES = 2_000_000


def exchange(port, timeout, *, body=None, request_id=None):
    """No proxies, redirects, authorization headers, remote hosts or automatic retries."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        if body is None:
            connection.request("GET", "/v1/models")
        else:
            connection.request("POST", "/v1/chat/completions", body=canonical(body),
                               headers={"Content-Type": "application/json", "X-Client-Request-Id": request_id})
        response = connection.getresponse()
        if response.status != 200:
            raise Closed(f"Local inference server returned HTTP {response.status}")
        data = response.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise Closed("Local server response exceeds byte limit")
        return data
    finally:
        connection.close()


def handle(envelope, args):
    model = envelope.get("model")
    if not isinstance(model, str) or not model.strip():
        raise Closed("Set the model to the exact ID exposed by the local server")
    if args.check:
        if envelope.get("schema") != "command-reasoning/check/v1":
            raise Closed("Readiness requires a check request")
        listing = loads(exchange(args.port, args.timeout))
        if not any(isinstance(row, dict) and row.get("id") == model for row in listing.get("data", [])):
            raise Closed("Requested model is absent from the local /v1/models list")
        return {"schema": envelope["schema"], "ready": True, "protocol": 2, "model_called": False}
    effect = envelope.get("effect_id")
    if (envelope.get("schema") != "command-reasoning/v2" or not isinstance(effect, str)
            or not re.fullmatch(r"[a-f0-9]{64}", effect)):
        raise Closed("Local inference requires a command/v2 request with a valid effect ID")
    # Keep one system message for models whose chat template requires strict alternation.
    schema = canonical(compact_prompt_schema(envelope["output_schema"])).decode()
    messages = [
        {"role": "system", "content": envelope["instructions"] + "\nReturn JSON matching this schema:\n" + schema},
        {"role": "user", "content": stable_prompt_json(envelope["input"])},
    ]
    body = {"model": model, "messages": messages, "stream": False, "max_tokens": args.max_output_tokens,
            "response_format": {"type": "json_object"}}
    response = exchange(args.port, args.timeout, body=body, request_id=effect)
    return decode_completion(response, provider=PROVIDER, model=model)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8080, help="Local server port on 127.0.0.1")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--max-output-tokens", type=int, default=8192)
    parser.add_argument("--check", action="store_true", help="Check the model listing without generating a response")
    args = parser.parse_args(argv)
    try:
        if not (1 <= args.port <= 65535 and 1 <= args.timeout <= 3600 and 1 <= args.max_output_tokens <= 1_000_000):
            raise Closed("Invalid port, timeout or token bound")
        data = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise Closed("Provider request exceeds byte limit")
        result = handle(loads(data), args)
        sys.stdout.buffer.write(canonical(result) + b"\n")
        return 0
    except Exception as exc:
        print(canonical(provider_error(exc, provider=PROVIDER)).decode(), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
