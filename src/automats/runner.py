"""Sequential MATS execution and local result tracking."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from difflib import get_close_matches
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import select
import shlex
import shutil
import subprocess
import sys
import time

from automats.config import Plan, PlotJob, Settings, STATISTICS, copy_used_recipes


FIGURE_STYLE_VERSION = 11
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)
CHROMIUM_ARGS = ["--disable-blink-features=AutomationControlled"]
CHROMIUM_IGNORE_DEFAULT_ARGS = ["--enable-automation"]
# A dedicated Chrome process is left running between runs so the CAC sign-in can be reused.
# Each OS user gets their own port so one user's run never reuses another user's signed-in Chrome.
CHROME_DEBUG_PORT = 9333 + (os.getuid() % 1000 if hasattr(os, "getuid") else 0)
CHROME_PROFILE = Path.home() / ".cache" / "automats" / "chrome-profile"
CHROME_PATHS = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"]
# HTTP statuses that may appear while the CAC sign-in is still in progress.
AUTH_PENDING_STATUSES = {401, 403, 407}


def chrome_listener(port: int) -> tuple[int, int] | None:
    """Return (pid, uid) of the process listening on the local port, or None if nothing listens."""
    lsof = shutil.which("lsof") or ("/usr/sbin/lsof" if Path("/usr/sbin/lsof").exists() else None)
    if lsof is None:
        raise RunError("Cannot verify who owns the AutoMATS Chrome debugging port: lsof was not found")
    result = subprocess.run([lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpu"],
                            capture_output=True, text=True, check=False)
    pid = uid = None
    for line in result.stdout.splitlines():
        if line.startswith("p") and pid is None:
            pid = int(line[1:])
        elif line.startswith("u") and uid is None:
            uid = int(line[1:])
    return (pid, uid) if pid is not None else None


def owns_chrome(pid: int, uid: int | None, profile: Path) -> bool:
    """True if the process belongs to this OS user and runs the AutoMATS Chrome profile."""
    if hasattr(os, "getuid") and uid != os.getuid():
        return False
    result = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                            capture_output=True, text=True, check=False)
    return f"--user-data-dir={profile}" in result.stdout


def recorded_debug_port(profile: Path) -> int | None:
    """The debugging port Chrome recorded in the profile (it may be stale if Chrome has quit)."""
    try:
        return int((profile / "DevToolsActivePort").read_text(encoding="utf-8").splitlines()[0])
    except (OSError, ValueError, IndexError):
        return None


def profile_in_use(profile: Path) -> bool:
    """True if a live Chrome process holds the profile's singleton lock."""
    try:
        target = os.readlink(profile / "SingletonLock")
        pid = int(target.rsplit("-", 1)[-1])
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def connect_persistent_chrome(manager):
    """Connect to this user's running AutoMATS Chrome, starting it if needed. Returns (browser, reused)."""
    profile = CHROME_PROFILE
    # Chrome records its actual debugging port in the profile, so a Chrome started with an older port is still found.
    recorded = recorded_debug_port(profile)
    for port in dict.fromkeys(port for port in (recorded, CHROME_DEBUG_PORT) if port):
        listener = chrome_listener(port)
        if listener is None:
            continue
        if not owns_chrome(*listener, profile):
            if port == CHROME_DEBUG_PORT:
                raise RunError(f"Port {port} is in use by a process that is not this user's AutoMATS Chrome "
                               f"(PID {listener[0]}); refusing to connect to it")
            continue  # stale recorded port now used by something else
        endpoint = f"http://127.0.0.1:{port}"
        try:
            return manager.chromium.connect_over_cdp(endpoint, timeout=5000), True
        except Exception as error:
            raise RunError(f"Could not connect to the running AutoMATS Chrome at {endpoint}: {error}") from error
    if profile_in_use(profile):
        raise RunError("An AutoMATS Chrome window is already open but AutoMATS cannot connect to it; "
                       "quit that Chrome (Cmd+Q) and run again")
    endpoint = f"http://127.0.0.1:{CHROME_DEBUG_PORT}"
    chrome = (next((path for path in CHROME_PATHS if Path(path).exists()), None)
              or shutil.which("google-chrome") or shutil.which("google-chrome-stable"))
    if chrome is None:
        raise RunError("Google Chrome was not found")
    profile.mkdir(parents=True, exist_ok=True)
    profile.chmod(0o700)
    subprocess.Popen(
        [chrome, f"--remote-debugging-port={CHROME_DEBUG_PORT}", f"--user-data-dir={profile}",
         # Open a blank tab: the first MATS request must be the monitored sign-in navigation, so an
         # HTTP 429 on it is seen and its Retry-After recorded.
         "--no-first-run", "--no-default-browser-check", *CHROMIUM_ARGS, "about:blank"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 30
    while True:
        try:
            return manager.chromium.connect_over_cdp(endpoint, timeout=5000), False
        except Exception as error:
            if time.monotonic() > deadline:
                raise RunError(f"Could not connect to Chrome at {endpoint}: {error}") from error
            time.sleep(0.5)


def set_window_state(page, state: str) -> None:
    session = page.context.new_cdp_session(page)
    try:
        window = session.send("Browser.getWindowForTarget")
        session.send("Browser.setWindowBounds", {"windowId": window["windowId"], "bounds": {"windowState": state}})
    finally:
        session.detach()


def mats_page(context):
    """Reuse the signed-in Chrome's first tab (or open one) at the standard plotting size."""
    pages = [page for page in context.pages if not page.is_closed()]
    page = pages[0] if pages else context.new_page()
    page.set_viewport_size({"width": 1600, "height": 1400})
    return page


def sign_in_to_mats(page, base_url: str, *, show_browser: bool = False, log=print, report=None) -> None:
    """Open the MATS homepage; if not signed in, show Chrome and wait for the CAC sign-in.

    Raises Throttled on HTTP 429, RunError on server or navigation errors, and RunError if Chrome
    is closed while waiting, so callers can record the cooldown and release the run lock.
    """
    from automats.browser import Throttled, discover_applications, retry_after_seconds

    failure = {}
    base = base_url.rstrip("/")

    def on_response(response) -> None:
        if not response.url.startswith(base):
            return
        if response.status == 429:
            failure.setdefault("error", Throttled("MATS returned HTTP 429 during sign-in", retry_after_seconds(
                response.headers.get("retry-after", "0"))))
        elif (response.status >= 400 and response.status not in AUTH_PENDING_STATUSES
              and response.request.resource_type == "document" and response.frame == page.main_frame):
            # 401/403/407 can be part of the CAC handshake; any other HTTP error page is not sign-in.
            failure.setdefault("error", RunError(f"MATS returned HTTP {response.status} at {response.url} "
                                                 "during sign-in"))

    def check() -> None:
        if "error" in failure:
            raise failure["error"]
        browser = page.context.browser
        if page.is_closed() or (browser is not None and not browser.is_connected()):
            raise RunError("Chrome was closed before the MATS sign-in finished")

    def signed_in() -> bool:
        check()
        try:
            links = page.locator("a[href]").evaluate_all(
                "links => links.map(link => ({title:link.textContent.trim(), href:link.href}))")
            return bool(discover_applications(links, base_url))
        except Exception:
            check()
            return False

    from playwright.sync_api import TimeoutError as BrowserTimeout

    page.on("response", on_response)
    try:
        try:
            page.goto(base + "/", wait_until="domcontentloaded", timeout=90000)
        except BrowserTimeout:
            pass  # a CAC prompt can hold the page; keep polling below
        except Exception as error:
            check()
            raise RunError(f"Could not open MATS at {base}/: {str(error).splitlines()[0]}") from error
        deadline = time.monotonic() + 15
        while not signed_in() and time.monotonic() < deadline:
            time.sleep(1)
        if signed_in():
            log("Reusing existing MATS sign-in")
        else:
            if report is not None:
                report("Waiting for CAC sign-in to MATS")
            try:
                set_window_state(page, "normal")
                page.bring_to_front()
            except Exception:
                pass
            watch_stdin = sys.stdin is not None and sys.stdin.isatty()
            print("\nSign in to MATS with your CAC in the Chrome window; continuing automatically once the "
                  "MATS homepage loads" + (" (or press Enter here to continue)." if watch_stdin else "."),
                  file=sys.stderr, flush=True)
            while not signed_in():
                if not watch_stdin:
                    time.sleep(2)
                    continue
                # Wait for Enter without leaving a background reader behind; EOF only stops watching stdin.
                ready, _, _ = select.select([sys.stdin], [], [], 2)
                if ready:
                    if sys.stdin.readline() == "":
                        watch_stdin = False
                    else:
                        check()
                        break
    finally:
        try:
            page.remove_listener("response", on_response)
        except Exception:
            pass
    try:
        set_window_state(page, "normal" if show_browser else "minimized")
    except Exception:
        pass


@contextmanager
def run_lock():
    """Hold the AutoMATS run lock so only one process drives MATS (and its shared Chrome tab) at a time."""
    cache = Path.home() / ".cache" / "automats"
    cache.mkdir(parents=True, exist_ok=True)
    lock = cache / "run.lock"
    try:
        descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as error:
        raise lock_error(lock) from error
    try:
        with os.fdopen(descriptor, "w") as stream:
            stream.write(str(os.getpid()))
        yield lock
    finally:
        lock.unlink(missing_ok=True)


def _no_report(message, **details) -> None:
    pass


@contextmanager
def mats_session(manager, settings: Settings, pacer: QueryPacer, *, show_browser: bool = False,
                 log=print, report=_no_report):
    """Yield an UpperAirBrowser on a CAC-signed-in MATS tab of this user's persistent AutoMATS Chrome.

    The caller holds the run lock and owns `pacer`: a persisted cooldown is waited out before MATS is
    contacted, and an HTTP 429 during sign-in is recorded in it. On exit only this process's connection
    is closed; Chrome keeps running, signed in, for the next run.
    """
    from automats.browser import Throttled, UpperAirBrowser

    remaining = pacer.remaining()
    if remaining > 0:
        report(pacer.wait_reason, wait_seconds=remaining)
    pacer.wait_ready()
    report("Connecting to the AutoMATS Chrome session")
    browser, reused = connect_persistent_chrome(manager)
    log("Reusing the running AutoMATS Chrome session" if reused else "Started a new AutoMATS Chrome session")
    try:
        context = browser.contexts[0]
        client = UpperAirBrowser(context, settings.base_url, minimize=not show_browser,
                                 control_waiting_seconds=settings.control_waiting_seconds)
        report("Checking for an existing MATS sign-in")
        client.page = mats_page(context)
        client.page.on("response", client._response)
        try:
            sign_in_to_mats(client.page, settings.base_url, show_browser=show_browser, log=log, report=report)
        except Throttled as error:
            pacer.cooldown(error.retry_after, reason="MATS HTTP 429 rate-limit protection")
            raise
        client.network_error = None  # responses seen during sign-in are not plotting errors
        yield client
    finally:
        report("Leaving Chrome signed in for the next run")
        browser.close()


@contextmanager
def local_chrome(manager, *, show_browser: bool = False, report=_no_report):
    """Yield a context of a fresh local Chrome for work that never contacts MATS; Chrome quits on exit."""
    report("Launching Chrome")
    browser = manager.chromium.launch(
        channel="chrome",
        headless=not show_browser,
        args=CHROMIUM_ARGS,
        ignore_default_args=CHROMIUM_IGNORE_DEFAULT_ARGS,
    )
    try:
        yield browser.new_context(viewport={"width": 1600, "height": 1400}, user_agent=DEFAULT_USER_AGENT)
    finally:
        report("Closing Chrome")
        browser.close()


def fetch_date_range(settings: Settings, model: str, *, application: str = "surface",
                     show_browser: bool = False, log=print):
    """Return the (start, end) UTC date range MATS offers for `model`, or None if it cannot be read.

    Uses the same run lock, pacing state and signed-in Chrome as run_plan. Chrome connection and
    sign-in failures raise RunError, MATS stop conditions raise FatalRunError, and HTTP 429 raises
    Throttled after recording the cooldown. Only non-fatal failures to read the dates return None.
    """
    from automats.browser import Throttled

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise RunError("Playwright is missing; install AutoMATS's declared dependencies first") from error
    with run_lock() as lock:
        pacer = QueryPacer(settings, state_path=lock.parent / "pacing.json")
        with sync_playwright() as manager, \
                mats_session(manager, settings, pacer, show_browser=show_browser, log=log) as client:
            try:
                return client.data_source_date_range(model, application)
            except Exception as error:
                # Stop conditions (HTTP 429/5xx, access denial or challenge) must stop the caller too. One
                # seen on a background request is stored by the client while the page wait times out.
                fatal = error if isinstance(error, FatalRunError) else client.network_error
                if isinstance(fatal, FatalRunError):
                    if isinstance(fatal, Throttled):
                        pacer.cooldown(fatal.retry_after, reason="MATS HTTP 429 rate-limit protection")
                    if fatal is error:
                        raise
                    raise fatal from error
                if client.page.is_closed():
                    raise RunError("Chrome was closed while reading the MATS date range") from error
                log(f"Could not read the MATS date range for {model}: {str(error).splitlines()[0]}")
                return None


def is_png(image: bytes) -> bool:
    return image.startswith(PNG_SIGNATURE) and image.endswith(PNG_END)


def figure_exists(root: Path, relative_path: str) -> bool:
    target = root / relative_path
    try:
        size = target.stat().st_size
        if size < len(PNG_SIGNATURE) + len(PNG_END):
            return False
        with open(target, "rb") as stream:
            if stream.read(len(PNG_SIGNATURE)) != PNG_SIGNATURE:
                return False
            stream.seek(-len(PNG_END), os.SEEK_END)
            return stream.read(len(PNG_END)) == PNG_END
    except OSError:
        return False


class RunError(RuntimeError):
    pass


class FatalRunError(RunError):
    """Unrecoverable or server-wide error that must halt the run immediately."""
    pass


def lock_error(lock: Path) -> RunError:
    header = f"AutoMATS cannot start because the run lock exists: {lock}"
    caution = "Do not remove a lock while a run is active. Do not delete pacing.json or reset cooldown state."
    posix = os.name == "posix"
    quoted = shlex.quote(str(lock)) if posix else f'"{lock}"'
    inspect = f"cat {quoted}" if posix else f"type {quoted}"
    remove = f"rm -- {quoted}" if posix else f"del {quoted}"
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
        if not 0 < pid <= 2147483647:
            raise ValueError("invalid PID")
    except (OSError, ValueError):
        return RunError(
            f"{header}\nThe recorded PID is unreadable; a run may still be starting.\n"
            f"Inspect the lock: {inspect}\nCheck for running AutoMATS processes before doing anything else.\n"
            f"Only after confirming no run or previous server query remains, remove the stale lock: {remove}\n"
            f"Then rerun your original command. {caution}"
        )
    check = f"ps -p {pid} -o pid=,comm=,etime=" if posix else f'tasklist /FI "PID eq {pid}"'
    alive = None
    if posix:
        try:
            os.kill(pid, 0)
            alive = True
        except ProcessLookupError:
            alive = False
        except (PermissionError, OSError):
            alive = True
    if alive is not False:
        return RunError(
            f"{header}\nRecorded PID: {pid}; the process is active or its status cannot be safely confirmed.\n"
            f"Inspect it: {check}\nWait for the original run to finish, or stop it with Ctrl+C in its terminal.\n"
            f"If the PID no longer exists, confirm any previous server query has finished before removing the stale lock.\n{caution}"
        )
    return RunError(
        f"{header}\nRecorded PID {pid} no longer exists; the lock appears stale.\n"
        f"Verify: {check}\nConfirm no other AutoMATS run is active and any previous server query has finished "
        f"(allow at least five minutes after an uncertain submission).\n"
        f"Only then remove this lock: {remove}\nThen rerun your original command; saved figures are retained.\n{caution}"
    )


class ResolutionError(RunError):
    def __init__(self, parameter: str, requested: str, options: list[str], matches: list[str]):
        self.missing = not matches
        if parameter in {"model", "data-source"}:
            subject = f"Experiment/model {requested!r}"
        elif parameter == "parameter":
            subject = f"MATS setting name {requested!r}"
        elif parameter == "plot_type":
            subject = f"Plot type {requested!r}"
        elif parameter == "application":
            subject = f"MATS application {requested!r}"
        else:
            subject = f"Setting {parameter!r}, value {requested!r}"
        if matches:
            detail = f"is ambiguous; matching choices: {matches[:8]}"
        else:
            detail = "does not exist in the available choices or configured aliases"
            if parameter in {"model", "data-source"}:
                detail = "is unavailable; an exact model identifier is required"
            if len(options) <= 8:
                detail += f"; available choices: {options}"
            else:
                suggestions = get_close_matches(requested, options, n=8, cutoff=0)
                detail += f"; closest available choices (suggestions only, {len(options)} total): {suggestions}"
        super().__init__(f"{subject} {detail}. No automatic substitution was made.")


def resolve_option(requested: str, options: list[str], parameter: str,
                   aliases: dict[str, str] | None = None, *, partial: bool = True) -> str:
    matches = [option for option in options if option.casefold() == requested.casefold()]
    strict = not partial or parameter in {"model", "data-source"}
    if not matches and not strict:
        normalize = lambda value: re.sub(r"[\s_-]+", "", value.casefold())
        target = (aliases or {}).get(requested.casefold(), requested)
        matches = [option for option in options if normalize(option) == normalize(target)]
        if not matches:
            matches = [option for option in options if normalize(target) in normalize(option)]
    if len(matches) == 1:
        return matches[0]
    raise ResolutionError(parameter, requested, options, matches)


def validate_effective_curves(curves: list[dict], effective: list[dict]) -> None:
    if len(curves) != len(effective):
        raise RunError("MATS did not add every requested curve")
    for curve, expected in zip(curves, effective):
        for parameter, value in expected.items():
            actual = curve.get(parameter)
            if actual != value and actual != [value] and value != [actual]:
                raise RunError(f"Curve {expected.get('label')}: {parameter} differs from accepted value {value!r}")


def validate_curves(job: PlotJob, curves: list[dict], models: list[str]) -> None:
    if len(curves) != len(job.curves) or len(models) != len(job.curves):
        raise RunError("MATS did not add every requested experiment/statistic curve")
    for specification, curve, model in zip(job.curves, curves, models):
        expected = {"label": specification.label, "data-source": model,
                    "database": job.truth, "region-type": "Predefined region",
                    "region": job.region, "variable": job.variable,
                    "statistic": STATISTICS[specification.statistic], "curve-dates": job.mats_dates,
                    "top": "1", "bottom": "1000", "valid-time": "unused"}
        for parameter, value in expected.items():
            if curve.get(parameter) != value:
                raise RunError(f"Curve {specification.label}: {parameter} differs from requested value {value!r}")
        leads = curve.get("forecast-length")
        if leads != str(specification.lead) and leads != [str(specification.lead)]:
            raise RunError(f"Curve {specification.label}: wrong forecast lead {leads!r}")


def _atomic_write(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(content)
    temporary.replace(path)


class ResultStore:
    def __init__(self, root: Path, base_url: str):
        self.root = root
        self.base_url = base_url
        self.path = root / ".automats-state.json"
        try:
            self.state = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self.state = {"results": {}, "next_request_at": 0}
        except (ValueError, OSError) as error:
            raise RunError(f"Cannot read resume state: {error}") from error
        if not isinstance(self.state, dict) or not isinstance(self.state.get("results"), dict):
            raise RunError("Invalid resume state")

    def flush(self) -> None:
        _atomic_write(self.path, json.dumps(self.state, indent=2).encode())

    def completed(self, job: PlotJob, *, current_style: bool = True, effective: dict | None = None) -> bool:
        record = self.state["results"].get(job.relative_path, {})
        if not isinstance(record, dict):
            return False
        if current_style:
            if record.get("figure_style_version") != FIGURE_STYLE_VERSION:
                return False
            recorded_style = record.get("header_style")
            if not isinstance(recorded_style, list) or len(recorded_style) != 2:
                return False
            if any(type(v) not in (int, float) for v in recorded_style):
                return False
            if [float(v) for v in recorded_style] != [
                float(job.description_font_size), float(job.legend_font_size)
            ]:
                return False
            expected_labels = [entry.name for entry in job.legend_entries]
            recorded_labels = record.get("legend_labels")
            if recorded_labels is None:
                recorded_exps = record.get("configuration", {}).get("experiments", [])
                recorded_labels = [
                    e.get("short_name") or e.get("name")
                    for e in recorded_exps
                    if isinstance(e, dict) and e.get("name")
                ]
                if len(job.leads) > 1 and len(recorded_labels) == 1:
                    recorded_labels = [f"{recorded_labels[0]} f{lead:03d}h" for lead in job.leads]
            if recorded_labels != expected_labels:
                return False
        if record.get("fingerprint") != job.fingerprint or record.get("base_url") != self.base_url:
            return False
        if effective is not None and record.get("mats", {}).get("effective_settings") != effective:
            return False
        try:
            image = (self.root / job.relative_path).read_bytes()
        except OSError:
            return False
        return is_png(image) and sha256(image).hexdigest() == record.get("sha256")

    def save(self, job: PlotJob, image: bytes, metadata: dict) -> None:
        if not is_png(image):
            raise RunError("Plotly did not return a PNG image")
        _atomic_write(self.root / job.relative_path, image)
        self.state["results"][job.relative_path] = {
            "fingerprint": job.fingerprint, "base_url": self.base_url,
            "figure_style_version": FIGURE_STYLE_VERSION,
            "header_style": [job.description_font_size, job.legend_font_size],
            "legend_labels": [entry.name for entry in job.legend_entries],
            "sha256": sha256(image).hexdigest(), "configuration": asdict(job),
            "mats": metadata,
        }
        self.flush()


class QueryPacer:
    def __init__(self, settings: Settings, clock=time.monotonic, wait=time.sleep,
                 state_path: Path | None = None, wall_clock=time.time):
        self.settings = settings
        self.clock = clock
        self.wait = wait
        self.wall_clock = wall_clock
        self.state_path = state_path
        self.next_start = 0.0
        self.wait_reason = "Minimum wait between plots"
        if state_path and state_path.exists():
            try:
                state = json.loads(state_path.read_text(encoding="utf-8"))
                deadline = state["next_request_at"]
                self.next_start = self.clock() + max(0, deadline - self.wall_clock())
                reason = state.get("reason")
                self.wait_reason = reason if isinstance(reason, str) and reason else "Previous run pacing deadline (reason not recorded)"
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise RunError(f"Cannot read request pacing state: {error}") from error

    def _persist(self) -> None:
        if self.state_path:
            deadline = self.wall_clock() + max(0, self.next_start - self.clock())
            _atomic_write(self.state_path, json.dumps({"next_request_at": deadline, "reason": self.wait_reason}).encode())

    def remaining(self) -> float:
        return max(0, self.next_start - self.clock())

    def wait_ready(self) -> None:
        while self.clock() < self.next_start:
            self.wait(self.next_start - self.clock())

    def before_query(self) -> None:
        self.wait_ready()
        self.next_start = self.clock() + self.settings.inter_plot_waiting_seconds
        self.wait_reason = "Minimum wait between plots"
        self._persist()

    def after_plot(self) -> None:
        deadline = self.clock() + self.settings.inter_plot_waiting_seconds
        if deadline >= self.next_start:
            self.next_start = deadline
            self.wait_reason = "Minimum wait between plots"
        self._persist()

    def cooldown(self, retry_after: float = 0, *, reason: str = "MATS server throttling cooldown") -> None:
        delay = max(self.settings.cooldown_seconds, retry_after)
        deadline = self.clock() + delay
        if deadline >= self.next_start:
            self.next_start = deadline
            self.wait_reason = reason
        self._persist()


def run_plan(plan: Plan, output: Path, limit: int | None = None, headless: bool = True,
             log=print, *, metadata_only: bool = False, show_browser: bool = False, status=None,
             update: bool = False, failures: list[tuple[PlotJob, str]] | None = None) -> int:
    def report(message, completed=None, total=None, wait_seconds=None):
        if status is not None:
            try:
                details = {"completed": completed, "total": total}
                if wait_seconds is not None:
                    details["wait_seconds"] = wait_seconds
                status(message, **details)
            except (OSError, ValueError):
                pass

    report("Initializing browser automation")
    from automats.browser import FatalRunError as BrowserFatalRunError, Throttled, annotate_image

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise RunError("Playwright is missing; install AutoMATS's declared dependencies first") from error
    report("Checking the run lock")
    with run_lock() as lock:
        report("Reading previous figure metadata")
        store = ResultStore(output, plan.settings.base_url)
        copy_used_recipes(plan, output)
        pacer = QueryPacer(plan.settings, state_path=lock.parent / "pacing.json")
        jobs = [job for job in plan.jobs if not metadata_only or
                (not store.completed(job) and store.completed(job, current_style=False))]
        if not jobs:
            report("No figures need processing", completed=0, total=0)
            log("No cached figures need a metadata refresh" if metadata_only else
                "No figures requested")
            return 0
        if not update and not metadata_only:
            existing_count = sum(1 for job in jobs if figure_exists(output, job.relative_path))
            if existing_count == len(jobs):
                report("All figures already exist", completed=len(jobs), total=len(jobs))
                log(f"All {len(jobs)} figures already exist in {output}; skipping MATS queries (use --update to regenerate)")
                return 0
        report("Starting browser automation", completed=0, total=len(jobs))
        # MATS runs use the persistent Chrome (visible for the CAC sign-in, minimized afterwards; the headless
        # option does not apply to them). Metadata-only runs never contact MATS and use a throwaway Chrome.
        with sync_playwright() as manager, ExitStack() as session:
            if metadata_only:
                context = session.enter_context(local_chrome(manager, show_browser=show_browser, report=report))
            else:
                client = session.enter_context(mats_session(manager, plan.settings, pacer, show_browser=show_browser,
                                                            log=log, report=report))
                try:
                    browser_info = client.page.evaluate("""
                        () => ({
                            webdriver: navigator.webdriver,
                            userAgent: navigator.userAgent,
                            visibility: document.visibilityState
                        })
                    """)
                    # log(f"Browser diagnostics: {browser_info}")  # gge.debug
                except Exception as error:
                    log(f"Browser diagnostics unavailable: {error}")
                client.network_error = None
            saved = 0
            skipped_failed = 0
            for index, job in enumerate(jobs, 1):
                if limit is not None and saved >= limit:
                    break
                label = Path(job.relative_path).name
                if not update and not metadata_only and figure_exists(output, job.relative_path):
                    report(f"Skipping existing figure: {label}", completed=index, total=len(jobs))
                    log(f"[{index}/{len(jobs)}] Skip existing: {job.relative_path}")
                    continue
                report(f"Preparing {label}", completed=index - 1, total=len(jobs))
                if metadata_only:
                    report(f"Updating local image metadata: {label}")
                    log(f"[{index}/{len(jobs)}] Add metadata locally: {job.relative_path}")
                    page = context.new_page()
                    try:
                        image = (output / job.relative_path).read_bytes()
                        metadata = dict(store.state["results"][job.relative_path]["mats"])
                        metadata.pop("disclaimer", None)
                        image, metadata["figure"] = annotate_image(
                            page, job, image, metadata.get("figure"),
                            effective_settings=metadata.get("effective_settings"),
                            plotted_curves=metadata.get("curves"),
                            plot_params=metadata.get("plot_params"),
                        )
                        store.save(job, image, metadata)
                        saved += 1
                        report(f"Updated {label}", completed=index)
                    finally:
                        page.close()
                    continue
                submitted = False
                query_pending = False
                try:
                    for attempt in range(1, plan.settings.max_attempts + 1):
                        remaining = pacer.remaining()
                        if remaining > 0:
                            report(pacer.wait_reason, wait_seconds=remaining)
                        pacer.wait_ready()
                        report(f"Preparing MATS controls and validating curves: {label}")
                        try:
                            client.prepare(job)
                            break
                        except Throttled as error:
                            pacer.cooldown(error.retry_after, reason="MATS HTTP 429 rate-limit protection")
                            if attempt == plan.settings.max_attempts:
                                raise
                            log(f"{error}; cooling down before retrying page preparation")
                    remaining = pacer.remaining()
                    if remaining > 0:
                        report(pacer.wait_reason, wait_seconds=remaining)
                    pacer.before_query()
                    log(f"[{index}/{len(jobs)}] {job.relative_path}")
                    report(f"Querying MATS and exporting image: {label}")
                    submitted = True
                    query_pending = True
                    image, metadata = client.plot(job)
                    query_pending = False
                    report(f"Saving PNG and metadata: {label}")
                    store.save(job, image, metadata)
                    saved += 1
                    pacer.after_plot()
                    report(f"Saved {label}", completed=index)
                except (FatalRunError, BrowserFatalRunError) as error:
                    if isinstance(error, Throttled):
                        pacer.cooldown(error.retry_after, reason="MATS HTTP 429 rate-limit protection")
                    elif query_pending:
                        pacer.cooldown(reason="Previous submitted query may still be running")
                    if submitted:
                        log("Stopped after a submitted query; no query retries or further plots will be sent")
                    stage = "after submitting a plot query" if submitted else "before submitting this figure's plot query"
                    raise FatalRunError(
                        f"Plot {job.name!r} ({job.application} / {job.plot_type}), figure {job.relative_path!r}: "
                        f"{error} Stopped {stage}; {saved} figure(s) saved during this run are retained."
                    ) from error
                except RunError as error:
                    if submitted and "Query completion is unknown" in str(error):
                        if query_pending:
                            pacer.cooldown(reason="Previous submitted query may still be running")
                        log("Stopped after a submitted query; no query retries or further plots will be sent")
                        raise FatalRunError(
                            f"Plot {job.name!r} ({job.application} / {job.plot_type}), figure {job.relative_path!r}: "
                            f"{error} Stopped after submitting a plot query; {saved} figure(s) saved during this run are retained."
                        ) from error
                    if submitted:
                        pacer.after_plot()
                    reset = getattr(client, "reset", None)
                    if callable(reset):
                        reset()
                    reason = str(error)
                    skipped_failed += 1
                    log(
                        f"[{index}/{len(jobs)}] Skip failed: Plot {job.name!r} "
                        f"({job.application} / {job.plot_type}), figure {job.relative_path!r}: {reason}"
                    )
                    report(f"Skipped failed figure: {label}", completed=index)
                    if failures is not None:
                        failures.append((job, reason))
                    continue
                except BaseException:
                    if query_pending:
                        pacer.cooldown(reason="Previous submitted query may still be running")
                    if submitted:
                        log("Stopped after a submitted query; no query retries or further plots will be sent")
                    raise
            if skipped_failed:
                log(f"Completed with {skipped_failed} skipped failed figure(s); {saved} figure(s) saved during this run")
                report(f"Run complete: {saved} figure(s) saved, {skipped_failed} failed")
            else:
                report(f"Run complete: {saved} figure(s) saved")
            return saved
