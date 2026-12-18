"""Pixel Router video generation with a per-request USD ceiling."""

from __future__ import annotations

import asyncio
import math
import os
import re
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from . import BaseProvider, VideoResult

ORIGIN = "https://pixelrouter.ai"
TASK_ID = re.compile(r"(?:gen|live)_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
MODELS = {
    "auto": {"name": "Automatic video routing", "pricing": "Quoted per request"},
    "alibaba/wan-3-0-video": {"name": "WAN 3.0", "pricing": "Quoted per request"},
    "bytedance/seedance-2-6": {"name": "Seedance 2.6", "pricing": "Quoted per request"},
}


def _public_https(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        return (
            parsed.scheme == "https"
            and parsed.port in (443, None)
            and parsed.username is None
            and not parsed.fragment
            and not re.search(r"[\\\s]", url)
            and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", host) is not None
            and not host.endswith((".localhost", ".local", ".internal", ".lan"))
        )
    except ValueError:
        return False


def _failed(message: str, task_id: str = "") -> VideoResult:
    return VideoResult(task_id=task_id, status="failed", error=message)


def _http_error(response: httpx.Response) -> str:
    # An API or proxy error might echo a prompt, signed URL or credential.
    if response.status_code == 422:
        try:
            error = response.json()
        except ValueError:
            error = None
        if isinstance(error, dict) and error.get("code") == "max_cost_exceeded":
            return "This video exceeds PIXEL_ROUTER_MAX_COST. Try a shorter clip or another model."
    reason = {
        400: "Check the prompt and video settings.",
        401: "Check PIXEL_ROUTER_API_KEY.",
        402: "Check the balance and API key spending limit.",
        403: "Request declined. Check account access and content policy.",
        404: "Task unavailable. Use the original API key and task ID.",
        422: "Check the model, settings and PIXEL_ROUTER_MAX_COST.",
        429: "Rate limited. Wait before retrying.",
    }.get(response.status_code, "Check the Pixel Router dashboard before resubmitting.")
    return f"Pixel Router HTTP {response.status_code}. {reason}"


class PixelRouterProvider(BaseProvider):
    name = "pixelrouter"
    default_model = "auto"
    models = MODELS
    description = "Pixel Router video generation. Use auto or a video model ID."

    def __init__(self, api_key: str):
        self.api_key = api_key
        self.sandbox = api_key.startswith("pr_test_")

    @property
    def free_tier_info(self) -> str:
        if self.sandbox:
            return "Sandbox key: returns saved samples only."
        return "Live key: prepaid, capped by PIXEL_ROUTER_MAX_COST (USD per video)."

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=ORIGIN + "/v1/",
            headers={"Authorization": f"Bearer {self.api_key}"},
            timeout=60.0,
            follow_redirects=False,
        )

    async def generate(
        self,
        prompt: str,
        duration: int = 5,
        aspect_ratio: str = "16:9",
        image_url: str | None = None,
        model: str | None = None,
    ) -> VideoResult:
        try:
            limit = float(os.getenv("PIXEL_ROUTER_MAX_COST", "0"))
        except ValueError:
            limit = 0
        if not math.isfinite(limit) or limit <= 0:
            return _failed(
                "Set PIXEL_ROUTER_MAX_COST to a positive USD limit per video."
            )

        body = {
            "type": "video",
            "model": model or self.default_model,
            "prompt": prompt,
            "aspect_ratio": aspect_ratio,
            "max_cost": limit,
        }
        if self.sandbox:
            if image_url or duration != 5:
                return _failed(
                    "Sandbox returns saved samples. Omit image_url and use duration 5."
                )
        else:
            body["duration"] = duration
            if image_url:
                if not _public_https(image_url):
                    return _failed(
                        "Pixel Router needs a public HTTPS first-frame image URL."
                    )
                body["first_frame"] = image_url

        try:
            async with self._client() as client:
                quote = await client.post("quotes", json=body)
                if not quote.is_success:
                    return _failed(_http_error(quote))
                data = quote.json()
                if not isinstance(data, dict):
                    return _failed("Invalid Pixel Router quote.")
                price, selected = data.get("cost_usd"), data.get("model")
                if (
                    data.get("type") != "video"
                    or data.get("sandbox") is not self.sandbox
                    or not isinstance(selected, str)
                    or selected in ("", "auto")
                    or body["model"] not in ("auto", selected)
                    or type(price) not in (int, float)
                    or not 0 <= price <= limit
                ):
                    return _failed(
                        "No matching video quote within PIXEL_ROUTER_MAX_COST."
                    )

                # Pin Auto's choice and refuse increases above the quoted price.
                body["model"] = selected
                # The API requires a positive cap, even for a zero-cent quote.
                body["max_cost"] = price or min(limit, 0.001)
                headers = {"Idempotency-Key": str(uuid4())}
                try:
                    response = await client.post(
                        "generations", json=body, headers=headers
                    )
                except httpx.TransportError:
                    # A lost acknowledgement may already represent a paid job.
                    await asyncio.sleep(1)
                    response = await client.post(
                        "generations", json=body, headers=headers
                    )
                if not response.is_success:
                    return _failed(_http_error(response))
                return self._result(response.json())
        except (httpx.HTTPError, ValueError):
            return _failed(
                "Pixel Router request unconfirmed. Check the dashboard before resubmitting."
            )

    async def query(self, task_id: str) -> VideoResult:
        if not TASK_ID.fullmatch(task_id):
            return _failed("Invalid Pixel Router task ID.")
        try:
            async with self._client() as client:
                response = await client.get(f"generations/{task_id}")
                if response.status_code == 429 or response.status_code >= 500:
                    return VideoResult(task_id, "processing")
                if not response.is_success:
                    return _failed(_http_error(response), task_id)
                return self._result(response.json(), task_id)
        except httpx.TransportError:
            return VideoResult(task_id, "processing")
        except (httpx.HTTPError, ValueError):
            return _failed(
                "Could not read the receipt. Query the same task ID again.", task_id
            )

    def _result(self, data: dict, expected: str = "") -> VideoResult:
        task_id = data.get("id") if isinstance(data, dict) else None
        if (
            not isinstance(task_id, str)
            or not TASK_ID.fullmatch(task_id)
            or (expected and expected != task_id)
            or data.get("type") != "video"
            or data.get("sandbox") is not self.sandbox
        ):
            return _failed(
                "Invalid video receipt. Check the dashboard before resubmitting.",
                expected,
            )
        status = data.get("status")
        if status in ("pending", "unknown"):
            return VideoResult(task_id, "processing")
        if status == "failed":
            return _failed(
                "Pixel Router video generation failed. Check the receipt.", task_id
            )
        if status != "completed":
            return _failed("Unexpected status. Query the same task ID again.", task_id)
        output = data.get("output")
        if isinstance(output, str):
            if output.startswith("/media/"):
                output = ORIGIN + output
            if _public_https(output) and self.api_key not in output:
                return VideoResult(task_id, "success", video_url=output)
        return _failed(
            "The video link is missing, invalid or expired. Check the receipt.", task_id
        )
