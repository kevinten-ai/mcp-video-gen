import asyncio

import pytest

from video_gen import server


class Provider:
    called = False
    models = {"known-model": {}}

    async def generate(self, *_args, **_kwargs):
        self.called = True
        raise AssertionError("provider should not be called")


def _install_provider(monkeypatch):
    provider = Provider()
    monkeypatch.setattr(server, "_default_provider_name", lambda: "fake")
    monkeypatch.setattr(server, "get_provider", lambda _name: provider)
    return provider


def test_generate_video_schema_matches_runtime_limits():
    tools = asyncio.run(server.handle_list_tools())
    generate = next(tool for tool in tools if tool.name == "generate_video")
    schema = generate.inputSchema

    assert schema["properties"]["prompt"]["maxLength"] == server.MAX_PROMPT_CHARS
    assert schema["properties"]["duration"]["minimum"] == 1
    assert schema["properties"]["duration"]["maximum"] == 10
    assert schema["properties"]["aspect_ratio"]["enum"] == server.ASPECT_RATIOS
    assert "output_directory" not in schema["properties"]
    assert schema["additionalProperties"] is False


def test_default_model_catalog_resource_can_be_read():
    resources = asyncio.run(server.handle_list_resources())

    assert str(resources[0].uri) == "providers://models"
    content = asyncio.run(server.handle_read_resource(resources[0].uri))
    assert "No providers configured" in content


def test_invalid_duration_is_rejected_before_provider_call(monkeypatch):
    provider = _install_provider(monkeypatch)

    result = asyncio.run(
        server.handle_call_tool("generate_video", {"prompt": "scene", "duration": 999})
    )

    assert "duration" in result[0].text
    assert provider.called is False


def test_unknown_model_is_rejected_before_provider_call(monkeypatch):
    provider = _install_provider(monkeypatch)

    result = asyncio.run(
        server.handle_call_tool(
            "generate_video", {"prompt": "scene", "model": "unknown"}
        )
    )

    assert "Unsupported model" in result[0].text
    assert provider.called is False


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"prompt": "scene", "duration": True}, "duration"),
        ({"prompt": "scene", "image_url": "x" * 4_097}, "image_url"),
        ({"prompt": "scene", "provider": ["fake"]}, "provider"),
    ],
)
def test_generate_video_rejects_invalid_values_before_provider_call(
    monkeypatch, arguments, message
):
    provider = _install_provider(monkeypatch)

    result = asyncio.run(server.handle_call_tool("generate_video", arguments))

    assert message in result[0].text
    assert provider.called is False
