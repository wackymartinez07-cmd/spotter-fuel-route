import csv

from django.core.management.base import BaseCommand, CommandError

from planner.catalog import prepare_prices


class Command(BaseCommand):
    help = "Match local price quotes to public US locations. Restart the server after importing."

    def add_arguments(self, parser):
        parser.add_argument("csv_file")

    def handle(self, *args, **options):
        try:
            counts = prepare_prices(options["csv_file"])
        except (OSError, ValueError, csv.Error) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write("  ".join(f"{key}={value}" for key, value in counts.items()))
        self.stdout.write("Prepared catalog. Restart the local server to load it.")
