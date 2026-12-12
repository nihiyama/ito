"""Bootstrap only the unused Mattermost instance from this project's local Compose file."""

import argparse
import os
import secrets
from pathlib import Path

import httpx

SITE = "http://localhost:18065"
LOCAL = Path(".local")


def write_new(path: Path, content: str) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(content + "\n")


def setup(client: httpx.Client, url: str) -> None:
    info = client.get("config/client?format=old").raise_for_status().json()
    if info.get("SiteURL") != SITE or info.get("NoAccounts") != "true":
        raise SystemExit(
            "初期状態のローカル Mattermost だけが対象です。README を確認してください。"
        )
    LOCAL.mkdir(mode=0o700, exist_ok=True)
    if (LOCAL / "ito.env").exists():
        raise SystemExit(".local/ito.env がすでにあります。上書きしません。")
    password = "Ito1!" + secrets.token_urlsafe(24)
    write_new(LOCAL / "reviewer.password", password)

    def post(path, data):
        return client.post(path, json=data).raise_for_status().json()

    reviewer = post(
        "users", dict(username="reviewer", password=password, email="reviewer@example.invalid")
    )
    session = client.post("users/login", json={"login_id": "reviewer", "password": password})
    client.headers["Authorization"] = "Bearer " + session.raise_for_status().headers["Token"]
    client.cookies.clear()
    team = post("teams", dict(name="ito-local", display_name="ito local", type="I"))
    bot = post("bots", dict(username="ito", display_name="ito"))
    bot_id = bot["user_id"]
    post(f"teams/{team['id']}/members", dict(team_id=team["id"], user_id=bot_id))
    ids = []
    for name in ("review", "reviewers"):
        channel = post("channels", dict(team_id=team["id"], name=name, display_name=name, type="P"))
        ids.append(channel["id"])
        post(f"channels/{channel['id']}/members", dict(user_id=bot_id))
    token = post(f"users/{bot_id}/tokens", {"description": "local ito"})["token"]
    values = {
        "ITO_DATABASE_URL": "postgresql://ito_app:ito_local@127.0.0.1:15432/ito",
        "MATTERMOST_URL": url,
        "ITO_MATTERMOST_PUBLIC_URL": SITE,
        "MATTERMOST_BOT_USERNAME": "ito",
        "MATTERMOST_BOT_TOKEN": token,
        "ITO_REVIEW_CHANNEL_ID": ids[0],
        "ITO_REVIEWER_CHANNEL_ID": ids[1],
        "ITO_REVIEWER_USER_ID": reviewer["id"],
        "ITO_MODEL_PROFILE": "mock",
    }
    write_new(LOCAL / "ito.env", "\n".join(f"{key}={value}" for key, value in values.items()))
    print(
        "設定は .local/ito.env、reviewer のパスワードは .local/reviewer.password に保存しました。"
    )


def main():
    parser = argparse.ArgumentParser(description="検証専用 Mattermost の初回セットアップ")
    parser.add_argument("--container", action="store_true", help="Dev Container 内で実行")
    args = parser.parse_args()
    url = "http://mattermost:8065" if args.container else SITE
    try:
        with httpx.Client(base_url=url + "/api/v4/", trust_env=False, timeout=20) as client:
            setup(client, url)
    except FileExistsError:
        raise SystemExit("既存の設定やパスワードは上書きしません。") from None
    except httpx.HTTPStatusError as error:
        raise SystemExit(
            f"Mattermost 初期化を停止しました。HTTP {error.response.status_code}"
        ) from None
    except httpx.HTTPError:
        raise SystemExit("ローカル Mattermost への接続を確認してください。") from None


if __name__ == "__main__":
    main()
