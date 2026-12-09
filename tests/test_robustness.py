"""수신·내보내기 안정성: 날씨 로그 내보내기 경로, 업로드 크기 제한, 깨진 프레임 거부."""
import base64
import io

import pytest
from conftest import jpeg_bytes

WEATHER = {"temperature": "37.5-export-marker", "humidity": "60", "weather": "맑음",
           "precipitation": None, "snowfall": None}


# --- /export_weather_log ------------------------------------------------------------------------------

def test_export_weather_log_without_file_returns_404_json(client):
    # 작업 폴더(tmp_path)에 아직 로그가 없으면 저장소의 다른 파일을 내보내거나 500을 내지 않고 404로 알린다.
    response = client.get("/export_weather_log")
    assert response.status_code == 404
    body = response.get_json()
    assert body["status"] == "error"
    assert "날씨 로그" in body["message"]


def test_export_weather_log_sends_the_file_that_was_written(client, tmp_path):
    assert client.post("/update_weather_data", json=WEATHER).status_code == 200
    response = client.get("/export_weather_log")
    try:
        assert response.status_code == 200
        assert response.data == (tmp_path / "weather_log.txt").read_bytes()
        assert "37.5-export-marker" in response.data.decode("utf-8")
    finally:
        response.close()


# --- MAX_CONTENT_LENGTH -----------------------------------------------------------------------------

def big_upload(client, megabytes):
    jpg = jpeg_bytes()
    padding = b"\0" * int(megabytes * 1024 * 1024)
    return client.post("/update_rpi_frame", data={
        "frame": (io.BytesIO(jpg + padding), "a.jpg"), "face_count": "1", "body_count": "1"},
        content_type="multipart/form-data")


def test_default_limit_allows_normal_frames_and_rejects_huge_body(server, client):
    assert server.app.config["MAX_CONTENT_LENGTH"] == 32 * 1024 * 1024
    assert big_upload(client, 5).status_code == 200  # JPEG 뒤 여분 바이트는 디코더가 무시한다
    response = big_upload(client, 33)
    assert response.status_code == 413
    assert response.get_json()["status"] == "error"


def test_upload_limit_can_be_changed_by_env(make_server):
    server = make_server(ALLBASE_MAX_UPLOAD_MB="1")
    client = server.app.test_client()
    assert big_upload(client, 0.5).status_code == 200
    response = big_upload(client, 2)
    assert response.status_code == 413
    assert "1MB" in response.get_json()["message"]


def test_upload_limit_zero_disables_limit(make_server):
    server = make_server(ALLBASE_MAX_UPLOAD_MB="0")
    assert server.app.config["MAX_CONTENT_LENGTH"] is None
    assert big_upload(server.app.test_client(), 33).status_code == 200


# --- 깨진 프레임 ------------------------------------------------------------------------------------

def test_corrupt_frame2_is_rejected_and_get_frame_keeps_working(client, post_frame):
    assert post_frame("onecam", face_count=1, video_playing=True).status_code == 200
    response = client.post("/update_frame", data={
        "frame1": (io.BytesIO(jpeg_bytes(value=255)), "a.jpg"), "frame2": (io.BytesIO(b"not a jpeg"), "b.jpg"),
        "face_count": "1", "video_playing": "True"}, content_type="multipart/form-data")
    assert response.status_code == 400
    assert "frame2" in response.get_json()["message"]
    # 영상 재생 중(frame2 표시)에도 이전 정상 프레임으로 계속 응답한다
    frame = client.get("/get_frame")
    assert frame.status_code == 200
    assert frame.get_json()["status"] == "success"


# --- 깨진 프레임: Object Detector·Raspberry Pi -------------------------------------------------------

def _post_corrupt(client, source):
    if source == "cpp":
        return client.post("/update_cpp_frame", data={
            "image": (io.BytesIO(b"not a jpeg"), "a.jpg"), "objectCount": "3", "percentage": "70"},
            content_type="multipart/form-data")
    return client.post("/update_rpi_frame", data={
        "frame": (io.BytesIO(b"not a jpeg"), "a.jpg"), "face_count": "3", "body_count": "3"},
        content_type="multipart/form-data")


def test_corrupt_cpp_frame_is_rejected_and_state_is_kept(server, client, post_frame):
    assert post_frame("cpp", 1).status_code == 200
    rows = len(server.state.excel_data_cpp)
    response = _post_corrupt(client, "cpp")
    assert response.status_code == 400
    assert response.get_json()["status"] == "error"
    # 이전 정상 프레임·카운트·로그가 그대로 남는다
    body = client.get("/get_cpp_frame").get_json()
    assert body["status"] == "success"
    assert body["object_count"] == 1
    assert body["percentage"] == 50
    assert body["cumulative_count"] == 1
    assert len(server.state.excel_data_cpp) == rows


def test_corrupt_rpi_frame_is_rejected_and_state_is_kept(server, client, post_frame):
    assert post_frame("rpi", 1).status_code == 200
    rows = len(server.state.excel_data_rpi)
    response = _post_corrupt(client, "rpi")
    assert response.status_code == 400
    assert response.get_json()["status"] == "error"
    body = client.get("/get_rpi_frame").get_json()
    assert body["status"] == "success"
    assert body["face_count"] == 1
    assert body["body_count"] == 1
    assert body["cumulative_face_count"] == 1
    assert body["cumulative_body_count"] == 1
    assert len(server.state.excel_data_rpi) == rows


# --- /update_frame 입력 검증 순서 ------------------------------------------------------------------

@pytest.mark.parametrize("form", [
    {"face_count": "x", "video_playing": "False"},  # 정수가 아님
    {"video_playing": "False"},                     # face_count 누락
    {"face_count": "1"},                            # video_playing 누락
])
def test_update_frame_bad_form_does_not_replace_frames(server, client, post_frame, form):
    assert post_frame("onecam", face_count=2).status_code == 200  # 검은 프레임(값 0)
    before = (server.state.current_frame1, server.state.current_frame2, server.state.cumulative_face_count)
    rows = len(server.state.excel_data_onecam)
    bright = jpeg_bytes(value=255)
    response = client.post("/update_frame", data={
        "frame1": (io.BytesIO(bright), "a.jpg"), "frame2": (io.BytesIO(bright), "b.jpg"), **form},
        content_type="multipart/form-data")
    assert response.status_code == 400
    assert server.state.current_frame1 is before[0]
    assert server.state.current_frame2 is before[1]
    assert server.state.cumulative_face_count == before[2]
    assert len(server.state.excel_data_onecam) == rows


# --- OneCam Advanced 프레임 · 빈 파일 -------------------------------------------------------------

def _advance_state(server):
    s = server.state
    return (s.current_frame, s.advance_face_count, s.advance_cumulative_face_count, s.video_playing,
            len(s.excel_data_onecam_advance))


@pytest.mark.parametrize("frame_data", [
    base64.b64encode(b"not a jpeg").decode(),  # base64는 맞지만 이미지가 아님
    "!!!not-base64!!!",                          # base64가 아님
])
def test_corrupt_advance_frame_is_rejected_and_state_is_kept(server, client, post_frame, frame_data):
    assert post_frame("advance", 1).status_code == 200
    before = _advance_state(server)
    response = client.post("/update_onecam_advance_frame", json={
        "face_count": 5, "video_playing": "True", "frame_data": frame_data})
    assert response.status_code == 400
    body = response.get_json()
    assert body["status"] == "error"
    assert body["message"] == "이미지를 디코딩할 수 없습니다: ['frame_data']"
    after = _advance_state(server)
    assert after[0] is before[0] and after[1:] == before[1:]
    assert client.get("/get_onecam_advance_frame").get_json()["face_count"] == 1


def test_advance_bad_face_count_keeps_state(server, client, post_frame):
    assert post_frame("advance", 1).status_code == 200
    before = _advance_state(server)
    response = client.post("/update_onecam_advance_frame", json={
        "face_count": "x", "video_playing": "True", "frame_data": base64.b64encode(jpeg_bytes(value=255)).decode()})
    assert response.status_code == 400
    after = _advance_state(server)
    assert after[0] is before[0] and after[1:] == before[1:]


def test_advance_without_frame_data_still_updates_counts(server, client, post_frame):
    # 프레임 없이 카운트만 보내는 기존 동작은 유지한다 (이전 프레임 유지)
    assert post_frame("advance", 1).status_code == 200
    frame = server.state.current_frame
    response = client.post("/update_onecam_advance_frame", json={"face_count": 2, "video_playing": "False"})
    assert response.status_code == 200
    assert server.state.current_frame is frame
    assert server.state.advance_face_count == 2 and server.state.advance_cumulative_face_count == 3


@pytest.mark.parametrize("source,field", [("onecam", "frame1"), ("cpp", "image"), ("rpi", "frame")])
def test_empty_file_gets_korean_message_and_state_is_kept(server, client, post_frame, source, field):
    assert post_frame(source, 1).status_code == 200
    s = server.state
    snapshot = lambda: (s.current_frame1, s.cpp_frame, s.rpi_frame, s.cumulative_face_count,  # noqa: E731
                        s.cpp_cumulative_count, s.rpi_cumulative_face_count)
    before = snapshot()
    path, data = {
        "onecam": ("/update_frame", {"frame1": (io.BytesIO(b""), "a.jpg"), "frame2": (io.BytesIO(jpeg_bytes()), "b.jpg"),
                                     "face_count": "1", "video_playing": "False"}),
        "cpp": ("/update_cpp_frame", {"image": (io.BytesIO(b""), "a.jpg"), "objectCount": "1", "percentage": "5"}),
        "rpi": ("/update_rpi_frame", {"frame": (io.BytesIO(b""), "a.jpg"), "face_count": "1", "body_count": "1"}),
    }[source]
    response = client.post(path, data=data, content_type="multipart/form-data")
    assert response.status_code == 400
    assert response.get_json()["message"] == f"이미지를 디코딩할 수 없습니다: ['{field}']"
    after = snapshot()
    assert all(a is b or a == b for a, b in zip(after, before))
