"""#421: the WhatsApp connector offers nothing it cannot do."""
from asgiref.sync import async_to_sync
from django.test import SimpleTestCase

from orchestration.connectors.whatsapp_connector import WhatsAppConnector


class TemplateTests(SimpleTestCase):
    def test_there_is_no_made_up_list_of_templates(self):
        answer = async_to_sync(WhatsAppConnector().execute)({"action": "get_templates"}, {})
        self.assertEqual(answer, {"status": "error", "message": "Unknown WhatsApp action: get_templates"})
