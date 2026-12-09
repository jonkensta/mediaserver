"""tools/migrate-secrets against a fake copy of the hand-edited host files.

The fake "deployed" tree is the last pre-.env versions of the compose files
and Authelia configuration with fake secrets pasted in, the way the owner
would have pasted real ones. After migration, `docker compose config` of the
new compose files with the generated .env must give every service the same
environment the old hand-edited files did.
"""

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import urllib.parse


REPO = Path(__file__).resolve().parents[1]
TOOL = REPO / "tools/migrate-secrets"
# The last commit whose compose/Authelia files still held YOUR_* placeholders.
BASE = "ed317cf863a25a82230c6a55ea08b6b0ec19b621"
OLD_FILES = {
    "opt/mediaserver/docker-compose.yml": "docker-compose.mediaserver.yml",
    "opt/pihole/docker-compose.yml": "docker-compose.pihole.yml",
    "opt/mediaserver/authelia/configuration.yml": "authelia/configuration.yml",
}
NEW_COMPOSE = {
    "mediaserver": REPO / "stacks/mediaserver/docker-compose.yml",
    "pihole": REPO / "stacks/pihole/docker-compose.yml",
}
# Every fake secret carries "SEKRIT", so a partial leak is caught too.
MARK = "SEKRIT"
FAKE = {
    "YOUR_VPN_USERNAME": "p1234SEKRIT01",  # plain, pasted unquoted
    "YOUR_VPN_PASSWORD": "pa$s w0rd #1 = 'sq' \"dq\" \\ SEKRIT02",
    # Inside a JSON string in compose, so no " or \\ (migration refuses those).
    "YOUR_GLUETUN_API_KEY": "k$ey 'json' #SEKRIT03=",
    "YOUR_KIMAI_DB_PASSWORD": "db$pw#SEKRIT04 x",
    "YOUR_KIMAI_DB_ROOT_PASSWORD": "root ${HOME} $$ SEKRIT05",
    "YOUR_KIMAI_ADMIN_EMAIL": "admin+SEKRIT06@example.com",
    "YOUR_KIMAI_ADMIN_PASSWORD": "it's: a #SEKRIT07 'test'",
    "YOUR_AUTHELIA_EMAIL": "me.SEKRIT08@example.com",
    "YOUR_FASTMAIL_LOGIN": "o'brien.SEKRIT09@example.com",
    "YOUR_CLOUDFLARE_API_TOKEN": "cf'tok$en SEKRIT10 #=",
    "YOUR_PIHOLE_PASSWORD": "pi $hole 'x' \"y\" #SEKRIT11 = \\n",
    "YOUR_AUTHELIA_JWT_SECRET": "jwt'$ #SEKRIT12 = \"x\"",
    "YOUR_AUTHELIA_SESSION_SECRET": "sess \\ \"SEKRIT13\" $x #y",
    "YOUR_AUTHELIA_STORAGE_ENCRYPTION_KEY": "aB3SEKRIT14storagekeyZZ",
}
# How each Authelia placeholder is written into configuration.yml.
AUTHELIA_STYLE = {
    "YOUR_AUTHELIA_JWT_SECRET": "single",
    "YOUR_AUTHELIA_SESSION_SECRET": "double",
    "YOUR_AUTHELIA_STORAGE_ENCRYPTION_KEY": "plain",
    "YOUR_FASTMAIL_LOGIN": "single",
}
AUTHELIA_FILE_VARS = {
    "AUTHELIA_IDENTITY_VALIDATION_RESET_PASSWORD_JWT_SECRET_FILE": "/config/secrets/jwt_secret",
    "AUTHELIA_SESSION_SECRET_FILE": "/config/secrets/session_secret",
    "AUTHELIA_STORAGE_ENCRYPTION_KEY_FILE": "/config/secrets/storage_encryption_key",
}
SAFE = re.compile(r"[A-Za-z0-9]+")


def load_script(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


migrate = load_script(TOOL, "migrate_secrets")
cf_dns = load_script(REPO / "host/usr/local/bin/cf-dns", "cf_dns_for_migrate")


def compose_works():
    if not shutil.which("docker"):
        return False
    proc = subprocess.run(["docker", "compose", "version"], capture_output=True)
    return proc.returncode == 0


def old_text(path):
    proc = subprocess.run(["git", "-C", str(REPO), "show", f"{BASE}:{path}"],
                          capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else None


def paste_compose(text, fake):
    """Paste fake values into compose list items, quoting them like a careful
    human would: plain when safe, else a YAML double-quoted item with $ as $$."""
    out = []
    for line in text.splitlines(keepends=True):
        m = re.match(r"^(\s*- )(.*?)(\r?\n?)$", line)
        if not m or "YOUR_" not in line:
            out.append(line)
            continue
        item = m[2]
        if item.startswith('"'):
            item = json.loads(item)
        names = re.findall(r"YOUR_[A-Z0-9_]+", item)
        # A URL holds the password percent-encoded, as Doctrine decodes it.
        values = {n: urllib.parse.quote(fake[n], safe="") if item.startswith("DATABASE_URL=")
                  else fake[n] for n in names}
        if all(SAFE.fullmatch(values[n]) for n in names):
            for n in names:
                item = item.replace(n, values[n])
            out.append(m[1] + item + m[3])
            continue
        for n in names:
            item = item.replace(n, values[n])
        out.append(m[1] + json.dumps(item.replace("$", "$$")) + m[3])
    return "".join(out)


def paste_authelia(text, fake):
    for name, style in AUTHELIA_STYLE.items():
        value = fake[name]
        if style == "single":
            quoted = "'" + value.replace("'", "''") + "'"
        elif style == "double":
            quoted = json.dumps(value)
        else:
            quoted = value
        assert text.count(f"'{name}'") == 1, name
        text = text.replace(f"'{name}'", quoted)
    return text


def compose_env(compose_file, project_dir, env_file=None):
    """{service: environment} as docker compose resolves it ($ shown as $$)."""
    cmd = ["docker", "compose", "-f", str(compose_file), "--project-directory", str(project_dir)]
    if env_file:
        cmd += ["--env-file", str(env_file)]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": "/nonexistent"}
    proc = subprocess.run(cmd + ["config", "--format", "json"], capture_output=True, text=True,
                          env=env)
    if proc.returncode != 0:
        raise AssertionError(f"docker compose config failed: {proc.stderr}")
    services = json.loads(proc.stdout)["services"]
    return {name: svc.get("environment") or {} for name, svc in services.items()}


def require_base():
    """Fail, not skip: a skip would leave a green suite that never compared
    the old files with the new ones."""
    if old_text(OLD_FILES["opt/mediaserver/docker-compose.yml"]) is None:
        raise AssertionError(f"commit {BASE} (the old hand-edited files) is not in this "
                             "clone; fetch full history (git fetch --unshallow)")


def build_tree(root, fake=FAKE, edit=None):
    """Write the fake deployed files under root. edit(rel, text) -> text."""
    require_base()
    for rel, old in OLD_FILES.items():
        text = old_text(old)
        text = paste_authelia(text, fake) if rel.endswith("configuration.yml") \
            else paste_compose(text, fake)
        if edit:
            text = edit(rel, text)
        path = Path(root, rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    # env_file entries that compose insists on when it resolves them.
    for rel in ("opt/mediaserver/health/.env", "opt/mediaserver/austin-calendar/.env"):
        Path(root, rel).parent.mkdir(parents=True, exist_ok=True)
        Path(root, rel).write_text("")


def run_tool(root, *args, umask=None):
    proc = subprocess.run([sys.executable, str(TOOL), "--root", str(root), *args],
                          capture_output=True, text=True,
                          preexec_fn=None if umask is None else lambda: os.umask(umask))
    return proc.returncode, proc.stdout + proc.stderr


@unittest.skipUnless(compose_works(), "docker compose is not available")
class MigrateSecretsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        build_tree(cls.root)
        cls.old = {
            "mediaserver": compose_env(cls.root / "opt/mediaserver/docker-compose.yml",
                                       cls.root / "opt/mediaserver"),
            "pihole": compose_env(cls.root / "opt/pihole/docker-compose.yml",
                                  cls.root / "opt/pihole"),
        }
        cls.rc, cls.output = run_tool(cls.root)
        cls.new = {}
        if cls.rc == 0:
            for stack in ("mediaserver", "pihole"):
                project = cls.root / "opt" / stack
                cls.new[stack] = compose_env(NEW_COMPOSE[stack], project, project / ".env")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def assertNoSecrets(self, output):
        for value in FAKE.values():
            self.assertNotIn(value, output)
        self.assertNotIn(MARK, output)

    def test_tool_succeeds_without_printing_secrets(self):
        self.assertEqual(self.rc, 0, self.output)
        self.assertNoSecrets(self.output)

    def test_next_step_is_deploy_not_raw_compose(self):
        # Raw compose errors would quote values deploy masks.
        self.assertIn("./deploy", self.output)
        self.assertNotIn("docker compose config", self.output)

    def test_fake_tree_really_holds_the_secrets(self):
        gluetun = self.old["mediaserver"]["gluetun"]
        self.assertEqual(gluetun["OPENVPN_PASSWORD"].replace("$$", "$"),
                         FAKE["YOUR_VPN_PASSWORD"])
        self.assertEqual(self.old["pihole"]["pihole"]["FTLCONF_webserver_api_password"]
                         .replace("$$", "$"), FAKE["YOUR_PIHOLE_PASSWORD"])

    def test_every_service_gets_the_same_environment(self):
        self.assertEqual(self.rc, 0, self.output)
        for stack in ("mediaserver", "pihole"):
            old, new = self.old[stack], self.new[stack]
            # Dropped from the repo after the base commit; the host never ran them.
            old = {k: v for k, v in old.items() if k not in ("ibp", "ibp-backend")}
            self.assertEqual(set(old), set(new), stack)
            for service in old:
                got = dict(new[service])
                if service == "authelia":
                    for key, value in AUTHELIA_FILE_VARS.items():
                        self.assertEqual(got.pop(key), value)
                    self.assertEqual(got.pop("AUTHELIA_NOTIFIER_SMTP_USERNAME").replace("$$", "$"),
                                     FAKE["YOUR_FASTMAIL_LOGIN"])
                self.assertEqual(got, old[service], f"{stack}/{service}")

    def test_kimai_url_holds_the_encoded_password(self):
        self.assertEqual(self.rc, 0, self.output)
        url = self.new["mediaserver"]["kimai"]["DATABASE_URL"].replace("$$", "$")
        password = url[len(migrate.KIMAI_URL_PREFIX):-len(migrate.KIMAI_URL_SUFFIX)]
        self.assertNotEqual(password, FAKE["YOUR_KIMAI_DB_PASSWORD"])
        self.assertEqual(urllib.parse.unquote(password), FAKE["YOUR_KIMAI_DB_PASSWORD"])
        env = (self.root / "opt/mediaserver/.env").read_text()
        self.assertIn("KIMAI_DB_PASSWORD_URL=", env)

    def test_gluetun_role_is_still_valid_json(self):
        self.assertEqual(self.rc, 0, self.output)
        role = self.new["mediaserver"]["gluetun"]["HTTP_CONTROL_SERVER_AUTH_DEFAULT_ROLE"]
        self.assertEqual(json.loads(role.replace("$$", "$")),
                         {"auth": "apikey", "apikey": FAKE["YOUR_GLUETUN_API_KEY"]})

    def test_authelia_secret_files(self):
        self.assertEqual(self.rc, 0, self.output)
        secrets = self.root / "opt/mediaserver/authelia/secrets"
        for name, placeholder in (("jwt_secret", "YOUR_AUTHELIA_JWT_SECRET"),
                                  ("session_secret", "YOUR_AUTHELIA_SESSION_SECRET"),
                                  ("storage_encryption_key",
                                   "YOUR_AUTHELIA_STORAGE_ENCRYPTION_KEY")):
            path = secrets / name
            self.assertEqual(path.read_text(), FAKE[placeholder])
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    def test_env_files_are_private(self):
        self.assertEqual(self.rc, 0, self.output)
        for stack in ("mediaserver", "pihole"):
            path = self.root / "opt" / stack / ".env"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        leftovers = [p for p in self.root.rglob(".migrate-secrets.*")]
        self.assertEqual(leftovers, [])

    def test_cf_dns_reads_the_generated_token(self):
        self.assertEqual(self.rc, 0, self.output)
        self.assertEqual(cf_dns.dotenv_value(self.root / "opt/mediaserver/.env",
                                             "CLOUDFLARE_API_TOKEN"),
                         FAKE["YOUR_CLOUDFLARE_API_TOKEN"])

    def test_new_authelia_config_holds_no_secrets(self):
        config = REPO / "stacks/mediaserver/authelia/configuration.yml"
        self.assertNotIn("YOUR_", config.read_text())
        keys = migrate.load_authelia(config)
        for sources in migrate.SECRET_TARGETS.values():
            for src in sources:
                self.assertNotIn(src.path, keys)
        self.assertNotIn(("notifier", "smtp", "username"), keys)


@unittest.skipUnless(compose_works(), "docker compose is not available")
class MigrateSecretsRefusalTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def written(self):
        targets = ["opt/mediaserver/.env", "opt/pihole/.env", "opt/mediaserver/authelia/secrets"]
        return [t for t in targets if (self.root / t).exists()]

    def assertNoSecrets(self, output):
        self.assertNotIn(MARK, output)
        for value in FAKE.values():
            self.assertNotIn(value, output)

    def test_dry_run_writes_nothing(self):
        build_tree(self.root)
        rc, out = run_tool(self.root, "--dry-run")
        self.assertEqual(rc, 0, out)
        self.assertIn("Dry run", out)
        self.assertEqual(self.written(), [])
        self.assertNoSecrets(out)

    def test_missing_value_writes_nothing(self):
        def drop_adminpass(rel, text):
            return re.sub(r"(?m)^.*ADMINPASS=.*\n", "", text)
        build_tree(self.root, edit=drop_adminpass)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"KIMAI_ADMIN_PASSWORD\s+missing")
        self.assertEqual(self.written(), [])
        self.assertNoSecrets(out)

    def test_leftover_placeholder_is_reported(self):
        fake = dict(FAKE, YOUR_PIHOLE_PASSWORD="YOUR_PIHOLE_PASSWORD")
        build_tree(self.root, fake=fake)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"PIHOLE_PASSWORD\s+placeholder")
        self.assertEqual(self.written(), [])

    def test_disagreeing_kimai_passwords_are_reported(self):
        def edit(rel, text):
            # Only the DATABASE_URL line, not MYSQL_PASSWORD.
            return "".join(line.replace("SEKRIT04", "SEKRIT99") if "DATABASE_URL" in line
                           else line for line in text.splitlines(keepends=True))
        build_tree(self.root, edit=edit)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"KIMAI_DB_PASSWORD\s+inconsistent")
        self.assertNoSecrets(out)

    def test_interpolated_value_is_refused(self):
        def edit(rel, text):
            return re.sub(r"(?m)^(\s*- )\S*CLOUDFLARE_API_TOKEN=.*$",
                          r"\1CLOUDFLARE_API_TOKEN=${CF_TOKEN}", text)
        build_tree(self.root, edit=edit)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"CLOUDFLARE_API_TOKEN\s+unsupported")

    def test_compose_errors_are_not_echoed(self):
        def edit(rel, text):
            if not rel.endswith("pihole/docker-compose.yml"):
                return text
            # An unterminated quote: compose's YAML error quotes the line.
            return text.replace("- TZ=America/Chicago", '- "TZ=SEKRIT77 oops')
        build_tree(self.root, edit=edit)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 1, out)
        self.assertIn("not shown", out)
        self.assertRegex(out, r"problem at line \d+")
        # No suggested command that would print compose's message after all.
        self.assertNotIn("docker compose -f", out)
        self.assertNotIn("SEKRIT77", out)
        self.assertNoSecrets(out)

    def test_secrets_dir_is_group_traversable_under_strict_umask(self):
        build_tree(self.root)
        rc, out = run_tool(self.root, umask=0o077)
        self.assertEqual(rc, 0, out)
        secrets = self.root / "opt/mediaserver/authelia/secrets"
        self.assertEqual(stat.S_IMODE(secrets.stat().st_mode), 0o750)
        for path in secrets.iterdir():
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    def test_precreated_secrets_dir_must_be_group_traversable(self):
        build_tree(self.root)
        secrets = self.root / "opt/mediaserver/authelia/secrets"
        secrets.mkdir(mode=0o700)
        secrets.chmod(0o700)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 1, out)
        self.assertIn(f"{secrets} is not traversable by group", out)
        self.assertEqual(list(secrets.iterdir()), [])
        self.assertFalse((self.root / "opt/mediaserver/.env").exists())

    def test_compose_override_writes_nothing(self):
        # The live kimai credentials may be in the override, which compose
        # merges and this tool does not read.
        build_tree(self.root)
        override = self.root / "opt/mediaserver/docker-compose.override.yml"
        override.write_text("services:\n  kimai-db:\n    environment:\n"
                            "      - MYSQL_PASSWORD=newSEKRIT\n")
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 1, out)
        self.assertIn(f"{override}\n  compose reads it", out)
        self.assertEqual(self.written(), [])
        self.assertNoSecrets(out)

    def test_compose_file_setting_writes_nothing(self):
        build_tree(self.root)
        env = self.root / "opt/pihole/.env"
        env.write_text("COMPOSE_FILE=other.yml\n")
        env.chmod(0o600)
        rc, out = run_tool(self.root, "--dry-run")
        self.assertEqual(rc, 1, out)
        self.assertIn("it sets COMPOSE_FILE", out)

    def test_url_safe_kimai_password_needs_no_url_variable(self):
        build_tree(self.root, fake=dict(FAKE, YOUR_KIMAI_DB_PASSWORD="dbpw-SEKRIT04"))
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"KIMAI_DB_PASSWORD_URL\s+not needed")
        env = (self.root / "opt/mediaserver/.env").read_text()
        self.assertNotIn("KIMAI_DB_PASSWORD_URL", env)
        self.assertNoSecrets(out)

    def test_existing_target_is_left_alone(self):
        build_tree(self.root, fake=dict(FAKE, YOUR_PIHOLE_PASSWORD="keptSEKRIT"))
        existing = self.root / "opt/pihole/.env"
        existing.write_text("PIHOLE_PASSWORD: 'keptSEKRIT'  # by hand\n")
        existing.chmod(0o600)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 0, out)
        self.assertEqual(existing.read_text(), "PIHOLE_PASSWORD: 'keptSEKRIT'  # by hand\n")
        self.assertIn("checked, left alone", out)
        self.assertTrue((self.root / "opt/mediaserver/.env").exists())
        self.assertNoSecrets(out)

    def test_existing_target_with_another_value_is_a_problem(self):
        # Left by an earlier rehearsal: well formed, but not the live value.
        build_tree(self.root)
        env = self.root / "opt/mediaserver/.env"
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 0, out)
        text = env.read_text()
        env.write_text(text.replace("SEKRIT04", "SEKRIT98"))
        key = self.root / "opt/mediaserver/authelia/secrets/storage_encryption_key"
        key.write_text("otherSEKRIT99key")
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 1, out)
        self.assertIn("KIMAI_DB_PASSWORD differs from the live value", out)
        self.assertIn("KIMAI_DB_PASSWORD_URL differs from the live value", out)
        self.assertIn("storage_encryption_key\n  exists, but it differs from the live value",
                      out)
        self.assertNotIn("OPENVPN_PASSWORD differs", out)
        self.assertNoSecrets(out)
        self.assertNotIn("SEKRIT98", out)

    def test_rerun_checks_what_it_wrote(self):
        build_tree(self.root)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 0, out)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 0, out)
        self.assertIn("passed its checks", out)

    def test_incomplete_existing_targets_are_problems(self):
        build_tree(self.root)
        env = self.root / "opt/mediaserver/.env"
        env.write_text("OPENVPN_USER='u'\nOPENVPN_PASSWORD=''\nGLUETUN_API_KEY='YOUR_X'\n"
                       "KIMAI_DB_PASSWORD='unclosed\n")
        env.chmod(0o644)
        secret = self.root / "opt/mediaserver/authelia/secrets/session_secret"
        secret.parent.mkdir(mode=0o750)
        secret.write_text("")
        secret.chmod(0o604)
        rc, out = run_tool(self.root)
        self.assertEqual(rc, 1, out)
        for problem in ["mode 0644, want 0600", "OPENVPN_PASSWORD is missing or empty",
                        "GLUETUN_API_KEY is still a placeholder",
                        "KIMAI_DB_PASSWORD has an unclosed quote",
                        "CLOUDFLARE_API_TOKEN is missing or empty",
                        "but empty", "mode 0604, want 0640"]:
            self.assertIn(problem, out)
        self.assertNotIn("KIMAI_DB_PASSWORD_URL is missing", out)  # optional
        self.assertIn("Nothing written", out)
        self.assertFalse((self.root / "opt/pihole/.env").exists())
        self.assertNoSecrets(out)

    def test_existing_env_that_interpolates_is_a_problem(self):
        # compose resolves an unset ${VAR} to nothing, and rejects the stack.
        build_tree(self.root)
        env = self.root / "opt/pihole/.env"
        for text in ['PIHOLE_PASSWORD="${PIHOLE_PASSWORD_BACKUP}"\n',
                     "PIHOLE_PASSWORD=$OLD\n", "PIHOLE_PASSWORD: x$OLD\n"]:
            env.write_text(text)
            env.chmod(0o600)
            rc, out = run_tool(self.root, "--dry-run")
            self.assertEqual(rc, 1, out)
            self.assertIn("PIHOLE_PASSWORD uses $ interpolation", out)

    def test_existing_env_reads_like_compose(self):
        for text, problem in [("PIHOLE_PASSWORD: 'a$b'\n", None),
                              ('PIHOLE_PASSWORD="a\\$b $$c"\n', None),
                              ("PIHOLE_PASSWORD='x'\nnot an assignment\n",
                               "a line is neither a comment nor an assignment")]:
            # The deployed file holds the same value as the .env.
            value = migrate.dotenv_values(text)["PIHOLE_PASSWORD"]
            shutil.rmtree(self.root / "opt", ignore_errors=True)
            build_tree(self.root, fake=dict(FAKE, YOUR_PIHOLE_PASSWORD=value))
            env = self.root / "opt/pihole/.env"
            env.write_text(text)
            env.chmod(0o600)
            rc, out = run_tool(self.root, "--dry-run")
            if problem:
                self.assertEqual(rc, 1, out)
                self.assertIn(problem, out)
            else:
                self.assertEqual(rc, 0, out)


@unittest.skipUnless(compose_works(), "docker compose is not available")
class LoadAutheliaTests(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "configuration.yml")
            path.write_text(text)
            return migrate.load_authelia(path)

    def test_any_valid_layout_reads(self):
        found = self.load(
            "---\n"
            "storage: {encryption_key: 'k1SEKRIT', local: {path: '/config/db.sqlite3'}}\n"
            '"session":\n'
            "  'secret': \"s\\x41\\u0042\"\n"
            "identity_validation:\n"
            "  reset_password: &rp\n"
            "    jwt_secret: >-\n"
            "      folded\n"
            "      value\n"
            "key: {{ secret \"/config/x\" | msquote }}\n"
            "list:\n  - a: 1\n")
        self.assertEqual(found[("storage", "encryption_key")], "k1SEKRIT")
        self.assertEqual(found[("session", "secret")], "sAB")
        self.assertEqual(found[("identity_validation", "reset_password", "jwt_secret")],
                         "folded value")
        self.assertIsInstance(found[("key",)], migrate.Unsupported)
        self.assertIsInstance(found[("list", "[]", "a")], migrate.Unsupported)

    def test_document_markers_are_dropped(self):
        for text in ["---\nsession:\n  secret: s1\n...\n",
                     "# header\n--- # start\nsession:\n  secret: s1\n... # end\n# after\n"]:
            self.assertEqual(self.load(text)[("session", "secret")], "s1", text)

    def test_a_second_document_is_refused(self):
        for text in ["a: 1\n---\nsession:\n  secret: s1\n",
                     "a: 1\n...\n---\nb: 2\n", "a: 1\n...\nb: 2\n"]:
            with self.assertRaises(RuntimeError, msg=text) as cm:
                self.load(text)
            self.assertIn("more than one YAML document", str(cm.exception))

    def test_parse_errors_do_not_echo_values(self):
        with self.assertRaises(RuntimeError) as cm:
            self.load("a: 1\nsession:\n  secret: 'SEKRIT55\n")
        self.assertNotIn("SEKRIT55", str(cm.exception))
        self.assertIn("not shown", str(cm.exception))


class GluetunApiKeyTests(unittest.TestCase):
    def test_spacing_and_order_do_not_matter(self):
        for value in ['{"auth":"apikey","apikey":"k1"}', '{ "apikey": "k1", "auth": "apikey" }',
                      '{"auth":"apikey",\n "apikey":"\\u006b1"}',
                      '{"name":"default","auth":"apikey","apikey":"k1"}']:
            self.assertEqual(migrate.gluetun_api_key(value), "k1", value)

    def test_other_shapes_are_refused(self):
        for value in ['{"auth":"apikey"}', '{"auth":"basic","apikey":"k"}', "not json",
                      '{"auth":"apikey","apikey":"k","x":1}', '{"auth":"apikey","apikey":3}',
                      '{"auth":"apikey","apikey":"k","name":1}',
                      '{"auth":"apikey","apikey":"k","username":"u"}',
                      '{"auth":"apikey","apikey":"a\\"b"}', '{"auth":"apikey","apikey":"a\\\\b"}']:
            with self.assertRaises(migrate.Unsupported, msg=value):
                migrate.gluetun_api_key(value)


class KimaiUrlTests(unittest.TestCase):
    def test_query_order_does_not_matter(self):
        for query in ["charset=utf8mb4&serverVersion=8.3.0",
                      "serverVersion=8.3.0&charset=utf8mb4"]:
            url = f"mysql://kimai:p%40ss@kimai-db/kimai?{query}"
            self.assertEqual(migrate.kimai_url_encoded(url), "p%40ss", query)
            self.assertEqual(migrate.kimai_url_password(url), "p@ss", query)

    def test_other_urls_are_refused(self):
        for url in ["mysql://kimai:p@kimai-db/kimai?charset=utf8mb4",
                    "mysql://kimai:p@kimai-db/kimai?charset=utf8mb4&serverVersion=8.3.0&x=1",
                    "mysql://root:p@kimai-db/kimai?charset=utf8mb4&serverVersion=8.3.0",
                    "mysql://kimai:p@other/kimai?charset=utf8mb4&serverVersion=8.3.0"]:
            with self.assertRaises(migrate.Unsupported, msg=url):
                migrate.kimai_url_encoded(url)


class UnescapeDollarsTests(unittest.TestCase):
    LITERAL = {"pass$5": "pass$5", "end$": "end$", "a$-b": "a$-b", "a$ b": "a$ b",
               "a$$b": "a$b", "a$$$5": "a$$5", "$$$$": "$$"}
    INTERPOLATED = ["a$b", "a$_b", "a${b}", "a$$$b", "${"]

    def test_literal_dollars_are_kept(self):
        for raw, want in self.LITERAL.items():
            self.assertEqual(migrate.unescape_dollars(raw), want, raw)

    def test_interpolation_is_refused(self):
        for raw in self.INTERPOLATED:
            with self.assertRaises(migrate.Unsupported, msg=raw):
                migrate.unescape_dollars(raw)

    @unittest.skipUnless(compose_works(), "docker compose is not available")
    def test_compose_agrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            names = {f"V{i}": raw for i, raw in enumerate(self.LITERAL)}
            Path(tmp, "docker-compose.yml").write_text(
                "services:\n  a:\n    image: busybox\n    environment:\n"
                + "".join(f"      - {json.dumps(k + '=' + v)}\n" for k, v in names.items()))
            env = compose_env(Path(tmp, "docker-compose.yml"), tmp)["a"]
            for k, raw in names.items():
                self.assertEqual(env[k].replace("$$", "$"), self.LITERAL[raw], raw)


class DotenvQuoteTests(unittest.TestCase):
    @unittest.skipUnless(compose_works(), "docker compose is not available")
    def test_compose_reads_back_every_value(self):
        with tempfile.TemporaryDirectory() as tmp:
            names = {f"V{i}": v for i, v in enumerate(FAKE.values())}
            Path(tmp, ".env").write_text(
                "".join(f"{k}={migrate.dotenv_quote(v)}\n" for k, v in names.items()))
            Path(tmp, "docker-compose.yml").write_text(
                "services:\n  a:\n    image: busybox\n    environment:\n"
                + "".join(f"      - {k}=${{{k}}}\n" for k in names))
            env = compose_env(Path(tmp, "docker-compose.yml"), tmp)["a"]
            for k, v in names.items():
                self.assertEqual(env[k].replace("$$", "$"), v)

    @unittest.skipUnless(compose_works(), "docker compose is not available")
    def test_trailing_backslashes_survive(self):
        values = ["ends\\", "ends\\\\", "it's\\", "a\\b", "x\\\\\\"]
        with tempfile.TemporaryDirectory() as tmp:
            names = {f"V{i}": v for i, v in enumerate(values)}
            Path(tmp, ".env").write_text(
                "".join(f"{k}={migrate.dotenv_quote(v)}\n" for k, v in names.items()))
            Path(tmp, "docker-compose.yml").write_text(
                "services:\n  a:\n    image: busybox\n    environment:\n"
                + "".join(f"      - {k}=${{{k}}}\n" for k in names))
            env = compose_env(Path(tmp, "docker-compose.yml"), tmp)["a"]
            for k, v in names.items():
                self.assertEqual(env[k].replace("$$", "$"), v)


if __name__ == "__main__":
    unittest.main()
