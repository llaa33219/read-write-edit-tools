"""Command-line interface for read-write-edit-tools."""

import os
import stat
import sys

from . import __version__

MAX_READ_LINES = 1000
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_READ_CHUNK_SIZE = 1024 * 1024

USAGE = """\
Usage:
  rwe read FILE [RANGE]
  rwe write FILE CONTENT
  rwe edit FILE OLD NEW [OLD NEW ...]

Ranges (hexadecimal, inclusive):
  b7          Only line b7
  01:64       Lines 01 through 64
  01:         Line 01 through end of file
  :64         Beginning through line 64

Edits:
  OLD: 'HEX: original content' lines copied from read; content must match exactly.
  NEW: replacement lines, no prefixes. '' deletes; '\\n' is one blank line.
  Each OLD/NEW pair replaces one region; all pairs use the original file.
  All addressed lines are removed and NEW is inserted at the lowest address.
  At most one argument may be '-' to read it from standard input.

Every edit address refers to the original file, before any edits are applied.
Use '-' as CONTENT to read it from standard input.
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


def _parse_old(spec):
    spec = spec.replace("\r\n", "\n").replace("\r", "\n")
    if spec.endswith("\n"):
        spec = spec[:-1]
    if spec == "":
        raise RweError(
            "no edit addresses given (example: '01: original line')"
        )
    edits = {}
    for line in spec.split("\n"):
        address_text, separator, content = line.partition(":")
        if (
            not separator
            or not address_text
            or any(character not in _HEX_DIGITS for character in address_text)
        ):
            raise RweError(f"expected 'HEX: original content', got: {line!r}")
        address = _parse_hex(address_text)
        if address in edits:
            raise RweError(f"duplicate edit address: {address:x}")
        if content.startswith((" ", "\t")):
            content = content[1:]
        edits[address] = content
    if len(edits) > 1:
        addresses = sorted(edits)
        if addresses[-1] - addresses[0] + 1 != len(addresses):
            raise RweError(
                "addresses in one OLD must be contiguous; split separated"
                " regions into OLD NEW pairs (got"
                f" {', '.join(format(a, 'x') for a in addresses)})"
            )
    return edits


def _parse_new(spec):
    spec = spec.replace("\r\n", "\n").replace("\r", "\n")
    if spec == "":
        return []
    if spec.endswith("\n"):
        spec = spec[:-1]
    return spec.split("\n")


def _split_ending(raw_line):
    if raw_line.endswith(b"\r\n"):
        return raw_line[:-2], b"\r\n"
    if raw_line.endswith(b"\n"):
        return raw_line[:-1], b"\n"
    return raw_line, b""


def _edit_command(path, args):
    if args.count("-") > 1:
        raise RweError("only one argument may be '-' (stdin)")
    pairs = []
    seen = {}
    for index in range(0, len(args), 2):
        old_spec, new_spec = args[index], args[index + 1]
        if old_spec == "-":
            try:
                old_spec = _stdin_bytes().decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RweError(
                    f"OLD {index // 2 + 1} from standard input is not valid"
                    f" UTF-8: {exc}"
                ) from exc
        elif new_spec == "-":
            try:
                new_spec = _stdin_bytes().decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RweError(
                    f"NEW {index // 2 + 1} from standard input is not valid"
                    f" UTF-8: {exc}"
                ) from exc
        old = _parse_old(old_spec)
        new_lines = _parse_new(new_spec)
        for address in old:
            if address in seen:
                raise RweError(f"duplicate edit address: {address:x}")
            seen[address] = len(pairs)
        pairs.append((old, new_lines))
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

    for address in seen:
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

    # Mis-edit guard: the given original content must match the file exactly,
    # or the whole operation is refused and the file is left unchanged.
    for old, _ in pairs:
        for address in sorted(old):
            expected = old[address]
            actual = _split_ending(lines[address - 1])[0].decode("utf-8")
            if actual != expected:
                raise RweError(
                    f"line {address:x} does not match the given original"
                    f" content; file left unchanged (expected {expected!r},"
                    f" found {actual!r})"
                )

    # Each pair removes all of its addressed lines and inserts its NEW at
    # the pair's lowest address. All pairs are computed against the original
    # file and applied in one pass, so interleaved pairs and size changes
    # stay safe.
    removed = set(seen)
    insert_at = {}
    for old, new_lines in pairs:
        try:
            new_bytes = [line.encode("utf-8") for line in new_lines]
        except UnicodeEncodeError as exc:
            raise RweError(
                f"cannot encode replacement as UTF-8: {exc}"
            ) from exc
        insert_at[min(old)] = [line + default_ending for line in new_bytes]
    result = []
    for index in range(1, len(lines) + 1):
        if index in insert_at:
            result.extend(insert_at[index])
        if index not in removed:
            result.append(lines[index - 1])
    lines = result

    # Preserve the original file's final-newline state after edits.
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

    print(f"Edited {_display_path(path)} ({len(seen)} original line addresses)")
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
        if len(operands) < 3 or (len(operands) - 1) % 2 != 0:
            return _usage_error(
                "edit requires FILE and one or more OLD NEW pairs"
            )
        return _edit_command(operands[0], operands[1:])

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
