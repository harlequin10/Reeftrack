from django.core.management.base import BaseCommand

from reeftrack_app.models import Assessment


class Command(BaseCommand):
    help = 'Recalculate coral cover (sum-based) and condition for approved assessments.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--assessment-id', type=int, default=None,
            help='Recalculate only a single assessment by id.',
        )

    def handle(self, *args, **options):
        from reeftrack_app.views import compute_overall_coral_cover

        qs = Assessment.objects.filter(status='approved')
        if options.get('assessment_id'):
            qs = qs.filter(id=options['assessment_id'])

        assessments = list(qs.order_by('id'))
        if not assessments:
            self.stdout.write(self.style.WARNING('No approved assessments found.'))
            return

        for a in assessments:
            cover = compute_overall_coral_cover(a)
            self.stdout.write(
                f'#{a.id} {a.barangay.name}, {a.municipality.name}: '
                f'cover = {cover if cover is not None else "—"}%, '
                f'condition = {a.condition or "—"}'
            )

        self.stdout.write(self.style.SUCCESS(f'Recalculated {len(assessments)} assessment(s).'))
