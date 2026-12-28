from django.core.management.base import BaseCommand

from ...posting_mail import process


class Command(BaseCommand):
    help = "Recover and dispatch up to 100 pending faculty Grade Book summaries."

    def handle(self, **options):
        process()
