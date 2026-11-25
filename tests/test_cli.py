import io
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from rwe import __version__
from rwe.cli import MAX_READ_LINES, main


class CliTestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)

    def run_main(self, *arguments, stdin=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        stdin = io.StringIO(stdin) if stdin is not None else sys.stdin
        with patch("sys.stdin", stdin), redirect_stdout(stdout), redirect_stderr(stderr):
            result = main(list(arguments))
        return result, stdout.getvalue(), stderr.getvalue()

    def write_file(self, name, data, binary=False):
        path = self.root / name
        if binary:
            path.write_bytes(data)
        else:
            path.write_text(data, encoding="utf-8", newline="")
        return path


class ReadTests(CliTestCase):
    def test_read_prefixes_lowercase_hex_line_numbers(self):
        path = self.write_file("sample.txt", "first\nsecond\nthird")
        code, stdout, stderr = self.run_main("read", str(path))
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "01: first\n02: second\n03: third\n")
        self.assertEqual(stderr, "")

    def test_read_empty_file_and_single_empty_line(self):
        empty = self.write_file("empty.txt", "")
        one_empty = self.write_file("one-empty.txt", "\n")
        self.assertEqual(self.run_main("read", str(empty)), (0, "", ""))
        self.assertEqual(
            self.run_main("read", str(one_empty)), (0, "01: \n", "")
        )

    def test_read_single_line_and_inclusive_range_use_hex(self):
        path = self.write_file(
            "lines.txt", "".join(f"line-{number}\n" for number in range(1, 184))
        )
        code, stdout, _ = self.run_main("read", str(path), "b7")
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "b7: line-183\n")

        code, stdout, _ = self.run_main("read", str(path), "fe:b0")
        self.assertEqual(code, 1)  # Reversed: fe > b0; no content is read.
        self.assertEqual(stdout, "")

        code, stdout, _ = self.run_main("read", str(path), "B6:B7")
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "b6: line-182\nb7: line-183\n")

        code, stdout, _ = self.run_main("read", str(path), "b6:b7")
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "b6: line-182\nb7: line-183\n")

    def test_read_open_ended_ranges(self):
        path = self.write_file("lines.txt", "a\nb\nc\nd\n")
        self.assertEqual(
            self.run_main("read", str(path), "02:"),
            (0, "02: b\n03: c\n04: d\n", ""),
        )
        self.assertEqual(
            self.run_main("read", str(path), ":02"),
            (0, "01: a\n02: b\n", ""),
        )

    def test_read_grows_width_at_256_lines(self):
        path = self.write_file(
            "wide.txt", "".join(f"{number}\n" for number in range(1, 257))
        )
        code, stdout, _ = self.run_main("read", str(path), "01:02")
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "001: 1\n002: 2\n")
        self.assertEqual(
            self.run_main("read", str(path), "100")[1], "100: 256\n"
        )

    def test_read_grows_width_at_4096_lines(self):
        path = self.write_file(
            "wider.txt", "".join(f"{number}\n" for number in range(1, 4097))
        )
        self.assertEqual(
            self.run_main("read", str(path), "1000")[1], "1000: 4096\n"
        )
        self.assertEqual(
            self.run_main("read", str(path), "01")[1], "0001: 1\n"
        )

    def test_read_range_still_knows_width_from_rest_of_file(self):
        path = self.write_file(
            "wide.txt", "".join(f"{number}\n" for number in range(1, 501))
        )
        code, stdout, stderr = self.run_main("read", str(path), "01:02")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(stdout, "001: 1\n002: 2\n")

    def test_read_caps_default_output_at_1000_lines(self):
        path = self.write_file("long.txt", "x\n" * (MAX_READ_LINES + 1))
        code, stdout, stderr = self.run_main("read", str(path))
        self.assertEqual(code, 0)
        self.assertEqual(len(stdout.splitlines()), MAX_READ_LINES)
        self.assertTrue(stdout.startswith("001: x\n"))
        self.assertTrue(stdout.endswith("3e8: x\n"))
        self.assertIn("continue at line 3e9", stderr)

    def test_read_caps_ranges_and_reports_actual_next_line(self):
        path = self.write_file("long.txt", "x\n" * (MAX_READ_LINES + 2))
        code, stdout, stderr = self.run_main("read", str(path), "02:")
        self.assertEqual(code, 0)
        self.assertEqual(len(stdout.splitlines()), MAX_READ_LINES)
        self.assertTrue(stdout.startswith("002: x\n"))
        self.assertTrue(stdout.endswith("3e9: x\n"))
        self.assertIn("continue at line 3ea", stderr)

    def test_read_cap_counts_unterminated_final_line(self):
        path = self.write_file("long.txt", "x\n" * MAX_READ_LINES + "last")
        code, stdout, stderr = self.run_main("read", str(path))
        self.assertEqual(code, 0)
        self.assertEqual(len(stdout.splitlines()), MAX_READ_LINES)
        self.assertIn("continue at line 3e9", stderr)

    def test_read_finite_range_without_extra_data_has_no_cap_warning(self):
        path = self.write_file("lines.txt", "a\nb\nc\n")
        self.assertEqual(
            self.run_main("read", str(path), "01:02"),
            (0, "01: a\n02: b\n", ""),
        )

    def test_read_rejects_invalid_or_out_of_bounds_ranges(self):
        path = self.write_file("lines.txt", "a\nb\n")
        original = path.read_bytes()
        for value in ("00", "xyz", "03", "02:01", "01:02:03"):
            with self.subTest(value=value):
                code, stdout, stderr = self.run_main("read", str(path), value)
                self.assertEqual(code, 1)
                self.assertEqual(stdout, "")
                self.assertIn("rwe:", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_read_reports_missing_file(self):
        code, stdout, stderr = self.run_main("read", str(self.root / "missing"))
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("cannot read", stderr)

    def test_read_rejects_non_utf8_selected_content(self):
        path = self.write_file("binary.txt", b"ok\n\xff\n", binary=True)
        code, stdout, stderr = self.run_main("read", str(path))
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("UTF-8", stderr)

    def test_read_supports_dash_prefixed_filename(self):
        path = self.write_file("-notes.txt", "ok\n")
        old_cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old_cwd)
        self.assertEqual(
            self.run_main("read", "--", "-notes.txt"), (0, "01: ok\n", "")
        )
        self.assertTrue(path.exists())


class WriteTests(CliTestCase):
    def test_write_preserves_multiline_unicode_content_exactly(self):
        path = self.root / "new.txt"
        content = "first line\nsecond line\n\nlast line"
        code, stdout, stderr = self.run_main("write", str(path), content)
        self.assertEqual(code, 0)
        self.assertEqual(path.read_bytes(), content.encode("utf-8"))
        self.assertIn("Created", stdout)
        self.assertEqual(stderr, "")

    def test_write_empty_file(self):
        path = self.root / "empty.txt"
        self.assertEqual(self.run_main("write", str(path), "")[0], 0)
        self.assertEqual(path.read_bytes(), b"")

    def test_write_refuses_to_overwrite_any_existing_path(self):
        path = self.write_file("existing.txt", "original")
        code, stdout, stderr = self.run_main("write", str(path), "replacement")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("refusing to overwrite", stderr)
        self.assertEqual(path.read_bytes(), b"original")

    def test_write_reads_standard_input_when_content_is_dash(self):
        path = self.root / "stdin.txt"
        code, _, _ = self.run_main("write", str(path), "-", stdin="a\nb\n")
        self.assertEqual(code, 0)
        self.assertEqual(path.read_bytes(), b"a\nb\n")

    def test_write_reports_missing_parent(self):
        path = self.root / "missing" / "file.txt"
        code, _, stderr = self.run_main("write", str(path), "content")
        self.assertEqual(code, 1)
        self.assertIn("cannot create", stderr)


class EditTests(CliTestCase):
    def test_edit_replaces_middle_line(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, stdout, stderr = self.run_main("edit", str(path), "02: b", "X")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("1 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"a\nX\nc\n")

    def test_edit_shrinks_three_lines_to_two(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, _ = self.run_main(
            "edit", str(path), "01: a\n02: b\n03: c", "x\ny"
        )
        self.assertEqual(code, 0)
        self.assertEqual(path.read_bytes(), b"x\ny\n")

    def test_edit_expands_two_lines_to_five(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        code, stdout, _ = self.run_main(
            "edit", str(path), "01: a\n02: b", "1\n2\n3\n4\n5"
        )
        self.assertEqual(code, 0)
        self.assertIn("2 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"1\n2\n3\n4\n5\n")

    def test_edit_delete_single_line(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02: b", "")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\nc\n")

    def test_edit_delete_all_lines(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "01: a\n02: b", "")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"")

    def test_edit_new_single_blank_line(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02: b", "\n")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\n\nc\n")

    def test_edit_new_two_blank_lines(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "02: b", "\n\n")[0], 0)
        self.assertEqual(path.read_bytes(), b"a\n\n\nc\n")

    def test_edit_new_trailing_newline_is_terminator(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "02: b", "X\n")[0], 0)
        self.assertEqual(path.read_bytes(), b"a\nX\nc\n")

    def test_edit_non_contiguous_replacement(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, stdout, stderr = self.run_main(
            "edit", str(path), "01: a", "x", "03: c", "y"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("2 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"x\nb\ny\n")

    def test_edit_non_contiguous_deletion(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "01: a", "", "03: c", ""
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"b\n")

    def test_edit_non_contiguous_four_line_file(self):
        path = self.write_file("lines.txt", b"a\nb\nc\nd\n", binary=True)
        self.assertEqual(
            self.run_main("edit", str(path), "01: a", "X", "04: d", "")[0], 0
        )
        self.assertEqual(path.read_bytes(), b"X\nb\nc\n")

    def test_edit_rejects_non_contiguous_old(self):
        original = b"a\nb\nc\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, stdout, stderr = self.run_main(
            "edit", str(path), "01: a\n03: c", "x\ny"
        )
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("must be contiguous", stderr)
        self.assertIn("OLD NEW pairs", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_rejects_non_contiguous_old_in_second_pair(self):
        original = b"a\nb\nc\nd\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "01: a", "X", "02: b\n04: d", "Y"
        )
        self.assertEqual(code, 1)
        self.assertIn("must be contiguous", stderr)
        self.assertIn("OLD NEW pairs", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_old_contiguous_two_addresses(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, stdout, stderr = self.run_main(
            "edit", str(path), "01: a\n02: b", "X"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("2 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"X\nc\n")

    def test_edit_old_contiguous_three_addresses(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, stdout, stderr = self.run_main(
            "edit", str(path), "01: a\n02: b\n03: c", "X"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("3 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"X\n")

    def test_edit_old_single_address(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, stdout, stderr = self.run_main("edit", str(path), "02: b", "X")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("1 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"a\nX\nc\n")

    def test_edit_two_pairs_each_contiguous(self):
        path = self.write_file("lines.txt", b"a\nb\nc\nd\ne\n", binary=True)
        code, stdout, stderr = self.run_main(
            "edit", str(path), "01: a\n02: b", "X", "04: d\n05: e", "Y"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("4 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"X\nc\nY\n")

    def test_edit_old_line_order_is_irrelevant(self):
        first = self.write_file("first.txt", b"a\nb\nc\n", binary=True)
        second = self.write_file("second.txt", b"a\nb\nc\n", binary=True)
        self.assertEqual(
            self.run_main("edit", str(first), "02: b\n01: a", "x\ny")[0], 0
        )
        self.assertEqual(
            self.run_main("edit", str(second), "01: a\n02: b", "x\ny")[0], 0
        )
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(first.read_bytes(), b"x\ny\nc\n")

    def test_edit_content_mismatch_rejects_whole_operation(self):
        original = b"a\nb\nc\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, stdout, stderr = self.run_main("edit", str(path), "02: WRONG", "X")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("does not match the given original content", stderr)
        self.assertIn("file left unchanged", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_content_mismatch_among_non_contiguous(self):
        original = b"a\nb\nc\nd\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "01: a", "X", "03: nope\n04: d", "Y"
        )
        self.assertEqual(code, 1)
        self.assertIn("line 3 does not match", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_old_plain_continuation_line_rejected(self):
        original = b"a\nb\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, _, stderr = self.run_main("edit", str(path), "01: a\nplain", "X")
        self.assertEqual(code, 1)
        self.assertIn("expected 'HEX: original content'", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_old_trailing_newline_tolerated(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02: b\n", "X")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\nX\nc\n")

    def test_edit_old_strips_exactly_one_space_after_colon(self):
        original = b"a\nb\nc\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02:  b", "X")
        self.assertEqual(code, 1)
        self.assertIn("file left unchanged", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_old_without_space_after_colon(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02:b", "X")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\nX\nc\n")

    def test_edit_preserves_crlf(self):
        path = self.write_file("crlf.txt", b"a\r\nb\r\nc\r\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02: b", "X")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\r\nX\r\nc\r\n")

    def test_edit_unterminated_last_line_delete(self):
        path = self.write_file("lines.txt", b"a\nb\nc", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "03: c", "")[0], 0)
        self.assertEqual(path.read_bytes(), b"a\nb")

    def test_edit_unterminated_delete_all_but_first(self):
        path = self.write_file("lines.txt", b"a\nb", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "02: b", "")[0], 0)
        self.assertEqual(path.read_bytes(), b"a")

    def test_edit_reads_old_from_standard_input(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "-", "X", stdin="02: b\n"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\nX\nc\n")

    def test_edit_reads_new_from_standard_input(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "02: b", "-", stdin="X\n"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\nX\nc\n")

    def test_edit_rejects_both_dashes(self):
        original = b"a\nb\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, _, stderr = self.run_main("edit", str(path), "-", "-")
        self.assertEqual(code, 1)
        self.assertIn("only one argument may be '-'", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_two_separated_pairs(self):
        path = self.write_file("lines.txt", b"a\nb\nc\nd\ne\nf\n", binary=True)
        code, stdout, stderr = self.run_main(
            "edit",
            str(path),
            "01: a\n02: b",
            "X",
            "05: e\n06: f",
            "Y",
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("4 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"X\nc\nd\nY\n")

    def test_edit_two_pairs_both_changing_size(self):
        path = self.write_file("lines.txt", b"a\nb\nc\nd\n", binary=True)
        code, _, stderr = self.run_main(
            "edit",
            str(path),
            "01: a\n02: b",
            "1\n2\n3",
            "03: c\n04: d",
            "Z",
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"1\n2\n3\nZ\n")

    def test_edit_interleaved_pairs(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "01: a", "X", "03: c", "X2", "02: b", ""
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"X\nX2\n")

    def test_edit_pair_order_is_irrelevant(self):
        first = self.write_file("first.txt", b"a\nb\nc\nd\ne\nf\n", binary=True)
        second = self.write_file("second.txt", b"a\nb\nc\nd\ne\nf\n", binary=True)
        self.assertEqual(
            self.run_main(
                "edit", str(first), "01: a\n02: b", "X", "05: e\n06: f", "Y"
            )[0],
            0,
        )
        self.assertEqual(
            self.run_main(
                "edit", str(second), "05: e\n06: f", "Y", "01: a\n02: b", "X"
            )[0],
            0,
        )
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(first.read_bytes(), b"X\nc\nd\nY\n")

    def test_edit_rejects_cross_pair_duplicate_address(self):
        original = b"a\nb\nc\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "01: a", "X", "01: a", "Y"
        )
        self.assertEqual(code, 1)
        self.assertIn("duplicate edit address", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_mismatch_in_second_pair_rejects_whole_operation(self):
        original = b"a\nb\nc\nd\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "01: a", "X", "03: WRONG", "Y"
        )
        self.assertEqual(code, 1)
        self.assertIn("does not match the given original content", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_delete_pair_and_replace_pair(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "02: b", "", "03: c", "Z"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\nZ\n")

    def test_edit_three_pairs(self):
        path = self.write_file("lines.txt", b"a\nb\nc\nd\ne\n", binary=True)
        code, stdout, stderr = self.run_main(
            "edit", str(path), "01: a", "X", "03: c", "Y", "05: e", "Z"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("3 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"X\nb\nY\nd\nZ\n")

    def test_edit_rejects_invalid_addresses(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        cases = (
            ("01: a\n1: a", "duplicate edit address"),
            ("zz: x", "expected 'HEX: original content'"),
            ("00: x", "1-based"),
            ("09: x", "outside the file"),
            ("", "no edit addresses given"),
        )
        for old_spec, message in cases:
            with self.subTest(old_spec=old_spec):
                code, _, stderr = self.run_main("edit", str(path), old_spec, "X")
                self.assertEqual(code, 1)
                self.assertIn(message, stderr)
                self.assertEqual(path.read_bytes(), b"a\nb\n")

    def test_edit_rejects_empty_target_file(self):
        path = self.write_file("empty.txt", b"", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "01: x", "X")
        self.assertEqual(code, 1)
        self.assertIn("outside the file", stderr)
        self.assertEqual(path.read_bytes(), b"")

    def test_edit_rejects_fifo_without_hanging(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo unavailable")
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        code, stdout, stderr = self.run_main("edit", str(fifo), "01: x", "X")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("not a regular file", stderr)

    def test_edit_rejects_non_regular_before_reading(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo unavailable")
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        code, _, stderr = self.run_main("edit", str(fifo), "01: x", "X")
        self.assertEqual(code, 1)
        self.assertIn("not a regular file", stderr)
        code, _, stderr = self.run_main("edit", str(self.root), "01: x", "X")
        self.assertEqual(code, 1)
        self.assertIn("not a regular file", stderr)

    def test_edit_preserves_permissions_and_leaves_no_temp_file(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        path.chmod(0o640)
        before = set(self.root.iterdir())
        self.assertEqual(self.run_main("edit", str(path), "02: b", "X")[0], 0)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(path.read_bytes(), b"a\nX\n")
        self.assertEqual(set(self.root.iterdir()), before)

    def test_edit_preserves_setuid_setgid_bits(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        path.chmod(0o6755)
        if stat.S_IMODE(path.stat().st_mode) != 0o6755:
            self.skipTest("filesystem stripped setuid/setgid bits")
        self.assertEqual(self.run_main("edit", str(path), "02: b", "X")[0], 0)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o6755)
        self.assertEqual(path.read_bytes(), b"a\nX\n")

    def test_edit_through_symlink_updates_target_not_link(self):
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks unavailable")
        target = self.write_file("target.txt", b"a\nb\n", binary=True)
        link = self.root / "link.txt"
        link.symlink_to(target.name)
        self.assertEqual(self.run_main("edit", str(link), "02: b", "X")[0], 0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b"a\nX\n")

    def test_edit_rejects_non_utf8_file_without_changes(self):
        original = b"ok\n\xff\n"
        path = self.write_file("binary.txt", original, binary=True)
        code, _, stderr = self.run_main("edit", str(path), "01: changed", "X")
        self.assertEqual(code, 1)
        self.assertIn("UTF-8", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_replace_failure_preserves_original_and_cleans_temp(self):
        original = b"a\nb\n"
        path = self.write_file("lines.txt", original, binary=True)
        with patch("rwe.cli.os.replace", side_effect=OSError("injected failure")):
            code, _, stderr = self.run_main("edit", str(path), "01: a", "X")
        self.assertEqual(code, 1)
        self.assertIn("injected failure", stderr)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(set(self.root.iterdir()), {path})

    def test_edit_reads_old_of_second_pair_from_standard_input(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "02: b", "X", "-", "Y", stdin="03: c\n"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\nX\nY\n")

    def test_edit_rejects_two_dashes_across_pairs(self):
        original = b"a\nb\nc\n"
        path = self.write_file("lines.txt", original, binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "-", "X", "02: b", "-"
        )
        self.assertEqual(code, 1)
        self.assertIn("only one argument may be '-'", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_rejects_odd_operand_counts(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        self.assertEqual(self.run_main("edit", str(path))[0], 2)
        self.assertEqual(self.run_main("edit", str(path), "01: a")[0], 2)
        self.assertEqual(
            self.run_main("edit", str(path), "01: a", "X", "02: b")[0], 2
        )
        self.assertEqual(
            self.run_main("edit", str(path), "01: a", "X", "02: b", "Y")[0],
            0,
        )
        self.assertEqual(path.read_bytes(), b"X\nY\n")

    def test_edit_crlf_with_two_pairs(self):
        path = self.write_file("crlf.txt", b"a\r\nb\r\nc\r\nd\r\n", binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "01: a\n02: b", "X", "03: c", "Y"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"X\r\nY\r\nd\r\n")

    def test_edit_unterminated_last_line_deleted_by_second_pair(self):
        path = self.write_file("lines.txt", b"a\nb\nc", binary=True)
        code, _, stderr = self.run_main(
            "edit", str(path), "02: b", "", "03: c", ""
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a")


class InterfaceTests(CliTestCase):
    def test_help_version_and_usage_errors(self):
        code, stdout, stderr = self.run_main("--help")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("rwe read", stdout)
        self.assertEqual(self.run_main("--version"), (0, __version__ + "\n", ""))
        self.assertEqual(self.run_main()[0], 2)
        self.assertEqual(self.run_main("unknown")[0], 2)
        self.assertEqual(self.run_main("read")[0], 2)
        self.assertEqual(self.run_main("write", "only-file")[0], 2)
        self.assertEqual(self.run_main("edit", "only-file")[0], 2)
        self.assertEqual(self.run_main("edit", "file", "old")[0], 2)
        self.assertEqual(
            self.run_main("edit", "file", "old", "new", "extra")[0], 2
        )
        self.assertEqual(self.run_main("read", "--help")[0], 0)

    def test_real_python_module_cli_round_trip(self):
        environment = os.environ.copy()
        source_root = str(Path(__file__).resolve().parents[1] / "src")
        environment["PYTHONPATH"] = source_root
        path = self.root / "cli.txt"

        def invoke(*arguments):
            return subprocess.run(
                [sys.executable, "-m", "rwe", *map(str, arguments)],
                text=True,
                capture_output=True,
                env=environment,
                check=False,
            )

        result = invoke("write", path, "one\ntwo\nthree")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = invoke("edit", path, "01: one", "ONE")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = invoke("edit", path, "03: three", "THREE")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = invoke("read", path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "01: ONE\n02: two\n03: THREE\n")


if __name__ == "__main__":
    unittest.main()
