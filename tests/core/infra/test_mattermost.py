import asyncio

import httpx
import pytest

from core.infra.mattermost import ApiError, Mattermost


def test_get_retries_but_unknown_post_is_not_retried():
    async def scenario():
        calls = []

        def handler(request):
            calls.append(request.method)
            if request.method == "GET":
                return httpx.Response(503)
            raise httpx.ReadTimeout("fake secret body", request=request)

        async def sleep(_):
            pass

        api = Mattermost(
            "http://mattermost", "fake-secret", transport=httpx.MockTransport(handler), sleep=sleep
        )
        try:
            with pytest.raises(ApiError):
                await api.me()
            assert calls == ["GET"] * 3
            with pytest.raises(ApiError) as exc:
                await api.send("id", "channel", "root", "private synthetic body")
            assert exc.value.unknown
            assert "secret" not in str(exc.value)
            assert calls == ["GET"] * 3 + ["POST"]
        finally:
            await api.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", [429, 503, "timeout", "invalid_json"])
def test_optional_profile_does_not_retry_or_fail_reception(failure):
    async def scenario():
        calls, sleeps = [], []

        def handler(request):
            calls.append(request)
            if failure == "timeout":
                raise httpx.ReadTimeout("private body", request=request)
            if failure == "invalid_json":
                return httpx.Response(200, text="private invalid response")
            return httpx.Response(failure, headers={"Retry-After": "1"})

        async def sleep(delay):
            sleeps.append(delay)

        api = Mattermost(
            "http://mattermost", "fake", transport=httpx.MockTransport(handler), sleep=sleep
        )
        try:
            assert await api.optional_user("a" * 26) is None
            assert len(calls) == 1 and not sleeps
            assert calls[0].extensions["timeout"]["read"] == 2
        finally:
            await api.close()

    asyncio.run(scenario())


def test_optional_profile_has_an_overall_deadline():
    async def scenario():
        canceled = asyncio.Event()

        async def handler(request):
            try:
                await asyncio.Event().wait()
            finally:
                canceled.set()

        api = Mattermost(
            "http://mattermost", "fake", timeout=0.02, transport=httpx.MockTransport(handler)
        )
        try:
            # A transport that ignores HTTP timeouts must still be canceled.
            async with asyncio.timeout(1):
                assert await api.optional_user("a" * 26) is None
            assert canceled.is_set()
        finally:
            await api.close()

    asyncio.run(scenario())


def test_optional_profile_returns_a_successful_response():
    async def scenario():
        profile = {"id": "a" * 26, "username": "requester", "nickname": "架空の質問者"}
        api = Mattermost(
            "http://mattermost",
            "fake",
            transport=httpx.MockTransport(lambda _: httpx.Response(200, json=profile)),
        )
        try:
            assert await api.optional_user(profile["id"]) == profile
        finally:
            await api.close()

    asyncio.run(scenario())


def test_redirect_and_absolute_path_do_not_expose_credentials():
    async def scenario():
        calls = []

        def handler(request):
            calls.append(str(request.url))
            return httpx.Response(302, headers={"Location": "http://other/steal"})

        api = Mattermost("http://mattermost", "fake-secret", transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(ApiError):
                await api.me()
            with pytest.raises(ApiError):
                await api.request("GET", "http://other/")
            assert calls == ["http://mattermost/api/v4/users/me"]
        finally:
            await api.close()

    asyncio.run(scenario())


def test_lookup_checks_identity_and_destination_not_just_body():
    async def scenario():
        def handler(request):
            base = {"root_id": "root", "channel_id": "channel", "props": {"ito_delivery_id": "d"}}
            return httpx.Response(
                200,
                json={
                    "order": ["a", "b"],
                    "posts": {
                        "a": dict(base, id="a", user_id="attacker"),
                        "b": dict(base, id="b", user_id="ito"),
                    },
                },
            )

        api = Mattermost("http://mattermost", "fake", transport=httpx.MockTransport(handler))
        try:
            found = await api.lookup_delivery("d", "ito", "channel", "root")
            assert found["id"] == "b"
            assert await api.lookup_delivery("d", "ito", "wrong", "root") is None
        finally:
            await api.close()

    asyncio.run(scenario())


def test_thread_uses_supported_page_size_and_explicit_cursor():
    async def scenario():
        root = {"id": "root", "create_at": 1, "reply_count": 2}
        a = {"id": "a", "create_at": 2}
        b = {"id": "b", "create_at": 3}
        cursors = []

        def handler(request):
            if request.url.path.endswith("/posts/root"):
                return httpx.Response(200, json=root)
            assert int(request.url.params["perPage"]) <= 200
            assert request.url.params["direction"] == "down"
            cursors.append(request.url.params["fromPost"])
            if cursors[-1] == "root":
                data = {"posts": {"root": root, "a": a}, "has_next": True}
            else:
                assert request.url.params["fromCreateAt"] == "2"
                data = {"posts": {"root": root, "b": b}, "has_next": False}
            return httpx.Response(200, json=data)

        api = Mattermost("http://mattermost", "fake", transport=httpx.MockTransport(handler))
        try:
            posts, complete = await api.thread("root")
            assert complete and [p["id"] for p in posts] == ["root", "a", "b"]
            assert cursors == ["root", "a"]
            posts, complete = await api.thread("root", limit=2)
            assert not complete and len(posts) == 2
        finally:
            await api.close()

    asyncio.run(scenario())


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
