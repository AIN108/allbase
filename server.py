from flask import Flask, render_template, request, jsonify, url_for, send_file, abort
import cv2
import numpy as np
import base64
import time
import os
import functools
import hmac
from collections import deque
from threading import Lock
import datetime
import socket

import pandas as pd

app = Flask(__name__)

# 모듈별 Excel 로그 버퍼의 최대 행 수. 넘으면 오래된 행부터 버린다 (행당 약 250B → 100,000행 약 24MB).
# ALLBASE_MAX_LOG_ROWS=0 이면 기존처럼 무제한으로 쌓는다.
MAX_LOG_ROWS = int(os.getenv("ALLBASE_MAX_LOG_ROWS", "100000")) or None

# 선택형 API 토큰. 설정하면 클라이언트 데이터 수신 API는 X-Allbase-Token 헤더(또는 Authorization: Bearer)가
# 일치해야 받는다. 설정하지 않으면(기본) 기존 클라이언트와 같이 인증 없이 받는다.
API_TOKEN = os.getenv("ALLBASE_API_TOKEN") or None

# 요청 본문 최대 크기(MB). 프레임 업로드(JPEG 여러 장)를 막지 않도록 넉넉하게 두고, 넘으면 413으로 거부한다.
# ALLBASE_MAX_UPLOAD_MB=0 이면 기존처럼 제한하지 않는다.
MAX_UPLOAD_MB = max(0.0, float(os.getenv("ALLBASE_MAX_UPLOAD_MB", "32")))
app.config["MAX_CONTENT_LENGTH"] = int(MAX_UPLOAD_MB * 1024 * 1024) or None


@app.before_request
def reject_oversized_request():
    # Content-Length로 미리 거부한다. (라우트 안의 except Exception이 413을 400으로 바꾸지 않도록)
    limit = app.config["MAX_CONTENT_LENGTH"]
    if limit is not None and request.content_length is not None and request.content_length > limit:
        abort(413)


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"status": "error",
                    "message": f"요청이 너무 큽니다 (최대 {MAX_UPLOAD_MB:g}MB, ALLBASE_MAX_UPLOAD_MB로 변경)"}), 413


def require_api_token(view):
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if API_TOKEN is not None:
            supplied = request.headers.get("X-Allbase-Token", "")
            auth = request.headers.get("Authorization", "")
            if not supplied and auth.startswith("Bearer "):
                supplied = auth[len("Bearer "):]
            if not hmac.compare_digest(supplied.encode(), API_TOKEN.encode()):
                return jsonify({"status": "error", "message": "API 토큰이 없거나 올바르지 않습니다"}), 401
        return view(*args, **kwargs)

    return wrapper


class SharedState:
    def __init__(self):
        self.current_frame1 = None
        self.current_frame2 = None
        self.current_frame = None  # OneCam Advanced 프레임 저장
        self.cpp_frame = None
        self.rpi_frame = None  # 라즈베리 파이 프레임 저장
        self.monitor_image = None  # 모니터링 프로그램 이미지 저장
        self.monitor_label = ""
        self.monitor_percentage = 0.0
        self.monitor_timestamp = ""
        self.face_count = 0
        self.cumulative_face_count = 0  # 누적된 Face Count 저장
        self.body_count = 0  # 바디 카운트
        self.cumulative_body_count = 0  # 누적된 Body Count 저장
        self.video_play_time = 0
        self.cumulative_video_play_time = 0  # 누적된 Video Play Time 저장
        self.cpp_object_count = 0
        self.cpp_percentage = 0
        self.cpp_cumulative_count = 0
        self.excel_data_onecam = deque(maxlen=MAX_LOG_ROWS)
        self.excel_data_cpp = deque(maxlen=MAX_LOG_ROWS)
        self.excel_data_rpi = deque(maxlen=MAX_LOG_ROWS)
        self.excel_data_monitor = deque(maxlen=MAX_LOG_ROWS)
        self.excel_data_onecam_advance = deque(maxlen=MAX_LOG_ROWS)  # OneCam Advanced 로그 데이터 추가
        self.video_start_time = None
        self.video_playing = False  # 비디오 재생 상태 저장
        self.start_time = time.time()
        self.last_data_update = time.time()  # 마지막 데이터 업데이트 시간
        self.lock = Lock()
        # 위의 face_count·cumulative_face_count·video_* 값은 OneCam 전용이다.
        # Raspberry Pi 카메라와 OneCam Advanced는 서로 섞이지 않도록 별도 값을 쓴다.
        self.rpi_face_count = 0
        self.rpi_cumulative_face_count = 0
        self.advance_face_count = 0
        self.advance_cumulative_face_count = 0
        self.advance_video_start_time = None
        self.advance_video_play_time = 0
        self.advance_cumulative_video_play_time = 0


state = SharedState()

# 소켓 경로 설정
SOCKET_PATH = '/tmp/led_control_socket'


# 페이지 종료 시 로그 저장
@app.route('/log_page_exit', methods=['GET'])
def log_page_exit():
    page = request.args.get('page', 'unknown')

    with state.lock:
        if page == 'onecam':
            state.excel_data_onecam.append({
                'Event': 'Page Exit',
                'Face Count': state.face_count,
                'Video Play Time': state.video_play_time
            })
        elif page == 'object_detector':
            state.excel_data_cpp.append({
                'Event': 'Page Exit',
                'Object Count': state.cpp_object_count,
                'Percentage': state.cpp_percentage
            })
        elif page == 'rpi_cam':
            state.excel_data_rpi.append({
                'Event': 'Page Exit',
                'Face Count': state.rpi_face_count,
                'Body Count': state.body_count
            })
        elif page == 'onecam_advance':
            state.excel_data_onecam_advance.append({
                'Event': 'Page Exit',
                'Face Count': state.advance_face_count,
                'Video Playing': state.video_playing,
                'Video Play Time': state.advance_video_play_time
            })

    return jsonify({'status': 'success'})


# /control_led 엔드포인트 추가
@app.route('/control_led', methods=['POST'])
def control_led():
    try:
        percentage = int(request.form.get('percentage', ''))
        duration = int(request.form.get('time', ''))
    except ValueError:
        return jsonify({'status': 'failure', 'message': 'percentage와 time은 정수여야 합니다'}), 400
    if not 0 <= percentage <= 100 or duration <= 0:
        return jsonify({'status': 'failure', 'message': 'percentage는 0~100, time은 1 이상이어야 합니다'}), 400

    # C++ 프로그램에 명령 전송
    try:
        send_command_to_cpp(percentage, duration)
        return jsonify({'status': 'success'})
    except Exception as e:
        print(f"Error sending command to C++ program: {e}")
        return jsonify({'status': 'failure', 'message': str(e)}), 500


# C++ 프로그램에 명령을 보내는 함수 추가
def send_command_to_cpp(percentage, duration):
    # Unix 도메인 소켓을 사용하여 통신
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.connect(SOCKET_PATH)
        # 명령을 문자열로 전송 (예: "20 10")
        command = f"{percentage} {duration}"
        client.sendall(command.encode('utf-8'))
    except Exception as e:
        raise e
    finally:
        client.close()


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/onecam')
def onecam():
    return render_template('onecam.html')


@app.route('/object_detector')
def object_detector():
    return render_template('object_detector.html')


@app.route('/rpi_cam')
def rpi_cam():
    return render_template('rpi_cam.html')


@app.route('/sound')
def sound():
    return render_template('sound.html')  # 새로운 모니터링 페이지


@app.route('/onecam_advance')
def onecam_advance():
    return render_template('onecam_advance.html')


def decode_image(data):
    """JPEG 등 인코딩된 이미지 바이트를 BGR 배열로 바꾼다. 비어 있거나 디코딩할 수 없으면 None."""
    if not data:
        return None  # 빈 버퍼는 cv2.imdecode가 None 대신 예외(OpenCV 내부 문구)를 낸다
    try:
        return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
    except cv2.error:
        return None


def decode_error(*fields):
    return jsonify({"status": "error", "message": f"이미지를 디코딩할 수 없습니다: {list(fields)}"}), 400


# OneCam 프레임 업데이트 및 처리
@app.route('/update_frame', methods=['POST'])
@require_api_token
def update_frame():
    try:
        file1 = request.files['frame1']
        file2 = request.files['frame2']
        # 폼 값 파싱·검증을 먼저 끝낸다. 실패하면 프레임을 포함해 아무 상태도 바꾸지 않는다.
        face_count = int(request.form['face_count'])
        video_playing = request.form['video_playing'] == 'True'
        frame1 = decode_image(file1.read())
        frame2 = decode_image(file2.read())
        if frame1 is None or frame2 is None:
            # 깨진 이미지를 저장하면 /get_frame 인코딩이 실패하므로 받지 않는다 (기존 프레임 유지).
            return decode_error(*[name for name, frame in (("frame1", frame1), ("frame2", frame2)) if frame is None])

        with state.lock:
            state.current_frame1 = frame1
            state.current_frame2 = frame2
            state.face_count = face_count

            # 누적된 Face Count와 Video Play Time 업데이트
            state.cumulative_face_count += state.face_count

            current_time = time.time()
            if video_playing and state.video_start_time is None:
                state.video_start_time = current_time
            elif not video_playing and state.video_start_time is not None:
                elapsed = current_time - state.video_start_time
                state.video_play_time += elapsed
                state.cumulative_video_play_time += elapsed
                state.video_start_time = None

            # 로그 데이터 추가
            state.excel_data_onecam.append({
                'Face Count': state.face_count,
                'Cumulative Face Count': state.cumulative_face_count,
                'Video Play Time': state.video_play_time,
                'Cumulative Video Play Time': state.cumulative_video_play_time
            })

            state.last_data_update = current_time

        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# Object Detector 프레임 업데이트 및 처리
@app.route('/update_cpp_frame', methods=['POST'])
@require_api_token
def update_cpp_frame():
    try:
        file = request.files['image']

        object_count = int(request.form['objectCount'])
        percentage = float(request.form['percentage'])

        frame = decode_image(file.read())
        if frame is None:
            # 깨진 이미지는 받지 않는다 (기존 프레임·카운트·로그 유지).
            return decode_error('image')

        with state.lock:
            state.cpp_frame = frame
            state.cpp_object_count = object_count
            state.cpp_percentage = percentage
            state.cpp_cumulative_count += object_count

            # 로그 데이터를 추가
            state.excel_data_cpp.append({
                'Object Count': object_count,
                'Percentage': percentage,
                'Cumulative Count': state.cpp_cumulative_count
            })

            state.last_data_update = time.time()

        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# Object Detector 누적 카운트 가져오기
@app.route('/get_cpp_cumulative_count')
def get_cpp_cumulative_count():
    with state.lock:
        return jsonify({
            "status": "success",
            "cumulative_count": state.cpp_cumulative_count
        })


# 라즈베리 파이 카메라 프레임 업데이트 및 처리
@app.route('/update_rpi_frame', methods=['POST'])
@require_api_token
def update_rpi_frame():
    try:
        file = request.files['frame']

        face_count = int(request.form['face_count'])
        body_count = int(request.form['body_count'])  # 바디 카운트 추가

        frame = decode_image(file.read())
        if frame is None:
            # 깨진 이미지는 받지 않는다 (기존 프레임·카운트·로그 유지).
            return decode_error('frame')

        with state.lock:
            state.rpi_frame = frame
            state.rpi_face_count = face_count
            state.body_count = body_count

            # 누적된 Face Count와 Body Count 업데이트
            state.rpi_cumulative_face_count += face_count
            state.cumulative_body_count += body_count

            # 로그 데이터 추가
            state.excel_data_rpi.append({
                'Face Count': face_count,
                'Body Count': body_count,
                'Cumulative Face Count': state.rpi_cumulative_face_count,
                'Cumulative Body Count': state.cumulative_body_count
            })

            state.last_data_update = time.time()

        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


# 모니터링 프로그램 데이터 업데이트 엔드포인트
# 모니터링 프로그램 데이터 업데이트 엔드포인트 (개선 버전)
@app.route('/monitor_update', methods=['POST'])
@require_api_token
def monitor_update():
    try:
        data = request.get_json()
        label = data.get('label', '')
        percentage = float(data.get('percentage', 0.0))
        image_data = data.get('image_data', '')

        # 이미지 데이터가 유효한지 확인
        if not image_data:
            # 이미지 데이터가 없으면 기본 이미지 또는 이전 이미지 유지
            with state.lock:
                state.monitor_label = label
                state.monitor_percentage = percentage
                # 로그 데이터 추가
                state.excel_data_monitor.append({
                    'Label': label,
                    'Percentage': percentage,
                    'Has Image': False
                })
                state.last_data_update = time.time()

            print(f"이미지 데이터 없음: {label}, {percentage}%")
            return jsonify({"status": "success", "message": "No image data"})

        try:
            # 이미지 디코딩 시도
            image_bytes = base64.b64decode(image_data)
            npimg = np.frombuffer(image_bytes, np.uint8)
            image = cv2.imdecode(npimg, cv2.IMREAD_COLOR)

            # 이미지 디코딩 실패 확인
            if image is None:
                print(f"이미지 디코딩 실패: 유효하지 않은 이미지 데이터")
                return jsonify({"status": "error", "message": "Invalid image data"}), 400

            with state.lock:
                state.monitor_image = image
                state.monitor_label = label
                state.monitor_percentage = percentage
                # 로그 데이터 추가
                state.excel_data_monitor.append({
                    'Label': label,
                    'Percentage': percentage,
                    'Has Image': True
                })
                state.last_data_update = time.time()

            return jsonify({"status": "success"})
        except Exception as e:
            print(f"이미지 처리 오류: {e}")
            return jsonify({"status": "error", "message": f"Image processing error: {str(e)}"}), 400

    except Exception as e:
        print(f"모니터링 업데이트 오류: {e}")
        return jsonify({"status": "error", "message": str(e)}), 400


# OneCam Advanced 프레임 업데이트
@app.route('/update_onecam_advance_frame', methods=['POST'])
@require_api_token
def update_onecam_advance_frame():
    try:
        data = request.get_json()
        face_count = int(data.get('face_count', 0))
        video_playing = data.get('video_playing') == 'True'
        frame_data = data.get('frame_data')

        frame = None
        if frame_data:
            # 프레임을 보냈는데 디코딩할 수 없으면 받지 않는다 (프레임·카운트·누적값·로그 유지).
            # 프레임 없이 카운트만 보내는 요청은 기존처럼 처리한다.
            try:
                frame = decode_image(base64.b64decode(frame_data))
            except (TypeError, ValueError):  # 잘못된 base64(binascii.Error는 ValueError의 하위 클래스) 또는 문자열이 아님
                frame = None
            if frame is None:
                return decode_error('frame_data')

        with state.lock:
            state.advance_face_count = face_count
            state.video_playing = video_playing
            if frame is not None:
                state.current_frame = frame

            current_time = time.time()
            # 누적된 Face Count와 Video Play Time 업데이트
            state.advance_cumulative_face_count += face_count

            if video_playing and state.advance_video_start_time is None:
                state.advance_video_start_time = current_time
            elif not video_playing and state.advance_video_start_time is not None:
                elapsed = current_time - state.advance_video_start_time
                state.advance_video_play_time += elapsed
                state.advance_cumulative_video_play_time += elapsed
                state.advance_video_start_time = None

            # 로그 데이터 추가
            state.excel_data_onecam_advance.append({
                'Face Count': face_count,
                'Cumulative Face Count': state.advance_cumulative_face_count,
                'Video Playing': video_playing,
                'Video Play Time': state.advance_video_play_time,
                'Cumulative Video Play Time': state.advance_cumulative_video_play_time
            })

            state.last_data_update = current_time

        return jsonify({"status": "success"})
    except Exception as e:
        return jsonify({"status": "error", "message": str(e)}), 400


_encoded_frames = {}  # key -> (프레임 배열, base64 JPEG). state.lock 안에서만 읽고 쓴다.


def encode_frame_base64(key, frame):
    """프레임을 base64 JPEG로 인코딩한다. 같은 프레임 객체면 이전 결과를 재사용한다.

    대시보드는 100ms마다 조회하지만 프레임은 업로드될 때만 새 객체로 바뀌므로,
    같은 프레임을 반복 인코딩하지 않는다 (1280×720 기준 인코딩 1회 약 2.8ms).
    """
    cached = _encoded_frames.get(key)
    if cached is not None and cached[0] is frame:
        return cached[1]
    _, buffer = cv2.imencode('.jpg', frame)
    encoded = base64.b64encode(buffer).decode('utf-8')
    _encoded_frames[key] = (frame, encoded)
    return encoded


# OneCam 프레임 가져오기
@app.route('/get_frame')
def get_frame():
    with state.lock:
        if state.current_frame1 is None:
            return jsonify({"status": "no frame"})

        current_frame = state.current_frame1 if state.video_start_time is None else state.current_frame2

        key = 'onecam1' if current_frame is state.current_frame1 else 'onecam2'
        frame_base64 = encode_frame_base64(key, current_frame)

        current_time = time.time()
        uptime = current_time - state.start_time

        # 비디오가 재생 중인 경우 실시간으로 재생 시간 계산
        if state.video_start_time:
            video_play_time = state.video_play_time + (current_time - state.video_start_time)
        else:
            video_play_time = state.video_play_time

        return jsonify({
            "status": "success",
            "frame": frame_base64,
            "face_count": state.face_count,
            "cumulative_face_count": state.cumulative_face_count,  # 누적된 Face Count 반환
            "uptime": uptime,
            "video_play_time": video_play_time,
            "cumulative_video_play_time": state.cumulative_video_play_time  # 누적된 Video Play Time 반환
        })


# Object Detector 프레임 가져오기
@app.route('/get_cpp_frame')
def get_cpp_frame():
    with state.lock:
        if state.cpp_frame is None:
            return jsonify({"status": "no frame"})

        frame_base64 = encode_frame_base64('cpp', state.cpp_frame)

        return jsonify({
            "status": "success",
            "cpp_frame": frame_base64,
            "object_count": state.cpp_object_count,
            "percentage": state.cpp_percentage,
            "cumulative_count": state.cpp_cumulative_count  # 누적 카운트 추가
        })


# 라즈베리 파이 카메라 프레임 가져오기
@app.route('/get_rpi_frame')
def get_rpi_frame():
    with state.lock:
        if state.rpi_frame is None:
            return jsonify({"status": "no frame"})

        frame_base64 = encode_frame_base64('rpi', state.rpi_frame)

        return jsonify({
            "status": "success",
            "frame": frame_base64,
            "face_count": state.rpi_face_count,
            "cumulative_face_count": state.rpi_cumulative_face_count,  # 누적된 Face Count 반환
            "body_count": state.body_count,  # 바디 카운트 반환
            "cumulative_body_count": state.cumulative_body_count  # 누적된 Body Count 반환
        })


# 모니터링 프로그램 프레임 가져오기
@app.route('/get_monitor_frame')
def get_monitor_frame():
    with state.lock:
        if state.monitor_image is None:
            return jsonify({"status": "no frame"})

        try:
            # 이미지 인코딩 시도
            frame_base64 = encode_frame_base64('monitor', state.monitor_image)

            return jsonify({
                "status": "success",
                "image": frame_base64,
                "label": state.monitor_label,
                "percentage": state.monitor_percentage
            })
        except Exception as e:
            print(f"이미지 인코딩 오류: {e}")
            # 오류 발생 시 상태만 반환하고 이미지는 보내지 않음
            return jsonify({
                "status": "success",
                "image": None,
                "label": state.monitor_label,
                "percentage": state.monitor_percentage,
                "error": str(e)
            })


# OneCam Advanced 프레임 가져오기
@app.route('/get_onecam_advance_frame')
def get_onecam_advance_frame():
    with state.lock:
        current_time = time.time()

        if state.current_frame is not None:
            frame_base64 = encode_frame_base64('onecam_advance', state.current_frame)
        else:
            frame_base64 = None

        uptime = current_time - state.start_time

        # 비디오가 재생 중인 경우 실시간으로 재생 시간 계산
        if state.video_playing and state.advance_video_start_time:
            video_play_time = state.advance_video_play_time + (current_time - state.advance_video_start_time)
        else:
            video_play_time = state.advance_video_play_time

        return jsonify({
            "status": "success",
            "frame": frame_base64,
            "face_count": state.advance_face_count,
            "cumulative_face_count": state.advance_cumulative_face_count,
            "video_playing": str(state.video_playing),
            "uptime": uptime,
            "video_play_time": video_play_time,
            "cumulative_video_play_time": state.advance_cumulative_video_play_time
        })


def write_log_excel(rows, name):
    """로그 스냅샷을 logs/<시각>_<name>_log.xlsx로 저장한다.

    Excel 저장은 수 초가 걸릴 수 있으므로(100,000행 약 3초) state.lock 밖에서 호출한다.
    """
    filename = f"{time.strftime('%Y%m%d_%H%M%S')}_{name}_log.xlsx"
    os.makedirs('logs', exist_ok=True)
    pd.DataFrame(rows).to_excel(os.path.join('logs', filename), index=False)
    return filename


# 로그 데이터 내보내기 (OneCam)
@app.route('/export_data')
def export_data():
    with state.lock:
        # 로그 내보내기 전에 현재 상태 저장
        state.excel_data_onecam.append({
            'Event': 'Export Log',
            'Face Count': state.face_count,
            'Cumulative Face Count': state.cumulative_face_count,
            'Video Play Time': state.video_play_time,
            'Cumulative Video Play Time': state.cumulative_video_play_time
        })

        rows = list(state.excel_data_onecam)
    filename = write_log_excel(rows, "onecam")
    return jsonify({"status": "success", "filename": filename})


# 로그 데이터 내보내기 (Object Detector)
@app.route('/export_cpp_data')
def export_cpp_data():
    with state.lock:
        # 로그 내보내기 전에 현재 상태 저장
        state.excel_data_cpp.append({
            'Event': 'Export Log',
            'Object Count': state.cpp_object_count,
            'Percentage': state.cpp_percentage,
            'Cumulative Count': state.cpp_cumulative_count
        })

        rows = list(state.excel_data_cpp)
    filename = write_log_excel(rows, "object_detector")
    return jsonify({"status": "success", "filename": filename})


# 로그 데이터 내보내기 (라즈베리 파이 카메라)
@app.route('/export_rpi_data')
def export_rpi_data():
    with state.lock:
        # 로그 내보내기 전에 현재 상태 저장
        state.excel_data_rpi.append({
            'Event': 'Export Log',
            'Face Count': state.rpi_face_count,
            'Body Count': state.body_count,
            'Cumulative Face Count': state.rpi_cumulative_face_count,
            'Cumulative Body Count': state.cumulative_body_count
        })

        rows = list(state.excel_data_rpi)
    filename = write_log_excel(rows, "rpi_cam")
    return jsonify({"status": "success", "filename": filename})


# 로그 데이터 내보내기 (모니터링 프로그램)
@app.route('/export_monitor_data')
def export_monitor_data():
    # ?log=onecam_advance|monitor로 내보낼 로그를 지정한다. 없으면 기존 클라이언트를 위해 Referer로 판단한다.
    log = request.args.get('log')
    if log is None:
        log = 'onecam_advance' if request.referrer and 'onecam_advance' in request.referrer else 'monitor'
    elif log not in ('onecam_advance', 'monitor'):
        return jsonify({"status": "error", "message": "log는 monitor 또는 onecam_advance여야 합니다"}), 400

    with state.lock:
        # OneCam Advance 로그
        if log == 'onecam_advance':
            # 로그 내보내기 전에 현재 상태 저장
            state.excel_data_onecam_advance.append({
                'Event': 'Export Log',
                'Face Count': state.advance_face_count,
                'Cumulative Face Count': state.advance_cumulative_face_count,
                'Video Playing': state.video_playing,
                'Video Play Time': state.advance_video_play_time,
                'Cumulative Video Play Time': state.advance_cumulative_video_play_time
            })

            rows, name = list(state.excel_data_onecam_advance), "onecam_advance"
        else:
            # 기존 모니터링 로그 내보내기
            state.excel_data_monitor.append({
                'Event': 'Export Log',
                'Label': state.monitor_label,
                'Percentage': state.monitor_percentage
            })

            rows, name = list(state.excel_data_monitor), "monitor"

    filename = write_log_excel(rows, name)
    return jsonify({"status": "success", "filename": filename})


# 카운터 리셋 (OneCam)
@app.route('/reset_counter')
def reset_counter():
    with state.lock:
        state.excel_data_onecam.append({
            'Event': 'Reset Counter',
            'Face Count': state.face_count,
            'Cumulative Face Count': state.cumulative_face_count,
            'Video Play Time': state.video_play_time,
            'Cumulative Video Play Time': state.cumulative_video_play_time
        })
        state.face_count = 0
        state.cumulative_face_count = 0  # 누적된 Face Count 리셋
        state.video_play_time = 0
        state.cumulative_video_play_time = 0  # 누적된 Video Play Time 리셋
        state.video_start_time = None
    return jsonify({"status": "success"})


# 카운터 리셋 (Object Detector)
@app.route('/reset_cpp_counter')
def reset_cpp_counter():
    with state.lock:
        state.excel_data_cpp.append({
            'Event': 'Reset Counter',
            'Object Count': state.cpp_object_count,
            'Percentage': state.cpp_percentage,
            'Cumulative Count': state.cpp_cumulative_count
        })
        state.cpp_cumulative_count = 0
    return jsonify({"status": "success"})


# 카운터 리셋 (라즈베리 파이 카메라)
@app.route('/reset_rpi_counter')
def reset_rpi_counter():
    with state.lock:
        state.excel_data_rpi.append({
            'Event': 'Reset Counter',
            'Face Count': state.rpi_face_count,
            'Body Count': state.body_count,
            'Cumulative Face Count': state.rpi_cumulative_face_count,
            'Cumulative Body Count': state.cumulative_body_count
        })
        state.rpi_face_count = 0
        state.body_count = 0
        state.rpi_cumulative_face_count = 0  # 누적된 Face Count 리셋 (OneCam 값은 건드리지 않음)
        state.cumulative_body_count = 0  # 누적된 Body Count 리셋
    return jsonify({"status": "success"})


# 카운터 리셋 (모니터링 프로그램)
@app.route('/reset_monitor_counter')
def reset_monitor_counter():
    with state.lock:
        state.excel_data_monitor.append({
            'Event': 'Reset Counter',
            'Label': state.monitor_label,
            'Percentage': state.monitor_percentage
        })
        state.monitor_label = ""
        state.monitor_percentage = 0.0
        state.monitor_timestamp = ""
    return jsonify({"status": "success"})


# 날씨 정보 페이지
@app.route('/weather')
def weather_view():
    return render_template('weather.html')


weather_data = {
    "temperature": "데이터 없음",
    "humidity": "데이터 없음",
    "weather": "데이터 없음",
    "precipitation": "0",
    "snowfall": "0"
}

# 저장(open)과 내보내기(send_file)가 같은 파일을 쓰도록 시작 시 실행 폴더 기준 절대 경로로 고정한다.
# (send_file은 상대 경로를 실행 폴더가 아니라 앱 폴더 기준으로 해석한다)
log_file = os.path.abspath("weather_log.txt")
last_weather_data = None  # 서버에서 마지막으로 받은 데이터를 저장


@app.route('/get_weather_data', methods=['GET'])
def get_weather_data():
    return jsonify(weather_data)


@app.route('/get_last_weather_data', methods=['GET'])
def get_last_weather_data():
    global last_weather_data
    if last_weather_data is not None:
        return jsonify(last_weather_data)
    else:
        return jsonify({
            "temperature": "데이터 없음",
            "humidity": "데이터 없음",
            "weather": "데이터 없음",
            "precipitation": "0",
            "snowfall": "0"
        })


WEATHER_FIELDS = ("temperature", "humidity", "weather", "precipitation", "snowfall")


@app.route('/update_weather_data', methods=['POST'])
@require_api_token
def update_weather_data():
    global last_weather_data
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"status": "error", "message": "JSON 객체가 필요합니다"}), 400
    missing = [key for key in WEATHER_FIELDS if key not in data]
    if missing:
        # 검증 실패 시 last_weather_data를 덮어쓰지 않는다.
        return jsonify({"status": "error", "message": f"필수 항목 누락: {missing}"}), 400
    last_weather_data = data  # 최신 데이터를 갱신
    # 기존의 로그 파일에 저장하는 코드도 추가 (OS 기본 인코딩과 무관하게 UTF-8로 기록)
    with open(log_file, 'a', encoding='utf-8') as file:
        file.write(
            f"온도: {data['temperature']}°C, 습도: {data['humidity']}%, 날씨: {data['weather']}, 강수량: {data['precipitation']}mm, 적설량: {data['snowfall']}cm\n")
    return jsonify({"status": "success"})


@app.route('/export_weather_log', methods=['GET'])
def export_weather_log():
    if not os.path.isfile(log_file):
        return jsonify({"status": "error", "message": "아직 저장된 날씨 로그가 없습니다"}), 404
    return send_file(log_file, as_attachment=True)


# 주기적으로 세션 상태를 데이터에 기록하는 백그라운드 스레드 함수
def background_data_logger():
    import threading
    import time

    def log_data_periodically():
        while True:
            try:
                with state.lock:
                    current_time = time.time()
                    # 마지막 데이터 업데이트 후 60초가 지났을 때만 로깅
                    if current_time - state.last_data_update > 60:
                        # OneCam 데이터 로깅
                        if state.current_frame1 is not None:
                            state.excel_data_onecam.append({
                                'Event': 'Background Log',
                                'Face Count': state.face_count,
                                'Cumulative Face Count': state.cumulative_face_count,
                                'Video Play Time': state.video_play_time,
                                'Cumulative Video Play Time': state.cumulative_video_play_time
                            })

                        # Object Detector 데이터 로깅
                        if state.cpp_frame is not None:
                            state.excel_data_cpp.append({
                                'Event': 'Background Log',
                                'Object Count': state.cpp_object_count,
                                'Percentage': state.cpp_percentage,
                                'Cumulative Count': state.cpp_cumulative_count
                            })

                        # 라즈베리 파이 카메라 데이터 로깅
                        if state.rpi_frame is not None:
                            state.excel_data_rpi.append({
                                'Event': 'Background Log',
                                'Face Count': state.rpi_face_count,
                                'Body Count': state.body_count,
                                'Cumulative Face Count': state.rpi_cumulative_face_count,
                                'Cumulative Body Count': state.cumulative_body_count
                            })

                        # OneCam Advanced 데이터 로깅
                        if state.current_frame is not None:
                            state.excel_data_onecam_advance.append({
                                'Event': 'Background Log',
                                'Face Count': state.advance_face_count,
                                'Cumulative Face Count': state.advance_cumulative_face_count,
                                'Video Playing': state.video_playing,
                                'Video Play Time': state.advance_video_play_time,
                                'Cumulative Video Play Time': state.advance_cumulative_video_play_time
                            })

                        state.last_data_update = current_time

                # 5분(300초)마다 실행
                time.sleep(300)
            except Exception as e:
                print(f"Background logging error: {e}")
                time.sleep(60)  # 오류 발생 시 1분 후 재시도

    # 백그라운드 스레드 시작
    background_thread = threading.Thread(target=log_data_periodically)
    background_thread.daemon = True  # 메인 스레드가 종료되면 함께 종료
    background_thread.start()


# 서버 시작 시 백그라운드 로거 시작
if __name__ == '__main__':
    background_data_logger()  # 백그라운드 데이터 로깅 시작
    # 기존 LAN 바인딩은 유지하되, 외부 인터페이스에서 Werkzeug 디버거(코드 실행 가능)는 켜지 않는다.
    # 디버그가 필요하면 run_server.py에서 ALLBASE_DEBUG=1(localhost 전용)을 사용한다.
    app.run(host='0.0.0.0', port=5000, debug=False, threaded=True)
