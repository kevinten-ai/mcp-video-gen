import asyncio
import json
from uuid import UUID, uuid4

import httpx
import pytest

from video_gen import providers, server
from video_gen.providers.pixelrouter import PixelRouterProvider

LIVE_KEY = "pr_live_" + "a" * 64
TEST_KEY = "pr_test_" + "b" * 48
LIVE_ID = "live_" + str(uuid4())
TEST_ID = "gen_" + str(uuid4())
MODEL = "alibaba/wan-3-0-video"
VIDEO = "https://cdn.example.org/video.mp4?signature=temporary"
QUOTE = {"sandbox": False, "model": MODEL, "type": "video", "cost_usd": 0.65}
JOB = {**QUOTE, "id": LIVE_ID, "status": "pending"}


@pytest.fixture
def provider(monkeypatch):
    monkeypatch.setenv("PIXEL_ROUTER_MAX_COST", "0.75")
    return PixelRouterProvider(LIVE_KEY)


@pytest.fixture
def exchange(monkeypatch):
    """Capture all httpx calls, including the server's separate video download."""
    requests = []
    replies = []
    client = httpx.AsyncClient

    def respond(request):
        requests.append(request)
        response = replies.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
    )
    return requests, replies


def test_mcp_discovers_optional_provider_without_changing_existing_priority(
    monkeypatch,
):
    monkeypatch.setattr(providers, "_providers", {})
    monkeypatch.setenv("ARK_API_KEY", "fake-ark-key")
    monkeypatch.delenv("PIXEL_ROUTER_API_KEY", raising=False)
    monkeypatch.delenv("DEFAULT_VIDEO_PROVIDER", raising=False)
    server._init_providers()
    assert providers.get_provider("pixelrouter") is None
    monkeypatch.setenv("PIXEL_ROUTER_API_KEY", LIVE_KEY)
    server._init_providers()
    assert server._default_provider_name() == "ark"
    monkeypatch.setenv("DEFAULT_VIDEO_PROVIDER", "pixelrouter")
    assert server._default_provider_name() == "pixelrouter"
    tools = asyncio.run(server.handle_list_tools())
    assert "pixelrouter" in tools[0].inputSchema["properties"]["provider"]["enum"]
    catalog = asyncio.run(server.handle_read_resource("providers://models/pixelrouter"))
    assert "`auto`" in catalog and MODEL in catalog
    assert LIVE_KEY not in catalog


def test_auto_quotes_then_pins_video_with_public_first_frame(provider, exchange):
    requests, replies = exchange
    replies.extend([httpx.Response(200, json=QUOTE), httpx.Response(202, json=JOB)])
    frame = "https://assets.example.org/canoe.webp"
    result = asyncio.run(provider.generate("sunset", 8, "9:16", frame))
    assert result.task_id == LIVE_ID and result.status == "processing"
    quote, submit = requests
    assert [str(r.url) for r in requests] == [
        "https://pixelrouter.ai/v1/quotes",
        "https://pixelrouter.ai/v1/generations",
    ]
    for request in requests:
        assert request.headers["authorization"] == "Bearer " + LIVE_KEY
        assert LIVE_KEY not in request.content.decode()
    assert UUID(submit.headers["Idempotency-Key"]).version == 4
    assert json.loads(quote.content) == {
        "type": "video",
        "model": "auto",
        "prompt": "sunset",
        "duration": 8,
        "aspect_ratio": "9:16",
        "max_cost": 0.75,
        "first_frame": frame,
    }
    assert json.loads(submit.content) == {
        **json.loads(quote.content),
        "model": MODEL,
        "max_cost": 0.65,
    }


def test_lost_ack_replays_same_request_once_without_requoting(
    provider, exchange, monkeypatch
):
    requests, replies = exchange
    replies.extend(
        [
            httpx.Response(200, json=QUOTE),
            httpx.ReadTimeout("lost"),
            httpx.Response(200, json={**JOB, "status": "completed", "output": VIDEO}),
        ]
    )

    async def no_delay(_):
        pass

    monkeypatch.setattr(asyncio, "sleep", no_delay)
    assert asyncio.run(provider.generate("river", model=MODEL)).video_url == VIDEO
    _, first, second = requests
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"]
    assert first.content == second.content


@pytest.mark.parametrize("limit", ["", "nan", "-1", "0", "1e500", "oops"])
def test_invalid_budget_never_submits(monkeypatch, provider, exchange, limit):
    monkeypatch.setenv("PIXEL_ROUTER_MAX_COST", limit)
    assert asyncio.run(provider.generate("river")).status == "failed"
    assert not exchange[0]


@pytest.mark.parametrize(
    "frame",
    [
        "/tmp/in.png",
        "gs://bucket/key",
        "https://127.0.0.1/in",
        "https://host.local/secret",
        "http://a.com/x",
        "https://user:pass@cdn.com/x",
    ],
)
def test_unsafe_first_frame_never_submits(provider, exchange, frame):
    assert asyncio.run(provider.generate("boat", image_url=frame)).status == "failed"
    assert not exchange[0]


@pytest.mark.parametrize(
    "change",
    [
        {"cost_usd": 0.76},
        {"cost_usd": None},
        {"type": "image"},
        {"sandbox": True},
        {"model": "other/video"},
    ],
)
def test_unapproved_quote_stops_before_submit(provider, exchange, change):
    requests, replies = exchange
    replies.append(httpx.Response(200, json={**QUOTE, **change}))
    assert asyncio.run(provider.generate("cloud", model=MODEL)).status == "failed"
    assert len(requests) == 1


def test_price_limit_error_stops_before_submission(provider, exchange):
    requests, replies = exchange
    replies.append(httpx.Response(422, json={"code": "max_cost_exceeded"}))
    result = asyncio.run(provider.generate("ocean"))
    assert result.status == "failed" and "exceeds" in result.error
    assert len(requests) == 1


def test_provider_errors_do_not_disclose_credentials_or_prompt(provider, exchange):
    _, replies = exchange
    replies.append(httpx.Response(422, json={"error": LIVE_KEY + " private prompt"}))
    result = asyncio.run(provider.generate("private prompt"))
    assert result.status == "failed" and "422" in result.error
    assert LIVE_KEY not in result.error and "private prompt" not in result.error


def test_poll_never_resubmits_and_rejects_unusable_results(provider, exchange):
    requests, replies = exchange
    assert asyncio.run(provider.query("../balance")).status == "failed"
    assert not requests
    for status in ("pending", "unknown"):
        replies.append(httpx.Response(200, json={**JOB, "status": status}))
        assert asyncio.run(provider.query(LIVE_ID)).status == "processing"
    replies.append(httpx.Response(503))
    assert asyncio.run(provider.query(LIVE_ID)).status == "processing"
    for change in (
        {"status": "failed"},
        {"id": TEST_ID},
        {"output": None},
        {"output": "file:///etc/test"},
        {"output": "https://[::1]/test"},
    ):
        replies.append(
            httpx.Response(
                200, json={**JOB, "status": "completed", "output": VIDEO, **change}
            )
        )
        assert asyncio.run(provider.query(LIVE_ID)).status == "failed"
    replies.append(
        httpx.Response(200, json={**JOB, "status": "completed", "output": VIDEO})
    )
    assert asyncio.run(provider.query(LIVE_ID)).video_url == VIDEO
    assert all(
        r.method == "GET" and r.url.path == "/v1/generations/" + LIVE_ID
        for r in requests
    )


def test_sandbox_mcp_receipt_and_download_do_not_forward_bearer(
    monkeypatch, exchange, tmp_path
):
    requests, replies = exchange
    monkeypatch.setenv("PIXEL_ROUTER_MAX_COST", "1")
    provider = PixelRouterProvider(TEST_KEY)
    monkeypatch.setattr(providers, "_providers", {"pixelrouter": provider})
    assert asyncio.run(provider.generate("boat", duration=8)).status == "failed"
    assert (
        asyncio.run(
            provider.generate("boat", image_url="https://cdn.com/frame.png")
        ).status
        == "failed"
    )
    assert not requests
    quote = {**QUOTE, "sandbox": True}
    job = {**quote, "id": TEST_ID, "status": "completed", "output": "/media/river.mp4"}
    replies.extend(
        [
            httpx.Response(200, json=quote),
            httpx.Response(200, json=job),
            httpx.Response(200, json=job),
            httpx.Response(200, content=b"sample"),
        ]
    )
    start = asyncio.run(server.handle_call_tool("generate_video", {"prompt": "canoe"}))
    assert TEST_ID in start[0].text
    assert "duration" not in json.loads(requests[1].content)
    done = asyncio.run(
        server.handle_call_tool(
            "query_video_status",
            {
                "provider": "pixelrouter",
                "task_id": TEST_ID,
                "output_directory": str(tmp_path),
            },
        )
    )
    assert "https://pixelrouter.ai/media/river.mp4" in done[0].text
    assert next(tmp_path.iterdir()).read_bytes() == b"sample"
    assert "Authorization" not in requests[-1].headers
