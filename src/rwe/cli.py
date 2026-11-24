"""Command-line interface for read-write-edit-tools."""

import os
import stat
import sys

from . import __version__

MAX_READ_LINES = 1000
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_READ_CHUNK_SIZE = 1024 * 1024
_DELETE = object()

USAGE = """\
Usage:
  rwe read FILE [RANGE]
  rwe write FILE CONTENT
  rwe edit FILE EDITS

Ranges (hexadecimal, inclusive):
  b7          Only line b7
  01:64       Lines 01 through 64
  01:         Line 01 through end of file
  :64         Beginning through line 64

Edits (one quoted argument):
  01: Replacement for original line 01
  Additional lines in the same replacement
  b7: Replacement for original line b7
  02-         Delete original line 02 (removes the line entirely)
  A delete block ('HEX-') takes no content: nothing after the '-' and no continuation lines.

Every edit address refers to the original file, before any edits are applied.
Use '-' as CONTENT or EDITS to read it from standard input.
Line addresses are 1-based hexadecimal. Read prints at most 1000 lines.
"""


class RweError(Exception):
    """An expected, user-facing command error."""


def _line_width(line_count):
    return max(2, len(format(max(line_count, 1), "x")))


def _parse_hex(value):
    if not value or any(character not in _HEX_DIGITS for character in value):
        raise RweError(f"invalid hexadecimal line address: {value!r}")
    number = int(value, 16)
    if number == 0:
        raise RweError("line addresses are 1-based; 00 is not valid")
    return number


def _parse_range(value):
    if ":" not in value:
        number = _parse_hex(value)
        return number, number

    if value.count(":") != 1:
        raise RweError(f"invalid range: {value!r} (example: 01:64)")
    start_text, end_text = value.split(":")
    start = _parse_hex(start_text) if start_text else 1
    end = _parse_hex(end_text) if end_text else None
    if end is not None and end < start:
        raise RweError(f"range end precedes its start: {value!r}")
    return start, end


def _display_path(path):
    return os.fspath(path)


def _read_command(path, range_text=None):
    explicit_range = range_text is not None
    start, end = _parse_range(range_text) if explicit_range else (1, None)
    selected = []
    total = 0

    try:
        with open(path, "rb") as source:
            for total, raw_line in enumerate(source, 1):
                if (
                    len(selected) < MAX_READ_LINES
                    and total >= start
                    and (end is None or total <= end)
                ):
                    if raw_line.endswith(b"\n"):
                        raw_line = raw_line[:-1]
                        if raw_line.endswith(b"\r"):
                            raw_line = raw_line[:-1]
                    selected.append((total, raw_line))
                if len(selected) == MAX_READ_LINES or (
                    end is not None and total >= end
                ):
                    break

            # Width depends on the whole file, but once the requested content
            # is collected there is no reason to iterate over every later line
            # in Python. Count newlines in large chunks instead.
            remainder_has_data = False
            remainder_ends_with_newline = True
            while True:
                chunk = source.read(_READ_CHUNK_SIZE)
                if not chunk:
                    break
                remainder_has_data = True
                remainder_ends_with_newline = chunk.endswith(b"\n")
                total += chunk.count(b"\n")
            if remainder_has_data and not remainder_ends_with_newline:
                total += 1
    except OSError as exc:
        raise RweError(f"cannot read {_display_path(path)!r}: {exc}") from exc

    if explicit_range and start > total:
        raise RweError(
            f"line {start:x} is outside the file "
            f"({total} lines total)"
        )

    width = _line_width(total)
    output = []
    for number, raw_line in selected:
        try:
            text = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RweError(
                f"line {number:x} is not valid UTF-8: {exc}"
            ) from exc
        output.append(f"{number:0{width}x}: {text}\n")
    sys.stdout.write("".join(output))

    requested_end = total if end is None else min(end, total)
    if requested_end >= start + MAX_READ_LINES:
        next_line = start + MAX_READ_LINES
        print(
            f"rwe: showing at most {MAX_READ_LINES} lines; "
            f"continue at line {next_line:0{width}x}",
            file=sys.stderr,
        )
    return 0


def _stdin_bytes():
    try:
        return sys.stdin.buffer.read()
    except AttributeError:
        return sys.stdin.read().encode("utf-8")
    except UnicodeError as exc:
        raise RweError(f"cannot decode standard input as UTF-8: {exc}") from exc


def _write_command(path, content):
    data = _stdin_bytes() if content == "-" else content.encode("utf-8")
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError as exc:
        raise RweError(
            f"refusing to overwrite {_display_path(path)!r}: it already exists; "
            "use 'rwe edit', or remove the file before using 'rwe write'"
        ) from exc
    except OSError as exc:
        raise RweError(f"cannot create {_display_path(path)!r}: {exc}") from exc

    try:
        with os.fdopen(descriptor, "wb") as destination:
            destination.write(data)
    except OSError as exc:
        raise RweError(f"cannot write {_display_path(path)!r}: {exc}") from exc

    print(f"Created {_display_path(path)} ({len(data)} bytes)")
    return 0


def _edit_header(line):
    address, separator, content = line.partition(":")
    if (
        not separator
        or not address
        or any(character not in _HEX_DIGITS for character in address)
    ):
        return None
    if content.startswith((" ", "\t")):
        content = content[1:]
    return address, content


def _delete_header(line):
    address, separator, rest = line.partition("-")
    if (
        not separator
        or not address
        or any(character not in _HEX_DIGITS for character in address)
    ):
        return None
    return address, rest


def _unescape_content_line(line):
    if line.startswith("\\"):
        rest = line[1:]
        if _edit_header(rest) is not None or _delete_header(rest) is not None:
            return rest
        inner = rest.lstrip("\\")
        if inner != rest and (
            _edit_header(inner) is not None or _delete_header(inner) is not None
        ):
            return rest
    return line


def _parse_edits(spec):
    spec = spec.replace("\r\n", "\n").replace("\r", "\n")
    lines = spec.split("\n")
    trailing_newline = spec.endswith("\n")
    last_index = len(lines) - 1
    edits = {}
    current = None
    for index, line in enumerate(lines):
        delete = _delete_header(line)
        header = _edit_header(line)
        if delete is not None:
            address_text, rest = delete
            if rest:
                raise RweError(f"delete block cannot have content: {line!r}")
            address = _parse_hex(address_text)
            if address in edits:
                raise RweError(f"duplicate edit address: {address:x}")
            edits[address] = _DELETE
            current = _DELETE
        elif header is not None:
            address_text, content = header
            address = _parse_hex(address_text)
            if address in edits:
                raise RweError(f"duplicate edit address: {address:x}")
            current = [content]
            edits[address] = current
        elif current is _DELETE:
            if not (trailing_newline and index == last_index and line == ""):
                raise RweError("delete block cannot have content")
        elif current is None:
            if line.strip():
                raise RweError("content is not allowed before the first edit block")
        else:
            current.append(_unescape_content_line(line))
    if not edits:
        raise RweError("no edit blocks found (example: '01: replacement')")
    if trailing_newline and current is not None and current is not _DELETE:
        current.pop()
    return edits


def _split_ending(raw_line):
    if raw_line.endswith(b"\r\n"):
        return raw_line[:-2], b"\r\n"
    if raw_line.endswith(b"\n"):
        return raw_line[:-1], b"\n"
    return raw_line, b""


def _edit_command(path, spec):
    if spec == "-":
        try:
            spec = _stdin_bytes().decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RweError(f"standard input is not valid UTF-8: {exc}") from exc
    edits = _parse_edits(spec)
    target = os.path.realpath(path)

    try:
        original_stat = os.stat(target)
        if not stat.S_ISREG(original_stat.st_mode):
            raise RweError(f"not a regular file: {_display_path(path)!r}")
        with open(target, "rb") as source:
            lines = source.readlines()
    except OSError as exc:
        raise RweError(f"cannot edit {_display_path(path)!r}: {exc}") from exc

    for number, raw_line in enumerate(lines, 1):
        content, _ = _split_ending(raw_line)
        try:
            content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RweError(
                f"line {number:x} is not valid UTF-8; file left unchanged: {exc}"
            ) from exc

    for address in edits:
        if address > len(lines):
            raise RweError(
                f"line {address:x} is outside the file "
                f"({len(lines)} lines total)"
            )

    default_ending = b"\n"
    for raw_line in lines:
        _, ending = _split_ending(raw_line)
        if ending:
            default_ending = ending
            break
    original_terminated = bool(_split_ending(lines[-1])[1])

    # Addresses refer to the original file. Bottom-up application keeps them
    # valid even when an earlier replacement expands to several lines.
    for address in sorted(edits, reverse=True):
        if edits[address] is _DELETE:
            del lines[address - 1]
            continue
        _, original_ending = _split_ending(lines[address - 1])
        try:
            replacement = [line.encode("utf-8") for line in edits[address]]
        except UnicodeEncodeError as exc:
            raise RweError(f"cannot encode replacement as UTF-8: {exc}") from exc
        rendered = []
        for index, line in enumerate(replacement):
            if original_ending:
                ending = original_ending
            else:
                ending = b"" if index == len(replacement) - 1 else default_ending
            rendered.append(line + ending)
        lines[address - 1 : address] = rendered

    # Preserve the original file's final-newline state after deletions.
    if lines:
        content, ending = _split_ending(lines[-1])
        if original_terminated and not ending:
            lines[-1] = content + default_ending
        elif not original_terminated and ending:
            lines[-1] = content

    directory = os.path.dirname(target) or "."
    basename = os.path.basename(target)
    descriptor = None
    temporary_path = None
    try:
        # Keep tempfile (and its transitive imports) off read/write startup.
        import tempfile

        descriptor, temporary_path = tempfile.mkstemp(
            dir=directory, prefix=f".{basename}.", suffix=".rwe-tmp"
        )
        with os.fdopen(descriptor, "wb") as destination:
            descriptor = None
            destination.writelines(lines)
            destination.flush()
            os.fchmod(destination.fileno(), stat.S_IMODE(original_stat.st_mode))
        os.replace(temporary_path, target)
        temporary_path = None
    except OSError as exc:
        raise RweError(
            f"cannot save edits to {_display_path(path)!r}: {exc}"
        ) from exc
    finally:
        if descriptor is not None:
            os.close(descriptor)
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass

    print(f"Edited {_display_path(path)} ({len(edits)} original line addresses)")
    return 0


def _usage_error(message):
    print(f"rwe: {message}", file=sys.stderr)
    print(USAGE, file=sys.stderr, end="")
    return 2


def _dispatch(arguments):
    command = arguments[0]
    operands = arguments[1:]

    if len(operands) == 1 and operands[0] in ("-h", "--help"):
        print(USAGE, end="")
        return 0
    if operands and operands[0] == "--":
        operands = operands[1:]

    if command == "read":
        if len(operands) not in (1, 2):
            return _usage_error("read requires FILE and accepts an optional RANGE")
        return _read_command(operands[0], operands[1] if len(operands) == 2 else None)

    if command == "write":
        if len(operands) != 2:
            return _usage_error("write requires FILE and one quoted CONTENT argument")
        return _write_command(operands[0], operands[1])

    if command == "edit":
        if len(operands) != 2:
            return _usage_error("edit requires FILE and one quoted EDITS argument")
        return _edit_command(operands[0], operands[1])

    return _usage_error(f"unknown command: {command!r}")


def main(argv=None):
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        return _usage_error("a command is required")
    if arguments[0] in ("-h", "--help"):
        print(USAGE, end="")
        return 0
    if arguments[0] in ("-V", "--version"):
        print(__version__)
        return 0

    try:
        return _dispatch(arguments)
    except RweError as exc:
        print(f"rwe: {exc}", file=sys.stderr)
        return 1
    except BrokenPipeError:
        # Match normal Unix filter behavior when the consumer closes a pipe.
        try:
            sys.stdout.close()
        except OSError:
            pass
        return 0
    except KeyboardInterrupt:
        print("rwe: interrupted", file=sys.stderr)
        return 130
