import asyncio
import base64

import pytest

from video_gen import server
from video_gen.io_limits import (
    DownloadTooLarge,
    decode_base64_limited,
    stream_to_new_file,
    load_local_bytes,
)
from video_gen.providers import veo


class FakeResponse:
    def __init__(self, content=b"video", headers=None, chunks=None):
        self.status_code = 200
        self.content = content
        self.headers = headers or {}
        self.chunks = chunks

    async def aiter_bytes(self):
        if self.chunks is not None:
            for chunk in self.chunks:
                yield chunk
        else:
            yield self.content


class FakeStream:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *_args):
        return None


class FakeClient:
    def __init__(self, captured, response=None, **kwargs):
        self.captured = captured
        self.response = response or FakeResponse()
        captured["client_kwargs"] = kwargs
        captured["constructed"] = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, url, **kwargs):
        self.captured["url"] = url
        return self.response

    def stream(self, method, url, **kwargs):
        self.captured["method"] = method
        self.captured["url"] = url
        return FakeStream(self.response)


def test_auto_download_keeps_tls_verification_enabled(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr(
        server.httpx,
        "AsyncClient",
        lambda **kwargs: FakeClient(captured, **kwargs),
    )

    result = asyncio.run(
        server._try_download("https://cdn.example/video.mp4", str(tmp_path), "veo")
    )

    assert result is not None
    assert captured["client_kwargs"].get("verify", True) is True


def test_auto_download_rejects_non_http_urls(monkeypatch, tmp_path):
    captured = {"constructed": False}
    monkeypatch.setattr(
        server.httpx,
        "AsyncClient",
        lambda **kwargs: FakeClient(captured, **kwargs),
    )

    result = asyncio.run(
        server._try_download("file:///etc/passwd", str(tmp_path), "veo")
    )

    assert result is None
    assert captured["constructed"] is False


def test_auto_download_handles_malformed_urls(monkeypatch, tmp_path):
    captured = {"constructed": False}
    monkeypatch.setattr(
        server.httpx,
        "AsyncClient",
        lambda **kwargs: FakeClient(captured, **kwargs),
    )

    result = asyncio.run(server._try_download("http://[", str(tmp_path), "veo"))

    assert result is None
    assert captured["constructed"] is False


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost/video.mp4",
        "http://service.local/video.mp4",
        "http://127.0.0.1/video.mp4",
        "http://[::1]/video.mp4",
    ],
)
def test_auto_download_rejects_local_network_urls(monkeypatch, tmp_path, url):
    captured = {"constructed": False}
    monkeypatch.setattr(
        server.httpx,
        "AsyncClient",
        lambda **kwargs: FakeClient(captured, **kwargs),
    )

    result = asyncio.run(server._try_download(url, str(tmp_path), "veo"))

    assert result is None
    assert captured["constructed"] is False


def test_stream_to_file_removes_partial_output_on_limit(tmp_path):
    destination = tmp_path / "video.mp4"
    response = FakeResponse(chunks=[b"123", b"45"])

    with pytest.raises(DownloadTooLarge):
        asyncio.run(stream_to_new_file(response, destination, max_bytes=4))

    assert not destination.exists()


def test_auto_download_stops_at_limit_and_leaves_no_file(monkeypatch, tmp_path):
    captured = {}
    response = FakeResponse(chunks=[b"123", b"45"])
    monkeypatch.setattr(server, "MAX_REMOTE_MEDIA_BYTES", 4)
    monkeypatch.setattr(
        server.httpx,
        "AsyncClient",
        lambda **kwargs: FakeClient(captured, response, **kwargs),
    )

    result = asyncio.run(
        server._try_download("https://cdn.example/video.mp4", str(tmp_path), "veo")
    )

    assert result is None
    assert list(tmp_path.iterdir()) == []


def test_audio_output_is_bounded_and_never_overwrites(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "MAX_AUDIO_OUTPUT_BYTES", 4)
    with pytest.raises(ValueError, match="maximum"):
        server._save_audio_bytes(b"12345", str(tmp_path), "tts")

    monkeypatch.setattr(server, "MAX_AUDIO_OUTPUT_BYTES", 100)
    monkeypatch.setattr(server, "_output_basename", lambda _prefix: "fixed")
    existing = tmp_path / "fixed.mp3"
    existing.write_bytes(b"user-data")
    with pytest.raises(FileExistsError):
        server._save_audio_bytes(b"audio", str(tmp_path), "tts")
    assert existing.read_bytes() == b"user-data"


def test_base64_decoder_checks_encoded_size_and_validity():
    encoded = base64.b64encode(b"12345").decode()
    with pytest.raises(DownloadTooLarge):
        decode_base64_limited(encoded, max_bytes=4, label="video")
    with pytest.raises(ValueError, match="Base64"):
        decode_base64_limited("not-%%%", max_bytes=100, label="video")


def test_local_media_reader_limits_bytes_and_detects_changes(tmp_path, monkeypatch):
    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"12345")
    with pytest.raises(ValueError, match="maximum"):
        load_local_bytes(
            str(audio), max_bytes=4, allowed_suffixes={".wav"}, label="Audio"
        )

    backing = audio.open("rb")

    class ShortSource:
        name = str(audio)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            backing.close()
            return False

        def fileno(self):
            return backing.fileno()

        def read(self, _size):
            return b"1"

    monkeypatch.setattr(type(audio), "open", lambda *_args, **_kwargs: ShortSource())
    with pytest.raises(ValueError, match="changed"):
        load_local_bytes(
            str(audio), max_bytes=10, allowed_suffixes={".wav"}, label="Audio"
        )


def test_veo_reference_image_keeps_tls_verification_enabled(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        veo.httpx,
        "AsyncClient",
        lambda **kwargs: FakeClient(
            captured,
            FakeResponse(content=b"image", headers={"content-type": "image/png"}),
            **kwargs,
        ),
    )

    result = asyncio.run(
        veo.VeoProvider("project")._load_image("https://cdn.example/image.png")
    )

    assert result is not None
    assert captured["client_kwargs"].get("verify", True) is True


def test_veo_reference_image_rejects_local_network_urls(monkeypatch):
    captured = {"constructed": False}
    monkeypatch.setattr(
        veo.httpx,
        "AsyncClient",
        lambda **kwargs: FakeClient(captured, **kwargs),
    )

    result = asyncio.run(
        veo.VeoProvider("project")._load_image("http://127.0.0.1/private.png")
    )

    assert result is None
    assert captured["constructed"] is False


def test_veo_reference_image_rejects_oversized_remote_files(monkeypatch):
    captured = {}
    response = FakeResponse(
        content=b"small fixture",
        headers={
            "content-type": "image/png",
            "content-length": str(veo.MAX_REFERENCE_IMAGE_BYTES + 1),
        },
    )
    monkeypatch.setattr(
        veo.httpx,
        "AsyncClient",
        lambda **kwargs: FakeClient(captured, response, **kwargs),
    )

    result = asyncio.run(
        veo.VeoProvider("project")._load_image("https://cdn.example/large.png")
    )

    assert result is None


def test_veo_reference_image_stops_streams_without_content_length(monkeypatch):
    captured = {}
    monkeypatch.setattr(veo, "MAX_REFERENCE_IMAGE_BYTES", 4)
    monkeypatch.setattr(
        veo.httpx,
        "AsyncClient",
        lambda **kwargs: FakeClient(
            captured,
            FakeResponse(content=b"12345", headers={"content-type": "image/png"}),
            **kwargs,
        ),
    )

    result = asyncio.run(
        veo.VeoProvider("project")._load_image("https://cdn.example/large.png")
    )

    assert result is None
