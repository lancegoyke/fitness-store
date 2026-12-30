from django.contrib import admin
from django.contrib.auth import admin as auth_admin
from django.contrib.auth import get_user_model
from django.db.models import BooleanField
from django.db.models import ExpressionWrapper
from django.utils.translation import gettext_lazy as _

from store_project.meso.admin import CascadeLockDeleteMixin
from store_project.meso.sandbox import demo_account_q
from store_project.users.account_admins import SuperuserOnlyMixin
from store_project.users.forms import UserChangeForm
from store_project.users.forms import UserCreationForm

User = get_user_model()


class DemoAccountFilter(admin.SimpleListFilter):
    """Leaves the public demo's throwaway accounts out unless asked for."""

    title = _("demo accounts")
    parameter_name = "demo"

    def lookups(self, request, model_admin):
        return [("all", _("Show")), ("only", _("Only demo accounts"))]

    def choices(self, changelist):
        hidden, *rest = super().choices(changelist)
        yield {**hidden, "display": _("Hide")}
        yield from rest

    def queryset(self, request, queryset):
        if self.value() not in ("all", "only"):
            return queryset.exclude(demo_account_q())
        if self.value() == "only":
            queryset = queryset.filter(demo_account_q())
        return queryset.annotate(
            is_demo_account=ExpressionWrapper(
                demo_account_q(), output_field=BooleanField()
            )
        )


@admin.register(User)
class UserAdmin(SuperuserOnlyMixin, CascadeLockDeleteMixin, auth_admin.UserAdmin):
    cascade_lock_helper = "lock_cascade_parents"
    lock_delete_coach_mutexes = True
    form = UserChangeForm
    add_form = UserCreationForm
    readonly_fields = ("stripe_customer_id",)
    fieldsets = (
        (
            _("Personal info"),
            {
                "fields": (
                    "email",
                    "name",
                    "password",
                    "stripe_customer_id",
                )
            },
        ),
        (
            _("Permissions"),
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        (_("Important dates"), {"fields": ("last_login", "date_joined")}),
    )
    add_fieldsets = (
        (
            _("User Info"),
            {
                "classes": ("wide",),
                "fields": (
                    "username",
                    "email",
                    "password1",
                    "password2",
                    "is_staff",
                    "is_superuser",
                    "is_active",
                ),
            },
        ),
    )
    ordering = ("date_joined",)
    list_display = [
        "email",
        "date_joined",
        "is_superuser",
        "demo",
    ]
    list_filter = (DemoAccountFilter, *auth_admin.UserAdmin.list_filter)
    search_fields = ["email", "name"]

    @admin.display(description=_("Demo"))
    def demo(self, obj):
        return _("Demo account") if getattr(obj, "is_demo_account", False) else ""
