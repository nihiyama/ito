import asyncio

import pytest
from pydantic import ValidationError

from core.crud.database import all_rows, one
from core.infra.config import RelayError
from core.infra.gateway import MockGateway
from core.infra.model_config import ModelSettings
from core.schemas.perspectives import PerspectiveProposal
from core.schemas.posts import Post
from core.schemas.worker import ModelFailure, Turn, Usage, encode, request, reservation
from core.services.automation import allocation, case_limits
from core.services.presentation import next_action_text
from core.services.purge import purge_case
from tests.support.automation import latest, model_setup, submit, tick
from tests.support.database import run_db
from tests.support.gateway import proposal
from tests.support.mattermost import REQUESTER, REVIEW, REVIEWER, SOURCE_A, confirmation, drain
from tests.support.perspectives import perspective_setup, seed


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


def test_mattermost_reply_count_timestamp_does_not_invalidate_body_context():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db, [proposal()])
        root = await submit(service, api, dispatcher)
        # Mattermost changes a root's update_at when reply_count/last_reply_at changes.
        api.posts[root.id]["update_at"] = root.create_at + 100
        await service.ingest(Post.from_dict(api.posts[root.id]), "posted")
        await drain(service, dispatcher)
        await tick(worker, service, dispatcher)
        assert (await latest(db))["state"] == "answered"
        async with db.session() as conn:
            run = await one(conn, "SELECT * FROM worker_runs")
            assert run["status"] == "accepted" and run["calls"] == 1

    run_db(scenario)


def test_general_answer_has_no_reviewer_thread_and_profile_is_never_added():
    class Recording(MockGateway):
        async def respond(self, value):
            self.seen = encode(value)
            return await super().respond(value)

    async def scenario(db):
        gateway = Recording([proposal()])
        service, api, dispatcher, worker = await model_setup(db, gateway=gateway)
        api.users[REQUESTER].update(nickname="PROFILE_ONLY", email="PRIVATE_EMAIL")
        root = await submit(service, api, dispatcher, "@ito 本文の山田さんについて一般説明")
        pending = await latest(db)
        assert pending["state"] == "bot_pending" and pending["reviewer_root"] is None
        await tick(worker, service, dispatcher)
        case = await latest(db)
        assert case["state"] == "answered" and case["waiting"] == "requester"
        assert case["reviewer_root"] is None
        assert "山田さん" in gateway.seen
        assert all(
            x not in gateway.seen
            for x in [
                "PROFILE_ONLY",
                "PRIVATE_EMAIL",
                REQUESTER,
                SOURCE_A,
                root.id,
                str(case["id"]),
            ]
        )
        assert not [s for s in api.sent if s[1] == REVIEW]
        assert api.profile_reads == []
        assert not await worker.process_one()

    run_db(scenario)


def test_partial_answer_precedes_handoff_and_human_wait_survives_general_followup():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(
            db,
            [
                proposal("needs_review", answer_text="一般部分の説明"),
                proposal(),
                proposal(),
            ],
        )
        root = await submit(service, api, dispatcher, "@ito 方式の説明と当社での採用判断")
        await tick(worker, service, dispatcher)
        case = await latest(db)
        assert case["review_pending"] and case["waiting"] == "reviewer"
        assert case["reviewer_root"]
        general = next(i for i, s in enumerate(api.sent) if "一般部分の説明" in s[3])
        reviewer = next(i for i, s in enumerate(api.sent) if s[1] == REVIEW)
        assert general < reviewer
        await submit(service, api, dispatcher, "@ito 一般的な補足を説明して", root.id)
        await tick(worker, service, dispatcher)
        case = await latest(db)
        assert case["state"] == "review_pending" and case["waiting"] == "reviewer"
        send = await confirmation(
            service, api, dispatcher, case, "条件付きで採用します。ありがとうございます。"
        )
        await service.ingest(send, live=True)
        await drain(service, dispatcher)
        assert send
        case = await latest(db)
        assert case["state"] == "answered" and not case["review_pending"]
        assert any(s[3] == "条件付きで採用します。ありがとうございます。" for s in api.sent)
        await submit(service, api, dispatcher, "@ito 一般的な用語の説明をして", root.id)
        await tick(worker, service, dispatcher)
        assert (await latest(db))["state"] == "answered"

    run_db(scenario)


def test_clarification_wait_ends_execution_and_limit_escalates():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(
            db, [proposal("ask_user") for _ in range(3)]
        )
        root = await submit(service, api, dispatcher, "@ito 条件不足の相談")
        for n in range(3):
            if n:
                await submit(service, api, dispatcher, "@ito まだ分かりません", root.id)
            await tick(worker, service, dispatcher)
            case = await latest(db)
            assert case["clarification_count"] == min(n + 1, 2)
            assert case["waiting"] == ("requester" if n < 2 else "reviewer")
            async with db.session() as conn:
                assert not await one(conn, "SELECT id FROM worker_runs WHERE status='running'")
        async with db.session() as conn:
            assert (await one(conn, "SELECT count(*) AS n FROM outbox WHERE kind='bot_question'"))[
                "n"
            ] == 2

    run_db(scenario)


def test_nonmention_and_control_commands_never_start_a_model_run():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db, [proposal()])
        root = await submit(service, api, dispatcher)
        await tick(worker, service, dispatcher)
        for message in ["メンションなしの補足", "@ito #状況"]:
            await submit(service, api, dispatcher, message, root.id)
            assert not await worker.process_one()
        async with db.session() as conn:
            assert len(await all_rows(conn, "SELECT id FROM worker_runs")) == 1

    run_db(scenario)


def test_worker_does_not_hold_case_lock_and_archive_invalidates_the_result():
    async def scenario(db):
        entered, release = asyncio.Event(), asyncio.Event()

        class Slow(MockGateway):
            async def respond(self, value):
                entered.set()
                await release.wait()
                return await super().respond(value)

        service, api, dispatcher, worker = await model_setup(db, gateway=Slow([proposal()]))
        root = await submit(service, api, dispatcher)
        task = asyncio.create_task(worker.process_one())
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(submit(service, api, dispatcher, "@ito #取下げ", root.id), 2)
        assert (await latest(db))["state"] == "archived"
        with pytest.raises(RelayError, match="Worker"):
            case = await latest(db)
            await purge_case(db, case["id"], case["id"])
        release.set()
        await task
        await drain(service, dispatcher)
        assert not [s for s in api.sent if s[3].startswith("一般説明")]

    run_db(scenario)


def test_edit_during_generation_removes_old_snapshot_and_unsent_result():
    async def scenario(db):
        entered, release = asyncio.Event(), asyncio.Event()

        class Slow(MockGateway):
            async def respond(self, value):
                entered.set()
                await release.wait()
                return await super().respond(value)

        service, api, dispatcher, worker = await model_setup(db, gateway=Slow([proposal()]))
        root = await submit(service, api, dispatcher, "@ito OLD_SYNTHETIC_BODY")
        task = asyncio.create_task(worker.process_one())
        await asyncio.wait_for(entered.wait(), 2)
        edited = api.posts[root.id]
        edited.update(
            message="@ito NEW_SYNTHETIC_BODY",
            edit_at=root.create_at + 100,
            update_at=root.create_at + 100,
        )
        await service.ingest(Post.from_dict(edited), "post_edited")
        await drain(service, dispatcher)
        release.set()
        await task
        await drain(service, dispatcher)
        async with db.session() as conn:
            assert "OLD_SYNTHETIC_BODY" not in encode(
                await all_rows(conn, "SELECT snapshot FROM worker_contexts")
            )
            assert (await one(conn, "SELECT status FROM worker_runs"))["status"] == "stale"
        assert not [s for s in api.sent if s[3].startswith("一般説明")]

    run_db(scenario)


def test_new_mention_supersedes_running_result_and_only_new_answer_is_delivered():
    async def scenario(db):
        entered, release = asyncio.Event(), asyncio.Event()

        class Slow(MockGateway):
            first = True

            async def respond(self, value):
                if self.first:
                    self.first = False
                    entered.set()
                    await release.wait()
                return await super().respond(value)

        service, api, dispatcher, worker = await model_setup(
            db, gateway=Slow([proposal(answer_text="古い生成"), proposal(answer_text="新しい生成")])
        )
        root = await submit(service, api, dispatcher)
        task = asyncio.create_task(worker.process_one())
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(submit(service, api, dispatcher, "@ito 新しい依頼", root.id), 2)
        release.set()
        await task
        await tick(worker, service, dispatcher)
        assert not any("古い生成" in s[3] for s in api.sent)
        assert sum("新しい生成" in s[3] for s in api.sent) == 1

    run_db(scenario)


@pytest.mark.parametrize("reason", ["budget", "calls", "usage"])
def test_limits_and_unknown_usage_stop_additional_calls_without_fabricated_answers(reason):
    async def scenario(db):
        turn = Turn(usage=None, proposal=proposal()) if reason == "usage" else proposal()
        service, api, dispatcher, worker = await model_setup(db, [turn])
        root = await submit(service, api, dispatcher)
        async with db.session() as conn:
            if reason == "budget":
                await conn.exec_driver_sql("UPDATE evaluations SET limit_nano=1")
            if reason == "calls":
                await conn.exec_driver_sql("UPDATE cases SET model_calls=10")
        await tick(worker, service, dispatcher)
        case = await latest(db)
        assert case["waiting"] == "reviewer" and case["reviewer_root"]
        assert not [s for s in api.sent if s[3].startswith("一般説明")]
        if reason == "usage":
            assert case["model_blocked"]
            async with db.session() as conn:
                call = await one(conn, "SELECT * FROM model_calls")
                assert call["status"] == "unknown" and call["charged_nano"] == call["reserved_nano"]
            await submit(service, api, dispatcher, "@ito 再依頼", root.id)
            assert not await worker.process_one()

    run_db(scenario)


def test_shared_evaluation_reservations_are_serialized_across_cases():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db)
        await submit(service, api, dispatcher)
        await submit(service, api, dispatcher, "@ito 別案件")
        run1, snapshot = await worker.claim()
        run2, _ = await worker.claim()
        value = request([{"role": "user", "content": encode(snapshot)}])
        _, cost = reservation(value)
        async with db.session() as conn:
            await conn.exec_driver_sql("UPDATE evaluations SET limit_nano=%s", (cost,))
        results = await asyncio.gather(
            worker.reserve(run1, value), worker.reserve(run2, value), return_exceptions=True
        )
        assert sum(isinstance(r, ModelFailure) for r in results) == 1
        async with db.session() as conn:
            assert (await one(conn, "SELECT spent_nano FROM evaluations"))["spent_nano"] == cost
            assert len(await all_rows(conn, "SELECT * FROM model_calls")) == 1

    run_db(scenario)


def test_tool_roundtrip_is_bounded_and_other_tools_are_never_executed():
    async def scenario(db):
        call = {"name": "get_case_context", "arguments": "{}", "call_id": "call_synthetic"}
        service, api, dispatcher, worker = await model_setup(
            db,
            [
                Turn(
                    usage=Usage(40, 20),
                    calls=[call],
                    continuation=[{"type": "function_call", **call}],
                ),
                proposal(),
            ],
        )
        await submit(service, api, dispatcher)
        await tick(worker, service, dispatcher)
        assert (await latest(db))["model_calls"] == 2
        worker.gateway = MockGateway(
            [Turn(usage=Usage(40, 20), calls=[call | {"name": "send_post"}])]
        )
        await submit(service, api, dispatcher, "@ito 別案件")
        await tick(worker, service, dispatcher)
        assert (await latest(db))["waiting"] == "reviewer"

    run_db(scenario)


def test_event_three_call_limit_and_timeout_end_with_human_handoff(monkeypatch):
    from types import SimpleNamespace

    import core.services.automation as module

    async def scenario(db):
        call = {"name": "get_case_context", "arguments": "{}", "call_id": "loop"}
        service, api, dispatcher, worker = await model_setup(
            db,
            [Turn(Usage(10, 10), calls=[call], continuation=[{"type": "function_call", **call}])]
            * 4,
        )
        await submit(service, api, dispatcher)
        await tick(worker, service, dispatcher)
        assert (await latest(db))["model_calls"] == 3
        assert (await latest(db))["waiting"] == "reviewer"

        deadline = asyncio.timeout(None)

        def event_timeout(seconds):
            assert seconds == module.EVENT_SECONDS
            return deadline

        # Control only the worker's deadline. The DB driver keeps its own timers.
        worker_asyncio = SimpleNamespace(**vars(asyncio))
        worker_asyncio.timeout = event_timeout
        monkeypatch.setattr(module, "asyncio", worker_asyncio)

        class Slow(MockGateway):
            async def respond(self, value):
                # respond runs only after the call reservation has committed.
                deadline.reschedule(asyncio.get_running_loop().time())
                await asyncio.Event().wait()

        worker.gateway = Slow()
        await submit(service, api, dispatcher, "@ito 次の案件")
        await tick(worker, service, dispatcher)
        assert deadline.expired()
        assert (await latest(db))["model_blocked"]
        assert (await latest(db))["waiting"] == "reviewer"
        assert not await worker.process_one()

    run_db(scenario)


def test_revoked_source_access_and_deleted_input_never_generate_or_deliver():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db, [proposal()])
        await submit(service, api, dispatcher)
        api.denied.add(SOURCE_A)
        await worker.process_one()
        async with db.session() as conn:
            assert not await all_rows(conn, "SELECT * FROM model_calls")
        api.denied.clear()
        root = await submit(service, api, dispatcher, "@ito 次の案件")
        await worker.process_one()
        api.posts[root.id]["delete_at"] = root.create_at + 100
        await drain(service, dispatcher)
        assert not any(s[3].startswith("一般説明") for s in api.sent)
        async with db.session() as conn:
            saved = await one(conn, "SELECT * FROM case_posts WHERE post_id=%s", (root.id,))
            assert saved["deleted"] and not saved["message"]

    run_db(scenario)


@pytest.mark.parametrize("dispatched", [False, True])
def test_restart_requeues_only_calls_not_dispatched(dispatched):
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db, [proposal()])
        await submit(service, api, dispatcher)
        run, snapshot = await worker.claim()
        if dispatched:
            await worker.reserve(run, request([{"role": "user", "content": encode(snapshot)}]))
        await worker.recover()
        if dispatched:
            assert not await worker.process_one()
            assert (await latest(db))["model_blocked"]
            async with db.session() as conn:
                assert (await one(conn, "SELECT status FROM model_calls"))["status"] == "unknown"
        else:
            await tick(worker, service, dispatcher)
            assert (await latest(db))["state"] == "answered"

    run_db(scenario)


def test_restart_finishes_uncertain_calls_even_if_run_was_invalidated():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db)
        root = await submit(service, api, dispatcher)
        run, snapshot = await worker.claim()
        await worker.reserve(run, request([{"role": "user", "content": encode(snapshot)}]))
        await submit(service, api, dispatcher, "@ito #取下げ", root.id)
        await worker.recover()
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM model_calls"))["status"] == "unknown"
            assert (await one(conn, "SELECT state FROM cases"))["state"] == "archived"
        assert not await worker.process_one()

    run_db(scenario)


def test_reviewer_action_invalidates_a_running_general_followup():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db, [proposal("needs_review")])
        root = await submit(service, api, dispatcher)
        await tick(worker, service, dispatcher)
        case = await latest(db)
        entered, release = asyncio.Event(), asyncio.Event()

        class Slow(MockGateway):
            async def respond(self, value):
                entered.set()
                await release.wait()
                return await super().respond(value)

        worker.gateway = Slow([proposal(answer_text="OLD_AFTER_HUMAN")])
        await submit(service, api, dispatcher, "@ito 一般的な補足", root.id)
        task = asyncio.create_task(worker.process_one())
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(
            submit(
                service,
                api,
                dispatcher,
                "@ito 人の判断を回答案にまとめて",
                case["reviewer_root"],
                channel=REVIEW,
                user=REVIEWER,
            ),
            2,
        )
        release.set()
        await task
        await drain(service, dispatcher)
        assert (await latest(db))["state"] == "review_pending"
        assert not any("OLD_AFTER_HUMAN" in s[3] for s in api.sent)

    run_db(scenario)


def test_result_is_dropped_if_source_changes_after_adoption_before_delivery():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db, [proposal()])
        root = await submit(service, api, dispatcher)
        await worker.process_one()
        api.posts[root.id].update(
            message="編集後", edit_at=root.create_at + 100, update_at=root.create_at + 100
        )
        await drain(service, dispatcher)
        assert not any(s[3].startswith("一般説明") for s in api.sent)
        async with db.session() as conn:
            assert (await one(conn, "SELECT status FROM outbox WHERE kind='bot_answer'"))[
                "status"
            ] == "canceled"

    run_db(scenario)


def test_context_limit_and_missing_history_do_not_silently_generate():
    async def scenario(db):
        service, api, dispatcher, worker = await model_setup(db)
        await submit(service, api, dispatcher, "@ito " + "あ" * 12000)
        assert not await worker.process_one()
        assert (await latest(db))["waiting"] == "reviewer"
        root = await submit(service, api, dispatcher, "@ito 次の案件")
        api.incomplete_roots.add(root.id)
        async with db.session() as conn:
            case = await latest(db)
            await service.hydrate(conn, case)
        assert "未確認範囲" in next_action_text(case, False)
        assert "閲覧権限" in next_action_text(case, True)
        assert not await worker.process_one()
        async with db.session() as conn:
            assert not await all_rows(conn, "SELECT * FROM model_calls")

    run_db(scenario)
