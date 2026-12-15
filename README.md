# stream_watch_base

ライブカメラのストリームをつなぎっぱなしにして、決まった間隔で静止画を取り出して解析し、状態が変わったら知らせる仕組みの土台です。
mp4 を上げて AWS Batch で解析する [lambda_batch_base](https://github.com/yomei-o/lambda_batch_base) と対になります。

* 常駐は AWS ECS の Fargate サービス、起動・停止のページは Lambda。ローカルでも同じものが動く
* 最初のデモ: 首都高のライブカメラで 1 分に 1 回、渋滞しているかを判定する
  （[traffic_jam_cpp](https://github.com/yomei-o/traffic_jam_cpp) ＋ [vehicle_det_cpp](https://github.com/yomei-o/vehicle_det_cpp)）

作り始めたところです。決めたことと次の手順は [RESUME.md](RESUME.md) にあります。

```sh
sh fetch.sh                       # 部品を third_party/ に取る
pip install yt-dlp opencv-python  # 試作の受信に使う
python tools/watch_proto.py i9icTfENhhc out 60 3   # 呉服橋のライブから 60 秒おきに 3 枚
```
