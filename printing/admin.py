from django.contrib import admin

from .models import (
    Organization,
    OrganizationDomain,
    Profile,
    Document,
    PrintSettings,
    PrintRequest,
    PaymentTransaction,
    Printer,
    PrintJob,
    AuditLog,
    ApiToken,
    ScanRequest,
)


class OrganizationDomainInline(admin.TabularInline):
    model = OrganizationDomain
    extra = 1


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "country", "city", "is_active")
    list_filter = ("kind", "country", "is_active")
    search_fields = ("name", "domains__domain")
    inlines = [OrganizationDomainInline]


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "role", "account_status", "organization")
    list_filter = ("role", "account_status", "organization")
    search_fields = ("user__username", "user__email")


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    list_display = ("file_name", "user", "source", "page_count", "file_size", "validation_status", "upload_time")
    list_filter = ("source", "validation_status", "file_type", "upload_time")
    search_fields = ("file_name", "user__username")


@admin.register(PrintSettings)
class PrintSettingsAdmin(admin.ModelAdmin):
    list_display = ("copies", "color_mode", "paper_format", "duplex_mode", "page_range")
    list_filter = ("color_mode", "paper_format", "duplex_mode")


@admin.register(PrintRequest)
class PrintRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "status", "output", "document_pages", "scan_fee", "total_price", "created_at", "updated_at")
    list_filter = ("status", "output", "created_at", "updated_at")
    search_fields = ("user__username", "document__file_name")


@admin.register(PaymentTransaction)
class PaymentTransactionAdmin(admin.ModelAdmin):
    list_display = ("reference", "print_request", "amount", "currency", "payment_status", "payment_date", "gateway_reference")
    list_filter = ("payment_status", "payment_date")
    search_fields = ("reference", "gateway_reference", "print_request__user__username")
    readonly_fields = ("reference",)


@admin.register(Printer)
class PrinterAdmin(admin.ModelAdmin):
    list_display = ("printer_name", "location", "city", "country", "organization", "printer_status")
    list_filter = ("printer_status", "country", "organization")
    search_fields = ("printer_name", "location")


@admin.register(PrintJob)
class PrintJobAdmin(admin.ModelAdmin):
    list_display = ("print_request", "printer", "job_status", "created_at", "started_at", "completed_at", "failure_reason")
    list_filter = ("job_status", "created_at", "completed_at")
    search_fields = ("print_request__user__username", "printer__printer_name")


@admin.register(AuditLog)
class AuditLogAdmin(admin.ModelAdmin):
    list_display = ("event_type", "user", "print_request", "event_timestamp")
    list_filter = ("event_type", "event_timestamp")
    search_fields = ("description", "user__username")

@admin.register(ApiToken)
class ApiTokenAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "key_prefix", "created_at", "expires_at", "last_used_at", "revoked_at")
    list_filter = ("revoked_at",)
    search_fields = ("user__username", "name", "key_prefix")
    # Tokens are created only through the API; only the hash is stored.
    readonly_fields = ("user", "name", "key_prefix", "key_hash", "created_at", "expires_at", "last_used_at")

    def has_add_permission(self, request):
        return False


@admin.register(ScanRequest)
class ScanRequestAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "printer", "status", "document", "created_at", "scanned_at")
    list_filter = ("status", "printer", "created_at")
    search_fields = ("user__username",)
