from uuid import uuid4

from core.crud.database import all_rows, one
from core.infra.gateway import MockGateway
from core.infra.model_config import ModelSettings
from core.infra.source_config import SourceSettings
from core.schemas.perspectives import ConditionFinding, PerspectiveMatch, condition_labels
from core.services.automation import Automation
from core.services.perspectives import CONTRACT
from tests.support.mattermost import REVIEW, REVIEWER, SOURCE_A, cases, drain, setup


async def perspective_setup(db, tmp_path):
    service, api, dispatcher = await setup(db)
    eid = uuid4()
    async with db.session() as conn:
        await conn.exec_driver_sql(
            "INSERT INTO evaluations(id,profile,contract_version,limit_nano) "
            "VALUES(%s,'mock',%s,10000000000)",
            (eid, CONTRACT),
        )
    settings = ModelSettings(
        _env_file=None,
        ito_model_profile="mock",
        ito_model_evaluation_id=eid,
        ito_perspectives_enabled=True,
    )
    worker = Automation(
        service,
        settings,
        MockGateway(),
        source_settings=SourceSettings(
            _env_file=None, ito_source_enabled=True, ito_source_storage_dir=tmp_path
        ),
    )
    await worker.validate()
    return service, api, dispatcher, worker


async def pump(service, dispatcher, worker, *, background=False):
    for _ in range(20):
        await drain(service, dispatcher)
        foreground = await worker.process_one()
        ran = await worker.perspectives.process_one() if background else False
        await drain(service, dispatcher)
        if not foreground and not ran:
            return
    raise AssertionError("perspective pipeline did not quiesce")


async def review_case(
    service, api, dispatcher, worker, channel=SOURCE_A, text="外部同期APIをレビューして"
):
    root = api.attach(
        api.add("@ito " + text, channel=channel),
        "design.md",
        "# 設計\n外部同期APIの再試行は3回まで。停止条件を定義する。".encode(),
    )
    await service.ingest(root, live=True)
    await pump(service, dispatcher, worker)
    return next(c for c in await cases(service.db) if c["source_root"] == root.id)


async def command(service, api, dispatcher, worker, case, text):
    post = api.add("@ito " + text, REVIEW, REVIEWER, case["reviewer_root"])
    await service.ingest(post, live=True)
    await pump(service, dispatcher, worker)
    return post


async def seed(service, api, dispatcher, worker):
    case = await review_case(service, api, dispatcher, worker)
    await command(
        service,
        api,
        dispatcher,
        worker,
        case,
        "外部同期APIは再試行の上限と停止条件が必須です。無制限の再試行を防ぐためです。この案件では3回。回答をまとめて",
    )
    async with service.db.session() as conn:
        draft = await one(conn, "SELECT * FROM reply_drafts WHERE case_id=%s", (case["id"],))
    await command(
        service, api, dispatcher, worker, case, f"#送信 A{draft['id']} v{draft['version']}"
    )
    await pump(service, dispatcher, worker, background=True)
    async with service.db.session() as conn:
        candidate = await one(
            conn,
            "SELECT * FROM perspective_candidates WHERE case_id=%s ORDER BY id LIMIT 1",
            (case["id"],),
        )
        assert candidate, {
            "runs": await all_rows(conn, "SELECT purpose,status,reason FROM worker_runs"),
            "deliveries": await all_rows(conn, "SELECT kind,status,reason FROM outbox"),
            "events": await all_rows(conn, "SELECT kind,status FROM perspective_events"),
        }
        assert not await one(conn, "SELECT id FROM perspective_versions")
    await command(
        service,
        api,
        dispatcher,
        worker,
        case,
        f"#観点採用 C{candidate['id']} v{candidate['version']}",
    )
    async with service.db.session() as conn:
        point = await one(conn, "SELECT * FROM perspective_versions WHERE status='active'")
        assert point, await all_rows(conn, "SELECT status FROM perspective_candidates")
    return case, point


def match(point, states, decision="受付開始", relevant=True, question=None):
    return PerspectiveMatch(
        reference=point["reference"],
        details=[
            ConditionFinding(
                key=k,
                decision=decision,
                topic=decision if relevant else None,
                state=state,
                relevant=relevant,
                reason="資料と照合",
                citations=["a", "b"] if state == "矛盾" else ["a"],
                question=question if state in {"不足", "矛盾"} else None,
            )
            for k, state in zip(condition_labels(point), states, strict=True)
        ],
    )
