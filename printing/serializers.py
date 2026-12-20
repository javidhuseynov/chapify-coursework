from rest_framework import serializers
from .page_ranges import PageRangeError, normalise_page_range
from .validators import DocumentValidationError, inspect_uploaded_document

from .models import (
    AuditLog,
    Document,
    PaymentTransaction,
    Printer,
    PrintJob,
    PrintRequest,
    PrintSettings,
    ScanRequest,
)


class DocumentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Document
        fields = [
            "id",
            "file_name",
            "file_type",
            "file_size",
            "page_count",
            "source",
            "upload_time",
            "validation_status",
        ]


class PrintSettingsSerializer(serializers.ModelSerializer):
    class Meta:
        model = PrintSettings
        fields = [
            "id",
            "copies",
            "color_mode",
            "paper_format",
            "duplex_mode",
            "page_range",
        ]
        extra_kwargs = {"page_range": {"help_text": 'Pages to print, e.g. "1-3,5"; empty means all pages.'}}


class PrintRequestSerializer(serializers.ModelSerializer):
    document = DocumentSerializer(read_only=True)
    settings = PrintSettingsSerializer(read_only=True)
    digital_copy_available = serializers.SerializerMethodField(
        help_text="True when the digital copy can be downloaded now (paid, file still kept)."
    )

    def get_digital_copy_available(self, obj) -> bool:
        return obj.digital_copy_available

    class Meta:
        model = PrintRequest
        fields = [
            "id",
            "document",
            "settings",
            "status",
            "output",
            "printer",
            "document_pages",
            "scan_fee",
            "total_price",
            "digital_copy_available",
            "remainder_of",
            "created_at",
            "updated_at",
        ]
        extra_kwargs = {
            "remainder_of": {"help_text": "The failed request whose remaining pages this request prints."},
            "document_pages": {"help_text": "Number of selected pages (settings.page_range)."},
            "scan_fee": {"help_text": "Part of total_price paid for scanning (0 for uploaded PDFs)."},
        }


class PaymentTransactionSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentTransaction
        fields = [
            "id",
            "print_request",
            "reference",
            "amount",
            "currency",
            "payment_status",
            "payment_date",
            "gateway_reference",
            "settlement",
            "captured_amount",
            "settled_at",
        ]


class PrinterSerializer(serializers.ModelSerializer):
    organization = serializers.SerializerMethodField(
        help_text="Name of the organisation whose members may use the printer; null for a public printer."
    )

    def get_organization(self, obj) -> str | None:
        return obj.organization.name if obj.organization_id else None

    class Meta:
        model = Printer
        fields = [
            "id",
            "printer_name",
            "location",
            "city",
            "country",
            "organization",
            "printer_status",
        ]


class PrintJobSerializer(serializers.ModelSerializer):
    printer = PrinterSerializer(read_only=True)

    class Meta:
        model = PrintJob
        fields = [
            "id",
            "print_request",
            "printer",
            "job_status",
            "created_at",
            "started_at",
            "completed_at",
            "failure_reason",
            "pages_printed",
        ]


class AuditLogSerializer(serializers.ModelSerializer):
    username = serializers.SerializerMethodField()

    def get_username(self, obj) -> str | None:
        return obj.user.username if obj.user_id else None

    class Meta:
        model = AuditLog
        fields = [
            "id",
            "username",
            "print_request",
            "event_type",
            "event_timestamp",
            "description",
        ]

class CreatePrintRequestSerializer(serializers.Serializer):
    """The page count is read from the PDF; any client-sent value is ignored.

    Either ``file`` (upload a PDF) or ``document`` (a scanned document of the
    user that has no request yet) is required.
    """

    file = serializers.FileField(required=False, help_text="The PDF to print.")
    document = serializers.IntegerField(
        required=False, min_value=1, help_text="Instead of a file: id of your scanned document (see scans)."
    )
    copies = serializers.IntegerField(min_value=1, max_value=100)
    color_mode = serializers.ChoiceField(choices=PrintSettings.COLOR_CHOICES)
    paper_format = serializers.ChoiceField(choices=PrintSettings.PAPER_CHOICES)
    duplex_mode = serializers.ChoiceField(choices=PrintSettings.DUPLEX_CHOICES)
    page_range = serializers.CharField(
        required=False, allow_blank=True, max_length=200, default="",
        help_text='Pages to print, e.g. "1-3, 5". Empty or omitted: all pages.',
    )
    output = serializers.ChoiceField(
        choices=PrintRequest.OUTPUT_CHOICES, required=False, default=PrintRequest.OUTPUT_PRINT,
        help_text="DIGITAL and PRINT_AND_DIGITAL are only possible for scanned documents.",
    )
    printer = serializers.IntegerField(
        required=False, min_value=1,
        help_text=(
            "Id of the printer for the printed copies (see GET /api/printers/). Omitted: any printer "
            "you may use (for a scan: the printer that scanned it)."
        ),
    )

    page_count = None

    def validate_file(self, uploaded_file):
        try:
            self.page_count = inspect_uploaded_document(uploaded_file)
        except DocumentValidationError as error:
            raise serializers.ValidationError(str(error))

        return uploaded_file

    def validate(self, data):
        if bool(data.get("file")) == bool(data.get("document")):
            raise serializers.ValidationError("Send either a PDF file or the id of a scanned document.")

        if data.get("file"):
            if data.get("output", PrintRequest.OUTPUT_PRINT) != PrintRequest.OUTPUT_PRINT:
                raise serializers.ValidationError(
                    {"output": "A digital copy is offered only for scanned paper documents."}
                )
            # Check the selection before the file is stored.
            try:
                normalise_page_range(data.get("page_range", ""), self.page_count)
            except PageRangeError as error:
                raise serializers.ValidationError({"page_range": str(error)})

        return data

class ScanRequestSerializer(serializers.ModelSerializer):
    printer = PrinterSerializer(read_only=True)
    document = DocumentSerializer(read_only=True)

    class Meta:
        model = ScanRequest
        fields = ["id", "status", "printer", "document", "created_at", "scanned_at"]


class CreateScanRequestSerializer(serializers.Serializer):
    printer = serializers.IntegerField(min_value=1, help_text="Id of a printer from GET /api/scanners/.")


class CreatePrintRequestResponseSerializer(serializers.Serializer):
    message = serializers.CharField()
    print_request = PrintRequestSerializer()


class PaymentStartSerializer(serializers.Serializer):
    payment_reference = serializers.UUIDField(help_text="Chapify's reference of this payment attempt.")
    amount = serializers.DecimalField(max_digits=8, decimal_places=2)
    currency = serializers.CharField()
    payment_status = serializers.CharField()
    checkout_url = serializers.URLField(help_text="Open this page so the payer can pay at the payment gateway.")


class AdminSummarySerializer(serializers.Serializer):
    total_requests = serializers.IntegerField()
    confirmed_payments = serializers.IntegerField()
    rejected_payments = serializers.IntegerField()
    queued_jobs = serializers.IntegerField()
    completed_jobs = serializers.IntegerField()
    failed_jobs = serializers.IntegerField()


class ErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()


class ConflictSerializer(serializers.Serializer):
    detail = serializers.CharField()
    current_status = serializers.CharField(required=False)
