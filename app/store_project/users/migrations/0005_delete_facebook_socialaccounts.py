"""Drop SocialAccount rows left behind by the removed Facebook provider.

With ``allauth.socialaccount.providers.facebook`` uninstalled, a leftover
``SocialAccount(provider="facebook")`` shows as a blank entry on the
connections page, and removing it there raises ``SocialApp.DoesNotExist``
(a 500). The user, their EmailAddress rows and any Google link are kept: a
former Facebook-only user gets back in through a password reset.
"""

from django.db import migrations


def delete_facebook_social_accounts(apps, schema_editor):
    SocialAccount = apps.get_model("socialaccount", "SocialAccount")
    # Cascades to their SocialToken rows (none are stored: STORE_TOKENS=False).
    SocialAccount.objects.filter(provider="facebook").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0004_populate_empty_usernames"),
        ("socialaccount", "0006_alter_socialaccount_extra_data"),
    ]

    operations = [
        # The Facebook link can't be restored, and nothing needs it back.
        migrations.RunPython(
            delete_facebook_social_accounts, migrations.RunPython.noop
        ),
    ]
