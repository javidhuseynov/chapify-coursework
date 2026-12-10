import time

from django.conf import settings
from django.core import signing
from django import forms

from .validators import DocumentValidationError, inspect_uploaded_document

from .models import COUNTRY_CHOICES, Document, Organization, PrintRequest, PrintSettings, Printer
from .organizations import grouped_printer_choices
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
    printer = forms.TypedChoiceField(
        label="Printer",
        coerce=int,
        required=False,
        empty_value=None,
        help_text="Where you will collect the printed copies.",
    )

    def __init__(self, *args, page_count=1, is_scan=False, printers=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.page_count = page_count
        self.is_scan = is_scan
        self.printers = {printer.pk: printer for printer in (printers if printers is not None else [])}
        self.fields["printer"].choices = [("", "Choose a printer")] + grouped_printer_choices(self.printers.values())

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

        if cleaned_data.get("output") == PrintRequest.OUTPUT_DIGITAL:
            cleaned_data["printer"] = None
        elif cleaned_data.get("printer") is None:
            if not self.printers:
                self.add_error("printer", "No printer is available to you right now.")
            elif "printer" not in self.errors:
                self.add_error("printer", "Choose the printer where you will collect the copies.")
        else:
            cleaned_data["printer"] = self.printers[cleaned_data["printer"]]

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
            "printer": print_request.printer_id,
        }


class ScanRequestForm(forms.Form):
    printer = forms.TypedChoiceField(
        label="Printer with scanner",
        coerce=int,
        error_messages={"required": "Choose the printer where you will scan."},
    )

    def __init__(self, *args, scanners=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.scanners = {printer.pk: printer for printer in scanners}
        self.fields["printer"].choices = [("", "Choose a printer")] + grouped_printer_choices(self.scanners.values())

    def clean_printer(self):
        return self.scanners[self.cleaned_data["printer"]]


class OrganizationForm(forms.Form):
    name = forms.CharField(max_length=150)
    kind = forms.ChoiceField(label="Type", choices=Organization.KIND_CHOICES)
    country = forms.ChoiceField(choices=COUNTRY_CHOICES)
    city = forms.CharField(max_length=100, required=False)
    domains = forms.CharField(
        label="Email domains",
        max_length=1000,
        help_text="Separated by commas, e.g. vu.lt, stud.vu.lt. Subdomains are included.",
        widget=forms.TextInput(attrs={"placeholder": "vu.lt, stud.vu.lt", "autocomplete": "off", "spellcheck": "false"}),
    )


class AddPrinterForm(forms.Form):
    printer_name = forms.CharField(label="Name", max_length=100)
    location = forms.CharField(label="Venue and address", max_length=150)
    country = forms.ChoiceField(choices=COUNTRY_CHOICES)
    city = forms.CharField(max_length=100)
    organization = forms.ModelChoiceField(
        label="Who can use it",
        queryset=Organization.objects.all(),
        required=False,
        empty_label="Everyone (public printer)",
    )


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
