# SPDX-License-Identifier: BUSL-1.1
"""Reading a setting that may be wrong, and saying so without repeating it.

A message that ends the start is written to the server log and copied into
support requests. It names the setting, the place in it (the number of an
entry, the name of a field) and the reason -- never what was entered: anything
may stand there by mistake, a password too. Every setting that can stop the
start words its message this way; the helpers here cover what several of them
share.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Literal


def invalid(name: str, raw: str) -> str:
    """The beginning of a message about a setting with an unusable value.

    :param name: the environment variable.
    :param raw: its text; not repeated. Two mistakes that are hard to see in
        a settings file are named: nothing in it, and quotation marks that
        belong to the value.
    :returns: ``"Invalid <name>"``, with the mistake in brackets where it is
        one of the two.
    """

    text = raw.strip()
    if not text:
        return f"Invalid {name} (it is set but empty)"
    if text[0] in "\"'" or text[-1] in "\"'":
        return f"Invalid {name} (it is written with quotation marks)"
    return f"Invalid {name}"


def whole_number(name: str, default: int) -> int:
    """Read a whole number from the environment.

    Takes what ``int`` takes, for the settings that always did; a new one
    uses the stricter :mod:`procworks.env_numbers`.

    :param name: the environment variable.
    :param default: the value when it is not set or empty.
    :returns: the number.
    :raises ValueError: the setting is no whole number.
    """

    raw = os.environ.get(name) or str(default)
    try:
        return int(raw)
    except ValueError:
        raise ValueError(
            f"{invalid(name, raw)}: expected a whole number (without the variable: {default})."
        ) from None


def read_json(name: str, raw: str, *, holds: Literal["path", "json", "either"] = "either") -> Any:
    """Read the JSON a setting holds itself or names the file of.

    :param name: the environment variable, for the messages.
    :param raw: its text.
    :param holds: what the setting is for: the path of a file, the JSON, or
        either (then an existing file goes first).
    :returns: the parsed value.
    :raises ValueError: the file cannot be read or the text is no JSON. The
        message says what the parser expected and where (line and column).
        Neither the text nor the path is repeated -- the JSON may have been
        entered where a path belongs.
    """

    from_file = holds == "path" or (holds == "either" and os.path.isfile(raw))
    text = raw
    if from_file:
        try:
            text = Path(raw).read_text(encoding="utf-8")
        except OSError as exc:
            reason = exc.strerror or type(exc).__name__
            raise ValueError(
                f"Invalid {name}: the file it names cannot be read ({reason})."
            ) from None
        except UnicodeDecodeError:
            raise ValueError(f"Invalid {name}: the file it names is no UTF-8 text.") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        what = "the file it names is not JSON"
        if not from_file:
            what = "it names no file and is not JSON" if holds == "either" else "it is not JSON"
        raise ValueError(
            f"Invalid {name}: {what} "
            f"({exc.msg} in line {exc.lineno}, column {exc.colno})."
        ) from None
    except RecursionError:
        raise ValueError(f"Invalid {name}: its JSON is nested too deeply.") from None
