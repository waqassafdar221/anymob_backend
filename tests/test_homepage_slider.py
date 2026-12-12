"""Pure settings validation tests; no database or external services required."""
from copy import deepcopy
import unittest

from pydantic import ValidationError
from anymob.defaults import DEFAULTS
from anymob.settings_schemas import Homepage


class HomepageSliderTests(unittest.TestCase):
    def settings(self):
        return deepcopy(DEFAULTS["homepage"])

    def test_legacy_settings_receive_starter_slides(self):
        data = self.settings()
        for key in ("slides", "sliderAutoplay", "sliderInterval"):
            del data[key]
        result = Homepage.model_validate(data).model_dump(by_alias=True)
        self.assertEqual(len(result["slides"]), 3)
        self.assertEqual(result["sliderInterval"], 6)

    def test_four_slides_and_reordering_round_trip(self):
        data = self.settings()
        fourth = {**data["slides"][0], "id": "fourth", "mobileImage": "/api/v1/media/mobile-image"}
        data["slides"] = [fourth, *reversed(data["slides"])]
        result = Homepage.model_validate(data).model_dump(by_alias=True)
        self.assertEqual(result["slides"], data["slides"])

    def test_rejects_excess_and_duplicate_slides(self):
        for slides in ([self.settings()["slides"][0]] * 5, [self.settings()["slides"][0]] * 2):
            with self.subTest(count=len(slides)), self.assertRaises(ValidationError):
                Homepage.model_validate({**self.settings(), "slides": slides})

    def test_active_slide_requires_image_and_alt(self):
        for field in ("image", "alt"):
            data = self.settings()
            data["slides"][0][field] = ""
            with self.subTest(field=field), self.assertRaises(ValidationError):
                Homepage.model_validate(data)

    def test_disabled_draft_and_empty_slider_are_allowed(self):
        data = self.settings()
        data["slides"] = [{"id": "draft", "image": "", "alt": "", "enabled": False}]
        self.assertFalse(Homepage.model_validate(data).slides[0].enabled)
        self.assertEqual(Homepage.model_validate({**data, "slides": []}).slides, [])

    def test_rejects_unsafe_links_and_image_sources(self):
        for field, values in {
            "href": ["javascript:alert(1)", "//example.com", "/\\example.com", "https://example.com"],
            "image": ["data:image/svg+xml,abc", "https://example.com/image.png", "/images/../secret.png"],
        }.items():
            for value in values:
                data = self.settings()
                data["slides"][0][field] = value
                with self.subTest(field=field, value=value), self.assertRaises(ValidationError):
                    Homepage.model_validate(data)

    def test_interval_bounds(self):
        for interval in (0, 2, 16):
            with self.subTest(interval=interval), self.assertRaises(ValidationError):
                Homepage.model_validate({**self.settings(), "sliderInterval": interval})


if __name__ == "__main__":
    unittest.main()
