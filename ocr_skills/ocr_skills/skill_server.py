# =============================================================================
# skill_server — BT（manipulator_BehaviorTreeController）から呼ぶ OCR のスキル
#
# アクション（定義は manipulator_skill_msgs）:
#   read_text（ReadText） … いま見えている紙を読み、読み上げる文章と信頼度を返す
#   speak（Speak）        … 渡された文章を VOICEVOX で読み上げる
#
# BT の決まり（manipulator_BehaviorTreeController の README）:
#   - 失敗したら abort する（BT は SUCCEEDED 以外をすべて失敗として扱う）
#   - 取り消し（cancel）に応じる。疲れたときの割り込みや Ctrl-C で、BT は動作中の goal を取り消す
#   - MultiThreadedExecutor と ReentrantCallbackGroup で、実行中にも取り消しを受け取れるようにする
#
# 読む処理は ocr_recognizer の reader.py（ocr_node と共通）。
# =============================================================================

import os
import threading
import time

import anthropic
import cv2
import rclpy
from cv_bridge import CvBridge
from manipulator_skill_msgs.action import ReadText, Speak
from rclpy.action import ActionServer, CancelResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import ExternalShutdownException, MultiThreadedExecutor
from rclpy.node import Node
from sensor_msgs.msg import Image

from ocr_recognizer import reader
from ocr_recognizer.ocr_node import describe_error


def confidence_of(reading):
    """Claude は信頼度の数字を返さないので、読めなかった箇所（unclear）の数から決める。
    0 個なら 1.0、1 個ごとに 0.2 下げる（BT の木は 0.6 未満なら読み直す）。"""
    return max(0.0, 1.0 - 0.2 * len(reading.unclear))


class OcrSkillServer(Node):
    def __init__(self):
        super().__init__('ocr_skill_server')
        self.declare_parameter('image_topic', '/camera/camera/color/image_raw')
        # read_text が呼ばれてから、紙が止まって見えるまで待つ時間（秒）。過ぎたら abort
        self.declare_parameter('wait_card_sec', 5.0)
        self.bridge = CvBridge()

        self.client = anthropic.Anthropic()
        if not os.environ.get('ANTHROPIC_API_KEY'):
            self.get_logger().warn('ANTHROPIC_API_KEY が設定されていません。このままだと Claude を呼べません')

        # 最新の画像だけを覚えておく（read_text が呼ばれたときに使う）
        self.lock = threading.Lock()
        self.latest = None        # (受け取った時刻, 画像)

        group = ReentrantCallbackGroup()
        topic = self.get_parameter('image_topic').value
        self.create_subscription(Image, topic, self.on_image, 1, callback_group=group)
        self.servers = [
            ActionServer(self, ReadText, 'read_text', self.on_read_text,
                         cancel_callback=lambda _: CancelResponse.ACCEPT, callback_group=group),
            ActionServer(self, Speak, 'speak', self.on_speak,
                         cancel_callback=lambda _: CancelResponse.ACCEPT, callback_group=group),
        ]
        self.get_logger().info(f'read_text と speak を待っています（画像: {topic}）')

    def on_image(self, msg):
        with self.lock:
            self.latest = (time.monotonic(), msg)

    # ---- read_text ------------------------------------------------------------
    def on_read_text(self, goal_handle):
        result = ReadText.Result()

        def feedback(state):
            fb = ReadText.Feedback()
            fb.state = state
            goal_handle.publish_feedback(fb)

        # --- 1. 紙が止まって見えるまで待つ ---
        feedback('waiting_for_card')
        still = reader.StillDetector()
        deadline = time.monotonic() + self.get_parameter('wait_card_sec').value
        last_stamp = None
        img = card = None
        while True:
            if goal_handle.is_cancel_requested:
                goal_handle.canceled()
                return result
            if time.monotonic() > deadline:
                self.get_logger().warn('紙が見つからない（ArUco の ID 1〜4 がそろって止まって見えない）')
                goal_handle.abort()
                return result
            with self.lock:
                latest = self.latest
            if latest is None or latest[0] == last_stamp:
                time.sleep(0.03)                 # 新しい画像を待つ
                continue
            last_stamp = latest[0]
            img = self.bridge.imgmsg_to_cv2(latest[1], 'bgr8')
            card = reader.find_card(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
            if card is None:
                still.reset()
                continue
            if still.update(card):
                break

        # --- 2. 補正して Claude に読んでもらう（別スレッドで。待つ間も取り消しを見る） ---
        feedback('reading')
        warped = reader.rectify(img, card)
        box = {}

        def work():
            try:
                box['reading'] = reader.read_document(self.client, warped)
            except Exception as e:
                box['error'] = e

        t0 = time.monotonic()
        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        while worker.is_alive():
            if goal_handle.is_cancel_requested:
                # Claude への問い合わせは途中で止められないので、返事は捨てる
                goal_handle.canceled()
                return result
            time.sleep(0.1)

        if 'error' in box:
            self.get_logger().error(describe_error(box['error']))
            goal_handle.abort()
            return result
        reading = box['reading']
        if reading is None:
            self.get_logger().warn('Claude が回答を断りました')
            goal_handle.abort()
            return result

        result.text = reader.speech_text(reading)
        result.confidence = confidence_of(reading)
        self.get_logger().info(
            f'読めた（{time.monotonic() - t0:.1f} 秒、{reading.doc_type}、信頼度 {result.confidence:.1f}）: '
            f'{reading.summary}')
        if reading.unclear:
            self.get_logger().info(f'不明な点: {reading.unclear}')
        goal_handle.succeed()
        return result

    # ---- speak ----------------------------------------------------------------
    def on_speak(self, goal_handle):
        text = goal_handle.request.text
        self.get_logger().info(f'読み上げ: {text}')

        def progress(p):
            fb = Speak.Feedback()
            fb.progress = float(p)
            goal_handle.publish_feedback(fb)

        try:
            finished = reader.speak(text, lambda: goal_handle.is_cancel_requested, progress)
        except Exception as e:
            self.get_logger().error(describe_error(e))
            goal_handle.abort()
            return Speak.Result()
        if not finished:
            goal_handle.canceled()
            return Speak.Result()
        goal_handle.succeed()
        return Speak.Result()


def main():
    rclpy.init()
    node = OcrSkillServer()
    # 実行中のアクションに取り消し要求を届けるため複数スレッドで回す
    executor = MultiThreadedExecutor()
    executor.add_node(node)
    try:
        executor.spin()
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == '__main__':
    main()
