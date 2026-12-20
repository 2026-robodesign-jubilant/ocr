# ocr

ロボット設計製作論 2026 チーム Jubilant の OCR 班のリポジトリです。
四隅に ArUco マーカーを印刷した紙をカメラで見つけ、真上から見た画像に補正して Claude で日本語の要点にし、VOICEVOX で読み上げます。

- 読む文書は英語、読み上げは日本語です。聞いて分かるように、日付・金額・記号は声に出す言葉に直します（金額なら「243 ドル 80 セント」）
- カメラは `sensor_msgs/Image` を出すものなら何でも使えます（RealSense D435 のカラー、USB カメラ、Web カメラ）。トピック名は `image_topic` で渡します
- 読み取りに Claude を使うと決めるまでに、OSS の OCR 5 種類と、Claude・Gemini のモデルを比べました。結果は [`ocr_recognizer/benchmark/RESULTS.md`](ocr_recognizer/benchmark/RESULTS.md) にあります

## いまの状態（2026-12-20）

| できること | 確かめた範囲 |
|---|---|
| 紙を見つけて補正 → Claude で読む → VOICEVOX で読み上げる（`ocr_node`） | 机の上に斜めに置いた紙の合成画像で、読み上げまで通る（2026-11-02。約 13 秒で読み、数字は全部正解） |
| チームの BT から呼ぶスキル（`read_card`・`speak_card`・`say_<名前>`） | 本物の Claude と VOICEVOX で、チームの `bt_executor` から呼んで確認（2026-12-14。カメラは画像を流す代役）。2026-12-19 に main に入り、チームの木（[robodesign2026_jubilant](https://github.com/2026-robodesign-jubilant/robodesign2026_jubilant) の `full_flow.xml`）が使っている |
| 腕の先の D435 で撮った画像を読む | 2026-12-19 の時点で、実機ではまだ確かめていません。机上の見積もりでは、紙から約 27 cm の高さなら 1280x720 のカラーで読めます（640x480 では小さい文字がつぶれて読めない） |

## 中身

| フォルダ | 内容 |
|---|---|
| [`ocr_recognizer`](ocr_recognizer) | ROS 2 パッケージ（`ocr_node`）。カメラ画像 → ArUco 補正 → Claude → VOICEVOX → `/ocr/done`。OCR エンジンの比較結果（`benchmark/`）とテスト用の紙（`test_docs/`）もここ |
| [`ocr_skills`](ocr_skills) | `ocr_recognizer` の読む・読み上げる処理を、チームの BT（[manipulator_BehaviorTreeController](https://github.com/2026-robodesign-jubilant/manipulator_BehaviorTreeController)）から呼べるスキル `read_card`・`speak_card`・`say_<名前>` にしたもの |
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
- **チームの BT から使う**：`ocr_skills` の `skill_server` を起動します。BT の木からは `<RunSkill action_name="スキル名" resource=""/>` で呼びます（アームを動かさないので `resource` は空にします）。スキルの土台（`manipulator_bt_py` の `SkillServer`）は `manipulator_BehaviorTreeController` にあるので、同じワークスペースに clone しておきます。

| スキル名 | やること | 主なパラメータ |
|---|---|---|
| `read_card` | いま見えている紙を読む。読めたら成功し、文章をこのノードが覚える（topic `ocr/text` にも流す）。紙が止まって見えない・Claude が失敗した・信頼度が低いときは失敗 | `image_topic`、`wait_card_sec`（5.0）、`min_confidence`（0.6） |
| `speak_card` | 最後に `read_card` で読んだ文章を VOICEVOX で読み上げる。まだ何も読んでいない、または最後の `read_card` が失敗したときは失敗（前のカードの文章は読み上げない） | ― |
| `say_<名前>` | 決まった言葉を読み上げる。[`ocr_skills/config/phrases.yaml`](ocr_skills/config/phrases.yaml) の名前ごとにスキルができる（`say_stamp_start`「はんこを押します」・`say_stamp_done`「押しました」・`say_no_field`「押す場所が見つかりませんでした」・`say_lost`「あれ、どこだっけ」） | `phrases_file`（別のファイルを使うとき） |

**`ocr_node` と `skill_server` は同時に起動しないでください。** どちらも同じ紙を読むので、同じ紙を 2 回読み、Claude の料金も 2 回かかります。

BT のスキルは引数を受け取れない（`RunSkill` の goal は空）ので、読んだ文章は BT を通らず、このノードの中で `read_card` から `speak_card` へ渡ります。設定はパラメータで渡します。

```bash
# BT から使うとき
git clone https://github.com/2026-robodesign-jubilant/manipulator_BehaviorTreeController.git ~/ros2/jubilant_ws/src/manipulator_BehaviorTreeController
cd ~/ros2/jubilant_ws && colcon build --packages-up-to ocr_skills && source install/setup.bash
read -rs ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY
ros2 run ocr_skills skill_server --ros-args -p image_topic:=/camera/color/image_raw

# スキルを 1 つだけ試す（Ctrl-C で取り消せる）
ros2 action send_goal /read_card manipulator_bt_msgs/action/RunSkill "{}" --feedback
ros2 action send_goal /speak_card manipulator_bt_msgs/action/RunSkill "{}" --feedback
```

`read_card` の信頼度は、Claude が「読めなかった箇所」（unclear）を返した数で決めます（0 個で 1.0、1 個ごとに 0.2 下がる）。どのスキルも取り消し（cancel）に応じます（読み上げは途中で止まります）。

2026-12-14 に、本物の Claude と VOICEVOX で、チームの `bt_executor` から呼んで確認しました（カメラは「カードを真上から撮った画像」を流す代役）：`read_card`（約 8 秒、信頼度 1.0）→ `speak_card`（約 40 秒）→ `say_stamp_start` などが順に成功する、読み上げの途中で BT を止めると取り消される、API キーが間違っているときは `read_card` が失敗する、実行中に同じスキルをもう 1 回呼ぶと断る。

## Docker でまとめて動かす

```bash
cd ~/ros2/jubilant_ws/src/ocr
read -rs ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY
docker compose up --build
```

ほかの班のノードと通信できるように、`network_mode: host` と `ipc: host` を使い、`ROS_DOMAIN_ID` をそろえます。詳しくは [`ocr_recognizer/README.md`](ocr_recognizer/README.md) の「Docker で動かす」を見てください。

## ライセンス

[BSD 3-Clause](LICENSE)。音声を人に聞かせるときは「VOICEVOX:ずんだもん」のようにクレジットを表示してください。
