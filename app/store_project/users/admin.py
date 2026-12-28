from django.contrib import admin
from django.contrib.auth import admin as auth_admin
from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _

from store_project.meso.admin import CascadeLockDeleteMixin
from store_project.users.account_admins import SuperuserOnlyMixin
from store_project.users.forms import UserChangeForm
from store_project.users.forms import UserCreationForm

User = get_user_model()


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
    ]
    search_fields = ["email", "name"]
