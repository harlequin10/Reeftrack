from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import UserCreationForm, AuthenticationForm, PasswordChangeForm
from .models import UserProfile

User = get_user_model()


_SPECIFY_CHOICES = ('other', 'university_institution')


def _resolve_other(choice_value, other_value, specify_choices=_SPECIFY_CHOICES):
    if choice_value in specify_choices:
        return (other_value or '').strip()
    return choice_value


class OtherChoiceMixin:
    """Requires the accompanying free-text field when a 'specify' option is selected."""

    def clean_affiliation_other(self):
        affiliation = self.cleaned_data.get('affiliation')
        other = self.cleaned_data.get('affiliation_other', '')
        if affiliation in _SPECIFY_CHOICES and not (other and other.strip()):
            raise forms.ValidationError('Please specify your affiliation / organization.')
        return (other or '').strip()

    def clean_position_other(self):
        position = self.cleaned_data.get('position')
        other = self.cleaned_data.get('position_other', '')
        if position == 'other' and not (other and other.strip()):
            raise forms.ValidationError('Please specify your position / specialization.')
        return (other or '').strip()


class RegisterForm(OtherChoiceMixin, UserCreationForm):
    first_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    last_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    middle_initial = forms.CharField(max_length=1, required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'maxlength': '1', 'placeholder': 'M.I.', 'style': 'text-transform: uppercase;'}))
    SUFFIX_CHOICES = (
        ('', 'None'),
        ('Jr.', 'Jr.'),
        ('Sr.', 'Sr.'),
        ('II', 'II'),
        ('III', 'III'),
        ('IV', 'IV'),
        ('V', 'V'),
    )
    suffix = forms.ChoiceField(choices=SUFFIX_CHOICES, required=False, widget=forms.Select(attrs={'class': 'form-control'}))
    email = forms.EmailField(required=True, widget=forms.EmailInput(attrs={'class': 'form-control'}))
    affiliation = forms.ChoiceField(
        choices=[('', 'Select affiliation')] + list(UserProfile.AFFILIATION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control'}),
        label='Affiliation / Organization',
    )
    position = forms.ChoiceField(
        choices=[('', 'Select position')] + list(UserProfile.POSITION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control'}),
        label='Position / Specialization',
    )
    affiliation_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your affiliation'}), label='Affiliation (other)')
    position_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your position'}), label='Position (other)')
    trainer = forms.CharField(
        required=False, max_length=200, label="Who's the trainer",
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': "Name of your trainer", 'maxlength': '200'}),
        help_text='Only applicable to contributors.'
    )

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'password1', 'password2']

    def __init__(self, *args, **kwargs):
        super(RegisterForm, self).__init__(*args, **kwargs)
        self.fields['first_name'].widget.attrs['placeholder'] = 'First Name'
        self.fields['last_name'].widget.attrs['placeholder'] = 'Last Name'
        self.fields['middle_initial'].widget.attrs['placeholder'] = 'M.I.'
        self.fields['email'].widget.attrs['placeholder'] = 'Email address'
        self.fields['password1'].widget.attrs['placeholder'] = 'Password'
        self.fields['password2'].widget.attrs['placeholder'] = 'Confirm Password'

    def clean_email(self):
        email = self.cleaned_data.get('email')
        if User.objects.filter(email=email).exists():
            raise forms.ValidationError('An account with this email already exists.')
        return email

    def clean_first_name(self):
        name = self.cleaned_data.get('first_name', '')
        return name.strip().title() if name else name

    def clean_last_name(self):
        name = self.cleaned_data.get('last_name', '')
        return name.strip().title() if name else name

    def clean_middle_initial(self):
        mi = self.cleaned_data.get('middle_initial', '')
        if mi:
            mi = mi.strip()[0].upper()
        return mi

    def save(self, commit=True):
        user = super(RegisterForm, self).save(commit=False)
        user.email = self.cleaned_data['email']
        user.first_name = self.cleaned_data['first_name']
        user.last_name = self.cleaned_data['last_name']

        if commit:
            user.save()
            profile = user.profile
            profile.middle_initial = self.cleaned_data.get('middle_initial', '')
            profile.suffix = self.cleaned_data.get('suffix', '')
            profile.affiliation = _resolve_other(self.cleaned_data.get('affiliation', ''), self.cleaned_data.get('affiliation_other', ''))
            profile.position = _resolve_other(self.cleaned_data.get('position', ''), self.cleaned_data.get('position_other', ''))
            profile.trainer = (self.cleaned_data.get('trainer') or '').strip()
            profile.role = 'contributor'
            profile.status = 'pending'
            profile.save()

        return user


class LoginForm(forms.Form):
    email = forms.EmailField(widget=forms.EmailInput(attrs={
        'class': 'form-control',
        'placeholder': 'Email address',
    }))
    password = forms.CharField(widget=forms.PasswordInput(attrs={
        'class': 'form-control',
        'placeholder': 'Password',
    }))


class GoogleProfileForm(OtherChoiceMixin, forms.Form):
    """Name details required after signing in with Google."""
    SUFFIX_CHOICES = (
        ('', 'None'),
        ('Jr.', 'Jr.'),
        ('Sr.', 'Sr.'),
        ('II', 'II'),
        ('III', 'III'),
        ('IV', 'IV'),
        ('V', 'V'),
    )
    first_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'First Name'}))
    middle_initial = forms.CharField(max_length=1, required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'maxlength': '1', 'placeholder': 'M.I.', 'style': 'text-transform: uppercase;'}))
    last_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Last Name'}))
    suffix = forms.ChoiceField(choices=SUFFIX_CHOICES, required=False, widget=forms.Select(attrs={'class': 'form-control'}))
    affiliation = forms.ChoiceField(
        choices=[('', 'Select affiliation')] + list(UserProfile.AFFILIATION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control'}),
        label='Affiliation / Organization',
    )
    position = forms.ChoiceField(
        choices=[('', 'Select position')] + list(UserProfile.POSITION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control'}),
        label='Position / Specialization',
    )
    affiliation_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your affiliation'}), label='Affiliation (other)')
    position_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your position'}), label='Position (other)')

    def clean_first_name(self):
        name = self.cleaned_data.get('first_name', '')
        return name.strip().title() if name else name

    def clean_last_name(self):
        name = self.cleaned_data.get('last_name', '')
        return name.strip().title() if name else name

    def clean_middle_initial(self):
        mi = self.cleaned_data.get('middle_initial', '')
        if mi:
            mi = mi.strip()[0].upper()
        return mi


class AdminCreateUserForm(OtherChoiceMixin, forms.ModelForm):
    SUFFIX_CHOICES = (
        ('', 'None'),
        ('Jr.', 'Jr.'),
        ('Sr.', 'Sr.'),
        ('II', 'II'),
        ('III', 'III'),
        ('IV', 'IV'),
        ('V', 'V'),
    )
    first_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    last_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    middle_initial = forms.CharField(max_length=1, required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'maxlength': '1', 'placeholder': 'M.I.', 'style': 'text-transform: uppercase;'}))
    suffix = forms.ChoiceField(choices=SUFFIX_CHOICES, required=False, widget=forms.Select(attrs={'class': 'form-control'}))
    email = forms.EmailField(widget=forms.EmailInput(attrs={'class': 'form-control'}))
    password = forms.CharField(widget=forms.PasswordInput(attrs={'class': 'form-control'}))
    role = forms.ChoiceField(
        choices=UserProfile.ROLE_CHOICES,
        widget=forms.Select(attrs={'class': 'form-control'})
    )
    affiliation = forms.ChoiceField(
        choices=[('', 'Select affiliation')] + list(UserProfile.AFFILIATION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control', 'id': 'id_affiliation'}),
        label='Affiliation / Organization',
    )
    position = forms.ChoiceField(
        choices=[('', 'Select position')] + list(UserProfile.POSITION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control', 'id': 'id_position'}),
        label='Position / Specialization',
    )
    affiliation_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your affiliation'}), label='Affiliation (other)')
    position_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your position'}), label='Position (other)')
    trainer = forms.CharField(
        required=False, max_length=200, label="Who's the trainer",
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': "Name of your trainer", 'maxlength': '200'}),
    )

    def __init__(self, *args, **kwargs):
        is_superuser = kwargs.pop('is_superuser', False)
        super().__init__(*args, **kwargs)
        if not is_superuser:
            choices = [c for c in UserProfile.ROLE_CHOICES if c[0] != 'admin']
            self.fields['role'].choices = choices

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'password']

    def clean_email(self):
        email = self.cleaned_data.get('email')
        if User.objects.filter(email=email).exists():
            raise forms.ValidationError('Email already exists')
        return email

    def clean_middle_initial(self):
        mi = self.cleaned_data.get('middle_initial', '')
        if mi:
            mi = mi.strip()[0].upper()
        return mi

    def clean_first_name(self):
        name = self.cleaned_data.get('first_name', '')
        return name.strip().title() if name else name

    def clean_last_name(self):
        name = self.cleaned_data.get('last_name', '')
        return name.strip().title() if name else name

    def clean_password(self):
        password = self.cleaned_data.get('password')
        if password:
            from django.contrib.auth.password_validation import validate_password
            try:
                validate_password(password, user=None)
            except forms.ValidationError as e:
                raise forms.ValidationError(e.messages)
        return password

    def save(self, commit=True):
        user = super(AdminCreateUserForm, self).save(commit=False)
        user.email = self.cleaned_data['email']
        user.first_name = self.cleaned_data['first_name']
        user.last_name = self.cleaned_data['last_name']
        user.set_password(self.cleaned_data['password'])

        if commit:
            user.save()
            profile = user.profile
            profile.middle_initial = self.cleaned_data.get('middle_initial', '')
            profile.suffix = self.cleaned_data.get('suffix', '')
            profile.affiliation = _resolve_other(self.cleaned_data.get('affiliation', ''), self.cleaned_data.get('affiliation_other', ''))
            profile.position = _resolve_other(self.cleaned_data.get('position', ''), self.cleaned_data.get('position_other', ''))
            profile.role = self.cleaned_data['role']
            profile.trainer = (
                (self.cleaned_data.get('trainer') or '').strip()
                if self.cleaned_data['role'] == 'contributor' else ''
            )
            profile.status = 'approved'
            profile.save()

        return user


class CuratorCreateContributorForm(OtherChoiceMixin, forms.ModelForm):
    SUFFIX_CHOICES = (
        ('', 'None'),
        ('Jr.', 'Jr.'),
        ('Sr.', 'Sr.'),
        ('II', 'II'),
        ('III', 'III'),
        ('IV', 'IV'),
        ('V', 'V'),
    )
    first_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    last_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    middle_initial = forms.CharField(max_length=1, required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'maxlength': '1', 'placeholder': 'M.I.', 'style': 'text-transform: uppercase;'}))
    suffix = forms.ChoiceField(choices=SUFFIX_CHOICES, required=False, widget=forms.Select(attrs={'class': 'form-control'}))
    email = forms.EmailField(widget=forms.EmailInput(attrs={'class': 'form-control'}))
    password = forms.CharField(widget=forms.PasswordInput(attrs={'class': 'form-control'}))
    affiliation = forms.ChoiceField(
        choices=[('', 'Select affiliation')] + list(UserProfile.AFFILIATION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control', 'id': 'id_affiliation'}),
        label='Affiliation / Organization',
    )
    position = forms.ChoiceField(
        choices=[('', 'Select position')] + list(UserProfile.POSITION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control', 'id': 'id_position'}),
        label='Position / Specialization',
    )
    affiliation_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your affiliation'}), label='Affiliation (other)')
    position_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your position'}), label='Position (other)')
    trainer = forms.CharField(
        required=False, max_length=200, label="Who's the trainer",
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': "Name of your trainer", 'maxlength': '200'}),
    )

    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'password']

    def clean_email(self):
        email = self.cleaned_data.get('email')
        if User.objects.filter(email=email).exists():
            raise forms.ValidationError('Email already exists')
        return email

    def clean_middle_initial(self):
        mi = self.cleaned_data.get('middle_initial', '')
        if mi:
            mi = mi.strip()[0].upper()
        return mi

    def clean_first_name(self):
        name = self.cleaned_data.get('first_name', '')
        return name.strip().title() if name else name

    def clean_last_name(self):
        name = self.cleaned_data.get('last_name', '')
        return name.strip().title() if name else name

    def clean_password(self):
        password = self.cleaned_data.get('password')
        if password:
            from django.contrib.auth.password_validation import validate_password
            try:
                validate_password(password, user=None)
            except forms.ValidationError as e:
                raise forms.ValidationError(e.messages)
        return password

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data['email']
        user.username = self.cleaned_data['email']
        user.first_name = self.cleaned_data['first_name']
        user.last_name = self.cleaned_data['last_name']
        user.set_password(self.cleaned_data['password'])

        if commit:
            user.save()
            profile = user.profile
            profile.middle_initial = self.cleaned_data.get('middle_initial', '')
            profile.suffix = self.cleaned_data.get('suffix', '')
            profile.affiliation = _resolve_other(self.cleaned_data.get('affiliation', ''), self.cleaned_data.get('affiliation_other', ''))
            profile.position = _resolve_other(self.cleaned_data.get('position', ''), self.cleaned_data.get('position_other', ''))
            profile.role = 'contributor'
            profile.trainer = (self.cleaned_data.get('trainer') or '').strip()
            profile.status = 'approved'
            profile.approved_by = None
            profile.save()

        return user


class UserProfileForm(OtherChoiceMixin, forms.ModelForm):
    email = forms.EmailField(widget=forms.EmailInput(attrs={'class': 'form-control'}))
    first_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    last_name = forms.CharField(max_length=150, widget=forms.TextInput(attrs={'class': 'form-control'}))
    middle_initial = forms.CharField(max_length=1, required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'maxlength': '1', 'placeholder': 'M.I.', 'style': 'text-transform: uppercase;'}))
    suffix = forms.CharField(max_length=20, required=False, widget=forms.TextInput(attrs={'class': 'form-control'}))
    affiliation = forms.ChoiceField(
        choices=[('', 'Select affiliation')] + list(UserProfile.AFFILIATION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control'}),
        label='Affiliation / Organization',
    )
    position = forms.ChoiceField(
        choices=[('', 'Select position')] + list(UserProfile.POSITION_CHOICES),
        widget=forms.Select(attrs={'class': 'form-control'}),
        label='Position / Specialization',
    )
    affiliation_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your affiliation'}), label='Affiliation (other)')
    position_other = forms.CharField(required=False, widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Specify your position'}), label='Position (other)')
    trainer = forms.CharField(
        required=False, max_length=200, label="Who's the trainer",
        widget=forms.TextInput(attrs={'class': 'form-control', 'placeholder': "Name of your trainer", 'maxlength': '200'}),
    )
    bio = forms.CharField(widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 4}), required=False)
    profile_picture = forms.ImageField(required=False, widget=forms.ClearableFileInput(attrs={'class': 'form-control'}))

    class Meta:
        model = User
        fields = ['email', 'first_name', 'last_name']

    def __init__(self, *args, **kwargs):
        super(UserProfileForm, self).__init__(*args, **kwargs)
        if self.instance and hasattr(self.instance, 'profile'):
            self.fields['bio'].initial = self.instance.profile.bio
            self.fields['middle_initial'].initial = self.instance.profile.middle_initial
            self.fields['suffix'].initial = self.instance.profile.suffix
            affiliation = self.instance.profile.affiliation
            if affiliation in dict(UserProfile.AFFILIATION_CHOICES):
                self.fields['affiliation'].initial = affiliation
            elif affiliation:
                self.fields['affiliation'].initial = 'other'
                self.fields['affiliation_other'].initial = affiliation
            position = self.instance.profile.position
            if position in dict(UserProfile.POSITION_CHOICES):
                self.fields['position'].initial = position
            elif position:
                self.fields['position'].initial = 'other'
                self.fields['position_other'].initial = position
            self.fields['trainer'].initial = self.instance.profile.trainer
            self.fields['profile_picture'].initial = self.instance.profile.profile_picture

    def clean_email(self):
        email = self.cleaned_data.get('email')
        if User.objects.filter(email=email).exclude(id=self.instance.id).exists():
            raise forms.ValidationError('Email already exists')
        return email

    def clean_first_name(self):
        name = self.cleaned_data.get('first_name', '')
        return name.strip().title() if name else name

    def clean_last_name(self):
        name = self.cleaned_data.get('last_name', '')
        return name.strip().title() if name else name

    def clean_middle_initial(self):
        mi = self.cleaned_data.get('middle_initial', '')
        if mi:
            mi = mi.strip()[0].upper()
        return mi

    def save(self, commit=True):
        user = super(UserProfileForm, self).save(commit=False)
        if commit:
            user.save()
            if hasattr(user, 'profile'):
                user.profile.bio = self.cleaned_data.get('bio')
                user.profile.middle_initial = self.cleaned_data.get('middle_initial', '')
                user.profile.suffix = self.cleaned_data.get('suffix', '')
                user.profile.affiliation = _resolve_other(self.cleaned_data.get('affiliation', ''), self.cleaned_data.get('affiliation_other', ''))
                user.profile.position = _resolve_other(self.cleaned_data.get('position', ''), self.cleaned_data.get('position_other', ''))
                if user.profile.role == 'contributor':
                    user.profile.trainer = (self.cleaned_data.get('trainer') or '').strip()
                profile_picture = self.cleaned_data.get('profile_picture')
                if profile_picture:
                    user.profile.profile_picture = profile_picture
                user.profile.save()
        return user


class CustomPasswordChangeForm(PasswordChangeForm):
    def __init__(self, *args, **kwargs):
        super(CustomPasswordChangeForm, self).__init__(*args, **kwargs)
        for field_name, field in self.fields.items():
            field.widget.attrs['class'] = 'form-control'
