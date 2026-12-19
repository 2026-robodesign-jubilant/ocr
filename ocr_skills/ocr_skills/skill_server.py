# =============================================================================
# skill_server — チームの BT（manipulator_BehaviorTreeController）から呼ぶ OCR のスキル
#
# 木からは <RunSkill action_name="スキル名" resource=""/> で呼ぶ
# （アームを動かさないので resource は空にする。アームのスキルと並行して動ける）。
#
#   read_card   … いま見えている紙を読む。読めたら成功。読んだ文章はこのノードが覚えておく
#   speak_card  … 最後に read_card で読んだ文章を VOICEVOX で読み上げる
#   say_<名前>  … 決まった言葉を読み上げる（config/phrases.yaml。say_stamp_start など）
#
# RunSkill の goal は空なので、設定はパラメータで渡す。読んだ文章は BT を通らず、
# このノードの中で read_card から speak_card へ渡る（topic ocr/text にも流す）。
#
# スキルの決まり（manipulator_BehaviorTreeController の docs/usage.md）:
#   - run が True を返せば成功、False なら失敗。区切りごとに context.canceled() を確かめる
#   - ノードは MultiThreadedExecutor で回す（実行中にも取り消しを受け取るため）
#
# 読む処理は ocr_recognizer の reader.py（ocr_node と共通）。
# =============================================================================

import os
import threading
import time

import anthropic
import cv2
import rclpy
import yaml
from ament_index_python.packages import get_package_share_directory
from cv_bridge import CvBridge
from manipulator_bt_py import SkillServer
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import ExternalShutdownException, MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile
from sensor_msgs.msg import Image
from std_msgs.msg import String

from ocr_recognizer import reader
from ocr_recognizer.ocr_node import describe_error


def confidence_of(reading):
    """Claude は信頼度の数字を返さないので、読めなかった箇所（unclear）の数から決める。
    0 個なら 1.0、1 個ごとに 0.2 下げる。"""
    return max(0.0, 1.0 - 0.2 * len(reading.unclear))


def load_phrases(path):
    """決まった言葉のファイルを読み、{名前: 言葉} を返す。"""
    with open(path, encoding='utf-8') as f:
        phrases = (yaml.safe_load(f) or {}).get('phrases') or {}
    return {str(name): str(text) for name, text in phrases.items()}


class OcrSkillServer(Node):
    def __init__(self):
        super().__init__('ocr_skill_server')
        self.declare_parameter('image_topic', '/camera/camera/color/image_raw')
        # read_card が呼ばれてから、紙が止まって見えるまで待つ時間（秒）。過ぎたら失敗
        self.declare_parameter('wait_card_sec', 5.0)
        # 信頼度がこれより低いときは read_card を失敗にする（木の側で読み直せる）
        self.declare_parameter('min_confidence', 0.6)
        # 決まった言葉のファイル。空ならこのパッケージの config/phrases.yaml
        self.declare_parameter('phrases_file', '')
        self.bridge = CvBridge()

        self.client = anthropic.Anthropic()
        if not os.environ.get('ANTHROPIC_API_KEY'):
            self.get_logger().warn('ANTHROPIC_API_KEY が設定されていません。このままだと Claude を呼べません')

        self.lock = threading.Lock()
        self.latest = None        # 最新の画像（受け取った時刻, 画像）。read_card が呼ばれたときに使う
        self.text = ''            # 最後に読んだ文章。speak_card が読み上げる

        topic = self.get_parameter('image_topic').value
        self.create_subscription(Image, topic, self.on_image, 1, callback_group=ReentrantCallbackGroup())
        # あとから購読しても、最後に読んだ文章が届くようにする
        self.text_pub = self.create_publisher(
            String, 'ocr/text', QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))

        phrases_file = self.get_parameter('phrases_file').value or os.path.join(
            get_package_share_directory('ocr_skills'), 'config', 'phrases.yaml')
        phrases = load_phrases(phrases_file)

        # 読み上げは途中でやめられる（reader.speak が取り消しを見る）ので、stop でやることは無い
        self.skills = [
            SkillServer(self, 'read_card', self.read_card, lambda: None),
            SkillServer(self, 'speak_card', self.speak_card, lambda: None),
        ]
        for name, text in phrases.items():
            self.skills.append(SkillServer(
                self, f'say_{name}', lambda context, text=text: self.say(context, text), lambda: None))
        self.get_logger().info(f'画像は {topic}、決まった言葉は {phrases_file}')

    def on_image(self, msg):
        with self.lock:
            self.latest = (time.monotonic(), msg)

    # ---- read_card ------------------------------------------------------------
    def read_card(self, context):
        log = self.get_logger()
        # 前のカードの文章を捨てる（読めなかったときに speak_card が前のカードを読み上げないように）
        self.text = ''

        # --- 1. 紙が止まって見えるまで待つ ---
        context.feedback('紙が止まるのを待っている')
        still = reader.StillDetector()
        deadline = time.monotonic() + self.get_parameter('wait_card_sec').value
        last_stamp = None
        img = card = None
        while True:
            if context.canceled():
                return False
            if time.monotonic() > deadline:
                log.warn('紙が見つからない（ArUco の ID 1〜4 がそろって止まって見えない）')
                return False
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
        context.feedback('読んでいる')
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
            if context.canceled():
                # Claude への問い合わせは途中で止められないので、返事は捨てる
                return False
            time.sleep(0.1)

        if 'error' in box:
            log.error(describe_error(box['error']))
            return False
        reading = box['reading']
        if reading is None:
            log.warn('Claude が回答を断りました')
            return False

        text = reader.speech_text(reading)
        confidence = confidence_of(reading)
        log.info(f'読めた（{time.monotonic() - t0:.1f} 秒、{reading.doc_type}、信頼度 {confidence:.1f}）: '
                 f'{reading.summary}')
        if reading.unclear:
            log.info(f'不明な点: {reading.unclear}')
        min_confidence = self.get_parameter('min_confidence').value
        if confidence < min_confidence:
            log.warn(f'信頼度 {confidence:.1f} が min_confidence {min_confidence:.1f} より低いので、失敗にする')
            return False
        self.text = text
        self.text_pub.publish(String(data=text))
        return True

    # ---- speak_card / say_<名前> ----------------------------------------------
    def speak_card(self, context):
        if not self.text:
            self.get_logger().warn('読んだ文章が無い（read_card をまだ呼んでいないか、最後の read_card が失敗した）')
            return False
        return self.say(context, self.text)

    def say(self, context, text):
        self.get_logger().info(f'読み上げ: {text}')
        try:
            return reader.speak(
                text, context.canceled, lambda p: context.feedback(f'読み上げ中 {100 * p:.0f}%'))
        except Exception as e:
            self.get_logger().error(describe_error(e))
            return False


def main():
    rclpy.init()
    node = OcrSkillServer()
    # 実行中のスキルに取り消しを届けるため複数スレッドで回す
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
