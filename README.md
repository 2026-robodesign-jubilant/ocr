# ocr

ロボット設計製作論 2026 チーム Jubilant の OCR 班のリポジトリです。
四隅に ArUco マーカーを印刷した紙をカメラで見つけ、真上から見た画像に補正して Claude で日本語の要点にし、VOICEVOX で読み上げます。

## 中身

| フォルダ | 内容 |
|---|---|
| [`ocr_recognizer`](ocr_recognizer) | ROS 2 パッケージ（`ocr_node`）。カメラ画像 → ArUco 補正 → Claude → VOICEVOX → `/ocr/done`。OCR エンジンの比較結果（`benchmark/`）とテスト用の紙（`test_docs/`）もここ |
| [`ocr_skills`](ocr_skills) | `ocr_recognizer` の読む・読み上げる処理を、チームの BT（[manipulator_BehaviorTreeController](https://github.com/2026-robodesign-jubilant/manipulator_BehaviorTreeController)）から呼べるアクション `read_text`・`speak` にしたもの |
| [`ocr_ai`](ocr_ai) | Claude で翻訳・要約する実験（Python と Rust） |
| [`ocr_voicevox`](ocr_voicevox) | VOICEVOX で音声を作る実験 |
| [`compose.yaml`](compose.yaml) | `ocr_node` と VOICEVOX ENGINE を Docker でまとめて動かす設定 |

## 置き場所

ROS 2 Jazzy のワークスペースの `src/` の下に clone します。

```bash
mkdir -p ~/ros2/jubilant_ws/src
git clone https://github.com/2026-robodesign-jubilant/ocr.git ~/ros2/jubilant_ws/src/ocr
```

準備・ビルド・実行の手順は [`ocr_recognizer/README.md`](ocr_recognizer/README.md) にあります。

## 2 つの使い方

- **OCR だけ使う**：`ocr_recognizer` の `ocr_node` を起動し、紙をカメラの前に置くと自動で読み上げます。ほかのチームのパッケージは要りません（`ocr_skills` は無視して構いません）。
- **チームの BT から使う**：`ocr_skills` の `skill_server` を起動します。BT が `read_text`（いま見えている紙を読み、読み上げる文章と信頼度を返す）と `speak`（渡した文章を読み上げる）を呼びます。アクションの定義は `manipulator_BehaviorTreeController` の `manipulator_skill_msgs` にあるので、同じワークスペースに clone しておきます。

```bash
# BT から使うとき
git clone https://github.com/2026-robodesign-jubilant/manipulator_BehaviorTreeController.git ~/ros2/jubilant_ws/src/manipulator_BehaviorTreeController
cd ~/ros2/jubilant_ws && colcon build --packages-up-to ocr_skills && source install/setup.bash
read -rs ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY
ros2 run ocr_skills skill_server --ros-args -p image_topic:=/camera/camera/color/image_raw
```

`read_text` の信頼度は、Claude が「読めなかった箇所」（unclear）を返した数で決めます（0 個で 1.0、1 個ごとに 0.2 下がる）。紙が `wait_card_sec`（既定 5 秒）以内に止まって見えなければ abort します。どちらのアクションも取り消し（cancel）に応じます。

## Docker でまとめて動かす

```bash
cd ~/ros2/jubilant_ws/src/ocr
read -rs ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY
docker compose up --build
```

ほかの班のノードと通信できるように、`network_mode: host` と `ipc: host` を使い、`ROS_DOMAIN_ID` をそろえます。詳しくは [`ocr_recognizer/README.md`](ocr_recognizer/README.md) の「Docker で動かす」を見てください。

## ライセンス

[BSD 3-Clause](LICENSE)。音声を人に聞かせるときは「VOICEVOX:ずんだもん」のようにクレジットを表示してください。
