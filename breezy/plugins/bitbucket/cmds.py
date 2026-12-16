# Copyright (C) 2026 Breezy Developers
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA

"""Bitbucket command implementations."""

from ...commands import Command
from ...option import Option
from ...trace import note


class cmd_bb_login(Command):
    """Log into Bitbucket Cloud.

    This command takes the email address of an Atlassian account and asks
    for an API token of that account. API tokens can be created in the
    Atlassian account settings, with scopes to read the account, to read,
    write and delete repositories and to read and write pull requests.

    :Examples:

      Log into Bitbucket (prompts for an API token):

         brz bb-login user@example.com
    """

    __doc__ = """Log into Bitbucket Cloud.

    This command takes the email address of an Atlassian account and asks
    for an API token of that account. API tokens can be created in the
    Atlassian account settings, with scopes to read the account, to read,
    write and delete repositories and to read and write pull requests.

    :Examples:

      Log into Bitbucket (prompts for an API token):

         brz bb-login user@example.com
    """

    takes_args = ["email"]

    takes_options = [
        Option("no-check", "Don't check that the token is valid."),
    ]

    def run(self, email, no_check=False):
        """Execute the bb-login command."""
        from breezy import ui

        from .forge import Bitbucket, store_bitbucket_token

        note(
            "Please visit %s to create an API token.",
            "https://id.atlassian.com/manage-profile/security/api-tokens",
        )
        api_token = ui.ui_factory.get_password("API token")
        if not no_check:
            Bitbucket.from_credentials(email, api_token).get_current_user()
        store_bitbucket_token(email=email, api_token=api_token)
