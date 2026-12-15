#!/bin/sh
# 首都高デモに使う部品を決まったコミットで third_party/ に取ってくる（どれも yomei-o の公開リポ）。
#   traffic_jam_cpp: 静止画 1 枚から渋滞を判別（traffic_jam.hpp、ヘッダーオンリー）
#   vehicle_det_cpp: 車両検出器（vehicle_det.hpp + pure/、モデルは models/*.onnx、AGPL-3.0）
#   mediakit_cpp:    ストリームの読み込みと H.264 のデコード（FFmpeg を平坦化したもの）
set -e
cd "$(dirname "$0")"
mkdir -p third_party
get() {  # get <名前> <コミット>
  if [ ! -d "third_party/$1/.git" ]; then
    git clone -q "https://github.com/yomei-o/$1.git" "third_party/$1"
  fi
  git -C "third_party/$1" fetch -q origin
  git -C "third_party/$1" checkout -q -f "$2"
  echo "$1 $2"
}
get traffic_jam_cpp e307f613e97d52ebc60ac16835effe126ae905ff
get vehicle_det_cpp 20028a4e515cfd2e449a89c026889649ab0584b0
get mediakit_cpp    174860ecd07021aeb9553d8c452a56f4542ceb49
