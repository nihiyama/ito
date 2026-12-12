import asyncio
import json
import re
from collections.abc import AsyncIterator
from urllib.parse import urlsplit

import httpx
from websockets.asyncio.client import connect

from core.infra.config import RelayError


class ApiError(RelayError):
    def __init__(self, code="unavailable", *, unknown=False, retryable=False, delay=1):
        super().__init__(
            "Mattermostへの接続を確認してください。"
            if code == "unavailable"
            else "Mattermostの認証・権限・対象の存在を確認してください。"
        )
        self.code = code
        self.unknown = unknown
        self.retryable = retryable
        self.delay = delay


class Mattermost:
    def __init__(self, url, token, *, timeout=10, transport=None, sleep=asyncio.sleep):
        self.url = url.rstrip("/")
        self._token = token
        self.sleep = sleep
        self.timeout = timeout
        self.http = httpx.AsyncClient(
            base_url=self.url + "/api/v4/",
            headers={"Authorization": "Bearer " + token},
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            trust_env=False,
        )

    async def close(self):
        await self.http.aclose()

    async def request(self, method, path, *, retry_get=True, **kwargs):
        # No caller-controlled absolute URL, redirect or alternative credential route.
        if ":" in path or path.startswith("/") or ".." in path:
            raise ApiError("invalid_path")
        attempts = 3 if method == "GET" and retry_get else 1
        for attempt in range(attempts):
            try:
                response = await self.http.request(method, path, **kwargs)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                error = ApiError(retryable=True)
            except httpx.TransportError:
                error = ApiError(unknown=method != "GET", retryable=method == "GET")
            else:
                status = response.status_code
                if 200 <= status < 300:
                    try:
                        return response.json()
                    except (ValueError, UnicodeError):
                        raise ApiError("invalid_response", unknown=method != "GET") from None
                delay = 1
                if status == 429:
                    try:
                        delay = max(1, int(response.headers.get("Retry-After", "1")))
                    except ValueError:
                        delay = 60
                error = ApiError(
                    str(status),
                    unknown=method != "GET" and (status >= 500 or status in {408, 409}),
                    retryable=status == 429 and delay <= 60 or method == "GET" and status >= 500,
                    delay=delay,
                )
            if not error.retryable or attempt == attempts - 1:
                raise error from None
            await self.sleep(max(error.delay, 2**attempt))
        raise ApiError()

    async def me(self):
        return await self.request("GET", "users/me")

    async def user(self, user_id):
        return await self.request("GET", "users/" + user_id)

    async def user_by_name(self, username: str):
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", username):
            raise RelayError("担当者のユーザー名は @ を除いて指定してください。")
        return await self.request("GET", "users/username/" + username)

    async def optional_user(self, user_id):
        "Read a display-only profile without delaying or failing case reception."
        limit = min(self.timeout, 2)
        try:
            async with asyncio.timeout(limit):
                return await self.request("GET", "users/" + user_id, retry_get=False, timeout=limit)
        except (ApiError, TimeoutError):
            return None

    async def channels(self, user_id):
        return await self.request("GET", f"users/{user_id}/channels")

    async def channel(self, channel_id):
        return await self.request("GET", "channels/" + channel_id)

    async def membership(self, channel_id, user_id):
        return await self.request("GET", f"channels/{channel_id}/members/{user_id}")

    async def post(self, post_id):
        return await self.request("GET", "posts/" + post_id)

    async def file_info(self, file_id):
        if not file_id.isalnum() or len(file_id) != 26:
            raise ApiError("invalid_path")
        return await self.request("GET", "files/" + file_id + "/info")

    async def file_bytes(self, file_id, limit):
        if not file_id.isalnum() or len(file_id) != 26:
            raise ApiError("invalid_path")
        try:
            async with self.http.stream("GET", "files/" + file_id) as response:
                if response.status_code != 200:
                    raise ApiError(str(response.status_code))
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise ApiError("file_size")
                    chunks.append(chunk)
                return b"".join(chunks)
        except httpx.TransportError:
            raise ApiError("unavailable") from None

    async def posts_since(self, channel_id, since):
        return await self.request("GET", f"channels/{channel_id}/posts", params={"since": since})

    async def posts_page(self, channel_id, before=""):
        params = {"per_page": 200, "collapsedThreads": "false"}
        if before:
            params["before"] = before
        return await self.request("GET", f"channels/{channel_id}/posts", params=params)

    async def thread(self, root, limit=1000):
        parent = await self.post(root)
        collected = {root: parent}
        cursor = parent
        for _ in range(limit // 200 + 2):
            data = await self.request(
                "GET",
                f"posts/{root}/thread",
                params={
                    "perPage": min(200, limit),
                    "direction": "down",
                    "fromPost": cursor["id"],
                    "fromCreateAt": cursor["create_at"],
                },
            )
            fresh = [p for key, p in data.get("posts", {}).items() if key not in collected]
            collected.update(data.get("posts", {}))
            posts = sorted(collected.values(), key=lambda p: (p["create_at"], p["id"]))
            if len(posts) > limit or data.get("first_inaccessible_post_time"):
                return posts[:limit], False
            if not data.get("has_next") and not data.get("next_post_id"):
                count = int(collected.get(root, {}).get("reply_count", len(posts) - 1))
                return posts, root in collected and count < len(posts)
            if not fresh:
                return posts, False
            cursor = max(fresh, key=lambda p: (p["create_at"], p["id"]))
        return list(collected.values())[:limit], False

    async def send(self, delivery_id, channel_id, root_id, body):
        return await self.request(
            "POST",
            "posts",
            json={
                "channel_id": channel_id,
                "root_id": root_id or "",
                "message": body,
                "pending_post_id": str(delivery_id),
                "props": {"ito_delivery_id": str(delivery_id)},
            },
        )

    async def lookup_delivery(self, delivery_id, user_id, channel_id, root_id):
        matches = {}
        before = ""
        seen = set()
        for _ in range(50):
            data = await self.posts_page(channel_id, before)
            posts = data.get("posts", {})
            order = data.get("order", [])
            for post in posts.values():
                if (
                    post.get("props", {}).get("ito_delivery_id") == str(delivery_id)
                    and post.get("user_id") == user_id
                    and post.get("channel_id") == channel_id
                    and post.get("root_id", "") == (root_id or "")
                    and not post.get("delete_at")
                ):
                    matches[post["id"]] = post
            if len(order) < 200:
                return next(iter(matches.values())) if len(matches) == 1 else None
            if not order or order[-1] in seen:
                return None
            before = order[-1]
            seen.add(before)
        return None

    async def events(self) -> AsyncIterator[dict]:
        parts = urlsplit(self.url)
        uri = (
            ("wss" if parts.scheme == "https" else "ws")
            + "://"
            + parts.netloc
            + "/api/v4/websocket"
        )
        async with connect(
            uri, proxy=None, open_timeout=self.timeout, max_size=4 * 1024 * 1024, max_queue=16
        ) as socket:
            if (
                socket.request.headers.get("Host", "").lower() != parts.netloc.lower()
                or socket.request.path != "/api/v4/websocket"
            ):
                raise ApiError("redirect")
            await socket.send(
                json.dumps(
                    {"seq": 1, "action": "authentication_challenge", "data": {"token": self._token}}
                )
            )
            async for raw in socket:
                try:
                    event = json.loads(raw)
                except (ValueError, TypeError):
                    raise ApiError("invalid_event") from None
                if event.get("seq_reply") == 1 and event.get("status") != "OK":
                    raise ApiError("authentication")
                yield event
