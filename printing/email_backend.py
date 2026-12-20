"""Email backend for development and the demo (no SMTP server configured).

Every message is saved as an .eml file in settings.EMAIL_OUTBOX_DIR, so it
can be opened with any mail program, attachments included (for example the
emailed digital copy of a scan). A short summary with the text part, but
without attachments, is printed in the server window, so login codes are
visible there at once.
"""

import sys
from pathlib import Path

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend
from django.utils import timezone
from django.utils.crypto import get_random_string


class OutboxEmailBackend(BaseEmailBackend):
    def __init__(self, fail_silently=False, stream=None, **kwargs):
        super().__init__(fail_silently=fail_silently, **kwargs)
        self.stream = stream or sys.stdout
        self.folder = Path(settings.EMAIL_OUTBOX_DIR)

    def send_messages(self, email_messages):
        if not email_messages:
            return 0

        sent = 0
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
        except OSError:
            if not self.fail_silently:
                raise
            return 0

        for message in email_messages:
            try:
                name = f"{timezone.now():%Y%m%d-%H%M%S}-{get_random_string(6)}.eml"
                path = self.folder / name
                path.write_bytes(message.message().as_bytes())
                self._print_summary(message, path)
                sent += 1
            except Exception:
                if not self.fail_silently:
                    raise
        return sent

    def _print_summary(self, message, path):
        attachments = [item[0] if isinstance(item, tuple) else item.get_filename() for item in message.attachments]
        lines = [
            "-" * 72,
            f"Email to {', '.join(message.to)}: {message.subject}",
            "",
            message.body.strip(),
        ]
        if attachments:
            lines += ["", "Attachments: " + ", ".join(str(name) for name in attachments)]
        lines += [f"(saved as {path})", "-" * 72, ""]
        self.stream.write("\n".join(lines))
        self.stream.flush()
