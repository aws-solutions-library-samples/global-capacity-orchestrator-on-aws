"""Every elliptic curve the Python code names is P-256, P-384 or P-521: the
guard that stands in for semgrep's `insufficient-ec-key-size` rule, which
`.github/config/semgrep-excluded-rules.txt` excludes because GCO's two private
PKIs use ECDSA P-256 on purpose and the rule now accepts only P-384 and P-521.
A weaker curve (SECP192R1, a binary curve, secp256k1, a Brainpool curve) named
anywhere in a tracked Python file fails here, whether it is written as
`ec.SECP192R1()`, as `ec.SECP192R1`, or imported by name.

Until December 2026 the semgrep rule flagged only SECP192R1, SECT163K1 and
SECT163R2 and offered SECP256R1 as the fix. It now flags every curve but P-384
and P-521, the curves of the NSA's CNSA suite, which put sixteen findings on
code that had not changed. Excluding the rule keeps P-256, the documented curve
of the backend TLS root and of the in-cluster CA, and would also have dropped
the check the rule used to make. bandit's B505 does not make it either: it
reads a curve passed as ``ec.SECP192R1`` and misses ``ec.SECP192R1()``, the
form this codebase uses. So the check lives here, as an allowlist.

The exclusion and this module go together: the exclusion file must list exactly
that one rule and name this module, and when the rule is no longer excluded
this module can be deleted.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
EXCLUSIONS = PROJECT_ROOT / ".github" / "config" / "semgrep-excluded-rules.txt"
RULE = "python.cryptography.security.insufficient-ec-key-size.insufficient-ec-key-size"

#: The curves a key may use: the NIST prime curves at 128 bits of security
#: strength or more.
ALLOWED_CURVES = frozenset({"SECP256R1", "SECP384R1", "SECP521R1"})

#: A curve class of ``cryptography.hazmat.primitives.asymmetric.ec``, by the
#: prefixes the semgrep rule matches.
_CURVE_NAME = re.compile(r"(?:SECP|SECT|BrainpoolP)\d\w*")


def named_curves(source: str, where: str) -> list[tuple[int, str]]:
    """``(line, curve)`` for every curve class a module's code names.

    A curve is named by an attribute (``ec.SECP256R1``), a bare name
    (``SECP256R1()`` after an import) or the import itself. Comments and
    strings are not code and do not count.
    """
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source, filename=where)):
        if isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.alias):
            name = node.name.rpartition(".")[2]
        else:
            continue
        if _CURVE_NAME.fullmatch(name):
            found.append((node.lineno, name))
    return sorted(found)


def _tracked_python_files() -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.py"], cwd=PROJECT_ROOT, check=True, capture_output=True
    )
    return [raw.decode() for raw in result.stdout.split(b"\0") if raw]


def test_every_curve_the_code_names_is_p256_or_stronger() -> None:
    references = 0
    weak: list[str] = []
    for relative in _tracked_python_files():
        path = PROJECT_ROOT / relative
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if not _CURVE_NAME.search(text):
            continue
        for line, curve in named_curves(text, relative):
            references += 1
            if curve not in ALLOWED_CURVES:
                weak.append(f"{relative}:{line}: {curve}")
    assert references >= 10, f"sanity floor: only {references} curve references found"
    assert not weak, (
        f"only {', '.join(sorted(ALLOWED_CURVES))} may be used for an elliptic-curve key:\n  "
        + "\n  ".join(weak)
    )


def test_the_semgrep_exclusion_and_this_guard_go_together() -> None:
    text = EXCLUSIONS.read_text(encoding="utf-8")
    excluded = [
        line.split()[0] for line in text.splitlines() if line.strip() and not line.startswith("#")
    ]
    assert excluded == [RULE], (
        "the semgrep exclusion list changed. This module stands in for the curve rule only "
        "while that rule is excluded: delete it when the rule is back, and give any other "
        "excluded rule a guard of its own"
    )
    assert "tests/test_elliptic_curve_minimum.py" in text, (
        "the exclusion's rationale must name the guard that replaces the rule"
    )


# ─── the guard's own rules ───────────────────────────────────────────────────


def test_a_curve_is_found_however_the_code_names_it() -> None:
    source = (
        "from cryptography.hazmat.primitives.asymmetric import ec\n"
        "from cryptography.hazmat.primitives.asymmetric.ec import SECT163K1 as tiny\n"
        "from cryptography.hazmat.primitives.asymmetric.ec import BrainpoolP256R1\n"
        "\n"
        "called = ec.generate_private_key(ec.SECP192R1())\n"
        "named = ec.generate_private_key(curve=ec.SECP256K1)\n"
        "imported = ec.generate_private_key(BrainpoolP256R1())\n"
        "fine = ec.generate_private_key(ec.SECP384R1())\n"
    )
    assert named_curves(source, "example.py") == [
        (2, "SECT163K1"),
        (3, "BrainpoolP256R1"),
        (5, "SECP192R1"),
        (6, "SECP256K1"),
        (7, "BrainpoolP256R1"),
        (8, "SECP384R1"),
    ]
    assert {curve for _line, curve in named_curves(source, "example.py")} - ALLOWED_CURVES == {
        "SECT163K1",
        "BrainpoolP256R1",
        "SECP192R1",
        "SECP256K1",
    }


def test_comments_strings_and_other_key_types_are_not_curves() -> None:
    source = (
        '"""Never use SECP192R1."""\n'
        "from cryptography.hazmat.primitives.asymmetric import ed25519, rsa, x25519\n"
        "\n"
        "# ec.SECT163R2 is weak too\n"
        'MESSAGE = "SECP192R1 is not allowed"\n'
        "signing = ed25519.Ed25519PrivateKey.generate()\n"
        "exchange = x25519.X25519PrivateKey.generate()\n"
        "legacy = rsa.generate_private_key(public_exponent=65537, key_size=3072)\n"
        "SECTION = SECP = 1\n"
    )
    assert named_curves(source, "example.py") == []
