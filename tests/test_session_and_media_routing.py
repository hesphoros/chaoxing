"""Regression coverage for session lifetime and media-type routing."""
import os
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402
from api import base as base_module  # noqa: E402
from api.base import SessionManager, StudyResult  # noqa: E402
from api.captcha import CxCaptcha  # noqa: E402
from api.decode import _process_video_task  # noqa: E402


class SessionManagerTestCase(unittest.TestCase):
    def setUp(self):
        self.previous_instance = SessionManager._instance
        SessionManager._instance = None
        self.cookies = mock.patch("api.base.use_cookies", return_value={})
        self.cookies.start()

    def tearDown(self):
        current_instance = SessionManager._instance
        if current_instance is not None and current_instance is not self.previous_instance:
            current_instance._session.close()
        SessionManager._instance = self.previous_instance
        self.cookies.stop()

    def test_session_is_created_once_and_keeps_runtime_cookies(self):
        first = SessionManager.get_session()
        first.cookies.set("runtime_cookie", "retained")

        second = SessionManager.get_session()

        self.assertIs(first, second)
        self.assertEqual(second.cookies.get("runtime_cookie"), "retained")

    def test_cookie_refresh_updates_the_existing_session(self):
        session = SessionManager.get_session()
        self.cookies.stop()
        self.cookies = mock.patch("api.base.use_cookies", return_value={"refreshed": "yes"})
        self.cookies.start()

        SessionManager.update_cookies()

        self.assertIs(session, SessionManager.get_session())
        self.assertEqual(session.cookies.get("refreshed"), "yes")

    def test_concurrent_initialization_uses_one_session(self):
        with ThreadPoolExecutor(max_workers=8) as executor:
            sessions = list(executor.map(lambda _: SessionManager.get_session(), range(32)))

        self.assertTrue(all(session is sessions[0] for session in sessions))

    def test_only_explicit_captcha_markers_are_classified_as_challenges(self):
        self.assertTrue(base_module._looks_like_captcha_challenge("请输入验证码"))
        self.assertTrue(base_module._looks_like_captcha_challenge("/processVerifyPng.ac"))
        self.assertFalse(base_module._looks_like_captcha_challenge("HTTP 403: access denied"))
        self.assertFalse(base_module._looks_like_captcha_challenge("<script src='validate.js'>"))


class MediaRoutingTestCase(unittest.TestCase):
    def test_audio_metadata_and_common_audio_extensions_select_audio(self):
        self.assertEqual(main._preferred_media_type({"resourceType": "audio"}), "Audio")
        for name in ("lesson.mp3", "lesson.m4a?token=ignored", "lesson.ogg"):
            with self.subTest(name=name):
                self.assertEqual(main._preferred_media_type({"name": name}), "Audio")

    def test_video_and_unknown_resources_keep_video_as_default(self):
        self.assertEqual(main._preferred_media_type({"mediaType": "video/mp4"}), "Video")
        self.assertIsNone(main._preferred_media_type({"name": "lesson.bin"}))

    def test_mp3_task_starts_with_audio_and_does_not_retry_as_video(self):
        chaoxing = mock.Mock()
        chaoxing.study_video.return_value = StudyResult.FORBIDDEN
        job = {"type": "video", "jobid": "job", "name": "lesson.mp3"}
        course = {"title": "course"}

        result = main.process_job(chaoxing, course, job, {}, speed=1.0)

        self.assertEqual(result, StudyResult.FORBIDDEN)
        chaoxing.study_video.assert_called_once_with(
            course, job, {}, _speed=1.0, _type="Audio"
        )

    def test_unknown_media_falls_back_only_after_forbidden(self):
        chaoxing = mock.Mock()
        chaoxing.study_video.side_effect = [StudyResult.FORBIDDEN, StudyResult.SUCCESS]
        job = {"type": "video", "jobid": "job", "name": "lesson.unknown"}
        course = {"title": "course"}

        result = main.process_job(chaoxing, course, job, {}, speed=1.0)

        self.assertEqual(result, StudyResult.SUCCESS)
        self.assertEqual(
            [call.kwargs["_type"] for call in chaoxing.study_video.call_args_list],
            ["Video", "Audio"],
        )

    def test_unknown_media_does_not_fallback_after_non_forbidden_error(self):
        chaoxing = mock.Mock()
        chaoxing.study_video.return_value = StudyResult.ERROR
        job = {"type": "video", "jobid": "job", "name": "lesson.unknown"}
        course = {"title": "course"}

        result = main.process_job(chaoxing, course, job, {}, speed=1.0)

        self.assertEqual(result, StudyResult.ERROR)
        chaoxing.study_video.assert_called_once()


class VideoCardDecodeTestCase(unittest.TestCase):
    def test_video_card_keeps_explicit_media_metadata(self):
        job = _process_video_task({
            "type": "video",
            "jobid": "job",
            "mid": "mid",
            "property": {"name": "lesson.mp3", "resourceType": "audio"},
        })

        self.assertEqual(job["resourceType"], "audio")
        self.assertEqual(job["name"], "lesson.mp3")


class CaptchaRedirectTestCase(unittest.TestCase):
    def test_submit_keeps_the_302_response_for_success_detection(self):
        captcha = CxCaptcha.__new__(CxCaptcha)
        captcha.s = mock.Mock()
        captcha.s.get.return_value.status_code = 302

        self.assertTrue(captcha.submitCaptcha("test-code"))
        self.assertFalse(captcha.s.get.call_args.kwargs["allow_redirects"])

    def test_generic_403_does_not_start_captcha_recognition(self):
        chaoxing = base_module.Chaoxing.__new__(base_module.Chaoxing)
        chaoxing.video_log_limiter = mock.Mock()
        session = mock.Mock()
        session.headers = {}
        session.get.return_value.status_code = 403
        session.get.return_value.text = "<!doctype html><title>Access denied</title>"
        session.get.return_value.url = "https://example.invalid/progress"
        course = {"clazzId": "class", "courseId": "course", "cpi": "cpi"}
        job = {
            "jobid": "job",
            "objectid": "object",
            "otherinfo": "nodeId_1-rt_d",
            "rt": "0.9",
            "videoFaceCaptureEnc": "",
            "attDuration": "",
            "attDurationEnc": "",
        }

        with mock.patch.object(chaoxing, "get_uid", return_value="user"), \
                mock.patch.object(chaoxing, "get_enc", return_value="signature"), \
                mock.patch("api.captcha.CxCaptcha") as captcha_class:
            result = chaoxing.video_progress_log(
                session, course, job, {}, "token", 60, 30, headers={}
            )

        self.assertEqual(result, (False, 403))
        captcha_class.assert_not_called()


if __name__ == "__main__":
    unittest.main()
