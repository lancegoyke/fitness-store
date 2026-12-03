from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class MesoConfig(AppConfig):
    name = "store_project.meso"
    verbose_name = _("Meso Program Designer")

    def ready(self):
        # Registers the CoachSubscription post_save receiver (#649).
        # Clears the invite-claim flag on an unrelated login (#670).
        from . import claim_session  # noqa: F401
        from .billing import activation  # noqa: F401
        from .connector.oauth.admin import unregister_library_admin

        # The OAuth library's models must not be editable in /backside/ (#754).
        unregister_library_admin()
