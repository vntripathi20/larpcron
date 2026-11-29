"""TikTok through a logged-in browser session, using the tiktok-uploader library (Playwright underneath).

There is no official posting API here. The cookies come from a browser you are logged in with.
Automated posting is against TikTok's rules and can get the account flagged. Use one you can lose.
"""
import contextlib
import io
import logging
import re
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from .. import config
from . import browser as browser_helpers
from . import cookies as cookie_store
from .base import CookieExpired, Permanent, Platform, PlatformError, probe_video, save_debug_screenshot, with_retry

# ---- what the login check looks for on tiktok.com (change here if TikTok changes its page) -----------------
SELECTORS = {
    "main_url": "https://www.tiktok.com/",
    "logged_in": "[data-e2e='profile-icon']",          # the avatar menu, only there when logged in
    "logged_out": "[data-e2e='top-login-button']",     # the Log in button, only there when logged out
    # Pop-ups that cover the upload page. Matched by what they say, not by CSS classes. Patterns are
    # case-insensitive regular expressions.
    "got_it": r"^\s*Got it\s*$",                           # the "New editing features added" tip card
    "tip_text": r"new editing features",                   # only used to name the tip in the log
    "checks_modal": r"automatic content checks",           # the "Turn on automatic content checks?" modal
    "exit_modal": r"are you sure you want to exit",        # "your progress will not be saved": we stay
    "modal_cancel": r"^\s*Cancel\s*$",                     # the ONLY button we press on those two modals
    "close_names": r"^\s*(close|dismiss|not now|maybe later|skip|\u00d7|x)\s*$",  # for any other pop-up
    "dialog": "[role='dialog'], [aria-modal='true']",
    # The final step.
    "post_button": "[data-e2e='post_video_button']",
    "post_enabled_attr": "data-disabled",                  # "false" once the video has finished processing
    "post_now": r"^\s*Post now\s*$",                       # the "post anyway" button TikTok sometimes asks for
    # What counts as "it went through". Only text that is visible on screen counts.
    "success_text": r"your video (is being|has been) (uploaded|published)|video (has been )?published|\u89c6\u9891\u5df2\u53d1\u5e03",
    "success_url_part": "tiktokstudio/content",
    "content_url": "https://www.tiktok.com/tiktokstudio/content",
    "video_link": "a[href*='/video/']",                     # a row on the content page
    # What TikTok says when it doesn't: dialogs and toasts containing one of these words.
    "message_boxes": "[role='alert'], [role='status'], [role='dialog'], [aria-modal='true'], [class*='toast' i]",
    "error_words": r"fail|couldn.t|could not|unable|limit|try again|violat|review|something went wrong",
}
# Never pressed, whatever pop-up shows it: "Turn on" and anything else that would change the account's settings.
NEVER_PRESS = re.compile(r"turn on|enable|allow|agree|accept|confirm|delete|remove|upgrade|exit|discard|leave", re.IGNORECASE)
OVERLAY_ROUNDS = 5
OVERLAY_CLICK_MS = 8000        # a Pi 3 needs several seconds just to click a pop-up's button
UPLOAD_WAIT_S = 600            # how long to wait for TikTok to finish processing the video (a Pi uploads slowly)
ERROR_GRACE_S = 8              # an error message gets this long to be followed by a success before it counts
STUDIO_LOAD_S = 30             # how long the Studio content list may take to appear
VERIFY_WAIT_S = 180            # how long a new video may take to show up in Studio
FINISH_WAIT_S = 600            # how long to stay on the page while TikTok is still sending the post
SETTLE_S = 10                  # a last pause once the Post button is gone, before leaving the page
VIDEO_ID = re.compile(r"/video/(\d{15,21})")
PUBLISH_PATH = re.compile(r"post|publish|project|aweme", re.IGNORECASE)  # requests worth noting after Post
LOGIN_URL_PARTS = ("/login",)
# -------------------------------------------------------------------------------------------------------

DOMAINS = ("tiktok.com",)
LOGIN_COOKIES = ("sessionid", "sessionid_ss")
MAX_DESCRIPTION = 150          # tiktok-uploader refuses longer descriptions
EXPIRED = "TikTok cookies expired. Re-export from a logged-in browser."
NO_BROWSER = "Chromium isn't installed for Playwright. Run deploy/install-browser.sh on this machine."


def fit_description(text: str, limit: int = MAX_DESCRIPTION) -> str:
    """Cut to the limit at a word boundary, so a hashtag is never chopped in half."""
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    return (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip()


@contextlib.contextmanager
def _quiet_library():
    """tiktok-uploader prints every cookie it adds. Swallow its output so cookies never reach the journal,
    and collect its error messages, which is how it reports why an upload failed."""
    messages: list[str] = []

    class Collect(logging.Handler):
        def emit(self, record):
            if record.levelno >= logging.ERROR:
                messages.append(record.getMessage())

    log = logging.getLogger("tiktok_uploader")
    handler = Collect()
    log.addHandler(handler)
    try:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            yield messages
    finally:
        log.removeHandler(handler)


@contextlib.contextmanager
def _light_browser(cfg: dict):
    """Swap tiktok-uploader's browser launcher for one that suits a small machine, and its login check for one
    that waits for a specific element. Everything is put back afterwards.

    tiktok-uploader starts a Playwright driver process and never stops it, so ours is remembered and stopped.
    Yields an _Attempt: started drivers, the action timeout in ms, the light page switches, the screenshots
    taken and the errors the library swallowed.

    It also hooks three of the library's steps. After the upload page loads and after the video has uploaded it
    closes pop-ups. The final Post click is replaced by ours, which closes pop-ups and clicks through Playwright.
    And the whole form is wrapped so a failure inside the library's call always leaves a screenshot."""
    from playwright.sync_api import sync_playwright
    import tiktok_uploader
    import tiktok_uploader.upload as upload_module

    nav_ms, action_ms = browser_helpers.timeouts(cfg)
    started: list = []
    lights: list = []
    sess = _Attempt(started=started, action_ms=action_ms, lights=lights, shots=[], errors=[])

    def get_browser(name="chromium", headless=True, proxy=None, *args, **kwargs):
        pw = sync_playwright().start()
        started.append(pw)
        browser = pw.chromium.launch(headless=True, args=browser_helpers.launch_args())
        # The library's own user agent claims Chrome 58 (2017). Say what is really running instead.
        context = browser.new_context(viewport=browser_helpers.VIEWPORT, locale="en-US",
                                      user_agent=browser_helpers.chrome_user_agent(browser.version))
        context.add_init_script(browser_helpers.HIDE_WEBDRIVER)
        page = context.new_page()
        browser_helpers.tune_page(page, "tiktok", "TikTok", nav_ms, action_ms)
        lights.append(browser_helpers.LightPage(page).on())  # no images, fonts, media or analytics until the login is checked
        return page

    originals = {name: getattr(upload_module, name)
                 for name in ("get_browser", "_go_to_upload", "_set_video", "_post_video", "complete_upload_form")}

    def after(step):
        """The library step, then a sweep for pop-ups."""
        def wrapped(page, *a, **k):
            result = step(page, *a, **k)
            dismiss_overlays(page)
            return result
        return wrapped

    def whole_form(original):
        def wrapped(page, *a, **k):
            try:
                return original(page, *a, **k)
            except Exception as e:  # noqa: BLE001 - the library catches this next and only logs it
                sess.errors.append(e)
                sess.shot(page)
                raise
        return wrapped

    upload_module.get_browser = get_browser
    upload_module._go_to_upload = after(originals["_go_to_upload"])
    upload_module._set_video = after(originals["_set_video"])
    upload_module._post_video = lambda page: _post_with_overlays(page, sess)
    upload_module.complete_upload_form = whole_form(originals["complete_upload_form"])
    try:
        with browser_helpers.library_waits(tiktok_uploader.config, action_ms // 1000):
            yield sess
    finally:
        for name, fn in originals.items():
            setattr(upload_module, name, fn)
        for pw in started:
            try:
                pw.stop()
            except Exception:  # noqa: BLE001
                pass


def _check_login(page, action_ms: int) -> None:
    """Add the cookies, open tiktok.com and wait for the avatar (logged in) or the Log in button (logged out).
    Replaces tiktok-uploader's own check, which waits for the whole page to load. Never prints cookies."""
    S = SELECTORS
    jar = cookie_store.to_playwright(cookie_store.load("tiktok"))
    try:
        page.context.add_cookies(jar)
    except Exception:  # noqa: BLE001 - one odd cookie shouldn't sink the rest
        for one in jar:
            try:
                page.context.add_cookies([one])
            except Exception:  # noqa: BLE001
                pass
    page.goto(S["main_url"])  # already patched: domcontentloaded, longer timeout, one retry
    if any(part in page.url for part in LOGIN_URL_PARTS):
        raise CookieExpired(EXPIRED)
    try:
        page.wait_for_selector(f"{S['logged_in']}, {S['logged_out']}", timeout=action_ms)
    except Exception as e:  # noqa: BLE001
        if not browser_helpers.is_timeout(e):
            raise
        # The page may have changed so the indicators no longer match. The upload step is a login check too,
        # so carry on and let that decide, instead of failing on a stale selector.
        from .. import job

        job.log("TikTok: couldn't find the login indicator on the page, going on to the upload anyway.")
        return
    if page.query_selector(S["logged_out"]) and not page.query_selector(S["logged_in"]):
        raise CookieExpired(EXPIRED)


def _visible(locator) -> bool:
    try:
        return locator.first.is_visible()
    except Exception:  # noqa: BLE001
        return False


def _press(locator) -> bool:
    try:
        locator.first.click(timeout=OVERLAY_CLICK_MS)
        return True
    except Exception:  # noqa: BLE001
        return False


def _rx(key: str):
    return re.compile(SELECTORS[key], re.IGNORECASE)


def _dismiss_once(page) -> str | None:
    """Close one pop-up if one is showing. Returns what it was, or None when nothing was there."""
    S = SELECTORS
    # 1. "Turn on automatic content checks?" and "Are you sure you want to exit?": press Cancel inside that
    # modal, never Turn on and never Exit.
    for key, label in (("exit_modal", "exit confirmation, staying on the page"), ("checks_modal", "content checks")):
        heading = page.get_by_text(_rx(key))
        if not _visible(heading):
            continue
        box = heading.first.locator("xpath=ancestor::*[.//button[normalize-space(.)='Cancel']][1]")
        cancel = box.get_by_role("button", name=_rx("modal_cancel"))
        if not _visible(cancel):
            cancel = box.get_by_text(_rx("modal_cancel"))
        if _press(cancel):
            return label
        page.keyboard.press("Escape")  # no Cancel found: Escape declines it too
        return label + " (Escape)"
    # 2. The tip card with a "Got it" button.
    got_it = page.get_by_role("button", name=_rx("got_it"))
    if not _visible(got_it):
        got_it = page.get_by_text(_rx("got_it"))
    if _visible(got_it):
        label = "new editing features" if _visible(page.get_by_text(_rx("tip_text"))) else "tip"
        if _press(got_it):
            return label
    # 3. Any other dialog or modal: its close button, or Escape.
    dialog = page.locator(S["dialog"])
    if _visible(dialog):
        close = dialog.first.get_by_role("button", name=_rx("close_names"))
        if _visible(close) and not NEVER_PRESS.search(_button_text(close)) and _press(close):
            return "dialog"
        page.keyboard.press("Escape")
        return "dialog (Escape)"
    return None


def _button_text(locator) -> str:
    try:
        return (locator.first.inner_text(timeout=500) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def dismiss_overlays(page, log=None) -> list[str]:
    """Close the pop-ups TikTok puts over the upload page, up to a few rounds, until none is left.

    Returns what was dismissed. It never turns anything on: the content checks modal is declined with Cancel."""
    if log is None:
        from .. import job

        log = job.log
    found: list[str] = []
    for _ in range(OVERLAY_ROUNDS):
        what = _dismiss_once(page)
        if not what:
            break
        found.append(what)
        log(f"TikTok: dismissed a pop-up ({what})")
        try:
            page.wait_for_timeout(300)  # let it animate away
        except Exception:  # noqa: BLE001
            pass
    return found


def visible_overlay(page) -> str | None:
    """What is still covering the page, or None."""
    S = SELECTORS
    if _visible(page.get_by_text(_rx("exit_modal"))):
        return "the exit confirmation"
    if _visible(page.get_by_text(_rx("checks_modal"))):
        return "the automatic content checks modal"
    if _visible(page.get_by_role("button", name=_rx("got_it"))):
        return "a tip card"
    if _visible(page.locator(S["dialog"])):
        return "a dialog"
    return None


class NotConfirmed(Permanent):
    """Post was pressed but nothing proves the video is there. Never retried, so nothing gets posted twice."""


def page_messages(page) -> list[str]:
    """The text of the dialogs and toasts that are showing right now."""
    found: list[str] = []
    try:
        boxes = page.locator(SELECTORS["message_boxes"])
        for i in range(min(boxes.count(), 12)):
            box = boxes.nth(i)
            if not box.is_visible():
                continue
            text = " ".join((box.inner_text(timeout=1000) or "").split())
            if text and len(text) <= 400 and text not in found:
                found.append(text)
    except Exception:  # noqa: BLE001 - the page may be navigating
        pass
    return found


def success_signal(page) -> str | None:
    """What shows that TikTok took the video: the Studio content page, or a visible success message."""
    if SELECTORS["success_url_part"] in page.url:
        return "TikTok Studio's content page opened"
    try:
        hits = page.get_by_text(_rx("success_text"))
        for i in range(min(hits.count(), 5)):
            if hits.nth(i).is_visible():  # hidden text doesn't count
                return " ".join((hits.nth(i).inner_text(timeout=1000) or "").split())[:200]
    except Exception:  # noqa: BLE001
        pass
    return None


def _wait_for_outcome(page, sess, before: set) -> str:
    """Watch the page after Post was pressed. Returns the success signal, or raises NotConfirmed with whatever
    TikTok said. `before` is the text that was already on screen, which doesn't count.

    Returning means "safe to leave the page". TikTok can show its published message while the Post button is
    still spinning, and leaving or closing the page then throws the post away. So after that message we stay
    until TikTok moves on by itself: its content page opens or the Post button goes away."""
    from .. import job

    deadline = time.time() + sess.action_ms / 1000
    logged = set(before)
    last, error, error_since, repressed = "", "", None, False
    published, finish_by = "", 0.0
    clicked_at, extended = time.time(), False
    post = page.locator(SELECTORS["post_button"])
    while True:
        # The time limits are checked first, so a pop-up that keeps coming back can never hang the upload.
        if published and time.time() >= finish_by:
            job.log(f"TikTok: the Post button was still there after {FINISH_WAIT_S} seconds. Checking Studio.")
            return published
        if not published and time.time() >= deadline:
            # On a Pi the Post button can spin for minutes. Closing the browser then would throw the post away.
            if not extended and not error and _visible(post):
                extended = True
                deadline = max(deadline, clicked_at + FINISH_WAIT_S)
                job.log(f"TikTok is still on the upload page, waiting up to {FINISH_WAIT_S} seconds in all.")
                continue
            break
        messages = [m for m in page_messages(page) if m not in before]
        for m in messages:
            if m not in logged:
                logged.add(m)
                last = m
                job.log(f"TikTok says: {m[:200]}")
        if SELECTORS["success_url_part"] in page.url:
            return published or "TikTok Studio's content page opened"
        if _visible(page.get_by_text(_rx("exit_modal"))):
            what = _dismiss_once(page)  # Cancel: stay
            job.log(f"TikTok: dismissed a pop-up ({what})")
            time.sleep(1)
            continue
        confirm = page.get_by_role("button", name=_rx("post_now"))
        if _visible(confirm) and _press(confirm):  # "Continue to post?"
            job.log("TikTok asked to confirm, pressed Post now.")
            error, error_since = "", None
            time.sleep(1)
            continue
        if _visible(page.get_by_text(_rx("checks_modal"))):
            what = _dismiss_once(page)  # declines it with Cancel
            job.log(f"TikTok: dismissed a pop-up ({what})")
            if not repressed and not published and _visible(post):  # the modal swallowed the click
                repressed = True
                _press(post)
            time.sleep(1)
            continue
        if not published:
            published = success_signal(page) or ""
            if published:
                finish_by = time.time() + FINISH_WAIT_S
                job.log(f"TikTok shows \"{published}\". Staying on the page until it has finished sending.")
        if published:
            if not _visible(post):
                time.sleep(SETTLE_S)
                return published
            time.sleep(1)
            continue
        bad = [m for m in messages if _rx("error_words").search(m)]
        if bad:
            error = bad[0]
            error_since = error_since or time.time()
        if error_since and time.time() - error_since >= ERROR_GRACE_S:
            raise NotConfirmed(f"TikTok didn't post the video. It said: {error[:200]}")
        time.sleep(1)
    said = error or last
    raise NotConfirmed(f"TikTok showed no sign that the post went through within {int(time.time() - clicked_at)} seconds."
                       + (f" It said: {said[:200]}" if said else ""))


def caption_snippet(caption: str) -> str:
    """The start of the caption without hashtags, which is what to look for in Studio."""
    text = " ".join(caption.split("#")[0].split()) or " ".join(caption.split())
    return text[:30].strip()


def _read_studio(page, snippet: str) -> tuple[set, int]:
    """(video ids linked on the page, how often the caption appears)."""
    ids: set = set()
    # all links in one call: asking one element at a time times out when the list redraws on a slow Pi
    hrefs = page.locator(SELECTORS["video_link"]).evaluate_all("els => els.slice(0, 60).map(e => e.getAttribute('href') || '')")
    for href in hrefs:
        match = VIDEO_ID.search(href)
        if match:
            ids.add(match.group(1))
    return ids, page.get_by_text(snippet).count() if snippet else 0


def open_studio(page, snippet: str) -> tuple[set, int]:
    """Open the Studio content page and give its list a little time to fill in."""
    page.goto(SELECTORS["content_url"])
    if any(part in page.url for part in LOGIN_URL_PARTS):
        raise CookieExpired(EXPIRED)
    deadline = time.time() + STUDIO_LOAD_S
    while True:
        ids, count = _read_studio(page, snippet)
        if ids or count or time.time() >= deadline:
            if ids or count:
                time.sleep(3)  # let the rest of the rows arrive
                ids, count = _read_studio(page, snippet)
            return ids, count
        time.sleep(2)


def verify_in_studio(page, caption: str, baseline, started: float, accepted: bool = False) -> str:
    """Prove the video exists: a video in TikTok Studio that wasn't there before and was made just now.

    TikTok video ids start with the time they were made (id >> 32 is a Unix time). If the rows carry no
    links, the caption appearing more often than before the upload counts instead."""
    snippet = caption_snippet(caption)
    old_ids, old_count = baseline if baseline else (set(), None)
    slack = 900 if baseline else 180
    deadline = time.time() + VERIFY_WAIT_S
    problem = ""
    while True:
        try:
            ids, count = open_studio(page, snippet)
            fresh = sorted(i for i in ids - old_ids if (int(i) >> 32) >= started - slack)
            if fresh:
                return f"video {fresh[-1]} is in TikTok Studio"
            if not ids and old_count is not None and count > old_count:
                return "the caption is in TikTok Studio"
        except CookieExpired:
            raise
        except Exception as e:  # noqa: BLE001 - try again until the time is up
            problem = str(e).strip().splitlines()[0][:150]
        if time.time() >= deadline:
            break
        time.sleep(10)
    took = "TikTok's server accepted the post (status_code=0)" if accepted else "TikTok took the click"
    raise NotConfirmed(f"{took}, but no new video showed up in TikTok Studio, so this is counted as failed. "
                       "Check Studio and your TikTok inbox before posting it again."
                       + (f" Last problem: {problem}" if problem else ""))


def _post_with_overlays(page, sess) -> None:
    """The last step, replacing tiktok-uploader's own: clear pop-ups, wait until Post is enabled, make sure
    nothing covers it, then click it through Playwright. The library's fallback runs a script that fails with
    'Cannot read properties of null' when an overlay hides the button."""
    from .. import job

    S = SELECTORS
    post = page.locator(S["post_button"])
    dismiss_overlays(page)
    deadline = time.time() + UPLOAD_WAIT_S
    last_sweep = time.time()
    while time.time() < deadline:
        try:
            if post.first.get_attribute(S["post_enabled_attr"], timeout=2000) == "false":
                break
        except Exception:  # noqa: BLE001 - not on the page yet, or mid re-render
            pass
        time.sleep(2)
        if time.time() - last_sweep > 10:  # a pop-up can appear while the video is still processing
            dismiss_overlays(page)
            last_sweep = time.time()
    dismiss_overlays(page)  # right before the click
    left = visible_overlay(page)
    if left:
        raise PlatformError(f"TikTok has {left} covering the Post button that couldn't be closed." + sess.shot(page))
    before = set(page_messages(page))
    traffic = _Traffic(page)
    try:
        post.first.scroll_into_view_if_needed(timeout=sess.action_ms)
        post.first.click(timeout=sess.action_ms)
    except Exception as first:  # noqa: BLE001
        dismiss_overlays(page)
        try:
            post.first.click(timeout=sess.action_ms)
        except Exception:  # noqa: BLE001
            raise PlatformError("TikTok's Post button couldn't be clicked: "
                                + str(first).strip().splitlines()[0][:150] + sess.shot(page)) from None
    sess.clicked = True
    job.log("TikTok: pressed Post, waiting for TikTok's answer.")
    try:
        signal = _wait_for_outcome(page, sess, before)
    except PlatformError:
        raise
    except Exception as e:  # noqa: BLE001
        raise NotConfirmed("Lost track of TikTok after pressing Post: " + str(e).strip().splitlines()[0][:150]) from None
    finally:
        sess.post_shot(page)  # what TikTok showed, success or not
        traffic.report(job.log)
        sess.accepted = traffic.accepted
    sess.confirmed = True
    job.log(f"TikTok: after Post it showed: {signal}")


class _Traffic:
    """Notes what TikTok's servers answer once Post is pressed, for the journal. Only the method, host and path
    are kept, never query strings, headers or cookies, plus TikTok's own status_code and status_msg."""

    def __init__(self, page):
        self.pending: dict = {}
        self.done: list = []
        self.failed: list = []
        self.accepted = False  # TikTok's publish request answered status_code 0
        try:
            page.on("request", self._request)
            page.on("response", self._response)
            page.on("requestfailed", self._failed)
        except Exception:  # noqa: BLE001 - notes are optional
            pass

    def _request(self, request):
        url = urlparse(request.url)
        if request.method == "POST" and PUBLISH_PATH.search(url.path):
            self.pending[request] = f"{url.hostname}{url.path}"

    def _response(self, response):
        where = self.pending.pop(response.request, None)
        if where:
            self.done.append((where, response))

    def _failed(self, request):
        where = self.pending.pop(request, None)
        if where:
            self.failed.append((where, request.failure))

    def report(self, log) -> None:
        lines: list[str] = []
        for where, response in self.done[-20:]:
            extra = ""
            try:
                body = response.json()
                extra = "".join(f" {k}={str(body[k])[:120]}" for k in ("status_code", "status_msg") if k in body)
            except Exception:  # noqa: BLE001 - not JSON, or already gone
                pass
            lines.append(f"POST {where} -> {response.status}{extra}")
            if "/project/post/" in where and response.status == 200 and " status_code=0" in extra:
                self.accepted = True
        lines += [f"POST {where} failed: {why}" for where, why in self.failed[-5:]]
        lines += [f"still waiting for an answer: POST {where}" for where in list(self.pending.values())[-5:]]
        for line in list(dict.fromkeys(lines)) or ["no publish request was seen after Post"]:
            log(f"TikTok network: {line}")


class _Attempt(SimpleNamespace):
    """State of one upload attempt: what the browser session needs and what went wrong in the library."""
    clicked = False       # Post was pressed, so a retry could post the video twice
    confirmed = False     # TikTok showed a success signal
    posted_shot = ""
    accepted = False      # TikTok's server answered the publish request with status_code 0

    def post_shot(self, page) -> None:
        """One tiktok-posted-<time>.png per attempt, success or failure. The newest ten are kept."""
        if self.posted_shot:
            return
        from .. import job

        self.posted_shot = save_debug_screenshot(page, "tiktok-posted")
        if self.posted_shot:
            job.log(f"TikTok: screenshot of this attempt: data/debug/{self.posted_shot}")

    def shot(self, page) -> str:
        """Save a debug screenshot (once per attempt) and return ' (screenshot: data/debug/name)' or ''."""
        if not self.shots:
            name = save_debug_screenshot(page, "tiktok")
            if name:
                self.shots.append(name)
        return f" (screenshot: data/debug/{self.shots[-1]})" if self.shots else ""


def _classify(exc: Exception) -> PlatformError:
    text = f"{type(exc).__name__}: {exc}"
    if re.search(r"InsufficientAuth|Authentication failed|sessionid", text):
        return CookieExpired(EXPIRED)
    if re.search(r"Executable doesn't exist|playwright install", text):
        return Permanent(NO_BROWSER)
    return PlatformError("TikTok login check failed: " + str(exc).strip().splitlines()[0][:200])


class TikTok(Platform):
    key = "tiktok"
    name = "TikTok"
    kinds = ("reel",)
    browser = True
    can_test = True
    cookie_domains = DOMAINS
    cookie_names = LOGIN_COOKIES
    test_warning = ("TikTok's page is automated and the Only you setting can't be double checked. "
                    "If TikTok has changed its page, the test could end up public.")

    def enabled(self, cfg: dict) -> bool:
        return bool(cfg.get("tiktok_enabled"))

    def make_caption(self, cfg: dict, quote: str, author: str, default: str) -> str:
        template = (cfg.get("tiktok_caption_template") or "").strip()
        text = default
        if template:
            try:
                text = template.format(quote=quote, author=author, hashtags=cfg.get("hashtags", ""))
            except (KeyError, IndexError, ValueError):
                pass
        return fit_description(text)

    def post(self, video_path: Path, caption: str, cfg: dict, private: bool = False) -> str:
        from .. import job

        if not cookie_store.exists(self.key):
            raise CookieExpired("TikTok has no cookies saved. Paste an export in the Platforms tab.")
        wide, high, seconds = probe_video(video_path)
        if high <= wide:
            raise PlatformError("TikTok needs a vertical video.")
        return with_retry(lambda: self._upload_once(video_path, caption, private, cfg), log=job.log)

    def _upload_once(self, video_path: Path, caption: str, private: bool, cfg: dict) -> str:
        from tiktok_uploader.upload import TikTokUploader

        from .. import job

        uploader = None
        with _quiet_library() as messages, _light_browser(cfg) as sess:
            try:
                uploader = TikTokUploader(cookies=str(cookie_store.path_for(self.key)), headless=True, browser="chromium")

                def authenticate(page):
                    try:
                        _check_login(page, sess.action_ms)
                    finally:
                        for light in sess.lights:  # the upload itself gets the full page
                            light.off()
                    return page

                uploader.auth.authenticate_agent = authenticate
                try:
                    uploader.page  # starts the browser and logs in with the cookies
                except PlatformError:
                    raise
                except Exception as e:  # noqa: BLE001
                    raise _classify(e) from None
                try:  # what is in Studio now, so a new video can be told apart afterwards
                    baseline = open_studio(uploader.page, caption_snippet(caption))
                except CookieExpired:
                    raise
                except Exception as e:  # noqa: BLE001
                    baseline = None
                    job.log("TikTok: couldn't read Studio before uploading: " + str(e).strip().splitlines()[0][:150])
                started = time.time()
                video = {"path": str(video_path), "description": caption,
                         "visibility": "only_you" if private else "everyone"}
                failed = uploader.upload_videos([video])
                if failed:
                    swallowed = sess.errors[-1] if sess.errors else None
                    if isinstance(swallowed, PlatformError):  # ours, with its own clear message
                        raise swallowed
                    why = str(swallowed).strip().splitlines()[0] if swallowed else (messages[-1] if messages else "no reason given")
                    if re.search(r"InsufficientAuth|log ?in", why, re.IGNORECASE):
                        raise CookieExpired(EXPIRED)
                    raise PlatformError("TikTok didn't accept the upload: " + why[:200])
                if not sess.confirmed:  # never call it posted without having seen TikTok say so
                    raise PlatformError("The Post step never ran, so nothing was posted.")
                found = verify_in_studio(uploader.page, caption, baseline, started, sess.accepted)
                job.log(f"TikTok: confirmed, {found}.")
                return ("uploaded privately, " if private else "uploaded, ") + found
            except Exception as e:  # noqa: BLE001
                err = e if isinstance(e, PlatformError) else _classify(e)
                if sess.clicked and not isinstance(err, Permanent):
                    err = NotConfirmed(str(err))  # no retry: the video may already be there
                self._screenshot(uploader, err, sess)
                raise err from None
            finally:
                if uploader is not None:
                    page = getattr(uploader, "_page", None)
                    if page is not None:
                        sess.post_shot(page)  # attempts that never reached Post get one too
                    uploader.close()

    def _screenshot(self, uploader, err: Exception, sess) -> None:
        """Every failed attempt leaves a screenshot. One may already exist (taken the moment the library failed,
        or by a navigation timeout), and then that one is named in the message instead of taking another."""
        page = getattr(uploader, "_page", None) if uploader is not None else None
        if page is None and not sess.shots:
            return
        if not sess.shots and not (err.args and "screenshot:" in str(err.args[0])):
            sess.shot(page)
        if isinstance(err, CookieExpired) or (err.args and "screenshot:" in str(err.args[0])) or not sess.shots:
            return  # the expired cookies message stays exactly as the panel shows it
        err.args = (f"{err.args[0]} (screenshot: data/debug/{sess.shots[-1]})",) if err.args else (sess.shots[-1],)
