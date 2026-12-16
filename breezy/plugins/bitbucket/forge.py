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

"""Support for Bitbucket Cloud."""

import base64
import json
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

from dromedary import errors as transport_errors

from ... import branch as _mod_branch
from ... import controldir, errors, urlutils
from ...forge import (
    MERGE_METHOD_MERGE,
    MERGE_METHOD_REBASE,
    MERGE_METHOD_SQUASH,
    AutoMergeUnsupported,
    Forge,
    ForgeLoginRequired,
    LabelsUnsupported,
    MergeProposal,
    MergeProposalBuilder,
    NoSuchProject,
    PrerequisiteBranchUnsupported,
    ReopenFailed,
    UnsupportedForge,
    determine_title,
)
from ...git.urls import git_url_to_bzr_url
from ...transport import get_transport

BITBUCKET_HOST = "bitbucket.org"
# Bitbucket serves git over SSH on its own host name.
BITBUCKET_HOSTS = (BITBUCKET_HOST, "ssh.bitbucket.org")
WEB_BITBUCKET_URL = "https://bitbucket.org/"
API_BITBUCKET_URL = "https://api.bitbucket.org/2.0/"
DEFAULT_PAGE_SIZE = 50
DEFAULT_PREFERRED_SCHEMES = ["ssh", "http"]
SCHEME_MAP = {
    "git+ssh": "ssh",
    "ssh": "ssh",
    "http": "https",
    "https": "https",
}
STATES = {
    "open": ["OPEN"],
    "merged": ["MERGED"],
    "closed": ["DECLINED", "SUPERSEDED"],
    "all": ["OPEN", "MERGED", "DECLINED", "SUPERSEDED"],
}


def parse_timestring(ts):
    """Parse a Bitbucket ISO 8601 timestamp into a naive UTC datetime.

    Bitbucket returns timestamps such as
    ``2026-12-02T09:18:44.665798+00:00``.
    """
    return datetime.fromisoformat(ts).astimezone(timezone.utc).replace(tzinfo=None)


class NotBitbucketUrl(errors.BzrError):
    """Raised when a URL is not recognized as a Bitbucket URL."""

    _fmt = "Not a Bitbucket URL: %(url)s"

    def __init__(self, url):
        """Initialize with the offending URL."""
        errors.BzrError.__init__(self)
        self.url = url


class NotMergeRequestUrl(errors.BzrError):
    """Raised when a URL is not recognized as a Bitbucket pull request URL."""

    _fmt = "Not a merge proposal URL: %(url)s"

    def __init__(self, url):
        """Initialize with the offending URL."""
        errors.BzrError.__init__(self)
        self.url = url


class BitbucketLoginMissing(ForgeLoginRequired):
    """Raised when authentication is required but no credentials are available."""

    _fmt = "Please log into Bitbucket at %(forge)s with 'brz bb-login'"


class NoDefaultWorkspace(errors.BzrError):
    """Raised when it is not clear which workspace to fork into."""

    _fmt = (
        "Please set fork-namespace to the Bitbucket workspace to fork into, "
        "one of: %(workspaces)s"
    )

    def __init__(self, workspaces):
        """Initialize with the user's workspaces."""
        errors.BzrError.__init__(self)
        self.workspaces = ", ".join(workspaces) or "none"


class ForkCreationTimeout(errors.BzrError):
    """Raised when a new fork does not appear in time."""

    _fmt = "Timeout (%(timeout)ds) while waiting for fork %(project)s to be created."

    def __init__(self, project, timeout):
        """Initialize with the fork's path and the timeout in seconds."""
        errors.BzrError.__init__(self)
        self.project = project
        self.timeout = timeout


def store_bitbucket_token(email, api_token):
    """Store a Bitbucket API token in the authentication configuration."""
    from ...config import AuthenticationConfig

    auth_config = AuthenticationConfig()
    auth_config._set_option("bitbucket", "url", WEB_BITBUCKET_URL)
    auth_config._set_option("bitbucket", "forge", "bitbucket")
    auth_config._set_option("bitbucket", "scheme", "https")
    auth_config._set_option("bitbucket", "host", BITBUCKET_HOST)
    auth_config._set_option("bitbucket", "email", email)
    auth_config._set_option("bitbucket", "private_token", api_token)


def get_credentials():
    """Find the stored Bitbucket credentials, or None if there are none.

    Returns a mapping with at least an ``email`` and a ``private_token`` key.
    """
    from ...config import AuthenticationConfig

    auth_config = AuthenticationConfig()
    for _name, creds in auth_config._get_config().iteritems():
        if (
            creds.get("forge") == "bitbucket"
            and "email" in creds
            and "private_token" in creds
        ):
            return creds
    return None


def _parse_path(url):
    (scheme, _user, _password, host, _port, path) = urlutils.parse_url(url)
    if scheme not in ("git+ssh", "https", "http"):
        raise NotBitbucketUrl(url)
    if host is None or host.lower() not in BITBUCKET_HOSTS:
        raise NotBitbucketUrl(url)
    return path.strip("/")


def parse_bitbucket_url(url):
    """Parse a Bitbucket repository URL into ``workspace/repo``.

    Raises:
        NotBitbucketUrl: If the URL is not on Bitbucket.
    """
    path = _parse_path(url)
    if path.endswith(".git"):
        path = path[:-4]
    if len(path.split("/")) != 2:
        raise NotBitbucketUrl(url)
    return path


def parse_bitbucket_branch_url(branch):
    """Parse a branch into (workspace/repo, branch_name)."""
    url = urlutils.strip_segment_parameters(branch.user_url)
    return parse_bitbucket_url(url), branch.name


def parse_bitbucket_merge_request_url(url):
    """Parse a Bitbucket pull request URL into (workspace/repo, pr_id).

    Bitbucket pull request URLs are of the form
    ``https://bitbucket.org/workspace/repo/pull-requests/123``.

    Raises:
        NotBitbucketUrl: If the URL is not on Bitbucket.
        NotMergeRequestUrl: If the URL is not a pull request URL.
    """
    parts = _parse_path(url).split("/")
    if len(parts) != 4 or parts[2] != "pull-requests" or not parts[3].isdigit():
        raise NotMergeRequestUrl(url)
    return f"{parts[0]}/{parts[1]}", int(parts[3])


def _unexpected_status(url, response):
    raise transport_errors.UnexpectedHttpStatus(
        url,
        response.status,
        response.data.decode("utf-8", "replace"),
        headers=response.getheaders(),
    )


def _repo_url(repo, scheme):
    """Return the git URL of a repository for "ssh" or "https"."""
    if scheme == "https":
        # The clone links may carry the user name; the web link does not.
        return repo["links"]["html"]["href"] + ".git"
    for link in repo["links"]["clone"]:
        if link["name"] == scheme:
            return link["href"]
    raise KeyError(scheme)


class BitbucketMergeProposal(MergeProposal):
    """A Bitbucket pull request, exposed through the MergeProposal interface."""

    def __init__(self, bitbucket, pr):
        """Wrap a Bitbucket pull request dict."""
        self.bitbucket = bitbucket
        self._pr = pr

    def __repr__(self):
        """Return a string representation including the web URL."""
        return f"<{type(self).__name__} at {self.url!r}>"

    @property
    def url(self):
        """The web URL of the pull request."""
        return self._pr["links"]["html"]["href"]

    def get_web_url(self):
        """Return the web URL for viewing this pull request."""
        return self.url

    @property
    def _path(self):
        return f"repositories/{self.get_target_project()}/pullrequests/{self._pr['id']}"

    def _update(self, data):
        # Bitbucket wants the title in every update.
        data = {"title": self._pr["title"], **data}
        self._pr = self.bitbucket._api_json_request("PUT", self._path, data)

    def get_description(self):
        """Return the description of the pull request."""
        return self._pr["description"]

    def set_description(self, description):
        """Set the description of the pull request."""
        self._update({"description": description})

    def get_commit_message(self):
        """Return the merge commit message (not stored by Bitbucket)."""
        return None

    def set_commit_message(self, commit_message):
        """Raise, as Bitbucket does not store a commit message."""
        raise errors.UnsupportedOperation(self.set_commit_message, self)

    def get_title(self):
        """Return the title of the pull request."""
        return self._pr["title"]

    def set_title(self, title):
        """Set the title of the pull request."""
        self._update({"title": title})

    def _branch_from_part(self, part, *, preferred_schemes=None):
        repo = part["repository"]
        if repo is None:
            return None
        if preferred_schemes is None:
            preferred_schemes = DEFAULT_PREFERRED_SCHEMES
        for scheme in preferred_schemes:
            if scheme in SCHEME_MAP:
                if SCHEME_MAP[scheme] == "ssh":
                    # Only the full repository has the SSH clone link.
                    repo = self.bitbucket._get_repo(repo["full_name"])
                return git_url_to_bzr_url(
                    _repo_url(repo, SCHEME_MAP[scheme]),
                    branch=part["branch"]["name"],
                )
        raise KeyError

    def get_source_branch_url(self, *, preferred_schemes=None):
        """Return the URL of the source branch."""
        return self._branch_from_part(
            self._pr["source"], preferred_schemes=preferred_schemes
        )

    def get_source_revision(self):
        """Return the revision id of the source branch head, or None."""
        from ...git.mapping import default_mapping

        repo = self._pr["source"]["repository"]
        commit = self._pr["source"].get("commit")
        if repo is None or not commit:
            return None
        # Pull requests only carry an abbreviated commit hash.
        sha = self.bitbucket._api_json_request(
            "GET", f"repositories/{repo['full_name']}/commit/{commit['hash']}"
        )["hash"]
        return default_mapping.revision_id_foreign_to_bzr(sha.encode("ascii"))

    def get_target_branch_url(self, *, preferred_schemes=None):
        """Return the URL of the target branch."""
        return self._branch_from_part(
            self._pr["destination"], preferred_schemes=preferred_schemes
        )

    def set_target_branch_name(self, name):
        """Set the target branch of the pull request."""
        self._update({"destination": {"branch": {"name": name}}})

    def get_source_project(self):
        """Return the source repository name, or None if it was deleted."""
        repo = self._pr["source"]["repository"]
        return repo["full_name"] if repo else None

    def get_target_project(self):
        """Return the target repository name."""
        return self._pr["destination"]["repository"]["full_name"]

    def is_merged(self):
        """Return whether the pull request has been merged."""
        return self._pr["state"] == "MERGED"

    def is_closed(self):
        """Return whether the pull request was declined or superseded."""
        return self._pr["state"] in ("DECLINED", "SUPERSEDED")

    def is_work_in_progress(self):
        """Return whether the pull request is a draft."""
        return bool(self._pr.get("draft"))

    def reopen(self):
        """Raise, as Bitbucket cannot reopen a declined pull request."""
        raise ReopenFailed("Bitbucket cannot reopen a declined pull request")

    def close(self):
        """Decline the pull request."""
        self._pr = self.bitbucket._api_json_request("POST", self._path + "/decline")

    _MERGE_STRATEGIES = {
        MERGE_METHOD_MERGE: "merge_commit",
        MERGE_METHOD_REBASE: "rebase_fast_forward",
        MERGE_METHOD_SQUASH: "squash",
    }

    def merge(
        self,
        commit_message=None,
        auto=False,
        method=None,
        remove_source_branch=False,
    ):
        """Merge the pull request."""
        if auto:
            raise AutoMergeUnsupported(self.bitbucket)
        if method is not None and method not in self._MERGE_STRATEGIES:
            raise ValueError("unknown merge method %r" % method)
        data = {"close_source_branch": remove_source_branch}
        if commit_message is not None:
            data["message"] = commit_message
        if method is not None:
            data["merge_strategy"] = self._MERGE_STRATEGIES[method]
        url = self.bitbucket._api_url(self._path + "/merge")
        response = self.bitbucket._request("POST", url, data)
        # 202 means Bitbucket goes on merging in the background.
        if response.status not in (200, 202):
            _unexpected_status(url, response)
        self._pr = self.bitbucket._api_json_request("GET", self._path)

    def get_author(self):
        """Return the UUID of who opened the pull request."""
        return self._pr["author"]["uuid"]

    def get_merged_by(self):
        """Return the UUID of who merged the pull request, or None."""
        if not self.is_merged() or self._pr.get("closed_by") is None:
            return None
        return self._pr["closed_by"]["uuid"]

    def get_created_at(self):
        """Return when the pull request was created."""
        return parse_timestring(self._pr["created_on"])

    def get_updated_at(self):
        """Return when the pull request was last updated."""
        return parse_timestring(self._pr["updated_on"])

    def post_comment(self, body):
        """Post a comment on the pull request."""
        self.bitbucket._api_json_request(
            "POST", self._path + "/comments", {"content": {"raw": body}}
        )


class Bitbucket(Forge):
    """Bitbucket Cloud forge implementation."""

    supports_merge_proposal_labels = False
    supports_merge_proposal_title = True
    supports_merge_proposal_commit_message = False
    supports_allow_collaboration = False
    merge_proposal_description_format = "markdown"

    base_url = WEB_BITBUCKET_URL
    base_hostname = BITBUCKET_HOST

    def __repr__(self):
        """Return a string representation."""
        return "Bitbucket()"

    def __init__(self, transport, email, api_token):
        """Initialize with an API transport, account email and API token."""
        self.transport = transport
        basic = base64.b64encode(f"{email}:{api_token}".encode()).decode("ascii")
        self.headers = {"Authorization": f"Basic {basic}"}
        self._current_user = None

    @classmethod
    def from_credentials(cls, email, api_token, possible_transports=None):
        """Create an instance for the Bitbucket Cloud API."""
        transport = get_transport(
            API_BITBUCKET_URL, possible_transports=possible_transports
        )
        return cls(transport, email, api_token)

    def _request(self, method, url, data=None):
        headers = dict(self.headers)
        body = None
        if data is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(data).encode("utf-8")
        response = self.transport.request(
            method, url, headers=headers, body=body, retries=3
        )
        if response.status == 401:
            raise BitbucketLoginMissing(self.base_url)
        if response.status == 403:
            raise transport_errors.PermissionDenied(url, response.text)
        return response

    def _api_url(self, path):
        return urlutils.join(self.transport.base, path)

    def _api_json_request(self, method, path, data=None):
        url = self._api_url(path)
        response = self._request(method, url, data)
        if response.status not in (200, 201):
            _unexpected_status(url, response)
        return json.loads(response.data)

    def _get_repo(self, full_name):
        """Get repository metadata for a ``workspace/repo`` path.

        Raises:
            NoSuchProject: If the repository does not exist.
        """
        url = self._api_url(f"repositories/{full_name}")
        response = self._request("GET", url)
        if response.status == 404:
            raise NoSuchProject(full_name)
        if response.status != 200:
            _unexpected_status(url, response)
        return json.loads(response.data)

    def _list_paged(self, path, parameters=None):
        parameters = dict(parameters or {}, pagelen=str(DEFAULT_PAGE_SIZE))
        url = self._api_url(f"{path}?{urlencode(parameters, doseq=True)}")
        while url:
            response = self._request("GET", url)
            if response.status != 200:
                _unexpected_status(url, response)
            page = json.loads(response.data)
            yield from page["values"]
            url = page.get("next")

    def fork_repo(self, full_name, owner, name, timeout=300, interval=5):
        """Fork a repository into a workspace, returning the new fork.

        A new fork can take a minute or two to be ready, so this waits
        until it is.
        """
        fork = self._api_json_request(
            "POST",
            f"repositories/{full_name}/forks",
            {"name": name, "workspace": {"slug": owner}},
        )
        deadline = time.monotonic() + timeout
        while True:
            try:
                return self._get_repo(fork["full_name"])
            except (NoSuchProject, transport_errors.PermissionDenied) as e:
                # Until then Bitbucket answers 404, or 403 "Repository
                # currently not available".
                if time.monotonic() >= deadline:
                    raise ForkCreationTimeout(fork["full_name"], timeout) from e
                time.sleep(interval)

    def get_current_user(self):
        """Return the user name of the authenticated user."""
        if self._current_user is None:
            self._current_user = self._api_json_request("GET", "user")
        return self._current_user["username"]

    def _iter_workspaces(self):
        for membership in self._list_paged("user/workspaces"):
            yield membership["workspace"]["slug"]

    def _get_default_workspace(self, base_branch):
        workspace = base_branch.get_config_stack().get("fork-namespace")
        if workspace is not None:
            return workspace
        workspaces = list(self._iter_workspaces())
        if len(workspaces) != 1:
            raise NoDefaultWorkspace(workspaces)
        return workspaces[0]

    def _iter_forks(self, workspace):
        return self._list_paged(f"repositories/{workspace}", {"q": "parent.uuid!=null"})

    def get_user_url(self, username):
        """Return the web URL for a user's profile page."""
        return urlutils.join(self.base_url, urlutils.quote(username))

    def hosts(self, branch):
        """Return whether Bitbucket hosts the given branch."""
        try:
            parse_bitbucket_branch_url(branch)
        except NotBitbucketUrl:
            return False
        return True

    def get_push_url(self, branch):
        """Return the SSH push URL for a branch."""
        (full_name, branch_name) = parse_bitbucket_branch_url(branch)
        repo = self._get_repo(full_name)
        return git_url_to_bzr_url(_repo_url(repo, "ssh"), branch=branch_name)

    def get_web_url(self, branch):
        """Return the web URL for viewing a branch."""
        (full_name, branch_name) = parse_bitbucket_branch_url(branch)
        repo = self._get_repo(full_name)
        if branch_name:
            return repo["links"]["html"]["href"] + "/src/" + branch_name
        return repo["links"]["html"]["href"]

    def publish_derived(
        self,
        local_branch,
        base_branch,
        name,
        project=None,
        owner=None,
        revision_id=None,
        overwrite=False,
        allow_lossy=True,
        tag_selector=None,
    ):
        """Push ``local_branch`` to a fork of ``base_branch``, forking if needed."""
        if tag_selector is None:

            def tag_selector(t):
                return False

        (base_full_name, _base_branch_name) = parse_bitbucket_branch_url(base_branch)
        base_repo = self._get_repo(base_full_name)
        if owner is None:
            owner = self._get_default_workspace(base_branch)
        if project is None:
            project = base_repo["slug"]
        try:
            target_repo = self._get_repo(f"{owner}/{project}")
        except NoSuchProject:
            target_repo = self.fork_repo(base_full_name, owner, project)
        remote_repo_url = git_url_to_bzr_url(_repo_url(target_repo, "ssh"))
        remote_dir = controldir.ControlDir.open(remote_repo_url)
        try:
            push_result = remote_dir.push_branch(
                local_branch,
                revision_id=revision_id,
                overwrite=overwrite,
                name=name,
                tag_selector=tag_selector,
            )
        except errors.NoRoundtrippingSupport:
            if not allow_lossy:
                raise
            push_result = remote_dir.push_branch(
                local_branch,
                revision_id=revision_id,
                overwrite=overwrite,
                name=name,
                lossy=True,
                tag_selector=tag_selector,
            )
        public_url = git_url_to_bzr_url(_repo_url(target_repo, "https"), branch=name)
        return push_result.target_branch, public_url

    def get_derived_branch(
        self, base_branch, name, project=None, owner=None, preferred_schemes=None
    ):
        """Open a derived branch from an existing fork."""
        (base_full_name, _base_branch_name) = parse_bitbucket_branch_url(base_branch)
        base_repo = self._get_repo(base_full_name)
        if owner is None:
            owner = self._get_default_workspace(base_branch)
        if project is None:
            project = base_repo["slug"]
        try:
            target_repo = self._get_repo(f"{owner}/{project}")
        except NoSuchProject as e:
            raise errors.NotBranchError(f"{self.base_url}{owner}/{project}") from e
        if preferred_schemes is None:
            preferred_schemes = ["git+ssh"]
        for scheme in preferred_schemes:
            if scheme in SCHEME_MAP:
                url = _repo_url(target_repo, SCHEME_MAP[scheme])
                break
        else:
            raise AssertionError
        return _mod_branch.Branch.open(
            git_url_to_bzr_url(url, branch=name),
            possible_transports=[base_branch.user_transport],
        )

    def get_proposer(self, source_branch, target_branch):
        """Return a builder for creating a pull request between two branches."""
        return BitbucketMergeProposalBuilder(self, source_branch, target_branch)

    def iter_proposals(self, source_branch, target_branch, status="open"):
        """Iterate over pull requests between two branches with the given status."""
        (source_full_name, source_branch_name) = parse_bitbucket_branch_url(
            source_branch
        )
        (target_full_name, target_branch_name) = parse_bitbucket_branch_url(
            target_branch
        )
        # Bitbucket ignores the state parameter when there is a query.
        states = " OR ".join(f'state="{state}"' for state in STATES[status])
        query = (
            f"({states})"
            f' AND source.repository.full_name="{source_full_name}"'
            f' AND source.branch.name="{source_branch_name}"'
            f' AND destination.branch.name="{target_branch_name}"'
        )
        for pr in self._list_paged(
            f"repositories/{target_full_name}/pullrequests", {"q": query}
        ):
            yield BitbucketMergeProposal(self, pr)

    def iter_my_proposals(self, status="open", author=None):
        """Iterate over pull requests opened by a user.

        Bitbucket only lists a user's pull requests per workspace, so this
        looks in the current user's workspaces and in the workspaces their
        forks were made from.
        """
        if author is None:
            self.get_current_user()
            author = self._current_user["uuid"]
        workspaces = set()
        for workspace in self._iter_workspaces():
            workspaces.add(workspace)
            for repo in self._iter_forks(workspace):
                workspaces.add(repo["parent"]["full_name"].split("/")[0])
        for workspace in sorted(workspaces):
            for pr in self._list_paged(
                f"workspaces/{workspace}/pullrequests/{urlutils.quote(author)}",
                {"state": STATES[status]},
            ):
                yield BitbucketMergeProposal(self, pr)

    def iter_my_forks(self, owner=None):
        """Iterate over the repositories in workspaces that are forks.

        Args:
            owner: The workspace. If None, uses all of the current user's.

        Yields:
            Full repository names (workspace/repo) of the forks.
        """
        workspaces = [owner] if owner else self._iter_workspaces()
        for workspace in workspaces:
            for repo in self._iter_forks(workspace):
                yield repo["full_name"]

    def get_proposal_by_url(self, url):
        """Return the pull request identified by a Bitbucket pull request URL."""
        try:
            (full_name, pr_id) = parse_bitbucket_merge_request_url(url)
        except NotBitbucketUrl as e:
            raise UnsupportedForge(url) from e
        return BitbucketMergeProposal(
            self,
            self._api_json_request(
                "GET", f"repositories/{full_name}/pullrequests/{pr_id}"
            ),
        )

    def delete_project(self, project):
        """Delete a repository.

        Args:
            project: The repository name, as ``workspace/repo``.

        Raises:
            NoSuchProject: If the repository does not exist.
        """
        url = self._api_url(f"repositories/{project}")
        response = self._request("DELETE", url)
        if response.status == 404:
            raise NoSuchProject(project)
        if response.status != 204:
            _unexpected_status(url, response)

    @classmethod
    def probe_from_url(cls, url, possible_transports=None):
        """Create a Bitbucket instance for a Bitbucket URL.

        Raises:
            BitbucketLoginMissing: If no credentials are stored.
        """
        try:
            _parse_path(url)
        except NotBitbucketUrl as e:
            raise UnsupportedForge(url) from e
        credentials = get_credentials()
        if credentials is None:
            raise BitbucketLoginMissing(WEB_BITBUCKET_URL)
        return cls.from_credentials(
            credentials["email"],
            credentials["private_token"],
            possible_transports=possible_transports,
        )

    @classmethod
    def probe_from_hostname(cls, hostname, possible_transports=None):
        """Create a Bitbucket instance for its hostname, if credentials exist."""
        credentials = get_credentials()
        if hostname.lower() not in BITBUCKET_HOSTS or credentials is None:
            raise UnsupportedForge(hostname)
        return cls.from_credentials(
            credentials["email"],
            credentials["private_token"],
            possible_transports=possible_transports,
        )

    @classmethod
    def iter_instances(cls):
        """Yield the Bitbucket instance, if credentials are stored."""
        credentials = get_credentials()
        if credentials is not None:
            yield cls.from_credentials(
                credentials["email"], credentials["private_token"]
            )


class BitbucketMergeProposalBuilder(MergeProposalBuilder):
    """Builder for creating Bitbucket pull requests."""

    def __init__(self, bitbucket, source_branch, target_branch):
        """Initialize the builder for source and target branches."""
        self.bitbucket = bitbucket
        self.source_branch = source_branch
        (self.source_full_name, self.source_branch_name) = parse_bitbucket_branch_url(
            source_branch
        )
        self.target_branch = target_branch
        (self.target_full_name, self.target_branch_name) = parse_bitbucket_branch_url(
            target_branch
        )

    def get_infotext(self):
        """Return informational text describing the proposal."""
        info = []
        info.append(f"Source: {self.source_branch.user_url}\n")
        info.append(f"Target: {self.target_branch.user_url}\n")
        return "".join(info)

    def get_initial_body(self):
        """Return the initial body text (none, for Bitbucket)."""
        return None

    def create_proposal(
        self,
        description,
        title=None,
        reviewers=None,
        labels=None,
        prerequisite_branch=None,
        commit_message=None,
        work_in_progress=False,
        allow_collaboration=False,
        delete_source_after_merge=None,
    ):
        """Create a pull request on Bitbucket.

        Reviewers are given by their UUID. ``commit_message`` is ignored, as
        Bitbucket does not store one with the pull request.
        """
        if prerequisite_branch is not None:
            raise PrerequisiteBranchUnsupported(self)
        if labels:
            raise LabelsUnsupported(self.bitbucket)
        if title is None:
            title = determine_title(description)
        data = {
            "title": title,
            "description": description,
            "source": {
                "branch": {"name": self.source_branch_name},
                "repository": {"full_name": self.source_full_name},
            },
            "destination": {"branch": {"name": self.target_branch_name}},
            "draft": work_in_progress,
        }
        if reviewers:
            data["reviewers"] = [{"uuid": uuid} for uuid in reviewers]
        if delete_source_after_merge is not None:
            data["close_source_branch"] = delete_source_after_merge
        pr = self.bitbucket._api_json_request(
            "POST", f"repositories/{self.target_full_name}/pullrequests", data
        )
        return BitbucketMergeProposal(self.bitbucket, pr)
