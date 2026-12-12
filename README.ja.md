# ito（イト）

[English](README.md) · **日本語**

[最短で試す](#最短で試す) · [既存の Mattermost を使う](#既存サーバーへの接続) · [モデルの選択](#モデルの選択) · [常駐運用と復旧](#常駐運用と復旧) · [開発](#開発)

ito は Mattermost 上の質問と設計・品質レビューを仲介する Python 製の bot です。
質問者は依頼したスレッドで回答を受け取れます。レビュアーは別のチャンネルで資料やメモを確認し、回答案のどの版を送るかを決めます。

## 機能

| 機能 | 動作 |
| --- | --- |
| 質問の受付 | レビュー専用チャンネルでのメンションを受け付け、1スレッドを1案件として扱います。追加質問も同じスレッドで受け付けます。 |
| 一般回答と引き継ぎ | モデルが一般的な説明や追加質問を返します。担当者の判断が必要な論点は、説明できる部分を先に回答した上で引き継げます。 |
| 回答案の確認 | レビュアー専用スレッドで下書きやメモを整理します。担当者が案IDと版を指定して送信します。入力が変わった古い案は送れません。 |
| 資料の確認（任意） | Markdown・PDF 添付と登録済みの Git リポジトリを読み、事実、懸念、未読範囲、出典を整理します。出典一覧はレビュアー側に表示します。 |
| レビュー観点の再利用（任意） | レビュアーが明示的に採用した観点を、条件や例外とともに別案件のレビュー準備に使います。回答の送信と観点の採用は別の操作です。 |
| 常駐と復旧 | WebSocket で受信し、切断時には再接続と REST API による取りこぼしの回収を行います。処理位置、案件、回答案、配送状態を PostgreSQL に保存します。 |

`ito-poc` の `be90af4` を起点にした bot 本体です。生成デモの Web UI や評価用ダッシュボードは含みません。

## 最短で試す

新しいローカル環境で、外部のモデル API を呼ばずに送信まで試せます。既存の Mattermost を使う場合は [既存サーバーへの接続](#既存サーバーへの接続) に進んでください。

### 1. 実行環境を選ぶ

コマンドはリポジトリのルートで実行します。ローカル検証には Docker と Docker Compose v2 を使います。
PostgreSQL は `127.0.0.1:15432`、Mattermost は `127.0.0.1:18065` に公開します。Mattermost 用 DB と ito 用 DB は別コンテナです。

**ホストの Python を使う場合**

[uv](https://docs.astral.sh/uv/getting-started/installation/) と Git を用意してください。
Python 3.11 以上をサポートし、既定の開発バージョンは 3.11 です。以下は macOS / Linux の例です。

```sh
uv sync --locked
docker compose --profile mattermost up -d --wait db mattermost
uv run python scripts/setup_local.py
```

**Dev Container を使う場合**

ホストで次を実行し、VS Code の Dev Containers でこのディレクトリを開きます。
「Reopen in Container」を実行すると、Python、uv、開発依存と ito 用 DB が準備されます。

```sh
docker compose --profile mattermost up -d --wait db mattermost
```

CLI を使う場合はホストで `devcontainer up --workspace-folder .` を実行し、以降のコマンドに
`devcontainer exec --workspace-folder .` を付けてください。コンテナのターミナルで初期化します。

```sh
uv run python scripts/setup_local.py --container
```

### 2. 設定を読み込んで起動する

初期化スクリプトは、この Compose で起動した**未使用のローカル Mattermost** 専用です。
最初の管理者兼レビュアー `reviewer`、一般権限の bot `ito`、チーム `ito-local` と非公開チャンネル `review` / `reviewers` を作ります。
設定は `.local/ito.env`、ログイン用パスワードは `.local/reviewer.password` に保存されます。2回目以降は初期化を省きます。

```sh
cp -n .local/ito.env .env
uv run alembic upgrade head
uv run ito check
uv run ito
```

既存の `.env` は上書きされません。既存ファイルがある場合は接続先を確認してから起動してください。
`check` は bot の認証、チャンネルへの参加、DB 移行とモデル設定を確認し、初回に配送先を DB に登録します。
`relay_started` が表示されたら [Mattermost](http://localhost:18065) に `reviewer` でログインします。停止は Ctrl+C です。

### 3. 1件レビューする

Mattermost の操作タグと bot の案内は日本語です。以下は bot 名が `ito` の場合の例です。別の名前を設定した場合は `@ito` を実際のメンションに置き換えてください。

1. `review` に新規投稿で `@ito この設計をレビューしてください。` と送ります。
2. `reviewers` に作られた案件のスレッドで `@ito 再試行の回数上限を決めてください。確認ありがとうございます。` と返信します。
3. 「送信予定本文」を確認し、表示された案IDと版を使って、同じスレッドで例えば `@ito #送信 A1 v1` と返信します。
4. `review` の元スレッドに回答が1件届いたことを確認します。終了する場合は `@ito #完了` を投稿します。

`mock` の文章は動作確認用の固定例です。一般回答だけを試すには `@ito HTTP とは何ですか？` と新規投稿します。
メンションのない内部メモがそのまま転送されることはありません。回答案に含まれた内容は送信前に確認してください。

## 既存サーバーへの接続

1. ホストでは `uv sync --locked`、開発 DB だけを使うなら `docker compose up -d --wait db` を実行します。Dev Container ではどちらも自動です。外部 PostgreSQL を使う場合は専用の DB `ito` とその所有者 `ito_app` を用意します。ローカル用の固定パスワードは本番で使わないでください。
2. Mattermost の Bot アカウント作成を有効にし、統合機能から通常権限の bot を作成してトークンを控えます。bot をチームと下表の2チャンネルに追加します。レビュアーも両方に参加させてください。
3. [設定例](.env.example)をもとに `cp -n .env.example .env` と `chmod 600 .env` を実行し、DB 接続先、Mattermost の URL、bot 名とトークンを設定します。
4. `uv run ito ids --reviewer alice` の `alice` を実際のユーザー名に置き換え、表示された ID を `.env` に記入します。
5. `uv run alembic upgrade head` → `uv run ito check` → `uv run ito` の順に実行します。初回の同期開始より前の投稿は新規案件として取り込みません。

| 環境変数 | 設定内容 |
| --- | --- |
| `ITO_DATABASE_URL` | `postgresql://ito_app:password@host:5432/ito`。Dev Container と常駐用 Compose は同梱 DB への接続を設定します。 |
| `MATTERMOST_URL` | bot から接続する URL。末尾に `/api/v4` は付けません。ローカルのホストでは `http://localhost:18065`、Compose 内では `http://mattermost:8065` です。 |
| `ITO_MATTERMOST_PUBLIC_URL` | 人がスレッドのリンクを開く URL。省略時は `MATTERMOST_URL`。ローカルではどちらの環境でも `http://localhost:18065` を使います。 |
| `MATTERMOST_BOT_TOKEN` | bot 本人のアクセストークン。ファイルで渡す場合は代わりに `MATTERMOST_BOT_TOKEN_FILE` だけを指定します。 |
| `MATTERMOST_BOT_USERNAME` | `@` を除いた bot 名。指定するとトークンの所有者と照合します。省略時は API から取得します。 |
| `ITO_REVIEW_CHANNEL_ID` | **レビュー専用**。質問者、レビュアー、関係者が依頼と回答を共有する受付先を1つ指定します。 |
| `ITO_REVIEWER_CHANNEL_ID` | **レビュアー専用**。メモ、回答案、送信指示を扱う別のチャンネルを1つ指定します。参加者を制限した非公開チャンネルを使ってください。 |
| `ITO_REVIEWER_USER_ID` | 送信・却下・完了などを指示できるレビュアー1人のユーザー ID。 |
| `ITO_RELAY_REFRESH_SECONDS` / `ITO_RELAY_HTTP_TIMEOUT` | 定期同期の間隔と HTTP タイムアウト。既定はそれぞれ30秒、10秒です。 |

チャンネルとユーザーには26文字の ID を使います。同一のチャンネルを両方に指定することや、複数の ID を列挙することはできません。
bot が他のチャンネルに参加していても、その投稿は案件として保存・配送しません。最初に登録した公開 URL、チャンネルの組、bot またはレビュアーの ID と異なる設定では起動を停止します。別環境の検証には独立した DB を使ってください。

## モデルの選択

`ITO_MODEL_PROFILE` で接続先を1つ選びます。`.env.example` は `mock`、変数を省略すると `disabled` です。

| 値 | 動作と必須設定 |
| --- | --- |
| `disabled` | 受付と人への引き継ぎのみ。回答案の生成・確定送信は無効です。 |
| `mock` | モデル API に接続せず、質問、引き継ぎ、回答案、送信を再現します。 |
| `openai` | `OPENAI_MODEL` と `OPENAI_API_KEY` を指定して OpenAI Responses API に接続します。 |
| `litellm` | `LITELLM_BASE_URL`（例 `https://proxy.example.org/v1`）、`LITELLM_MODEL`（プロキシのモデル別名）、`LITELLM_API_KEY` を指定します。 |

LiteLLM は OpenAI 互換の **LiteLLM Proxy** 経由で使います。モデルは Responses API、関数呼び出し、厳密な JSON Schema 出力、利用トークン数の返却に対応したものを選んでください。PDF の画像解析には画像入力も必要です。接続に失敗しても別のプロバイダーには切り替えません。

`uv run ito model-check` は設定と DB 上の利用枠を確認します。実際のモデル API は呼びません。
モデルを使う未完了案件がある間は、異なるプロファイルやモデル名での起動を拒否します。
通常の運用では評価 ID の発行は不要です。案件ごとに呼び出し回数と使用量を制限します。全案件を通した課金上限は接続先で設定してください。

評価で複数の案件に共通の利用枠を設定する場合は、例えば
`uv run ito evaluations create --profile mock --contract review-perspectives-v1`
で作成した ID を `ITO_MODEL_EVALUATION_ID` に指定します。`limit_nano` は内部の重み付き使用量の上限です。実際の料金は契約やモデルで異なります。

**データの取り扱い**　実モデルを選ぶと、質問、担当者のメモ、読み取った資料などが選択した接続先に送られる場合があります。
`store=false` を指定します。プロキシと上流側の保存設定も確認してください。案件本文は PostgreSQL に、資料は資料保存先に残ります。`.env`、`.local/`、`.data/` は Git に含めません。

## 追加操作と資料

| 投稿例 | 投稿場所と動作 |
| --- | --- |
| `@ito #状況` | 案件の各スレッドで、現在の状態と次の操作を表示します。 |
| `@ito #取下げ` | 質問者が元スレッドで依頼を取り下げます。 |
| `@ito #案破棄 A1 v2` | レビュアーが内部スレッドで指定した版を破棄します。 |
| `@ito #完了` / `@ito #却下` / `@ito #再開` | レビュアーが案件をアーカイブ、または再開します。チャンネルは維持されます。 |
| `@ito #観点採用 C1 v1` | レビュアーが表示された候補の内容と適用条件を確認して採用します。 |

- 資料を読む場合は `ITO_SOURCE_ENABLED=true` とし、`ITO_SOURCE_STORAGE_DIR` に書き込み可能な永続領域を指定します。新しい依頼に Markdown または PDF を添付してください。macOS では PDF 変換の仮想メモリ上限を設定できないため、メモリ制限が必要な場合は Linux コンテナで実行します。
- Git を読む場合は `ITO_GIT_REPOSITORIES_FILE` に登録ファイルのパスを指定します。例は `[{"alias":"design","url":"https://github.com/example/design.git","paths":["docs"]}]` です。依頼に登録 URL と `ref=main path=docs/design.md` を書きます。取得した commit を固定し、対象コードは実行しません。
- レビュー観点の再利用は `ITO_PERSPECTIVES_ENABLED=true` で有効化します。`ITO_PERSPECTIVES_CORPUS` で観点の集合を分けられます。資料と観点の設定は有効化後の新規案件から適用します。

## 常駐運用と復旧

手元の Docker Compose で常駐させる場合は、ターミナルで起動した bot を先に停止します。
`.env` の `MATTERMOST_URL` をコンテナから到達できる URL にします。同梱 Mattermost は `http://mattermost:8065` です。公開 URL は変更しません。

```sh
docker compose -f compose.yaml -f compose.bot.yaml build bot
docker compose -f compose.yaml -f compose.bot.yaml run --rm bot migrate
docker compose -f compose.yaml -f compose.bot.yaml run --rm bot check
docker compose -f compose.yaml -f compose.bot.yaml up -d bot
docker compose -f compose.yaml -f compose.bot.yaml logs -f bot
```

`restart: unless-stopped` で異常終了後や Docker 再起動時に復帰します。DB のロックで同じスキーマの bot の二重起動を防ぎます。
更新時は `docker compose -f compose.yaml -f compose.bot.yaml stop bot` を実行してから上の手順を繰り返します。
ホストで直接常駐させる場合は、サービス管理ツールに作業ディレクトリと `.venv/bin/ito`、異常終了時の再起動を設定します。

```sh
uv run ito cases list
uv run ito runs
uv run ito deliveries list
uv run ito deliveries reconcile "$DELIVERY_ID"
```

最後のコマンドを実行する前に、`deliveries list` に表示された配送の UUID をシェル変数 `DELIVERY_ID` に設定します。配送結果が `unknown` のときは、Mattermost 側の投稿と照合し、無条件の再送を避けます。
`reconcile` は既存投稿を照合する操作です。未送信を管理者が確認できた場合だけ、bot 停止後に `ito deliveries resolve-not-sent --help` に従って解除し、改めて送信を指示します。

検証環境全体を止めるには `docker compose -f compose.yaml -f compose.bot.yaml --profile '*' stop` を使います。bot 用の `.env` を作っていない場合は `docker compose --profile '*' stop` で停止できます。
名前付きボリュームには DB、Mattermost、資料が残ります。再起動時は同じ DB と資料保存先を組み合わせてください。

## DB マイグレーション

[alembic.ini](alembic.ini) と [src/migrations](src/migrations) で Alembic を構成しています。
接続先は環境変数または `.env` の `ITO_DATABASE_URL` から取得します。通常は `ito_relay` スキーマを使います。
bot を停止してから、リポジトリのルートで実行してください。

```sh
uv run alembic upgrade head
uv run alembic current
uv run alembic check
```

`uv run ito migrate` と Docker の `bot migrate` も同じ Alembic の `upgrade head` を実行します。
適用済みの版は `alembic_version` に記録され、起動時にコードの版と照合します。
旧方式で作成した DB では、初回の更新時に `schema_migrations` のファイル名、順序、チェックサムを検証します。
一致した範囲は適用済みとして引き継ぎ、残りのリビジョンだけを実行します。履歴に欠落や不一致があれば停止します。

### モデル変更からリビジョンを作る

1. 開発 DB に `uv run alembic upgrade head` を適用します。
2. [src/core/models](src/core/models) の SQLAlchemy モデルを変更します。新規モジュールは `__init__.py` から読み込み、`Base.metadata` に登録します。
3. 次のコマンドで差分を生成します。メッセージは実際の変更に合わせてください。

```sh
uv run alembic revision --autogenerate -m "add reviewer notification preference"
```

4. [src/migrations/versions](src/migrations/versions) に生成された `upgrade()` と `downgrade()` を確認します。列の名前変更、CHECK 制約、部分インデックス、既存データの変換は必要に応じて補います。
5. `uv run alembic upgrade head` と `uv run alembic check` を実行し、以下の DB テストで検証します。履歴は `uv run alembic history` で確認できます。

適用済みのリビジョンを直す場合も新しいリビジョンを追加してください。downgrade はデータを失う場合があるため、検証には使い捨ての DB を使います。

## 開発

### テスト

テストは `src/` と同じ階層の `tests/` に、対象モジュールに対応する `test_*.py` として配置します。
例えば [案件処理](src/core/services/review.py) のテストは [tests/core/services/test_review.py](tests/core/services/test_review.py) にあります。
複数のテストで使う Mattermost の代替実装や DB の準備処理は [tests/support](tests/support) にまとめています。

```sh
# CLI と常駐処理
uv run pytest -q tests/bot

# 受信した投稿の解釈
uv run pytest -q tests/core/schemas/test_posts.py

# Alembic の移行と復旧（テスト用 DB が必要）
uv run pytest -q tests/migrations
```

### 全体の検証

```sh
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

DB テストは `ITO_TEST_DATABASE_URL` を指定した場合に実行します。Dev Container では設定済みです。
ホストで同梱 DB を使って全テストを実行する例を示します。Git と OpenSSL も必要です。

```sh
docker compose up -d --wait db
ITO_TEST_DATABASE_URL=postgresql://ito_app:ito_local@127.0.0.1:15432/ito uv run pytest -q
```

各 DB テストは独立した `ito_relay_test_*` スキーマを作成・破棄します。実運用の DB は指定しないでください。

### ディレクトリ構成

```text
src/
├── migrations/      Alembic の実行環境と versions/ のリビジョン
├── core/
│   ├── infra/       設定、DB エンジン、Mattermost、モデル、資料取得
│   ├── crud/        DB の読み書き、ロック、受信・配送キュー
│   ├── models/      SQLAlchemy のテーブル定義
│   ├── schemas/     Pydantic の投稿・モデル入出力とプロンプト
│   └── services/    案件、回答案、資料、レビュー観点、配送の判断
└── bot/             CLI、常駐ループ、再接続と同期
```

[開発時のルール](AGENTS.md) · [MIT License](LICENSE)
