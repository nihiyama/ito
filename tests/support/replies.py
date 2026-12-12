from core.crud.database import one
from core.schemas.worker import ReplyProposal
from tests.support.automation import model_setup, submit, tick
from tests.support.gateway import proposal
from tests.support.mattermost import REVIEW, REVIEWER, cases, drain


def reply(text="構成は良いです。再試行の上限が必要です。ありがとうございます。", **values):
    return ReplyProposal(
        **(
            {
                "action": "draft",
                "reply_text": text,
                "review_questions": [],
                "incorporated_points": [],
            }
            | values
        )
    )


async def reviewed_setup(db, responses=None):
    service, api, dispatcher, worker = await model_setup(
        db, [proposal("needs_review"), *(responses or [reply()])]
    )
    root = await submit(service, api, dispatcher, "@ito 架空の設計をレビューしてください")
    await tick(worker, service, dispatcher)
    case = (await cases(db))[0]
    return service, api, dispatcher, worker, root, case


async def edit(
    service,
    api,
    dispatcher,
    case,
    text="@ito 回答をまとめて。構成は良い。再試行の上限が必要。ありがとう。",
):
    return await submit(
        service, api, dispatcher, text, channel=REVIEW, user=REVIEWER, root=case["reviewer_root"]
    )


async def draft(db):
    async with db.session() as conn:
        return await one(conn, "SELECT * FROM reply_drafts ORDER BY id DESC LIMIT 1")


async def confirm(service, api, dispatcher, case, d, *, process=True):
    post = api.add(
        f"@ito #送信 A{d['id']} v{d['version']}", REVIEW, REVIEWER, case["reviewer_root"]
    )
    await service.ingest(post, live=True)
    if process:
        await drain(service, dispatcher)
    return post
