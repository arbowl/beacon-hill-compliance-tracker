"""ingest_client.py - FIXED VERSION
A small, importable client for uploading either a cache.json (how it was found)
or a basic/report JSON (what was found) to a receiver API.

Usage:

    from ingest_client import IngestClient, detect_kind, infer_committee_id

    client = IngestClient(
        base_url="http://172.17.43.95:5000/",
        signing_key_id="",
        signing_key_secret="",
    )

    # 1) Let the client auto-detect from filename + content
    client.upload_file("/path/to/cache.json")
    # -> POST /ingest (no committee_id)
    client.upload_file("/path/to/basic_J14.json")
    # -> POST /ingest?committee_id=J14

    # 2) Or force the type and/or committee id
    client.upload_file("/path/to/foo.json", kind="cache")  # -> POST /ingest
    client.upload_file(
        "/path/to/foo.json", kind="basic", committee_id="J14"
    )  # -> POST /ingest?committee_id=J14

Notes:
- 'basic' uploads expect a list of items. The client sends them directly as
    JSON array.
- committee_id can be inferred from filenames like 'basic_J14.json' or
    'basic-J14-2025.json'.
- You can batch large 'basic' lists with batch_size.
"""

from __future__ import annotations

from enum import Enum
import json
import os
import time
import hashlib
import hmac
import re
from typing import Any, Optional, Literal

import niquests as requests  # type: ignore
from niquests.adapters import HTTPAdapter  # type: ignore
from urllib3.util import Retry

from components.interfaces import get_user_agent
from components.utils import parse_changelog
from version import __version__


class Out(str, Enum):
    """The type of payload to send to the server"""

    CACHE = "cache"
    BASIC = "basic"


OutputData = Literal[Out.CACHE, Out.BASIC, "cache", "basic"]


def detect_kind(path: str) -> OutputData:
    """Detect 'cache' or 'basic' by filename and/or JSON shape.

    Heuristics:
    - filename contains 'cache' -> cache
    - filename startswith 'basic' or contains 'basic_' -> basic
    Raises ValueError if undecidable.
    """
    name = os.path.basename(path).lower()
    if Out.CACHE in name:
        return Out.CACHE
    if name.startswith(Out.BASIC) or "basic_" in name or "report" in name:
        return Out.BASIC
    raise ValueError("Report type not recognized.")


def infer_committee_id(path: str) -> Optional[str]:
    """Best-effort extraction from filenames like:
       basic_J14.json.
    Returns None if not found.
    """
    name = os.path.basename(path)
    # Try common patterns
    m: Optional[re.Match] = re.search(
        r"(?:basic|report)[-_]?([A-Za-z0-9]+)\b", name, re.IGNORECASE
    )
    if m:
        return m.group(1)
    return None


def _make_session(timeout: int, max_retries: int) -> requests.Session:
    s = requests.Session()
    retries = Retry(
        total=max_retries,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retries)
    s.mount("http://", adapter)
    s.mount("https://", adapter)
    s.request = _wrap_timeout(s.request, timeout)
    return s


def _wrap_timeout(fn, timeout: int):
    def _inner(method, url, **kwargs):
        if not kwargs.get("timeout"):
            kwargs["timeout"] = timeout
        return fn(method, url, **kwargs)

    return _inner


def _safe_json(resp: requests.Response) -> dict[str, Any]:
    try:
        return {"ok": resp.ok, "status": resp.status_code, "body": resp.json()}
    except Exception as e:  # pylint: disable=broad-exception-caught
        print(e)
        return {"ok": resp.ok, "status": resp.status_code, "text": (resp.text or "")[:2000]}


def _chunked(seq: list[Any], size: int) -> list[list[Any]]:
    return [seq[i : i + size] for i in range(0, len(seq), size)]


class IngestClient:
    """Client for uploading cache/basic/report JSON to a receiver API."""

    def __init__(
        self,
        base_url: str,
        extra_headers: Optional[dict[str, str]] = None,
        timeout: int = 30,
        retries: int = 3,
        signing_key_id: Optional[str] = None,
        signing_key_secret: Optional[str] = None,
    ) -> None:
        if not base_url:
            raise ValueError("base_url is required")
        self.base_url = base_url.rstrip("/")
        self.session = _make_session(timeout=timeout, max_retries=retries)
        self.headers: dict[str, str] = {"Content-Type": "application/json"}
        if extra_headers:
            self.headers.update(extra_headers)
        self.signing_key_id = signing_key_id
        self.signing_key_secret = signing_key_secret

    def _signed_headers(self, method: str, path: str, body: dict) -> dict[str, str]:
        if not (self.signing_key_id and self.signing_key_secret):
            return {}
        ts = str(int(time.time()))
        body_hash = hashlib.sha256(
            json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        msg = f"{ts}.{method.upper()}.{path}.{body_hash}".encode("utf-8")
        sig = hmac.new(
            self.signing_key_secret.encode("utf-8"), msg, hashlib.sha256
        ).hexdigest()
        return {
            "X-Ingest-Key-Id": self.signing_key_id,
            "X-Ingest-Timestamp": ts,
            "X-Ingest-Signature": sig,
        }

    def upload_file(
        self,
        path: str,
        kind: Optional[OutputData] = None,
        committee_id: Optional[str] = None,
        run_id: Optional[str] = None,
        batch_size: int = 0,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Upload a cache or basic/report JSON to the receiver.

        Args:
            path: Path to JSON file.
            kind: 'cache' or 'basic'. If omitted, we try to detect from
                filename and content.
            committee_id: Required for 'basic' (inferred from filename if
                possible).
            run_id: Optional run id; defaults to current UTC timestamp for
                'basic'.
            batch_size: If >0 and kind == 'basic', split items into batches of
                this size.
            dry_run: If True, do not send HTTP requests; return the would-be
                payload(s).

        Returns:
            A dict with 'endpoint' and 'results' (list per batch or single).
        """
        if not os.path.exists(path):
            print(f"File not found: {path}")
            return {}
        with open(path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        kind = kind or detect_kind(path)
        if kind == Out.CACHE:
            return self._upload_cache(payload, dry_run=dry_run)
        if kind == Out.BASIC:
            cid = committee_id or infer_committee_id(path)
            if not cid:
                raise ValueError(
                    "committee_id is required for basic/report"
                    "uploads and could not be inferred from filename."
                )
            rid = run_id or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            return self._upload_basic(
                cid, payload, rid, batch_size=batch_size, dry_run=dry_run
            )
        raise ValueError(f"Unsupported kind: {kind}")

    def upload_cache_data(
        self,
        cache_data: dict[str, Any],
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Upload a cache dict directly (no intermediate file required).

        Use this instead of upload_file(..., kind='cache') when the cache
        lives in SQLite and must be serialised on demand via cache.to_dict().
        """
        return self._upload_cache(cache_data, dry_run=dry_run)

    def _upload_cache(
        self, cache_payload: dict[str, Any], dry_run: bool = False
    ) -> dict[str, Any]:
        path = "/ingest/cache"
        url = self.base_url + path
        extra = self._signed_headers("POST", path, cache_payload)
        headers = {**self.headers, **extra}
        if dry_run:
            return {
                "endpoint": url,
                "results": [
                    {
                        "status": 0,
                        "dry_run": True,
                        "payload_preview": json.dumps(cache_payload)[:4000],
                    }
                ],
            }
        resp = self.session.post(url, json=cache_payload, headers=headers)
        return {"endpoint": url, "results": [_safe_json(resp)]}

    def _upload_basic(
        self,
        committee_id: str,
        payload: dict[str, Any] | list[dict[str, Any]],
        run_id: str,
        batch_size: int = 0,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        path = "/ingest/basic"
        url = self.base_url + path
        results: list[dict[str, Any]] = []
        # If payload is a list (old format), wrap it in the new structure
        if isinstance(payload, list):
            payload = {"bills": payload}
        # Deduplicate bills by bill_id, keeping first occurrence
        if isinstance(payload.get("bills"), list):
            seen: set[str] = set()
            deduped: list[dict[str, Any]] = []
            for b in payload["bills"]:
                if (bid := b.get("bill_id")) not in seen:
                    seen.add(bid)
                    deduped.append(b)
            if len(deduped) != len(payload["bills"]):
                print(f"Deduped {len(payload['bills'])} → {len(deduped)} bills for {committee_id}")
            payload = {**payload, "bills": deduped}
        # Add committee_id and run_id to the payload
        body = {"committee_id": committee_id, "run_id": run_id, **payload}
        # If batch_size is specified and payload has "bills", batch the bills
        if batch_size > 0 and isinstance(payload.get("bills"), list):
            items = payload["bills"]
            batches = _chunked(items, batch_size)
            for idx, batch in enumerate(batches, start=1):
                batch_body = {
                    "committee_id": committee_id,
                    "run_id": run_id,
                    **{k: v for k, v in payload.items() if k != "bills"},
                    "bills": batch,
                }
                extra = self._signed_headers("POST", path, batch_body)
                headers = {**self.headers, **extra}
                if dry_run:
                    results.append(
                        {
                            "status": 0,
                            "batch": idx,
                            "dry_run": True,
                            "payload_preview": json.dumps(batch_body)[:4000],
                        }
                    )
                    continue
                resp = self.session.post(url, json=batch_body, headers=headers)
                results.append(_safe_json(resp))
        else:
            # Send the entire payload as-is
            extra = self._signed_headers("POST", path, body)
            headers = {**self.headers, **extra}
            if dry_run:
                results.append(
                    {
                        "status": 0,
                        "dry_run": True,
                        "payload_preview": json.dumps(body)[:4000],
                    }
                )
            else:
                resp = self.session.post(url, json=body, headers=headers)
                results.append(_safe_json(resp))
        return {"endpoint": url, "results": results}

    def upload_changelog(
        self,
        changelog_data: Optional[dict[str, Any]] = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Upload changelog and version information to the receiver.

        Args:
            changelog_data: Dictionary containing changelog data. If None,
                          will be auto-generated from CHANGELOG.md
            dry_run: If True, do not send HTTP requests; return the would-be
                    payload.

        Returns:
            A dict with 'endpoint' and 'results'.
        """
        if changelog_data is None:
            try:
                changelog_data = parse_changelog()
            except FileNotFoundError:
                changelog_data = {
                    "current_version": __version__,
                    "user_agent": get_user_agent(),
                    "changelog": [],
                }
        else:
            if "user_agent" not in changelog_data:
                changelog_data["user_agent"] = get_user_agent()

        path = "/ingest/changelog"
        url = self.base_url + path
        extra = self._signed_headers("POST", path, changelog_data)
        headers = {**self.headers, **extra}
        if dry_run:
            return {
                "endpoint": url,
                "results": [
                    {
                        "status": 0,
                        "dry_run": True,
                        "payload_preview": json.dumps(changelog_data)[:4000],
                    }
                ],
            }
        resp = self.session.post(url, json=changelog_data, headers=headers)
        return {"endpoint": url, "results": [_safe_json(resp)]}
