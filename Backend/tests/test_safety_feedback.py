import asyncio
import logging
import os
import django

# Setup Django standalone
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'Backend.settings')
django.setup()

from travel.feedback_service import FeedbackCollector

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def test_feedback_collector():
    logger.info("\n--- Testing FeedbackCollector ---")
    collector = FeedbackCollector()

    # 1. Generate Questions
    q = await collector.generate_post_trip_questions("Mombasa Getaway", [{'title': 'Snorkeling'}, {'title': 'Fort Jesus'}])
    logger.info(f"Generated Question: {q}")

    # 2. Process User Reply
    user_reply = "The snorkeling was amazing but the hotel was too expensive. Felt minimal safety issues."
    data = await collector.process_user_reply(user_reply)
    logger.info(f"Extracted Data: {data}")

    if data.get('cost_rating') and data.get('cost_rating') <= 3:
        logger.info("✅ Correctly identified cost issue")
    else:
        logger.warning("❌ Failed to identify cost issue")

if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(test_feedback_collector())
