# CLAUDE.md（引き継ぎ用）

- 仕様書：[docs/spec.md](docs/spec.md)（アプリ全体の方針と決定事項。各フェーズの依頼文と食い違う場合は**依頼文を優先**する）
- 導入・運用手順：[README.md](README.md)（開発者は git に不慣れ。手順書のコマンドは省略しない）
- 引き継ぎメモ：[docs/handover.md](docs/handover.md)（これまでの経緯・現状・残課題の要約。新しいセッションはまずここから）
- **科目によらない仕組みの詳細**：[docs/core.md](docs/core.md)（下の「科目によらない決めごと」の詳しい版。関数名と決めた経緯つき）
- **数学の作り方の詳細**：[docs/math.md](docs/math.md)（テンプレート、文章の確認、表記の直しと点検、答えの読み取り、プロンプト、実機とレビューの記録）。数学の問題を直すときはそこだけ見ればよい。このファイルには科目によらない決めごとを書く
- **生成問題のレビュー結果**（開発者が AI に点検させた原文）：[docs/reviews/](docs/reviews/)（`01_math.md`・`02_math.md`・`03_english.md`・`04_english.md`・`05_english.md`・`06_english.md`・`07_english.md`・`08_english.md`・`09_english.md`・`10_english.md`・`11_english.md`・`12_english.md`・`13_civics.md`・`14_civics.md`・`15_project.md`（Fable 5.2 によるプロジェクト全体のレビュー）・`16_civics.md`・`17_civics.md`・`18_civics.md`・`19_civics.md`・`20_civics.md`・`21_civics.md`・`22_civics.md`。最終確認で作った問題の書き出しは `trial_<科目>_<日付>.md`（同じ日の 2 つめは `…b.md`）、検証の成績の書き出しは `quality_<科目>_<日付>.md`。新しいものは「番号_科目.md」で足す。見本集での測定の書き出しは `golden_<科目>_<日付>.md`。資料の一覧の確かめの記録は `sources_<科目>_<日付>.md`、取り込み用の JSON は `sources_<科目>_import_<日付>.json`。**見本集** `golden_set_<科目>.json`＝検証・見直しの検出力を測るテスト用の問題集。docker では `/app/golden` に読み取り専用でバインド）
- **英語の作り方の詳細**：[docs/english.md](docs/english.md)（小単元、読解の作り方と根拠の確認、本文なしの確認、単語リスト、英語だけの検証のルール、画面）
- **公共の作り方の詳細**：[docs/civics.md](docs/civics.md)（単元、資料の取得（e-Gov・Wikipedia）と抜き出し、設問の点検、事実としての判定、出典の表示、資料の鮮度の調査、決めていないこと）

## 構成

| コンテナ | 中身 | ネットワーク | メモリ上限 |
|---|---|---|---|
| web | FastAPI の画面（`app/quizapp/web.py`）。**LLM を呼ばない** | default（:8000 公開）＋ sandbox | 256MB |
| worker | 作成依頼の処理・検証（`worker.py`）、Ollama の状態確認、毎日のバックアップ（`backup.py`）、公共の資料の取得と鮮度の調査 | default（Ollama・API・laws.e-gov.go.jp・ja.wikipedia.org へ）＋ sandbox | 256MB |
| sandbox | 答えの文字列の読み取りと sympy の同値判定（`sandbox/sandbox_service`）。LLM のコードは実行しない | sandbox（`internal: true`）のみ。データのボリュームなし、root 以外、read_only | 512MB（1 回の計算 384MB・10〜20 秒） |

- 動かす場所：NAS の Raspberry Pi 4（arm64、OMV・Open WebUI と共用。8080 と 3030 は使用中、8000 は空き）。将来 x86 のミニPC へ移す（`python:3.12-slim` をその場でビルドするだけ）
- データ：HDD 上の `DATA_PATH`（例 `/srv/dev-disk-by-uuid-df337903-…/ai-quiz`）を `/data` にバインド。`quiz.db`（SQLite、WAL ＋ synchronous=FULL）と `backups/`（14 世代）
- LLM：デスクトップPC（Windows、GPU 8GB）の Ollama を LAN 経由（`OLLAMA_BASE_URL`）。普段は電源が切れている

### コードの地図（app/quizapp）

| ファイル | 役割 |
|---|---|
| `subjects/base.py` | **科目の窓口**（`Subject`：units / generate / verify / review / grade / text_issues / normalize_text、`math_text`、`model_roles`。作成のときに渡す `GenContext`：役割ごとのモデル `models`・見直しをするか `review`・本文の一覧 `passages`）。中心部分はここだけを使う |
| `subjects/__init__.py` | 科目の登録（`REGISTRY`）。科目を足すときはここに 1 行 |
| `subjects/math/` | 数学（詳細は [docs/math.md](docs/math.md)）。`catalog.py`（単元・間違いの種類と、`templates.py` の `@template(...)` を **ast で読む** `template_info()`。sympy なし＝web 用）、`templates.py`（20 テンプレート。sympy。単元・小単元名・レベル・関連する単元は `@template` に書く）、`prompts.py`、`__init__.py`（MathSubject） |
| `subjects/choicejudge.py` | **本文つきの選択式で共通の部品**（フェーズ3で英語から切り出した）：作成役・見直し役の呼び出し（読めなければ 1 回呼び直す）、設問の欄の読み取り（`parse_question`）、選択肢ごとの判定の読み取り（`parse_judgments`）・引用（`quote_of`）・足りない判定の聞き直し（`missing_note`）、見直しの「問題なし／問題あり」（`verdict_line`）、直しの文章（`fix_user`） |
| `subjects/civics/` | 公共（詳細は [docs/civics.md](docs/civics.md)）。`catalog.py`（単元・資料の一覧 `SOURCES`・条文の自動選びの範囲 `AUTO_LAWS`。web 用）、`registry.py`（取り込んだ資料の一覧・残り・書き出し・取り込み。web 用）、`sources.py`（e-Gov 法令 API・Wikipedia からの取得と抜き出し・鮮度の調査。**worker だけ**。取りに行く先は `ALLOWED_HOSTS` の 2 つだけ）、`check.py`（設問の点検）、`prompts.py`、`__init__.py`（CivicsSubject） |
| `subjects/english/` | 英語（詳細は [docs/english.md](docs/english.md)）。`catalog.py`（単元・小単元・誤答の種類・読解の題材）、`words.py`（単語リスト 1543 語。意味は「／」で複数）、`jhs_words.py`（中学の語。問題に使わない）、`check.py`（英文の点検）、`prompts.py`、`__init__.py`（EnglishSubject） |
| `worker.py` | 依頼の処理。**作成フェーズ（全問の文章）→ 検証フェーズ（まとめて）** の順。Ollama につながらなければ `waiting` にして再試行。**順番待ちは 2 つ**（`lane`：ollama＝どれかが Ollama のモデル、api＝全部 API のモデル）を別スレッドで同時に処理。直前と同じ科目の依頼を先にする。本文の保存と使い回し（`passages_for` / `_passage_row`） |
| `stock.py` | ストック数、解き始めのセットの組み方（間違えた問題を 30% まで混ぜる。小単元を均等に・続けない。同じ本文の設問はまとめて続けて出す）、/status の集計（期間・依頼番号での絞り込み、作成役ごと、依頼ごとの比較） |
| `textcheck.py` | **数学向け**。問題文にテンプレートの式・値が、解説に正解が「そのまま」入っているかの確認（LaTeX の揺れだけ吸収） |
| `latexfix.py` | **数学向け**（LaTeX）。LLM が書いた文章の表記をそろえる（`normalize`：度の記号の揺れ・二重のバックスラッシュ `\\sin`・文字どおりの `\n` など）・崩れを見つける（`problems`：KaTeX にない命令・$ の対応・数式の中の日本語・中国語の字など）。sympy なし（web の問題検証モードでも使う） |
| `runtime.py` | /status から変えるモデル・検証回数（kv 表。空なら .env）＝全体の既定値、**科目ごとの上書き**（kv の `subject_models`。役割ごとのモデルと API の 1 日の上限）＝作る画面の初期値、依頼ごとのモデル（`ModelPlan`・`plan_for_job` / `apply_plan`）、モデル名の「提供元/」の読み方（`provider_of`）、モデルごとの思考モード、API の利用額（月ごと・科目ごとの日ごと） |
| `review.py` | 問題検証モード：パスワード（cookie）、絞り込み、品質チェック用の Markdown の書き出し、表記の点検と直し（中身は科目の `text_issues` / `normalize_text`） |
| `llm.py` | Ollama のクライアント。ストリーミングで受け取り、取り消し（`should_abort`）で接続を切る。**出力は JSON スキーマを使わず `[[項目]]` の見出しの平文**（`tagged_instructions` / `parse_tagged`。JSON で返ってきたときも読む）、呼び出しごとの時間の記録。`LLMRouter`（モデル名の「提供元/」で API に振り分ける。今は Ollama だけ） |
| `llm_anthropic.py` | Anthropic（Claude）の API のクライアント（`AnthropicClient`。worker だけが読む）。ストリーミング、取り消し、プロンプトキャッシュ、effort、断られたときの fallbacks、呼び出しごとの料金（`cost_usd`）、上限の確認（`budget_check`） |
| `golden.py` | 見本集での測定（科目によらない。科目ごとの値は `Subject.golden_params`）：見本集のファイル＋`to_add_from_db` のうちデータベースに残る問題を `Sample`（Problem と同じ属性）にする、比べる表の Markdown、見本集の JSON の書き出し。web からも読む（LLM なし） |
| `datadir.py` | 目印ファイル `.ai-quiz-data` がなければ何も書かずに終了（HDD マウント前の起動対策） |
| `db.py` | テーブル：users / passages（英語の本文・公共の資料。資料の記録と鮮度の調査の結果は `source_info`）/ jobs / problems / study_sessions / attempts / kv |

## 守るルール

1. **子供が操作する画面（web）では LLM を一切呼ばない**。web のプロセスでは Ollama のクライアント（`quizapp.llm`）も sympy も読み込まれない（`tests/test_web.py::test_web_process_does_not_load_the_llm_client`。科目の部品も web から読まれるので、`llm` を import するのは関数の中だけにする）。Ollama の状態は worker が kv に書いたものを表示するだけ
2. **検証を通った問題だけをストック（status=ready）に入れる**。検証役には正解も選択肢も見せずに問題文だけで解かせ、設定回数すべて一致したものだけ合格。**英語の選択式だけは例外**：選択肢は見せ（正解は見せない。順番は毎回入れ替える）、解かせずに**選択肢を 1 つずつ判定させて正解が 1 つに決まるかを確かめる**（読解は本文の引用つき、語彙は正解を抜いた判定も。スペルは条件に合う語をすべて挙げさせる。第 6 回のレビュー 2 章。docs/english.md の 4 章）。英語は判定が割れたら要確認（`needs_check`）
3. **科目を足しても中心部分（worker / web / stock / db）を触らない**。`subjects/<科目>/` を作り `Subject` を実装して `REGISTRY` に登録する。本文（英文・資料）は `Draft.passage`（dict）に入れれば worker が `passages` 表に保存して問題と結び付ける。1 つの本文に複数の設問をつけるときは、`generate()` が同じ dict を持つ `Draft` のリストを返す（`tests/test_worker.py::test_passages_from_a_subject_are_saved_and_shared`）。検証役は `problem.passage` を読める。出典は `problems.source` と `passages.source_*`。検証のテスト（正解をずらす）に対応する科目は `test_format` を設定し、`ctx.is_test` のときに正解をずらす。中心部分を変えるのは開発者と合意したときだけで、科目に特有の処理は入れず、`Subject` のメソッド・属性を経由する汎用の形にする。**これまでに中心部分に足した仕組みの一覧**（本文つきの科目・公共・第 3・14・15 回のレビュー・科目の運用のデータなど）は [docs/handover.md](docs/handover.md) の「中心部分に足したもの」
4. 検証役や子供に答えが見えないようにする：キーボード入力の答え方の例（`input_hint`）や検証役のプロンプトに具体的な値を書かない。問題文・ヒントに正解が書かれていたら弾く（数学は `answer_leak`、英語はヒントに正解の選択肢・語があれば直させる）。数学の採点・検証では「sin(5π/6)」のように式を書き写しただけの答えを受け付けない（`mathcheck._check_functions`）
5. 数学：数値・正解・誤答は Python（sympy）で作る。LLM は問題文・解説・ヒントだけ。誤答には `catalog.MISTAKES` の印を付ける。新しいテンプレートを足したら `tests/test_math_templates.py` の `CHECKS` に**別の計算方法での確認**を必ず足す（手順は docs/math.md の 9 章）
6. 正解の裏付けを機械的に確認する。数学は問題文にテンプレートの式・値がそのまま、解説に正解が入っているか（`textcheck`）、英語の読解は正解の根拠の文が本文にそのまま入っているか（`english/check.contains`）
7. sandbox：`internal: true`、メモリ・CPU・時間の上限、root 以外、データをマウントしない。**全コンテナにメモリ上限**を付ける
8. 停電対策：目印ファイルの確認を外さない。データのバインドは short syntax（`- ${DATA_PATH}:/data`）のままにする（long syntax だと HDD 未マウント時にコンテナが作れず、Docker の自動再起動が効かない）
9. 回答記録（attempts）の項目は消さない：日時・かかった時間（サーバー時計）・何回目か・ヒント/解説を見たか・選んだ選択肢と間違いの種類・端末・利用者・科目/単元/小単元/形式
10. **フェーズの最後（プルリクエストを作る前）に一度だけ、実装を見ていない別のサブエージェントに、docs/spec.md・そのフェーズの依頼文・完了の確認項目と照らしたレビューをさせる**。指摘があれば直してから、指摘の内容と対応を開発者に報告する。途中の区切りごとの確認は自動テスト（`python -m pytest`）で行う
11. フェーズの終わりに CLAUDE.md と README を更新する。README のコマンドは省略しない
12. コミットとプッシュは指定のブランチへ。プルリクエストは開発者の依頼があってから作る
13. **科目ごとの詳細は科目ごとのファイルに書く**（`docs/math.md`、英語は `docs/english.md` など）。このファイルには科目によらない決めごとだけを書き、科目のファイルへリンクする（仕様書の「開発の進め方」）
14. **プルリクエストの作成と、Raspberry Pi の更新（本番への反映・Pi 上での操作）は、実行する前に必ず内容を説明して開発者の確認を取る**。確認なしで行わない（開発者に頼まれた作業でも、実行の直前に何をするかを説明してから。2026-12-04 に開発者が決めた）


## 科目によらない決めごと（要点）

詳しい版（関数名・決めた経緯つき）は [docs/core.md](docs/core.md)。科目だけの決めごとは科目のファイル（ルール 13）。

### 作成と検証の流れ

- 1 回の依頼分は、先に全問の文章を作り、その後まとめて検証する（GPU 8GB でのモデルの入れ替えを減らす）。作成依頼は小単元を順番に回す
- 検証役には正解を見せずに解かせ、設定回数すべて一致したものだけ合格（英語・公共の選択式は選択肢を見せて 1 つずつ判定させる。ルール 2）。判定が割れたら**要確認**（`needs_check`。公開しない。問題検証モードで開発者が通す・捨てる）
- 解説の見直し（`Subject.review`）は検証に全回合格した問題だけ。見直しで直す項目は `VerifyResult.updates`（合格したときだけ書き込む）
- **検証のやり方**（`Subject.verify_options`）は「状態 → モデルと思考モード」の科目の欄で変え、依頼したときに `jobs.options` に記録して最後までその値を使う。spec に `"api": True` のものは API 生成のときだけの値を持てる
- 科目の既定のモデル・思考モード（`Subject.default_models` / `default_think`）。モデルは「科目の設定 → 科目の既定 → 全体の設定 → .env」の順
- **科目の運用のデータ**（kv の `subject_data`、`GenContext.data`）：今は公共の資料の一覧（問題検証モードの「資料の一覧」で書き出し・取り込み・1 つ前に戻す。残りが少ない小単元は「状態」と「作る」に警告）
- 見本集での測定（`jobs.kind = "golden"`）と、見直しだけをやり直す依頼（`jobs.kind = "review"`）は、ストック・問題の合否を変えない
- 同じ問題がすでにストックにあれば `duplicate`（合格に数える）。題材を使い切ったら `exhausted`（合格率に数えない。依頼の中で使い切った小単元にはもう作りに行かない）
- 不合格の問題は消さずに残す。作成・検証の生の出力と作成役に送った文章を記録する
- 検証のテスト（正解をずらした問題）は、検証役との突き合わせで弾かれたときだけ成功

### LLM の出力

- **JSON スキーマ（Ollama の format）は使わない**。すべての呼び出しで `[[見出し]]` で区切った平文で書かせる（`llm.tagged_instructions` / `parse_tagged`。JSON の文字列では LaTeX の `\circ` などが壊れたため）。JSON で返ってきたときも読む
- 出力の上限で切れたら知らせる。読めなければ 1 回だけ呼び直してから不合格
- **思考モード**はモデルごとに「あり／なし」の 2 つだけ（未設定は「なし」。科目の既定があればそれ）。依頼したときの設定を `jobs.think` に記録して最後までその値
- 呼び出しごとの時間・料金を kv の `llm_calls` に新しい 40 件まで残す

### モデルと依頼

- 役割（作成・検証・見直しと、科目だけの役割 `Subject.model_roles`）ごとに、全体の既定値へ科目ごとの上書き（kv の `subject_models`）。作成役と検証役（・見直し役）が同じなら注意を出す
- 作る画面の作り方は「ローカル生成／API 生成／手動で選ぶ」（`runtime.PRESETS`）。API 生成でも Ollama のモデルが残る役割は「状態」と「作る」に出す（`runtime.local_roles`）
- 依頼には役割ごとのモデル・検証の回数・思考モードを記録し、後で設定を変えても最後までそれで処理する
- 順番待ちは 2 つ（`Worker.lane`：どれかが Ollama のモデルなら ollama、全部 API なら api）を別スレッドで同時に処理。直前と同じ科目の依頼を先にする
- モデルが見つからない → 依頼は失敗。Ollama・API・sandbox につながらない → `waiting` にして待つ。公共の資料の取得先につながらない → その依頼だけ待ち（`base.WaitForSource`）、ほかの依頼は進む。待っても作り直しの回数は使わない
- 取り消し：処理中の依頼は数秒以内に止める（ストリーミングの接続を切る）。取り消す前に合格した問題は残す

### API（Anthropic）

- **方針**（2026-12-04 に開発者が決めた）：**公共は API（作成・検証・見直し・事実の判定を全部 `anthropic/claude-haiku-5-5`）がメイン**、**英語・数学はローカル**。開発のセッションでの中身の確かめは抜き取り。ローカルの設定と処理は残してあり、後で改良して戻せる（docs/handover.md の「方針の変更」）
- モデル名の頭の「提供元/」で `llm.LLMRouter` が振り分ける（今は Anthropic だけ。提供元を足す手順は docs/core.md）。API キーは worker の `environment` だけに渡す（web には渡さない。web は anthropic を読み込まない）
- 上限：月（既定 5 ドル）・1 回の依頼・科目ごとの 1 日。上限に達したら依頼は失敗。料金は usage と料金表から呼び出しごとに記録
- 安くする工夫：プロンプトキャッシュ、`ANTHROPIC_EFFORT=low`、見出しの平文。断られたら fallbacks（Opus・Sonnet）

### 画面

- 端末：スマホ＝選択式だけ、キーボード＝キーボード入力＋選択式。解く画面は 1 問ずつ、答えるたびに正誤と解説。時間は 1 問ごとにサーバーで記録
- 範囲は単元・小単元をチェックで複数選べる（`"unit:…"`・`"tmpl:…"` の和集合）。作る画面の数え方「小単元ごとに」は小単元ごとに 1 件の依頼に分ける。レベル（`base.LEVELS`）で絞れる
- セットの組み方（`stock.build_session`）：間違えた問題を 30% まで、小単元を均等に・続けない、同じ本文の設問はまとめて続けて出す。本文のある設問はスマホでタブ、広い画面で左右
- 「この問題おかしい？」が押された問題は出題しない。`$` を数式に使わない科目は `Subject.math_text = False`
- 「状態」はページに分ける（まとめ／モデルと思考モード／検証の成績／LLM の呼び出し／問題検証モード）。まだ解いていないストックの問題の `/problems/<番号>` は 404

### 問題検証モード（/review）

- 一覧・絞り込み・削除（`status = "deleted"`。戻せる）・Markdown の書き出し（検証と見直しの記録つき）・表記の点検と直し（科目の `text_issues` / `normalize_text`）・要確認を通す／捨てる・見本集で測る・資料の一覧（公共）
- パスワードは `.env` の `REVIEW_PASSWORD` を書いたときだけ（ほかの画面にはかけない。家庭内 LAN の前提。2026-11-11 に開発者が決めた）。フォームを入れ子にしない

### データベース・運用

- 既存のデータベースには、起動時に足りない列を足す（`db._add_missing_columns`）
- Pi への clone はデプロイキー（読み取り専用）。sandbox の同時実行は 1。worker のメモリは約 127MB（上限 256MB）
- README のコマンドは省略しない（開発者は git に不慣れ）

## 進み具合

- [x] フェーズ1「新しい土台＋数学」（PR #2〜#9。運用中。詳細は [docs/math.md](docs/math.md)）
- [x] フェーズ2 英語（共通テストレベルの読解・語彙）：第 12 回のレビュー（[docs/reviews/12_english.md](docs/reviews/12_english.md)）で締めた。合格率 58%・要確認 15%・致命的な欠陥 0 問。今の仕組み・既定・限界は [docs/english.md](docs/english.md) の 0 章
- [x] フェーズ3 公共（資料を取得して作る）：**2026-12-04 に締めた**（ルール 10 のレビューを受けて直した。[docs/civics.md](docs/civics.md) の 4 章）。作り方は **API（全部 Haiku）がメイン**：第 22 回（[docs/reviews/22_civics.md](docs/reviews/22_civics.md)）で合格率 95%・欠陥 0／35・1 問 約 0.004 ドル。資料の一覧の運用（月 1 回の確かめ・取り込み・条文の自動選び・残りの警告）は docs/civics.md の 9 章。経緯（第 13〜22 回のレビュー）は docs/civics.md の 6〜8 章と [docs/handover.md](docs/handover.md)
- [ ] フェーズ4 作り方を増やす（キーワード指定、子供からのリクエスト、類題、時事問題。同じ jobs の順番待ちで処理）
- [ ] フェーズ5 学習機能（集計、間隔をあけた再出題、テストモードなど）
- [ ] フェーズ6 その他の科目（プログラミングは最後）

## 次にやること

1. **公共の運用**（[docs/handover.md](docs/handover.md) の 000 章が入口）：月 1 回くらい、開発者が問題検証モードの「資料の一覧」を書き出して開発のセッションに渡し、セッションが確かめて取り込み用の JSON を返す（手順は docs/civics.md の 9 章「開発のセッションが確かめを頼まれたら」）。API で作った問題は抜き取りで点検する（モデル・設定を変えたとき、数百問ごと、「おかしい？」の報告が出たとき）。次の問題のレビューは 23 番
2. 公共で余裕があれば：見本集（`docs/reviews/golden_set_civics.json`）で検証役 Haiku の止める力を 1 回測る、問題がやさしめなら API のときだけ `wrong_quote` を「前の版」にして比べる、ローカルの改良（新しいモデル・API で作った合格問題をお手本にする など。docs/handover.md の「方針の変更」）
3. 英語の残りは [docs/english.md](docs/english.md) の 6 章、数学の残り（急がない）は [docs/math.md](docs/math.md) の 12 章
4. 第 15 回のレビュー（[docs/reviews/15_project.md](docs/reviews/15_project.md)、全体）の残り：3（科目の事情が `stock.py` に入っている＝段階名と要確認の内訳を `Subject` 側に）、4（/history を 1 回の問い合わせで。フェーズ5）。5（CLAUDE.md を短く）は 2026-12-04 に対応した。管理の画面のパスワードはかけない・GitHub Actions は今は入れない（2026-11-11 に開発者が決めた）
5. 次のフェーズ（フェーズ4）も、最後に 1 回ルール 10 のレビューを受ける。仕様書（docs/spec.md）はフェーズ1で決めたことを反映済み（原本は開発者が手で合わせる。更新版が来たら差し替える）

## テスト

```
python -m pytest
```

- `tests/test_math_templates.py`：20 テンプレートの正解を別の方法で確認、誤答の重複なし、キーボード入力での採点（数学のテストの詳細は docs/math.md の 10 章）
- `tests/test_worker.py`：作成→検証の順番、Ollama 停止時の待機と再開、正解をずらした問題が弾かれる、/status の設定の反映、依頼に記録したモデルで処理、レベル・関連する単元の記録、本文の保存と共有、API だけの依頼は Ollama が止まっていても進む、API と Ollama の順番待ちの分け方・利用額の記録・月と依頼の上限、弧度法の答え、取り消し（`test_cancel_*`）
- `tests/test_web.py`：LLM なしで解ける（web のプロセスで llm・sympy・anthropic を読み込まない）、回答記録の項目、再出題の混ぜ方、報告、キーボード入力の欄の属性、依頼ごとのモデル・複数の単元・レベル、小単元を続けない並べ方、/problems の穴、問題検証モード（パスワード・削除・書き出し・入れ子のフォームなし）、/status のページ分け
- `tests/test_storage.py`：目印ファイルがなければ起動しない、SQLite の設定、再起動後もデータが残る、バックアップ、古いデータベースへの列の追加
- `tests/test_llm.py`：Ollama のクライアント（偽の HTTP サーバー）。ストリーミング、取り消しで数秒以内に接続を切る、出力の上限、JSON スキーマを送らず見出しの平文で受け取る、JSON の修復。Anthropic のクライアント（偽の API サーバー。本物と同じストリーミングの形）：キャッシュの印・effort・fallbacks・料金・上限・取り消し
- `tests/test_latexfix.py`：数学の表記の直しと点検（docs/math.md の 5 章）
- `tests/test_english.py`：英語の作成・検証・採点・出題・画面（docs/english.md の 7 章）。テスト用の LLM は `EnglishOracle`
- `tests/test_civics.py`：公共の資料の取得（偽の HTTP `FakeWeb`）・作成・検証・見直し・鮮度の調査・画面（docs/civics.md の 5 章）。テスト用の LLM は `CivicsOracle`
- `tests/test_models.py`：見直しだけをやり直す依頼（記録に足すだけ・続きから・絞り込み・書き出し・数学でも・本文の見直しも・比較表）、検証の成績の書き出し、見本集での測定（ファイルの全問が読める・データベースから加える・弾いた／通した・続きから・書き出し・微妙と止めた数）、要確認の一覧と通す・捨てる、検証のやり方の保存と記録、英語の見直し役の既定、科目ごと・役割ごとのモデルの設定（全体の既定値への上書き・前の版の設定・状態の画面での保存と既定値に戻す・作成役と検証役が同じときの注意・作る画面の欄・依頼への記録・役割ごとのモデルで処理・同じ科目の依頼を続ける・科目ごとの API の 1 日の上限）
- テストの LLM（`tests/conftest.py::OracleLLM`）は、作成役は式をそのまま書き写し、検証役は seed からテンプレートを作り直して本当の正解を答える
