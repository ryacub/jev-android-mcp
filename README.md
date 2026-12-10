# Jev Android MCP

Local, accessibility-first Android emulator control for any configured Android
application. The server observes the UIAutomator hierarchy and exposes bounded
MCP tools; Jev chooses one operation and one observed target per loop step.

## Target

- App: configured with `ANDROID_APP_PACKAGE`
- AVD: any online Android emulator
- Transport: local stdio
- Observation: UIAutomator/accessibility hierarchy only
- Screenshots: never sent to a model; `android_screenshot` saves one to a host path as evidence

## Development

```bash
uv sync --group dev
uv run pytest
uv run ruff check .
uv run mypy src
uv run jev-android-mcp
```

`android_observe` returns indexed accessibility state. By default it is
compact: actions with their labels, plus `screen_text`, the visible text of the
screen. Pass `detail="full"` to get every node. `android_act`, `android_run`,
and the tools below take the same `detail` argument.

`android_act` executes one action from that exact observation ID, including
taps, text entry, scroll, Enter, Back, Home, and fixed portrait/landscape
rotation. `scroll_direction` names the finger movement: `up`, `down`, `left`,
or `right`. `DRAG` is offered on sliders (`android.widget.SeekBar`) and
scrollable nodes. It moves one finger from `drag_from` to `drag_to` over
`drag_ms` milliseconds (100 to 5000, default 800). Each point is `[x, y]` as
fractions of the node bounds, so `drag_from=[0, 0.5], drag_to=[1, 0.5]` drags a
horizontal slider from its start to its end, and `drag_from=[0.98, 0.02]` presses
near the top of a list's right edge, where a fast-scroll handle sits.

`GESTURE` is offered on sliders, scrollable nodes, and video surfaces. It runs a
list of steps in one device shell, so the timing between steps holds even when
an observation takes two seconds. Points are node-bound fractions, as in `DRAG`:

- `{"down": [x, y]}`, `{"move": [x, y], "ms": 300}`, `{"up": true}` for one finger.
- `{"hold": ms}` waits with the finger down or up.
- `{"tap": [x, y]}` taps once, so two taps 120 ms apart make a double tap.
- `{"wheel": n, "at": [x, y]}` sends mouse-wheel notches. A negative `n` reveals
  content below; a positive `n` reveals content above.

A gesture has at most 50 steps and 10 seconds of moves and holds, and must end
with the finger up. Each `input` call costs about 20 ms on an emulator, so a
`move` takes about twice its `ms`. Examples:

- Double-tap seek on the right of a video: `[{"tap": [0.85, 0.5]}, {"hold": 120}, {"tap": [0.85, 0.5]}]`.
- Grab a fast-scroll handle that shows only after a scroll:
  `[{"wheel": -1}, {"hold": 700}, {"down": [0.967, 0.21]}, {"hold": 150}, {"move": [0.967, 0.95], "ms": 3000}, {"up": true}]`.
  Wait for the wheel animation to end before the down step; a handle that rejects
  drags while the list scrolls passes the drag to the list.
  One large wheel count keeps animating after the list stops at its end, and
  later notches merge into it, so send small counts.

To check a short-lived toast, pass `toast_timeout_seconds=3` to
`android_act` for an app tap or long press. Jev listens before the action and
returns the first matching toast text from the target package under `toast`.
`not_observed` means no matching event arrived within the wait. `unavailable`
means the event stream ended after the action. If Jev cannot start the stream,
the action returns an error before sending input. This prototype supports
single-line toast events on Android versions with `uiautomator events`.
It returns accessibility evidence and takes no screenshot.

The hierarchy comes from `uiautomator dump --windows`. Popups of the active app
that do not take focus, such as an editable dropdown menu, are separate windows
that a plain dump leaves out. The server adds each one above the active window as
extra children of the root, so existing node paths do not change. A
picture-in-picture window is left out, because it already shows as its own node.
If the device does not support `--windows`, the server falls back to a plain dump.

By default the hierarchy comes from a persistent uiautomator2 server instead
(`uiautomator2` Python package). The first capture on a device pushes and starts
the server, which takes about two seconds. Later captures take about 0.1 to 0.2
seconds, against about 3 seconds for the stock dump. uiautomator2 reports every
window root but no active flag, so Jev takes a second dump of the active window
alone and treats the other roots of the same app as popups. If uiautomator2 fails,
Jev first drops the handle and reconnects once, in case another tool killed the
server. If that also fails, Jev logs a warning, uses the stock dump, and does not
retry for 60 seconds. Set
`JEV_CAPTURE_BACKEND=stock` to always use the stock dump. Toast capture stops the
server first, because the device allows one UiAutomation connection. The next
capture restarts it.

Use `PRESS_ENTER` after `TYPE_TEXT` when the focused field submits
through the keyboard action. A picture-in-picture window of a configured app
appears as a node with tap, `EXPAND_PIP`, and `DISMISS_PIP` actions. PiP
dismissal uses the Android phone menu layout. Check the returned observation to
confirm the window disappeared.

Use `RECENTS` to open Android Recents. On supported Launcher3 layouts,
`SWIPE_AWAY_TASK` swipes the selected visible task card. It checks that the
card still matches the observation before swiping.

`android_press_key` sends one allowlisted key, such as `SPACE`, `DEL`, a D-pad
key, or a media key, and can repeat it. It also needs a current observation ID.
`android_open_uri` opens a deep link with a VIEW intent limited to a configured
package, so no other app can receive it. `android_wait_for` polls until a text
appears, or with `absent=true` until it is gone, and returns an observation that
`android_act` accepts.
## Run a known flow in one call

`android_steps` runs a list of steps on the server, so a flow you already know
costs one tool call instead of one per step. Each step reads the screen, finds its
target, acts, and waits for the screen to change.

```json
[{"tap": "More"}, {"tap": "Settings"}, {"tap": "Data and storage"},
 {"expect": "Create backup"}, {"back": true}, {"back": true},
 {"tap": "Library"}, {"expect": "All (16)"}]
```

Steps: `tap` (optional `index`, 0-based in screen order, and `long`), `type` with
`into`, `scroll_until` (at most 10 swipes, `direction` as in `android_act`),
`back`, `key` (`ENTER` or any `android_press_key` key), `expect`, `expect_absent`,
`wait_for` (optional `timeout`), and `open_uri`.

Labels must match the full text or content description. A label inside a
clickable row taps that row. There is no substring match. If no target matches,
or several do and no `index` is set, the step fails and lists the labels to
choose from. With `stop_on_failure` (the default) the later steps are `skipped`.
A foreground app outside `ANDROID_APP_PACKAGE` always stops the run.

Targets can also be chosen by `id` (resource id, or the part after `:id/`), by
`class` (full or simple name), and by the state flags `checked`, `enabled`,
`selected`, `focused`, `clickable`. A step may use `id` or `class` with no label.
With a label and a state, the target is a node in that label's row (its nearest
clickable or checkable ancestor and everything under it), so
`{"expect": "Incognito mode", "checked": false}` reads that row's switch. The
state is only as good as what the app exposes: a Compose switch without toggle
semantics reports no `checked` state. `tap`, `type`, and `scroll_until` wait up to
`wait` seconds (default 2, 0 turns it off) for a missing target before they fail;
`expect` waits only when given `wait`. `{"type": "...", "into": "...", "submit":
true}` presses Enter after typing.

`{"screenshot": "/tmp/name.png"}` and the `android_screenshot` tool write a PNG
to the host and return only the path, size, and sha256, never image data. The
path must end in `.png` and sit under `/tmp` or `JEV_SCREENSHOT_DIR`.

After each input, Jev waits on the device until the UI is idle, then hashes the
active window alone and repeats until that hash differs from before and repeats
once, with a 3 second limit (`"settle": seconds` on a step changes the limit).
Only then does it take one full capture, which the next step reuses. Each step
reports `ui`: `changed`, `unchanged`, or `unstable`. A step that leaves the screen
alone is not a failure, but it waits out the limit. Without uiautomator2 the wait
polls full captures. The pinned-window check runs once per call, and again after
`back` and `open_uri`. `scroll_until` swipes up to `max_swipes` times (default 10,
at most 100), with one idle wait and one capture per swipe. A uiautomator2
server-side scroll-to was tried and left out: on the Settings list it scanned for
about 10 seconds and found nothing. Pass `animations="off"` to set the three
system animation scales to 0 for the call; the old values are restored at the end.
The result holds per-step `status` and `ms`, `failures` with their candidates,
`total_ms`, and the final observation, which `android_act` accepts.
`android_act` takes the same wait with
`wait_seconds="auto"`.

`android_run` runs a bounded Jev loop. It independently verifies Home and
orientation goals. Callers can supply application-specific completion checks
through `run_jev`.
Each run resolves its selected provider credentials once. Run traces include
decision, text-helper, action, wait, and post-action capture/parse timings; the
initial credential and hierarchy capture/parse timings appear in
`setup_timings_ms`.
`android_reset` requires `confirm=true` because it clears the configured app's
data. The configured app and known Android system surfaces are allowed; other
packages are rejected.

Before a test, call `android_preflight` to check whether the device finished
booting and whether the configured app is installed. It reports `booting`,
`package_missing`, or `ready`, along with the installed version name and code.
Set `include_apk_sha256=true` to hash the installed base and split APKs on the
device. Compare the base hash with the APK you plan to test. Pass `serial`
when more than one device is online.

Configure the apps under test before starting the server. The value is one
package or a comma-separated list. The first package is the default for
`android_launch`, `android_reset`, `android_logcat`, and `android_preflight`. Each
takes a `package` argument from the list.

```bash
export ANDROID_APP_PACKAGE=com.example.app,com.example.app.dev
```

When the foreground app is not in the list, `android_observe` returns an error
that names the foreground package and the configured list.

For the Jev loop, OpenRouter is the default provider when configured:

```bash
export TYPESAFE_API_KEY=...
export TYPESAFE_MODEL=jev-latest
```

The TypeSafe key can also be stored as a `typesafe` API-key entry in the
Pi-compatible `auth.json`, or as the exact macOS Passwords/Keychain item named
`TYPESAFE_API_KEY`.

Select the backend explicitly with `JEV_BACKEND=openrouter` or
`JEV_BACKEND=typesafe`. The default `JEV_BACKEND=auto` prefers OpenRouter and
falls back to TypeSafe, so both keys can remain configured.

It uses the Luna family with high reasoning by default and keeps the same
operation and observed-target validation:

```bash
export OPENROUTER_API_KEY=...
export OPENROUTER_DECISION_MODEL=openai/gpt-5.6-luna
export OPENROUTER_REASONING_EFFORT=high
```

Provider lookup follows the local Pi convention: a `0600`
`~/.pi/agent/auth.json` entry under `openrouter` is used first, then
`OPENROUTER_API_KEY`, then the exact macOS Passwords/Keychain item named
`OPENROUTER_API_KEY`; TypeSafe follows the same order with `typesafe` and
`TYPESAFE_API_KEY`. Set `PI_CODING_AGENT_DIR` to use another Pi auth directory.
Literal and environment-backed auth-file keys are supported. The Pi macOS
form `!security find-generic-password ...` is supported through an allowlisted,
non-shell Keychain invocation; arbitrary auth-file commands are rejected.

`TYPE_TEXT` can use an explicit `text_by_resource_id` mapping on `android_run`;
the resource ID must identify one currently focused editable field. This avoids
the separate text-generation request. If no caller value is supplied, the
optional OpenRouter helper model (`inception/mercury-2.5`, configurable with
`OPENROUTER_TEXT_MODEL`) can provide a value from the goal. Supplied values are
not added to per-step trace fields, although visible text can appear in normal
observations and the returned final observation. The `wait_seconds` argument
defaults to 0.5 and can be set from 0 through 5 seconds.

The MCP process must keep stdout reserved for protocol traffic. Diagnostics
belong on stderr through Python logging.

For MCP Inspector development, launch the installed module rather than loading
the file directly so package imports remain valid:

```bash
uv run mcp dev -e . src/jev_android_mcp/server.py
```

The Python entry point is intentionally small so the same observation and
action seams can later be timed against a Codex Luna-high decision baseline.

The read-only matched-decision benchmark uses the same observation for each
provider and never executes the selected action:

```bash
uv run python -m jev_android_mcp.benchmark \
  --goal "Open the main screen" \
  --serial emulator-5554 \
  --repeats 3 \
  --backend openrouter \
  --condition cold \
  --condition warm \
  --warmup 1 \
  --output benchmarks/matched-decisions.jsonl
```

The summary is split by cold and warm condition. Warm trials reuse one HTTP/2
connection; cold trials intentionally do not. Decision latency is measured
separately from the shared Android hierarchy capture and action execution
costs. The `record_external_decision` helper validates Codex Luna-high records
against the same observation ID, fingerprint, operation, and action ID before
they enter a summary.

OpenRouter is the current default Jev-compatible backend. The direct TypeSafe
backend remains available when `TYPESAFE_API_KEY` is supplied; both providers
support the Pi/Oh My Pi-compatible auth file, environment, and macOS
Passwords/Keychain options described above.
