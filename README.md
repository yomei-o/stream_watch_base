# stream_watch_base

ライブカメラのストリームをつなぎっぱなしにして、決まった間隔で静止画を取り出して解析し、状態が変わったら知らせる仕組みの土台です。
mp4 を上げて AWS Batch で解析する [lambda_batch_base](https://github.com/yomei-o/lambda_batch_base) と対になります。

* 常駐は AWS ECS の Fargate タスク（プロジェクトごとに RunTask で 1 つ、落ちたらコンテナの restartPolicy で立て直す）、
  起動・停止のページは Lambda。ローカルでも同じものが動く
* 最初のデモ: 首都高のライブカメラで 1 分に 1 回、渋滞しているかを判定する
  （[traffic_jam_cpp](https://github.com/yomei-o/traffic_jam_cpp) ＋ [vehicle_det_cpp](https://github.com/yomei-o/vehicle_det_cpp)）

しくみの解説（ずんだもんと四国めたんの会話、状態と立て直しの決まりを試せる欄つき）: **[docs/zunda.html](https://yomei-o.github.io/stream_watch_base/zunda.html)**

作り始めたところです。決めたことと次の手順は [RESUME.md](RESUME.md) にあります。

## サーバ（C++ と Python で同じ API）

ログイン・会社とメンバー（管理者画面）・Safie OAuth は lambda_batch_base から持ってきたもの、その上に
常駐させるものを**プロジェクトごとに**起動・停止する API（`/api/watch/v0/`、画面は `html/watch/`）があります。
プロジェクトは会社のメンバーで共有し、1 プロジェクトで 1 つ動かします。何を動かせるか（種類）は `spec/watchers.json`。
`ECS_CLUSTER` があればプロジェクトごとに ECS の Fargate タスクを立て、無ければ手元の子プロセスとして動かします
（どちらにも環境変数 `PROJECT_ID` と `PROJECT_NAME` を渡す）。

```sh
sh tools/build_lowpri.sh lambda_server lambda-adapter       # C++（Windows は VS 2022）
PORT=8000 ADMIN_PASSWORD=pw python python/lambda_server.py  # Python 版（http://127.0.0.1:8000/）
python tests/test_watch.py                                  # 両方のサーバでプロジェクトの起動〜停止を試す
python tests/test_watch_ui.py                               # 同じことを画面（Chromium）で
```

AWS への置き方（RDS、Lambda の関数 URL、環境変数）は lambda_batch_base の
[docs/aws_setup.md](https://github.com/yomei-o/lambda_batch_base/blob/main/docs/aws_setup.md) と同じで、
Batch の部分の代わりに ECS のクラスタ・タスク定義・ロググループを作ります（`deploy/example.env`、RESUME.md）。

## 試作の受信

```sh
sh fetch.sh                       # 部品を third_party/ に取る
pip install yt-dlp opencv-python  # 試作の受信に使う
python tools/watch_proto.py i9icTfENhhc out 60 3   # 呉服橋のライブから 60 秒おきに 3 枚
```
