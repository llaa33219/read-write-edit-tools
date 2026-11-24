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
    def test_edit_multiple_original_addresses_and_multiline_replacement(self):
        original = [f"line-{number}" for number in range(1, 184)]
        path = self.write_file("lines.txt", "\n".join(original) + "\n")
        spec = "01: new-first\nnew-second\n02:new-line-two\nb7: new-last"
        code, stdout, stderr = self.run_main("edit", str(path), spec)
        expected = (
            ["new-first", "new-second", "new-line-two"]
            + original[2:182]
            + ["new-last"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(path.read_text(encoding="utf-8"), "\n".join(expected) + "\n")
        self.assertIn("3 original line addresses", stdout)
        self.assertEqual(stderr, "")

    def test_edit_empty_replacement_and_blank_content_line(self):
        path = self.write_file("lines.txt", "a\nb\nc\nd\n")
        code, _, _ = self.run_main("edit", str(path), "01:\n03: replacement\n\n")
        self.assertEqual(code, 0)
        self.assertEqual(path.read_bytes(), b"\nb\nreplacement\n\nd\n")

    def test_edit_duplicate_address_rejected_without_changes(self):
        path = self.write_file("lines.txt", "a\nb\n")
        code, _, stderr = self.run_main("edit", str(path), "01: first\n01: second")
        self.assertEqual(code, 1)
        self.assertIn("duplicate edit address", stderr)
        self.assertEqual(path.read_bytes(), b"a\nb\n")

    def test_edit_out_of_range_rejects_entire_operation(self):
        path = self.write_file("lines.txt", "a\nb\n")
        code, _, stderr = self.run_main("edit", str(path), "01: valid\n03: invalid")
        self.assertEqual(code, 1)
        self.assertIn("outside the file", stderr)
        self.assertEqual(path.read_bytes(), b"a\nb\n")

    def test_edit_escaped_header_is_literal_content(self):
        path = self.write_file("lines.txt", "a\nb\n")
        spec = "01: first\n\\dead: literal\n02: second"
        self.assertEqual(self.run_main("edit", str(path), spec)[0], 0)
        self.assertEqual(path.read_bytes(), b"first\ndead: literal\nsecond\n")

    def test_edit_reads_spec_from_standard_input(self):
        path = self.write_file("lines.txt", "a\nb\nc\n")
        code, _, _ = self.run_main(
            "edit", str(path), "-", stdin="01: first\n03: third\n"
        )
        self.assertEqual(code, 0)
        self.assertEqual(path.read_bytes(), b"first\nb\nthird\n")

    def test_edit_preserves_crlf_and_final_newline_state(self):
        path = self.write_file("crlf.txt", b"a\r\nb\r\nc", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "01: x\ny\n03: z")[0], 0)
        self.assertEqual(path.read_bytes(), b"x\r\ny\r\nb\r\nz")

    def test_single_line_edit_preserves_missing_final_newline(self):
        path = self.write_file("lines.txt", b"a\nb", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "02: changed")[0], 0)
        self.assertEqual(path.read_bytes(), b"a\nchanged")

    def test_edit_preserves_permissions_and_leaves_no_temp_file(self):
        path = self.write_file("lines.txt", "a\nb\n")
        path.chmod(0o640)
        before = set(self.root.iterdir())
        self.assertEqual(self.run_main("edit", str(path), "02: changed")[0], 0)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(set(self.root.iterdir()), before)

    def test_edit_through_symlink_updates_target_not_link(self):
        if not hasattr(os, "symlink"):
            self.skipTest("symlinks unavailable")
        target = self.write_file("target.txt", "a\nb\n")
        link = self.root / "link.txt"
        link.symlink_to(target.name)
        self.assertEqual(self.run_main("edit", str(link), "02: changed")[0], 0)
        self.assertTrue(link.is_symlink())
        self.assertEqual(target.read_bytes(), b"a\nchanged\n")

    def test_edit_rejects_non_utf8_file_without_changes(self):
        original = b"ok\n\xff\n"
        path = self.write_file("binary.txt", original, binary=True)
        code, _, stderr = self.run_main("edit", str(path), "01: changed")
        self.assertEqual(code, 1)
        self.assertIn("UTF-8", stderr)
        self.assertEqual(path.read_bytes(), original)

    def test_edit_replace_failure_preserves_original_and_cleans_temp(self):
        original = b"a\nb\n"
        path = self.write_file("lines.txt", original, binary=True)
        with patch("rwe.cli.os.replace", side_effect=OSError("injected failure")):
            code, _, stderr = self.run_main("edit", str(path), "01: changed")
        self.assertEqual(code, 1)
        self.assertIn("injected failure", stderr)
        self.assertEqual(path.read_bytes(), original)
        self.assertEqual(set(self.root.iterdir()), {path})

    def test_edit_deletes_middle_line(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02-")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"a\nc\n")

    def test_edit_deletes_last_line_with_final_newline(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "03-")[0], 0)
        self.assertEqual(path.read_bytes(), b"a\nb\n")

    def test_edit_deletes_last_line_without_final_newline(self):
        path = self.write_file("lines.txt", b"a\nb\nc", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "03-")[0], 0)
        self.assertEqual(path.read_bytes(), b"a\nb")

    def test_edit_deletes_single_line_file_to_empty(self):
        terminated = self.write_file("one.txt", b"a\n", binary=True)
        self.assertEqual(self.run_main("edit", str(terminated), "01-")[0], 0)
        self.assertEqual(terminated.read_bytes(), b"")
        unterminated = self.write_file("bare.txt", b"a", binary=True)
        self.assertEqual(self.run_main("edit", str(unterminated), "01-")[0], 0)
        self.assertEqual(unterminated.read_bytes(), b"")

    def test_edit_deletes_every_line(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "01-\n02-")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"")

    def test_edit_mixes_deletion_and_replacement(self):
        path = self.write_file("lines.txt", b"a\nb\nc\nd\n", binary=True)
        code, stdout, stderr = self.run_main("edit", str(path), "02-\n04: X")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("2 original line addresses", stdout)
        self.assertEqual(path.read_bytes(), b"a\nc\nX\n")

    def test_edit_delete_preserves_crlf(self):
        path = self.write_file("crlf.txt", b"a\r\nb\r\nc\r\n", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "02-")[0], 0)
        self.assertEqual(path.read_bytes(), b"a\r\nc\r\n")

    def test_edit_delete_last_unterminated_crlf_line(self):
        path = self.write_file("crlf.txt", b"a\r\nb\r\nc", binary=True)
        self.assertEqual(self.run_main("edit", str(path), "03-")[0], 0)
        self.assertEqual(path.read_bytes(), b"a\r\nb")

    def test_edit_delete_duplicate_address_across_forms_rejected(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02: x\n02-")
        self.assertEqual(code, 1)
        self.assertIn("duplicate edit address", stderr)
        self.assertEqual(path.read_bytes(), b"a\nb\n")

    def test_edit_delete_rejects_same_line_content(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02- foo")
        self.assertEqual(code, 1)
        self.assertIn("delete block cannot have content", stderr)
        self.assertEqual(path.read_bytes(), b"a\nb\n")

    def test_edit_delete_rejects_continuation_content(self):
        path = self.write_file("lines.txt", b"a\nb\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "02-\nfoo")
        self.assertEqual(code, 1)
        self.assertIn("delete block cannot have content", stderr)
        self.assertEqual(path.read_bytes(), b"a\nb\n")

    def test_edit_delete_out_of_range_rejects_entire_operation(self):
        path = self.write_file("lines.txt", b"a\nb\nc\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "09-")
        self.assertEqual(code, 1)
        self.assertIn("outside the file", stderr)
        self.assertEqual(path.read_bytes(), b"a\nb\nc\n")

    def test_edit_escaped_delete_header_is_literal_content(self):
        path = self.write_file("lines.txt", b"a\n", binary=True)
        code, _, stderr = self.run_main("edit", str(path), "01: top\n\\02- literal")
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(path.read_bytes(), b"top\n02- literal\n")

    def test_edit_delete_block_order_does_not_matter(self):
        first = self.write_file("first.txt", b"a\nb\nc\n", binary=True)
        second = self.write_file("second.txt", b"a\nb\nc\n", binary=True)
        self.assertEqual(self.run_main("edit", str(first), "03-\n01-")[0], 0)
        self.assertEqual(self.run_main("edit", str(second), "01-\n03-")[0], 0)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        self.assertEqual(first.read_bytes(), b"b\n")

    def test_edit_delete_preserves_permissions_and_leaves_no_temp_file(self):
        path = self.write_file("lines.txt", "a\nb\n")
        path.chmod(0o640)
        before = set(self.root.iterdir())
        self.assertEqual(self.run_main("edit", str(path), "02-")[0], 0)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        self.assertEqual(path.read_bytes(), b"a\n")
        self.assertEqual(set(self.root.iterdir()), before)

    def test_edit_rejects_malformed_specs(self):
        path = self.write_file("lines.txt", "a\nb\n")
        for spec in ("plain text", "preamble\n01: value", "00: zero", "01: x\n01: y"):
            with self.subTest(spec=spec):
                self.assertEqual(self.run_main("edit", str(path), spec)[0], 1)
                self.assertEqual(path.read_bytes(), b"a\nb\n")

    def test_edit_rejects_fifo_without_hanging(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo unavailable")
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        code, stdout, stderr = self.run_main("edit", str(fifo), "01: x")
        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("not a regular file", stderr)

    def test_edit_rejects_non_regular_before_reading(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo unavailable")
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        code, _, stderr = self.run_main("edit", str(fifo), "01: x")
        self.assertEqual(code, 1)
        self.assertIn("not a regular file", stderr)
        code, _, stderr = self.run_main("edit", str(self.root), "01: x")
        self.assertEqual(code, 1)
        self.assertIn("not a regular file", stderr)

    def test_edit_preserves_setuid_setgid_bits(self):
        path = self.write_file("lines.txt", "a\nb\n")
        path.chmod(0o6755)
        if stat.S_IMODE(path.stat().st_mode) != 0o6755:
            self.skipTest("filesystem stripped setuid/setgid bits")
        self.assertEqual(self.run_main("edit", str(path), "02: changed")[0], 0)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o6755)
        self.assertEqual(path.read_bytes(), b"a\nchanged\n")

    def test_edit_double_backslash_escape_keeps_one(self):
        path = self.write_file("lines.txt", b"a\n", binary=True)
        spec = "01: top\n\\\\dead: literal"
        self.assertEqual(self.run_main("edit", str(path), spec)[0], 0)
        self.assertEqual(path.read_bytes(), b"top\n\\dead: literal\n")

    def test_edit_triple_backslash_peels_one(self):
        path = self.write_file("lines.txt", b"a\n", binary=True)
        spec = "01: top\n\\\\\\dead: literal"
        self.assertEqual(self.run_main("edit", str(path), spec)[0], 0)
        b = path.read_bytes()
        self.assertEqual(b, b"top\n\\\\dead: literal\n")

    def test_edit_unrelated_backslashes_unchanged(self):
        path = self.write_file("lines.txt", b"a\n", binary=True)
        spec = "01: top\nX:\\path\\file"
        self.assertEqual(self.run_main("edit", str(path), spec)[0], 0)
        self.assertEqual(path.read_bytes(), b"top\nX:\\path\\file\n")


class InterfaceTests(CliTestCase):
    def test_help_version_and_usage_errors(self):
        code, stdout, stderr = self.run_main("--help")
        self.assertEqual((code, stderr), (0, ""))
        self.assertIn("rwe read", stdout)
        self.assertEqual(self.run_main("--version"), (0, "0.1.0\n", ""))
        self.assertEqual(self.run_main()[0], 2)
        self.assertEqual(self.run_main("unknown")[0], 2)
        self.assertEqual(self.run_main("read")[0], 2)
        self.assertEqual(self.run_main("write", "only-file")[0], 2)
        self.assertEqual(self.run_main("edit", "only-file")[0], 2)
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
        result = invoke("edit", path, "01: ONE\n03: THREE")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = invoke("read", path)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "01: ONE\n02: two\n03: THREE\n")


if __name__ == "__main__":
    unittest.main()
