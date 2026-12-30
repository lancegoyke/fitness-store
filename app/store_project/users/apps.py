from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class UsersConfig(AppConfig):
    name = "store_project.users"
    verbose_name = _("Users")

    def ready(self):
        try:
            import store_project.users.signals  # noqa F401
        except ImportError:
            pass

        from store_project.users import account_admins
        from store_project.users import google_link
        from store_project.users import task_guard

        account_admins.install()
        google_link.install()
        task_guard.install()
