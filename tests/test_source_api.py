import asyncio

import httpx
import pytest

from core.infra.mattermost import ApiError, Mattermost


def test_file_stream_bound_and_origin_are_enforced():
    async def scenario():
        seen = []

        def transport(request):
            seen.append(str(request.url))
            if request.url.path.endswith("/info"):
                return httpx.Response(200, json={"id": "a" * 26, "post_id": "b" * 26, "size": 1})
            return httpx.Response(200, content=b"too large despite metadata")

        api = Mattermost(
            "http://mattermost:8065", "synthetic", transport=httpx.MockTransport(transport)
        )
        try:
            assert (await api.file_info("a" * 26))["size"] == 1
            with pytest.raises(ApiError) as failure:
                await api.file_bytes("a" * 26, 2)
            assert failure.value.code == "file_size"
            with pytest.raises(ApiError):
                await api.file_info("https://outside.invalid")
            assert all(url.startswith("http://mattermost:8065/api/v4/files/") for url in seen)
        finally:
            await api.close()

    asyncio.run(scenario())
