"""SMTP email client with configurable TLS, authentication, and dry-run mailbox drop.

Beginner's guide:
    This module sends multipart emails (both plain-text and HTML versions in one
    message) using Python's built-in ``smtplib`` library.

    When ``dry_run_mailbox_dir`` is set in config, instead of connecting to a real
    mail server, it saves each email as an ``email_<timestamp>.html`` file in that
    folder so you can preview alerts safely in a browser during testing.
"""

from __future__ import annotations

import smtplib
import ssl
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

from src.config import SmtpConfig


class EmailClientError(RuntimeError):
    """Raised when SMTP connection, authentication, or message delivery fails."""


class EmailClient:
    """Delivers HTML/plain-text alerts and reports via SMTP or local HTML drop files."""

    def __init__(
        self,
        config: SmtpConfig,
        dry_run_mailbox_dir: Path | None = None,
    ) -> None:
        """Initialize the email client with SMTP settings and optional drop folder.

        Args:
            config: Validated SMTP host, port, security, and credential settings.
            dry_run_mailbox_dir: Optional local folder to save HTML emails instead
                of sending over SMTP.
        """
        self.config = config
        self.dry_run_mailbox_dir = dry_run_mailbox_dir

    def _open_smtp_server(self) -> smtplib.SMTP:
        """Connect, negotiate TLS encryption if configured, and authenticate.

        Returns:
            An open, authenticated ``smtplib.SMTP`` or ``smtplib.SMTP_SSL`` client.

        Raises:
            EmailClientError: If credentials are missing or connection/TLS/login fails.
        """
        tls_context = ssl.create_default_context()
        server: smtplib.SMTP | None = None

        try:
            # "ssl" wraps the socket in TLS immediately (typically port 465).
            # "starttls" connects in plain text first and upgrades (typically port 587).
            if self.config.security == "ssl":
                server = smtplib.SMTP_SSL(
                    self.config.host,
                    self.config.port,
                    timeout=self.config.timeout_seconds,
                    context=tls_context,
                )
            else:
                server = smtplib.SMTP(
                    self.config.host,
                    self.config.port,
                    timeout=self.config.timeout_seconds,
                )
                server.ehlo()
                if self.config.security == "starttls":
                    server.starttls(context=tls_context)
                    server.ehlo()

            if self.config.auth_mode == "login":
                username, password = self.config.resolve_credentials()
                if not username or not password:
                    raise EmailClientError(
                        "SMTP login credentials missing from environment variables "
                        f"'{self.config.username_env_var}' / "
                        f"'{self.config.password_env_var}'."
                    )
                server.login(username, password)

            return server
        except EmailClientError:
            self._close_quietly(server)
            raise
        except (smtplib.SMTPException, OSError) as exc:
            self._close_quietly(server)
            raise EmailClientError(
                f"SMTP connection failed ({self.config.host}:{self.config.port}): {exc}"
            ) from exc

    @staticmethod
    def _close_quietly(server: smtplib.SMTP | None) -> None:
        """Quit or force-close an SMTP connection without raising cleanup errors."""
        if server is None:
            return
        try:
            server.quit()
        except (smtplib.SMTPException, OSError):
            try:
                server.close()
            except OSError:
                pass

    def test_connection(self) -> None:
        """Verify SMTP connectivity, TLS negotiation, and login without sending mail.

        Raises:
            EmailClientError: If the server rejects the connection, login, or NOOP ping.
        """
        server = self._open_smtp_server()
        try:
            code, _ = server.noop()
            if code >= 400:
                raise EmailClientError(f"SMTP NOOP returned unexpected status {code}.")
        except (smtplib.SMTPException, OSError) as exc:
            raise EmailClientError(f"SMTP health check failed: {exc}") from exc
        finally:
            self._close_quietly(server)

    def send_email(
        self,
        recipients: list[str],
        subject: str,
        html_body: str,
        text_body: str | None = None,
    ) -> Path | None:
        """Send an email to recipients, or write an HTML file if dry-run drop is enabled.

        Args:
            recipients: List of destination email addresses.
            subject: Email subject line.
            html_body: Primary HTML email content.
            text_body: Optional plain-text fallback for non-HTML clients.

        Returns:
            Path to the saved ``.html`` file when ``dry_run_mailbox_dir`` is used,
            or ``None`` when delivered via SMTP.

        Raises:
            EmailClientError: If recipients/sender are missing or SMTP delivery fails.
        """
        clean_recipients = [addr.strip() for addr in recipients if addr.strip()]
        if not clean_recipients and self.dry_run_mailbox_dir is None:
            raise EmailClientError("Cannot send email: recipient list is empty.")

        if self.dry_run_mailbox_dir is not None:
            return self._write_mailbox_drop(clean_recipients, subject, html_body)

        from_address = self.config.resolve_from_address()
        if not from_address:
            raise EmailClientError(
                "SMTP sender address is missing from config and env var "
                f"'{self.config.from_address_env_var}'."
            )

        # Build a standard MIME multipart/alternative message (text + HTML).
        msg = EmailMessage()
        msg["From"] = from_address
        msg["To"] = ", ".join(clean_recipients)
        msg["Subject"] = subject
        msg.set_content(text_body or "Please view this message in an HTML-capable client.")
        msg.add_alternative(html_body, subtype="html")

        server = self._open_smtp_server()
        try:
            server.send_message(
                msg,
                from_addr=self.config.envelope_from or from_address,
                to_addrs=clean_recipients,
            )
            return None
        except (smtplib.SMTPException, OSError) as exc:
            raise EmailClientError(f"Failed to send email '{subject}': {exc}") from exc
        finally:
            self._close_quietly(server)

    def _write_mailbox_drop(
        self,
        recipients: list[str],
        subject: str,
        html_body: str,
    ) -> Path:
        """Persist a rendered email to disk for safe offline verification."""
        assert self.dry_run_mailbox_dir is not None
        self.dry_run_mailbox_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        target = self.dry_run_mailbox_dir / f"email_{stamp}.html"
        metadata_header = (
            f"<!-- To: {', '.join(recipients) or '(none)'} | Subject: {subject} -->\n"
        )
        target.write_text(metadata_header + html_body, encoding="utf-8")
        return target
