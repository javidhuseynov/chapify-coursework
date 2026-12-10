import time

from django.conf import settings
from django.core import signing
from django import forms

from .validators import DocumentValidationError, inspect_uploaded_document

from .models import Document, PrintRequest, PrintSettings
from .page_ranges import PageRangeError, normalise_page_range

from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User


class DocumentUploadForm(forms.ModelForm):
    class Meta:
        model = Document
        fields = ["file"]

    def clean_file(self):
        uploaded_file = self.cleaned_data.get("file")

        try:
            # The page count is read from the PDF itself and used for pricing.
            self.page_count = inspect_uploaded_document(uploaded_file)
        except DocumentValidationError as error:
            raise forms.ValidationError(str(error))

        return uploaded_file


MAX_COPIES = 100


PAGES_ALL = "ALL"
PAGES_CUSTOM = "CUSTOM"


class PrintSettingsForm(forms.ModelForm):
    # The number of pages is not a form field: it is counted from the PDF.
    # The user only chooses WHICH pages to print (all, or a selection).
    page_choice = forms.ChoiceField(
        label="Pages",
        choices=[(PAGES_ALL, "All pages"), (PAGES_CUSTOM, "Only these pages")],
        widget=forms.RadioSelect,
        required=False,
        initial=PAGES_ALL,
    )
    page_range = forms.CharField(
        label="Pages to print",
        required=False,
        max_length=200,
        widget=forms.TextInput(attrs={"placeholder": "e.g. 1-3, 5, 8-10", "autocomplete": "off", "spellcheck": "false"}),
    )
    output = forms.ChoiceField(
        label="What do you need?",
        choices=PrintRequest.OUTPUT_CHOICES,
        widget=forms.RadioSelect,
        initial=PrintRequest.OUTPUT_PRINT,
    )

    def __init__(self, *args, page_count=1, is_scan=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.page_count = page_count
        self.is_scan = is_scan

        if not is_scan:
            # An uploaded PDF already is a digital copy: printing is the only output.
            del self.fields["output"]

    class Meta:
        model = PrintSettings
        fields = ["copies", "color_mode", "paper_format", "duplex_mode"]
        widgets = {
            "copies": forms.NumberInput(attrs={"min": 1, "max": MAX_COPIES, "inputmode": "numeric"}),
            "color_mode": forms.RadioSelect,
            "paper_format": forms.RadioSelect,
            "duplex_mode": forms.RadioSelect,
        }

    def clean_copies(self):
        copies = self.cleaned_data["copies"]

        if copies < 1:
            raise forms.ValidationError("Choose at least 1 copy.")

        if copies > MAX_COPIES:
            raise forms.ValidationError(f"At most {MAX_COPIES} copies per request. For larger runs, ask the desk.")

        return copies

    def clean(self):
        cleaned_data = super().clean()
        text = (cleaned_data.get("page_range") or "").strip()

        if cleaned_data.get("page_choice") != PAGES_CUSTOM:
            text = ""
        elif not text:
            self.add_error("page_range", "Type the pages you want, for example 1-3, 5.")
            return cleaned_data

        try:
            cleaned_data["page_range"], self.selected_pages = normalise_page_range(text, self.page_count)
        except PageRangeError as error:
            self.add_error("page_range", str(error))

        cleaned_data.setdefault("output", PrintRequest.OUTPUT_PRINT)
        return cleaned_data

    @staticmethod
    def initial_for(print_request):
        """Initial values for editing an existing request."""
        settings_ = print_request.settings
        return {
            "copies": settings_.copies,
            "color_mode": settings_.color_mode,
            "paper_format": settings_.paper_format,
            "duplex_mode": settings_.duplex_mode,
            "page_choice": PAGES_CUSTOM if settings_.page_range else PAGES_ALL,
            "page_range": settings_.page_range.replace(",", ", "),
            "output": print_request.output,
        }


class ScanRequestForm(forms.Form):
    printer = forms.ModelChoiceField(
        label="Printer with scanner",
        queryset=None,
        widget=forms.RadioSelect,
        empty_label=None,
        error_messages={"required": "Choose the printer where you will scan."},
    )

    def __init__(self, *args, scanners=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["printer"].queryset = scanners
        self.fields["printer"].label_from_instance = lambda printer: f"{printer.printer_name}, {printer.location}"


REGISTRATION_FORM_SALT = "chapify.registration-form"
BOT_REFUSAL_MESSAGE = "Registration could not be completed. Please wait a moment and submit the form again."


def registration_form_token(started_at=None):
    """Signed timestamp of when the registration form was shown."""
    return signing.dumps(int(time.time() if started_at is None else started_at), salt=REGISTRATION_FORM_SALT)


class RegisterForm(UserCreationForm):
    """Registration with lightweight bot protection (no external CAPTCHA service).

    - Honeypot: the "website" field is hidden from people; simple bots fill
      every field they find.
    - Fill time: a signed timestamp shows when the form was displayed; forms
      submitted faster than REGISTRATION_MIN_FILL_SECONDS (or older than a day,
      or with a forged timestamp) are refused.
    Per-IP rate limiting is applied in the view.
    """

    email = forms.EmailField(required=True)
    website = forms.CharField(
        required=False,
        label="Leave this field empty",
        widget=forms.TextInput(attrs={"autocomplete": "off", "tabindex": "-1"}),
    )
    form_started = forms.CharField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = User
        fields = ["username", "email", "password1", "password2"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.bot_suspected = False

        if not self.is_bound:
            self.initial["form_started"] = registration_form_token()

    def clean(self):
        cleaned_data = super().clean()

        if self.cleaned_data.get("website"):
            self._refuse_bot()

        try:
            started_at = signing.loads(
                self.cleaned_data.get("form_started") or "",
                salt=REGISTRATION_FORM_SALT,
                max_age=settings.REGISTRATION_FORM_MAX_AGE_SECONDS,
            )
        except signing.BadSignature:  # also covers expired timestamps
            self._refuse_bot()

        elapsed = time.time() - started_at

        if elapsed < settings.REGISTRATION_MIN_FILL_SECONDS or elapsed > settings.REGISTRATION_FORM_MAX_AGE_SECONDS:
            self._refuse_bot()

        return cleaned_data

    def _refuse_bot(self):
        self.bot_suspected = True
        raise forms.ValidationError(BOT_REFUSAL_MESSAGE, code="bot")

    def clean_email(self):
        email = self.cleaned_data.get("email")

        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("A user with this email address already exists.")

        return email
