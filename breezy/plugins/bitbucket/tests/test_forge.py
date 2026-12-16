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

import json
import os
from datetime import datetime

from dromedary import errors as transport_errors

from breezy import bedding
from breezy.forge import (
    LabelsUnsupported,
    NoSuchProject,
    ReopenFailed,
    UnsupportedForge,
)
from breezy.tests import TestCase, TestCaseInTempDir

from ..forge import (
    Bitbucket,
    BitbucketLoginMissing,
    BitbucketMergeProposal,
    BitbucketMergeProposalBuilder,
    ForkCreationTimeout,
    NoDefaultWorkspace,
    NotBitbucketUrl,
    NotMergeRequestUrl,
    parse_bitbucket_merge_request_url,
    parse_bitbucket_url,
    parse_timestring,
)


class ParseBitbucketUrlTests(TestCase):
    def test_simple(self):
        self.assertEqual(
            "jelmer/example",
            parse_bitbucket_url("https://bitbucket.org/jelmer/example"),
        )

    def test_git_suffix_and_user(self):
        self.assertEqual(
            "jelmer/example",
            parse_bitbucket_url("https://me@bitbucket.org/jelmer/example.git"),
        )

    def test_ssh(self):
        self.assertEqual(
            "jelmer/example",
            parse_bitbucket_url("git+ssh://git@ssh.bitbucket.org/jelmer/example.git"),
        )

    def test_other_host(self):
        self.assertRaises(
            NotBitbucketUrl, parse_bitbucket_url, "https://github.com/jelmer/example"
        )

    def test_invalid_scheme(self):
        self.assertRaises(
            NotBitbucketUrl, parse_bitbucket_url, "bzr://bitbucket.org/jelmer/x"
        )


class ParseBitbucketMergeRequestUrlTests(TestCase):
    def test_simple(self):
        self.assertEqual(
            ("jelmer/example", 4),
            parse_bitbucket_merge_request_url(
                "https://bitbucket.org/jelmer/example/pull-requests/4"
            ),
        )

    def test_not_a_pull(self):
        self.assertRaises(
            NotMergeRequestUrl,
            parse_bitbucket_merge_request_url,
            "https://bitbucket.org/jelmer/example/issues/4",
        )


class ParseTimestringTests(TestCase):
    def test_utc(self):
        self.assertEqual(
            datetime(2026, 12, 2, 9, 18, 44, 665798),
            parse_timestring("2026-12-02T09:18:44.665798+00:00"),
        )

    def test_offset(self):
        self.assertEqual(
            datetime(2026, 12, 2, 7, 18, 44),
            parse_timestring("2026-12-02T09:18:44+02:00"),
        )


class FakeResponse:
    """A canned HTTP response."""

    def __init__(self, status, payload=None):
        self.status = status
        self.data = b"" if payload is None else json.dumps(payload).encode("utf-8")
        self.text = self.data.decode("utf-8")

    def getheaders(self):
        return {}


class FakeTransport:
    """A transport that answers API requests from a table of responses."""

    base = "https://api.bitbucket.org/2.0/"

    def __init__(self, responses):
        self.responses = responses
        self.requests = []
        self.bodies = []

    def request(self, method, url, headers=None, body=None, retries=0):
        self.requests.append((method, url[len(self.base) :]))
        self.bodies.append(None if body is None else json.loads(body))
        return self.responses[(method, url[len(self.base) :])]


class FakeBranch:
    def __init__(self, url, name, fork_namespace=None):
        self.user_url = url
        self.name = name
        self.fork_namespace = fork_namespace

    def get_config_stack(self):
        return {"fork-namespace": self.fork_namespace}


USER = ("GET", "user")
ME = FakeResponse(200, {"username": "me", "uuid": "{1}"})
WORKSPACES = ("GET", "user/workspaces?pagelen=50")


def workspaces(*slugs):
    return FakeResponse(200, {"values": [{"workspace": {"slug": s}} for s in slugs]})


def repo(full_name, parent=None):
    return {
        "full_name": full_name,
        "parent": parent and {"full_name": parent},
        "links": {
            "html": {"href": f"https://bitbucket.org/{full_name}"},
            "clone": [
                {"name": "ssh", "href": f"git@ssh.bitbucket.org:{full_name}.git"}
            ],
        },
    }


def pr(state="OPEN", **kwargs):
    return dict(
        {
            "id": 3,
            "title": "Title",
            "state": state,
            "links": {"html": {"href": "https://bitbucket.org/o/r/pull-requests/3"}},
            "source": {"repository": repo("me/r"), "branch": {"name": "fix"}},
            "destination": {"repository": repo("o/r"), "branch": {"name": "main"}},
        },
        **kwargs,
    )


class AuthenticationTests(TestCase):
    def test_basic_auth(self):
        transport = FakeTransport({USER: ME})
        bitbucket = Bitbucket(transport, "me@example.com", "secret")
        self.assertEqual("me", bitbucket.get_current_user())
        self.assertEqual(
            {"Authorization": "Basic bWVAZXhhbXBsZS5jb206c2VjcmV0"}, bitbucket.headers
        )

    def test_unauthorized(self):
        transport = FakeTransport({USER: FakeResponse(401)})
        bitbucket = Bitbucket(transport, "me@example.com", "wrong")
        self.assertRaises(BitbucketLoginMissing, bitbucket.get_current_user)


class IterMyForksTests(TestCase):
    def test_paged(self):
        query = "repositories/me?q=parent.uuid%21%3Dnull&pagelen=50"
        transport = FakeTransport(
            {
                WORKSPACES: workspaces("me"),
                ("GET", query): FakeResponse(
                    200,
                    {
                        "values": [repo("me/a", "o/a")],
                        "next": FakeTransport.base + query + "&page=2",
                    },
                ),
                ("GET", query + "&page=2"): FakeResponse(
                    200, {"values": [repo("me/b", "o/b")]}
                ),
            }
        )
        bitbucket = Bitbucket(transport, "me@example.com", "secret")
        self.assertEqual(["me/a", "me/b"], list(bitbucket.iter_my_forks()))

    def test_forbidden(self):
        transport = FakeTransport(
            {
                ("GET", "repositories/other?q=parent.uuid%21%3Dnull&pagelen=50"): (
                    FakeResponse(403, {"error": {"message": "no scope"}})
                ),
            }
        )
        bitbucket = Bitbucket(transport, "me@example.com", "secret")
        self.assertRaises(
            transport_errors.PermissionDenied,
            list,
            bitbucket.iter_my_forks(owner="other"),
        )


class IterMyProposalsTests(TestCase):
    def test_fork_workspaces(self):
        transport = FakeTransport(
            {
                USER: ME,
                WORKSPACES: workspaces("me"),
                ("GET", "repositories/me?q=parent.uuid%21%3Dnull&pagelen=50"): (
                    FakeResponse(200, {"values": [repo("me/r", "o/r")]})
                ),
                ("GET", "workspaces/me/pullrequests/%7B1%7D?state=MERGED&pagelen=50"): (
                    FakeResponse(200, {"values": []})
                ),
                ("GET", "workspaces/o/pullrequests/%7B1%7D?state=MERGED&pagelen=50"): (
                    FakeResponse(200, {"values": [pr("MERGED")]})
                ),
            }
        )
        bitbucket = Bitbucket(transport, "me@example.com", "secret")
        self.assertEqual(
            ["https://bitbucket.org/o/r/pull-requests/3"],
            [mp.url for mp in bitbucket.iter_my_proposals(status="merged")],
        )


class DefaultWorkspaceTests(TestCase):
    def workspace(self, fork_namespace=None):
        transport = FakeTransport({WORKSPACES: workspaces("me", "team")})
        bitbucket = Bitbucket(transport, "me@example.com", "secret")
        return bitbucket._get_default_workspace(
            FakeBranch("https://bitbucket.org/o/r", "main", fork_namespace)
        )

    def test_fork_namespace(self):
        self.assertEqual("team", self.workspace("team"))

    def test_several(self):
        e = self.assertRaises(NoDefaultWorkspace, self.workspace)
        self.assertEqual("me, team", e.workspaces)


class IterProposalsTests(TestCase):
    def test_closed(self):
        path = (
            "repositories/o/r/pullrequests?q=%28state%3D%22DECLINED%22+OR+state"
            "%3D%22SUPERSEDED%22%29+AND+source.repository.full_name%3D%22me%2Fr%22"
            "+AND+source.branch.name%3D%22fix%22+AND+destination.branch.name"
            "%3D%22main%22&pagelen=50"
        )
        transport = FakeTransport(
            {("GET", path): FakeResponse(200, {"values": [pr("DECLINED")]})}
        )
        bitbucket = Bitbucket(transport, "me@example.com", "secret")
        [mp] = bitbucket.iter_proposals(
            FakeBranch("https://bitbucket.org/me/r", "fix"),
            FakeBranch("https://bitbucket.org/o/r", "main"),
            status="closed",
        )
        self.assertTrue(mp.is_closed())
        self.assertFalse(mp.is_merged())


class ForkRepoTests(TestCase):
    def fork(self, status):
        fork = repo("me/r", "o/r")
        transport = FakeTransport(
            {
                ("POST", "repositories/o/r/forks"): FakeResponse(201, fork),
                ("GET", "repositories/me/r"): FakeResponse(status, fork),
            }
        )
        bb = Bitbucket(transport, "me@example.com", "secret")
        return transport, bb.fork_repo("o/r", "me", "r", timeout=0, interval=0)

    def test_fork(self):
        transport, fork = self.fork(200)
        self.assertEqual("me/r", fork["full_name"])
        self.assertEqual(
            [{"name": "r", "workspace": {"slug": "me"}}, None], transport.bodies
        )

    def test_fork_never_appears(self):
        for status in (403, 404):
            with self.subTest(status=status):
                e = self.assertRaises(ForkCreationTimeout, self.fork, status)
                self.assertEqual("me/r", e.project)


class DeleteProjectTests(TestCase):
    def delete(self, status):
        transport = FakeTransport(
            {("DELETE", "repositories/me/fork"): FakeResponse(status)}
        )
        Bitbucket(transport, "me@example.com", "secret").delete_project("me/fork")
        return transport

    def test_deleted(self):
        transport = self.delete(204)
        self.assertEqual([("DELETE", "repositories/me/fork")], transport.requests)

    def test_missing(self):
        e = self.assertRaises(NoSuchProject, self.delete, 404)
        self.assertEqual("me/fork", e.project)

    def test_forbidden(self):
        self.assertRaises(transport_errors.PermissionDenied, self.delete, 403)


class CreateProposalTests(TestCase):
    def builder(self, transport):
        return BitbucketMergeProposalBuilder(
            Bitbucket(transport, "me@example.com", "secret"),
            FakeBranch("git+ssh://git@ssh.bitbucket.org/me/r.git", "fix"),
            FakeBranch("https://bitbucket.org/o/r", "main"),
        )

    def test_draft(self):
        transport = FakeTransport(
            {("POST", "repositories/o/r/pullrequests"): FakeResponse(201, pr())}
        )
        mp = self.builder(transport).create_proposal(
            "Fix it.\n\nMore.", work_in_progress=True, delete_source_after_merge=True
        )
        self.assertEqual(
            [
                {
                    "title": "Fix it",
                    "description": "Fix it.\n\nMore.",
                    "source": {
                        "branch": {"name": "fix"},
                        "repository": {"full_name": "me/r"},
                    },
                    "destination": {"branch": {"name": "main"}},
                    "draft": True,
                    "close_source_branch": True,
                }
            ],
            transport.bodies,
        )
        self.assertEqual("https://bitbucket.org/o/r/pull-requests/3", mp.url)

    def test_labels(self):
        self.assertRaises(
            LabelsUnsupported,
            self.builder(FakeTransport({})).create_proposal,
            "Fix",
            labels=["bug"],
        )


class MergeProposalTests(TestCase):
    def test_status(self):
        self.assertTrue(BitbucketMergeProposal(None, pr("MERGED")).is_merged())
        self.assertTrue(BitbucketMergeProposal(None, pr("SUPERSEDED")).is_closed())
        self.assertFalse(BitbucketMergeProposal(None, pr()).is_closed())
        self.assertTrue(
            BitbucketMergeProposal(None, pr(draft=True)).is_work_in_progress()
        )
        self.assertRaises(ReopenFailed, BitbucketMergeProposal(None, pr()).reopen)

    def test_set_description(self):
        transport = FakeTransport(
            {("PUT", "repositories/o/r/pullrequests/3"): FakeResponse(200, pr())}
        )
        mp = BitbucketMergeProposal(
            Bitbucket(transport, "me@example.com", "secret"), pr()
        )
        mp.set_description("New")
        self.assertEqual([{"title": "Title", "description": "New"}], transport.bodies)

    def test_source_branch_url(self):
        mp = BitbucketMergeProposal(None, pr())
        self.assertEqual(
            "https://bitbucket.org/me/r.git,branch=fix",
            mp.get_source_branch_url(preferred_schemes=["https"]),
        )

    def test_source_revision(self):
        sha = "2a07c0a08af8b2f2cf1dc4d14254bd99bd8798e8"
        transport = FakeTransport(
            {
                ("GET", "repositories/me/r/commit/2a07c0a08af8"): FakeResponse(
                    200, {"hash": sha}
                )
            }
        )
        source = dict(pr()["source"], commit={"hash": "2a07c0a08af8"})
        mp = BitbucketMergeProposal(
            Bitbucket(transport, "me@example.com", "secret"), pr(source=source)
        )
        self.assertEqual(b"git-v1:" + sha.encode("ascii"), mp.get_source_revision())

    def test_merged_by(self):
        mp = BitbucketMergeProposal(
            None, pr("MERGED", closed_by={"uuid": "{2}", "nickname": "Jelmer"})
        )
        self.assertEqual("{2}", mp.get_merged_by())
        self.assertEqual(
            "https://bitbucket.org/%7B2%7D",
            Bitbucket(FakeTransport({}), "me@example.com", "s").get_user_url("{2}"),
        )


class GetProposalByUrlTests(TestCase):
    def test_other_host(self):
        bitbucket = Bitbucket(FakeTransport({}), "me@example.com", "secret")
        self.assertRaises(
            UnsupportedForge,
            bitbucket.get_proposal_by_url,
            "https://github.com/o/r/pull/3",
        )


class BitbucketConfigTestCase(TestCaseInTempDir):
    def write_config(self, contents):
        os.makedirs(bedding.config_dir(), exist_ok=True)
        with open(os.path.join(bedding.config_dir(), "authentication.conf"), "w") as f:
            f.write(contents)


class ProbeTests(BitbucketConfigTestCase):
    def test_probe_from_url(self):
        self.write_config(
            "[bitbucket]\nforge = bitbucket\nemail = me@example.com\n"
            "private_token = sekrit\n"
        )
        forge = Bitbucket.probe_from_url("https://bitbucket.org/o/r")
        self.assertEqual(
            {"Authorization": "Basic bWVAZXhhbXBsZS5jb206c2Vrcml0"}, forge.headers
        )

    def test_not_logged_in(self):
        self.assertRaises(
            BitbucketLoginMissing, Bitbucket.probe_from_url, "https://bitbucket.org/o/r"
        )
        self.assertEqual([], list(Bitbucket.iter_instances()))

    def test_entry_without_email_is_skipped(self):
        self.write_config("[bitbucket]\nforge = bitbucket\nprivate_token = sekrit\n")
        self.assertRaises(
            UnsupportedForge, Bitbucket.probe_from_hostname, "bitbucket.org"
        )

    def test_other_host(self):
        self.assertRaises(
            UnsupportedForge, Bitbucket.probe_from_url, "https://github.com/o/r"
        )
