from uuid import uuid4

import pytest
from pydantic import ValidationError
from relay_fakes import REVIEW, REVIEWER, SOURCE_A, cases, drain, setup
from relay_support import run_db

from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.infra.gateway import MockGateway
from core.infra.model_config import ModelSettings
from core.infra.source_config import SourceSettings
from core.schemas.perspectives import CandidatePoint, PerspectiveProposal
from core.schemas.posts import parse_operation
from core.schemas.worker import ModelFailure, request
from core.services.automation import Automation, allocation, case_limits
from core.services.perspectives import CONTRACT, invalidate_source, rebuild_search
from core.services.purge import purge_case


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


def test_contracts_and_legacy_limits_are_separate():
    assert not ModelSettings(_env_file=None).ito_perspectives_enabled
    assert case_limits({}) == (20, 500_000_000)
    assert case_limits({"source_contract_version": "source-review-v1"}) == (32, 1_500_000_000)
    assert case_limits(
        {"source_contract_version": "source-review-v1", "perspective_scope_id": "x"}
    ) == (42, 1_750_000_000)
    assert allocation("perspective_extract") == ("perspective_calls", "perspective_cost_nano")
    value = request([{"role": "user", "content": "{}"}], purpose="perspective_extract")
    assert value["text"]["format"]["name"] == "perspective_proposal"
    assert value["store"] is False
    with pytest.raises(ValidationError):
        PerspectiveProposal(action="none", candidates=[], procedure_reason=None, adopted=True)
    with pytest.raises(ModelFailure):
        request([], purpose="arbitrary_sql")
    with pytest.raises(RelayError):
        ModelSettings(_env_file=None, ito_perspectives_enabled=True).require_ready()
    with pytest.raises(RelayError):
        ModelSettings(_env_file=None, ito_model_profile="litellm").require_ready()


def test_source_stage_keeps_one_call_for_private_matching(tmp_path):
    import json

    from core.schemas.worker import Turn, Usage

    class ContextHungry(MockGateway):
        async def respond(self, value):
            name = value["text"]["format"]["name"]
            if name == "source_proposal" and value["tool_choice"] != "none":
                read = any(
                    i.get("type") == "function_call_output"
                    and isinstance(json.loads(i["output"]), dict)
                    and json.loads(i["output"]).get("reference")
                    for i in value["input"]
                )
                if read:
                    tool = {"name": "get_case_context", "arguments": "{}", "call_id": uuid4().hex}
                    return Turn(
                        usage=Usage(30, 20),
                        calls=[tool],
                        continuation=[{"type": "function_call", **tool}],
                    )
            if name == "perspective_application":
                assert value["tool_choice"] == "none"
            return await super().respond(value)

    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        await seed(service, api, dispatcher, worker)
        worker.gateway = ContextHungry()
        case = await review_case(service, api, dispatcher, worker, channel=SOURCE_A)
        async with db.session() as conn:
            saved = await one(conn, "SELECT source_calls FROM cases WHERE id=%s", (case["id"],))
            app = await one(
                conn, "SELECT status FROM perspective_applications WHERE case_id=%s", (case["id"],)
            )
        assert saved["source_calls"] == 6
        assert app["status"] == "active"

    run_db(scenario)


@pytest.mark.parametrize(
    "text,action",
    [
        ("@ito #観点採用 C1 v1", "perspective_adopt"),
        ("@ito #観点試行 C2 v3", "perspective_trial"),
        ("@ito #観点評価 R1 v1 有用 根拠が明確", "perspective_evaluate"),
        ("@ito #観点修正 K3 v1 条件を限定", "perspective_revise"),
        ("@ito #観点採用 K1 v1", "invalid"),
        ("@ito #観点採用 C1", "invalid"),
        ("@ito #観点廃止 K1 v1 #送信 A1 v1", "invalid"),
        ("#観点採用 C1 v1", "none"),
        ("> @ito #観点採用 C1 v1", "none"),
        ("`@ito #観点廃止 K1 v1`", "none"),
    ],
)
def test_versioned_controls_do_not_accept_other_operations(text, action):
    assert parse_operation(text).action == action


def test_delivered_reply_requires_separate_perspective_adoption(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case, point = await seed(service, api, dispatcher, worker)
        async with db.session() as conn:
            current = await one(conn, "SELECT * FROM cases WHERE id=%s", (case["id"],))
            assert current["state"] == "answered" and current["waiting"] == "requester"
            assert current["perspective_calls"] == 1 and point["version"] == 1
            assert await one(
                conn,
                "SELECT id FROM perspective_relations WHERE kind='supports' AND "
                "confirmation='confirmed'",
            )
            assert await one(
                conn, "SELECT id FROM perspective_relations WHERE kind='requires-condition'"
            )
        await command(service, api, dispatcher, worker, case, "#完了")
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM perspective_versions"))[
                "status"
            ] == "active"
        await rebuild_search(db)
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT * FROM perspective_search")) == 1

    run_db(scenario)


def test_cross_case_preparation_is_private_and_records_dependencies(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, point = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        async with db.session() as conn:
            app = await one(
                conn,
                "SELECT * FROM perspective_applications WHERE case_id=%s ORDER BY id DESC LIMIT 1",
                (second["id"],),
            )
            assert app["bindings"] == {str(point["id"]): f"K{point['number']}v1"}
            assert app["result"]["matches"][0]["status"] == "要確認"
            assert await one(
                conn,
                "SELECT run_id FROM perspective_dependencies WHERE case_id=%s",
                (second["id"],),
            )
            contexts = await all_rows(
                conn,
                "SELECT snapshot FROM worker_contexts WHERE case_id=%s AND purpose='general'",
                (second["id"],),
            )
            assert all("perspectives" not in c["snapshot"] for c in contexts)
            assert await one(conn, "SELECT id FROM perspective_relations WHERE kind='applied-in'")
        public = [p[3] for p in api.sent if p[1] == SOURCE_A]
        assert not any("K1v1" in p or "観点の適用" in p for p in public)
        assert original["id"] != second["id"]

    run_db(scenario)


def test_feedback_trial_independent_evaluation_and_adoption_form_a_loop(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        _, old = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        async with db.session() as conn:
            app = await one(
                conn,
                "SELECT * FROM perspective_applications WHERE case_id=%s ORDER BY id DESC LIMIT 1",
                (second["id"],),
            )
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点評価 R{app['id']} v1 条件違い 非同期配送は別判断と明記してください",
        )
        await pump(service, dispatcher, worker, background=True)
        async with db.session() as conn:
            candidate = await one(
                conn,
                "SELECT * FROM perspective_candidates WHERE case_id=%s ORDER BY id DESC LIMIT 1",
                (second["id"],),
            )
            assert candidate["kind"] == "revise" and candidate["base_id"] == old["id"]
            assert candidate["status"] == "pending", await all_rows(
                conn, "SELECT status,reason FROM worker_runs"
            )
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点試行 C{candidate['id']} v{candidate['version']}",
        )
        await pump(service, dispatcher, worker, background=True)
        async with db.session() as conn:
            candidate = await one(
                conn, "SELECT * FROM perspective_candidates WHERE id=%s", (candidate["id"],)
            )
            assert candidate["status"] == "reevaluated", await all_rows(
                conn, "SELECT status,reason FROM worker_runs"
            )
            assert (
                await one(conn, "SELECT status FROM perspective_versions WHERE id=%s", (old["id"],))
            )["status"] == "active"
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点採用 C{candidate['id']} v{candidate['version']}",
        )
        async with db.session() as conn:
            assert (
                await one(
                    conn,
                    "SELECT status FROM perspective_candidates WHERE id=%s",
                    (candidate["id"],),
                )
            )["status"] == "reevaluated"
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点評価 R{candidate['trial']['application_id']} v1 有用 "
            "条件と根拠を独立に確認しました",
        )
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点採用 C{candidate['id']} v{candidate['version']}",
        )
        async with db.session() as conn:
            point = await one(conn, "SELECT * FROM perspective_versions WHERE status='active'")
            assert point["number"] == old["number"] and point["version"] == 2
            assert await one(conn, "SELECT id FROM perspective_relations WHERE kind='supersedes'")
            assert await one(
                conn, "SELECT id FROM perspective_relations WHERE kind='proposes-change'"
            )

    run_db(scenario)


def test_source_redaction_invalidates_only_dependent_content(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, point = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(service, api, dispatcher, worker, second, "構成は良いです。回答をまとめて")
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts WHERE case_id=%s", (second["id"],))
            assert draft["status"] == "awaiting_approval"
            await invalidate_source(conn, original["id"], "input_changed", True)
        await worker.perspectives.propagate()
        async with db.session() as conn:
            assert (
                await one(
                    conn,
                    "SELECT status,payload FROM perspective_versions WHERE id=%s",
                    (point["id"],),
                )
            ) == {"status": "invalid", "payload": {}}
            assert (await one(conn, "SELECT status FROM reply_drafts WHERE id=%s", (draft["id"],)))[
                "status"
            ] == "stale"
            assert (
                await one(conn, "SELECT body FROM reply_versions WHERE draft_id=%s", (draft["id"],))
            )["body"] == ""
            assert await one(conn, "SELECT id FROM cases WHERE id=%s", (second["id"],))
            assert await one(
                conn,
                "SELECT post_id FROM case_posts WHERE case_id=%s AND message<>'' AND user_id<>%s",
                (second["id"], service.bot_id),
            )
        await rebuild_search(db)
        async with db.session() as conn:
            assert not await one(conn, "SELECT * FROM perspective_search")

    run_db(scenario)


def test_new_budget_uses_its_own_counter_and_unknown_usage_stops_all_purposes(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case, _ = await seed(service, api, dispatcher, worker)
        async with db.session() as conn:
            run = await one(
                conn,
                "SELECT * FROM worker_runs WHERE case_id=%s AND purpose='perspective_extract'",
                (case["id"],),
            )
            await conn.exec_driver_sql(
                "UPDATE worker_runs SET status='running',calls=1 WHERE id=%s", (run["id"],)
            )
            await conn.exec_driver_sql(
                "UPDATE perspective_events SET status='queued' WHERE run_id=%s", (run["id"],)
            )
            await conn.exec_driver_sql(
                "UPDATE cases SET model_calls=10,edit_calls=10,source_calls=12,perspective_calls=9,"
                "model_cost_nano=0,edit_cost_nano=0,source_cost_nano=0,perspective_"
                "cost_nano=0 WHERE id=%s",
                (case["id"],),
            )
        value = request([{"role": "user", "content": "{}"}], purpose="perspective_extract")
        call = await worker.reserve(run, value)
        assert not await worker.settle(run, call, None)
        async with db.session() as conn:
            saved = await one(conn, "SELECT * FROM cases WHERE id=%s", (case["id"],))
            assert saved["model_calls"] == 10 and saved["edit_calls"] == 10
            assert saved["perspective_calls"] == 10 and saved["model_blocked"]
            assert saved["perspective_cost_nano"] > 0
        with pytest.raises(ModelFailure, match="budget_limit"):
            await worker.reserve(run, value)

    run_db(scenario)


def test_scope_permissions_unconfirmed_candidates_and_relation_cycles_are_rejected(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case, point = await seed(service, api, dispatcher, worker)
        async with db.session() as conn:
            scope = case["perspective_scope_id"]
            await worker.perspectives.node(conn, scope, "test:K1", case["id"], "perspective")
            await worker.perspectives.node(conn, scope, "test:K2", case["id"], "perspective")
            await worker.perspectives.relation(conn, scope, "test:K1", "test:K2", "supersedes")
            with pytest.raises(ModelFailure):
                await worker.perspectives.relation(conn, scope, "test:K2", "test:K1", "supersedes")
        async with db.session() as conn:
            foreign = dict(case, evaluation_id=uuid4())
        assert await worker.perspectives.search(foreign) == ([], False)
        api.denied.add(case["source_channel"])
        selected, limited = await worker.perspectives.search(case)
        assert selected == [] and limited
        await worker.perspectives.propagate()
        async with db.session() as conn:
            assert (
                await one(
                    conn, "SELECT status FROM perspective_versions WHERE id=%s", (point["id"],)
                )
            )["status"] == "invalid"

    run_db(scenario)


def test_unknown_delivery_extracts_once_after_reconciliation(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case = await review_case(service, api, dispatcher, worker)
        await command(
            service, api, dispatcher, worker, case, "再試行の停止条件は必須です。回答をまとめて"
        )
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts")
            version = await one(conn, "SELECT * FROM reply_versions")
        api.error_body, api.error_after_store = version["body"], True
        await command(service, api, dispatcher, worker, case, f"#送信 A{draft['id']} v1")
        async with db.session() as conn:
            answer = await one(conn, "SELECT * FROM outbox WHERE kind='answer'")
            assert answer["status"] == "unknown"
            assert not await one(conn, "SELECT * FROM perspective_events")
        assert await dispatcher.reconcile(answer["id"]) == "sent"
        await pump(service, dispatcher, worker, background=True)
        await worker.perspectives.recover_events()
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT * FROM perspective_events")) == 1
            assert len(await all_rows(conn, "SELECT * FROM perspective_candidates")) == 1
            await conn.exec_driver_sql("DELETE FROM perspective_events")
        # Lost notification recovery is idempotent and never resends the answer.
        await worker.perspectives.recover_events()
        await worker.perspectives.recover_events()
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT * FROM perspective_events")) == 1
        assert sum(p[3] == version["body"] and p[1] == SOURCE_A for p in api.sent) == 1

    run_db(scenario)


@pytest.mark.parametrize("fault", ["old_version", "other_actor", "unshown", "edited"])
def test_candidate_confirmation_checks_actor_display_and_live_post(tmp_path, fault):
    from relay_fakes import OTHER

    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case, point = await seed(service, api, dispatcher, worker)
        # Retire the first point and create a distinct pending candidate to inspect refusal.
        async with db.session() as conn:
            old = await one(conn, "SELECT * FROM perspective_candidates")
            payload = CandidatePoint.model_validate(old["payload"])
            candidate = await worker.perspectives.create_candidate(
                conn, case, payload, old["evidence"]
            )
        await drain(service, dispatcher)
        if fault == "unshown":
            async with db.session() as conn:
                await conn.exec_driver_sql(
                    "UPDATE outbox SET status='unknown' WHERE perspective_candidate_id=%s",
                    (candidate["id"],),
                )
        version = candidate["version"] + (1 if fault == "old_version" else 0)
        post = api.add(
            f"@ito #観点採用 C{candidate['id']} v{version}",
            REVIEW,
            OTHER if fault == "other_actor" else REVIEWER,
            case["reviewer_root"],
        )
        await service.ingest(post, live=True)
        if fault == "edited":
            api.posts[post.id]["message"] += " 改変"
            api.posts[post.id]["edit_at"] = post.create_at + 1
        await pump(service, dispatcher, worker)
        async with db.session() as conn:
            assert (
                await one(
                    conn,
                    "SELECT status FROM perspective_candidates WHERE id=%s",
                    (candidate["id"],),
                )
            )["status"] == "pending"
            assert len(await all_rows(conn, "SELECT * FROM perspective_versions")) == 1

    run_db(scenario)


def test_purge_waits_for_dependent_delivery_and_removes_all_derived_copies(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, point = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(
            service, api, dispatcher, worker, second, "独立した良い点です。回答をまとめて"
        )
        async with db.session() as conn:
            await conn.exec_driver_sql("UPDATE channel_sync SET cursor_ms=9999999999999")
            preview = await one(
                conn,
                "SELECT * FROM outbox WHERE perspective_application_id IS NOT NULL "
                "ORDER BY created_at DESC LIMIT 1",
            )
            assert preview
            await conn.exec_driver_sql(
                "UPDATE outbox SET status='unknown' WHERE id=%s", (preview["id"],)
            )
            before = await one(conn, "SELECT spent_nano FROM evaluations")
        with pytest.raises(RelayError, match="派生先"):
            await purge_case(db, original["id"], original["id"])
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM perspective_versions"))[
                "status"
            ] == "invalid"
            await conn.exec_driver_sql(
                "UPDATE outbox SET status='sent' WHERE id=%s", (preview["id"],)
            )
        await purge_case(db, original["id"], original["id"])
        async with db.session() as conn:
            assert await one(conn, "SELECT id FROM cases WHERE id=%s", (second["id"],))
            assert not await one(conn, "SELECT * FROM perspective_versions")
            assert not await one(
                conn,
                "SELECT * FROM perspective_candidates WHERE roots ? %s",
                (str(original["id"]),),
            )
            assert not await one(conn, "SELECT * FROM perspective_search")
            assert not await one(conn, "SELECT * FROM perspective_nodes WHERE kind='candidate'")
            assert not await one(
                conn, "SELECT * FROM outbox WHERE id=%s AND body<>''", (preview["id"],)
            )
            assert not await one(
                conn, "SELECT * FROM perspective_applications WHERE snapshot<>'{}' OR result<>'{}'"
            )
            assert not await one(
                conn,
                "SELECT * FROM model_calls WHERE run_id IN (SELECT run_id FROM "
                "perspective_applications) AND input_payload<>'{}'",
            )
            assert await one(
                conn,
                "SELECT post_id FROM case_posts WHERE case_id=%s AND message LIKE "
                "'%%独立した良い点%%'",
                (second["id"],),
            )
            assert (await one(conn, "SELECT spent_nano FROM evaluations")) == before
        await rebuild_search(db)
        assert not worker.sources.store.case(original["id"]).exists()

    run_db(scenario)


def test_three_trial_limit_survives_new_candidate_id_and_keeps_active_version(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        _, point = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点修正 K{point['number']} v1 条件を確認してください",
        )
        await pump(service, dispatcher, worker, background=True)
        for index in range(3):
            async with db.session() as conn:
                candidate = await one(
                    conn,
                    "SELECT * FROM perspective_candidates WHERE case_id=%s "
                    "ORDER BY id DESC LIMIT 1",
                    (second["id"],),
                )
            await command(
                service,
                api,
                dispatcher,
                worker,
                second,
                f"#観点試行 C{candidate['id']} v{candidate['version']}",
            )
            await pump(service, dispatcher, worker, background=True)
            async with db.session() as conn:
                saved = await one(
                    conn, "SELECT * FROM perspective_candidates WHERE id=%s", (candidate["id"],)
                )
                assert saved["rounds"] == index + 1 and saved["status"] == "reevaluated"
            await command(
                service,
                api,
                dispatcher,
                worker,
                second,
                f"#観点評価 R{saved['trial']['application_id']} v1 不要 条件がまだ不足しています",
            )
            if index < 2:
                await command(
                    service,
                    api,
                    dispatcher,
                    worker,
                    second,
                    f"#観点修正 C{saved['id']} v{saved['version']} 条件を補足",
                )
                await pump(service, dispatcher, worker, background=True)
        await command(
            service,
            api,
            dispatcher,
            worker,
            second,
            f"#観点修正 K{point['number']} v1 新しい候補IDでも上限を維持",
        )
        async with db.session() as conn:
            last = await one(
                conn,
                "SELECT * FROM perspective_candidates WHERE case_id=%s ORDER BY id DESC LIMIT 1",
                (second["id"],),
            )
            assert last["id"] != saved["id"] and last["rounds"] == 3
            assert last["series_id"] == saved["series_id"]
            assert (
                await one(
                    conn, "SELECT status FROM perspective_versions WHERE id=%s", (point["id"],)
                )
            )["status"] == "active"
        await command(
            service, api, dispatcher, worker, second, f"#観点試行 C{last['id']} v{last['version']}"
        )
        async with db.session() as conn:
            assert not await one(
                conn,
                "SELECT * FROM perspective_events WHERE candidate_id=%s AND kind='trial'",
                (last["id"],),
            )

    run_db(scenario)


def test_temporary_evidence_failure_holds_without_retiring_point(tmp_path, monkeypatch):
    from core.infra.mattermost import ApiError

    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case, point = await seed(service, api, dispatcher, worker)
        original = api.post

        async def unavailable(_):
            raise ApiError("timeout")

        monkeypatch.setattr(api, "post", unavailable)
        assert await worker.perspectives.search(case) == ([], True)
        await worker.perspectives.propagate()
        async with db.session() as conn:
            assert (
                await one(
                    conn, "SELECT status FROM perspective_versions WHERE id=%s", (point["id"],)
                )
            )["status"] == "active"
        monkeypatch.setattr(api, "post", original)
        assert len((await worker.perspectives.search(case))[0]) == 1
        worker.perspectives.enabled = False
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        async with db.session() as conn:
            assert not await one(
                conn, "SELECT * FROM perspective_dependencies WHERE case_id=%s", (second["id"],)
            )

    run_db(scenario)


def test_delivered_state_survives_failed_notification_and_recovery_is_once(tmp_path, monkeypatch):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        case = await review_case(service, api, dispatcher, worker)
        await command(service, api, dispatcher, worker, case, "停止条件は必須です。回答をまとめて")
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts")
        original = worker.perspectives.delivered

        async def fail(*_):
            raise RuntimeError("synthetic_notification_failure")

        monkeypatch.setattr(worker.perspectives, "delivered", fail)
        await command(service, api, dispatcher, worker, case, f"#送信 A{draft['id']} v1")
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM outbox WHERE kind='answer'"))[
                "status"
            ] == "sent"
            assert (await one(conn, "SELECT state FROM cases"))["state"] == "answered"
            assert not await one(conn, "SELECT * FROM perspective_events")
        monkeypatch.setattr(worker.perspectives, "delivered", original)
        await worker.perspectives.recover_events()
        await worker.perspectives.recover_events()
        await pump(service, dispatcher, worker, background=True)
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT * FROM perspective_candidates")) == 1

    run_db(scenario)


def test_dependent_answer_unknown_blocks_purge_until_reconciled(tmp_path):
    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, _ = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(
            service, api, dispatcher, worker, second, "停止条件は必須です。回答をまとめて"
        )
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts WHERE case_id=%s", (second["id"],))
            version = await one(
                conn, "SELECT * FROM reply_versions WHERE draft_id=%s", (draft["id"],)
            )
        api.error_body, api.error_after_store = version["body"], True
        await command(service, api, dispatcher, worker, second, f"#送信 A{draft['id']} v1")
        async with db.session() as conn:
            answer = await one(
                conn, "SELECT * FROM outbox WHERE case_id=%s AND kind='answer'", (second["id"],)
            )
            assert answer["status"] == "unknown" and answer["worker_run_id"] is None
            await conn.exec_driver_sql("UPDATE channel_sync SET cursor_ms=9999999999999")
        with pytest.raises(RelayError, match="派生先"):
            await purge_case(db, original["id"], original["id"])
        async with db.session() as conn:
            assert (await one(conn, "SELECT body FROM outbox WHERE id=%s", (answer["id"],)))[
                "body"
            ] == version["body"]
        assert await dispatcher.reconcile(answer["id"]) == "sent"
        await purge_case(db, original["id"], original["id"])
        async with db.session() as conn:
            assert (await one(conn, "SELECT body FROM outbox WHERE id=%s", (answer["id"],)))[
                "body"
            ] == ""
            assert await one(conn, "SELECT id FROM cases WHERE id=%s", (second["id"],))

    run_db(scenario)


def test_final_delivery_holds_evidence_generations_until_post_finishes(tmp_path, monkeypatch):
    import asyncio

    async def scenario(db):
        service, api, dispatcher, worker = await perspective_setup(db, tmp_path)
        original, _ = await seed(service, api, dispatcher, worker)
        second = await review_case(service, api, dispatcher, worker, SOURCE_A)
        await command(
            service, api, dispatcher, worker, second, "停止条件は必須です。回答をまとめて"
        )
        async with db.session() as conn:
            draft = await one(conn, "SELECT * FROM reply_drafts WHERE case_id=%s", (second["id"],))
        post = api.add(f"@ito #送信 A{draft['id']} v1", REVIEW, REVIEWER, second["reviewer_root"])
        await service.ingest(post, live=True)
        while await service.process_one():
            pass
        async with db.session() as conn:
            answer = await one(
                conn, "SELECT id FROM outbox WHERE case_id=%s AND kind='answer'", (second["id"],)
            )
        entered, release = asyncio.Event(), asyncio.Event()
        send = api.send

        async def held(delivery_id, *args):
            if delivery_id == answer["id"]:
                entered.set()
                await release.wait()
            return await send(delivery_id, *args)

        monkeypatch.setattr(api, "send", held)
        sending = asyncio.create_task(dispatcher.dispatch(answer["id"], second["id"]))
        await asyncio.wait_for(entered.wait(), 5)

        async def change_root():
            async with db.session() as conn:
                await invalidate_source(conn, original["id"], "input_changed", True)

        change = asyncio.create_task(change_root())
        try:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(change), 0.05)
        finally:
            release.set()
            await sending
            await change
        await worker.perspectives.propagate()
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM outbox WHERE id=%s", (answer["id"],)))[
                "status"
            ] == "sent"
            # A POST that actually finished is never reported as a completed cancellation.
            assert (await one(conn, "SELECT status FROM reply_drafts WHERE id=%s", (draft["id"],)))[
                "status"
            ] == "delivered"

    run_db(scenario)
