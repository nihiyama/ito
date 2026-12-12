import argparse
import asyncio
import json
import logging
import signal
import sys
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from bot.runner import Runner
from core.crud.database import Database, all_rows
from core.crud.usage import close_evaluation, create_evaluation
from core.infra.config import RelayError, RelaySettings
from core.infra.gateway import gateway_for
from core.infra.mattermost import Mattermost
from core.infra.model_config import ModelSettings
from core.schemas.worker import ModelFailure
from core.services.automation import Automation
from core.services.delivery import Dispatcher
from core.services.presentation import model_reason_text
from core.services.purge import purge_case
from core.services.review import ReviewService


def parser():
    cli = argparse.ArgumentParser(description="ito — Mattermost の質問・レビュー仲介")
    cli.add_argument("--schema", default="ito_relay", help="通常DBまたは明示したテスト用スキーマ")
    groups = cli.add_subparsers(dest="command")
    groups.add_parser("migrate", help="Alembic で ITO 用 DB を最新リビジョンに更新")
    groups.add_parser("check", help="認証・担当者・DB設定を確認し、初回の配送先を登録")
    ids = groups.add_parser("ids", help="Bot、参加チャンネルと担当者のIDを表示")
    ids.add_argument("--reviewer", help="担当者のユーザー名（@を除く）")
    groups.add_parser("model-check", help="モデル設定・利用枠を確認。モデルAPIは呼ばない")
    evaluations = groups.add_parser("evaluations").add_subparsers(dest="action", required=True)
    create = evaluations.add_parser("create", help="利用量に上限のある評価を作成")
    create.add_argument("--profile", choices=["mock", "openai", "litellm"], required=True)
    create.add_argument(
        "--contract",
        choices=["legacy-v1", "source-review-v1", "review-perspectives-v1"],
        default="legacy-v1",
    )
    evaluations.add_parser("list", help="本文なしの評価予算")
    close = evaluations.add_parser("close", help="対象案件を削除済みの評価記録を整理")
    close.add_argument("evaluation_id", type=UUID)
    groups.add_parser("runs", help="本文なしの実行・利用量の状況")
    perspectives = groups.add_parser("perspectives").add_subparsers(dest="action", required=True)
    perspectives.add_parser("rebuild", help="runner停止後に有効な正本から観点検索用データを再構築")
    cases = groups.add_parser("cases").add_subparsers(dest="action", required=True)
    cases.add_parser("list", help="本文なしの案件状況")
    purge = cases.add_parser("purge", help="runner停止後に指定案件のDB記録と保存資料を削除")
    purge.add_argument("--case-id", type=UUID, required=True)
    purge.add_argument("--confirm-case-id", type=UUID, required=True)
    enable = cases.add_parser(
        "enable-model", help="runner停止後に既存案件の回答編集を明示的に有効化"
    )
    enable.add_argument("--case-id", type=UUID, required=True)
    enable.add_argument("--confirm-case-id", type=UUID, required=True)
    deliveries = groups.add_parser("deliveries").add_subparsers(dest="action", required=True)
    deliveries.add_parser("list", help="本文なしの配送状況")
    reconcile = deliveries.add_parser("reconcile", help="GETによる配送結果照合。再送しない")
    reconcile.add_argument("delivery_id", type=UUID)
    resolve = deliveries.add_parser(
        "resolve-not-sent", help="外部で未送信を確認済みの場合だけ、runner停止後に解除"
    )
    resolve.add_argument("delivery_id", type=UUID)
    resolve.add_argument("--confirm-delivery-id", type=UUID, required=True)
    resolve.add_argument(
        "--reason", choices=["server_confirmed", "administrator_confirmed"], required=True
    )
    return cli


async def execute(args):
    settings = RelaySettings()
    db = (
        Database(settings.ito_database_url)
        if args.schema == "ito_relay"
        else Database(settings.ito_database_url, args.schema)
    )
    api = None
    gateway = None
    try:
        if args.command == "migrate":
            await db.migrate()
            print("ITO用DBの移行を確認しました。")
            return
        offline = args.command in {
            "cases",
            "evaluations",
            "runs",
            "model-check",
            "perspectives",
        } or (args.command == "deliveries" and args.action in {"list", "resolve-not-sent"})
        if args.command == "cases" and args.action == "enable-model":
            offline = False
        if not offline:
            api = Mattermost(
                settings.mattermost_url,
                settings.read_token(),
                timeout=settings.ito_relay_http_timeout,
            )
        if args.command == "ids":
            me = await api.me()
            channels = await api.channels(me["id"])
            reviewer = await api.user_by_name(args.reviewer) if args.reviewer else None
            print(
                json.dumps(
                    {
                        "ito_user_id": me["id"],
                        "bot_username": me["username"],
                        "reviewer_user_id": reviewer["id"] if reviewer else None,
                        "channels": [
                            {"id": c["id"], "name": c["name"], "team_id": c["team_id"]}
                            for c in channels
                        ],
                    },
                    ensure_ascii=False,
                )
            )
            return
        await db.open()
        service = ReviewService(
            db,
            api,
            settings.ito_reviewer_channel_id,
            settings.ito_reviewer_user_id,
            review_channel=settings.ito_review_channel_id,
            bot_username=settings.mattermost_bot_username,
            public_url=settings.ito_mattermost_public_url,
        )
        if args.command == "perspectives":
            from core.services.perspectives import rebuild_search

            await db.check_migrations()
            async with db.runner_lock():
                await rebuild_search(db)
            print("確認済み観点の検索用データを再構築しました。")
            return
        if args.command in {"evaluations", "runs", "model-check"}:
            await db.check_migrations()
            async with db.session() as conn:
                if args.command == "evaluations":
                    if args.action == "create":
                        print(
                            json.dumps(await create_evaluation(conn, args.profile, args.contract))
                        )
                    elif args.action == "close":
                        await close_evaluation(conn, args.evaluation_id)
                        print("本文を含まない評価記録を整理しました。")
                    else:
                        rows = await all_rows(
                            conn,
                            "SELECT id,profile,spent_nano,limit_nano "
                            "FROM evaluations ORDER BY created_at",
                        )
                        print(json.dumps(rows, default=str))
                elif args.command == "runs":
                    rows = await all_rows(
                        conn,
                        "SELECT r.id,r.case_id,r.status,r.reason,r.calls,"
                        "coalesce(sum(c.reserved_nano),0) AS reserved_nano,"
                        "coalesce(sum(c.charged_nano),0) AS charged_nano,"
                        "sum(c.input_tokens) AS input_tokens,sum(c.output_tokens) AS output_tokens "
                        "FROM worker_runs r LEFT JOIN model_calls c ON c.run_id=r.id "
                        "GROUP BY r.id ORDER BY r.created_at",
                    )
                    print(json.dumps(rows, default=str))
            if args.command == "model-check":
                model_settings = ModelSettings()
                await Automation(service, model_settings).validate()
                print(
                    json.dumps(
                        {
                            "profile": model_settings.ito_model_profile,
                            "model": model_settings.model_name,
                            "configuration": "OK",
                            "model_api_called": False,
                        }
                    )
                )
            return
        if args.command in {None, "check"}:
            model_settings = ModelSettings()
            gateway = gateway_for(model_settings)
            Automation(service, model_settings, gateway)
        if args.command is None:
            settings.require_review_settings()
            loop = asyncio.get_running_loop()
            task = asyncio.current_task()
            if task and hasattr(signal, "SIGTERM") and sys.platform != "win32":
                loop.add_signal_handler(signal.SIGTERM, task.cancel)
            await Runner(service, refresh_seconds=settings.ito_relay_refresh_seconds).run()
            return
        await db.check_migrations()
        if args.command == "cases":
            if args.action == "enable-model":
                settings.require_review_settings()
                worker = Automation(service, ModelSettings())
                await worker.replies.enable_case(args.case_id, args.confirm_case_id)
                print("指定案件の回答編集を有効化しました。担当者側で回答案を依頼してください。")
            elif args.action == "purge":
                await purge_case(db, args.case_id, args.confirm_case_id)
                print(
                    "指定案件と保存資料を削除しました。Mattermostの元資料は別途削除してください。"
                )
            else:
                async with db.session() as conn:
                    rows = await all_rows(
                        conn,
                        "SELECT id,state,waiting,next_action,context_complete FROM cases "
                        "ORDER BY created_at",
                    )
                print(json.dumps(rows, ensure_ascii=False, default=str))
        elif args.command == "deliveries" and args.action == "list":
            async with db.session() as conn:
                rows = await all_rows(
                    conn,
                    "SELECT id,case_id,kind,status,reason,attempts,external_post_id FROM "
                    "outbox ORDER BY created_at",
                )
            print(json.dumps(rows, ensure_ascii=False, default=str))
        else:
            dispatcher = Dispatcher(service)
            if args.command == "deliveries" and args.action == "resolve-not-sent":
                await dispatcher.resolve_not_sent(
                    args.delivery_id, args.confirm_delivery_id, args.reason
                )
                print(
                    "未送信の確認を記録しました。自動再送はしません。新しい投稿で指示してください。"
                )
                return
            settings.require_review_settings()
            await service.validate()
            if args.command == "check":
                print("ITOの認証・担当者・DB設定 OK")
            elif args.action == "reconcile":
                print(await dispatcher.reconcile(args.delivery_id))
            else:
                await dispatcher.resolve_not_sent(
                    args.delivery_id, args.confirm_delivery_id, args.reason
                )
                print(
                    "未送信の確認を記録しました。自動再送はしません。新しい投稿で指示してください。"
                )
    finally:
        if gateway:
            await gateway.close()
        if api:
            await api.close()
        await db.close()


def main():
    # The transport libraries must not emit URLs, authentication frames or payloads.
    logging.basicConfig(level=logging.WARNING, format="%(name)s: %(message)s")
    logging.getLogger("ito.relay").setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.CRITICAL)
    logging.getLogger("httpcore").setLevel(logging.CRITICAL)
    logging.getLogger("websockets").setLevel(logging.CRITICAL)
    logging.getLogger("openai").setLevel(logging.CRITICAL)
    try:
        args = parser().parse_args()
        asyncio.run(execute(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        return 0
    except RelayError as exc:
        print(str(exc))
        return 1
    except ModelFailure as exc:
        print(model_reason_text(exc.code))
        return 1
    except ValidationError:
        print(
            "仲介の設定が不足または不正です。READMEと .env.example のITO用設定を確認してください。"
        )
        return 1
    except (SQLAlchemyError, OSError, TimeoutError):
        print("仲介の接続に失敗しました。DB・Mattermost・ファイル権限を確認してください。")
        return 1
    except Exception:
        print("仲介を安全に停止しました。設定と復旧手順を確認してください。")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
