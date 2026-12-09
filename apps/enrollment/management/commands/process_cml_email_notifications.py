from django.core.management.base import BaseCommand, CommandError

from apps.enrollment.notifications import ClassListChangeNotificationService


class Command(BaseCommand):
    help = "Dispatch committed CML submission emails only; no historical request backfill."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=100)

    def handle(self, *args, **options):
        if options["limit"] < 1 or options["limit"] > 1000:
            raise CommandError("limit must be between 1 and 1000")
        try:
            counts = ClassListChangeNotificationService.dispatch(limit=options["limit"])
        except Exception:
            # Suppress raw DB/SMTP exception material in cron stderr.
            raise CommandError("CML email dispatch deferred; retry on the next scheduled run.") from None
        self.stdout.write("CML email: " + ", ".join(f"{key}={value}" for key, value in counts.items()))
