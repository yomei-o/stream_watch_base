# stream_watch_base — 続きのメモ

ライブカメラのストリームをつなぎっぱなしにして、決まった間隔で静止画を取り出して解析し、状態が変わったら知らせる仕組みの土台。
[lambda_batch_base](https://github.com/yomei-o/lambda_batch_base)（mp4 を上げて Batch で解析する方）と対になる「ライブで何かする方」。
最初のデモは **首都高のライブカメラで 1 分に 1 回、渋滞しているかを判定する**。

## 2026-12-15 に決めたこと（議論の結論）

* **常駐は ECS の Fargate サービス**。ストリームをつなぎっぱなしにするので、最長 15 分の Lambda も、終わりのある
  ジョブ向けの Batch も合わない。サービスにしておけば、落ちても ECS が立ち上げ直す
  → **同じ日のうちに変えた**: プロジェクトごとに 1 つ動かすため、サービスではなく RunTask のタスクにした
  （サービスはタスクごとに環境変数を変えられない）。
  → **12-16: 落ちたら立て直す**のはコンテナの restartPolicy（ユーザーが 3 案から選んだ「1」）。タスク定義に書くと、
  RunTask のタスクでも ECS が**同じタスクの中で**コンテナを立て直す（タスク ID もログのストリームも変わらない）。
  決まりは種類ごとに `spec/watchers.json` の `restart`（enabled / ignored_exit_codes / restart_attempt_period）に書き、
  タスク定義にも同じ値を入れる（RunTask の overrides では変えられないので、プロジェクトごとのオン・オフは種類を分ける）。
  ローカルはサーバが子を見張って同じ決まりで立て直す（C++ / Python とも。見張るのはそのサーバが立てた子だけ）。
  拾えないもの: タスクごと止まったとき（Fargate の入れ替えなど）と、restart_attempt_period より早く落ちたもの →
  通知を作るときに EventBridge のタスク停止イベント＋Lambda で（案 3）。DescribeTasks に立て直しの回数は出ない
  （ログに 2 つめの「start:」が出る）
* **受信・判定・DB・通知を 1 つのプロセスで**（Fargate だけで完結）。困ったら 1 タスク 2 コンテナ
  （受信と判定、共有ディスクで静止画を渡す）に分ける。判定を作り直しても受信が切れないように
* **ふだんはデコードしない**。読み捨てて、取り出す時刻のコマだけデコード（下の試作で `grab()` / `retrieve()`）。
  キーフレームから後だけをデコードする形にすれば CPU はさらに少ない
* **起動・停止のページは Lambda**（lambda_batch_base と同じ作り）。いまはプロジェクトごとに RunTask / StopTask
  （`DescribeTasks` で状態、CloudWatch Logs でログ）。C++ 版も SigV4 で同じ API を呼ぶ。
  ページには「動いているか」だけでなく「最後に静止画を取れた時刻」（コンテナが DB に書く）を出す。起動・停止は会社の管理者だけ
* **コンテナイメージは作らない（方法 1）**: 公開イメージ（`python:3.12-slim` など）＋起動時に S3 から自分の
  バイナリ・スクリプトを持ってくる。lambda_batch_base の Batch と同じ。ローカルでも同じものを子プロセスで動かせる。
  起動が遅い（pip が重い、取ってくるものが大きい）と困ったら ECR（ビルド機の x64 で docker build）に移る。
  このノート PC は ARM64 なので、ここで x86_64 のイメージを作るのはエミュレーションで遅い
* **通知は SES、状態が変わったときだけ**（例: 2 回続けて渋滞なら送る、解消したら 1 回）。前回の状態は DB に
* **ローカルでも同じに動く**こと、C++ と Python で同じことができることは lambda_batch_base と同じ方針
* GPU は使わない（Fargate に無い。1 分に 1 枚なら CPU で足りる）
* Safie のカメラを入れるときは公開リポに Safie の部分を入れない（mediakit_cpp と同じく、ストリームを受け取る口だけ）

## 首都高デモの材料

* 判別: [traffic_jam_cpp](https://github.com/yomei-o/traffic_jam_cpp) の `traffic_jam.hpp`（静止画 1 枚、7 方法。
  F・G は検出器の枠を使う）。しきい値は仮のまま（止まった渋滞の映像が無かった）
* 検出器: [vehicle_det_cpp](https://github.com/yomei-o/vehicle_det_cpp)（yolov8n、昼夜モデル `vehicle_det_allday*.onnx`、AGPL-3.0）
* ストリームの読み込み・デコード: [mediakit_cpp](https://github.com/yomei-o/mediakit_cpp)（C++）、OpenCV（Python）
* `fetch.sh` がこの 3 つを決まったコミットで `third_party/` に取る
* `demo/shutoko/cams/`: 竹橋 JCT・呉服橋 JCT の道路の縁（昼・夜）と背景画像（traffic_jam_cpp の docs から）
* 配信: 首都高チャンネル https://www.youtube.com/channel/UCawcG-FdPCNSu_JGIAZH0OQ 。日に数回作り直されるので
  `/streams` で今の ID を引く。2026-12-15 の 10:30〜の回は 竹橋 `SagrdOwpV2Y`、呉服橋 `i9icTfENhhc`、
  宝町 `EhbsdgRymi8`、葛西 `M41WTxuyb8g`（**葛西は昼の録画の再配信**）、浜崎橋 `WReFDaZSSjY`

## 2026-12-15 のローカルの実験（`tools/watch_proto.py`）

* yt-dlp **2026.11.23 では「We're experiencing technical difficulties」で引けず、2026.12.12 に上げたら引けた**。
  上げたあとも、同時に 2 本引くと 1 本がこのエラーになった → URL を引くところはやり直し（間を空けて）が要る
* 呉服橋: OpenCV で HLS をつなぎっぱなしにして 30 秒おきに 3 枚（1280×720、30 fps）。読み捨ては `grab()`、取り出すコマだけ `retrieve()`
* 夜の道路の縁（`night_gofukubashi.txt`）は今日の画面にそのまま合った（カメラの向きは当時と同じ）

## ソースは lambda_batch_base から丸ごとコピー（2026-12-15）

lambda_batch_base とはソースを完全に分ける方針（ユーザーの判断）。lambda_batch_base の c3eb379 の全部
（サーバ、画面、テスト、deploy、Batch のデモの車番・3D マップ）をコピーした。

**Batch の部分は 2026-12-15 に消した**（ユーザーの判断）: アップロードとジョブの API（testsv_api_batch）、
車番認識・3D マップのデモと画面、Batch のワーカー、jobs.json、deploy/batch、gradio の画面、それらのテスト、
コピーしてきた docs（aws_setup / base_README / base_RESUME。lambda_batch_base 側に残っている）。
Batch のファイルに入っていた共通の部品（ログインした人と会社 `who()`、`fail`、`data_root`、受け口 `make`）は
`testsv_api_common.{h,py}` に、Python の OAuth の表は `model_oauth.py` に移した。画面の共通部品は
`html/app/app.js`（LBB.loginPage / mainPage / api）、クライアントは `client/swb_client.{py,hpp}`（login・config・watch）。
画面がログインした人と会社を知るのは `/api/watch/v0/config`（会社に入っていない人にも答える）。
aws_client の S3 は残した（コンテナが起動時にプログラムを S3 から取るのに使う予定）。

## AWS から YouTube は引けない（2026-12-15 に確認）

確認用の Lambda `yomei5-yt-probe`（東京、VPC の外、yt-dlp 2026.12.12、ロール `yomei5-lambda-role`）で、
手元では引けている呉服橋・竹橋を引いたら、**呉服橋は「Sign in to confirm you're not a bot」、竹橋は「technical difficulties」**。
YouTube はデータセンター（AWS）の IP を止めている。cookie を渡して避ける方法は YouTube の規約上やらない。

→ AWS で動かすデモの映像は YouTube 以外にする。候補:
* Safie のカメラ（本番で使いたいのはこちら。公開リポには Safie の部分を入れない）
* 公開されている道路カメラの静止画・ストリーム（国や自治体のもの。使ってよい条件を確かめる）
* 受信だけ手元（YouTube が引ける場所）に置き、静止画を S3 に上げて判定・画面・通知は AWS（ローカルでも動く作りなので形は変わらない）

## 常駐させるものをプロジェクトごとに起動・停止（watch API、2026-12-15、ローカルと AWS で動作確認済み）

* ユーザーの要望で「1 アカウントで 1 つ」から**プロジェクトごと**に変えた（lambda_batch_base のプロジェクトと同じく会社で共有）。
  API・状態・runner の説明は `python/testsv_api_watch.py` の先頭（C++ `cpp/main/testsv_api_watch.h` も同じ文）
* `/api/watch/v0/config|project_create|project_list|project_rename|project_delete|start|stop|log`。
  状態に crashed（動かしておくはずが止まっている。自動では立ち上げ直さない）を足した
* 表は `watch_project`（lambda_batch_base から来た `project` 表とぶつからない名前）。C++ のモデルは `cpp/models/watch.ddl` →
  `model_watch.h`（`make_header.sh`）、Python は `python/model_watch.py`
* ecs: プロジェクトごとに RunTask（startedBy = project_id、環境変数 PROJECT_ID / PROJECT_NAME を上書き）、停止は StopTask、
  状態は DB の task（ARN）を DescribeTasks。ログは `LOG_GROUP_PREFIX+種類` の `種類/種類/タスク ID` を GetLogEvents。
  ECS の「サービス」はやめた（サービスはタスクごとに環境変数を変えられないため）。そのぶん落ちても自動では立ち上がらない
* local: プロジェクトごとに子プロセス、pid は DB、ログは `DATA_ROOT/watch/<project_id>/log.txt`。Windows の C++ は
  Unicode の環境ブロック（CreateProcessW）で日本語のプロジェクト名を渡す
* テスト: `tests/test_watch.py`（2 つ同時・それぞれのログ・片方停止・名前変更・動いているものの削除・すぐ落ちる／あとで落ちる・
  ほかの会社から見えない・失敗系）、`tests/test_watch_ui.py`（同じことを画面で）。どちらも C++・Python とも PASS
* 画面: `html/watch/index.html`（新しいプロジェクト・一覧・起動/停止/ログ/名前/削除、5 秒ごとに更新）。ログは開いたものだけ読む
* 共通部品は `html/app/app.js`、クライアントは `client/swb_client.{py,hpp}`、テストの小物は `tests/helpers.py`
* ビルド: `sh tools/build_lowpri.sh [ターゲット]`（優先度を下げて VS 2022 で）
* 中身は試し用の計算（`demo/compute/compute_worker.py`: 最初の行にプロジェクト名と ID、10 秒おきに円周率と素数。SIGTERM で終わる）

## ローカルアカウントのログインは社内ネットワークだけ（2026-12-16、バグ修正）

* 前は super / admin だけ IP を見て、一般ユーザ（type=user）は社外からもパスワードでログインできた（バグ）。
  SafieDev/VoiceIncome-Collab と同じく、`/api/user/v0/login` は**権限にかかわらず**ユーザを調べる前に IP を見る
  （C++ `testsv_api_user.h`、Python `testsv_api_user.py`）。範囲は今までの `ADMIN_ALLOWED_CIDRS`（名前はそのまま）。
  Safie アカウント（OAuth）のログインには掛けない
* 断ったら `{"status":"fail","message":"login is not allowed from this network"}`（無いユーザでも同じ答え）。
  画面（app.js、admin_login.html）はその旨を出す
* テスト: `tests/test_login_ip.py`（中から root と一般ユーザが入れる → 同じ DB で外として立て直すと全員断られる）、
  `test_oauth_mock` は外として立てて、OAuth は通りローカルは断られることも見る。C++・Python とも PASS
* lambda_batch_base にも同じ直しを入れた

## AWS（2026-12-15 の終わりの形。名前は yomei5-）

* **全部 yomei4 の VPC**（ユーザーの判断。RDS が yomei4 の VPC にあるため）。yomei5 の VPC、確認用の Lambda
  （yomei5-yt-probe、yomei5-control）とそのロール（yomei5-lambda-role）は消した
* サーバ: Python 版 `yomei5-app`、C++ 版 `yomei5-app-2`（どちらも関数 URL、yomei4 のプライベートサブネット、
  NAT で外へ）。ロール `yomei5-app-role`（下の権限）
* DB: lambda_batch_base と同じ RDS の中の別の DB `yomei5`（VPC の中で一度だけ動かす Lambda で CREATE DATABASE、作って消した）
* 会社 test / ユーザ test（パスワードは lambda_batch_base の test と同じ）。自動テストは別のユーザ autotest
  （test でログインするとユーザーのセッションを追い出すため）。**管理者 root のパスワードは lambda_batch_base の root と同じ**
  （最初は乱数で作ったので、/api/user/v0/update で変えた。環境変数 ADMIN_PASSWORD もそろえた）。autotest のパスワードと環境変数は
  手元の scratchpad の `yomei5_*.local.*`（リポには入れない）
* ECS: クラスタ `yomei5-cluster`、タスク定義 `yomei5-compute:4`（`python:3.12-slim`、0.25 vCPU / 512 MB、コンテナ名と
  stream-prefix は compute、スクリプトはいまはタスク定義に base64 で埋めている → のちに S3 の _app から。スクリプトを
  変えたら登録し直す）、ログ `/yomei5/compute`（7 日）、実行ロール `yomei5-ecs-exec`。**サービスは消した**（プロジェクトごとの
  RunTask にしたため）。タスクは yomei4 のプライベートサブネット、SG `yomei5-task-sg`（出るだけ）
* yomei5-app-role の権限（inline `yomei5-watch`）: RunTask（task-definition/yomei5-*、クラスタ yomei5-cluster のみ）、
  StopTask / DescribeTasks（task/yomei5-cluster/*）、iam:PassRole（yomei5-ecs-exec を ecs-tasks に）、logs:GetLogEvents（/yomei5/*）。
  環境変数は `ECS_CLUSTER` `ECS_TASK_PREFIX=yomei5-` `ECS_SUBNETS` `ECS_SECURITY_GROUPS` `LOG_GROUP_PREFIX=/yomei5/`
  （Batch の環境変数は消した）
* 立て直しの確認（12-16）: 試し用のタスク定義（restartAttemptPeriod 60）で `CRASH_AFTER=70` → 70 秒で終了コード 1、
  約 9 秒後に同じタスクの中で 2 回目の「start:」、タスクはずっと RUNNING。StopTask では SIGTERM → exit 0 で立て直さず STOPPED。
  本番は `yomei5-compute:4`（restartAttemptPeriod 300、ignoredExitCodes [0]）。試し用の定義は消した
* 計算スクリプトは環境変数 `CRASH_AFTER` 秒で、わざと終了コード 1 で終わる（立て直しの試し用。無ければ止めるまで動く）
* 実測（画面から、プロジェクト 2 つ同時）: 起動を押して両方動き出すまで約 25 秒、ログに進み具合まで約 40 秒。
  停止を押して止まるまで約 40 秒（SIGTERM で終わり exit 0）。C++ 版・Python 版とも同じ
* zip は `deploy/lambda/package.sh` をこのリポで（`spec/watchers.json` も入れるようにした）。C++ は WSL で
  `toolchain-x86_64.cmake`、`-DUSE_MYSQL=ON`

## 次にやること（2026-12-16〜）

0. コピーしたものがここでビルドでき、テストが通ることを確かめる

1. 判定のプロセス（C++）: 静止画 → traffic_jam.hpp ＋ vehicle_det → 道路ごとの値と判定。昼夜で設定を切り替える
   （時刻か画面の明るさで）。Python 版も
2. 受信のプロセス: HLS をつなぎっぱなし、1 分おきに 1 枚、切れたらつなぎ直し、URL は期限（数時間）と配信の作り直しで引き直す
3. DB と画面（lambda_batch_base の作りを使う）: 最新の静止画と判定、履歴、最後に取れた時刻、起動・停止
4. ローカルで通しで動かす → 明日 AWS（Fargate サービス、S3 の _app、SES）
5. 気になること: **AWS の IP から YouTube が引けるか**（データセンターの IP は「ボットではないことを確認」で
   止められることがある）。だめなら、受信だけ別の場所に置くか、デモの映像を変える
