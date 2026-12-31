import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import main


class KaggleH3VideoTests(unittest.TestCase):
    def test_reference_media_rejected_before_provider_dispatch(self):
        references = (
            {"images": [{"url": "https://example.invalid/image.png"}]},
            {"videos": ["https://example.invalid/video.mp4"]},
            {"audios": ["https://example.invalid/audio.wav"]},
        )
        for media in references:
            with self.subTest(media=next(iter(media))):
                payload = main.CanvasVideoRequest(prompt="test", provider_id="kaggle-h3", **media)
                with patch.object(main, "get_api_provider", return_value={"id": "kaggle-h3"}), patch.object(
                    main, "is_jimeng_provider", side_effect=AssertionError("dispatch reached")
                ), patch.object(main.httpx, "AsyncClient", side_effect=AssertionError("network reached")):
                    with self.assertRaises(main.HTTPException) as caught:
                        asyncio.run(main.canvas_video(payload))
                self.assertEqual(caught.exception.status_code, 400)
                self.assertIn("目前只支持文生视频", caught.exception.detail)

    def test_text_only_kaggle_request_keeps_existing_dispatch(self):
        self._assert_dispatch("kaggle-h3")

    def test_other_provider_reference_request_keeps_existing_dispatch(self):
        self._assert_dispatch("other-provider", videos=["https://example.invalid/video.mp4"])

    def _assert_dispatch(self, provider_id, **media):
        provider = {"id": provider_id}
        payload = main.CanvasVideoRequest(prompt="test", provider_id=provider_id, **media)
        generate = AsyncMock(return_value={"test": "existing dispatch"})
        with patch.object(main, "get_api_provider", return_value=provider), patch.object(
            main, "is_jimeng_provider", return_value=True
        ), patch.object(main, "generate_jimeng_video", generate):
            result = asyncio.run(main.canvas_video(payload))
        self.assertEqual(result, {"test": "existing dispatch"})
        generate.assert_awaited_once_with(payload, provider)


if __name__ == "__main__":
    unittest.main()
