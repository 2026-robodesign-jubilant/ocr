# =============================================================================
# reader — 紙を読んで読み上げるための部品
#
# ocr_node（紙を置いたら自動で読む）と ocr_skills の skill_server（BT から呼ばれて読む）の
# 両方がここを使う。ROS には依存しないので、ROS なしのスクリプトからも呼べる。
#
#   find_card(gray)          … ArUco マーカー ID 1〜4 を探し、4 つそろえば角の位置を返す
#   StillDetector            … マーカーが「止まったまま STILL_SEC 秒」見えたかを判定する
#   rectify(img, card)       … 紙を真上から見た、読む向きの画像にする
#   read_document(client, …) … 補正した画像を Claude に送り、要点・全文・不明な点を受け取る
#   speech_text(reading)     … 読み上げる文章を作る
#   speak(text)              … VOICEVOX で読み上げる（途中で止められる）
# =============================================================================

import base64
import io
import os
import subprocess
import threading
import time
import wave

import cv2
import numpy as np
import requests
from pydantic import BaseModel

from ocr_recognizer.prompt import SYSTEM_PROMPT


# ---- 設定（数字を変えて調整するところ） ------------------------------------

# 紙（カード）の仕様。台紙 test_docs/card/corner0.pdf の下半分に書いてある数字
#   - A4 の上半分を切り取ったカード。印刷した向き（台紙の向き）で横 210 × 縦 148.5 mm
#   - 台紙の「右端」が読むときの「上」。読む向きでは A5 縦（148.5 × 210 mm）になる
#   - 台紙の向きで、左上 ID 1・右上 ID 2・右下 ID 3・左下 ID 4
SHEET_W, SHEET_H = 210, 148.5  # 台紙の向きでの紙の大きさ（mm）
MARKER_MM = 30                 # マーカーの黒い四角の一辺（mm）
EDGE_MM = 15.5                 # 紙の端から黒い四角までの距離（mm）。白い余白 7.5mm を含む
MARKER_IDS = [1, 2, 3, 4]      # 4 つそろったら紙があるとみなす
PX_PER_MM = 10                 # 補正後の画像の細かさ。1mm = 10px（254dpi 相当）

STILL_PX = 5        # 前の画像からこれ以下しか動いていなければ「止まっている」（px）
STILL_SEC = 1.0     # 止まった状態がこの秒数続いたら読む

MODEL = 'claude-opus-5-5'
# ベンチマークでは Haiku（'claude-haiku-5-5'）でも文字の読み取りは十分正確だった。
# 料金や速さを優先したくなったら、ここを変えて比べてみる。

# VOICEVOX の音声合成サーバーの場所。Docker では環境変数 VOICEVOX_URL で変えられる
VOICEVOX_URL = os.environ.get('VOICEVOX_URL', 'http://localhost:50021')
SPEAKER = 3          # 話者の番号。3 = ずんだもん（2 = 四国めたん、8 = 春日部つむぎ など）
SPEED = 1.2          # 話す速さ。1.0 が標準。要点（250 字くらい）が 1 分近くかかるので少し速める
# 作った音声を人に聞かせるときは「VOICEVOX:ずんだもん」のようにクレジットを表示する決まりがある

UNCLEAR_NOTE = ' なお、読み取れない部分がありました。原本で確認してください。'


# ---- Claude から受け取る形 --------------------------------------------------
# ocr_ai/2test.py と同じ。Claude はこの 4 つの欄を必ず埋めて返してくる。

class Reading(BaseModel):
    doc_type: str        # 文書の種類（請求書、お知らせ など）
    summary: str         # 要点の読み上げ文（30 秒くらい）
    full: str            # 全文の読み上げ文
    unclear: list[str]   # 読めなかった・判断できなかった箇所


# ---- 紙の上でのマーカーの位置 -------------------------------------------------

def marker_corners_mm():
    """マーカー ID ごとに、4 つの角の位置（台紙の向きで、紙の左上からの mm）を返す。
    角の順番は OpenCV と同じで、左上 → 右上 → 右下 → 左下。"""
    far_x = SHEET_W - EDGE_MM - MARKER_MM   # 右側のマーカーの左端
    far_y = SHEET_H - EDGE_MM - MARKER_MM   # 下側のマーカーの上端
    # 各マーカーの左上の角の位置
    tl = {1: (EDGE_MM, EDGE_MM), 2: (far_x, EDGE_MM), 3: (far_x, far_y), 4: (EDGE_MM, far_y)}
    s = MARKER_MM
    return {i: np.array([[x, y], [x + s, y], [x + s, y + s], [x, y + s]], np.float32)
            for i, (x, y) in tl.items()}


REF_MM = marker_corners_mm()
DICTIONARY = cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50)


# ---- 紙を見つける ------------------------------------------------------------------

def find_card(gray):
    """グレー画像から ID 1〜4 のマーカーを探す。
    4 つそろっていれば {ID: 4 角の位置（4×2）} を、そろっていなければ None を返す。"""
    corners, ids, _ = cv2.aruco.detectMarkers(gray, DICTIONARY)   # OpenCV 4.6 の書き方
    if ids is None:
        return None
    card = {}
    for c, i in zip(corners, ids.flatten()):
        if int(i) in MARKER_IDS:
            card[int(i)] = c.reshape(4, 2)
    if sorted(card) != MARKER_IDS:
        # 4 つそろっていない ＝ 紙が無い・外れた・アームが動いている
        return None
    return card


class StillDetector:
    """マーカーが「止まったまま STILL_SEC 秒」見えたかを判定する（安定判定）。"""

    def __init__(self, still_px=STILL_PX, still_sec=STILL_SEC):
        self.still_px = still_px
        self.still_sec = still_sec
        self.reset()

    def reset(self):
        self.prev = None          # 前の画像でのマーカーの角の位置（16 点）
        self.still_since = None   # 止まり始めた時刻

    def update(self, card, now=None):
        """find_card の結果を渡す。止まったまま still_sec 秒たっていれば True。"""
        now = time.monotonic() if now is None else now   # 経過時間を測る用の時計
        # ID の小さい順に並べると、前の画像と「同じマーカーの同じ角」どうしを比べられる
        pts = np.concatenate([card[i] for i in MARKER_IDS])   # 4 マーカー × 4 角 = 16 点
        if self.prev is not None and np.abs(pts - self.prev).max() > self.still_px:
            self.still_since = None                  # 動いた → 時計をリセット
        self.prev = pts
        if self.still_since is None:
            self.still_since = now                   # 止まり始めた時刻を覚える
        return now - self.still_since >= self.still_sec


# ---- 真上から見た平らな画像にする ---------------------------------------------------

def rectify(img, card):
    """紙を真上から見た、読む向き（A5 縦、1485 × 2100 px）の画像にする。"""
    src = np.concatenate([card[i] for i in MARKER_IDS])                 # 画像の上での角の位置
    dst = np.concatenate([REF_MM[i] * PX_PER_MM for i in MARKER_IDS])   # 補正後の画像での角の位置
    H, _ = cv2.findHomography(src, dst, cv2.RANSAC, 5.0)
    size = (int(SHEET_W * PX_PER_MM), int(SHEET_H * PX_PER_MM))   # まず台紙の向きで 2100 × 1485 px
    flat = cv2.warpPerspective(img, H, size, flags=cv2.INTER_CUBIC, borderValue=(255, 255, 255))
    # 台紙の右端が「上」なので、左に 90 度回して読む向き（A5 縦）にする
    return cv2.rotate(flat, cv2.ROTATE_90_COUNTERCLOCKWISE)


# ---- Claude に読んでもらう ---------------------------------------------------------

def read_document(client, warped):
    """補正した画像を Claude に送り、Reading を返す。Claude が断ったときは None を返す。
    失敗したときは anthropic の例外がそのまま上がるので、呼ぶ側で受け止める。"""
    # 画像を JPEG にして、文字列（base64）に変換する。API には文字列で送る決まり
    ok, jpg = cv2.imencode('.jpg', warped, [cv2.IMWRITE_JPEG_QUALITY, 90])
    image_data = base64.standard_b64encode(jpg.tobytes()).decode('utf-8')

    response = client.messages.parse(
        model=MODEL,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        messages=[{
            'role': 'user',
            'content': [
                {'type': 'image',
                 'source': {'type': 'base64', 'media_type': 'image/jpeg', 'data': image_data}},
                {'type': 'text', 'text': 'この文書を読み上げ用にしてください。'},
            ],
        }],
        output_format=Reading,   # 返事を Reading の形に固定する
    )
    # 安全上の理由で Claude が断ったときは、中身が空なので先に確認する
    if response.stop_reason == 'refusal':
        return None
    return response.parsed_output


def speech_text(reading):
    """読み上げる文章。聞く人は紙を見られないので、読めなかった所があったことだけは伝える。"""
    text = reading.summary
    if reading.unclear:
        text += UNCLEAR_NOTE
    return text


# ---- VOICEVOX で読み上げる -------------------------------------------------------

def synthesize(text):
    """text を VOICEVOX で音声（wav のバイト列）にする。"""
    # ① 文章から「読み方のデータ」（アクセント・長さなど）を作ってもらう
    query = requests.post(f'{VOICEVOX_URL}/audio_query',
                          params={'text': text, 'speaker': SPEAKER}, timeout=30)
    query.raise_for_status()                 # エラーの返事なら、ここで例外にする
    q = query.json()
    q['speedScale'] = SPEED                  # 読み方のデータの中の「速さ」を書き換える

    # ② 読み方のデータを渡して、音声（wav）を作ってもらう
    wav = requests.post(f'{VOICEVOX_URL}/synthesis',
                        params={'speaker': SPEAKER}, json=q, timeout=120)
    wav.raise_for_status()
    return wav.content


def wav_seconds(wav_bytes):
    """wav の長さ（秒）。"""
    with wave.open(io.BytesIO(wav_bytes)) as w:
        return w.getnframes() / w.getframerate()


def play(wav_bytes, should_stop=None, on_progress=None):
    """wav を aplay（Linux の音声再生コマンド）で鳴らす。ファイルには保存しない。
    should_stop() が True を返したら途中で止めて False を返す。最後まで鳴らしたら True。
    on_progress(0〜1) を渡すと、鳴らしている間に進み具合を知らせる。"""
    total = max(wav_seconds(wav_bytes), 0.1)
    # 止めたときの aplay のメッセージ（Interrupted system call）が出ないように、エラー出力は受け取っておく
    proc = subprocess.Popen(['aplay', '-q'], stdin=subprocess.PIPE, stderr=subprocess.PIPE)

    def feed():
        # aplay は鳴らしながら少しずつ読むので、書き込みは鳴り終わる直前まで終わらない。
        # 別のスレッドで書き、こちらは止める合図を見張る
        try:
            proc.stdin.write(wav_bytes)
            proc.stdin.close()
        except (BrokenPipeError, ValueError):   # 途中で止めたとき
            pass

    threading.Thread(target=feed, daemon=True).start()
    t0 = time.monotonic()
    while proc.poll() is None:
        if should_stop is not None and should_stop():
            proc.terminate()
            proc.wait()
            return False
        if on_progress is not None:
            on_progress(min((time.monotonic() - t0) / total, 1.0))
        time.sleep(0.1)
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, 'aplay', stderr=proc.stderr.read())
    return True


def speak(text, should_stop=None, on_progress=None):
    """text を VOICEVOX で音声にして、スピーカーで鳴らす。鳴り終わるまで待つ。
    should_stop / on_progress は play と同じ。止めたら False、最後まで鳴らしたら True。"""
    return play(synthesize(text), should_stop, on_progress)
