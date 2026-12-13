"""Offline MIME and outbound envelope contracts."""

from email.message import EmailMessage
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness_email.mime import compose, parse_message


class MimeTests(unittest.TestCase):
    def test_plain_part_and_thread_headers_survive_partial_fetch(self):
        mail = EmailMessage()
        mail["From"] = "Sofía <sender@example.org>"
        mail["To"] = "reader@example.org"
        mail["Subject"] = "进度"
        mail["Message-ID"] = "<current@example.org>"
        mail["Date"] = "Mon, 19 Aug 2024 13:42:00 +0000"
        mail["In-Reply-To"] = "<last@example.org>"
        mail["References"] = "<root@example.org> <last@example.org>"
        mail.set_content("Plain\ntext ✓", cte="base64")
        mail.add_alternative("<p>HTML</p>", subtype="html")
        mail.add_attachment("Attachment", filename="file.txt")
        result = parse_message(mail.as_bytes().split(b"Attachment")[0])
        self.assertEqual(result["subject"], "进度")
        self.assertEqual(result["from"], "Sofía <sender@example.org>")
        self.assertEqual(result["to"], "reader@example.org")
        self.assertEqual(result["message_id"], "<current@example.org>")
        self.assertEqual(result["date"], str(mail["Date"]))
        self.assertEqual(result["thread_headers"], {
            "in_reply_to": "<last@example.org>", "references": "<root@example.org> <last@example.org>",
        })
        self.assertEqual(result["snippet"], "Plain text ✓")
        self.assertEqual(result["body"].strip(), "Plain\ntext ✓")

    def test_html_only_skips_hidden_content_and_attachments(self):
        mail = EmailMessage()
        mail.make_mixed()
        mail.add_attachment("Secret", filename="notes.txt")
        part = EmailMessage()
        part.set_content("<head><title>Hidden</title></head><style>css</style><p>A &amp; B</p>"
                         "<script>hidden()</script><p>OK</p>", subtype="html")
        mail.attach(part)
        self.assertEqual(parse_message(mail.as_bytes())["snippet"], "A & B OK")

    def test_malformed_input_and_unknown_charset(self):
        raw = (b"From: <broken@\nSubject: Hello\nContent-Type: text/plain; charset=no-such-encoding\n"
               b"Content-Transfer-Encoding: quoted-printable\n\n=C3=A9=FF")
        result = parse_message(raw)
        self.assertEqual(result["subject"], "Hello")
        self.assertEqual(result["body"], "é�")
        self.assertEqual(parse_message(b"Content-Type: multipart/mixed\n\n")["snippet"], "")

    def test_invalid_utf7_cannot_break_event_serialization(self):
        result = parse_message(b"Content-Type: text/plain; charset=utf-7\n\nhello +2AA-")
        self.assertEqual(result["body"], "hello �")
        result["snippet"].encode("utf-8")

    def test_message_limits(self):
        result = parse_message(b"Subject: " + b"a" * 3000 + b"\n\n" + b"x" * 20000)
        self.assertLessEqual(len(result["subject"]), 1024)
        self.assertEqual(len(result["body"]), 16000)
        self.assertEqual(len(result["snippet"]), 320)

    def test_compose_round_trip(self):
        mail = compose("user@example.org", "someone+tag@example.net", "测试", "Hi 你好")
        raw = mail.as_bytes()
        self.assertTrue(raw.isascii())
        self.assertIn(b"\r\n\r\n", raw)
        self.assertEqual(mail.get_content_type(), "text/plain")
        result = parse_message(raw)
        self.assertEqual(result["from"], "user@example.org")
        self.assertEqual(result["to"], "someone+tag@example.net")
        self.assertTrue(result["date"])
        self.assertTrue(result["message_id"].endswith("@example.org>"))
        self.assertEqual(result["subject"], "测试")
        self.assertEqual(result["snippet"], "Hi 你好")

    def test_rejects_extra_addresses_and_header_injection(self):
        good = "one@example.org"
        for address in ("", "one@", "@example.org", "one", "one@example.org, two@example.org",
                        "one@example.org\r\nCc: two@example.org", "One <one@example.org>",
                        "one@example.org (Name)", "one@例子.org"):
            with self.subTest(address=address):
                with self.assertRaises(ValueError):
                    compose(address, good, "Subject", "Body")
                with self.assertRaises(ValueError):
                    compose(good, address, "Subject", "Body")
        for subject in ("A\r\nBcc: hidden@example.org", "A\n", "A\0", "=?utf-8?q?A=0ABcc=3A_b=40a?="):
            with self.subTest(subject=subject), self.assertRaises(ValueError):
                compose(good, good, subject, "Body")
