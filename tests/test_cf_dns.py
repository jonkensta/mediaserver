"""cf-dns reads the Cloudflare token back out of a compose .env file."""

import importlib.machinery
import importlib.util
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "host/usr/local/bin/cf-dns"
loader = importlib.machinery.SourceFileLoader("cf_dns", str(SCRIPT))
spec = importlib.util.spec_from_loader(loader.name, loader)
cf_dns = importlib.util.module_from_spec(spec)
loader.exec_module(cf_dns)


class DotenvValueTests(unittest.TestCase):
    def value(self, text, name="CLOUDFLARE_API_TOKEN"):
        with tempfile.NamedTemporaryFile("w", suffix=".env") as f:
            f.write(text)
            f.flush()
            return cf_dns.dotenv_value(f.name, name)

    def test_single_quotes_are_literal(self):
        self.assertEqual(self.value("CLOUDFLARE_API_TOKEN='a$b #c \"d\" \\n'\n"),
                         'a$b #c "d" \\n')

    def test_single_quotes_follow_compose_escapes(self):
        # What docker compose 5.8 reads for each (checked by hand).
        for raw, want in [("'a\\'b'", "a'b"), ("'x\\\\'", "x\\\\"),
                          ("'x\\\\\\'y'", "x\\\\'y"), ("'x\\'", None)]:
            self.assertEqual(self.value(f"CLOUDFLARE_API_TOKEN={raw}\n"), want, raw)

    def test_double_quotes_take_escapes(self):
        self.assertEqual(self.value('CLOUDFLARE_API_TOKEN="it\'s \\"q\\" \\$x \\\\ $$y"\n'),
                         'it\'s "q" $x \\ $y')

    def test_unquoted_value_drops_comment(self):
        self.assertEqual(self.value("CLOUDFLARE_API_TOKEN=abc123 # note\n"), "abc123")

    def test_other_variables_and_comments_are_skipped(self):
        text = ("# CLOUDFLARE_API_TOKEN='commented'\n"
                "OTHER='x'\n"
                "export CLOUDFLARE_API_TOKEN='tok'\n")
        self.assertEqual(self.value(text), "tok")

    def test_last_assignment_wins(self):
        self.assertEqual(self.value("CLOUDFLARE_API_TOKEN='old'\nCLOUDFLARE_API_TOKEN='new'\n"),
                         "new")

    def test_interpolated_values_are_refused(self):
        for raw in ["${CF_DNS_TOKEN}", "$CF_DNS_TOKEN", '"x${Y}"', '"x$Y"', "a$$$B"]:
            with self.assertRaises(cf_dns.Interpolated, msg=raw):
                self.value(f"CF_DNS_TOKEN='t'\nCLOUDFLARE_API_TOKEN={raw}\n")

    def test_literal_dollars_are_kept(self):
        for raw, want in [("'${X}'", "${X}"), ('"a\\$X"', "a$X"), ('"a$$X"', "a$X"),
                          ("a$5", "a$5"), ("a$$X", "a$X")]:  # as compose 5.8 reads them
            self.assertEqual(self.value(f"CLOUDFLARE_API_TOKEN={raw}\n"), want, raw)

    def test_colon_assignments_count(self):
        # compose 5.8 reads KEY: value too, so a later one wins over KEY=.
        self.assertEqual(self.value("CLOUDFLARE_API_TOKEN=old\n"
                                    "CLOUDFLARE_API_TOKEN: 'new'\n"), "new")
        self.assertEqual(self.value("CLOUDFLARE_API_TOKEN : a=b\n"), "a=b")

    def test_missing_variable_is_none(self):
        self.assertIsNone(self.value("OTHER='x'\n"))


if __name__ == "__main__":
    unittest.main()
