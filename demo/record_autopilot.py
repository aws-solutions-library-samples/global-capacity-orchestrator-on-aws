#!/usr/bin/env python3
"""Record the GCO Autopilot demo as an animated GIF.

Records a short terminal session of ``gco autopilot`` and converts it to a GIF
with agg. DEMO_ENGINE selects the engine (``claude-code`` by default, ``codex``
or ``opencode``) and DEMO_MODE the scenario:

  live (default)  A real interactive session on Amazon Bedrock. The recorder
                  launches the selected TUI, types a GCO question, waits for
                  an MCP-grounded answer, then exits. Requires the selected
                  engine binary, expect(1) and Bedrock-enabled credentials.
  plan            A credential-free recording of the selected engine's
                  ``--dry-run`` plan: model, reasoning, MCP set, config path
                  and exact lazy-install pin.

The recording drives the checked-out CLI through a ``gco`` PATH shim
(``python3 -m cli.main`` on this interpreter), never a globally installed gco,
so the GIF always reflects the code in this working tree. asciinema's
``--idle-time-limit`` compresses model latency, so the live mode stays a short
GIF.

Output files (in demo/):
  Claude:   demo/autopilot-claude-code.cast + demo/autopilot-claude-code.gif
  Codex:    demo/autopilot-codex.cast + demo/autopilot-codex.gif
  OpenCode: demo/autopilot-opencode.cast + demo/autopilot-opencode.gif

Prerequisites:
  - asciinema: brew install asciinema  (or pip install asciinema)
  - agg:       brew install agg        (or cargo install agg)
  - this python3 with the repository's dependencies importable (the CLI
    container, or an environment where ``python3 -m cli.main --help`` works)

Usage:
  python3 demo/record_autopilot.py

Options (environment variables):
  DEMO_ENGINE=claude-code  "claude-code" (default), "codex" or "opencode"
  DEMO_MODE=live           "live" (a real Bedrock session, default) or
                           "plan" (the credential-free launch plan)
  DEMO_COLS=110            Terminal width for recording (default: 110)
  DEMO_ROWS=30             Terminal height for recording (default: 30)
  DEMO_SPEED=1.6           GIF playback speed multiplier (default: 1.6)
  DEMO_THEME=monokai       agg colour theme (default: monokai)
  DEMO_FONT_FAMILY         agg font chain (default: see lib_demo.py)
  SKIP_GIF=1               Only produce the .cast file
  SKIP_SANITIZE=1          Skip the AWS-account-ID redaction (debugging only)
  SKIP_EMOJI_STRIP=1       Skip the emoji substitution (debugging only)

The recorded cast is post-processed like the other demo recordings before the
GIF is rendered: sanitize_cast redacts anything shaped like an AWS account ID
or access-key ID (checked afterwards by verify_cast_sanitized), and
strip_emoji_from_cast rewrites codepoints agg's text engine cannot render.
A live recording must first pass ``live_recording_contract_holds``, and every
recording then goes through ``strip_tui_artifacts``. See demo/lib_demo.py.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess  # nosec B404  # argv lists only
import sys
import tempfile
import traceback
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import lib_demo
from lib_demo import STYLE, DemoExit, Preflight, err, out

# ── Expect drivers ───────────────────────────────────────────────────────────
# The Tcl scripts expect(1) runs for the live sessions. They are written out
# verbatim at recording time.

#: Mirrors the Claude recording with Codex's real inline TUI. Read-only,
#: never-approve and run-scoped trust for this reviewed checkout are hidden
#: recording plumbing: the prompt explicitly uses GCO MCP documentation
#: tools, no workspace change is needed, and no trust setting is persisted.
CODEX_EXPECT = r"""#!/usr/bin/expect -f
set timeout 420
set stty_init "rows 30 columns 110"

# Codex enables CSI-u keyboard reporting; this emits a physical Enter only
# after a positively identified composer redraw below.
proc press_enter {} {
    send -- "\033\[13u"
}

# The recording uses only the local GCO MCP server and exposes exactly the two
# documentation tools needed on camera. GCO startup is required, both tools are
# explicitly preapproved, and Codex's built-in shell is removed entirely.
set gco_required {mcp_servers.gco.required=true}
set gco_tools {mcp_servers.gco.enabled_tools=["find_docs","read_resource"]}
set find_docs_approval {mcp_servers.gco.tools.find_docs.approval_mode="approve"}
set read_resource_approval {mcp_servers.gco.tools.read_resource.approval_mode="approve"}
set prompt {Use only the GCO MCP find_docs tool, then read_resource on a returned documentation URI; do not use shell commands or other tools. Which gco command submits a job through SQS, and why is that recommended? Answer in two short lines. Begin when ready}
log_user 0
spawn gco autopilot --engine codex --no-companions -- -c $gco_required -c $gco_tools -c $find_docs_approval -c $read_resource_approval --disable shell_tool --sandbox read-only --ask-for-approval never --no-alt-screen -- $prompt
log_user 1

# Codex accepts the initial prompt as prefilled composer text. Monitor startup
# for dialogs, then append one harmless space to force a current composer redraw;
# only a positive match of that redraw is allowed to submit the turn.
set submitted 0
set timeout 20
expect {
    -nocase -re {trust the contents|trust the files|do you trust} { exit 6 }
    -nocase -re {do you want to (proceed|allow)|allow this tool} { exit 7 }
    -re {Working|Calling gco\.find_docs} { set submitted 1 }
    timeout {}
    eof { exit 3 }
}
if {!$submitted} {
    send -- "."
    set timeout 10
    expect {
        -re {Begin when ready.*\.} { press_enter }
        -nocase -re {trust the contents|trust the files|do you trust} { exit 6 }
        -nocase -re {do you want to (proceed|allow)|allow this tool} { exit 7 }
        timeout { exit 8 }
        eof { exit 3 }
    }
}
# Wait for the explanatory final answer, not an intermediate tool query that
# happens to mention the command. Trust and approval dialogs remain explicit
# failures for the entire turn; never send an unqualified keypress on timeout.
set timeout 420
expect {
    -nocase -re {trust the contents|trust the files|do you trust} { exit 6 }
    -nocase -re {do you want to (proceed|allow)|allow this tool} { exit 7 }
    -nocase -re {recommended (for production )?because|resilient production|durable, asynchronous} {}
    timeout { exit 4 }
    eof { exit 5 }
}
# Leave the complete short answer on screen before exiting. The matched phrase
# can appear just before the final line finishes rendering.
sleep 35

# Codex uses Ctrl+C for a clean TUI exit; unlike Claude Code, `/exit` is not
# a terminating slash command in this version.
send "\003"
expect eof
"""

#: Mirrors the Codex recording with OpenCode's real full-screen TUI. Every
#: built-in tool (shell, file read/edit/write, search, web, subagents, todo,
#: skills, the interactive question dialog) is denied through OpenCode's own
#: config override (OPENCODE_CONFIG_CONTENT, merged last), so the answer can
#: only come from GCO's MCP documentation tools. It has to be the permission
#: map: in OpenCode 1.18 ``permission`` governs the bash/edit/read tools, and a
#: bare ``tools: {bash: false}`` is overridden by the permission-derived
#: default. That is hidden recording plumbing: nothing is persisted, and an
#: interactive user running the plain command gets OpenCode's ordinary tool
#: set with the ask-first permission floor.
OPENCODE_EXPECT = r"""#!/usr/bin/expect -f
set timeout 420
set stty_init "rows 30 columns 110"

set env(OPENCODE_CONFIG_CONTENT) {{"permission":{"bash":"deny","edit":"deny","read":"deny","glob":"deny","grep":"deny","list":"deny","webfetch":"deny","websearch":"deny","codesearch":"deny","task":"deny","todowrite":"deny","skill":"deny","question":"deny","lsp":"deny"}}}
set prompt {Use only the GCO MCP find_docs tool, then read_resource on a returned documentation URI; do not use shell commands or other tools. Which gco command submits a job through SQS, and why is that recommended? Answer in two short lines.}
log_user 0
spawn gco autopilot --engine opencode --no-companions
log_user 1

# Wait for the composer (its "Ask anything…" placeholder). A permission
# prompt at startup is a failure, never something the driver answers.
set timeout 90
expect {
    -nocase -re {permission required|allow once|allow always} { exit 7 }
    -re {Ask anything} {}
    timeout { exit 8 }
    eof { exit 3 }
}
sleep 3
# OpenCode's composer takes the whole prompt as pasted text; a plain
# carriage return submits it.
send -- $prompt
sleep 1
send -- "\r"

# Wait for the grounded answer (it inevitably names submit-sqs; a
# find_docs query may name it first, which is fine because the quiet-wait
# below runs until the turn is really over). A permission prompt means the
# model reached for a tool this recording does not allow — fail rather
# than approve.
set timeout 420
expect {
    -nocase -re {permission required|allow once|allow always} { exit 7 }
    -re {submit-sqs} {}
    timeout { exit 4 }
    eof { exit 5 }
}
# OpenCode redraws its spinner continuously while a turn is running and goes
# completely quiet once the answer is on screen, so six seconds without
# output is the end-of-turn signal. The deadline keeps a runaway tool loop
# from recording forever.
set deadline [expr {[clock seconds] + 300}]
expect {
    -nocase -re {permission required|allow once|allow always} { exit 7 }
    -timeout 6 -re {.+} {
        if {[clock seconds] < $deadline} { exp_continue }
        exit 4
    }
    timeout {}
    eof { exit 5 }
}
# Leave the complete two-line answer on screen before exiting.
sleep 30

# /exit is OpenCode's terminating slash command: type it, let the command
# palette resolve it, confirm with Enter.
send -- "/exit"
sleep 1
send -- "\r"
expect eof
"""

#: A real interactive session, driven end to end: expect(1) spawns the actual
#: ``gco autopilot`` TUI, types a question with human-like pacing, waits for
#: the grounded answer and exits with /exit. Timing-based matches keep it
#: robust to cosmetic TUI changes; ``live_recording_contract_holds`` then
#: checks that the answer actually landed before the GIF is rendered.
CLAUDE_EXPECT = r"""#!/usr/bin/expect -f
set timeout 300
set stty_init "rows 30 columns 110"
# Human-ish typing: avg 80ms/char, 400ms max — visible but not sluggish.
set send_human {0.08 0.12 1 0.02 0.4}

# Type with Expect's humanized per-character timing. Claude Code's native TUI
# processes terminal key events individually; word-sized writes can be discarded
# while its keyboard protocol is active.
proc type_words {text} {
    send -h -- "$text"
}

# Claude Code 2.1.235 enables CSI-u keyboard reporting after startup. A raw
# carriage return is text input in that mode; CSI 13 u is the physical Enter
# key. The resume prompt appears before CSI-u is enabled and still uses \r.
proc press_enter {} {
    send -- "\033\[13u"
}

# The GCO MCP server's tools are pre-approved for the session with
# claude's own --allowedTools flag (through autopilot's passthrough), so
# the recording is deterministic — no version-specific permission-dialog
# text to script against. The driver deliberately displays plain
# `gco autopilot`: the flag is recording plumbing, not part of the user
# journey — an interactive user running the plain command gets the
# identical session, with claude's ordinary one-click permission prompt
# standing in for the pre-approval.
# log_user is toggled off around spawn so expect's own echo of the spawn
# line doesn't appear in the recording (the driver already printed the
# pretty prompt line).
log_user 0
spawn gco autopilot -- --allowedTools mcp__gco
log_user 1

# Autopilot's own resume prompt (when this workspace has previous
# sessions), first-run dialogs if any (workspace trust, theme picker),
# then wait for the input prompt. Every match keeps consuming until the
# composer is up; a quiet timeout just falls through to the settle sleep.
expect {
    -re {Resume your previous Claude Code session} { sleep 2; send "n\r"; exp_continue }
    -nocase -re {trust the files|do you trust|project you created or one you trust|yes, i trust this folder|enter.*confirm} { press_enter; exp_continue }
    -nocase -re {choose the text style|select theme} { press_enter; exp_continue }
    -re {Welcome|\? for shortcuts|Try "} {}
    timeout {}
}
sleep 4

type_words "Which gco command submits a job via SQS, and why is that recommended? Check the GCO MCP docs (no shell commands). Answer in exactly two short lines."
sleep 1
press_enter

# Wait for the grounded answer itself (it inevitably names submit-sqs),
# then let the complete two-line answer finish rendering. Recorded idle is
# capped, so the generous hold improves reliability without bloating the GIF.
expect {
    -nocase -re {do you want to (proceed|allow)|allow this tool} { sleep 2; send "2"; press_enter; exp_continue }
    -timeout 240 -re {submit-sqs} {}
    timeout {}
}
sleep 60

send -- "/exit"
press_enter
expect eof
"""

# ── Post-recording passes ────────────────────────────────────────────────────

#: Companion MCP servers a docs-only recording must never show.
COMPANIONS = (
    "awsdocs",
    "awspricing",
    "ddgsearch",
    "deepwiki",
    "filesystem",
    "innermonologue",
    "mcptasks",
    "memorymcp",
    "playwright",
    "sequentialthinking",
)
#: The credential variables whose live values must not appear in a recording.
CREDENTIAL_NAMES = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
)


def _contract_holds(cast_file: str, engine: str) -> bool:
    documents = []
    stream = []
    for line in Path(cast_file).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        doc = json.loads(line)
        documents.append(doc)
        if isinstance(doc, list) and len(doc) >= 3 and doc[1] == "o":
            stream.append(doc[2])
    exit_events = [
        doc for doc in documents if isinstance(doc, list) and len(doc) >= 3 and doc[1] == "x"
    ]
    header_version = documents[0].get("version") if isinstance(documents[0], dict) else None
    valid_exit = header_version != 3 or (bool(exit_events) and str(exit_events[-1][2]) == "0")
    joined = "".join(stream)
    plain = re.sub(
        r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07\x1b]*(\x07|\x1b\\\\)|\x1b[P^_].*?\x1b\\\\|\x1b.",
        "",
        joined,
    )
    normalized = re.sub(r"[^a-z0-9]", "", plain.lower())
    required = ["submitsqs"]
    forbidden: list[str] = []
    if engine == "codex":
        required.extend(("calledgcofinddocs", "calledgcoreadresource"))
        forbidden.extend(
            (
                "callingshell",
                "calledshell",
                "trustthecontents",
                "trustthefiles",
                "doyoutrust",
                "doyouwanttoproceed",
                "doyouwanttoallow",
                "allowthistool",
                *COMPANIONS,
            )
        )
    elif engine == "opencode":
        # OpenCode renders MCP tool calls as <server>_<tool>; the prompt itself
        # only ever says "GCO MCP find_docs", so these spellings are evidence of
        # calls, not of the question.
        required.extend(("gcofinddocs", "gcoreadresource"))
        forbidden.extend(("permissionrequired", "allowonce", "allowalways", *COMPANIONS))
    credential_leak = any(
        value and len(value) >= 8 and value in joined
        for name in CREDENTIAL_NAMES
        if (value := os.environ.get(name))
    )
    return (
        valid_exit
        and all(marker in normalized for marker in required)
        and not any(marker in normalized for marker in forbidden)
        and not credential_leak
    )


def live_recording_contract_holds(cast_file: str, engine: str) -> bool:
    """Prove a live recording shows the answer and nothing it must not show.

    The TUI drive is timing-based, so a slow model or a changed dialog could
    produce a cast that cuts off early. TUI redraws interleave ANSI escapes and
    can split words across output events, so the checks join the rendered
    stream and keep only lowercase letters and digits. Every engine must show
    ``submit-sqs``; Codex and OpenCode must also show successful calls to both
    approved GCO docs tools and no shell, companion server or prompt. No live
    credential value may appear, and an asciicast v3 must end with exit 0.
    A cast that cannot be read fails, with its traceback.
    """
    try:
        return _contract_holds(cast_file, engine)
    except Exception:  # any unreadable cast fails the contract
        traceback.print_exc()
        return False


#: Terminal query/response fragments the TUIs leave in the output stream:
#: agg would paint them literally (``^[[O``, ``^[]11;rgb:...``), and they carry
#: no visual content.
TUI_ARTIFACTS = re.compile(
    r"\x1b\[[IO]"  # focus in/out events
    r"|\x1b\]1[01];[^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC 10/11 color query/response
    r"|\x1b\[\?\d+(?:;\d+)*c"  # device-attribute responses
    r"|\x1b\[>\d+(?:;\d+)*c"  # secondary DA responses
    r"|\x1bP>\|[^\x1b]*\x1b\\"  # XTVERSION response
)

#: Codepoints the TUIs print that Menlo has no glyph for (agg would paint tofu
#: boxes, for the reason strip_emoji_from_cast documents), checked against
#: Menlo.ttc's cmap. Claude Code: ⏺ U+23FA -> ● U+25CF, ⏸ U+23F8 -> ║ U+2551,
#: ⎿ U+23BF -> └ U+2514. OpenCode: ⬝ U+2B1D -> ▪ U+25AA (the idle cell of its
#: ■/⬝ block spinner) and the Braille spinner, which becomes the matching
#: ASCII phase (Menlo has no Braille block at all). Everything else the TUIs
#: use (box drawing, quadrant and half blocks, ■ ● ⚙ ⊙, the spinner asterisks
#: ✻✶✳✢✽, the U+276F prompt, arrows) is in Menlo.
TUI_TOFU: dict[int, str] = {
    0x23FA: "\u25cf",  # ⏺ -> ●
    0x23F8: "\u2551",  # ⏸ -> ║
    0x23BF: "\u2514",  # ⎿ -> └
    0x2B1D: "\u25aa",  # ⬝ -> ▪
}
# Any other Braille cell becomes a plain dot; OpenCode's ten spinner frames get
# the matching phase of an ASCII spinner.
TUI_TOFU.update(dict.fromkeys(range(0x2800, 0x2900), "\u00b7"))
TUI_TOFU.update(
    zip(
        (0x280B, 0x2819, 0x2839, 0x2838, 0x283C, 0x2834, 0x2826, 0x2827, 0x2807, 0x280F),
        "|/-\\|/-\\|/",
        strict=True,
    )
)


def strip_tui_artifacts(cast_file: str) -> None:
    """Remove terminal query/response fragments and substitute TUI tofu glyphs, in place.

    Also makes the first rendered frame the recorder banner rather than the
    empty terminal before it, because a static GIF preview shows frame zero
    without advancing the animation. Asciicast v2 uses absolute timestamps and
    v3 per-event delays, so each is shifted its own way.
    """
    path = Path(cast_file)
    documents = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        documents.append(json.loads(line))

    for document in documents:
        if isinstance(document, list) and len(document) >= 3 and document[1] == "o":
            document[2] = TUI_ARTIFACTS.sub("", document[2]).translate(TUI_TOFU)

    events = [
        document for document in documents if isinstance(document, list) and len(document) >= 3
    ]
    banner_index = next(
        (
            index
            for index, event in enumerate(events)
            if event[1] == "o" and isinstance(event[2], str) and "GCO Autopilot" in event[2]
        ),
        None,
    )
    header_version = documents[0].get("version") if isinstance(documents[0], dict) else None
    if banner_index is not None and header_version == 2:
        banner_time = float(events[banner_index][0])
        for event in events:
            event[0] = round(max(0.0, float(event[0]) - banner_time), 6)
    elif banner_index is not None and header_version == 3:
        # Delays before the banner, and the banner's own, become zero.
        for event in events[: banner_index + 1]:
            event[0] = 0

    path.write_text(
        "\n".join(json.dumps(d, ensure_ascii=False, separators=(",", ":")) for d in documents)
        + "\n",
        encoding="utf-8",
    )


# ── Engines and the recorded sessions ────────────────────────────────────────


@dataclass(frozen=True)
class Session:
    """What one recorded session prints around its centre piece."""

    title: str
    intro: tuple[str, ...]
    #: The command shown (live) or run (plan) after the intro.
    command: str
    #: The highlighted line, then the narration, of the closing screen.
    outro_highlight: str
    outro: tuple[str, ...]
    #: Seconds held after the centre piece and at the very end.
    hold: int
    final_hold: int


@dataclass(frozen=True)
class Engine:
    binary: str
    label: str
    install_hint: str
    #: Only the Claude recording starts the companion servers; the Codex and
    #: OpenCode recordings run --no-companions (GCO's documentation tools only).
    companions: bool
    expect_script: str
    live: Session
    plan: Session
    verified: str


ENGINES: dict[str, Engine] = {
    "claude-code": Engine(
        binary="claude",
        label="Claude Code",
        install_hint="gco autopilot -y",
        companions=True,
        expect_script=CLAUDE_EXPECT,
        live=Session(
            title="GCO Autopilot",
            intro=(
                "One command turns your terminal into a working Claude Code setup:",
                "Claude Code on Amazon Bedrock + the GCO MCP server + companion MCPs.",
            ),
            command="gco autopilot",
            outro_highlight="A real session: the model grounded its answer in GCO's MCP server.",
            outro=(
                "Sessions resume next launch; import your own skills with --skills.",
                "Get started:  gco autopilot",
            ),
            hold=0,
            final_hold=4,
        ),
        plan=Session(
            title="GCO Autopilot",
            intro=(
                "One command from a plain terminal to a working Claude Code setup:",
                "Claude Code + the GCO MCP server + the recommended companion MCPs,",
                "on Amazon Bedrock with GCO's default Claude Code model.",
            ),
            command="gco autopilot --dry-run",
            outro_highlight="That's the whole setup. Launch it for real with:  gco autopilot",
            outro=("Missing Claude Code? Autopilot offers the exact pinned install first.",),
            hold=4,
            final_hold=3,
        ),
        verified="✓ Live answer verified in the recording (mentions submit-sqs)",
    ),
    "codex": Engine(
        binary="codex",
        label="Codex",
        install_hint="gco autopilot --engine codex -y",
        companions=False,
        expect_script=CODEX_EXPECT,
        live=Session(
            title="GCO Autopilot — Codex",
            intro=(
                "A live Codex session scoped to GCO documentation tools:",
                "Amazon Bedrock + required GCO MCP; no shell or companion servers.",
            ),
            command="gco autopilot --engine codex --no-companions",
            outro_highlight="A real session: Codex used only GCO's approved documentation tools.",
            outro=(
                "Default Autopilot can include companions; this recording is least-privilege.",
                "Get started:  gco autopilot --engine codex",
            ),
            hold=0,
            final_hold=4,
        ),
        plan=Session(
            title="GCO Autopilot — Codex",
            intro=(
                "Choose Codex without giving up GCO's one-command setup:",
                "OpenAI Codex + the GCO MCP server + companion MCPs on Amazon Bedrock.",
            ),
            command="gco autopilot --engine codex --dry-run",
            outro_highlight="Launch it for real with:  gco autopilot --engine codex",
            outro=("The exact Codex pin and isolated CODEX_HOME persist in gco-dev.",),
            hold=5,
            final_hold=4,
        ),
        verified="✓ Live Codex recording verified (GCO docs tools only; no credentials/prompts)",
    ),
    "opencode": Engine(
        binary="opencode",
        label="OpenCode",
        install_hint="gco autopilot --engine opencode -y",
        companions=False,
        expect_script=OPENCODE_EXPECT,
        live=Session(
            title="GCO Autopilot — OpenCode",
            intro=(
                "A live OpenCode session scoped to GCO documentation tools:",
                "Amazon Bedrock + the GCO MCP server; no shell or companion servers.",
            ),
            command="gco autopilot --engine opencode --no-companions",
            outro_highlight="A real session: OpenCode used only GCO's documentation tools.",
            outro=(
                "Default Autopilot can include companions; this recording is least-privilege.",
                "Get started:  gco autopilot --engine opencode",
            ),
            hold=0,
            final_hold=4,
        ),
        plan=Session(
            title="GCO Autopilot — OpenCode",
            intro=(
                "Choose OpenCode without giving up GCO's one-command setup:",
                "OpenCode + the GCO MCP server + companion MCPs on Amazon Bedrock.",
            ),
            command="gco autopilot --engine opencode --dry-run",
            outro_highlight="Launch it for real with:  gco autopilot --engine opencode",
            outro=("The exact OpenCode pin and isolated OPENCODE_CONFIG persist in gco-dev.",),
            hold=5,
            final_hold=4,
        ),
        verified="✓ Live OpenCode recording verified (GCO docs tools only; no credentials/prompts)",
    ),
}

#: The program asciinema records: it imports this module from the recorder's
#: own directory and runs ``drive``.
DRIVER = '''"""The recorded Autopilot session (written by demo/record_autopilot.py)."""

import sys

sys.path.insert(0, {demo_dir!r})
import record_autopilot

sys.exit(record_autopilot.drive({engine!r}, {mode!r}, {expect_script!r}))
'''


def drive(engine_name: str, mode: str, expect_script: str) -> int:
    """The session asciinema records, run from the recorder's driver.

    It changes into the checkout, puts the ``gco`` shim first on PATH and
    exports COLUMNS and LINES: tput runs with its stdout captured when the
    banner measures the terminal, so without COLUMNS it would fall back to 80
    on a 110-column recording and the banner would sit off-centre. A live
    session then runs the expect driver; a plan session runs the dry run.
    Returns the status the recording ends with.
    """
    os.chdir(os.environ["REPO_ROOT"])
    os.environ["PATH"] = f"{os.environ['SHIM_DIR']}{os.pathsep}{os.environ.get('PATH', '')}"
    os.environ["COLUMNS"] = os.environ["COLS"]
    os.environ["LINES"] = os.environ["ROWS"]
    lib_demo.setup_colors()
    engine = ENGINES[engine_name]
    session = engine.live if mode == "live" else engine.plan
    lib_demo.banner(session.title)
    for line in session.intro:
        lib_demo.narrate(line)
    lib_demo.sleep(3)
    if mode == "live":
        out()
        out(f"  {STYLE.magenta}$ {STYLE.white}{STYLE.bold}{session.command}{STYLE.reset}")
        lib_demo.sleep(1)
        status = lib_demo.run(["expect", "-f", expect_script])
        if status != 0:
            return status
        # The TUI leaves its chrome behind on exit; the outro gets a clean screen.
        lib_demo.write("\033[2J\033[H")
        lib_demo.banner(session.title)
        lib_demo.spacer()
    else:
        try:
            lib_demo.run_cmd(session.command, exit_on_failure=True)
        except DemoExit as stop:
            return stop.code
        lib_demo.sleep(session.hold)
        lib_demo.spacer()
    lib_demo.highlight(session.outro_highlight)
    for line in session.outro:
        lib_demo.narrate(line)
    lib_demo.sleep(session.final_hold)
    return 0


# ── The recorder ─────────────────────────────────────────────────────────────


@dataclass
class TemporaryFiles:
    """The shim directory, the driver and the expect script, removed on exit."""

    shim_dir: str = ""
    driver: str = ""
    expect_script: str = ""

    def remove(self) -> None:
        if self.shim_dir:
            shutil.rmtree(self.shim_dir, ignore_errors=True)
        for path in (self.driver, self.expect_script):
            if path:
                with suppress(OSError):
                    os.unlink(path)


def _version(binary: str) -> str:
    """The first line ``<binary> --version`` prints (stderr included)."""
    return lib_demo.first_line(lib_demo.capture([binary, "--version"], stderr=subprocess.STDOUT)[1])


def _temporary_file(contents: str) -> str:
    descriptor, path = tempfile.mkstemp()
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(contents)
    return path


def preflight_checks(
    preflight: Preflight, engine_name: str, engine: Engine, mode: str, repo_root: str
) -> None:
    if shutil.which("asciinema"):
        preflight.ok(f"asciinema installed ({_version('asciinema')})")
    else:
        preflight.fail(
            "asciinema not installed",
            "brew install asciinema  (macOS) or  pip install asciinema  (Linux)",
        )
    if os.environ.get("SKIP_GIF") != "1":
        if shutil.which("agg"):
            preflight.ok(f"agg installed ({_version('agg')})")
        else:
            preflight.fail(
                "agg not installed",
                "brew install agg  (macOS) or  cargo install agg  (Rust), or set SKIP_GIF=1",
            )
    probe = [sys.executable, "-m", "cli.main", "--version"]
    if (
        lib_demo.run(probe, cwd=repo_root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        == 0
    ):
        preflight.ok("GCO CLI importable (python3 -m cli.main)")
    else:
        preflight.fail(
            "GCO CLI not importable from this python3",
            "Run inside the CLI container, or install the repo's deps (pip install -e .)",
        )
    script_dir = os.path.dirname(os.path.abspath(__file__))
    if os.path.isfile(f"{script_dir}/lib_demo.py") and os.path.isfile(f"{repo_root}/cdk.json"):
        preflight.ok("Repository layout looks right")
    else:
        preflight.fail("Repository layout unexpected", "Run from a full GCO checkout")
    if mode != "live":
        return
    if shutil.which(engine.binary):
        preflight.ok(f"{engine.label} installed ({_version(engine.binary)})")
    else:
        preflight.fail(
            f"{engine.label} not installed (live mode launches a real session)",
            f"Run '{engine.install_hint}' once to install the pin, or set DEMO_MODE=plan",
        )
    if engine.companions:
        for runtime in ("uvx", "npx"):
            if shutil.which(runtime):
                preflight.ok(f"{runtime} installed")
            else:
                preflight.fail(
                    f"{runtime} not installed (Claude live mode starts companions)",
                    "Use gco-dev, install the missing runtime, or set DEMO_MODE=plan",
                )
    if shutil.which("expect"):
        preflight.ok("expect installed (drives the interactive TUI)")
    else:
        preflight.fail(
            "expect not installed (live mode scripts the TUI)",
            "macOS ships /usr/bin/expect; on Linux: apt install expect. Or set DEMO_MODE=plan",
        )
    if lib_demo.quiet(["aws", "sts", "get-caller-identity"]) == 0:
        preflight.ok("AWS credentials resolve (Bedrock access is exercised by the recording)")
    else:
        preflight.fail(
            "No AWS credentials (live mode makes a real Bedrock call)",
            "Configure credentials with Bedrock model access, or set DEMO_MODE=plan",
        )


def record(temporary: TemporaryFiles) -> int:
    repo_root = lib_demo.recording_repo_root(__file__)
    demo_dir = f"{repo_root}/demo"
    lib_demo.setup_colors()
    engine_name = lib_demo.env_or("DEMO_ENGINE", "claude-code")
    mode = lib_demo.env_or("DEMO_MODE", "live")
    engine = ENGINES.get(engine_name)
    if engine is None:
        err(f"error: DEMO_ENGINE must be 'claude-code', 'codex' or 'opencode', got '{engine_name}'")
        return 1
    cast_file = f"{demo_dir}/autopilot-{engine_name}.cast"
    gif_file = f"{demo_dir}/autopilot-{engine_name}.gif"
    cols = lib_demo.env_or("DEMO_COLS", "110")
    rows = lib_demo.env_or("DEMO_ROWS", "30")
    speed = lib_demo.env_or("DEMO_SPEED", "1.6")
    theme = lib_demo.env_or("DEMO_THEME", "monokai")
    if mode not in ("live", "plan"):
        err(f"error: DEMO_MODE must be 'live' or 'plan', got '{mode}'")
        return 1
    skip_gif = os.environ.get("SKIP_GIF") == "1"

    out(f"=== GCO Autopilot Demo Recorder ({engine_name}, {mode}) ===")
    out()
    preflight = Preflight()
    preflight_checks(preflight, engine_name, engine, mode, repo_root)
    if preflight.failed > 0:
        out()
        out(
            f"  {STYLE.red}{STYLE.bold}{preflight.failed} check(s) failed. "
            f"Fix the issues above before recording.{STYLE.reset}"
        )
        return 1
    out()

    # A `gco` PATH shim keeps the on-screen command honest (`$ gco autopilot …`)
    # while guaranteeing the recording exercises this checkout's code.
    temporary.shim_dir = tempfile.mkdtemp()
    shim = Path(temporary.shim_dir, "gco")
    shim.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -m cli.main "$@"\n', encoding="utf-8"
    )
    shim.chmod(0o755)
    if mode == "live":
        temporary.expect_script = _temporary_file(engine.expect_script)
    script_dir = os.path.dirname(os.path.abspath(__file__))
    temporary.driver = _temporary_file(
        DRIVER.format(
            demo_dir=script_dir,
            engine=engine_name,
            mode=mode,
            expect_script=temporary.expect_script,
        )
    )
    # The driver stays private (mkstemp's 0600): asciinema runs it through
    # this interpreter, so it needs no execute bit.

    out(f"Recording autopilot demo ({cols}x{rows})...")
    out(f"Output: {cast_file}")
    out()
    lib_demo.remove_file(cast_file)
    # --idle-time-limit caps recorded pauses (model thinking time in live
    # mode), so the GIF stays short without editing the cast by hand.
    environment = {
        **os.environ,
        "REPO_ROOT": repo_root,
        "SHIM_DIR": temporary.shim_dir,
        "COLS": cols,
        "ROWS": rows,
    }
    command = f"{shlex.quote(sys.executable)} {shlex.quote(temporary.driver)}"
    rec = [
        "asciinema",
        "rec",
        "--return",
        "--cols",
        cols,
        "--rows",
        rows,
        "--idle-time-limit",
        "1.5",
    ]
    status = lib_demo.run([*rec, "--overwrite", "--command", command, cast_file], env=environment)
    if status != 0:
        return status
    out()
    out(f"✓ Recording saved: {cast_file}")

    if mode == "live":
        if not live_recording_contract_holds(cast_file, engine_name):
            err("✗ The recording failed its required answer/tool/security contract.")
            err(
                "  The session may have stalled, used another tool, prompted, or exposed credentials."
            )
            return 1
        out(engine.verified)

    lib_demo.sanitize_cast(cast_file)
    if lib_demo.verify_cast_sanitized(cast_file) != 0:
        return 1
    out("✓ Cast sanitized and verified (AWS account IDs → 000000000000)")
    lib_demo.strip_emoji_from_cast(cast_file)
    out("✓ Tofu-triggering codepoints stripped")
    strip_tui_artifacts(cast_file)
    out("✓ Terminal query/response artifacts stripped, TUI tofu glyphs substituted")

    if not skip_gif:
        out()
        out(f"Converting to GIF (speed={speed}x, theme={theme})...")
        status = lib_demo.render_gif(cast_file, gif_file, speed, theme, cols, rows)
        if status != 0:
            return status
        out(f"✓ GIF saved: {gif_file}")
        status, size = lib_demo.human_size(gif_file)
        if status != 0:
            return status
        out(f"  Size: {size}")

    out()
    out("=== Done ===")
    out()
    out("Files:")
    out(f"  {cast_file}")
    if not skip_gif:
        out(f"  {gif_file}")
    out()
    out("Any new GIF must satisfy the reviewed policy in")
    out(".github/scripts/validate_demo_gifs.py (size/dimensions/frames).")
    out()
    out("Embed in README:")
    out(f"  ![GCO Autopilot](demo/{os.path.basename(gif_file)})")
    return 0


def main() -> int:
    """Record; the temporary files go on every way out (HUP, INT, TERM: 129, 130, 143)."""
    temporary = TemporaryFiles()
    with lib_demo.signal_exits():
        try:
            return record(temporary)
        except DemoExit as stop:
            return stop.code
        finally:
            temporary.remove()


if __name__ == "__main__":
    sys.exit(main())
