"""A corpus of made-up secrets the redaction rules must hide, harmless text they must leave alone, and long input they must handle quickly."""

import time

from django.test import SimpleTestCase

from nautobot_workflow_engine import redaction

# Built from pieces so that no secret scanner mistakes a made-up value for a real one.
FAKE_KEY_ID = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
FAKE_JWT = ".".join(["eyJ" + "hbGciOiJub25lIn0", "eyJ" + "zdWIiOiJ0ZXN0In0", "c2ln" + "bmF0dXJl"])
FAKE_PEM = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIfake\nfakefakefake\n-----END " + "RSA PRIVATE KEY-----"

# (text, the part that must not survive)
SECRET_CORPUS = [
    ("password=hunter2", "hunter2"),
    ("password: hunter2", "hunter2"),
    ('"password": "hunter2"', "hunter2"),
    ("db_password = 'hunter2'", "hunter2"),
    ("API_TOKEN=abc123def456", "abc123def456"),
    ("api-key: abc123def456", "abc123def456"),
    ("x-auth-token: abc123def456", "abc123def456"),
    ("client_secret=abc123def456&grant_type=client_credentials", "abc123def456"),
    ("api_token: str = abc123def456", "abc123def456"),
    ("Authorization: Bearer abcdef0123456789abcdef", "abcdef0123456789abcdef"),
    ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA=="),
    ("curl -H 'token abcdef0123456789' https://x.example", "abcdef0123456789"),
    ("connect to postgres://admin:hunter2@db.example:5432/app", "hunter2"),
    ("fetch https://user:hunter2@example.com/path", "hunter2"),
    ("key id " + FAKE_KEY_ID, FAKE_KEY_ID),
    ("token was " + FAKE_JWT, FAKE_JWT),
    ("config:\n" + FAKE_PEM + "\nend", "MIIfake"),
    ("Cookie: session=abc123def456; theme=dark", "abc123def456"),
    ("--password=hunter2 --user=bob", "hunter2"),
    ("snmp_community_secret=hunter2", "hunter2"),
    ("a" * 90 + "_password=hunter2", "hunter2"),
]

# Text that merely mentions secrets, or has nothing secret in it. It stays readable.
HARMLESS_CORPUS = [
    "Starting action 'create_vlan' (nautobot)",
    "VLAN 4100 is outside 1-4094",
    "Traceback (most recent call last):",
    "see https://example.com/docs/page?x=1",
    "contact the keyboard team about the monkey",
    "site=DAL1 vlan=100",
    "the author wrote this",
]

# Source code keeps its calls and comments; only literal secrets go.
CODE_SECRETS = [
    ('password = "hunter2"', "hunter2"),
    ("config = {'api_token': 'abc123def456'}", "abc123def456"),
    ("conn = 'postgres://admin:hunter2@db/app'", "hunter2"),
    ("key = '" + FAKE_KEY_ID + "'", FAKE_KEY_ID),
    ("jwt = '" + FAKE_JWT + "'", FAKE_JWT),
]
CODE_HARMLESS = [
    "token = get_token()",
    "# basic configuration",
    "password = os.environ['DB_PASSWORD']",
    "def check_auth(user):\n    return user.is_authenticated",
]

# Long unbroken input that used to take a very long time, or could in a naive pattern.
HOSTILE = {
    "letters": "x" * 12_000,
    "dashes": "a-" * 6_000,
    "keyword": "token" * 2_400,
    "scheme": "a" * 12_000 + "://",
    "userinfo": "http://" + "u" * 6_000 + ":" + "p" * 6_000,
    "no_pem_end": "-----BEGIN X-----" + "y" * 12_000,
    "jwt": "eyJ" + "a" * 6_000 + "." + "b" * 6_000,
    "typed": "token:" + "a" * 12_000 + "=",
    "dots": "a." * 6_000 + "password",
    "equals": "password" + "=" * 12_000,
    "spaces": "password:" + " " * 12_000,
    "pairs": 'password="' * 1_200,
}


class SecretCorpusTestCase(SimpleTestCase):
    """Every made-up secret is hidden, and nothing around it is lost."""

    def test_secrets_in_text(self):
        for text, secret in SECRET_CORPUS:
            with self.subTest(text=text[:50]):
                shown = redaction.redact_text(text)
                self.assertNotIn(secret, shown)
                self.assertIn(redaction.REDACTED, shown)

    def test_harmless_text_is_unchanged(self):
        for text in HARMLESS_CORPUS:
            with self.subTest(text=text):
                self.assertEqual(redaction.redact_text(text), text)

    def test_the_words_around_a_secret_stay(self):
        self.assertEqual(
            redaction.redact_text("connecting as bob password=hunter2 to DAL1"),
            "connecting as bob password=[REDACTED] to DAL1",
        )

    def test_redacting_twice_changes_nothing(self):
        for text, _secret in SECRET_CORPUS:
            once = redaction.redact_text(text)
            self.assertEqual(redaction.redact_text(once), once, text[:50])

    def test_secrets_in_values(self):
        value = {"site": "DAL1", "creds": {"password": "hunter2"}, "note": "token=abc123def456", "n": 4100}
        shown = redaction.redact_value(value)
        self.assertEqual(shown["site"], "DAL1")
        self.assertEqual(shown["creds"]["password"], redaction.REDACTED)
        self.assertNotIn("abc123def456", shown["note"])
        self.assertEqual(shown["n"], 4100)

    def test_secrets_in_code(self):
        for text, secret in CODE_SECRETS:
            with self.subTest(text=text[:50]):
                self.assertNotIn(secret, redaction.redact_code(text))

    def test_harmless_code_is_unchanged(self):
        for text in CODE_HARMLESS:
            with self.subTest(text=text):
                self.assertEqual(redaction.redact_code(text), text)


class HostileInputTestCase(SimpleTestCase):
    """A person can send thousands of characters, and every log line goes through these rules, so they must stay quick."""

    BUDGET_SECONDS = 1.0

    def test_long_text_is_handled_quickly(self):
        for label, text in HOSTILE.items():
            for name, rule in (("text", redaction.redact_text), ("code", redaction.redact_code)):
                with self.subTest(case=label, rule=name):
                    started = time.monotonic()
                    rule(text)
                    self.assertLess(time.monotonic() - started, self.BUDGET_SECONDS)
