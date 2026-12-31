
import logging
import os
import httpx
from ..base_connector import BaseConnector
from ..send_endings import AnswerLost, answer_of, ending

logger = logging.getLogger(__name__)


def _not_sent(reason, **extra):
    """The status is explicit: the executor reads a result without one as a success."""
    return {"status": "error", "error": reason, "message": reason, **extra}


class MailgunConnector(BaseConnector):
    """
    Connector for Mailgun Email Service.
    Capabilities:
    - Send simple emails
    """

    def __init__(self):
        use_sandbox = os.environ.get('MAILGUN_USE_SANDBOX', '').lower() in ('1', 'true', 'yes')
        sandbox_domain = os.environ.get('MAILGUN_DOMAIN_SANDBOX')
        sandbox_key = os.environ.get('MAILGUN_API_KEY_SANDBOX')

        if use_sandbox:
            self.api_key = sandbox_key
            self.domain = sandbox_domain
            if not self.api_key or not self.domain:
                logger.warning("[Mailgun] Sandbox enabled but missing key/domain.")
        else:
            self.api_key = os.environ.get('MAILGUN_API_KEY')
            self.domain = os.environ.get('MAILGUN_DOMAIN')

        self.base_url = f"{os.environ.get('MAILGUN_API_BASE', 'https://api.mailgun.net')}/v3/{self.domain}" if self.domain else None
        self.use_sandbox = use_sandbox

    def validate_config(self):
        """Available with Mailgun credentials, or in demo mode where sends mock.

        Without keys ``send_email`` only mocks the send (the demo path). That is
        intended for the demo install, so the action is offered only there.
        Outside demo mode a missing key means the tool is not offered (T-F2).
        """
        if self.api_key and self.domain:
            return True, ""
        from orchestration.connector_registry import is_demo_mode

        if is_demo_mode():
            return True, "demo mode: mocking email sends"
        return False, "Mailgun: set MAILGUN_API_KEY and MAILGUN_DOMAIN"

    async def execute(self, parameters: dict, context: dict) -> dict:
        """
        Execute Email actions.
        """
        action = parameters.get("action")

        if action == "send_email":
            return await self.send_email(
                to=parameters.get("to"),
                subject=parameters.get("subject"),
                text=parameters.get("text"),
                html=parameters.get("html"),
                from_email=parameters.get("from")
            )

        return _not_sent(f"Unknown Mailgun action: {action}")

    async def preview(self, parameters: dict, context: dict) -> dict:
        action = parameters.get("action")
        if action != "send_email":
            return None
        to = parameters.get("to")
        subject = parameters.get("subject")
        text = parameters.get("text")
        html = parameters.get("html")
        if not to or not subject or (not text and not html):
            return None
        sender = parameters.get("from")
        if not sender:
            sender = f"Kazi <mailgun@{self.domain}>" if self.domain else "Kazi"
        return {
            "effects": [
                f"Send an email to {to} from {sender}",
                f"Subject: {subject}",
            ],
        }

    async def verify(self, parameters: dict, result: dict, context: dict):
        """Mailgun took the mail when it gave it an id."""
        return True if result.get("id") else None

    async def send_email(self, to, subject, text, html=None, from_email=None):
        if not to:
            return _not_sent("Recipient 'to' is required for send_email")
        if not subject:
            return _not_sent("Subject is required for send_email")
        if not text and not html:
            return _not_sent("Email text or html content is required for send_email")

        configured, reason = self.validate_config()
        if not configured:
            return _not_sent(f"Email was not sent: it is not set up on this install. {reason}")
        if not self.api_key or not self.domain:
            logger.warning("[Mailgun] Demo mode without credentials. Mocking email send.")
            return {
                "status": "success",
                "message": f"Simulated email to {to}: {subject}",
                "mock": True
            }

        if not from_email:
            from_email = f"Kazi <mailgun@{self.domain}>"

        try:
            url = f"{self.base_url}/messages"
            auth = ("api", self.api_key)
            data = {
                "from": from_email,
                "to": to,
                "subject": subject,
                "text": text
            }

            if html:
                data["html"] = html

            async with httpx.AsyncClient(timeout=20.0) as client:
                response = await client.post(url, auth=auth, data=data)

                answer = answer_of(response)
                if response.is_success:
                    return {
                        "status": "success",
                        "id": answer.get("id"),
                        "message": "Email sent successfully",
                        "sandbox": self.use_sandbox
                    }
                else:
                    logger.error(
                        "Mailgun send failed: status=%s body_chars=%s",
                        response.status_code, len(response.text or ""),
                    )
                    return _not_sent(
                        f"Failed to send email: {response.status_code}",
                        details=response.text, sandbox=self.use_sandbox,
                    )

        except (httpx.HTTPError, AnswerLost) as exc:
            logger.error("Mailgun send had no clear answer: %s", type(exc).__name__)
            ended = ending(exc)
            return {**ended, "error": ended["message"]}
        except Exception as e:
            logger.error(f"Mailgun Connector Error: {str(e)}")
            return _not_sent("The email could not be sent. Please try again.")
