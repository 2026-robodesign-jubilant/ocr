# =============================================================================
# ocr_node — カメラ画像から紙を見つけて、Claude で日本語にし、VOICEVOX で読み上げるノード
#
# 紙を置けば自動で読む。単体で使うときはこちら。
# BT（manipulator_BehaviorTreeController）から「読んで」「話して」と呼ぶときは、
# 隣のパッケージ ocr_skills の skill_server を使う。読む処理（reader.py）は共通。
#
# 流れ（画像が届くたびに on_image が呼ばれる）:
#   1. ArUco マーカー（ID 1〜4）を 4 つ探す
#   2. マーカーが「止まったまま 1 秒」見えたら、その紙を読むと決める（安定判定）
#   3. 紙を真上から見た形に補正し、読む向きに 90 度回す
#   4. 補正した画像を Claude に送り、要点・全文・不明な点を受け取る
#   5. 要点を VOICEVOX で音声にしてスピーカーで鳴らし、/ocr/done に「読み終わった」を出す
#      （4 と 5 は時間がかかるので、別のスレッドで動かす）
#
# 動かす前に:
#   source .venv/bin/activate                        # anthropic が入った仮想環境
#   read -rs ANTHROPIC_API_KEY && export ANTHROPIC_API_KEY
#   VOICEVOX のアプリを起動しておく（開いている間だけ音声合成のサーバーが動く）
# =============================================================================

# ros2 package
import rclpy
from rclpy.node import Node
from sensor_msgs.msg import Image
from std_msgs.msg import String
from cv_bridge import CvBridge

import os
import subprocess
import threading
import time

import anthropic
import cv2
import requests

from ocr_recognizer import reader


class OcrNode(Node):
    def __init__(self):
        super().__init__('ocr_node')
        self.declare_parameter('image_topic', '/camera/camera/color/image_raw')
        self.bridge = CvBridge()

        # Claude の窓口。API キーは環境変数 ANTHROPIC_API_KEY から自動で読まれる
        self.client = anthropic.Anthropic()
        if not os.environ.get('ANTHROPIC_API_KEY'):
            self.get_logger().warn('ANTHROPIC_API_KEY が設定されていません。このままだと Claude を呼べません')

        self.still = reader.StillDetector()   # 安定判定
        self.done = False         # この紙はもう読んだか
        self.busy = False         # いま Claude に問い合わせ中・読み上げ中か

        # 読み終わったことを知らせるトピック。中身は読み上げた要点（失敗したときは空の文字列）
        # アーム班はこれを受け取ったら、次の動きに進める
        self.done_pub = self.create_publisher(String, '/ocr/done', 10)

        topic = self.get_parameter('image_topic').value
        self.create_subscription(Image, topic, self.on_image, 10)
        self.get_logger().info(f'画像を待っています（{topic}）')

    # 画像が届くたびに呼ばれる ------------------------------------------------
    def on_image(self, msg):
        # Claude に問い合わせ中・読み上げ中は、何もしないですぐ戻る
        if self.busy:
            return

        img = self.bridge.imgmsg_to_cv2(msg, 'bgr8')

        # --- 1. マーカーを探す ---
        card = reader.find_card(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
        if card is None:
            # 4 つそろっていない ＝ 紙が無い・外れた・アームが動いている
            # → 記録を全部リセットして、次の紙を読めるようにする
            self.still.reset()
            self.done = False
            return

        # この紙はもう読んだので、紙が外れるまで何もしない
        if self.done:
            return

        # --- 2. 安定判定 ---
        if not self.still.update(card):
            return                                       # まだ 1 秒たっていない

        # ここまで来たら「止まったまま 1 秒」→ この紙を読む
        self.done = True

        # --- 3. 真上から見た平らな画像にする ---
        warped = reader.rectify(img, card)
        cv2.imwrite('/tmp/rectified.png', warped)        # 確認用に保存
        self.get_logger().info('紙を見つけました → /tmp/rectified.png。Claude に送ります')

        # --- 4. Claude に送る（別スレッドで） ---
        # Claude の返事には数十秒かかる。ここで待つと、その間 on_image が止まってしまうので、
        # 「別の作業員（スレッド）」に任せて、on_image はすぐ終わらせる。
        self.busy = True
        threading.Thread(target=self.read_with_claude, args=(warped,), daemon=True).start()

    # 別スレッドで動く：Claude に画像を送って結果を受け取り、読み上げる -------------
    def read_with_claude(self, warped):
        summary = ''   # 読み上げた要点。途中で失敗したら空のまま /ocr/done に出す
        try:
            t0 = time.monotonic()
            reading = reader.read_document(self.client, warped)
            dt = time.monotonic() - t0
            if reading is None:
                self.get_logger().warn('Claude が回答を断りました')
                return

            self.get_logger().info(f'Claude の返事（{dt:.1f} 秒）')
            self.get_logger().info(f'種類: {reading.doc_type}')
            self.get_logger().info(f'要点: {reading.summary}')
            self.get_logger().info(f'不明な点: {reading.unclear}')

            # --- 5. VOICEVOX で読み上げる ---
            self.get_logger().info('読み上げます')
            reader.speak(reader.speech_text(reading))
            summary = reading.summary
            self.get_logger().info('読み上げ終わり')

        except Exception as e:
            self.get_logger().error(describe_error(e))
        finally:
            # 成功しても失敗しても、最後に必ず「読み終わった」を知らせて、「処理中」を解除する
            # （失敗したときに知らせないと、アームがずっと待ち続けてしまう）
            self.done_pub.publish(String(data=summary))
            self.busy = False


def describe_error(e):
    """Claude・VOICEVOX・音声再生で起きたエラーを、何をすればよいか分かる文にする。"""
    if isinstance(e, anthropic.AuthenticationError):
        return 'API キーが違うか、設定されていません（ANTHROPIC_API_KEY）'
    if isinstance(e, anthropic.RateLimitError):
        return 'API の回数制限に当たりました。少し待ってから紙を置き直してください'
    if isinstance(e, anthropic.APITimeoutError):
        return 'Claude の返事が時間内に来ませんでした（タイムアウト）'
    if isinstance(e, anthropic.APIConnectionError):
        # e.__cause__ に、つながらなかった本当の理由（名前解決の失敗、接続の切断など）が入っている
        return f'Claude につながりません（ネット接続を確認）: {e.__cause__!r}'
    if isinstance(e, anthropic.APIStatusError):
        return f'Claude からエラー {e.status_code}: {e.message}'
    if isinstance(e, requests.exceptions.ConnectionError):
        return 'VOICEVOX につながりません（VOICEVOX のアプリを起動してください）'
    if isinstance(e, requests.exceptions.RequestException):
        return f'VOICEVOX からエラー: {e}'
    if isinstance(e, subprocess.CalledProcessError):
        return '音声を鳴らせませんでした（aplay が失敗。スピーカーの設定を確認）'
    # 上のどれにも当てはまらないエラー（キー未設定のときもここに来る）
    return f'うまくいきませんでした: {e}'


def main():
    rclpy.init()
    node = OcrNode()
    rclpy.spin(node)
    rclpy.shutdown()


if __name__ == '__main__':
    main()
