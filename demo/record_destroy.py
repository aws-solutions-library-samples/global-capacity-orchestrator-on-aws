#!/usr/bin/env python3
"""Record a GCO teardown as an animated GIF.

Records ``python3 -m cli.main stacks destroy-all -y`` from the guarded checkout
with asciinema, then converts the cast to an animated GIF with agg.

Output files (in demo/):
  demo/destroy.cast  asciinema recording
  demo/destroy.gif   animated GIF for embedding in READMEs

Prerequisites:
  - asciinema: brew install asciinema
  - agg:       brew install agg
  - Repository Python dependencies installed
  - AWS credentials configured

Usage:
  GCO_RECORDING_LIVE=1 \\
  GCO_EXPECTED_GIT_SHA=<40-char-sha> \\
  GCO_EXPECTED_ACCOUNT_ID=<12-digit-account> \\
  python3 demo/record_destroy.py
  RENDER_EXISTING=1 python3 demo/record_destroy.py  # no AWS calls

Options (environment variables):
  GCO_RECORDING_LIVE=1     Required acknowledgement for live recording
  GCO_EXPECTED_GIT_SHA     Required full reviewed SHA for live recording
  GCO_EXPECTED_ACCOUNT_ID  Required authorized account for live recording
  GCO_DEMO_ENABLE          Run-scoped overrides, passed as one --enable value
  RENDER_EXISTING=1        Re-render the existing verified cast without AWS
  DEMO_COLS=116            Terminal width (default: 116)
  DEMO_ROWS=36             Terminal height (default: 36)
  DEMO_SPEED=50            GIF playback speed (default: 50)
  DEMO_THEME=monokai       agg colour theme (default: monokai)
  DEMO_FONT_FAMILY         agg font chain (default: see lib_demo.py)
  SKIP_GIF=1               Only produce the .cast file
  SKIP_SANITIZE=1          Rejected for publishable recordings
  SKIP_EMOJI_STRIP=1       Skip the emoji substitution (debugging only)

Staging, publication with rollback and the three cast passes work exactly as
in record_deploy.py; both recorders run ``lib_demo.record_stack``.

The destroy carries the same GCO_DEMO_ENABLE as the deploy, so both recordings
evaluate an identical app. Deletion itself does not depend on it: ``cdk
destroy`` issues a CloudFormation DeleteStack, which removes whatever the
deployed template contains, and no override name gates a whole stack. Passing
it keeps the recorded teardown an honest counterpart to the recorded deploy
rather than a differently configured run.

A full-feature teardown deletes FSx, Valkey, Aurora, the vector-store replica
and every chart's resources, so it runs well over an hour of wall clock. The
50x speed keeps the rendered GIF near the ~90 s of the shorter teardowns it
replaces; frame count and byte size are set by how often CloudFormation
repaints, so raising the speed costs nothing but shortens playback.
"""

from __future__ import annotations

import sys

import lib_demo

DESTROY = lib_demo.StackRecording(
    verb="destroy",
    title="GCO Destroy Recorder",
    default_cols="116",
    default_rows="36",
    default_speed="50",
    duration_note="The destroy takes 10-20 minutes. The recording captures everything.",
    embed_title="GCO Destroy",
)


def main() -> int:
    return lib_demo.record_stack(DESTROY, __file__)


if __name__ == "__main__":
    sys.exit(main())
