"""Provision exactly one Dellivery sandbox tenant and store its API key locally.

Schema inspection operates on a local response file and never contacts the TMS.
Live provisioning deliberately performs one POST and has no retry loop.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

import httpx


DEFAULT_BASE_URL = "https://em6eedf3kv.ap-south-1.awsapprunner.com"
PAYLOAD = {"name": "Dellivery NDR Rescue"}


def _get_path(value: Any, path: str) -> Any:
    current = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            raise KeyError(path)
        current = current[part]
    return current


def _schema(value: Any, depth: int = 0) -> Any:
    """Describe JSON names/nesting/types without emitting scalar values."""
    if depth >= 8:
        return "nested"
    if isinstance(value, dict):
        return {str(key): _schema(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return {"type": "array", "items": _schema(value[0], depth + 1) if value else "empty"}
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return type(value).__name__


def inspect_response_schema(response_path: Path) -> int:
    try:
        body = json.loads(response_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        print("Response file was not found; no HTTP request was made.", file=sys.stderr)
        return 1
    except (OSError, json.JSONDecodeError) as error:
        print(f"Unable to inspect response schema: {type(error).__name__}.", file=sys.stderr)
        return 1
    print(json.dumps(_schema(body), indent=2, sort_keys=True))
    return 0


def _store_token(env_path: Path, token: str, *, confirm_overwrite: bool) -> None:
    existing = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    lines = existing.splitlines()
    found = False
    output: list[str] = []
    for line in lines:
        if line.lstrip().startswith("TMS_BEARER_TOKEN="):
            found = True
            current = line.split("=", 1)[1].strip()
            if current and not confirm_overwrite:
                raise RuntimeError("TMS_BEARER_TOKEN already exists; rerun with --confirm-overwrite to replace it")
            output.append("TMS_BEARER_TOKEN=" + token)
        else:
            output.append(line)
    if not found:
        if output and output[-1] != "":
            output.append("")
        output.append("TMS_BEARER_TOKEN=" + token)
    env_path.write_text("\n".join(output) + "\n", encoding="utf-8")


def provision_tenant(
    *,
    base_url: str,
    bootstrap_token: str,
    response_key_field: str,
    env_path: Path,
    confirm_overwrite: bool,
    client_factory: Callable[..., httpx.Client] = httpx.Client,
) -> int:
    headers = {"Accept": "application/json"}
    if bootstrap_token.strip():
        headers["Authorization"] = f"Bearer {bootstrap_token.strip()}"

    url = base_url.rstrip("/") + "/v1/sandbox/tenants"
    try:
        # Exactly one POST. No retry transport, loop, or fallback is used.
        with client_factory(timeout=httpx.Timeout(connect=5.0, read=10.0, write=10.0, pool=5.0)) as client:
            response = client.post(url, headers=headers, json=PAYLOAD)
    except httpx.TimeoutException:
        print("Tenant request timed out; outcome is ambiguous. Inspect before retrying.", file=sys.stderr)
        return 1
    except httpx.TransportError as error:
        print(f"Tenant request failed with {type(error).__name__}; outcome is ambiguous. Inspect before retrying.", file=sys.stderr)
        return 1

    if response.status_code < 200 or response.status_code >= 300:
        print(f"Tenant creation failed with HTTP {response.status_code}; no credential was stored.", file=sys.stderr)
        return 1
    try:
        body = response.json()
        token = _get_path(body, response_key_field)
    except (ValueError, KeyError):
        print("Successful response did not contain the requested API-key field; no credential was stored.", file=sys.stderr)
        return 1
    if not isinstance(token, str) or not token.strip():
        print("The API-key field was not a non-empty string; no credential was stored.", file=sys.stderr)
        return 1

    try:
        _store_token(env_path, token.strip(), confirm_overwrite=confirm_overwrite)
    except (OSError, RuntimeError) as error:
        print(f"Credential storage failed: {type(error).__name__}; no secret was printed.", file=sys.stderr)
        return 1
    print("Tenant creation succeeded and the API key was stored in delivery/backend/.env.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Create one Dellivery sandbox tenant.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--response-key-field", help="JSON path containing the generated API key")
    mode.add_argument("--inspect-response-schema", type=Path, help="Inspect a local JSON response without making an HTTP request")
    parser.add_argument("--confirm-overwrite", action="store_true", help="Allow replacing an existing TMS_BEARER_TOKEN")
    args = parser.parse_args()

    if args.inspect_response_schema:
        return inspect_response_schema(args.inspect_response_schema)

    env_path = Path(__file__).resolve().parents[1] / ".env"
    if env_path.exists() and not args.confirm_overwrite:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("TMS_BEARER_TOKEN=") and line.split("=", 1)[1].strip():
                print("TMS_BEARER_TOKEN already exists; no request was made.", file=sys.stderr)
                return 2

    return provision_tenant(
        base_url=os.getenv("TMS_BASE_URL", DEFAULT_BASE_URL),
        bootstrap_token=os.getenv("TMS_PROVISIONING_BEARER_TOKEN", ""),
        response_key_field=args.response_key_field,
        env_path=env_path,
        confirm_overwrite=args.confirm_overwrite,
    )


if __name__ == "__main__":
    raise SystemExit(main())

