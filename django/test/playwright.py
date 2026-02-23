import os
import sys
import unittest
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

from django.conf import settings
from django.test import LiveServerTestCase, override_settings, tag
from django.utils.text import capfirst

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

class PlaywrightTestCaseBase(type(LiveServerTestCase)):
    # List of browsers to dynamically create test classes for.
    browsers = []
    # Sentinel value to differentiate browser-specific instances.
    browser = None
    # Run browsers in headless mode.
    headless = False

    def __new__(cls, name, bases, attrs):
        """
        Dynamically create new classes and add them to the test module when
        multiple browsers specs are provided (e.g. --playwright=firefox,chromium).
        """
        test_class = super().__new__(cls, name, bases, attrs)
        # If the test class is either browser-specific or a test base, return it.
        if test_class.browser or not any(
            name.startswith("test") and callable(value) for name, value in attrs.items()
        ):
            return test_class
        elif test_class.browsers:
            first_browser = test_class.browsers[0]
            test_class.browser = first_browser
            module = sys.modules[test_class.__module__]
            for browser in test_class.browsers[1:]:
                browser_test_class = cls.__new__(
                    cls,
                    "%s%s" % (capfirst(browser), name),
                    (test_class,),
                    {
                        "browser": browser,
                        "__module__": test_class.__module__,
                    },
                )
                setattr(module, browser_test_class.__name__, browser_test_class)
            return test_class
        # If no browsers were specified, skip this class (it'll still be
        # discovered).
        return unittest.skip("No browsers specified.")(test_class)

    @classmethod
    def get_supported_browsers(cls):
        from playwright.sync_api import Playwright

        return [
            name
            for name, prop in vars(Playwright).items()
            if isinstance(prop, property)
            and prop.fget
            and prop.fget.__annotations__.get("return") == "BrowserType"
        ]

class ChangeWindowSize:
    def __init__(self, width, height, page):
        self.page = page
        self.new_size = {"width": width, "height": height}

    def __enter__(self):
        self.old_size = self.page.viewport_size
        self.page.set_viewport_size(self.new_size)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if self.old_size is not None:
            self.page.set_viewport_size(self.old_size)


@tag("playwright")
class PlaywrightTestCase(LiveServerTestCase, metaclass=PlaywrightTestCaseBase):
    implicit_wait = 10_000  # Playwright timeouts are in milliseconds
    screenshots = False
    playwright_context_manager = None
    playwright = None
    browser_instance = None
    browser_context = None
    page = None

    @classmethod
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if not cls.screenshots:
            return

        for name, func in list(cls.__dict__.items()):
            if not hasattr(func, "_screenshot_cases"):
                continue
            # Remove the main test.
            delattr(cls, name)
            # Add separate tests for each screenshot type.
            for screenshot_case in getattr(func, "_screenshot_cases"):

                @wraps(func)
                def test(self, *args, _func=func, _case=screenshot_case, **kwargs):
                    with getattr(self, _case)():
                        return _func(self, *args, **kwargs)

                test.__name__ = f"{name}_{screenshot_case}"
                test.__qualname__ = f"{test.__qualname__}_{screenshot_case}"
                test._screenshot_name = name
                test._screenshot_case = screenshot_case
                setattr(cls, test.__name__, test)

    @classmethod
    def setUpClass(cls):
        if sync_playwright is None:
            raise unittest.SkipTest("Playwright is not installed")
        
        # sync_playwright starts an internal asyncio event loop that triggers
        # Django's SynchronousOnlyOperation during database access in tests.
        cls._playwright_old_async_unsafe = os.environ.get("DJANGO_ALLOW_ASYNC_UNSAFE")
        os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = "true"
        
        cls.playwright_context_manager = sync_playwright()
        cls.playwright = cls.playwright_context_manager.__enter__()
        
        browser_type = getattr(cls.playwright, cls.browser)
        cls.browser_instance = browser_type.launch(headless=cls.headless)
        cls.browser_context = cls.browser_instance.new_context()
        cls.browser_context.set_default_timeout(cls.implicit_wait)
        cls.page = cls.browser_context.new_page()

        super().setUpClass()
        cls.addClassCleanup(cls._quit_playwright)

    @classmethod
    def _quit_playwright(cls):
        if cls.page:
            cls.page.close()
            cls.page = None
        if cls.browser_context:
            cls.browser_context.close()
            cls.browser_context = None
        if cls.browser_instance:
            cls.browser_instance.close()
            cls.browser_instance = None
        if cls.playwright_context_manager:
            cls.playwright_context_manager.__exit__(None, None, None)
            cls.playwright_context_manager = None
            cls.playwright = None
            
        if cls._playwright_old_async_unsafe is None:
            os.environ.pop("DJANGO_ALLOW_ASYNC_UNSAFE", None)
        else:
            os.environ["DJANGO_ALLOW_ASYNC_UNSAFE"] = cls._playwright_old_async_unsafe

    @contextmanager
    def desktop_size(self):
        with ChangeWindowSize(1280, 720, self.page):
            yield

    @contextmanager
    def small_screen_size(self):
        with ChangeWindowSize(1024, 768, self.page):
            yield

    @contextmanager
    def mobile_size(self):
        with ChangeWindowSize(360, 800, self.page):
            yield

    @contextmanager
    def rtl(self):
        with self.desktop_size():
            with override_settings(LANGUAGE_CODE=settings.LANGUAGES_BIDI[-1]):
                yield

    @contextmanager
    def dark(self):
        self.page.goto(self.live_server_url)
        self.page.evaluate("localStorage.setItem('theme', 'dark');")
        with self.desktop_size():
            try:
                yield
            finally:
                self.page.evaluate("localStorage.removeItem('theme');")

    def set_emulated_media(self, *, media=None, features=None):
        if self.browser not in {"chromium"}:
            self.skipTest(
                "Emulation.setEmulatedMedia is only supported on Chromium."
            )
        params = {}
        if media is not None:
            params["media"] = media
        if features is not None:
            params["features"] = features

        client = self.browser_context.new_cdp_session(self.page)
        client.send("Emulation.setEmulatedMedia", params)

    @contextmanager
    def high_contrast(self):
        self.set_emulated_media(features=[{"name": "forced-colors", "value": "active"}])
        with self.desktop_size():
            try:
                yield
            finally:
                self.set_emulated_media(
                    features=[{"name": "forced-colors", "value": "none"}]
                )

    def take_screenshot(self, name):
        if not self.screenshots:
            return
        test = getattr(self, self._testMethodName)
        filename = f"{test._screenshot_name}--{name}--{test._screenshot_case}.png"
        path = Path.cwd() / "screenshots" / filename
        path.parent.mkdir(exist_ok=True, parents=True)
        self.page.screenshot(path=str(path))

    @contextmanager
    def disable_implicit_wait(self):
        """Disable the default implicit wait."""
        if self.page:
            self.page.set_default_timeout(0)
        try:
            yield
        finally:
            if self.page:
                self.page.set_default_timeout(self.implicit_wait)

def screenshot_cases(method_names):
    if isinstance(method_names, str):
        method_names = method_names.split(",")

    def wrapper(func):
        func._screenshot_cases = method_names
        setattr(func, "tags", {"screenshot"}.union(getattr(func, "tags", set())))
        return func

    return wrapper