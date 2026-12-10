from django.db import models
import math
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver

from .cpce import hcc_category, diversity_category


# ==================== CUSTOM USER MODEL ====================

class CustomUserManager(BaseUserManager):
    def create_user(self, email, password=None, **extra_fields):
        if not email:
            raise ValueError('Email is required')
        email = self.normalize_email(email)
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email, password=None, **extra_fields):
        extra_fields.setdefault('is_staff', True)
        extra_fields.setdefault('is_superuser', True)
        if extra_fields.get('is_staff') is not True:
            raise ValueError('Superuser must have is_staff=True.')
        if extra_fields.get('is_superuser') is not True:
            raise ValueError('Superuser must have is_superuser=True.')
        return self.create_user(email, password, **extra_fields)


class User(AbstractBaseUser, PermissionsMixin):
    email = models.EmailField(unique=True)
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    is_active = models.BooleanField(default=True)
    is_staff = models.BooleanField(default=False)
    date_joined = models.DateTimeField(auto_now_add=True)

    USERNAME_FIELD = 'email'
    REQUIRED_FIELDS = ['first_name', 'last_name']

    objects = CustomUserManager()

    class Meta:
        db_table = 'auth_user'

    def __str__(self):
        return self.email


# ==================== LOOKUP TABLES ====================

class Province(models.Model):
    name = models.CharField(max_length=100, unique=True)
    psgc_code = models.CharField(max_length=20, null=True, blank=True, unique=True, db_index=True,
                                 help_text="PSA PSGC 10-digit code")
    is_active = models.BooleanField(default=True, help_text="Inactive = deprecated/renamed location kept for history")
    latitude = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    longitude = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    boundary = models.JSONField(null=True, blank=True, help_text="GeoJSON geometry (Polygon / MultiPolygon / Point)")
    boundary_simple = models.JSONField(null=True, blank=True,
                                       help_text="Simplified GeoJSON geometry for list/map views (fewer vertices)")

    def __str__(self):
        return self.name

    class Meta:
        verbose_name_plural = "Provinces"
        ordering = ['name']


class Municipality(models.Model):
    name = models.CharField(max_length=100)
    province = models.ForeignKey(Province, on_delete=models.CASCADE, related_name='municipalities')
    psgc_code = models.CharField(max_length=20, null=True, blank=True, unique=True, db_index=True,
                                 help_text="PSA PSGC 10-digit code")
    is_active = models.BooleanField(default=True, help_text="Inactive = deprecated/renamed location kept for history")
    latitude = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    longitude = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    boundary = models.JSONField(null=True, blank=True, help_text="GeoJSON geometry (Polygon / MultiPolygon / Point)")
    boundary_simple = models.JSONField(null=True, blank=True,
                                       help_text="Simplified GeoJSON geometry for list/map views (fewer vertices)")

    def __str__(self):
        return self.name

    class Meta:
        unique_together = ['name', 'province']
        verbose_name_plural = "Municipalities"
        ordering = ['name']


class Barangay(models.Model):
    name = models.CharField(max_length=100)
    municipality = models.ForeignKey(Municipality, on_delete=models.CASCADE, related_name='barangays')
    psgc_code = models.CharField(max_length=20, null=True, blank=True, unique=True, db_index=True,
                                 help_text="PSA PSGC 10-digit code")
    is_active = models.BooleanField(default=True, help_text="Inactive = deprecated/renamed location kept for history")
    latitude = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    longitude = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    boundary = models.JSONField(null=True, blank=True, help_text="GeoJSON geometry (Polygon / MultiPolygon / Point)")
    boundary_simple = models.JSONField(null=True, blank=True,
                                       help_text="Simplified GeoJSON geometry for list/map views (fewer vertices)")

    def __str__(self):
        return f"{self.name}, {self.municipality.name}"

    class Meta:
        ordering = ['name']


class BarangayTransect(models.Model):
    barangay = models.ForeignKey(Barangay, on_delete=models.CASCADE, related_name='barangay_transects')
    depth = models.CharField(max_length=10, choices=[
        ('shallow', 'Shallow'), ('deep', 'Deep'), ('na', 'N/A'),
    ], default='shallow')
    start_lat = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    start_lng = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    end_lat = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    end_lng = models.DecimalField(max_digits=12, decimal_places=8, null=True, blank=True)
    source = models.CharField(max_length=20, choices=[
        ('manual', 'Manually Added'),
        ('assessment', 'Created from Assessment'),
    ], default='manual')
    assessment = models.ForeignKey('Assessment', null=True, blank=True, on_delete=models.SET_NULL, related_name='saved_transect_coords')
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)

    def __str__(self):
        return f"Coords for {self.barangay.name} (#{self.pk})"

    class Meta:
        ordering = ['barangay', 'pk']


class Species(models.Model):
    SOURCE_MANUAL = 'manual'
    SOURCE_ASSESSMENT = 'assessment'
    SOURCE_CHOICES = [
        (SOURCE_MANUAL, 'Manually Added'),
        (SOURCE_ASSESSMENT, 'Created from Assessment'),
    ]

    sub_category = models.CharField(max_length=200, help_text="e.g. ACROPORA BRANCHING (ACB)")
    major_category = models.CharField(max_length=200, help_text="Family, e.g. ACROPORIDAE")
    code = models.CharField(max_length=20, blank=True, help_text="Short code extracted from name")
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=SOURCE_MANUAL)

    @staticmethod
    def _sentence_case(value):
        """Capitalize only the first letter, keep parenthetical codes uppercase.

        e.g. 'ACROPORA DIGITATE (ACD)' -> 'Acropora digitate (ACD)'
             'ACROPORIDAE'               -> 'Acroporidae'
        """
        if not value:
            return value
        import re
        # Extract any parenthetical codes (e.g. ACD) and preserve them uppercase
        parts = re.split(r'(\([^)]*\))', value)
        result = []
        for p in parts:
            if p.startswith('(') and p.endswith(')'):
                # Uppercase the content inside the parentheses
                content = p[1:-1].strip().upper()
                result.append('(' + content + ')')
            else:
                text = p.strip()
                if text:
                    lowered = text.lower()
                    result.append(lowered[0].upper() + lowered[1:])
                else:
                    result.append(text)
        return ' '.join(x for x in result if x)

    @property
    def display_sub_category(self):
        return self._sentence_case(self.sub_category)

    @property
    def display_major_category(self):
        return self._sentence_case(self.major_category)

    def __str__(self):
        return f"{self.sub_category} ({self.major_category})"

    class Meta:
        verbose_name_plural = "Species"
        unique_together = ['sub_category', 'major_category']
        ordering = ['major_category', 'sub_category']

    def save(self, *args, **kwargs):
        if not self.code and '(' in self.sub_category:
            import re
            match = re.search(r'\(([^)]+)\)', self.sub_category)
            if match:
                self.code = match.group(1).strip()
        super().save(*args, **kwargs)


class SpeciesAlias(models.Model):
    """Former name of a Species.

    Assessments store the tau name in their uploaded Excel files.
    When an admin renames a Species, pending uploads still contain the old
    name. Aliases let approval resolve that old name back to the same Species
    instead of creating a duplicate row.
    """

    species = models.ForeignKey(
        Species, on_delete=models.CASCADE, related_name='aliases'
    )
    sub_category = models.CharField(max_length=200)
    major_category = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)

    def save(self, *args, **kwargs):
        self.sub_category = self.sub_category.strip().upper()
        self.major_category = self.major_category.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.sub_category} ({self.major_category}) -> {self.species}"

    class Meta:
        verbose_name_plural = 'Species aliases'
        unique_together = ['sub_category', 'major_category']
        ordering = ['major_category', 'sub_category']


# ==================== ASSESSMENT MODELS ====================

class Assessment(models.Model):
    METHODOLOGY_CHOICES = (
        ('photo_quadrat', 'Photo-Quadrat Survey'),
        ('line_transect', 'Line Transect'),
        ('point_intercept', 'Point Intercept'),
    )

    CONDITION_CHOICES = (
        ('poor', 'Category D'),
        ('fair', 'Category C'),
        ('good', 'Category B'),
        ('excellent', 'Category A'),
    )

    STATUS_CHOICES = (
        ('submitted', 'Submitted'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    )

    municipality = models.ForeignKey(Municipality, on_delete=models.PROTECT, related_name='assessments')
    barangay = models.ForeignKey(Barangay, on_delete=models.PROTECT, related_name='assessments')
    assessment_date = models.DateField()
    methodology = models.CharField(max_length=100, default='photo_quadrat')
    methodology_author = models.CharField(max_length=150, blank=True, null=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='submitted')
    condition = models.CharField(max_length=20, choices=CONDITION_CHOICES, blank=True, null=True)
    overall_coral_cover = models.DecimalField(max_digits=7, decimal_places=4, blank=True, null=True, help_text="Final Mean coral cover %")
    thesis_pdf = models.FileField(upload_to='assessments/thesis/', blank=True, null=True)
    description = models.TextField(blank=True, null=True, help_text="Brief description of the assessment")
    contributors = models.ManyToManyField('Contributor', blank=True, related_name='assessments')
    notes = models.TextField(blank=True, null=True)
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='assessments')
    reviewed_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='reviewed_assessments')
    approved_at = models.DateTimeField(blank=True, null=True, help_text="When the assessment was approved")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.barangay} - {self.assessment_date}"

    def get_methodology_display_name(self):
        for val, label in self.METHODOLOGY_CHOICES:
            if self.methodology == val:
                return label
        return self.methodology

    class Meta:
        ordering = ['-assessment_date', '-created_at']

    def compute_condition(self):
        if self.overall_coral_cover is None:
            return
        cover = float(self.overall_coral_cover)
        # Licuanan et al. (2020) Table 1, hard coral cover scale:
        # A > 44%, B > 33-44%, C > 22-33%, D 0-22%.
        if cover > 44:
            self.condition = 'excellent'
        elif cover > 33:
            self.condition = 'good'
        elif cover > 22:
            self.condition = 'fair'
        else:
            self.condition = 'poor'

    @property
    def diversity(self):
        """Licuanan et al. (2020) coral-diversity grade for this assessment.

        Counts the distinct hard-coral taxa (TAUs) recorded across all transects.
        """
        taus = (TransectSpecies.objects
                .filter(transect__assessment=self)
                .values('species_id').distinct().count())
        return diversity_category(taus)


class Transect(models.Model):
    DEPTH_CHOICES = (
        ('shallow', 'Shallow'),
        ('deep', 'Deep'),
        ('na', 'N/A (Not Applicable)'),
    )

    assessment = models.ForeignKey(Assessment, on_delete=models.CASCADE, related_name='transects')
    transect_number = models.PositiveIntegerField()
    depth = models.CharField(max_length=10, choices=DEPTH_CHOICES, default='shallow',
                             help_text="Depth zone of this transect (Shallow / Deep / N/A).")
    start_lat = models.DecimalField(max_digits=12, decimal_places=8, blank=True, null=True)
    start_lng = models.DecimalField(max_digits=12, decimal_places=8, blank=True, null=True)
    end_lat = models.DecimalField(max_digits=12, decimal_places=8, blank=True, null=True)
    end_lng = models.DecimalField(max_digits=12, decimal_places=8, blank=True, null=True)
    excel = models.FileField(upload_to='assessments/transect_excel/', blank=True, null=True)
    sheet_name = models.CharField(max_length=100, blank=True, null=True,
                                  help_text="Worksheet in the CPCe workbook that belongs to this transect.")
    length = models.DecimalField(max_digits=8, decimal_places=2, blank=True, null=True,
                                 verbose_name="Transect Length (m)")
    depth_m = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True,
                                  verbose_name="Estimated Depth (m)")
    summary = models.JSONField(blank=True, null=True,
                               help_text="CPCe RESULTS SUMMARY CHART (major categories + points + percent).")

    def __str__(self):
        return f"Transect {self.transect_number} ({self.get_depth_display()}) - {self.assessment}"

    @property
    def health(self):
        """Licuanan et al. (2020) hard-coral-cover grade (Category A-D)."""
        records = self.species_data.all()
        if not records.exists():
            return {'key': '', 'label': 'Not rated', 'color': '#6b7280', 'avg': 0}
        cover = sum(float(r.cover) for r in records)
        return hcc_category(cover)

    @property
    def diversity(self):
        """Licuanan et al. (2020) coral-diversity grade from this transect's TAUs."""
        return diversity_category(self.species_data.count())

    @property
    def has_coordinates(self):
        return bool(self.start_lat and self.start_lng and self.end_lat and self.end_lng)

    class Meta:
        unique_together = ['assessment', 'transect_number']
        ordering = ['transect_number']


class TransectCPCEFile(models.Model):
    """A CPCe `.cpc` source file for one image in a transect.

    CPCe stores one `.cpc` per annotated source image; a transect is expected
    to carry at least 50 of these for validation and curator review; extra files are retained.
    """
    transect = models.ForeignKey(Transect, on_delete=models.CASCADE, related_name='cpce_files')
    file = models.FileField(upload_to='assessments/cpce_cpc/')
    name = models.CharField(max_length=255, blank=True)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    # Optional original CPCe source image referenced by the `.cpc` file.
    image = models.FileField(upload_to='assessments/cpce_images/', blank=True, null=True)

    def __str__(self):
        return f"CPCe .cpc {self.order} for transect {self.transect.transect_number}"

    class Meta:
        ordering = ['transect', 'order', 'id']


class TransectSpecies(models.Model):
    DEPTH_CHOICES = (
        ('shallow', 'Shallow'),
        ('deep', 'Deep'),
        ('na', 'N/A'),
    )

    transect = models.ForeignKey(Transect, on_delete=models.CASCADE, related_name='species_data')
    species = models.ForeignKey(Species, on_delete=models.CASCADE, related_name='transect_data')
    depth = models.CharField(max_length=10, choices=DEPTH_CHOICES)
    cover = models.DecimalField(max_digits=7, decimal_places=4, default=0)

    def __str__(self):
        return f"{self.species.code} - T{self.transect.transect_number} ({self.depth})"

    class Meta:
        unique_together = ['transect', 'species', 'depth']
        ordering = ['depth', 'species__major_category', 'species__sub_category']


class AssessmentImage(models.Model):
    assessment = models.ForeignKey(Assessment, on_delete=models.CASCADE, related_name='images')
    image = models.ImageField(upload_to='assessments/images/')
    caption = models.CharField(max_length=255, blank=True, null=True)
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Image for Assessment #{self.assessment.id} - {self.caption or 'No caption'}"

    class Meta:
        ordering = ['uploaded_at']


# ==================== CONTRIBUTOR MODEL ====================

class Contributor(models.Model):
    first_name = models.CharField(max_length=150)
    middle_initial = models.CharField(max_length=1, blank=True, default='')
    last_name = models.CharField(max_length=150)
    suffix = models.CharField(max_length=20, blank=True, default='')
    user = models.OneToOneField(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='contributor_profile')

    def get_full_name(self):
        parts = []
        if self.first_name:
            parts.append(self.first_name)
        if self.middle_initial:
            parts.append(f"{self.middle_initial}.")
        if self.last_name:
            parts.append(self.last_name)
        if self.suffix:
            parts.append(self.suffix)
        return ' '.join(parts) if parts else ''

    def __str__(self):
        return self.get_full_name() or 'Unnamed Contributor'

    class Meta:
        ordering = ['last_name', 'first_name']


# ==================== CUSTOM METHODOLOGY ====================

class CustomMethodology(models.Model):
    name = models.CharField(max_length=100, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    class Meta:
        ordering = ['name']


# ==================== METHODOLOGY AUTHOR ====================

class MethodologyAuthor(models.Model):
    name = models.CharField(max_length=150, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

    class Meta:
        ordering = ['name']


@receiver(post_delete, sender=Assessment)
def cleanup_methodology_author_on_assessment_delete(sender, instance, **kwargs):
    """Forget an author once no assessment references it anymore.

    Authors entered during upload are remembered while their assessment exists;
    deleting that assessment removes the orphaned author so it never shows up
    in later selection lists.
    """
    name = (instance.methodology_author or '').strip()
    if not name:
        return
    if not Assessment.objects.filter(methodology_author__iexact=name).exists():
        MethodologyAuthor.objects.filter(name__iexact=name).delete()


# ==================== USER PROFILE ====================

class UserProfile(models.Model):
    ROLE_CHOICES = (
        ('admin', 'Admin'),
        ('curator', 'Curator'),
        ('contributor', 'Contributor'),
    )
    
    STATUS_CHOICES = (
        ('pending', 'Pending Approval'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
    )

    POSITION_CHOICES = (
        ('marine_biologist', 'Marine Biologist'),
        ('research_associate', 'Research Associate'),
        ('research_assistant', 'Research Assistant'),
        ('field_technician', 'Field Technician'),
        ('student_intern', 'Student / Intern'),
        ('professor_educator', 'Professor / Educator'),
        ('coastal_resource_manager', 'Coastal Resource Manager'),
        ('government_staff', 'Government Staff'),
        ('other', 'Other'),
    )

    AFFILIATION_CHOICES = (
        ('university_institution', 'University / Academic Institution'),
        ('research_institute', 'Research Institute'),
        ('government_agency', 'Government Agency'),
        ('lgu', 'Local Government Unit (LGU)'),
        ('ngo', 'Non-Government Organization (NGO)'),
        ('private_sector', 'Private Sector / Consultancy'),
        ('community_org', 'Community / Fisherfolk Organization'),
        ('independent', 'Independent / Volunteer'),
        ('other', 'Other'),
    )
    
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default='contributor')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    profile_picture = models.ImageField(upload_to='profile_pics/', blank=True, null=True)
    middle_initial = models.CharField(max_length=1, blank=True, default='')
    suffix = models.CharField(max_length=20, blank=True, default='')
    affiliation = models.CharField(max_length=200, choices=AFFILIATION_CHOICES, verbose_name='Affiliation / Organization')
    position = models.CharField(max_length=200, choices=POSITION_CHOICES, verbose_name='Position / Specialization')
    bio = models.TextField(blank=True, null=True)
    trainer = models.CharField(
        max_length=200, blank=True, default='',
        verbose_name="Who's the trainer",
        help_text='Only applicable to contributors.'
    )
    approved_by = models.ForeignKey(
        User, 
        on_delete=models.SET_NULL, 
        null=True, 
        blank=True, 
        related_name='approved_users'
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True, null=True)
    profile_completed = models.BooleanField(
        default=True,
        help_text='False for users who signed in with Google and still need to fill in their name details.'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    def get_full_name(self):
        parts = []
        if self.user.first_name:
            parts.append(self.user.first_name)
        if self.middle_initial:
            parts.append(f"{self.middle_initial}.")
        if self.user.last_name:
            parts.append(self.user.last_name)
        if self.suffix:
            parts.append(self.suffix)
        return ' '.join(parts) if parts else ''
    
    def __str__(self):
        return f"{self.get_full_name() or self.user.email} - {self.get_role_display()} ({self.get_status_display()})"
    
    def save(self, *args, **kwargs):
        # Auto-approve admin and curator roles (they don't need approval)
        if self.role in ['admin', 'curator']:
            self.status = 'approved'
        super().save(*args, **kwargs)
    
    class Meta:
        permissions = [
            ("can_manage_users", "Can manage users"),
            ("can_curate_content", "Can curate content"),
            ("can_contribute", "Can contribute content"),
            ("can_approve_users", "Can approve user registrations"),
        ]

@receiver(post_save, sender=User)
def create_user_profile(sender, instance, created, **kwargs):
    """
    Create a UserProfile for every new user.
    - Superusers: Admin role, auto-approved
    - Admin-created users: Auto-approved (handled in form)
    - Self-registered users: Pending approval
    """
    if created:
        if instance.is_superuser:
            role = 'admin'
            status = 'approved'
        else:
            role = 'contributor'
            status = 'pending'
        
        UserProfile.objects.create(user=instance, role=role, status=status)


class Notification(models.Model):
    TYPE_CHOICES = [
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('returned', 'Returned to Pending'),
        ('info', 'Information'),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='notifications')
    title = models.CharField(max_length=200)
    message = models.TextField()
    notification_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='info')
    assessment = models.ForeignKey('Assessment', on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.email}: {self.title}"

    def mark_read(self):
        self.is_read = True
        self.save(update_fields=['is_read'])

@receiver(post_save, sender=User)
def save_user_profile(sender, instance, **kwargs):
    """
    Save the UserProfile whenever the User is saved.
    """
    if hasattr(instance, 'profile'):
        if instance.is_superuser and instance.profile.role != 'admin':
            instance.profile.role = 'admin'
            instance.profile.status = 'approved'
            instance.profile.save()
        instance.profile.save()


class SecurityAuditLog(models.Model):
    """Immutable audit trail for security-relevant events."""

    EVENT_CHOICES = [
        ('login_success', 'Login Success'),
        ('login_failed', 'Login Failed'),
        ('login_locked', 'Login Locked Out'),
        ('logout', 'Logout'),
        ('password_change', 'Password Change'),
        ('account_created', 'Account Created'),
        ('account_approved', 'Account Approved'),
        ('account_rejected', 'Account Rejected'),
        ('account_deactivated', 'Account Deactivated'),
        ('assessment_approved', 'Assessment Approved'),
        ('assessment_rejected', 'Assessment Rejected'),
        ('assessment_deleted', 'Assessment Deleted'),
        ('user_role_changed', 'User Role Changed'),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='audit_logs'
    )
    event = models.CharField(max_length=50, choices=EVENT_CHOICES)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True, default='')
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['event', '-created_at']),
            models.Index(fields=['user', '-created_at']),
            models.Index(fields=['ip_address', '-created_at']),
        ]

    def __str__(self):
        user_str = self.user.email if self.user else 'anonymous'
        return f'[{self.event}] {user_str} @ {self.created_at:%Y-%m-%d %H:%M}'


