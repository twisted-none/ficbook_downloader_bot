"""Bounded Cloudflare handling shared by both Docker browser services."""
import time


def click_checkbox(page):
    """Locate the visible widget before sending input to its X11 window."""
    from Xlib import X, display
    from Xlib.ext import xtest

    box = None
    wrapper = page.locator('.error-box .main-wrapper')
    if wrapper.count():
        box = wrapper.first.bounding_box(timeout=1000)
        if box:
            box['x'] += max(0, (box['width'] - 300) / 2)
            box['width'] = min(300, box['width'])
    if box is None:
        frame = page.locator('iframe[src*="challenges.cloudflare.com"]')
        if frame.count():
            box = frame.first.bounding_box(timeout=1000)
    if box is None:
        # Closed-shadow Turnstile widgets still have a visible, sized host div.
        box = page.locator('div').evaluate_all("""nodes => {
            for (const node of nodes) {
                const r = node.getBoundingClientRect();
                if (r.width >= 290 && r.width <= 310 && r.height >= 60 && r.height <= 75 &&
                    r.x >= 0 && r.y >= 0 && r.bottom <= innerHeight)
                    return {x:r.x,y:r.y,width:r.width,height:r.height};
            }
            return null;
        }""")
    if not box or box['width'] < 30 or box['height'] < 25:
        return False
    connection = display.Display()
    try:
        windows = []
        root = connection.screen().root
        for window in root.query_tree().children:
            geometry = window.get_geometry()
            if window.get_attributes().map_state == X.IsViewable and geometry.width > 500 and geometry.height > 400:
                windows.append((window, geometry))
        if len(windows) != 1:
            return False
        window, geometry = windows[0]
        viewport = page.evaluate('() => ({width: innerWidth, height: innerHeight})')
        x = round(geometry.x + (geometry.width - viewport['width']) / 2 + box['x'] + 24)
        y = round(geometry.y + geometry.height - viewport['height'] + box['y'] + box['height'] / 2)
        screen = root.get_geometry()
        if not (geometry.x <= x < geometry.x + geometry.width and
                geometry.y <= y < geometry.y + geometry.height and 0 <= x < screen.width and 0 <= y < screen.height):
            return False
        window.set_input_focus(X.RevertToParent, X.CurrentTime)
        xtest.fake_input(connection, X.MotionNotify, x=x, y=y)
        connection.sync()
        time.sleep(.3)
        xtest.fake_input(connection, X.ButtonPress, 1)
        connection.sync()
        time.sleep(.12)
        xtest.fake_input(connection, X.ButtonRelease, 1)
        connection.sync()
        return True
    finally:
        connection.close()


class CloudflareGuard:
    def __init__(self, page, deadline, events=None):
        self.page = page
        self.deadline = deadline
        self.events = events if events is not None else []
        self.status = 0
        self.challenged = False
        self.retry_after = ''
        page.on('response', self.observe)

    def observe(self, response):
        if response.frame == self.page.main_frame and response.request.is_navigation_request():
            self.status = response.status
            self.challenged = response.headers.get('cf-mitigated', '').lower() == 'challenge'
            self.retry_after = response.headers.get('retry-after', '')[:128]

    def active(self):
        try:
            return self.challenged or self.page.title().strip().lower() in {
                'just a moment...', 'attention required! | cloudflare', 'подождите...',
            }
        except Exception as error:
            if 'Execution context was destroyed' not in str(error):
                raise
            return True

    def record(self, stage, event, started, clicks):
        if len(self.events) < 40:
            self.events.append(dict(stage=stage, event=event, http_status=self.status, clicks=clicks,
                                    duration_ms=round((time.monotonic() - started) * 1000)))

    def wait(self, stage, complete=None):
        if not self.active():
            return True
        started = time.monotonic()
        end = min(self.deadline, started + 90)
        next_click = started + 8
        clicks = 0
        self.record(stage, 'started', started, clicks)
        while time.monotonic() < end:
            if complete is not None and complete():
                self.record(stage, 'completed', started, clicks)
                return True
            if self.status == 429 or not self.active():
                self.record(stage, 'completed', started, clicks)
                return True
            if time.monotonic() >= next_click:
                try:
                    if click_checkbox(self.page):
                        clicks += 1
                        self.record(stage, 'clicked', started, clicks)
                except Exception as error:
                    if type(error).__name__ != 'TimeoutError' and 'Execution context was destroyed' not in str(error):
                        raise
                next_click = time.monotonic() + 12
            self.page.wait_for_timeout(500)
        self.record(stage, 'timeout', started, clicks)
        return False
