#!/usr/bin/env python
import argparse
import logging
import os
import random
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

import gitlab
import requests.adapters
from github import Auth, Github, GithubException
from gitlab.exceptions import GitlabError
from plankapy.v2 import LabelColors, Planka

log = logging.getLogger(Path(__file__).stem)

# Cards are correlated with upstream issues via this Planka custom field.
# Group name, field name and the URL value must all match exactly.
SOURCE_GROUP = "Source"
SOURCE_FIELD = "URL"
# Upstream issue URLs; group 1 is the repo web URL.
#   GitHub: https://github.com/org/repo/issues/1
#   GitLab: https://gitlab.com/group/sub/project/-/issues/1
ISSUE_URL_RE = re.compile(r"^(.+?)(?:/-)?/issues/\d+$")

_send = requests.adapters.HTTPAdapter.send

def _checked_send(self, request, *args, **kwargs):
    # read only
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        raise PermissionError(f"refusing {request.method} {request.url}: sources are read-only")

    # auth required
    if not (request.headers.get("Authorization") or request.headers.get("PRIVATE-TOKEN")):
        raise PermissionError(f"refusing unauthenticated request to {request.url}")

    return _send(self, request, *args, **kwargs)


requests.adapters.HTTPAdapter.send = _checked_send


@dataclass(frozen=True)
class Issue:
    url: str
    repo: str
    number: int
    title: str
    labels: tuple[str, ...] = ()

    @property
    def card_name(self) -> str:
        return f"{self.repo} #{self.number}: {self.title}"[:1024]


@dataclass
class Upstream:
    issues: dict[str, Issue] = field(default_factory=dict)  # url -> open issue
    repo_urls: set[str] = field(default_factory=set)

    def add_repo(self, web_url: str, issues: list[Issue]) -> None:
        self.issues.update((i.url, i) for i in issues)
        self.repo_urls.add(web_url.rstrip("/"))

    def add_archived_repo(self, web_url: str) -> None:
        self.add_repo(web_url, [])


def labels_for(cfg: dict) -> tuple[str, ...]:
    labels = cfg.get("labels", [])
    if not isinstance(labels, list) or not all(isinstance(l, str) and l for l in labels):
        raise ValueError(f"labels must be a list of non-empty strings, got {labels!r}")
    return tuple(labels)


def token_for(cfg: dict) -> str:
    if env := cfg.get("token_env"):
        if token := os.environ.get(env):
            return token
        raise ValueError(f"environment variable {env} is not set")
    if token := cfg.get("token"):
        return token
    raise ValueError("no token configured (set token_env or token)")


def fetch_github(cfg: dict, up: Upstream) -> None:
    name = cfg.get("name", "github")
    gh = Github(
        auth=Auth.Token(token_for(cfg)),
        base_url=cfg.get("api_url", "https://api.github.com"),
        per_page=100,
    )
    include_forks = cfg.get("include_forks", False)
    labels = labels_for(cfg)

    try:
        me = gh.get_user().login
    except GithubException as e:
        log.error("%s: authentication failed, skipping account: %s", name, e)
        return
    log.info("%s: authenticated as %s", name, me)

    repos = {}

    def add(repo, explicit=False):
        if not explicit and repo.fork and not include_forks:
            return
        repos[repo.full_name.lower()] = repo

    for user in cfg.get("users", []):
        try:
            if user.lower() == me.lower():
                listing = gh.get_user().get_repos(affiliation="owner")
            else:
                listing = gh.get_user(user).get_repos(type="owner")
            for repo in listing:
                add(repo)
        except GithubException as e:
            log.error("%s: listing repos of user %s failed: %s", name, user, e)

    for org in cfg.get("orgs", []):
        try:
            for repo in gh.get_organization(org).get_repos(type="all"):
                add(repo)
        except GithubException as e:
            log.error("%s: listing repos of org %s failed: %s", name, org, e)

    for full_name in cfg.get("repos", []):
        try:
            add(gh.get_repo(full_name), explicit=True)
        except GithubException as e:
            log.error("%s: fetching repo %s failed: %s", name, full_name, e)

    for repo in repos.values():
        if repo.archived:
            up.add_archived_repo(repo.html_url)
            log.info("%s: %s: archived, moving its cards to Done", name, repo.full_name)
            continue
        if not repo.has_issues:
            continue
        try:
            issues = [
                Issue(i.html_url, repo.full_name, i.number, i.title, labels)
                for i in repo.get_issues(state="open")
                if i.pull_request is None  # the issues API also returns PRs
            ]
        except GithubException as e:
            log.error("%s: fetching issues of %s failed: %s", name, repo.full_name, e)
            continue
        up.add_repo(repo.html_url, issues)
        log.info("%s: %s: %d open issues", name, repo.full_name, len(issues))

    gh.close()


def fetch_gitlab(cfg: dict, up: Upstream) -> None:
    name = cfg.get("name", "gitlab")
    gl = gitlab.Gitlab(cfg.get("url", "https://gitlab.com"), private_token=token_for(cfg))
    try:
        gl.auth()
    except GitlabError as e:
        log.error("%s: authentication failed, skipping account: %s", name, e)
        return
    log.info("%s: authenticated as %s", name, gl.user.username)
    include_forks = cfg.get("include_forks", False)
    labels = labels_for(cfg)

    projects = {}

    def add(p, explicit=False):
        if not explicit and p.attributes.get("forked_from_project") and not include_forks:
            return
        projects[p.id] = p

    for username in cfg.get("users", []):
        try:
            users = gl.users.list(username=username)
            if not users:
                log.error("%s: user %s not found", name, username)
                continue
            for p in users[0].projects.list(iterator=True):
                add(p)
        except GitlabError as e:
            log.error("%s: listing projects of user %s failed: %s", name, username, e)

    for group in cfg.get("groups", []):
        try:
            listing = gl.groups.get(group).projects.list(
                iterator=True, include_subgroups=True
            )
            for p in listing:
                add(p)
        except GitlabError as e:
            log.error("%s: listing projects of group %s failed: %s", name, group, e)

    for path in cfg.get("projects", []):
        try:
            add(gl.projects.get(path), explicit=True)
        except GitlabError as e:
            log.error("%s: fetching project %s failed: %s", name, path, e)

    for p in projects.values():
        path = p.path_with_namespace
        if p.attributes.get("archived"):
            up.add_archived_repo(p.web_url)
            log.info("%s: %s: archived, moving its cards to Done", name, path)
            continue
        if not p.attributes.get("issues_enabled", True):
            continue
        try:
            listing = gl.projects.get(p.id, lazy=True).issues.list(
                state="opened", iterator=True, per_page=100
            )
            issues = [Issue(i.web_url, path, i.iid, i.title, labels) for i in listing]
        except GitlabError as e:
            log.error("%s: fetching issues of %s failed: %s", name, path, e)
            continue
        up.add_repo(p.web_url, issues)
        log.info("%s: %s: %d open issues", name, path, len(issues))


class SourceFields:
    """Finds the Source/URL custom field values of cards.

    Groups and fields can be defined on a card, on the board, or (as a
    template) on the project, so all definitions seen are collected here.
    """

    def __init__(self, project_included: dict):
        self.groups: dict[str, dict] = {}
        self.fields: dict[str, dict] = {}
        self.base_names = {
            g["id"]: g["name"] for g in project_included.get("baseCustomFieldGroups", [])
        }
        self.add(project_included)

    def add(self, included: dict) -> None:
        self.groups.update((g["id"], g) for g in included.get("customFieldGroups", []))
        self.fields.update((f["id"], f) for f in included.get("customFields", []))

    def group_name(self, group: dict) -> str | None:
        # A group created from a project template has no name of its own.
        if group.get("name") is not None:
            return group["name"]
        return self.base_names.get(group.get("baseCustomFieldGroupId"))

    def url_field_id(self, group: dict) -> str | None:
        """ID of the field named exactly SOURCE_FIELD in this group."""
        base_id = group.get("baseCustomFieldGroupId")
        for f in self.fields.values():
            in_group = f.get("customFieldGroupId") == group["id"] or (
                base_id and f.get("baseCustomFieldGroupId") == base_id
            )
            if in_group and f["name"] == SOURCE_FIELD:
                return f["id"]
        return None

    def card_sources(self, included: dict) -> dict[str, str]:
        """card id -> URL, for every Source/URL value in an API response."""
        self.add(included)
        out = {}
        for v in included.get("customFieldValues", []):
            group = self.groups.get(v["customFieldGroupId"])
            fld = self.fields.get(v["customFieldId"])
            if (
                group is not None
                and fld is not None
                and self.group_name(group) == SOURCE_GROUP
                and fld["name"] == SOURCE_FIELD
                and v.get("content")
            ):
                out[v["cardId"]] = v["content"]
        return out


class Board:
    def __init__(self, cfg: dict, dry_run: bool):
        self.dry_run = dry_run
        self.planka = Planka(cfg["url"])
        if api_key := os.environ.get(cfg.get("api_key_env", ""), cfg.get("api_key")):
            self.planka.login(api_key=api_key)
        else:
            password = os.environ.get(cfg.get("password_env", ""), cfg.get("password"))
            self.planka.login(username=cfg["username"], password=password)

        project = next((p for p in self.planka.projects if p.name == cfg["project"]), None)
        if project is None:
            sys.exit(f"Planka project {cfg['project']!r} not found")
        board = next((b for b in project.boards if b.name == cfg["board"]), None)
        if board is None:
            sys.exit(f"Planka board {cfg['board']!r} not found in project {cfg['project']!r}")

        lists = {lst.name: lst for lst in board.lists}
        try:
            self.new_list = lists[cfg.get("new_list", "Triage")]
            self.done_list = lists[cfg.get("done_list", "Done")]
        except KeyError as e:
            sys.exit(f"Planka list {e} not found; available: {list(lists)}")

        self.board_id = board.id
        self.common_labels = labels_for(cfg)
        self.label_ids = {lbl.name: lbl.id for lbl in board.labels if lbl.name}

        self.fields = SourceFields(self.planka.endpoints.getProject(project.id)["included"])
        board_data = self.planka.endpoints.getBoard(board.id)["included"]
        self.card_sources = self.fields.card_sources(board_data)
        self._source_ids: tuple[str, str] | None = None  # (group id, field id)

        self.cards = list(board.cards)  # cards in active/closed lists
        self.max_pos: dict[str, int] = {}
        for c in self.cards:
            lid = c.schema["listId"]
            self.max_pos[lid] = max(self.max_pos.get(lid, 0), c.position)

        # Archived and trashed cards are only used so that cards thrown away
        # in Planka are not re-created.
        self.hidden_sources: set[str] = set()
        for lst in (board.archive_list, board.trash_list):
            self.hidden_sources |= self._endless_list_sources(lst.id)

    def _endless_list_sources(self, list_id: str) -> set[str]:
        """Sources of cards in an archive/trash list (paginated endpoint)."""
        out: set[str] = set()
        cursor: dict = {}
        while True:
            page = self.planka.endpoints.getCards(list_id, **cursor)
            if not (items := page["items"]):
                return out
            out |= set(self.fields.card_sources(page["included"]).values())
            last = items[-1]
            cursor = {"before_listChangedAt": last["listChangedAt"], "before_id": last["id"]}

    def _bottom(self, list_id: str) -> int:
        self.max_pos[list_id] = self.max_pos.get(list_id, 0) + 65536
        return self.max_pos[list_id]

    def _label_id(self, name: str) -> str:
        """ID of a board label, creating the label on the board if needed."""
        if name not in self.label_ids:
            log.info("label   creating board label %r", name)
            item = self.planka.endpoints.createLabel(
                self.board_id,
                name=name,
                color=random.choice(LabelColors),
                position=65536 * (len(self.label_ids) + 1),
            )["item"]
            self.label_ids[name] = item["id"]
        return self.label_ids[name]

    def _source_field(self) -> tuple[str, str]:
        """(group id, field id) of the board's Source/URL field, created if missing."""
        if self._source_ids:
            return self._source_ids
        board_groups = [
            g
            for g in self.fields.groups.values()
            if g.get("boardId") == self.board_id and self.fields.group_name(g) == SOURCE_GROUP
        ]
        # Prefer a board group that already has the URL field.
        for g in board_groups:
            if fid := self.fields.url_field_id(g):
                self._source_ids = (g["id"], fid)
                return self._source_ids
        if board_groups:
            group = board_groups[0]
        else:
            log.info("field   creating board custom field group %r", SOURCE_GROUP)
            group = self.planka.endpoints.createBoardCustomFieldGroup(
                self.board_id, name=SOURCE_GROUP, position=65536
            )["item"]
            self.fields.groups[group["id"]] = group
        log.info("field   creating custom field %r in group %r", SOURCE_FIELD, SOURCE_GROUP)
        fld = self.planka.endpoints.createCustomFieldInGroup(
            group["id"], name=SOURCE_FIELD, position=65536, showOnFrontOfCard=False
        )["item"]
        self.fields.fields[fld["id"]] = fld
        self._source_ids = (group["id"], fld["id"])
        return self._source_ids

    def create(self, issue: Issue) -> None:
        # [planka] labels first, then the source's; duplicates dropped.
        labels = list(dict.fromkeys(self.common_labels + issue.labels))
        log.info("create  %s", issue.card_name)
        if self.dry_run:
            return
        group_id, field_id = self._source_field()
        # List.create_card() re-fetches the whole list on every call to
        # compute a position; use the endpoint directly since we track it.
        card = self.planka.endpoints.createCard(
            self.new_list.id,
            type="project",
            name=issue.card_name,
            position=self._bottom(self.new_list.id),
        )["item"]
        self.planka.endpoints.updateCustomFieldValue(
            card["id"], group_id, field_id, content=issue.url
        )
        for name in labels:
            self.planka.endpoints.createCardLabel(card["id"], labelId=self._label_id(name))

    def move(self, card, lst, action: str) -> None:
        log.info("%-7s %s", action, card.name)
        if not self.dry_run:
            card.update(listId=lst.id, position=self._bottom(lst.id))

    def rename(self, card, name: str) -> None:
        log.info("rename  %s -> %s", card.name, name)
        if not self.dry_run:
            card.update(name=name)


def sync(board: Board, up: Upstream) -> None:
    cards = {s: c for c in board.cards if (s := board.card_sources.get(c.id))}
    stats = dict(created=0, done=0, reopened=0)

    for url, issue in up.issues.items():
        if url not in cards and url not in board.hidden_sources:
            board.create(issue)
            stats["created"] += 1

    for url, card in cards.items():
        in_done = card.schema["listId"] == board.done_list.id
        issue = up.issues.get(url)
        if issue is None:
            # Not open upstream, i.e. closed (or moved/deleted). Only act on
            # issue cards whose repo was fetched successfully in this run.
            m = ISSUE_URL_RE.match(url)
            if m and m.group(1) in up.repo_urls and not in_done:
                board.move(card, board.done_list, "done")
                stats["done"] += 1
            continue

        if in_done:
            board.move(card, board.new_list, "reopen")
            stats["reopened"] += 1

        if card.name != issue.card_name:
            board.rename(card, issue.card_name)

    log.info(
        "%ssummary:%s",
        "[dry-run] " if board.dry_run else "",
        "\n  ".join([""] + [f"{k}={v}" for k, v in stats.items()]),
    )


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("-c", "--config", type=Path, default=Path(__file__).with_name("sync.toml"))
    ap.add_argument("-n", "--dry-run", action="store_true", help="don't modify Planka")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)-7s %(message)s",
    )
    for noisy in ("httpx", "urllib3", "github"):
        logging.getLogger(noisy).setLevel(logging.DEBUG if args.verbose else logging.WARNING)

    cfg = tomllib.loads(args.config.read_text())

    # validate the auth token presence config before any request
    problems = []
    try:
        labels_for(cfg["planka"])
    except ValueError as e:
        problems.append(f"[planka]: {e}")
    for kind in ("github", "gitlab"):
        for i, src in enumerate(cfg.get(kind, [])):
            for check in (token_for, labels_for):
                try:
                    check(src)
                except ValueError as e:
                    problems.append(f"[[{kind}]] {src.get('name', f'#{i + 1}')}: {e}")
    if problems:
        sys.exit("invalid configuration:\n  " + "\n  ".join(problems))

    up = Upstream()
    for gh_cfg in cfg.get("github", []):
        fetch_github(gh_cfg, up)
    for gl_cfg in cfg.get("gitlab", []):
        fetch_gitlab(gl_cfg, up)
    log.info("upstream: %d open issues in %d repos", len(up.issues), len(up.repo_urls))

    sync(Board(cfg["planka"], args.dry_run), up)


if __name__ == "__main__":
    main()
