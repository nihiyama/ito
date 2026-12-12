from copy import deepcopy
from uuid import uuid4

from core.crud.database import all_rows
from core.infra.mattermost import ApiError
from core.schemas.posts import Post
from core.services.delivery import Dispatcher
from core.services.review import ReviewService, now_ms

ITO, REQUESTER, REVIEWER, OTHER = (c * 26 for c in "iqrv")
SOURCE_A, SOURCE_B, REVIEW = (c * 26 for c in "abc")


class FakeMattermost:
    url = "http://mattermost:8065"

    def __init__(self):
        self.channel_data = {
            cid: {"id": cid, "type": "O", "team_id": "team", "name": cid}
            for cid in [SOURCE_A, SOURCE_B, REVIEW]
        }
        self.users = {
            ITO: {"id": ITO, "username": "ito", "is_bot": True, "roles": "system_user"},
            REQUESTER: {"id": REQUESTER, "username": "requester", "is_bot": True},
            REVIEWER: {"id": REVIEWER, "username": "reviewer", "is_bot": True},
            OTHER: {"id": OTHER, "username": "other", "is_bot": False},
        }
        self.posts = {}
        self.sent = []
        self.error_body = None
        self.error_after_store = False
        self.denied = set()
        self.incomplete_roots = set()
        self.capped = False
        self.sequence = 0
        self.profile_reads = []
        self.profile_unavailable = False
        self.files = {}

    def add(self, message, channel=SOURCE_A, user=REQUESTER, root="", **changes):
        self.sequence += 1
        stamp = now_ms() + self.sequence
        data = {
            "id": uuid4().hex[:26],
            "channel_id": channel,
            "root_id": root,
            "user_id": user,
            "message": message,
            "create_at": stamp,
            "update_at": stamp,
            "edit_at": 0,
            "delete_at": 0,
            "props": {},
        }
        data.update(changes)
        self.posts[data["id"]] = deepcopy(data)
        return Post.from_dict(data)

    async def me(self):
        return self.users[ITO]

    def attach(self, post, name, data):
        file_id = uuid4().hex[:26]
        self.files[file_id] = {
            "id": file_id,
            "post_id": post.id,
            "name": name,
            "size": len(data),
            "data": data,
        }
        self.posts[post.id].setdefault("file_ids", []).append(file_id)
        return Post.from_dict(self.posts[post.id])

    async def file_info(self, file_id):
        if file_id not in self.files:
            raise ApiError("404")
        return {k: v for k, v in self.files[file_id].items() if k != "data"}

    async def file_bytes(self, file_id, limit):
        await self.file_info(file_id)
        data = self.files[file_id]["data"]
        if len(data) > limit:
            raise ApiError("file_size")
        return data

    async def user(self, user_id):
        if user_id not in self.users:
            raise ApiError("404")
        return self.users[user_id]

    async def optional_user(self, user_id):
        self.profile_reads.append(user_id)
        return None if self.profile_unavailable else self.users.get(user_id)

    async def channels(self, _):
        return [c for c in self.channel_data.values() if c["id"] not in self.denied]

    async def channel(self, channel_id):
        if channel_id in self.denied:
            raise ApiError("403")
        return self.channel_data[channel_id]

    async def membership(self, channel_id, user_id):
        await self.channel(channel_id)
        return {"channel_id": channel_id, "user_id": user_id}

    async def post(self, post_id):
        data = self.posts.get(post_id)
        if not data or data.get("delete_at"):
            raise ApiError("404")
        await self.channel(data["channel_id"])
        return deepcopy(data)

    async def thread(self, root, limit=1000):
        await self.post(root)
        posts = [
            deepcopy(p)
            for p in self.posts.values()
            if (p["id"] == root or p["root_id"] == root) and not p.get("delete_at")
        ]
        return posts[:limit], root not in self.incomplete_roots and len(posts) <= limit

    async def posts_since(self, channel_id, since):
        await self.channel(channel_id)
        posts = {
            k: deepcopy(v)
            for k, v in self.posts.items()
            if v["channel_id"] == channel_id and max(v["update_at"], v.get("delete_at", 0)) > since
        }
        return {"posts": posts, "order": list(posts)}

    async def posts_page(self, channel_id, before=""):
        await self.channel(channel_id)
        posts = sorted(
            [p for p in self.posts.values() if p["channel_id"] == channel_id],
            key=lambda p: (p["create_at"], p["id"]),
            reverse=True,
        )
        if before:
            ids = [p["id"] for p in posts]
            posts = posts[ids.index(before) + 1 :]
        posts = posts[:200]
        return {"posts": {p["id"]: deepcopy(p) for p in posts}, "order": [p["id"] for p in posts]}

    async def send(self, delivery_id, channel_id, root_id, body):
        self.sent.append((str(delivery_id), channel_id, root_id, body))
        fail = body == self.error_body
        if fail and not self.error_after_store:
            self.error_body = None
            raise ApiError("timeout", unknown=True)
        post = self.add(body, channel_id, ITO, root_id or "")
        self.posts[post.id]["props"] = {"ito_delivery_id": str(delivery_id)}
        if fail:
            self.error_body = None
            raise ApiError("timeout", unknown=True)
        return deepcopy(self.posts[post.id])

    async def lookup_delivery(self, delivery_id, user_id, channel_id, root_id):
        found = [
            p
            for p in self.posts.values()
            if p.get("props", {}).get("ito_delivery_id") == str(delivery_id)
            and p["user_id"] == user_id
            and p["channel_id"] == channel_id
            and p["root_id"] == (root_id or "")
        ]
        return deepcopy(found[0]) if len(found) == 1 else None


async def setup(db):
    api = FakeMattermost()
    service = ReviewService(db, api, REVIEW, REVIEWER, review_channel=SOURCE_A)
    await service.validate()
    async with db.session() as conn:
        for cid in [SOURCE_A, REVIEW]:
            await conn.exec_driver_sql(
                "INSERT INTO channel_sync(channel_id,cursor_ms,accept_after_ms,complete) "
                "VALUES(%s,0,0,true)",
                (cid,),
            )
    return service, api, Dispatcher(service)


async def drain(service, dispatcher):
    for _ in range(100):
        if not await service.process_one():
            break
    for _ in range(100):
        if not await dispatcher.dispatch_one():
            return
    raise AssertionError("dispatcher did not quiesce")


async def cases(db):
    async with db.session() as conn:
        return await all_rows(conn, "SELECT * FROM cases ORDER BY created_at,id")


async def open_case(service, api, dispatcher, channel=SOURCE_A):
    post = api.add("@ito 架空の設計レビューをお願いします", channel)
    await service.ingest(post, live=True)
    await drain(service, dispatcher)
    return next(c for c in await cases(service.db) if c["source_root"] == post.id)


async def confirmation(service, api, dispatcher, case, body):
    """Prepare a displayed mock draft; return a new explicit confirmation post."""
    from core.crud.database import one
    from core.infra.gateway import MockGateway
    from core.infra.model_config import ModelSettings
    from core.schemas.worker import ReplyProposal
    from core.services.automation import Automation

    worker = service.automation
    if not worker:
        evaluation_id = uuid4()
        async with service.db.session() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO evaluations(id,profile) VALUES(%s,'mock')", (evaluation_id,)
            )
        worker = Automation(
            service,
            ModelSettings(
                _env_file=None, ito_model_profile="mock", ito_model_evaluation_id=evaluation_id
            ),
        )
    previous_gateway = worker.gateway
    worker.gateway = MockGateway(
        [
            ReplyProposal(
                action="draft", reply_text=body, review_questions=[], incorporated_points=[]
            )
        ]
    )
    async with service.db.session() as conn:
        current = await one(conn, "SELECT * FROM cases WHERE id=%s", (case["id"],))
    if current["response_mode"] == "relay":
        await worker.replies.enable_case(case["id"], case["id"])
    post = api.add(
        "@ito 次の内容で回答をまとめて。" + body, REVIEW, REVIEWER, case["reviewer_root"]
    )
    await service.ingest(post, live=True)
    await drain(service, dispatcher)
    await worker.process_one()
    await drain(service, dispatcher)
    if previous_gateway:
        worker.gateway = previous_gateway
    async with service.db.session() as conn:
        draft = await one(
            conn,
            "SELECT * FROM reply_drafts WHERE case_id=%s ORDER BY id DESC LIMIT 1",
            (case["id"],),
        )
    assert draft["status"] == "awaiting_approval"
    return api.add(
        f"@ito #送信 A{draft['id']} v{draft['version']}", REVIEW, REVIEWER, case["reviewer_root"]
    )
